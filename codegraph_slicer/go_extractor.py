"""Static Tree-sitter extractor for Go source files (.go)."""

import hashlib
from collections import defaultdict
from pathlib import PurePosixPath

from .ast_extractor import MODULE_END, Edge, FileAnalysis, Symbol, is_test_path
from .treesitter_support import (
    binary_logic,
    build_brace_skeleton,
    child_of_type,
    compute_complexity,
    end_line,
    node_text,
    parse_tree,
    scoped_descendants,
    signature_before_body,
    split_source_lines,
    start_line,
)

_GO_TYPE_DECL_NODES = {"type_declaration"}
_GO_FUNC_NODES = {"function_declaration", "method_declaration", "func_literal"}
_GO_DECISIONS = {
    "if_statement",
    "for_statement",
    "expression_case",
    "type_case",
    "communication_case",
    "select_statement",
}
_GO_BUILTIN_TYPES = {
    "bool", "byte", "complex64", "complex128", "error", "float32", "float64",
    "int", "int8", "int16", "int32", "int64", "rune", "string", "uint",
    "uint8", "uint16", "uint32", "uint64", "uintptr", "any", "comparable", "nil",
}
_GO_BUILTIN_FUNCS = {
    "append", "cap", "clear", "close", "complex", "copy", "delete", "imag",
    "len", "make", "max", "min", "new", "panic", "print", "println", "real",
    "recover",
}


def _is_go_decision(node) -> bool:
    return node.type in _GO_DECISIONS or binary_logic(node)


def _skip_go_nested(node) -> bool:
    return node.type in _GO_FUNC_NODES


def _go_in_repo(import_path: str, go_modules: dict[str, str] | None) -> bool:
    if not go_modules:
        # Without go.mod the best signal is Go's convention that standard-library
        # paths have no dot in their first segment.
        return "." in import_path.split("/", 1)[0]
    return any(
        import_path == module or import_path.startswith(module + "/")
        for module in go_modules.values()
    )


def _nearest_go_module_dir(directory: str, go_modules: dict[str, str]) -> str | None:
    """Deepest go.mod directory in ``go_modules`` at or above ``directory``."""
    best: str | None = None
    for base in go_modules:
        if base and directory != base and not directory.startswith(base + "/"):
            continue
        if best is None or len(base) > len(best):
            best = base
    return best


def go_module_name(
    path: str,
    go_modules: dict[str, str] | str | None = None,
) -> str:
    # A bare string is the legacy single-module form.
    modules = {"": go_modules} if isinstance(go_modules, str) else (go_modules or {})
    # go.mod keys are repo-root-relative, so the path must be too. Never strip a
    # Python source_root here: Go module ids must not depend on the Python layout.
    directory = PurePosixPath(path).parent.as_posix()
    if directory == ".":
        directory = ""
    base = _nearest_go_module_dir(directory, modules)
    if base is not None:
        sub = directory[len(base):].lstrip("/") if base else directory
        module = modules[base]
        return f"{module}/{sub}" if sub else module
    # Without go.mod, keep distinct directories apart: x/util and y/util must
    # not both collapse to the parent directory name "util".
    return directory or PurePosixPath(path).stem


_GO_STRING_LITERALS = {"interpreted_string_literal", "raw_string_literal"}
_GO_STRING_CONTENTS = {
    "interpreted_string_literal_content",
    "raw_string_literal_content",
}


def _go_string_value(data: bytes, node) -> str | None:
    if node is None or node.type not in _GO_STRING_LITERALS:
        return None
    parts = [
        node_text(data, c) for c in node.children if c.type in _GO_STRING_CONTENTS
    ]
    if parts:
        return "".join(parts)
    raw = node_text(data, node)
    return raw[1:-1] if len(raw) >= 2 else raw


def _go_name_qualified(data: bytes, node) -> str | None:
    pkg = node.child_by_field_name("package")
    name = node.child_by_field_name("name")
    if pkg is None or name is None:
        return None
    return f"{node_text(data, pkg)}.{node_text(data, name)}"


def _go_name_generic(data: bytes, node) -> str | None:
    return _go_base_name(data, node.child_by_field_name("type"))


def _go_name_pointer(data: bytes, node) -> str | None:
    for child in node.children:
        if child.type == "*":
            continue
        found = _go_base_name(data, child)
        if found is not None:
            return found
    return None


def _go_name_element(data: bytes, node) -> str | None:
    return _go_base_name(data, node.child_by_field_name("element"))


def _go_name_channel(data: bytes, node) -> str | None:
    for child in node.children:
        if child.type not in {"chan", "<-"}:
            found = _go_base_name(data, child)
            if found is not None:
                return found
    return None


def _go_name_map(data: bytes, node) -> str | None:
    return _go_base_name(data, node.child_by_field_name("value"))


