"""Compositional interprocedural taint tracking over a code graph.

The analysis follows a Pysa-style summary model: each function is summarized
independently, then summaries are composed along CALLS edges until a fixed
point. It is deliberately conservative and unsound in the usual ways: there
is no points-to analysis, heap and object fields are approximated by their
root names, dynamic dispatch is not modeled, and decorators are transparent.
"""

import ast
import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Callable

from .flow import FlowQueryError, UnsupportedFlowError, analyze_flow
from .slicer import _anchor
from .taint_specs import (
    TaintSpec,
    TaintSpecError,
    _spec_from_mapping,
    default_spec,
    load_spec,
    merge_spec,
    spec_language_names,
)

SCHEMA = "python-interprocedural-taint-v1"
MAX_ITERATIONS = 40
MAX_INNER_PASSES = 20


def _schema_for(language):
    """Report schema id; Python keeps its historical value."""
    if language == "python":
        return SCHEMA
    return f"{language}-interprocedural-taint-v1"


@dataclass(frozen=True, order=True)
class Step:
    file: str
    line: int
    symbol: str
    kind: str


@dataclass(frozen=True)
class FlowPath:
    steps: tuple[Step, ...]
    hops: int


@dataclass(frozen=True)
class FunctionSummary:
    """What one function does with taint entering or originating inside it."""

    symbol_id: str
    file: str
    line: int
    qualname: str
    params: tuple[str, ...]
    opaque: bool
    flows: dict = field(default_factory=dict)

    @property
    def params_to_return(self):
        return self._by_origin_kind("param", "return")

    @property
    def params_to_callsite_args(self):
        return self._by_origin_kind("param", "call")

    @property
    def params_to_sinks(self):
        return self._by_origin_kind("param", "sink")

    @property
    def sources_inside(self):
        return self._by_origin_kind("source", None)

    def _by_origin_kind(self, origin_kind, dest_kind):
        selected = {}
        for origin, destinations in self.flows.items():
            if origin[0] != origin_kind:
                continue
            matching = {
                destination: path
                for destination, path in destinations.items()
                if dest_kind is None or destination[0] == dest_kind
            }
            if matching:
                selected[origin] = matching
        return selected


@dataclass(frozen=True)
class Finding:
    cwe: str
    rule: str
    source_file: str
    source_line: int
    source_expr: str
    sink_file: str
    sink_line: int
    sink_arg_index: int
    sink_call: str
    steps: tuple[Step, ...]
    hops: int


@dataclass(frozen=True)
class TaintQuery:
    from_anchor: str | None
    sink_cwe: str | None
    max_depth: int
    max_paths: int


@dataclass(frozen=True)
class OpaqueFunction:
    symbol_id: str
    file: str
    line: int
    reason: str


@dataclass(frozen=True)
class Diagnostic:
    code: str
    message: str
    file: str = ""
    symbol_id: str = ""


@dataclass(frozen=True)
class TaintDiagnostics:
    opaque_functions: tuple[OpaqueFunction, ...]
    messages: tuple[Diagnostic, ...]
    iterations: int
    iteration_cap: int | None
    truncated_findings: int


@dataclass(frozen=True)
class TaintStats:
    functions_analyzed: int
    opaque_functions: int
    findings: int


@dataclass(frozen=True)
class TaintReport:
    language: str
    query: TaintQuery
    findings: tuple[Finding, ...]
    diagnostics: TaintDiagnostics
    stats: TaintStats

    def to_dict(self):
        return {
            "schema": _schema_for(self.language),
            "language": self.language,
            "query": {
                "from": self.query.from_anchor,
                "sink_cwe": self.query.sink_cwe,
                "max_depth": self.query.max_depth,
                "max_paths": self.query.max_paths,
            },
            "findings": [
                {
                    "cwe": finding.cwe,
                    "rule": finding.rule,
                    "source": {
                        "file": finding.source_file,
                        "line": finding.source_line,
                        "expr": finding.source_expr,
                    },
                    "sink": {
                        "file": finding.sink_file,
                        "line": finding.sink_line,
                        "call": finding.sink_call,
                        "arg": finding.sink_arg_index,
                    },
                    "steps": [
                        {
                            "file": step.file,
                            "line": step.line,
                            "symbol": step.symbol,
                            "kind": step.kind,
                        }
                        for step in finding.steps
                    ],
                    "hops": finding.hops,
                }
                for finding in self.findings
            ],
            "diagnostics": {
                "opaque_functions": [
                    {
                        "symbol_id": entry.symbol_id,
                        "file": entry.file,
                        "line": entry.line,
                        "reason": entry.reason,
                    }
                    for entry in self.diagnostics.opaque_functions
                ],
                "messages": [
                    {
                        "code": entry.code,
                        "message": entry.message,
                        "file": entry.file,
                        "symbol_id": entry.symbol_id,
                    }
                    for entry in self.diagnostics.messages
                ],
                "iterations": self.diagnostics.iterations,
                "iteration_cap": self.diagnostics.iteration_cap,
                "truncated_findings": self.diagnostics.truncated_findings,
            },
            "stats": {
                "functions_analyzed": self.stats.functions_analyzed,
                "opaque_functions": self.stats.opaque_functions,
                "findings": self.stats.findings,
            },
        }


