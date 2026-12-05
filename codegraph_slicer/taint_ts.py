"""TypeScript and JavaScript taint provider.

The summary fixed point, path merging, finding selection, and report schema
live in :mod:`codegraph_slicer.taint`. This module supplies the per-language
part: a flow-insensitive def-use environment over the tree-sitter AST of one
function (or one module's top-level statements).

Like the Python provider it is deliberately unsound: there is no type-based
dispatch, no alias analysis, object fields are approximated by their root
name, and unresolved calls are assumed to pass their arguments through.
"""

from dataclasses import dataclass, replace

from .ast_extractor import CodeGraphError
from .taint import (
    MAX_INNER_PASSES,
    Diagnostic,
    FlowPath,
    Step,
    TaintProvider,
    _FunctionRecord,
    _StoreRecords,
    _match_chain,
    _match_sink_chain,
    _merge_env,
    _merge_into,
    _merge_path,
    _run_provider_analysis,
    register_taint_provider,
)
from .treesitter_support import (
    child_of_type,
    descendants,
    parse_ts_tolerant,
    start_line,
)

TS_JS_EXTENSIONS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")

FUNCTION_NODE_TYPES = frozenset({
    "function_declaration",
    "generator_function_declaration",
    "function_expression",
    "generator_function",
    "arrow_function",
    "method_definition",
})

CLASS_NODE_TYPES = frozenset({
    "class_declaration",
    "abstract_class_declaration",
    "class",
})

_STOP = object()

_CONSTANT_TYPES = frozenset({
    "number", "string", "true", "false", "null", "undefined", "regex",
})

_EMPTY_EXPRESSION_TYPES = frozenset({
    "number", "string", "string_fragment", "true", "false", "null",
    "undefined", "regex",
})

_DRIVER_TYPES = frozenset({
    "variable_declarator",
    "assignment_expression",
    "augmented_assignment_expression",
    "return_statement",
    "throw_statement",
    "for_in_statement",
    "call_expression",
    "new_expression",
    "jsx_attribute",
})

_BINDING_NAME_TYPES = frozenset({
    "identifier", "shorthand_property_identifier_pattern",
    "shorthand_property_identifier",
})

_UNWRAP_TYPES = frozenset({
    "await_expression", "as_expression", "satisfies_expression",
    "non_null_expression", "parenthesized_expression",
    "type_assertion", "unary_expression",
})

_DECLARATION_STOP_TYPES = frozenset({
    "program", "class_body", "interface_body", "statement_block", "arguments",
})


def _text(node):
    return "this" if node.type == "this" else node.text.decode("utf-8")


def _member_property(node):
    named = node.named_children
    return named[-1] if named else None


def _method_name(node):
    return child_of_type(
        node, "property_identifier", "private_property_identifier", "identifier",
    )


def _first_named(node):
    for child in node.children:
        if child.is_named:
            return child
    return None


def _callee_node(node):
    for child in node.children:
        if not child.is_named:
            continue
        if child.type in {"arguments", "type_arguments", "optional_chain"}:
            continue
        return child
    return None


def _call_arguments(node):
    arguments = child_of_type(node, "arguments")
    if arguments is None:
        return ()
    return tuple(child for child in arguments.children if child.is_named)


def _chain_step(node):
    kind = node.type
    if kind in {"identifier", "property_identifier",
                "private_property_identifier", "this", "super"}:
        return _STOP, _text(node)
    if kind == "member_expression":
        prop = _member_property(node)
        return (node.children[0], _text(prop)) if prop else (_STOP, None)
    if kind in {"call_expression", "new_expression"}:
        return _callee_node(node), None
    if kind == "subscript_expression":
        return node.children[0], None
    return _STOP, None


def _chain(node):
    """Dotted name for an identifier/member/call/subscript chain, else ``None``."""
    parts = []
    current = node
    while current is not None and len(parts) < 64:
        current, part = _chain_step(current)
        if part:
            parts.append(part)
        if current is _STOP:
            break
    if current is not _STOP and current is not None:
        return None
    parts.reverse()
    return ".".join(parts) or None


def _unwrap(node):
    while node is not None and node.type in _UNWRAP_TYPES:
        node = _first_named(node)
    return node


def _declaration_root(node):
    """Walk to the statement that declares ``node`` (export/const/class body)."""
    current = node
    while current.parent is not None:
        parent = current.parent
        if parent.type in _DECLARATION_STOP_TYPES:
            return current
        current = parent
    return current


def _has_template_substitution(node):
    return any(
        child.type == "template_substitution" for child in node.children
    )


def _is_constant_ts(node):
    """True when ``node`` is a literal, or a ``+``/paren tree of literals."""
    stack = [node]
    while stack:
        current = _unwrap(stack.pop())
        if current is None or current.type in _CONSTANT_TYPES:
            continue
        if current.type == "template_string":
            if _has_template_substitution(current):
                return False
            continue
        if current.type in {"binary_expression", "parenthesized_expression"}:
            stack.extend(current.named_children)
            continue
        return False
    return True


def _pattern_names(node):
    """Identifiers bound by an assignment/declaration target or parameter."""
    names = []
    stack = [node]
    while stack:
        current = stack.pop()
        if current.type in _BINDING_NAME_TYPES:
            names.append(_text(current))
            continue
        stack.extend(current.named_children)
    return names


def _param_names(param):
    if param.type in {"identifier", "rest_pattern", "assignment_pattern",
                      "object_pattern", "array_pattern"}:
        return _pattern_names(param)
    ident = child_of_type(param, "identifier")
    return [_text(ident)] if ident is not None else []