_GO_TYPE_NAME_HANDLERS = {
    "qualified_type": _go_name_qualified,
    "generic_type": _go_name_generic,
    "pointer_type": _go_name_pointer,
    "parenthesized_type": _go_name_pointer,
    "negated_type": _go_name_pointer,
    "slice_type": _go_name_element,
    "array_type": _go_name_element,
    "channel_type": _go_name_channel,
    "map_type": _go_name_map,
    "type_assertion_expression": _go_name_generic,
    "type_instantiation_expression": _go_name_generic,
}


def _go_base_name(data: bytes, node) -> str | None:
    """Base type name, with package qualifier; pointers, slices and maps unwrap."""
    if node is None:
        return None
    if node.type == "type_identifier":
        return node_text(data, node)
    handler = _GO_TYPE_NAME_HANDLERS.get(node.type)
    return handler(data, node) if handler is not None else None


def _go_resolve_type(
    raw: str | None, module: str, imports: dict[str, str],
    go_modules: dict[str, str] | None,
) -> str | None:
    if not raw or raw in _GO_BUILTIN_TYPES:
        return None
    if "." in raw:
        pkg, name = raw.split(".", 1)
        import_path = imports.get(pkg)
        if import_path and _go_in_repo(import_path, go_modules):
            return f"{import_path}:{name}"
        return None
    return f"{module}:{raw}"


class _GoContext:
    def __init__(
        self,
        data: bytes,
        module: str,
        go_modules: dict[str, str] | None,
        imports: dict[str, str],
        type_field_maps: dict[str, dict[str, str]],
        type_names: set[str],
        func_returns: dict[str, str],
        method_returns: dict[tuple[str, str], str],
        local_types: dict[str, str],
        field_types: dict[str, str],
        in_test: bool = False,
    ):
        self.data = data
        self.module = module
        self.go_modules = go_modules
        self.imports = imports
        self.type_field_maps = type_field_maps
        self.type_names = type_names
        self.func_returns = func_returns
        self.method_returns = method_returns
        self.local_types = local_types
        self.field_types = field_types
        self.in_test = in_test

    def resolve(self, raw: str | None) -> str | None:
        return _go_resolve_type(raw, self.module, self.imports, self.go_modules)

    def field_map(self, raw: str | None) -> dict[str, str] | None:
        if not raw:
            return None
        return self.type_field_maps.get(raw) or self.type_field_maps.get(
            raw.rsplit(".", 1)[-1]
        )

    def child(self, local_types: dict[str, str] | None = None) -> "_GoContext":
        return _GoContext(
            self.data, self.module, self.go_modules, self.imports,
            self.type_field_maps, self.type_names, self.func_returns,
            self.method_returns,
            self.local_types if local_types is None else local_types,
            self.field_types, self.in_test,
        )


def _go_emit_call(edges: list, owner_sid: str, target: str, line: int, ctx) -> None:
    edges.append(Edge(owner_sid, target, "CALLS", line))
    if ctx.in_test:
        edges.append(Edge(owner_sid, target, "TESTS", line))


def _go_field_map_for(data: bytes, struct_type) -> dict[str, str]:
    out: dict[str, str] = {}
    body = child_of_type(struct_type, "field_declaration_list")
    if body is None:
        return out
    for field in body.children:
        if field.type != "field_declaration":
            continue
        raw = _go_base_name(data, field.child_by_field_name("type"))
        if raw is None:
            continue
        names = [
            node_text(data, child)
            for child in field.children
            if child.type == "field_identifier"
        ]
        if not names:
            names = [raw.rsplit(".", 1)[-1]]
        for name in names:
            out[name] = raw
    return out


def _go_known_type(ctx, name, *mappings):
    for mapping in mappings:
        if name in mapping:
            return mapping[name]
    return name if name in ctx.type_names else None


def _type_of_ident(expr, ctx, depth):
    name = node_text(ctx.data, expr)
    return _go_known_type(ctx, name, ctx.local_types, ctx.field_types)


def _type_of_selector(expr, ctx, depth):
    operand = expr.child_by_field_name("operand")
    field = expr.child_by_field_name("field")
    if operand is None or field is None:
        return None
    operand_type = _go_expr_type(operand, ctx, depth + 1)
    field_map = ctx.field_map(operand_type)
    return None if field_map is None else field_map.get(node_text(ctx.data, field))


def _type_of_unary(expr, ctx, depth):
    return _go_expr_type(expr.child_by_field_name("operand"), ctx, depth + 1)


def _type_of_composite(expr, ctx, depth):
    return _go_base_name(ctx.data, expr.child_by_field_name("type"))


def _type_of_ident_call(function, ctx):
    name = node_text(ctx.data, function)
    return _go_known_type(ctx, name, ctx.func_returns)