@dataclass(frozen=True)
class _FunctionRecord:
    symbol_id: str
    file: str
    module: str
    qualname: str
    kind: str
    line: int
    source: str
    fn: object | None
    # Parameter names in binding order, plus any ``**kwargs`` name. Python
    # fills these from its AST; the TypeScript/JS loader fills them from
    # tree-sitter so the shared summary fixed point stays language-neutral.
    params: tuple[str, ...] = ()
    kwarg: str | None = None
    # Start lines of sibling function symbols. A per-language analyzer skips
    # those subtrees so one function's body is summarized exactly once.
    skip_lines: frozenset = frozenset()
    # Per-language, file-wide context the analyzer needs beyond this record's
    # own AST (the TypeScript/JS provider uses it for module-scope singletons,
    # imports, and object-literal method summaries). Python leaves it empty.
    module_context: dict = field(default_factory=dict)


@dataclass(frozen=True)
class _StoreRecords:
    functions: tuple[_FunctionRecord, ...]
    symbols: dict  # symbol_id -> (file, qualname, kind, line)
    call_targets: dict  # (source_id, line) -> tuple[target_id, ...]
    diagnostics: tuple[Diagnostic, ...]
    opaque_reasons: dict = field(default_factory=dict)


@lru_cache(maxsize=256)
def _pattern_regex(pattern):
    parts = ["[^.]+" if part == "*" else re.escape(part) for part in pattern.split(".")]
    return re.compile("^" + r"\.".join(parts) + "$")


def _match_chain(entries, chain):
    """Match a dotted chain against any dotted suffix of an entry's patterns."""
    if not chain:
        return False
    segments = chain.split(".")
    for entry in entries:
        for pattern in entry.patterns:
            regex = _pattern_regex(pattern)
            for start in range(len(segments)):
                if regex.match(".".join(segments[start:])):
                    return True
    return False


def _match_sink_chain(sink, chain):
    """Match a sink against a call chain using its declared ``match`` mode.

    ``name`` sinks are module functions identified by their resolved dotted
    chain, so ``foo.system`` does not match an ``os.system`` rule. ``method``
    sinks match the final attribute name regardless of receiver, which is how
    ``self.db.session.execute`` and ``conn2.executemany`` are recognized.
    """
    if not chain:
        return False
    if sink.match == "method":
        final = chain.rsplit(".", 1)[-1]
        return any(
            _pattern_regex(pattern.rsplit(".", 1)[-1]).match(final)
            for pattern in sink.patterns
        )
    for pattern in sink.patterns:
        if _pattern_regex(pattern).match(chain):
            return True
        # Bare patterns (``eval``, ``open``) also identify an attribute call.
        if "." not in pattern and any(
            _pattern_regex(pattern).match(segment) for segment in chain.split(".")
        ):
            return True
    return False


def _expr_chain(node):
    """Dotted name for a Name/Attribute/Call/Subscript chain, else ``None``."""
    parts = []
    while True:
        if isinstance(node, ast.Name):
            parts.append(node.id)
            break
        if isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
            continue
        if isinstance(node, ast.Call):
            node = node.func
            continue
        if isinstance(node, ast.Subscript):
            node = node.value
            continue
        return None
    parts.reverse()
    return ".".join(parts)


def _chain_for_match(node):
    """Chains that may identify a source: the call name and its receiver."""
    chains = []
    chain = _expr_chain(node)
    if chain:
        chains.append(chain)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        receiver = _expr_chain(node.func.value)
        if receiver:
            chains.append(receiver)
    return chains


def _expr_text(node, source):
    try:
        text = ast.get_source_segment(source, node)
    except (TypeError, ValueError):
        text = None
    return text or ast.unparse(node)


def _line(node):
    return getattr(node, "lineno", 0) or 0


def _is_constant(node):
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, ast.Constant):
            continue
        if isinstance(current, ast.JoinedStr):
            stack.extend(current.values)
            continue
        if isinstance(current, ast.FormattedValue):
            stack.append(current.value)
            continue
        if isinstance(current, ast.BinOp):
            stack.extend((current.left, current.right))
            continue
        return False
    return True


def _path_key(path):
    return (path.hops, len(path.steps), path.steps)


def _merge_path(existing, candidate):
    if existing is None or _path_key(candidate) < _path_key(existing):
        return candidate
    return existing


def _merge_into(table, origin, destination, path):
    by_destination = table.setdefault(origin, {})
    by_destination[destination] = _merge_path(by_destination.get(destination), path)


def _merge_env(env, name, origin_paths):
    if not origin_paths:
        return
    by_origin = env.setdefault(name, {})
    for origin, path in origin_paths.items():
        by_origin[origin] = _merge_path(by_origin.get(origin), path)