def _param_slots(node):
    """``(slot_name, bound_names)`` per positional parameter of a function."""
    params = child_of_type(node, "formal_parameters")
    if params is None:
        single = child_of_type(node, "identifier")
        return [(_text(single), [_text(single)])] if single is not None else []
    slots = []
    for parameter in params.children:
        if not parameter.is_named:
            continue
        names = _param_names(parameter)
        if names:
            slots.append((names[0], names))
    return slots


def _parameter_nodes(node):
    """Named parameter nodes of a function, in binding order."""
    params = child_of_type(node, "formal_parameters")
    if params is None:
        single = child_of_type(node, "identifier")
        return [single] if single is not None else []
    return [parameter for parameter in params.children if parameter.is_named]


def _object_pattern_param(parameter):
    """The object pattern a parameter destructures, if any."""
    if parameter is None:
        return None
    if parameter.type == "object_pattern":
        return parameter
    return child_of_type(parameter, "object_pattern")


def _parameter_binding_names(node):
    names = set()
    for parameter in _parameter_nodes(node):
        names.update(_pattern_names(parameter))
    return names


def _function_nodes(root):
    stack = [root]
    while stack:
        current = stack.pop()
        if current.type in FUNCTION_NODE_TYPES:
            yield current
        stack.extend(current.children)


def _node_name(node):
    if node.type == "method_definition":
        ident = _method_name(node)
    else:
        ident = child_of_type(node, "identifier")
    return _text(ident) if ident is not None else None


def _find_function_node(root, line, qualname):
    """Locate a function node by declared start line and name."""
    leaf = qualname.rsplit(".", 1)[-1]
    by_line = [
        node for node in _function_nodes(root)
        if start_line(_declaration_root(node)) == line
    ]
    if not by_line:
        by_line = [
            node for node in _function_nodes(root)
            if start_line(node) <= line <= start_line(_declaration_root(node))
        ]
    for node in by_line:
        if _node_name(node) == leaf:
            return node
    return by_line[0] if by_line else None