def _type_of_method_call(function, ctx, depth):
    operand = function.child_by_field_name("operand")
    field = function.child_by_field_name("field")
    if operand is None or field is None:
        return None
    if operand.type == "identifier" and node_text(ctx.data, operand) in ctx.imports:
        return None
    operand_type = _go_expr_type(operand, ctx, depth + 1)
    if operand_type is None:
        return None
    key = (operand_type.rsplit(".", 1)[-1], node_text(ctx.data, field))
    return ctx.method_returns.get(key)


def _type_of_call(expr, ctx, depth):
    function = expr.child_by_field_name("function")
    if function is None:
        return None
    if function.type == "identifier":
        return _type_of_ident_call(function, ctx)
    if function.type != "selector_expression":
        return None
    return _type_of_method_call(function, ctx, depth)


def _type_of_index(expr, ctx, depth):
    return _go_expr_type(expr.child_by_field_name("operand"), ctx, depth + 1)


def _type_of_assertion(expr, ctx, depth):
    return _go_base_name(ctx.data, expr.child_by_field_name("type"))


_GO_EXPR_TYPE_HANDLERS = {
    "identifier": _type_of_ident,
    "selector_expression": _type_of_selector,
    "unary_expression": _type_of_unary,
    "composite_literal": _type_of_composite,
    "call_expression": _type_of_call,
    "index_expression": _type_of_index,
    "slice_expression": _type_of_index,
    "type_assertion_expression": _type_of_assertion,
    "type_instantiation_expression": _type_of_assertion,
}


def _go_expr_type(expr, ctx: _GoContext, depth: int = 0) -> str | None:
    """Best-effort Go type-name of an expression; None when it cannot be known."""
    if expr is None or depth > 32:
        return None
    handler = _GO_EXPR_TYPE_HANDLERS.get(expr.type)
    return handler(expr, ctx, depth) if handler is not None else None


def _go_expr_owner(expr, ctx: _GoContext) -> tuple[str | None, dict[str, str] | None]:
    raw = _go_expr_type(expr, ctx)
    if raw is None:
        return None, None
    return ctx.resolve(raw), ctx.field_map(raw)


def _go_write_target_ids(desc) -> set[int]:
    if desc.type not in {"assignment_statement", "short_var_declaration"}:
        return set() if desc.type != "inc_statement" else {n.id for n in desc.children}
    left = desc.child_by_field_name("left")
    return {child.id for child in left.children if child.type != ","} if left else set()


def _go_is_call_callee(node) -> bool:
    parent = node.parent
    if parent is None or parent.type != "call_expression":
        return False
    function = parent.child_by_field_name("function")
    return function is not None and function.id == node.id


def _go_deferred_read(operand, field_name, ctx, line):
    raw = _go_expr_type(operand, ctx)
    if raw is None or raw.startswith("__ret__"):
        return None
    return (f"__fieldof__{ctx.resolve(raw)}~{field_name}", line)


def _go_selector_read_parts(node, ctx: _GoContext):
    operand = node.child_by_field_name("operand")
    field = node.child_by_field_name("field")
    if operand is None or field is None:
        return None
    if operand.type == "identifier" and node_text(ctx.data, operand) in ctx.imports:
        return None
    return operand, field


def _go_read_edge_for_node(node, write_ids, ctx: _GoContext):
    if node.type != "selector_expression" or node.id in write_ids:
        return None
    if _go_is_call_callee(node):
        return None
    parts = _go_selector_read_parts(node, ctx)
    if parts is None:
        return None
    operand, field = parts
    owner_sid, field_map = _go_expr_owner(operand, ctx)
    field_name = node_text(ctx.data, field)
    if owner_sid is None:
        return _go_deferred_read(operand, field_name, ctx, start_line(node))
    if field_map is not None and field_name not in field_map:
        return None
    return (f"{owner_sid}.{field_name}", start_line(node))


def _go_read_edges(root_expr, owner_sid: str, ctx: _GoContext) -> list:
    write_ids: set[int] = set()
    for desc in scoped_descendants(root_expr, _GO_TYPE_DECL_NODES):
        write_ids |= _go_write_target_ids(desc)
    out = []
    for desc in scoped_descendants(root_expr, _GO_TYPE_DECL_NODES):
        found = _go_read_edge_for_node(desc, write_ids, ctx)
        if found is not None:
            out.append(Edge(owner_sid, found[0], "READS", found[1]))
    return out


def _emit_uses_type(owner_sid: str, node, ctx: _GoContext, edges: list) -> None:
    target = ctx.resolve(_go_base_name(ctx.data, node))
    if target is not None:
        edges.append(Edge(owner_sid, target, "USES_TYPE", start_line(node)))


def _emit_params_uses(owner_sid: str, params_node, ctx: _GoContext, edges: list) -> None:
    if params_node is None:
        return
    for param in params_node.children:
        if param.type in {"parameter_declaration", "variadic_parameter_declaration"}:
            _emit_uses_type(owner_sid, param.child_by_field_name("type"), ctx, edges)