class _FunctionAnalyzer:
    """Flow-insensitive statement-level taint propagation for one function."""

    def __init__(self, spec, record, call_targets, callee_flows, symbols,
                 param_names=None):
        self.spec = spec
        self.record = record
        self.fn = record.fn
        self.file = record.file
        self.symbol = record.qualname
        self.call_targets = call_targets
        self.callee_flows = callee_flows
        self.symbols = symbols
        self.param_names = param_names or {}
        self.flows = {}
        self.env = {}
        self._expression_cache = {}
        self._statements = tuple(self._body_statements())
        self._class_bindings = None

    # -- expression evaluation -------------------------------------------------

    def _source_origin(self, node):
        for chain in _chain_for_match(node):
            if _match_chain(self.spec.sources, chain):
                return (
                    "source",
                    self.file,
                    _line(node),
                    _expr_text(node, self.record.source),
                )
        return None

    def _eval_expression_uncached(self, node):
        source = self._source_origin(node)
        if source is not None:
            result = {source: FlowPath((Step(
                self.file, _line(node), self.symbol, "source",
            ),), 0)}
            if isinstance(node, ast.Call):
                self._eval_call(node, result, propagate_source_only=True)
            return result
        if isinstance(node, ast.Name):
            return dict(self.env.get(node.id, {}))
        if isinstance(node, ast.Constant):
            return {}
        if isinstance(node, ast.Call):
            result = {}
            self._eval_call(node, result)
            return result
        result = {}
        if isinstance(node, ast.Attribute):
            for origin, path in self._eval_expression(node.value).items():
                result[origin] = _merge_path(result.get(origin), path)
            return result
        if isinstance(node, ast.Subscript):
            for child in (node.value, node.slice):
                self._merge_expression(result, child)
            return result
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            inner = {name: dict(origins) for name, origins in self.env.items()}
            for generator in node.generators:
                self._merge_expression(result, generator.iter)
                bound = result.copy()
                for target in ast.walk(generator.target):
                    if isinstance(target, ast.Name):
                        inner[target.id] = dict(bound)
            saved, self.env = self.env, inner
            try:
                self._merge_expression(result, node.elt)
                for generator in node.generators:
                    for condition in generator.ifs:
                        self._merge_expression(result, condition)
            finally:
                self.env = saved
            return result
        if isinstance(node, ast.DictComp):
            saved = self.env
            try:
                for generator in node.generators:
                    self._merge_expression(result, generator.iter)
                self._merge_expression(result, node.key)
                self._merge_expression(result, node.value)
            finally:
                self.env = saved
            return result
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                self._merge_expression(result, child)
        return result

    def _eval_expression(self, node):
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

    def _merge_expression(self, result, node):
        for origin, path in self._eval_expression(node).items():
            result[origin] = _merge_path(result.get(origin), path)

    def _eval_call(self, node, result, propagate_source_only=False):
        chain = _expr_chain(node.func) or ""
        is_sanitizer = _match_chain(self.spec.sanitizers, chain)
        self._record_call_arguments(node, chain)
        is_sink = self._record_sink(node, chain)
        if is_sanitizer or is_sink or propagate_source_only:
            return
        composed = self._compose_callee_returns(node)
        if composed is not None:
            for origin, path in composed.items():
                result[origin] = _merge_path(result.get(origin), path)
            return
        operands = [*node.args, *(keyword.value for keyword in node.keywords)]
        if isinstance(node.func, ast.Attribute):
            # Unresolved method on a tainted object (``data.get(k)``, ``s.strip()``,
            # ``b.decode()``): the receiver flows to the result, like the arguments.
            operands.insert(0, node.func.value)
        for argument in operands:
            for origin, path in self._eval_expression(argument).items():
                steps = path.steps + (Step(self.file, _line(argument), self.symbol, "arg"),)
                candidate = FlowPath(steps, path.hops)
                result[origin] = _merge_path(result.get(origin), candidate)

    def _record_call_arguments(self, node, chain):
        targets = self._callee_targets(node)
        callee_id = targets[0] if len(targets) == 1 else ""
        position = 0
        for argument in node.args:
            destination = (
                "call", chain, callee_id, self.file, _line(node), position,
            )
            for origin, path in self._eval_expression(argument).items():
                steps = path.steps + (Step(self.file, _line(argument), self.symbol, "arg"),)
                _merge_into(self.flows, origin, destination, FlowPath(steps, path.hops))
            position += 1
        for keyword in node.keywords:
            destination = (
                "call_kw", chain, callee_id, self.file, _line(node),
                keyword.arg or position,
            )
            for origin, path in self._eval_expression(keyword.value).items():
                steps = path.steps + (Step(
                    self.file, _line(keyword.value), self.symbol, "arg",
                ),)
                _merge_into(self.flows, origin, destination, FlowPath(steps, path.hops))
            position += 1

    def _sink_argument_node(self, sink, node, index):
        """Resolve a sink argument by position, then by declared keyword alias."""
        if index is not None and index < len(node.args):
            return node.args[index]
        if sink.arg_name:
            keyword = next(
                (kw for kw in node.keywords if kw.arg == sink.arg_name), None,
            )
            if keyword is not None:
                return keyword.value
        return None

    def _sink_arguments(self, sink, node):
        """Return the argument nodes a sink rule examines, or ``None``."""
        if sink.require_kwarg_truthy:
            keyword = next(
                (kw for kw in node.keywords if kw.arg == sink.require_kwarg_truthy),
                None,
            )
            if keyword is None or (
                isinstance(keyword.value, ast.Constant) and not keyword.value.value
            ):
                return None
        if sink.require_safe_loader:
            loader = next((kw for kw in node.keywords if kw.arg == "Loader"), None)
            if loader is not None:
                loader_chain = _expr_chain(loader.value) or ""
                if loader_chain.endswith(("SafeLoader", "CSafeLoader")):
                    return None
        if sink.parametrized_safe and any(
            kw.arg in ("params", "parameters", "args") for kw in node.keywords
        ):
            # A constant query string is already exempt via
            # ``require_nonconstant_arg``; only explicit parameter keywords
            # mark the call as parametrized. ``executemany`` takes its binding
            # sequence positionally, so a second positional argument alone
            # cannot prove the query text is static.
            return None
        if sink.require_nonconstant_arg is not None:
            index = sink.require_nonconstant_arg
            argument = self._sink_argument_node(sink, node, index)
            if argument is None or _is_constant(argument):
                return None
            return [(index, argument)]
        if sink.arg_index is not None:
            argument = self._sink_argument_node(sink, node, sink.arg_index)
            if argument is None:
                return None
            return [(sink.arg_index, argument)]
        if sink.all_args:
            return [
                *enumerate(node.args),
                *((index, kw.value) for index, kw in enumerate(node.keywords)),
            ]
        return []

    def _record_sink(self, node, chain):
        matched = False
        for sink in self.spec.sinks:
            if not _match_sink_chain(sink, chain):
                continue
            arguments = self._sink_arguments(sink, node)
            if not arguments:
                continue
            matched = True
            for index, argument in arguments:
                for origin, path in self._eval_expression(argument).items():
                    steps = path.steps + (Step(
                        self.file, _line(node), self.symbol, "sink",
                    ),)
                    destination = (
                        "sink", sink.cwe, self.file, _line(node), chain, index,
                    )
                    _merge_into(
                        self.flows, origin, destination,
                        FlowPath(steps, path.hops + 1),
                    )
        return matched

    def _callee_targets(self, node):
        """CALLS-edge targets, refined to the method named by an attribute call."""
        raw = tuple(
            self.call_targets.get((self.record.symbol_id, _line(node)), ())
        )
        if not isinstance(node.func, ast.Attribute):
            return raw
        attribute = node.func.attr
        named = tuple(
            target for target in raw
            if self._is_method_named(target, attribute)
        )
        if named:
            return named
        resolved = self._resolve_method(node.func.value, attribute)
        return (resolved,) if resolved is not None else raw

    def _is_method_named(self, target, attribute):
        meta = self.symbols.get(target)
        return bool(meta) and meta[2] == "method" and (
            meta[1].rsplit(".", 1)[-1] == attribute
        )

    def _resolve_method(self, receiver, attribute):
        """Resolve a method call from its static receiver, or ``None``."""
        class_id = self._receiver_class_id(receiver)
        if class_id is None:
            return None
        target = f"{class_id}.{attribute}"
        return target if self._is_method_named(target, attribute) else None

    def _receiver_class_id(self, receiver):
        if isinstance(receiver, ast.Name):
            if receiver.id in {"self", "cls"} and self.record.kind == "method":
                return self.record.module + ":" + ".".join(
                    self.record.qualname.split(".")[:-1]
                )
            return self._local_class_bindings().get(receiver.id)
        if isinstance(receiver, ast.Call):
            return self._class_id_for_chain(_expr_chain(receiver.func))
        return None

    def _local_class_bindings(self):
        """Names assigned a constructor call inside this function."""
        if self._class_bindings is not None:
            return self._class_bindings
        bindings = {}
        for stmt in self._statements:
            if isinstance(stmt, ast.Assign):
                value, targets = stmt.value, stmt.targets
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                value, targets = stmt.value, [stmt.target]
            else:
                continue
            if not isinstance(value, ast.Call):
                continue
            class_id = self._class_id_for_chain(_expr_chain(value.func))
            if class_id is None:
                continue
            for target in targets:
                if isinstance(target, ast.Name):
                    bindings[target.id] = class_id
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
            callee = self.callee_flows.get(target) or {}
            method = self._callee_is_method(target)
            receiver = (
                self._eval_expression(node.func.value)
                if method and isinstance(node.func, ast.Attribute)
                else {}
            )
            arguments = self._bound_arguments(node, target, method)
            for origin, destinations in callee.items():
                if origin[0] != "param":
                    for destination, callee_path in destinations.items():
                        if destination[0] != "return":
                            continue
                        candidate = FlowPath(
                            callee_path.steps,
                            callee_path.hops + (1 if method else 0),
                        )
                        result[origin] = _merge_path(result.get(origin), candidate)
                    continue
                index = origin[1] - 1 if method else origin[1]
                caller_origins = receiver if index < 0 else arguments.get(index, {})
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
                        else:
                            _merge_into(
                                self.flows, caller_origin, destination, candidate,
                            )
        return result

    def _bound_arguments(self, node, target, method):
        """Map caller argument taint onto the callee's parameter indexes.

        Positional argument ``n`` binds to parameter ``n`` for a function and
        to parameter ``n + 1`` for a bound method, whose parameter 0 is the
        receiver. Keyword arguments bind by parameter name, falling back to
        ``**kwargs``.
        """
        offset = 1 if method else 0
        arguments = {
            index: self._eval_expression(argument)
            for index, argument in enumerate(node.args)
        }
        params, kwarg = self.param_names.get(target, ((), None))
        if not node.keywords or not params:
            return arguments
        by_name = {name: index for index, name in enumerate(params)}
        kwarg_index = by_name.get(kwarg) if kwarg is not None else None
        for keyword in node.keywords:
            origins = self._eval_expression(keyword.value)
            if not origins:
                continue
            for param_index in self._keyword_param_indexes(
                keyword, by_name, kwarg_index,
            ):
                bucket = arguments.setdefault(param_index - offset, {})
                for origin, path in origins.items():
                    bucket[origin] = _merge_path(bucket.get(origin), path)
        return arguments

    @staticmethod
    def _keyword_param_indexes(keyword, by_name, kwarg_index):
        """Callee parameter indexes a keyword argument can bind to."""
        if keyword.arg is None:
            # ``**mapping``: the names are unknown, so bind conservatively.
            return [kwarg_index] if kwarg_index is not None else list(by_name.values())
        if keyword.arg in by_name:
            return [by_name[keyword.arg]]
        if kwarg_index is not None:
            return [kwarg_index]
        return []

    def _callee_is_method(self, target):
        meta = self.symbols.get(target)
        return bool(meta) and meta[2] == "method"

    # -- statement evaluation --------------------------------------------------

    def _body_statements(self):
        collected = []

        def visit(node):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (
                    ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda,
                )):
                    continue
                if isinstance(child, ast.stmt):
                    collected.append(child)
                visit(child)

        visit(self.fn)
        return collected

    def _bind_target(self, target, origins, stmt):
        if isinstance(target, ast.Name):
            self._bind_name(target.id, origins, stmt)
            return
        for child in ast.walk(target):
            if isinstance(child, ast.Name):
                self._bind_name(child.id, origins, stmt)

    def _bind_name(self, name, origins, stmt):
        if not origins:
            return
        step = Step(self.file, _line(stmt), self.symbol, "assign")
        _merge_env(self.env, name, {
            origin: FlowPath(path.steps + (step,), path.hops)
            for origin, path in origins.items()
        })

    def _eval_statements(self, statements):
        for stmt in statements:
            if isinstance(stmt, ast.Assign):
                origins = self._eval_expression(stmt.value)
                for target in stmt.targets:
                    self._bind_target(target, origins, stmt)
            elif isinstance(stmt, ast.AnnAssign):
                if stmt.value is not None:
                    self._bind_target(stmt.target, self._eval_expression(stmt.value), stmt)
            elif isinstance(stmt, ast.AugAssign):
                origins = self._eval_expression(stmt.value)
                if isinstance(stmt.target, ast.Name):
                    _merge_env(self.env, stmt.target.id, origins)
                else:
                    self._bind_target(stmt.target, origins, stmt)
            elif isinstance(stmt, ast.Return):
                self._record_return(stmt)
            elif isinstance(stmt, ast.Expr):
                self._eval_expression(stmt.value)
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                self._bind_target(stmt.target, self._eval_expression(stmt.iter), stmt)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    origins = self._eval_expression(item.context_expr)
                    if item.optional_vars is not None:
                        self._bind_target(item.optional_vars, origins, stmt)
            elif isinstance(stmt, ast.Raise):
                self._eval_expression(stmt.exc)
                self._eval_expression(stmt.cause)
            elif isinstance(stmt, ast.Assert):
                self._eval_expression(stmt.test)
            elif isinstance(stmt, ast.If):
                self._eval_expression(stmt.test)
            elif isinstance(stmt, ast.While):
                self._eval_expression(stmt.test)
            elif isinstance(stmt, ast.Match):
                self._eval_expression(stmt.subject)

    def _record_return(self, stmt):
        if stmt.value is None:
            return
        step = Step(self.file, _line(stmt), self.symbol, "return")
        for origin, path in self._eval_expression(stmt.value).items():
            _merge_into(
                self.flows, origin, ("return",),
                FlowPath(path.steps + (step,), path.hops),
            )

    def _seed_parameters(self):
        fn = self.fn
        arguments = [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]
        for index, argument in enumerate(arguments):
            step = Step(self.file, _line(argument), self.symbol, "param")
            path = FlowPath((step,), 0)
            self.env[argument.arg] = {("param", index): path}
            if argument.annotation is not None:
                annotation = _expr_chain(argument.annotation) or ""
                if annotation.split(".")[-1] in ("Request", "HttpRequest"):
                    origin = ("source", self.file, _line(argument), argument.arg)
                    self.env[argument.arg][origin] = FlowPath(
                        (Step(self.file, _line(argument), self.symbol, "source"),), 0,
                    )

    def run(self):
        if self.fn is None:
            return {}
        self._seed_parameters()
        for _ in range(MAX_INNER_PASSES):
            before = self._environment_signature()
            self._eval_statements(self._statements)
            if self._environment_signature() == before:
                break
        return self.flows

    def _environment_signature(self):
        return repr(sorted(
            (name, sorted(origins.items()))
            for name, origins in self.env.items()
        ))