class _TsFunctionAnalyzer:
    """Flow-insensitive taint propagation for one TS/JS function or module."""

    def __init__(self, spec, record, call_targets, callee_flows, symbols,
                 param_names=None, *, nested=False):
        self.spec = spec
        self.record = record
        self.node = record.fn
        self.nested = nested
        self.file = record.file
        self.symbol = record.qualname
        self.call_targets = call_targets
        self.callee_flows = callee_flows
        self.symbols = symbols
        self.param_names = param_names or {}
        self.context = record.module_context or {}
        self._class_ref_cache = {}
        self.flows = {}
        self.env = {}
        self._expression_cache = {}
        self._drivers = tuple(self._collect_drivers())
        self._class_bindings = None

    # -- sources ---------------------------------------------------------------

    def _match_chains(self, node):
        chains = []
        chain = _chain(node)
        if chain:
            chains.append(chain)
        if node.type in {"call_expression", "new_expression"}:
            callee = _callee_node(node)
            if callee is not None and callee.type == "member_expression":
                receiver = _chain(callee)
                if receiver:
                    chains.append(receiver)
        return chains

    def _match_source_chain(self, chain):
        for entry in self.spec.sources:
            for pattern in entry.patterns:
                if chain == pattern or chain.startswith(pattern + "."):
                    return entry
        return None

    def _source_origin(self, node):
        for chain in self._match_chains(node):
            if self._match_source_chain(chain) is not None:
                return (
                    "source", self.file, start_line(node),
                    node.text.decode("utf-8"),
                )
        return None

    # -- expression evaluation -------------------------------------------------

    def _eval_expression(self, node):
        node = _unwrap(node)
        if node is None:
            return {}
        key = (id(node), self._environment_key())
        cached = self._expression_cache.get(key)
        if cached is not None:
            return dict(cached)
        result = self._eval_expression_uncached(node)
        self._expression_cache[key] = result
        return dict(result)

    def _environment_key(self):
        return repr(sorted(
            (name, sorted(origins.items()))
            for name, origins in self.env.items()
        ))

    def _eval_expression_uncached(self, node):
        if node.type in FUNCTION_NODE_TYPES or node.type in CLASS_NODE_TYPES:
            return {}
        source = self._source_origin(node)
        if source is not None:
            return self._source_result(node, source)
        handler = _EXPRESSION_HANDLERS.get(node.type)
        if handler is not None:
            return getattr(self, handler)(node)
        return self._eval_children(node)

    def _source_result(self, node, origin):
        result = {origin: FlowPath(
            (Step(self.file, start_line(node), self.symbol, "source"),), 0,
        )}
        if node.type in {"call_expression", "new_expression"}:
            self._eval_call(node, result, propagate_source_only=True)
        return result

    def _eval_children(self, node):
        result = {}
        for child in node.named_children:
            self._merge_expression(result, child)
        return result

    def _merge_expression(self, result, node):
        for origin, path in self._eval_expression(node).items():
            result[origin] = _merge_path(result.get(origin), path)

    def _eval_identifier(self, node):
        return dict(self.env.get(_text(node), {}))

    @staticmethod
    def _eval_empty(_node):
        return {}

    def _eval_member(self, node):
        return self._eval_expression(node.children[0])

    def _eval_binary(self, node):
        return self._eval_children(node)

    def _eval_jsx_expression(self, node):
        return self._eval_children(node)

    def _eval_object(self, node):
        result = {}
        for child in node.named_children:
            self._eval_object_child(result, child)
        return result

    def _eval_object_child(self, result, child):
        if child.type == "pair":
            key = self._pair_key(child)
            value = child.children[-1]
            if key and self._record_property_sink(key, value, start_line(child)):
                return
            self._merge_expression(result, value)
            return
        self._merge_expression(result, child)

    @staticmethod
    def _pair_key(pair):
        key = _first_named(pair)
        if key is None:
            return None
        return _text(key).strip("\"'`")

    def _eval_call_node(self, node):
        return self._eval_call(node, {})

    def _eval_call(self, node, result, propagate_source_only=False):
        chain = _chain(node) or ""
        self._record_call_arguments(node, chain)
        if _match_chain(self.spec.sanitizers, chain):
            return result
        if self._record_sink(node, chain):
            return result
        if propagate_source_only:
            return result
        composed = self._compose_callee_returns(node)
        if composed is not None:
            for origin, path in composed.items():
                result[origin] = _merge_path(result.get(origin), path)
            return result
        for argument in _call_arguments(node):
            self._merge_expression(result, argument)
        return result

    # -- sinks -----------------------------------------------------------------

    def _sink_arguments(self, sink, node):
        if sink.require_object_property_truthy is not None:
            if not _object_flag_true(node, sink.require_object_property_truthy):
                return None
        if sink.require_nonconstant_arg is not None:
            return self._nonconstant_arguments(node, sink.require_nonconstant_arg)
        if sink.arg_index is not None:
            arguments = _call_arguments(node)
            if sink.arg_index >= len(arguments):
                return None
            return [(sink.arg_index, arguments[sink.arg_index])]
        if sink.all_args:
            return list(enumerate(_call_arguments(node)))
        return []

    @staticmethod
    def _nonconstant_arguments(node, index):
        arguments = _call_arguments(node)
        if index >= len(arguments) or _is_constant_ts(arguments[index]):
            return None
        return [(index, arguments[index])]

    def _record_sink(self, node, chain):
        matched = False
        for sink in self.spec.sinks:
            if sink.match == "property" or not _match_sink_chain(sink, chain):
                continue
            arguments = self._sink_arguments(sink, node)
            if not arguments:
                continue
            matched = True
            self._add_sink_flows(sink, start_line(node), chain, arguments)
        return matched

    def _record_property_sink(self, chain, value, line):
        leaf = chain.rsplit(".", 1)[-1]
        for sink in self.spec.sinks:
            if sink.match != "property" or not _match_property_sink(sink, leaf):
                continue
            self._add_sink_flows(sink, line, chain, [(0, value)])
            return True
        return False

    def _add_sink_flows(self, sink, line, chain, arguments):
        for index, argument in arguments:
            for origin, path in self._eval_expression(argument).items():
                steps = path.steps + (
                    Step(self.file, line, self.symbol, "sink"),
                )
                _merge_into(
                    self.flows, origin,
                    ("sink", sink.cwe, self.file, line, chain, index),
                    FlowPath(steps, path.hops + 1),
                )

    # -- calls and summary composition ----------------------------------------

    def _record_call_arguments(self, node, chain):
        targets = self._callee_targets(node)
        callee_id = targets[0] if len(targets) == 1 else ""
        for position, argument in enumerate(_call_arguments(node)):
            destination = (
                "call", chain, callee_id, self.file, start_line(node), position,
            )
            for origin, path in self._eval_expression(argument).items():
                steps = path.steps + (
                    Step(self.file, start_line(argument), self.symbol, "arg"),
                )
                _merge_into(
                    self.flows, origin, destination, FlowPath(steps, path.hops),
                )

    def _callee_targets(self, node):
        raw = tuple(
            target
            for target in self.call_targets.get(
                (self.record.symbol_id, start_line(node)), (),
            )
            if self._is_function_target(target)
        )
        callee = _callee_node(node)
        if callee is None or callee.type != "member_expression":
            return raw
        attribute = _member_property(callee)
        if attribute is None:
            return raw
        named = tuple(
            target for target in raw
            if self._is_method_named(target, _text(attribute))
        )
        if named:
            return named
        resolved = self._resolve_method(callee.children[0], _text(attribute))
        if resolved is not None:
            return (resolved,)
        object_target = self._resolve_object_method(
            callee.children[0], _text(attribute),
        )
        return (object_target,) if object_target is not None else raw

    def _is_function_target(self, target):
        meta = self.symbols.get(target)
        return bool(meta) and meta[2] in {"function", "method"}

    def _is_method_named(self, target, attribute):
        meta = self.symbols.get(target)
        return bool(meta) and meta[2] == "method" and (
            meta[1].rsplit(".", 1)[-1] == attribute
        )

    def _resolve_method(self, receiver, attribute):
        class_id = self._receiver_class_id(receiver)
        if class_id is None:
            return None
        target = f"{class_id}.{attribute}"
        return target if self._is_method_named(target, attribute) else None

    def _receiver_class_id(self, receiver):
        chain = _chain(receiver) or ""
        if chain in {"this", "self"} and self.record.kind == "method":
            owner = self.record.qualname.rsplit(".", 1)[0]
            return f"{self.record.module}:{owner}"
        if receiver.type == "identifier":
            local = self._local_class_bindings().get(chain)
            if local is not None:
                return local
            return self._resolve_class_ref(chain)
        if receiver.type == "new_expression":
            return self._resolve_class_ref(chain) or self._class_id_for_chain(chain)
        if chain.startswith("this.") and self.record.kind == "method":
            return self._this_field_class_id(chain.split(".", 1)[1])
        return None

    def _this_field_class_id(self, field):
        owner = self.record.qualname.rsplit(".", 1)[0].rsplit(".", 1)[-1]
        fields = (self._module_scan().get("class_fields") or {}).get(owner) or {}
        chain = fields.get(field)
        return self._resolve_class_ref(chain) if chain else None

    def _module_scan(self):
        return self.context.get(self.record.module) or {}

    def _resolve_class_ref(self, name, module=None):
        """Class symbol id for ``name`` seen from ``module`` (this file by default)."""
        module = self.record.module if module is None else module
        if not name:
            return None
        key = (module, name)
        if key in self._class_ref_cache:
            return self._class_ref_cache[key]
        self._class_ref_cache[key] = None
        result = self._resolve_class_ref_uncached(name, module)
        self._class_ref_cache[key] = result
        return result

    def _resolve_class_ref_uncached(self, name, module):
        scan = self.context.get(module) or {}
        head, _, tail = name.partition(".")
        imported = self._resolve_import_member(scan, module, head, tail)
        if imported is not None:
            return imported
        if not tail:
            singleton = (scan.get("singletons") or {}).get(head)
            if singleton is not None:
                return self._resolve_class_ref(singleton, module)
        return self._local_class_ref(module, name, head)

    def _resolve_import_member(self, scan, module, head, tail):
        imported = (scan.get("imports") or {}).get(head)
        if imported is None:
            return None
        target_module, imported_name = imported
        if imported_name == "*":
            return self._resolve_class_ref(tail, target_module) if tail else None
        return self._resolve_imported_class(target_module, imported_name)

    def _local_class_ref(self, module, name, head):
        class_id = f"{module}:{head}"
        meta = self.symbols.get(class_id)
        if meta is not None and meta[2] == "class":
            return class_id
        if module == self.record.module:
            return self._class_id_for_chain(name)
        return None

    def _resolve_imported_class(self, module, imported_name):
        scan = self.context.get(module) or {}
        singleton = (scan.get("singletons") or {}).get(imported_name)
        if singleton is not None:
            return self._resolve_class_ref(singleton, module)
        return self._resolve_class_ref(imported_name, module)

    def _resolve_object_method(self, receiver, attribute):
        chain = _chain(receiver) or ""
        if not chain:
            return None
        object_ids = (self._module_scan().get("object_ids") or {}).get(
            chain.split(".", 1)[0],
        ) or {}
        return object_ids.get(attribute)

    def _local_class_bindings(self):
        if self._class_bindings is not None:
            return self._class_bindings
        bindings = {}
        for driver in self._drivers:
            if driver.type != "variable_declarator":
                continue
            name = _first_named(driver)
            value = driver.children[-1]
            if name is None or value.type != "new_expression":
                continue
            class_id = self._class_id_for_chain(_chain(value))
            if class_id is not None and name.type == "identifier":
                bindings[_text(name)] = class_id
        self._class_bindings = bindings
        return bindings

    def _class_id_for_chain(self, chain):
        if not chain:
            return None
        fallback = None
        for symbol_id, meta in self.symbols.items():
            if meta[2] != "class":
                continue
            qualname = meta[1]
            if qualname != chain and not qualname.endswith("." + chain):
                continue
            if meta[0] == self.file:
                return symbol_id
            fallback = fallback or symbol_id
        return fallback

    def _compose_callee_returns(self, node):
        targets = self._callee_targets(node)
        if not targets:
            return None
        result = {}
        for target in targets:
            self._compose_target(node, target, result)
        return result

    def _compose_target(self, node, target, result):
        callee = self.callee_flows.get(target)
        if not callee:
            return
        arguments = self._bound_arguments(node, target)
        for origin, destinations in callee.items():
            if origin[0] == "param":
                self._compose_param(origin, destinations, arguments, result)
                continue
            self._merge_return(origin, destinations, result)

    def _compose_param(self, origin, destinations, arguments, result):
        caller_origins = arguments.get(origin[1], {})
        for destination, callee_path in destinations.items():
            for caller_origin, caller_path in caller_origins.items():
                candidate = FlowPath(
                    caller_path.steps + callee_path.steps,
                    caller_path.hops + callee_path.hops + 1,
                )
                if destination[0] == "return":
                    result[caller_origin] = _merge_path(
                        result.get(caller_origin), candidate,
                    )
                    continue
                _merge_into(self.flows, caller_origin, destination, candidate)

    @staticmethod
    def _merge_return(origin, destinations, result):
        for destination, callee_path in destinations.items():
            if destination[0] != "return":
                continue
            candidate = FlowPath(callee_path.steps, callee_path.hops)
            result[origin] = _merge_path(result.get(origin), candidate)

    def _bound_arguments(self, node, target):
        arguments = {
            index: self._eval_expression(argument)
            for index, argument in enumerate(_call_arguments(node))
        }
        spread = [
            argument for argument in _call_arguments(node)
            if argument.type == "spread_element"
        ]
        if spread:
            self._merge_spread(arguments, target, spread)
        return arguments

    def _merge_spread(self, arguments, target, spread):
        params = self.param_names.get(target, ((), None))[0]
        if not params:
            return
        merged = {}
        for argument in spread:
            for origin, path in self._eval_expression(argument).items():
                merged[origin] = _merge_path(merged.get(origin), path)
        for index in range(len(params)):
            bucket = arguments.setdefault(index, {})
            for origin, path in merged.items():
                bucket[origin] = _merge_path(bucket.get(origin), path)

    # -- statements ------------------------------------------------------------

    def _collect_drivers(self):
        collected = []
        stack = [self.node]
        while stack:
            current = stack.pop()
            if current is not self.node and _skip_subtree(current, self.record):
                continue
            if current.type in _DRIVER_TYPES:
                collected.append(current)
            stack.extend(reversed(current.children))
        return collected

    def _eval_statements(self):
        for driver in self._drivers:
            getattr(self, _STATEMENT_HANDLERS[driver.type])(driver)

    def _handle_declarator(self, node):
        children = node.named_children
        if len(children) < 2:
            return
        self._bind_target(
            children[0], start_line(node), self._eval_expression(children[-1]),
        )

    def _handle_assignment(self, node):
        children = node.named_children
        if len(children) < 2:
            return
        left, right = children[0], children[-1]
        if self._record_property_sink(_chain(left) or "", right,
                                      start_line(node)):
            return
        self._bind_target(left, start_line(node), self._eval_expression(right))

    def _handle_return(self, node):
        value = node.named_children[-1] if node.named_children else None
        if value is None:
            return
        step = Step(self.file, start_line(node), self.symbol, "return")
        for origin, path in self._eval_expression(value).items():
            _merge_into(
                self.flows, origin, ("return",),
                FlowPath(path.steps + (step,), path.hops),
            )

    def _handle_throw(self, node):
        for child in node.named_children:
            self._eval_expression(child)

    def _handle_call(self, node):
        self._eval_call(node, {})

    def _handle_jsx_attribute(self, node):
        named = node.named_children
        if len(named) < 2:
            return
        self._record_property_sink(
            _text(named[0]), named[-1], start_line(node),
        )

    def _handle_for_in(self, node):
        named = node.named_children
        if len(named) < 2:
            return
        self._bind_target(
            named[0], start_line(node), self._eval_expression(named[-1]),
        )

    def _bind_target(self, target, line, origins):
        if not origins:
            return
        for name in _pattern_names(target):
            self._bind_name(name, origins, line)

    def _bind_name(self, name, origins, line):
        step = Step(self.file, line, self.symbol, "assign")
        _merge_env(self.env, name, {
            origin: FlowPath(path.steps + (step,), path.hops)
            for origin, path in origins.items()
        })

    def _seed_parameters(self):
        if self.record.kind == "module":
            return
        source_names = self._seed_destructured_sources()
        if self.nested:
            # A nested function's own parameters start clean; only destructured
            # request names are seeded (above) as sources.
            return
        for index, slot in enumerate(_param_slots(self.node)):
            names = slot[1]
            step = Step(self.file, start_line(self.node), self.symbol, "param")
            path = FlowPath((step,), 0)
            for name in names:
                if name in source_names:
                    continue
                self.env[name] = {("param", index): path}

    def _seed_destructured_sources(self):
        """Bind request-derived object destructuring names as sources.

        ``({ query }: any) =>`` binds ``query`` to the source matched by the
        synthetic chain ``req.query`` (or ``request.query``). The spec decides
        which names qualify, so custom source patterns work without changes.
        """
        seeded = set()
        for parameter in _parameter_nodes(self.node):
            pattern = _object_pattern_param(parameter)
            if pattern is None:
                continue
            for name in _pattern_names(pattern):
                chain = self._destructured_source_chain(name)
                if chain is None:
                    continue
                line = start_line(parameter)
                origin = ("source", self.file, line, chain)
                self.env[name] = {origin: FlowPath(
                    (Step(self.file, line, self.symbol, "source"),), 0,
                )}
                seeded.add(name)
        return seeded

    def _destructured_source_chain(self, name):
        for prefix in ("req", "request"):
            chain = f"{prefix}.{name}"
            if self._match_source_chain(chain) is not None:
                return chain
        return None

    # -- nested closures -------------------------------------------------------

    def _nested_function_nodes(self):
        """Directly nested functions whose bodies belong to this closure."""
        found = []
        stack = list(reversed(self.node.children))
        while stack:
            current = stack.pop()
            if current.type in CLASS_NODE_TYPES:
                continue
            if current.type in FUNCTION_NODE_TYPES:
                if start_line(_declaration_root(current)) not in self.record.skip_lines:
                    found.append(current)
                continue
            stack.extend(reversed(current.children))
        return found

    def _nested_analyzer(self, node):
        record = replace(self.record, fn=node, line=start_line(node))
        return type(self)(
            self.spec, record, self.call_targets, self.callee_flows,
            self.symbols, self.param_names, nested=True,
        )

    def _analyze_nested(self):
        """Analyze nested closures, which read this function's taint env.

        Each nested function runs in its own environment seeded from the
        enclosing one minus names it rebinds as parameters, so its own
        parameters start clean. Sink flows are recorded against the enclosing
        symbol.
        """
        for node in self._nested_function_nodes():
            child = self._nested_analyzer(node)
            shadowed = _parameter_binding_names(node)
            child.env = {
                name: dict(origins)
                for name, origins in self.env.items()
                if name not in shadowed
            }
            child.run()
            for origin, destinations in child.flows.items():
                for destination, path in destinations.items():
                    _merge_into(self.flows, origin, destination, path)

    def run(self):
        if self.node is None:
            return {}
        self._seed_parameters()
        for _ in range(MAX_INNER_PASSES):
            before = self._environment_key()
            self._eval_statements()
            if self._environment_key() == before:
                break
        if self.record.kind != "module":
            self._analyze_nested()
        return self.flows