def _bind_params(params_node, ctx: _GoContext) -> None:
    if params_node is None:
        return
    for param in params_node.children:
        if param.type not in {"parameter_declaration", "variadic_parameter_declaration"}:
            continue
        raw = _go_base_name(ctx.data, param.child_by_field_name("type")) or "?"
        for child in param.children:
            if child.type == "identifier":
                ctx.local_types[node_text(ctx.data, child)] = raw


def _go_decl_composite(decl, ctx):
    return _go_base_name(ctx.data, decl.child_by_field_name("type"))


def _go_decl_unary(decl, ctx):
    return _go_decl_type(decl.child_by_field_name("operand"), ctx)


def _go_decl_selector_call(function, ctx):
    operand = function.child_by_field_name("operand")
    field = function.child_by_field_name("field")
    if operand is None or field is None or operand.type != "identifier":
        return None
    import_path = ctx.imports.get(node_text(ctx.data, operand))
    if import_path is None or not _go_in_repo(import_path, ctx.go_modules):
        return None
    return f"__ret__{import_path}{MODULE_END}{node_text(ctx.data, field)}"


def _go_decl_ident_call(function, ctx):
    name = node_text(ctx.data, function)
    if name in ctx.local_types or name in _GO_BUILTIN_FUNCS or name in _GO_BUILTIN_TYPES:
        return ctx.local_types.get(name)
    return f"__ret__{ctx.module}:{name}"


def _go_decl_call(decl, ctx):
    raw = _go_expr_type(decl, ctx)
    if raw is not None:
        return raw
    function = decl.child_by_field_name("function")
    if function is None:
        return None
    if function.type == "selector_expression":
        return _go_decl_selector_call(function, ctx)
    if function.type != "identifier":
        return None
    return _go_decl_ident_call(function, ctx)


def _go_decl_index(decl, ctx):
    return _go_expr_type(decl.child_by_field_name("operand"), ctx)


_GO_DECL_TYPE_HANDLERS = {
    "composite_literal": _go_decl_composite,
    "unary_expression": _go_decl_unary,
    "call_expression": _go_decl_call,
    "index_expression": _go_decl_index,
    "type_assertion_expression": _go_decl_composite,
}


def _go_decl_type(decl, ctx: _GoContext) -> str | None:
    if decl is None:
        return None
    if decl.type == "identifier":
        return ctx.local_types.get(node_text(ctx.data, decl))
    handler = _GO_DECL_TYPE_HANDLERS.get(decl.type)
    return handler(decl, ctx) if handler is not None else None


def _split_list(node) -> list:
    return [] if node is None else [c for c in node.children if c.type != ","]


def _bind_short_var(desc, ctx: _GoContext) -> None:
    names = [
        c for c in _split_list(desc.child_by_field_name("left"))
        if c.type == "identifier"
    ]
    values = _split_list(desc.child_by_field_name("right"))
    for idx, name in enumerate(names):
        value = values[idx] if idx < len(values) else None
        ctx.local_types[node_text(ctx.data, name)] = _go_decl_type(value, ctx) or "?"


def _bind_var_spec(spec, idx_names, declared, ctx, owner_sid, edges) -> None:
    if declared is not None:
        _emit_uses_type(owner_sid, spec.child_by_field_name("type"), ctx, edges)
    values = _split_list(spec.child_by_field_name("value"))
    for idx, name in enumerate(idx_names):
        raw = declared or _go_decl_type(
            values[idx] if idx < len(values) else None, ctx
        )
        ctx.local_types[node_text(ctx.data, name)] = raw or "?"


def _specs_of(node, spec_type: str, list_type: str) -> list:
    specs: list = []
    for child in node.children:
        if child.type == spec_type:
            specs.append(child)
        elif child.type == list_type:
            specs.extend(c for c in child.children if c.type == spec_type)
    return specs


def _bind_var_declaration(desc, owner_sid, ctx, edges) -> None:
    for spec in _specs_of(desc, "var_spec", "var_spec_list"):
        declared = _go_base_name(ctx.data, spec.child_by_field_name("type"))
        names = [c for c in spec.children if c.type == "identifier"]
        _bind_var_spec(spec, names, declared, ctx, owner_sid, edges)


def _bind_range_clause(desc, ctx: _GoContext) -> None:
    iterable_type = _go_expr_type(desc.child_by_field_name("right"), ctx)
    if iterable_type is None:
        return
    for name in _split_list(desc.child_by_field_name("left")):
        if name.type == "identifier":
            ctx.local_types[node_text(ctx.data, name)] = iterable_type


def _emit_composite_call(desc, owner_sid, ctx, edges) -> None:
    target = ctx.resolve(_go_base_name(ctx.data, desc.child_by_field_name("type")))
    if target is not None:
        _go_emit_call(edges, owner_sid, target, start_line(desc), ctx)