def _parse_function(source, qualname):
    tree = ast.parse(source)

    def visit(body, prefix):
        for item in body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = ".".join((*prefix, item.name))
                if name == qualname:
                    return item
                found = visit(item.body, (*prefix, item.name))
                if found is not None:
                    return found
            elif isinstance(item, ast.ClassDef):
                found = visit(item.body, (*prefix, item.name))
                if found is not None:
                    return found
        return None

    return visit(tree.body, [])


def _load_records(store):
    diagnostics = []
    modules = {}
    for row in store.rows(
        "SELECT file_path, body FROM symbols WHERE kind='module' ORDER BY file_path"
    ):
        modules.setdefault(row["file_path"], row["body"])
    parsed = {}
    for path, source in modules.items():
        try:
            parsed[path] = ast.parse(source, filename=path)
        except SyntaxError as error:
            parsed[path] = None
            diagnostics.append(Diagnostic(
                "unparseable-file", f"cannot parse {path}: {error}", path,
            ))
    records = []
    symbols = {}
    for row in store.rows(
        "SELECT symbol_id, file_path, module, qualname, kind, start_line "
        "FROM symbols WHERE kind IN ('function','method') "
        "ORDER BY file_path, start_line, symbol_id"
    ):
        symbols[row["symbol_id"]] = (
            row["file_path"], row["qualname"], row["kind"], row["start_line"],
        )
        path = row["file_path"]
        if not path.endswith(".py"):
            continue
        source = modules.get(path)
        if source is None or parsed.get(path) is None:
            continue
        try:
            fn = _parse_function(source, row["qualname"])
        except SyntaxError:
            fn = None
        if fn is None:
            diagnostics.append(Diagnostic(
                "unresolved-function",
                f"no AST definition for {row['qualname']} in {path}",
                path, row["symbol_id"],
            ))
            continue
        params, kwarg = _record_signature(fn)
        records.append(_FunctionRecord(
            symbol_id=row["symbol_id"],
            file=path,
            module=row["module"],
            qualname=row["qualname"],
            kind=row["kind"],
            line=row["start_line"],
            source=source,
            fn=fn,
            params=params,
            kwarg=kwarg,
        ))
    call_targets = {}
    for row in store.rows(
        "SELECT source_id, target_id, line FROM edges WHERE kind='CALLS' "
        "ORDER BY source_id, line, target_id"
    ):
        key = (row["source_id"], row["line"])
        call_targets.setdefault(key, [])
        if row["target_id"] not in call_targets[key]:
            call_targets[key].append(row["target_id"])
    opaque_reasons = _opaque_reasons(records, diagnostics)
    return _StoreRecords(
        functions=tuple(records),
        symbols=symbols,
        call_targets={key: tuple(value) for key, value in call_targets.items()},
        diagnostics=tuple(diagnostics),
        opaque_reasons=opaque_reasons,
    )