_EXPRESSION_HANDLERS = {
    "identifier": "_eval_identifier",
    "property_identifier": "_eval_identifier",
    "member_expression": "_eval_member",
    "subscript_expression": "_eval_member",
    "call_expression": "_eval_call_node",
    "new_expression": "_eval_call_node",
    "object": "_eval_object",
    "binary_expression": "_eval_binary",
    "ternary_expression": "_eval_binary",
    "jsx_expression": "_eval_jsx_expression",
    **{kind: "_eval_empty" for kind in _EMPTY_EXPRESSION_TYPES},
}

_STATEMENT_HANDLERS = {
    "variable_declarator": "_handle_declarator",
    "assignment_expression": "_handle_assignment",
    "augmented_assignment_expression": "_handle_assignment",
    "return_statement": "_handle_return",
    "throw_statement": "_handle_throw",
    "for_in_statement": "_handle_for_in",
    "call_expression": "_handle_call",
    "new_expression": "_handle_call",
    "jsx_attribute": "_handle_jsx_attribute",
}


def _match_property_sink(sink, leaf):
    return any(
        leaf == pattern.rsplit(".", 1)[-1] for pattern in sink.patterns
    )


def _object_flag_true(node, prop):
    """True when one argument is an object literal with ``prop: true``."""
    for argument in _call_arguments(node):
        if argument.type != "object":
            continue
        for child in argument.named_children:
            if child.type != "pair" or child.named_children[0] is None:
                continue
            key = _text(child.named_children[0]).strip("\"'`")
            if key == prop and child.children[-1].type == "true":
                return True
    return False