def _scan_func_literal(desc, owner_sid, ctx, edges) -> None:
    params = desc.child_by_field_name("parameters")
    _emit_params_uses(owner_sid, params, ctx, edges)
    body = desc.child_by_field_name("body")
    if body is None:
        return
    inner = ctx.child(dict(ctx.local_types))
    _bind_params(params, inner)
    _scan_go_expressions(body, owner_sid, inner, edges)


def _scan_go_node(desc, owner_sid, ctx, edges) -> None:
    if desc.type in {"short_var_declaration", "range_clause"}:
        _bind_short_var(desc, ctx) if desc.type == "short_var_declaration" else _bind_range_clause(desc, ctx)
    elif desc.type == "var_declaration":
        _bind_var_declaration(desc, owner_sid, ctx, edges)
    elif desc.type == "composite_literal":
        _emit_composite_call(desc, owner_sid, ctx, edges)
    elif desc.type == "call_expression":
        _handle_go_call(desc, owner_sid, ctx, edges)
    elif desc.type == "func_literal":
        _scan_func_literal(desc, owner_sid, ctx, edges)


def _scan_go_expressions(root_expr, owner_sid: str, ctx: _GoContext, edges: list) -> None:
    """Emit CALLS for one function or method body; bind local variable types."""
    for desc in scoped_descendants(root_expr, _GO_FUNC_NODES, {"func_literal"}):
        if desc.type != "func_literal" or desc.id == root_expr.id:
            _scan_go_node(desc, owner_sid, ctx, edges)


def _emit_ident_call(function, owner_sid, ctx, edges, line) -> None:
    name = node_text(ctx.data, function)
    if name in _GO_BUILTIN_FUNCS or name in _GO_BUILTIN_TYPES:
        return
    _go_emit_call(edges, owner_sid, f"{ctx.module}:{name}", line, ctx)


def _selector_call_target(operand, field, ctx) -> str | None:
    data = ctx.data
    name = node_text(data, field)
    if operand.type == "identifier" and node_text(data, operand) in ctx.imports:
        import_path = ctx.imports[node_text(data, operand)]
        if not _go_in_repo(import_path, ctx.go_modules):
            return None
        return f"{import_path}{MODULE_END}{name}"
    operand_type = _go_expr_type(operand, ctx)
    if operand_type is not None and operand_type.startswith("__ret__"):
        return None
    target = ctx.resolve(operand_type)
    return None if target is None else f"{target}.{name}"


def _emit_deferred_call(operand, field, owner_sid, ctx, edges, line) -> None:
    operand_type = _go_expr_type(operand, ctx)
    if operand_type is None or not operand_type.startswith("__ret__"):
        return
    target = operand_type[len("__ret__") :]
    edges.append(
        Edge(
            owner_sid,
            f"RET\t{target}\t{node_text(ctx.data, field)}\t",
            "DEFERRED_CALL",
            line,
        )
    )


def _handle_go_call(call_node, owner_sid: str, ctx: _GoContext, edges: list) -> None:
    line = start_line(call_node)
    function = call_node.child_by_field_name("function")
    if function is None:
        return
    if function.type == "identifier":
        _emit_ident_call(function, owner_sid, ctx, edges, line)
        return
    if function.type != "selector_expression":
        return
    operand = function.child_by_field_name("operand")
    field = function.child_by_field_name("field")
    if operand is None or field is None:
        return
    target = _selector_call_target(operand, field, ctx)
    if target is not None:
        _go_emit_call(edges, owner_sid, target, line, ctx)
    else:
        _emit_deferred_call(operand, field, owner_sid, ctx, edges, line)


def _type_symbol_for_spec(data: bytes, spec, module: str, lines) -> Symbol | None:
    name_node = spec.child_by_field_name("name") or child_of_type(
        spec, "type_identifier"
    )
    if name_node is None:
        return None
    type_name = node_text(data, name_node)
    type_node = spec.child_by_field_name("type")
    s_line = start_line(spec)
    e_line = end_line(spec)
    if type_node is not None and type_node.type == "struct_type":
        sig = f"type {type_name} struct"
    elif type_node is not None and type_node.type == "interface_type":
        sig = f"type {type_name} interface"
    else:
        sig = " ".join(
            line.strip() for line in node_text(data, spec).splitlines() if line.strip()
        )
    return Symbol(
        f"{module}:{type_name}", "class", sig,
        "\n".join(lines[s_line - 1 : e_line]), s_line, e_line, 1,
    )


def _type_spec_node(spec):
    return spec.type in {"type_spec", "type_alias"}