def _without_local_imports(source):
    """Replace import statements with ``pass``, keeping line numbers.

    The taint analyzer treats a function-local ``import x`` as binding a clean
    module name, but the intraprocedural flow engine used as the support gate
    rejects Import/ImportFrom outright. Web handlers import inside the function
    all the time, so blanking them here keeps those functions analyzable.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source
    lines = source.splitlines(keepends=True)
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            first = node.lineno - 1
            line = lines[first]
            indent = line[: len(line) - len(line.lstrip())]
            if line.strip().startswith(("import ", "from ")) and ";" not in line:
                lines[first] = f"{indent}pass\n"
                for index in range(first + 1, node.end_lineno):
                    lines[index] = "\n"
    return "".join(lines)


def _check_supported(record, diagnostics):
    """Return ``(supported, reason)`` using the existing flow engine's rules."""
    try:
        analyze_flow(_without_local_imports(record.source), record.qualname, path=record.file)
    except UnsupportedFlowError as error:
        diagnostics.append(Diagnostic(
            "opaque-function", str(error), record.file, record.symbol_id,
        ))
        return False, str(error)
    except (FlowQueryError, SyntaxError) as error:
        diagnostics.append(Diagnostic(
            "unanalyzable-function", str(error), record.file, record.symbol_id,
        ))
        return False, str(error)
    return True, ""