def _skip_subtree(node, record):
    """Functions/classes summarized elsewhere are never traversed as drivers.

    A module record traverses its callbacks (a route handler is usually an
    arrow function passed to ``app.get``) but skips symbols it does not own.
    A function record skips every nested function, mirroring the Python
    provider's statement walk.
    """
    if node.type in CLASS_NODE_TYPES:
        return True
    if node.type not in FUNCTION_NODE_TYPES:
        return False
    if record.kind == "module":
        return start_line(_declaration_root(node)) in record.skip_lines
    return True


# -- record loading ------------------------------------------------------------


@dataclass(frozen=True)
class _TsSymbolRow:
    """One indexed TS/JS symbol, deserialized at the store boundary."""

    symbol_id: str
    file: str
    module: str
    qualname: str
    kind: str
    line: int


def _ts_grammar(path):
    return "typescript" if path.endswith(".ts") else "tsx"


def _load_modules(store, diagnostics):
    sources = {}
    roots = {}
    for row in store.rows(
        "SELECT file_path, body FROM symbols WHERE kind='module' "
        "ORDER BY file_path"
    ):
        path = row["file_path"]
        if not path.endswith(TS_JS_EXTENSIONS):
            continue
        try:
            root = parse_ts_tolerant(
                row["body"].encode("utf-8"), _ts_grammar(path),
            )
        except (CodeGraphError, UnicodeError, ValueError) as error:
            diagnostics.append(Diagnostic(
                "unparseable-file", f"cannot parse {path}: {error}", path,
            ))
            continue
        if root is None:
            diagnostics.append(Diagnostic(
                "unparseable-file", f"cannot parse {path}: syntax error", path,
            ))
            continue
        sources[path] = row["body"]
        roots[path] = root
    return sources, roots