def _go_type_symbols(data: bytes, root, module: str, lines):
    symbols: list = []
    type_field_maps: dict[str, dict[str, str]] = {}
    type_names: set[str] = set()
    for top in root.children:
        if top.type != "type_declaration":
            continue
        for spec in top.children:
            if not _type_spec_node(spec):
                continue
            symbol = _type_symbol_for_spec(data, spec, module, lines)
            if symbol is None:
                continue
            symbols.append(symbol)
            name_node = spec.child_by_field_name("name") or child_of_type(
                spec, "type_identifier"
            )
            type_name = node_text(data, name_node)
            type_names.add(type_name)
            type_node = spec.child_by_field_name("type")
            if type_node is not None and type_node.type == "struct_type":
                type_field_maps[type_name] = _go_field_map_for(data, type_node)
    return symbols, type_field_maps, type_names


def _field_symbols_for_decl(data, field, class_sid, lines) -> list[Symbol]:
    s_line = start_line(field)
    e_line = end_line(field)
    body_text = "\n".join(lines[s_line - 1 : e_line])
    sig = signature_before_body(data, field, None)
    raw = _go_base_name(data, field.child_by_field_name("type"))
    names = [
        node_text(data, child)
        for child in field.children
        if child.type == "field_identifier"
    ]
    if not names and raw is not None:
        names = [raw.rsplit(".", 1)[-1]]
    return [
        Symbol(f"{class_sid}.{fname}", "field", sig, body_text, s_line, e_line, 1)
        for fname in names
    ]


def _type_spec_parts(spec, node_type):
    if spec.type != "type_spec":
        return None
    name_node = spec.child_by_field_name("name")
    type_node = spec.child_by_field_name("type")
    if name_node is None or type_node is None or type_node.type != node_type:
        return None
    return name_node, type_node


def _go_field_symbols(data: bytes, root, module: str, lines) -> list[Symbol]:
    out: list[Symbol] = []
    for top in root.children:
        if top.type != "type_declaration":
            continue
        for spec in top.children:
            parts = _type_spec_parts(spec, "struct_type")
            if parts is None:
                continue
            class_sid = f"{module}:{node_text(data, parts[0])}"
            body = child_of_type(parts[1], "field_declaration_list")
            for field in body.children if body is not None else ():
                if field.type == "field_declaration":
                    out.extend(_field_symbols_for_decl(data, field, class_sid, lines))
    return out


def _interface_method_symbol(data, member, iface_sid, ctx, edges, lines):
    name_node = member.child_by_field_name("name") or child_of_type(
        member, "field_identifier"
    )
    if name_node is None:
        return None
    msid = f"{iface_sid}.{node_text(data, name_node)}"
    s_line = start_line(member)
    e_line = end_line(member)
    sig = " ".join(
        line.strip() for line in node_text(data, member).splitlines() if line.strip()
    )
    _emit_params_uses(msid, member.child_by_field_name("parameters"), ctx, edges)
    result = member.child_by_field_name("result")
    if result is not None and result.type == "parameter_list":
        _emit_params_uses(msid, result, ctx, edges)
    elif result is not None:
        _emit_uses_type(msid, result, ctx, edges)
    return Symbol(
        msid, "method", sig, "\n".join(lines[s_line - 1 : e_line]),
        s_line, e_line, 1,
    )


def _interface_member_edges(member, iface_sid, ctx, edges) -> None:
    if member.type != "type_elem":
        return
    for child in member.children:
        target = ctx.resolve(_go_base_name(ctx.data, child))
        if target is not None:
            edges.append(Edge(iface_sid, target, "INHERITS", start_line(child)))
        return


def _go_interface_symbols(data, root, module, ctx, lines):
    symbols: list = []
    edges: list = []
    for top in root.children:
        if top.type != "type_declaration":
            continue
        for spec in top.children:
            parts = _type_spec_parts(spec, "interface_type")
            if parts is None:
                continue
            iface_sid = f"{module}:{node_text(data, parts[0])}"
            for member in parts[1].children:
                if member.type == "method_elem":
                    symbol = _interface_method_symbol(
                        data, member, iface_sid, ctx, edges, lines
                    )
                    if symbol is not None:
                        symbols.append(symbol)
                else:
                    _interface_member_edges(member, iface_sid, ctx, edges)
    return symbols, edges


def _go_result_type(data: bytes, node) -> str | None:
    if node is None:
        return None
    if node.type == "parameter_list":
        for param in node.children:
            if param.type in {"parameter_declaration", "variadic_parameter_declaration"}:
                return _go_base_name(data, param.child_by_field_name("type"))
        return None
    return _go_base_name(data, node)


def _go_receiver_name(data: bytes, receiver) -> str | None:
    if receiver is None:
        return None
    for param in receiver.children:
        if param.type == "parameter_declaration":
            return _go_base_name(data, param.child_by_field_name("type"))
    return None


def _metadata_for_top(data, top, func_returns, method_returns) -> None:
    name = top.child_by_field_name("name")
    result = _go_result_type(data, top.child_by_field_name("result"))
    if name is None or not result:
        return
    if top.type == "function_declaration":
        func_returns[node_text(data, name)] = result
        return
    if top.type != "method_declaration":
        return
    receiver = _go_receiver_name(data, top.child_by_field_name("receiver"))
    if receiver:
        method_returns[(receiver.rsplit(".", 1)[-1], node_text(data, name))] = result