def _function_params(fn):
    """Parameter names in binding order, including ``*args`` and ``**kwargs``."""
    arguments = fn.args
    names = [
        argument.arg
        for argument in [
            *arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs,
        ]
    ]
    names.extend(
        argument.arg
        for argument in (arguments.vararg, arguments.kwarg)
        if argument is not None
    )
    return tuple(names)


def _record_signature(fn):
    """``(params, kwargs_name)`` for a Python function AST."""
    return _function_params(fn), (
        fn.args.kwarg.arg if fn.args.kwarg is not None else None
    )


def _opaque_reasons(records, diagnostics):
    """Validate each record with the flow engine and collect opaque reasons."""
    reasons = {}
    for record in records:
        supported, reason = _check_supported(record, diagnostics)
        if not supported:
            reasons[record.symbol_id] = reason
    return reasons


def _summarize(records, opaque_reasons):
    summaries = {}
    for record in records:
        if not record.fn:
            continue
        params = record.params
        opaque = record.symbol_id in opaque_reasons
        flows = {}
        if opaque:
            param_step = Step(record.file, record.line, record.qualname, "param")
            return_step = Step(record.file, record.line, record.qualname, "return")
            for index in range(len(params)):
                _merge_into(
                    flows, ("param", index), ("return",),
                    FlowPath((param_step, return_step), 0),
                )
        summaries[record.symbol_id] = FunctionSummary(
            symbol_id=record.symbol_id,
            file=record.file,
            line=record.line,
            qualname=record.qualname,
            params=params,
            opaque=opaque,
            flows=flows,
        )
    return summaries