def _load_rows(store):
    raw_rows = list(store.rows(
        "SELECT symbol_id, file_path, module, qualname, kind, start_line "
        "FROM symbols WHERE kind IN ('function','method','module') "
        "ORDER BY file_path, start_line, symbol_id"
    ))
    rows = tuple(
        _TsSymbolRow(
            symbol_id=raw["symbol_id"],
            file=raw["file_path"],
            module=raw["module"],
            qualname=raw["qualname"],
            kind=raw["kind"],
            line=raw["start_line"],
        )
        for raw in raw_rows
    )
    symbols = {
        row.symbol_id: (row.file, row.qualname, row.kind, row.line)
        for row in rows
        if row.kind in {"function", "method"}
    }
    for raw in store.rows(
        "SELECT symbol_id, file_path, qualname, start_line FROM symbols "
        "WHERE kind='class' ORDER BY file_path, start_line, symbol_id"
    ):
        if not raw["file_path"].endswith(TS_JS_EXTENSIONS):
            continue
        symbols[raw["symbol_id"]] = (
            raw["file_path"], raw["qualname"], "class", raw["start_line"],
        )
    lines_by_file = {}
    for row in rows:
        if row.kind in {"function", "method"}:
            lines_by_file.setdefault(row.file, set()).add(row.line)
    return rows, symbols, lines_by_file


def _string_literal(node):
    if node is None or node.type != "string":
        return None
    raw = node.text.decode("utf-8")
    if len(raw) >= 2 and raw[0] in {"'", '"', "`"} and raw[-1] == raw[0]:
        return raw[1:-1]
    return None


_SPEC_EXTENSIONS = (".tsx", ".ts", ".jsx", ".js", ".mjs", ".cjs", ".mts", ".cts")

_DECLARATION_STATEMENT_TYPES = frozenset({
    "lexical_declaration", "variable_declaration",
    "class_declaration", "abstract_class_declaration", "class",
})


def _module_declarations(root):
    """Top-level declaration nodes, unwrapping ``export`` statements."""
    for child in root.named_children:
        if child.type == "export_statement":
            for inner in child.named_children:
                if inner.type in _DECLARATION_STATEMENT_TYPES:
                    yield inner
            continue
        yield child


def _strip_spec_extension(spec):
    for extension in _SPEC_EXTENSIONS:
        if spec.endswith(extension):
            return spec[: -len(extension)]
    return spec


def _module_parts(module):
    return module.split(".")[:-1] if module else []


def _consume_relative_parts(parts, rest):
    while rest.startswith(("../", "./")):
        if rest.startswith("../"):
            if parts:
                parts.pop()
            rest = rest[3:]
        else:
            rest = rest[2:]
    return parts, rest


def _strip_index_suffix(name):
    return name[: -len(".index")] if name.endswith(".index") else name


def _resolve_relative_module(module, spec):
    """Dotted module name for a relative import spec, else ``None``."""
    if not spec or not spec.startswith("."):
        return None
    parts, rest = _consume_relative_parts(
        _module_parts(module), _strip_spec_extension(spec),
    )
    segments = [segment for segment in rest.split("/") if segment and segment != "."]
    return _strip_index_suffix(".".join(parts + segments)) or None


def _import_specifier_pair(specifier, spec):
    if specifier.type != "import_specifier":
        return None
    idents = [
        item for item in specifier.named_children
        if item.type in {"identifier", "type_identifier"}
    ]
    if not idents:
        return None
    return (_text(idents[-1]), spec, _text(idents[0]))


def _named_import_pairs(named_imports, spec):
    return [
        pair
        for pair in (
            _import_specifier_pair(item, spec)
            for item in named_imports.named_children
        )
        if pair is not None
    ]