def _go_function_metadata(data: bytes, root):
    func_returns: dict[str, str] = {}
    method_returns: dict[tuple[str, str], str] = {}
    for top in root.children:
        _metadata_for_top(data, top, func_returns, method_returns)
    return func_returns, method_returns


def _import_alias(data, spec, import_path) -> str:
    name_node = spec.child_by_field_name("name")
    if name_node is not None and name_node.type == "package_identifier":
        return node_text(data, name_node)
    return import_path.rstrip("/").rsplit("/", 1)[-1]


def _collect_go_imports(data, root, module, go_modules):
    imports: dict[str, str] = {}
    edges: list = []
    for top in root.children:
        if top.type != "import_declaration":
            continue
        for spec in _specs_of(top, "import_spec", "import_spec_list"):
            import_path = _go_string_value(data, spec.child_by_field_name("path"))
            if not import_path or not _go_in_repo(import_path, go_modules):
                continue
            alias = _import_alias(data, spec, import_path)
            imports[alias] = import_path
            edges.append(Edge(f"{module}:", import_path, "IMPORTS", start_line(spec)))
    return imports, edges


def _emit_struct_edges(data, type_node, sid, ctx, edges) -> None:
    body = child_of_type(type_node, "field_declaration_list")
    for field in body.children if body is not None else ():
        if field.type != "field_declaration":
            continue
        field_type_node = field.child_by_field_name("type")
        if field_type_node is not None:
            _emit_uses_type(sid, field_type_node, ctx, edges)
        if any(child.type == "field_identifier" for child in field.children):
            continue
        target = ctx.resolve(_go_base_name(data, field_type_node))
        if target is not None:
            edges.append(Edge(sid, target, "INHERITS", start_line(field)))


def _emit_one_type_decl(data, spec, module, ctx, edges) -> None:
    name_node = spec.child_by_field_name("name")
    type_node = spec.child_by_field_name("type")
    if name_node is None:
        return
    sid = f"{module}:{node_text(data, name_node)}"
    edges.append(Edge(f"{module}.{node_text(data, name_node)}", sid, "ALIAS", 0))
    if type_node is not None and type_node.type == "struct_type":
        _emit_struct_edges(data, type_node, sid, ctx, edges)
    elif type_node is not None and type_node.type == "interface_type":
        edges.append(Edge(sid, "*", "ABC_METHOD", 0))


def _emit_type_decl_edges(data, root, module, ctx, edges) -> None:
    for top in root.children:
        if top.type != "type_declaration":
            continue
        for spec in top.children:
            if _type_spec_node(spec):
                _emit_one_type_decl(data, spec, module, ctx, edges)


def _callable_parts(data, top, module):
    name_node = top.child_by_field_name("name")
    if name_node is None:
        return None
    receiver = top.child_by_field_name("receiver")
    recv_raw = _go_receiver_name(data, receiver)
    is_method = top.type == "method_declaration"
    if is_method and recv_raw is None:
        return None
    fname = node_text(data, name_node)
    if is_method:
        sid = f"{module}:{(recv_raw or '').rsplit('.', 1)[-1]}.{fname}"
    else:
        sid = f"{module}:{fname}"
    return sid, "method" if is_method else "function", receiver, recv_raw


def _emit_callable_symbol(top, data, sid, kind, body, symbols, lines) -> None:
    s_line, e_line = start_line(top), end_line(top)
    cx = (
        compute_complexity(top, _is_go_decision, _skip_go_nested)
        if body is not None else 1
    )
    symbols.append(
        Symbol(
            sid, kind, signature_before_body(data, top, body),
            "\n".join(lines[s_line - 1 : e_line]), s_line, e_line, cx,
        )
    )


def _emit_callable_uses(top, data, sid, ctx, edges) -> None:
    _emit_params_uses(sid, top.child_by_field_name("parameters"), ctx, edges)
    result = top.child_by_field_name("result")
    if result is None:
        return
    if result.type == "parameter_list":
        _emit_params_uses(sid, result, ctx, edges)
    else:
        _emit_uses_type(sid, result, ctx, edges)
    target = ctx.resolve(_go_result_type(data, result))
    if target is not None:
        edges.append(Edge(sid, target, "RETURN_TYPE", 0))


def _scan_callable_body(top, data, module, go_modules, ctx, sid, receiver, edges) -> None:
    local_ctx = _GoContext(
        data, module, go_modules, ctx.imports, ctx.type_field_maps, ctx.type_names,
        ctx.func_returns, ctx.method_returns, {}, {}, ctx.in_test,
    )
    if receiver is not None:
        _bind_params(receiver, local_ctx)
    _bind_params(top.child_by_field_name("parameters"), local_ctx)
    body = top.child_by_field_name("body")
    if body is None:
        return
    _scan_go_expressions(body, sid, local_ctx, edges)
    edges.extend(_go_read_edges(body, sid, local_ctx))