def _flows_from(summaries):
    return {symbol_id: summary.flows for symbol_id, summary in summaries.items()}


def _summary_signature(summaries):
    parts = []
    for symbol_id in sorted(summaries):
        summary = summaries[symbol_id]
        parts.append(symbol_id)
        parts.append(repr(sorted(
            (origin, sorted(destinations.items()))
            for origin, destinations in summary.flows.items()
        )))
    return "\x00".join(parts)


def _run_fixed_point(records, spec, call_targets, symbols, opaque_reasons,
                     analyzer_factory=None):
    factory = analyzer_factory or _FunctionAnalyzer
    summaries = _summarize(records, opaque_reasons)
    param_names = {
        record.symbol_id: (record.params, record.kwarg)
        for record in records
        if record.fn is not None
    }
    callee_flows = _flows_from(summaries)
    iterations = 0
    capped = False
    for iteration in range(1, MAX_ITERATIONS + 1):
        iterations = iteration
        next_summaries = {}
        for record in records:
            existing = summaries.get(record.symbol_id)
            if existing is None:
                continue
            if existing.opaque:
                next_summaries[record.symbol_id] = existing
                continue
            analyzer = factory(
                spec, record, call_targets, callee_flows, symbols, param_names,
            )
            next_summaries[record.symbol_id] = FunctionSummary(
                symbol_id=existing.symbol_id,
                file=existing.file,
                line=existing.line,
                qualname=existing.qualname,
                params=existing.params,
                opaque=False,
                flows=analyzer.run(),
            )
        stable = _summary_signature(next_summaries) == _summary_signature(summaries)
        summaries = next_summaries
        callee_flows = _flows_from(summaries)
        if stable:
            break
    else:
        capped = True
    return summaries, iterations, capped


def _finding_key(finding):
    return (
        finding.cwe,
        finding.sink_file,
        finding.sink_line,
        finding.sink_call,
        finding.sink_arg_index,
        finding.source_file,
        finding.source_line,
        finding.source_expr,
        finding.hops,
        repr(finding.steps),
    )


def _collect_findings(summaries, anchor_file, anchor_qualname):
    unique = {}
    for summary in summaries.values():
        for origin, destinations in summary.flows.items():
            if origin[0] != "source":
                continue
            for destination, path in destinations.items():
                if destination[0] != "sink":
                    continue
                _, cwe, sink_file, sink_line, sink_call, sink_arg = destination
                source_file, source_line, source_expr = origin[1], origin[2], origin[3]
                if anchor_qualname is not None:
                    first = path.steps[0] if path.steps else None
                    if (
                        first is None
                        or first.file != anchor_file
                        or first.symbol != anchor_qualname
                    ):
                        continue
                finding = Finding(
                    cwe=cwe,
                    rule="taint",
                    source_file=source_file,
                    source_line=source_line,
                    source_expr=source_expr,
                    sink_file=sink_file,
                    sink_line=sink_line,
                    sink_arg_index=sink_arg,
                    sink_call=sink_call,
                    steps=path.steps,
                    hops=path.hops,
                )
                unique.setdefault(_finding_key(finding), finding)
    return sorted(unique.values(), key=_finding_key)


def _resolve_spec(spec):
    if spec is None:
        return default_spec("python")
    if isinstance(spec, TaintSpec):
        return spec
    if isinstance(spec, dict):
        language = spec.get("language", "python")
        return merge_spec(default_spec(language), _spec_from_mapping(spec))
    name = str(spec)
    if name in spec_language_names():
        return default_spec(name)
    return load_spec(name)


@dataclass(frozen=True)
class TaintProvider:
    """Extension point for a per-language taint provider.

    A provider owns one language's source/sink matching and summary
    composition. Only the Python provider ships today; TypeScript, JavaScript,
    and Java providers register here with the same ``analyze`` contract.
    """

    language: str
    extensions: tuple[str, ...]
    analyze: Callable


_PROVIDERS = {}


def register_taint_provider(provider):
    """Register (or replace) a language provider keyed by ``provider.language``."""
    _PROVIDERS[provider.language] = provider


def taint_providers():
    """Return the registered provider table keyed by language."""
    return dict(_PROVIDERS)