def _import_clause_pairs(child, spec):
    if child.type == "identifier":
        return [(_text(child), spec, "default")]
    if child.type == "namespace_import":
        ident = child_of_type(child, "identifier")
        return [(_text(ident), spec, "*")] if ident is not None else []
    if child.type == "named_imports":
        return _named_import_pairs(child, spec)
    return []


def _import_pairs(statement):
    """``(local, spec, imported)`` for each binding of an import statement."""
    spec = _string_literal(child_of_type(statement, "string"))
    clause = child_of_type(statement, "import_clause")
    if spec is None or clause is None:
        return []
    return [
        pair
        for child in clause.named_children
        for pair in _import_clause_pairs(child, spec)
    ]


def _require_spec(value):
    if value.type != "call_expression":
        return None
    callee = _callee_node(value)
    if callee is None or callee.type != "identifier" or _text(callee) != "require":
        return None
    arguments = _call_arguments(value)
    return _string_literal(arguments[0]) if arguments else None


def _object_pattern_pairs(pattern):
    pairs = []
    for child in pattern.named_children:
        if child.type == "shorthand_property_identifier_pattern":
            pairs.append((_text(child), _text(child)))
        elif child.type == "object_assignment_pattern":
            ident = child_of_type(
                child, "shorthand_property_identifier_pattern", "identifier",
            )
            if ident is not None:
                pairs.append((_text(ident), _text(ident)))
        elif child.type == "pair_pattern":
            key = _first_named(child)
            value = child.named_children[-1] if child.named_children else None
            if key is not None and value is not None:
                pairs.append((_text(key).strip("\"'`"), _text(value)))
    return pairs


def _object_functions(object_node):
    """Property name -> function node for function values of an object literal."""
    functions = {}
    for child in object_node.named_children:
        if child.type == "pair":
            key = _first_named(child)
            if key is None or key.type == "computed_property_name":
                continue
            value = child.named_children[-1]
            if value.type in {"arrow_function", "function_expression"}:
                functions[_text(key).strip("\"'`")] = value
        elif child.type == "method_definition":
            name = _method_name(child)
            if name is not None:
                functions[_text(name)] = child
    return functions


def _class_decl_name(node):
    ident = child_of_type(node, "type_identifier", "identifier")
    return _text(ident) if ident is not None else None


def _collect_this_field_assignments(body_node, fields):
    for desc in descendants(body_node):
        if desc.type != "assignment_expression" or len(desc.named_children) < 2:
            continue
        left, right = desc.named_children[0], desc.named_children[-1]
        if left.type != "member_expression" or right.type != "new_expression":
            continue
        if not left.children or left.children[0].type != "this":
            continue
        prop = _member_property(left)
        chain = _chain(right)
        if prop is not None and chain:
            fields[_text(prop)] = chain


def _class_field_initializer(member):
    name = child_of_type(
        member, "property_identifier", "private_property_identifier", "identifier",
    )
    value = member.named_children[-1] if member.named_children else None
    if name is None or value is None or value.type != "new_expression":
        return None
    chain = _chain(value)
    return (_text(name), chain) if chain else None


def _class_initializer_fields(class_node):
    """Field name -> class chain for fields initialized with ``new C(...)``."""
    body = child_of_type(class_node, "class_body")
    if body is None:
        return {}
    fields = {}
    for member in body.named_children:
        if member.type == "public_field_definition":
            initializer = _class_field_initializer(member)
            if initializer is not None:
                fields[initializer[0]] = initializer[1]
        elif member.type == "method_definition":
            ident = _method_name(member)
            body_node = child_of_type(member, "statement_block")
            if ident is not None and _text(ident) == "constructor" and body_node:
                _collect_this_field_assignments(body_node, fields)
    return fields


def _scan_named_declarator(name, value, module, scan):
    if value.type == "new_expression":
        chain = _chain(value)
        if chain:
            scan["singletons"][name] = chain
        return
    if value.type == "object":
        functions = _object_functions(value)
        if functions:
            scan["object_methods"][name] = functions
        return
    target_module = _resolve_relative_module(module, _require_spec(value))
    if target_module is not None:
        scan["imports"][name] = (target_module, "*")


def _scan_declaration(statement, module, scan):
    for declarator in statement.named_children:
        if declarator.type != "variable_declarator":
            continue
        named = declarator.named_children
        if len(named) < 2:
            continue
        target, value = named[0], named[-1]
        if target.type == "identifier":
            _scan_named_declarator(_text(target), value, module, scan)
        elif target.type == "object_pattern":
            target_module = _resolve_relative_module(module, _require_spec(value))
            if target_module is None:
                continue
            for original, local in _object_pattern_pairs(target):
                scan["imports"][local] = (target_module, original)


def _scan_module(root, module):
    """Module-scope facts the analyzer cannot recover from a single function."""
    scan = {
        "singletons": {}, "imports": {}, "object_methods": {}, "class_fields": {},
    }
    for child in root.named_children:
        if child.type != "import_statement":
            continue
        for local, spec, imported in _import_pairs(child):
            target = _resolve_relative_module(module, spec)
            if target is not None:
                scan["imports"][local] = (target, imported)
    for statement in _module_declarations(root):
        if statement.type in {"lexical_declaration", "variable_declaration"}:
            _scan_declaration(statement, module, scan)
        elif statement.type in CLASS_NODE_TYPES:
            name = _class_decl_name(statement)
            if name is not None:
                scan["class_fields"][name] = _class_initializer_fields(statement)
    return scan


def _module_record(row, source, root, lines, context):
    return _FunctionRecord(
        symbol_id=row.symbol_id,
        file=row.file,
        module=row.module,
        qualname="",
        kind="module",
        line=row.line,
        source=source,
        fn=root,
        skip_lines=frozenset(lines),
        module_context=context,
    )