def _visit_callable(top, data, module, go_modules, ctx, symbols, edges, block_nodes, lines):
    parts = _callable_parts(data, top, module)
    if parts is None:
        return
    sid, kind, receiver, _ = parts
    body = top.child_by_field_name("body")
    if body is not None:
        block_nodes.append(body)
    _emit_callable_symbol(top, data, sid, kind, body, symbols, lines)
    _emit_callable_uses(top, data, sid, ctx, edges)
    _scan_callable_body(top, data, module, go_modules, ctx, sid, receiver, edges)


def extract_go_file(
    path: str,
    source: bytes,
    source_root: str = "",
    go_module: str = "",
    go_modules: dict[str, str] | None = None,
) -> FileAnalysis:
    if go_modules is None:
        go_modules = {"": go_module} if go_module else {}
    text, data, root = parse_tree(source, path, "go")
    module = go_module_name(path, go_modules)
    lines = split_source_lines(text)
    imports, edges = _collect_go_imports(data, root, module, go_modules)
    func_returns, method_returns = _go_function_metadata(data, root)
    type_symbols, type_field_maps, type_names = _go_type_symbols(
        data, root, module, lines
    )
    ctx = _GoContext(
        data, module, go_modules, imports, type_field_maps, type_names,
        func_returns, method_returns, {}, {}, is_test_path(path),
    )
    iface_symbols, iface_edges = _go_interface_symbols(data, root, module, ctx, lines)
    edges.extend(iface_edges)
    _emit_type_decl_edges(data, root, module, ctx, edges)
    callable_symbols: list = []
    block_nodes: list = []
    for top in root.children:
        if top.type in {"function_declaration", "method_declaration"}:
            _visit_callable(
                top, data, module, go_modules, ctx, callable_symbols, edges,
                block_nodes, lines,
            )
    symbols = [
        *type_symbols, *iface_symbols, *callable_symbols,
        *_go_field_symbols(data, root, module, lines),
    ]
    symbols.insert(
        0, Symbol(f"{module}:", "module", module, text, 1, max(1, len(lines)), 1)
    )
    return FileAnalysis(
        path,
        module,
        hashlib.sha256(source).hexdigest(),
        build_brace_skeleton(data, block_nodes),
        tuple(symbols),
        tuple(sorted(set(edges), key=lambda e: (e.source, e.target, e.kind, e.line))),
    )


def _go_method_sets(symbols: dict[str, str]) -> dict[str, set[str]]:
    methods: dict[str, set[str]] = defaultdict(set)
    for sid, kind in symbols.items():
        if kind != "method":
            continue
        owner, sep, name = sid.rpartition(".")
        if sep:
            methods[owner].add(name)
    return methods


def _go_required_methods(
    iface: str,
    methods: dict[str, set[str]],
    interface_bases: dict[str, list[str]],
    cache: dict[str, set[str]],
    seen: frozenset[str],
) -> set[str]:
    if iface in cache:
        return cache[iface]
    if iface in seen:
        return set()
    names = set(methods.get(iface, ()))
    for base in interface_bases.get(iface, ()):
        names |= _go_required_methods(
            base, methods, interface_bases, cache, seen | {iface}
        )
    cache[iface] = names
    return names


def _go_implements(
    candidate: str,
    wanted: set[str],
    methods: dict[str, set[str]],
    interface_ids: set[str],
    module: str,
    symbols: dict[str, str],
) -> bool:
    if symbols.get(candidate) != "class" or candidate in interface_ids:
        return False
    if candidate.partition(":")[0] != module:
        return False
    return wanted <= methods.get(candidate, set())


def go_implicit_inherit_edges(
    symbols: dict[str, str],
    file_by_sid: dict[str, str],
    interface_ids: set[str],
    interface_bases: dict[str, list[str]],
) -> list[tuple[str, str]]:
    """INHERITS edges for Go structural interface satisfaction.

    A named type implements an in-repo interface when its method set (pointer
    receivers included) contains every method the interface requires.
    """
    go_modules = {
        sid.partition(":")[0]
        for sid, path in file_by_sid.items()
        if path.endswith(".go")
    }
    methods = _go_method_sets(symbols)
    cache: dict[str, set[str]] = {}
    out: list[tuple[str, str]] = []
    for iface in sorted(interface_ids):
        module = iface.partition(":")[0]
        if module not in go_modules:
            continue
        wanted = _go_required_methods(
            iface, methods, interface_bases, cache, frozenset()
        )
        if not wanted:
            continue
        out.extend(
            (candidate, iface)
            for candidate in symbols
            if _go_implements(
                candidate, wanted, methods, interface_ids, module, symbols
            )
        )
    return out