def query_taint(store, *, spec=None, from_anchor=None, sink_cwe=None,
                max_depth=4, max_paths=50):
    """Track taint from sources to sinks across the indexed snapshot."""
    if max_depth < 0:
        raise TaintSpecError("max_depth must be non-negative")
    if max_paths < 1:
        raise TaintSpecError("max_paths must be at least 1")
    resolved_spec = _resolve_spec(spec)
    provider = _PROVIDERS.get(resolved_spec.language)
    if provider is None:
        raise TaintSpecError(
            f"no taint provider registered for language {resolved_spec.language!r}"
        )
    return provider.analyze(
        store, resolved_spec,
        from_anchor=from_anchor, sink_cwe=sink_cwe,
        max_depth=max_depth, max_paths=max_paths,
    )


def _run_provider_analysis(store, resolved_spec, loader, analyzer_factory,
                           *, from_anchor=None, sink_cwe=None,
                           max_depth=4, max_paths=50):
    """Shared report pipeline: load records, iterate summaries, select findings."""
    with store.read_snapshot():
        anchor_file = anchor_qualname = None
        if from_anchor is not None:
            row = _anchor(store, from_anchor)
            anchor_file, anchor_qualname = row["file_path"], row["qualname"]
        records = loader(store)
        diagnostics = list(records.diagnostics)
        opaque_reasons = records.opaque_reasons
        summaries, iterations, capped = _run_fixed_point(
            records.functions, resolved_spec, records.call_targets,
            records.symbols, opaque_reasons, analyzer_factory,
        )
        query = TaintQuery(
            from_anchor=from_anchor,
            sink_cwe=sink_cwe,
            max_depth=max_depth,
            max_paths=max_paths,
        )
        findings = _collect_findings(summaries, anchor_file, anchor_qualname)
        selected = [
            finding
            for finding in findings
            if finding.hops <= max_depth
            and (sink_cwe is None or finding.cwe == sink_cwe)
        ]
        truncated = max(0, len(selected) - max_paths)
        selected = tuple(selected[:max_paths])
        opaque = tuple(
            OpaqueFunction(
                symbol_id=record.symbol_id,
                file=record.file,
                line=record.line,
                reason=opaque_reasons[record.symbol_id],
            )
            for record in records.functions
            if record.symbol_id in opaque_reasons
        )
        return TaintReport(
            language=resolved_spec.language,
            query=query,
            findings=selected,
            diagnostics=TaintDiagnostics(
                opaque_functions=opaque,
                messages=tuple(diagnostics),
                iterations=iterations,
                iteration_cap=MAX_ITERATIONS if capped else None,
                truncated_findings=truncated,
            ),
            stats=TaintStats(
                functions_analyzed=len(summaries),
                opaque_functions=len(opaque),
                findings=len(selected),
            ),
        )


def _analyze_python(store, resolved_spec, *, from_anchor=None, sink_cwe=None,
                    max_depth=4, max_paths=50):
    return _run_provider_analysis(
        store, resolved_spec, _load_records, _FunctionAnalyzer,
        from_anchor=from_anchor, sink_cwe=sink_cwe,
        max_depth=max_depth, max_paths=max_paths,
    )


def render_taint_markdown(report):
    """Render a compact, deterministic Markdown view of a taint report."""
    lines = [
        f"# Taint findings ({len(report.findings)})",
        "",
        f"- schema: `{_schema_for(report.language)}`",
        f"- language: {report.language}",
        f"- functions analyzed: {report.stats.functions_analyzed}",
        f"- opaque functions: {report.stats.opaque_functions}",
    ]
    if report.query.sink_cwe:
        lines.append(f"- sink filter: {report.query.sink_cwe}")
    lines.append("")
    if not report.findings:
        lines.append("No taint findings.")
    for finding in report.findings:
        lines.append(
            f"## {finding.cwe} at {finding.sink_file}:{finding.sink_line} "
            f"({finding.sink_call})"
        )
        lines.append("")
        lines.append(
            f"- source: `{finding.source_expr}` at "
            f"{finding.source_file}:{finding.source_line}"
        )
        lines.append(f"- hops: {finding.hops}")
        for step in finding.steps:
            lines.append(
                f"  - {step.kind}: {step.file}:{step.line} `{step.symbol}`"
            )
        lines.append("")
    if report.diagnostics.opaque_functions:
        lines.append("## Diagnostics")
        lines.append("")
        for entry in report.diagnostics.opaque_functions:
            lines.append(
                f"- opaque: `{entry.symbol_id}` ({entry.file}:{entry.line}): "
                f"{entry.reason}"
            )
    if report.diagnostics.iteration_cap is not None:
        lines.append(
            "- iteration cap reached: summaries may be incomplete "
            f"({report.diagnostics.iteration_cap} iterations)"
        )
    return "\n".join(lines) + "\n"


register_taint_provider(TaintProvider("python", (".py",), _analyze_python))

# Importing the TypeScript/JS provider registers its two languages. Kept at
# the bottom so the shared names above are defined before that module imports.
from . import taint_ts as _taint_ts  # noqa: E402,F401  # type: ignore