def _function_record(row, source, node, lines, context):
    return _FunctionRecord(
        symbol_id=row.symbol_id,
        file=row.file,
        module=row.module,
        qualname=row.qualname,
        kind=row.kind,
        line=row.line,
        source=source,
        fn=node,
        params=tuple(slot for slot, _ in _param_slots(node)),
        skip_lines=frozenset(lines - {row.line}),
        module_context=context,
    )


def _build_records(rows, sources, roots, lines_by_file, diagnostics, context,
                   extra_skip):
    records = []
    for row in rows:
        if row.file not in roots:
            continue
        lines = lines_by_file.get(row.file, set()) | extra_skip.get(
            row.file, set(),
        )
        if row.kind == "module":
            records.append(_module_record(
                row, sources[row.file], roots[row.file], lines, context,
            ))
            continue
        node = _find_function_node(roots[row.file], row.line, row.qualname)
        if node is None:
            diagnostics.append(Diagnostic(
                "unresolved-function",
                f"no AST definition for {row.qualname} in {row.file}",
                row.file, row.symbol_id,
            ))
            continue
        records.append(_function_record(
            row, sources[row.file], node, lines, context,
        ))
    return tuple(records)


def _top_level_functions(root):
    """Functions declared by a top-level statement (not inline callbacks)."""
    stack = list(root.named_children)
    while stack:
        current = stack.pop()
        if current.type in CLASS_NODE_TYPES:
            continue
        if current.type in FUNCTION_NODE_TYPES:
            yield current
            continue
        stack.extend(
            child for child in current.named_children
            if child.type != "arguments"
        )


def _scan_symbol_less(roots, covered, diagnostics):
    for path, root in roots.items():
        known = covered.get(path, set())
        for node in _top_level_functions(root):
            line = start_line(_declaration_root(node))
            if line in known:
                continue
            diagnostics.append(Diagnostic(
                "symbol-less-function",
                f"top-level function at {path}:{line} has no symbol; "
                "analyzed as part of its module",
                path,
            ))


def _register_object_records(scan, path, module, symbols, synthetic, extra_skip):
    """Create synthetic symbols for module-scope object-literal helpers."""
    object_ids = {}
    for obj_name, functions in scan["object_methods"].items():
        for prop_name, node in functions.items():
            symbol_id = f"{module}:{obj_name}.{prop_name}"
            if symbol_id in symbols:
                continue
            line = start_line(node)
            symbols[symbol_id] = (
                path, f"{obj_name}.{prop_name}", "function", line,
            )
            object_ids.setdefault(obj_name, {})[prop_name] = symbol_id
            synthetic[symbol_id] = (
                path, module, f"{obj_name}.{prop_name}", line, node,
            )
            extra_skip.setdefault(path, set()).add(
                start_line(_declaration_root(node)),
            )
    if object_ids:
        scan["object_ids"] = object_ids


def _prepare_module_context(roots, rows, symbols):
    module_by_file = {row.file: row.module for row in rows}
    context = {}
    synthetic = {}
    extra_skip = {}
    for path, root in roots.items():
        module = module_by_file.get(path)
        if module is None:
            continue
        scan = _scan_module(root, module)
        _register_object_records(
            scan, path, module, symbols, synthetic, extra_skip,
        )
        context[module] = scan
    return context, synthetic, extra_skip


def _synthetic_records(synthetic, sources, context):
    return tuple(
        _FunctionRecord(
            symbol_id=symbol_id,
            file=path,
            module=module,
            qualname=qualname,
            kind="function",
            line=line,
            source=sources[path],
            fn=node,
            params=tuple(slot for slot, _ in _param_slots(node)),
            module_context=context,
        )
        for symbol_id, (path, module, qualname, line, node) in synthetic.items()
    )


def _load_records(store):
    diagnostics = []
    sources, roots = _load_modules(store, diagnostics)
    rows, symbols, lines_by_file = _load_rows(store)
    context, synthetic, extra_skip = _prepare_module_context(roots, rows, symbols)
    covered = {
        row.file: {row.line for row in rows
                   if row.kind in {"function", "method"}}
        for row in rows
    }
    for path, lines in extra_skip.items():
        covered.setdefault(path, set()).update(lines)
    _scan_symbol_less(roots, covered, diagnostics)
    records = _build_records(
        rows, sources, roots, lines_by_file, diagnostics, context, extra_skip,
    )
    records = records + _synthetic_records(synthetic, sources, context)
    call_targets = {}
    for row in store.rows(
        "SELECT source_id, target_id, line FROM edges WHERE kind='CALLS' "
        "ORDER BY source_id, line, target_id"
    ):
        key = (row["source_id"], row["line"])
        call_targets.setdefault(key, [])
        if row["target_id"] not in call_targets[key]:
            call_targets[key].append(row["target_id"])
    return _StoreRecords(
        functions=records,
        symbols=symbols,
        call_targets={key: tuple(value) for key, value in call_targets.items()},
        diagnostics=tuple(diagnostics),
    )


def _analyze_typescript(store, resolved_spec, *, from_anchor=None, sink_cwe=None,
                        max_depth=4, max_paths=50):
    return _run_provider_analysis(
        store, resolved_spec, _load_records, _TsFunctionAnalyzer,
        from_anchor=from_anchor, sink_cwe=sink_cwe,
        max_depth=max_depth, max_paths=max_paths,
    )


register_taint_provider(TaintProvider(
    "typescript", TS_JS_EXTENSIONS, _analyze_typescript,
))
register_taint_provider(TaintProvider(
    "javascript", TS_JS_EXTENSIONS, _analyze_typescript,
))
