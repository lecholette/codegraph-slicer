"""Static Tree-sitter extractor for Java source files (.java)."""

import hashlib
from pathlib import PurePosixPath

from .ast_extractor import MODULE_END, Edge, FileAnalysis, Symbol, is_test_path
from .treesitter_support import (
    binary_logic,
    build_brace_skeleton,
    child_of_type,
    compute_complexity,
    descendants,
    end_line,
    node_text,
    parse_tree,
    scoped_descendants,
    signature_before_body,
    split_source_lines,
    start_line,
)

_JAVA_TYPE_NODES = {
    "class_declaration",
    "interface_declaration",
    "enum_declaration",
    "record_declaration",
    "annotation_type_declaration",
}
_JAVA_DECISIONS = {
    "if_statement",
    "for_statement",
    "enhanced_for_statement",
    "while_statement",
    "do_statement",
    "catch_clause",
    "ternary_expression",
    "switch_label",
}
_JAVA_BUILTINS = {
    "boolean",
    "byte",
    "char",
    "short",
    "int",
    "long",
    "float",
    "double",
    "void",
    "var",
    "String",
    "Object",
    "Integer",
    "Long",
    "Double",
    "Float",
    "Boolean",
    "Byte",
    "Short",
    "Character",
    "Void",
    "Number",
    "CharSequence",
    "Throwable",
    "Exception",
    "RuntimeException",
    "Error",
    "IllegalArgumentException",
    "IllegalStateException",
    "NullPointerException",
    "UnsupportedOperationException",
    "IndexOutOfBoundsException",
    "Class",
    "System",
    "Math",
    "Thread",
    "Runnable",
    "Comparable",
    "Iterable",
    "Override",
    "Deprecated",
    "SuppressWarnings",
    "FunctionalInterface",
    "SafeVarargs",
    "List",
    "ArrayList",
    "LinkedList",
    "Map",
    "HashMap",
    "LinkedHashMap",
    "TreeMap",
    "Set",
    "HashSet",
    "TreeSet",
    "Collection",
    "Collections",
    "Optional",
    "Stream",
    "Arrays",
    "Objects",
}
_JAVA_BUILTIN_METHODS = {
    "size",
    "length",
    "isEmpty",
    "get",
    "put",
    "add",
    "addAll",
    "remove",
    "contains",
    "containsKey",
    "equals",
    "hashCode",
    "toString",
    "trim",
    "strip",
    "split",
    "substring",
    "startsWith",
    "endsWith",
    "replace",
    "replaceAll",
    "toLowerCase",
    "toUpperCase",
    "format",
    "valueOf",
    "stream",
    "map",
    "filter",
    "collect",
    "toList",
    "orElse",
    "orElseGet",
    "orElseThrow",
    "isPresent",
    "isEmpty",
    "append",
}
_TEST_ANNOTATIONS = {"Test", "ParameterizedTest", "RepeatedTest", "TestFactory"}


def _is_java_decision(node) -> bool:
    return node.type in _JAVA_DECISIONS or binary_logic(node)


def _skip_java_nested(node) -> bool:
    return node.type in _JAVA_TYPE_NODES or node.type in {
        "class_body",
        "interface_body",
        "enum_body",
        "lambda_expression",
    }


def _strip_java_source_root(path: str, source_root: str) -> str:
    rel = path.removeprefix(source_root)
    for prefix in ("src/main/java/", "src/test/java/", "src/"):
        if rel.startswith(prefix):
            return rel[len(prefix) :]
        marker = "/" + prefix
        if marker in rel:
            return rel.split(marker, 1)[1]
    return rel


def java_module_name(path: str, package: str | None, source_root: str = "") -> str:
    stem = PurePosixPath(path).stem
    if package:
        return f"{package}.{stem}"
    rel = _strip_java_source_root(path, source_root)
    if rel.endswith(".java"):
        rel = rel[:-5]
    return rel.replace("/", ".")


def _extract_package(data: bytes, root) -> str | None:
    pkg_node = child_of_type(root, "package_declaration")
    if pkg_node is None:
        return None
    ident = child_of_type(pkg_node, "scoped_identifier", "identifier")
    return node_text(data, ident) if ident is not None else None


def _base_type_name(data: bytes, type_node) -> str | None:
    if type_node is None:
        return None
    if type_node.type in {"integral_type", "floating_point_type", "boolean_type"}:
        return node_text(data, type_node).strip()
    if type_node.type == "generic_type":
        inner = child_of_type(type_node, "type_identifier", "scoped_type_identifier")
        return node_text(data, inner) if inner is not None else None
    if type_node.type == "array_type":
        elem = child_of_type(
            type_node, "type_identifier", "scoped_type_identifier", "generic_type"
        )
        return _base_type_name(data, elem)
    if type_node.type in {"type_identifier", "scoped_type_identifier", "identifier"}:
        return node_text(data, type_node)
    return None


_JAVA_BOXED_EQUIV = {
    "int": {"int", "Integer"},
    "long": {"long", "Long"},
    "double": {"double", "Double"},
    "float": {"float", "Float"},
    "boolean": {"boolean", "Boolean", "Object"},
    "char": {"char", "Character", "Object"},
    "String": {"String", "CharSequence", "Object"},
}

_JAVA_WIDENING_EQUIV = {
    "int": {"long", "float", "double", "Number", "Object"},
    "long": {"float", "double", "Number", "Object"},
    "float": {"double", "Number", "Object"},
    "double": {"Number", "Object"},
}


def _extract_call_args(arg_list) -> list:
    if arg_list is None:
        return []
    return [
        c
        for c in arg_list.children
        if c.type not in {"(", ")", ",", "line_comment", "block_comment"}
    ]


def _extract_param_types(data: bytes, m_params) -> tuple[str | None, ...]:
    if m_params is None:
        return ()
    out: list[str | None] = []
    for c in m_params.children:
        if c.type in {"formal_parameter", "spread_parameter"}:
            pt_node = child_of_type(
                c,
                "type_identifier",
                "scoped_type_identifier",
                "generic_type",
                "array_type",
                "integral_type",
                "floating_point_type",
                "boolean_type",
            )
            base = _base_type_name(data, pt_node)
            if c.type == "spread_parameter" and base is not None:
                base = f"{base}..."
            out.append(base)
    return tuple(out)


_JAVA_INT_LITERALS = {
    "decimal_integer_literal",
    "hex_integer_literal",
    "octal_integer_literal",
    "binary_integer_literal",
}
_JAVA_FLOAT_LITERALS = {
    "decimal_floating_point_literal",
    "hex_floating_point_literal",
}
_JAVA_LITERAL_TYPES = {
    "string_literal": "String",
    "true": "boolean",
    "false": "boolean",
    "character_literal": "char",
}


def _infer_java_arg_type(
    data: bytes, arg_node, local_types: dict[str, str], field_types: dict[str, str]
) -> str | None:
    if arg_node.type in _JAVA_INT_LITERALS:
        txt = node_text(data, arg_node).strip()
        return "long" if txt.endswith(("L", "l")) else "int"
    if arg_node.type in _JAVA_FLOAT_LITERALS:
        txt = node_text(data, arg_node).strip()
        return "float" if txt.endswith(("F", "f")) else "double"
    lit = _JAVA_LITERAL_TYPES.get(arg_node.type)
    if lit is not None:
        return lit
    if arg_node.type == "object_creation_expression":
        tn = child_of_type(
            arg_node, "type_identifier", "scoped_type_identifier", "generic_type"
        )
        return _base_type_name(data, tn)
    if arg_node.type == "identifier":
        name = node_text(data, arg_node)
        return local_types.get(name) or field_types.get(name)
    return None


def _param_matches_arg(pt: str | None, at: str | None, allow_widening: bool = False) -> bool:
    if not at or not pt or at == "?":
        return True
    if pt == at or pt in _JAVA_BOXED_EQUIV.get(at, ()):
        return True
    return allow_widening and pt in _JAVA_WIDENING_EQUIV.get(at, ())


def _is_varargs_param_tuple(ptypes: tuple[str | None, ...]) -> bool:
    return bool(ptypes and ptypes[-1] and ptypes[-1].endswith("..."))


def _candidate_overloads_for_arity(
    by_arity: dict[int, list[tuple[tuple[str | None, ...], str]]], arity: int
) -> list[tuple[tuple[str | None, ...], str]]:
    cands = [
        (ptypes, m_sid)
        for ptypes, m_sid in by_arity.get(arity, [])
        if not _is_varargs_param_tuple(ptypes)
    ]
    for entries in by_arity.values():
        for ptypes, m_sid in entries:
            if _is_varargs_param_tuple(ptypes) and len(ptypes) - 1 <= arity:
                elem_t = (ptypes[-1] or "")[:-3]
                expanded = (*ptypes[:-1], *([elem_t] * (arity - len(ptypes) + 1)))
                cands.append((expanded, m_sid))
    return cands


def _select_overload_targets(
    mname: str,
    arg_nodes: list,
    class_sid: str,
    overload_arities: dict,
    data: bytes,
    local_types: dict[str, str],
    field_types: dict[str, str],
) -> list[str]:
    by_arity = overload_arities.get(mname, {})
    cands = _candidate_overloads_for_arity(by_arity, len(arg_nodes))
    if not cands:
        return [f"{class_sid}.{mname}"]
    arg_types = [
        _infer_java_arg_type(data, a, local_types, field_types) for a in arg_nodes
    ]
    for widen in (False, True):
        matched = [
            m_sid
            for ptypes, m_sid in cands
            if all(_param_matches_arg(pt, at, widen) for pt, at in zip(ptypes, arg_types))
        ]
        if matched:
            return matched
    return [m_sid for _, m_sid in cands]


def _all_type_identifiers(data: bytes, node) -> list[tuple[str, int]]:
    if node is None:
        return []
    found: list[tuple[str, int]] = []
    stack = [node]
    while stack:
        current = stack.pop()
        if current.type == "scoped_type_identifier":
            found.append((node_text(data, current), start_line(current)))
            continue
        if current.type == "type_identifier":
            found.append((node_text(data, current), start_line(current)))
            continue
        stack.extend(reversed(current.children))
    return found


def _java_type_members(data: bytes, root, module: str):
    """Yield (type node, class symbol id, member nodes) for each type declaration."""
    stack: list[tuple] = [(child, ()) for child in reversed(root.children)]
    while stack:
        node, scope = stack.pop()
        if node.type not in _JAVA_TYPE_NODES:
            stack.extend((child, scope) for child in reversed(node.children))
            continue
        ident = child_of_type(node, "identifier")
        if ident is None:
            continue
        qual_parts = (*scope, node_text(data, ident))
        body = child_of_type(
            node, "class_body", "interface_body", "enum_body", "annotation_type_body"
        )
        members = []
        for member in body.children if body is not None else ():
            if member.type == "enum_body_declarations":
                members.extend(member.children)
            else:
                members.append(member)
        yield node, f"{module}:{'.'.join(qual_parts)}", members
        stack.extend((member, qual_parts) for member in reversed(members))


_JAVA_FIELD_TYPE_NODE_TYPES = (
    "type_identifier",
    "scoped_type_identifier",
    "generic_type",
    "array_type",
    "integral_type",
    "floating_point_type",
    "boolean_type",
)


def _java_param_field_type(data: bytes, param) -> tuple[str, str] | None:
    if param.type != "formal_parameter":
        return None
    ptype = child_of_type(param, *_JAVA_FIELD_TYPE_NODE_TYPES)
    pident = child_of_type(param, "identifier")
    base = _base_type_name(data, ptype)
    if pident is None or base is None:
        return None
    return node_text(data, pident), base


def _java_record_field_types(data: bytes, node) -> dict[str, str]:
    out: dict[str, str] = {}
    params = child_of_type(node, "formal_parameters")
    for param in params.children if params is not None else ():
        found = _java_param_field_type(data, param)
        if found is not None:
            out[found[0]] = found[1]
    return out


def _java_member_field_types(data: bytes, member) -> list[tuple[str, str]]:
    if member.type != "field_declaration":
        return []
    ftype = child_of_type(member, *_JAVA_FIELD_TYPE_NODE_TYPES)
    base = _base_type_name(data, ftype)
    if base is None:
        return []
    out: list[tuple[str, str]] = []
    for decl in member.children:
        if decl.type != "variable_declarator":
            continue
        fident = child_of_type(decl, "identifier")
        if fident is not None:
            out.append((node_text(data, fident), base))
    return out


def _java_type_field_types(data: bytes, node) -> dict[str, str]:
    """Declared field name -> base type name for one type declaration."""
    if node.type == "record_declaration":
        return _java_record_field_types(data, node)
    body = child_of_type(
        node, "class_body", "interface_body", "enum_body", "annotation_type_body"
    )
    out: dict[str, str] = {}
    if body is None:
        return out
    for member in body.children:
        for fname, ftype in _java_member_field_types(data, member):
            out[fname] = ftype
    return out


def _collect_java_field_types_by_sid(
    data: bytes, root, module: str
) -> dict[str, dict[str, str]]:
    """Map each type symbol id in the file to its declared field name -> type name."""
    field_types: dict[str, dict[str, str]] = {}
    for node, class_sid, _ in _java_type_members(data, root, module):
        field_types[class_sid] = _java_type_field_types(data, node)
    return field_types


def _java_bind_loop_and_catch_types(data: bytes, root_expr, local_types: dict[str, str]) -> None:
    """Bind enhanced-for and catch parameter names to their declared types."""
    for desc in scoped_descendants(root_expr, {*_JAVA_TYPE_NODES, "lambda_expression"}):
        if desc.type not in {"enhanced_for_statement", "catch_clause"}:
            continue
        holder = (
            child_of_type(desc, "catch_formal_parameter")
            if desc.type == "catch_clause"
            else desc
        )
        if holder is None:
            continue
        ptype = child_of_type(holder, *_JAVA_FIELD_TYPE_NODE_TYPES)
        ident = child_of_type(holder, "identifier")
        if ident is not None:
            local_types[node_text(data, ident)] = _base_type_name(data, ptype) or "?"


def _java_write_target_ids(desc) -> set[int]:
    if desc.type == "assignment_expression" and desc.children:
        # Only the outermost lvalue is written; `a.b.c = x` still reads `a.b`.
        return {desc.children[0].id}
    if desc.type == "update_expression":
        return {node.id for node in descendants(desc)}
    if desc.type == "variable_declarator" and desc.children:
        return {desc.children[0].id}
    if desc.type == "enhanced_for_statement":
        return {child.id for child in desc.children if child.type == "identifier"}
    return set()


def _java_read_write_ids(root_expr) -> set[int]:
    """Node ids in assignment-target position (writes, not reads)."""
    write_ids: set[int] = set()
    for desc in scoped_descendants(
        root_expr,
        {*_JAVA_TYPE_NODES, "lambda_expression"},
        {"lambda_expression"},
    ):
        write_ids |= _java_write_target_ids(desc)
    return write_ids


def _has_test_annotation(data: bytes, modifiers_node) -> bool:
    if modifiers_node is None:
        return False
    for child in modifiers_node.children:
        if child.type in {"marker_annotation", "annotation"}:
            ident = child_of_type(child, "identifier", "scoped_identifier")
            if ident is not None:
                name = node_text(data, ident).rsplit(".", 1)[-1]
                if name in _TEST_ANNOTATIONS:
                    return True
    return False


def _java_field_symbols(data: bytes, member, class_sid: str, lines) -> list:
    sig = signature_before_body(data, member, None)
    s_line = start_line(member)
    out = []
    for decl in member.children:
        if decl.type != "variable_declarator":
            continue
        fident = child_of_type(decl, "identifier")
        if fident is None:
            continue
        e_line = end_line(decl)
        out.append(
            Symbol(
                f"{class_sid}.{node_text(data, fident)}",
                "field",
                sig,
                "\n".join(lines[s_line - 1 : e_line]),
                s_line,
                e_line,
                1,
            )
        )
    return out


def _java_field_symbols_for_file(data: bytes, root, module: str, lines) -> list:
    symbols = []
    for _, class_sid, members in _java_type_members(data, root, module):
        for member in members:
            if member.type == "field_declaration":
                symbols.extend(_java_field_symbols(data, member, class_sid, lines))
    return symbols


_JAVA_NON_READ_PARENT = {
    "field_access",
    "method_invocation",
    "scoped_identifier",
    "variable_declarator",
    "formal_parameter",
    "spread_parameter",
    "label",
    "break_statement",
    "continue_statement",
    "marker_annotation",
    "annotation",
    "element_value_pair",
    "enhanced_for_statement",
}


def _java_local_owner(raw_type, ctx):
    """Resolve a declared type name to (owner key, declared field map or None)."""
    enclosing_types = ctx[2]
    field_types_by_sid = ctx[5]
    resolve_type_ref = ctx[6]
    module, package, wildcard_pkgs = ctx[7], ctx[8], ctx[9]
    if not raw_type or raw_type == "?":
        return None, None
    resolved = resolve_type_ref(raw_type, enclosing_types)
    if not resolved:
        return None, None
    simple = raw_type.rsplit(".", 1)[-1]
    if ":" in resolved:
        return resolved, field_types_by_sid.get(resolved)
    if resolved.startswith(f"{module}{MODULE_END}") and package and not wildcard_pkgs:
        # Unimported sibling in the same package: Java puts it in its own file.
        sibling = f"{package}.{simple}"
        return f"{sibling}:{simple}", None
    # Cross-file type: only the module is known, so field membership cannot be
    # checked locally; emit optimistically (the store rebinds by symbol id).
    return f"{resolved}.{simple}", None


def _java_identifier_owner(obj, ctx):
    data = ctx[0]
    field_types = ctx[3]
    local_types = ctx[4]
    name = node_text(data, obj)
    raw = local_types.get(name) or field_types.get(name)
    if raw and raw != "?":
        return _java_local_owner(raw, ctx)
    if obj.type == "scoped_identifier" or name.rsplit(".", 1)[-1][:1].isupper():
        return _java_local_owner(name, ctx)
    return None, None


def _java_chain_receiver_type(obj, ctx, memo=None, depth=0):
    """Type of `a.b`: field b's declared type on a's type."""
    data = ctx[0]
    children = [child for child in obj.children if child.type != "."]
    if len(children) != 2 or children[1].type != "identifier":
        return None, None
    key, field_map = _java_receiver_type(children[0], ctx, memo, depth + 1)
    if not key or field_map is None:
        return None, None
    return _java_local_owner(field_map.get(node_text(data, children[1])), ctx)


def _java_receiver_type(obj, ctx, memo=None, depth=0):
    """Owner key (symbol id or module-qualified type) and declared fields of an expression."""
    if obj is None or depth > 32:
        return None, None
    if memo is None:
        memo = {}
    cached = memo.get(obj.id)
    if cached is not None:
        return cached
    result = _java_receiver_type_uncached(obj, ctx, memo, depth)
    memo[obj.id] = result
    return result


def _java_receiver_type_uncached(obj, ctx, memo, depth):
    data = ctx[0]
    class_sid = ctx[1]
    field_types = ctx[3]
    field_types_by_sid = ctx[5]
    if obj.type in {"identifier", "scoped_identifier"}:
        return _java_identifier_owner(obj, ctx)
    if obj.type == "this":
        types = {**field_types_by_sid.get(class_sid, {}), **field_types}
        return class_sid, types
    if obj.type == "field_access":
        return _java_chain_receiver_type(obj, ctx, memo, depth)
    if obj.type == "object_creation_expression":
        ctype = child_of_type(obj, *_JAVA_FIELD_TYPE_NODE_TYPES)
        return _java_local_owner(_base_type_name(data, ctype), ctx)
    if obj.type == "parenthesized_expression":
        inner = next((child for child in obj.children if child.type not in {"(", ")"}), None)
        return _java_receiver_type(inner, ctx, memo, depth + 1)
    if obj.type == "cast_expression":
        ctype = child_of_type(obj, *_JAVA_FIELD_TYPE_NODE_TYPES)
        return _java_local_owner(_base_type_name(data, ctype), ctx)
    if obj.type == "array_access" and obj.children:
        return _java_receiver_type(obj.children[0], ctx, memo, depth + 1)
    return None, None


def _java_read_field_access_target(node, ctx) -> str | None:
    data = ctx[0]
    children = [child for child in node.children if child.type != "."]
    if len(children) != 2 or children[1].type != "identifier":
        return None
    obj, prop = children
    fname = node_text(data, prop)
    key, field_map = _java_receiver_type(obj, ctx)
    if not key:
        return None
    if field_map is not None and fname not in field_map:
        return None
    return f"{key}.{fname}"


def _java_read_edge_for_node(desc, write_ids, ctx) -> tuple[str, int] | None:
    data = ctx[0]
    class_sid = ctx[1]
    local_types = ctx[4]
    field_types_by_sid = ctx[5]
    if desc.type == "field_access":
        if desc.id in write_ids:
            return None
        target = _java_read_field_access_target(desc, ctx)
        return (target, start_line(desc)) if target else None
    if desc.type != "identifier" or desc.id in write_ids:
        return None
    if desc.parent is not None and desc.parent.type in _JAVA_NON_READ_PARENT:
        return None
    name = node_text(data, desc)
    if name in local_types or name not in field_types_by_sid.get(class_sid, {}):
        return None
    return (f"{class_sid}.{name}", start_line(desc))


def _java_read_edges(root_expr, owner_sid: str, ctx) -> list:
    """READS edges for field reads; assignment targets are writes, not reads."""
    write_ids = _java_read_write_ids(root_expr)
    out = []
    for desc in scoped_descendants(root_expr, _JAVA_TYPE_NODES):
        found = _java_read_edge_for_node(desc, write_ids, ctx)
        if found is not None:
            out.append(Edge(owner_sid, found[0], "READS", found[1]))
    return out


def extract_java_file(
    path: str, source: bytes, source_root: str = ""
) -> FileAnalysis:
    text, data, root = parse_tree(source, path, "java")
    package = _extract_package(data, root)
    module = java_module_name(path, package, source_root)
    lines = split_source_lines(text)
    file_is_test = is_test_path(path)

    symbols: list[Symbol] = []
    edges: list[Edge] = []
    block_nodes: list = []

    imports: dict[str, str] = {}
    wildcard_pkgs: set[str] = set()
    local_types_defined: dict[str, str] = {}
    field_types_by_sid = _collect_java_field_types_by_sid(data, root, module)
    pkg_scope = package or "__default_pkg__"

    edges.append(Edge(module, pkg_scope, "WILDCARD_IMPORT", 0))

    def _collect_local_types(node, scope_parts: list[str]):
        if node.type in _JAVA_TYPE_NODES:
            ident = child_of_type(node, "identifier")
            if ident is not None:
                tname = node_text(data, ident)
                qparts = [*scope_parts, tname]
                qualname = ".".join(qparts)
                sid = f"{module}:{qualname}"
                local_types_defined[qualname] = sid
                edges.append(Edge(f"{module}.{qualname}", sid, "ALIAS", 0))
                edges.append(Edge(f"{pkg_scope}.{qualname}", sid, "ALIAS", 0))
                if not scope_parts:
                    local_types_defined[tname] = sid
                    edges.append(Edge(f"{module}.{tname}", sid, "ALIAS", 0))
                    edges.append(Edge(f"{pkg_scope}.{tname}", sid, "ALIAS", 0))
                bnode = child_of_type(
                    node, "class_body", "interface_body", "enum_body", "annotation_type_body"
                )
                if bnode is not None:
                    for ch in bnode.children:
                        if ch.type == "enum_body_declarations":
                            for sub in ch.children:
                                _collect_local_types(sub, qparts)
                        else:
                            _collect_local_types(ch, qparts)

    for child in root.children:
        _collect_local_types(child, [])

    for child in root.children:
        if child.type != "import_declaration":
            continue
        line = start_line(child)
        ident = child_of_type(child, "scoped_identifier", "identifier")
        if ident is None:
            continue
        imp_target = node_text(data, ident)
        is_wildcard = any(c.type == "asterisk" for c in child.children)
        edges.append(Edge(f"{module}:", imp_target, "IMPORTS", line))
        if file_is_test:
            edges.append(Edge(f"{module}:", imp_target, "TESTS", line))
        if is_wildcard:
            wildcard_pkgs.add(imp_target)
            edges.append(Edge(module, imp_target, "WILDCARD_IMPORT", 0))
        else:
            short = imp_target.rsplit(".", 1)[-1]
            imports[short] = imp_target
            edges.append(Edge(f"{module}.{short}", imp_target, "ALIAS", 0))

    def resolve_type_ref(type_name: str, enclosing_types: list[str]) -> str | None:
        if not type_name or type_name in _JAVA_BUILTINS or len(type_name) == 1 and type_name.isupper():
            return None
        if "." in type_name:
            if type_name in local_types_defined:
                return local_types_defined[type_name]
            head, _, tail = type_name.partition(".")
            if head in imports:
                return f"{imports[head]}.{tail}"
            if head in local_types_defined:
                return f"{local_types_defined[head]}.{tail}"
            return type_name
        for depth in range(len(enclosing_types), 0, -1):
            cand = ".".join([*enclosing_types[:depth], type_name])
            if cand in local_types_defined:
                return local_types_defined[cand]
        if type_name in local_types_defined:
            return local_types_defined[type_name]
        if type_name in enclosing_types:
            return f"{module}:{type_name}"
        if type_name in imports:
            return imports[type_name]
        return f"{module}{MODULE_END}{type_name}"

    def emit(owner_sid: str, target: str, kind: str, line: int, in_test: bool = False):
        edges.append(Edge(owner_sid, target, kind, line))
        if (file_is_test or in_test) and kind == "CALLS":
            edges.append(Edge(owner_sid, target, "TESTS", line))

    def emit_type_uses(owner_sid: str, node, enclosing_types: list[str], in_test: bool = False):
        for tname, line in _all_type_identifiers(data, node):
            resolved = resolve_type_ref(tname, enclosing_types)
            if resolved is not None:
                emit(owner_sid, resolved, "USES_TYPE", line, in_test)

    def visit_type_decl(node, scope: list[str]):
        ident = child_of_type(node, "identifier")
        if ident is None:
            return
        type_name = node_text(data, ident)
        qual_parts = [*scope, type_name]
        qualname = ".".join(qual_parts)
        sid = f"{module}:{qualname}"
        body_node = child_of_type(
            node, "class_body", "interface_body", "enum_body", "annotation_type_body"
        )
        s_line = start_line(node)
        e_line = end_line(node)
        sig = signature_before_body(data, node, body_node)
        symbols.append(
            Symbol(
                sid,
                "class",
                sig,
                "\n".join(lines[s_line - 1 : e_line]),
                s_line,
                e_line,
                1,
            )
        )
        if scope:
            edges.append(Edge(f"{module}.{qualname}", sid, "ALIAS", 0))
        if node.type == "interface_declaration":
            edges.append(Edge(sid, "*", "ABC_METHOD", 0))

        superclass_target: str | None = None
        super_node = child_of_type(node, "superclass")
        if super_node is not None:
            for type_child in super_node.children:
                if type_child.type in {"type_identifier", "scoped_type_identifier", "generic_type"}:
                    base_name = _base_type_name(data, type_child)
                    if base_name:
                        resolved_base = resolve_type_ref(base_name, qual_parts)
                        if resolved_base:
                            superclass_target = resolved_base
                            emit(sid, resolved_base, "INHERITS", start_line(type_child))
                    if type_child.type == "generic_type":
                        targs = child_of_type(type_child, "type_arguments")
                        emit_type_uses(sid, targs, qual_parts)

        for iface_clause in ("super_interfaces", "extends_interfaces"):
            clause = child_of_type(node, iface_clause)
            if clause is not None:
                tlist = child_of_type(clause, "type_list") or clause
                for type_child in tlist.children:
                    if type_child.type in {"type_identifier", "scoped_type_identifier", "generic_type"}:
                        iface_name = _base_type_name(data, type_child)
                        if iface_name:
                            resolved_iface = resolve_type_ref(iface_name, qual_parts)
                            if resolved_iface:
                                emit(sid, resolved_iface, "INHERITS", start_line(type_child))
                        if type_child.type == "generic_type":
                            targs = child_of_type(type_child, "type_arguments")
                            emit_type_uses(sid, targs, qual_parts)

        field_types: dict[str, str] = {}
        rec_params = child_of_type(node, "formal_parameters")
        if rec_params is not None:
            for param in rec_params.children:
                if param.type in {"formal_parameter", "spread_parameter"}:
                    ptype_node = child_of_type(
                        param,
                        "type_identifier",
                        "scoped_type_identifier",
                        "generic_type",
                        "array_type",
                    )
                    pident = child_of_type(param, "identifier")
                    emit_type_uses(sid, ptype_node, qual_parts)
                    base_t = _base_type_name(data, ptype_node)
                    if pident is not None and base_t is not None:
                        field_types[node_text(data, pident)] = base_t

        if body_node is None:
            return

        member_nodes = []
        for member in body_node.children:
            if member.type == "enum_body_declarations":
                member_nodes.extend(member.children)
            else:
                member_nodes.append(member)

        own_methods: set[str] = set()
        overload_arities: dict[str, dict[int, list[tuple[tuple[str | None, ...], str]]]] = {}
        pre_counts: dict[str, int] = {}
        for member in member_nodes:
            if member.type in {
                "method_declaration",
                "constructor_declaration",
                "compact_constructor_declaration",
            }:
                m_ident = child_of_type(member, "identifier")
                if m_ident is not None:
                    m_name = node_text(data, m_ident)
                    own_methods.add(m_name)
                    cnt = pre_counts.get(m_name, 0) + 1
                    pre_counts[m_name] = cnt
                    m_sid = f"{sid}.{m_name}" if cnt == 1 else f"{sid}.{m_name}#{cnt}"
                    m_params = child_of_type(member, "formal_parameters")
                    ptypes = _extract_param_types(data, m_params)
                    overload_arities.setdefault(m_name, {}).setdefault(
                        len(ptypes), []
                    ).append((ptypes, m_sid))
            elif member.type == "field_declaration":
                ftype_node = child_of_type(
                    member,
                    "type_identifier",
                    "scoped_type_identifier",
                    "generic_type",
                    "array_type",
                )
                emit_type_uses(sid, ftype_node, qual_parts)
                base_t = _base_type_name(data, ftype_node)
                for decl in member.children:
                    if decl.type == "variable_declarator":
                        fident = child_of_type(decl, "identifier")
                        if fident is not None and base_t is not None:
                            field_types[node_text(data, fident)] = base_t

        method_counts: dict[str, int] = {}
        for member in member_nodes:
            if member.type in _JAVA_TYPE_NODES:
                visit_type_decl(member, qual_parts)
            elif member.type in {
                "method_declaration",
                "constructor_declaration",
                "compact_constructor_declaration",
            }:
                visit_executable(
                    member,
                    sid,
                    qual_parts,
                    field_types,
                    own_methods,
                    overload_arities,
                    superclass_target,
                    method_counts,
                )
            elif member.type in {"field_declaration", "static_initializer"}:
                _scan_java_expressions(
                    member,
                    sid,
                    sid,
                    qual_parts,
                    field_types,
                    own_methods,
                    overload_arities,
                    {},
                    superclass_target,
                    False,
                )

    def _scan_java_expressions(
        root_expr,
        sid: str,
        class_sid: str,
        enclosing_types: list[str],
        field_types: dict[str, str],
        own_methods: set[str],
        overload_arities: dict[str, dict[int, list[tuple[tuple[str | None, ...], str]]]],
        local_types: dict[str, str],
        superclass_target: str | None,
        in_test: bool,
    ):
        _java_bind_loop_and_catch_types(data, root_expr, local_types)
        for desc in scoped_descendants(
            root_expr,
            {*_JAVA_TYPE_NODES, "lambda_expression"},
            {"lambda_expression"},
        ):
            if desc.id != root_expr.id and desc.type == "lambda_expression":
                cb_local_types = dict(local_types)
                lparams = child_of_type(desc, "formal_parameters", "inferred_parameters")
                if lparams is not None:
                    for p in lparams.children:
                        if p.type == "identifier":
                            cb_local_types[node_text(data, p)] = "?"
                        elif p.type in {"formal_parameter", "spread_parameter"}:
                            ptype = child_of_type(
                                p,
                                "type_identifier",
                                "scoped_type_identifier",
                                "generic_type",
                                "array_type",
                            )
                            emit_type_uses(sid, ptype, enclosing_types, in_test)
                            pident = child_of_type(p, "identifier")
                            base_t = _base_type_name(data, ptype)
                            if pident is not None:
                                cb_local_types[node_text(data, pident)] = base_t or "?"
                else:
                    single_p = child_of_type(desc, "identifier")
                    if single_p is not None:
                        cb_local_types[node_text(data, single_p)] = "?"
                lbody = child_of_type(desc, "block") or desc.children[-1]
                _scan_java_expressions(
                    lbody,
                    sid,
                    class_sid,
                    enclosing_types,
                    field_types,
                    own_methods,
                    overload_arities,
                    cb_local_types,
                    superclass_target,
                    in_test,
                )
                continue
            if desc.type == "local_variable_declaration":
                ltype = child_of_type(
                    desc,
                    "type_identifier",
                    "scoped_type_identifier",
                    "generic_type",
                    "array_type",
                )
                emit_type_uses(sid, ltype, enclosing_types, in_test)
                base_t = _base_type_name(data, ltype)
                for decl in desc.children:
                    if decl.type == "variable_declarator":
                        vident = child_of_type(decl, "identifier")
                        init_creation = child_of_type(decl, "object_creation_expression")
                        inferred_t = base_t
                        if (inferred_t is None or inferred_t == "var") and init_creation is not None:
                            ctype = child_of_type(
                                init_creation,
                                "type_identifier",
                                "scoped_type_identifier",
                                "generic_type",
                            )
                            inferred_t = _base_type_name(data, ctype)
                        if vident is not None:
                            local_types[node_text(data, vident)] = inferred_t or "?"
            elif desc.type == "object_creation_expression":
                ctype = child_of_type(
                    desc, "type_identifier", "scoped_type_identifier", "generic_type"
                )
                base_t = _base_type_name(data, ctype)
                if base_t:
                    resolved_t = resolve_type_ref(base_t, enclosing_types)
                    if resolved_t:
                        emit(sid, resolved_t, "CALLS", start_line(desc), in_test)
                        if resolved_t == class_sid and base_t in own_methods:
                            ctor_args = _extract_call_args(child_of_type(desc, "argument_list"))
                            for ct in _select_overload_targets(
                                base_t,
                                ctor_args,
                                class_sid,
                                overload_arities,
                                data,
                                local_types,
                                field_types,
                            ):
                                emit(sid, ct, "CALLS", start_line(desc), in_test)
                if ctype is not None and ctype.type == "generic_type":
                    emit_type_uses(sid, child_of_type(ctype, "type_arguments"), enclosing_types, in_test)
            elif desc.type == "method_invocation":
                _handle_method_invocation(
                    desc,
                    sid,
                    class_sid,
                    enclosing_types,
                    field_types,
                    own_methods,
                    overload_arities,
                    local_types,
                    superclass_target,
                    in_test,
                )

    def visit_executable(
        node,
        class_sid: str,
        enclosing_types: list[str],
        field_types: dict[str, str],
        own_methods: set[str],
        overload_arities: dict[str, dict[int, list[tuple[tuple[str | None, ...], str]]]],
        superclass_target: str | None,
        method_counts: dict[str, int],
    ):
        ident = child_of_type(node, "identifier")
        if ident is None:
            return
        mname = node_text(data, ident)
        count = method_counts.get(mname, 0) + 1
        method_counts[mname] = count
        primary_sid = f"{class_sid}.{mname}"
        sid = primary_sid if count == 1 else f"{primary_sid}#{count}"

        body_block = child_of_type(node, "block", "constructor_body")
        if body_block is not None:
            block_nodes.append(body_block)

        s_line = start_line(node)
        e_line = end_line(node)

        sig = signature_before_body(data, node, body_block)
        cx = (
            compute_complexity(node, _is_java_decision, _skip_java_nested)
            if body_block is not None
            else 1
        )
        symbols.append(
            Symbol(
                sid,
                "method",
                sig,
                "\n".join(lines[s_line - 1 : e_line]),
                s_line,
                e_line,
                cx,
            )
        )

        modifiers = child_of_type(node, "modifiers")
        in_test = _has_test_annotation(data, modifiers)

        ret_type = child_of_type(
            node, "type_identifier", "scoped_type_identifier", "generic_type", "array_type"
        )
        emit_type_uses(sid, ret_type, enclosing_types, in_test)

        local_types: dict[str, str] = {}
        params = child_of_type(node, "formal_parameters")
        if params is not None:
            for param in params.children:
                if param.type in {"formal_parameter", "spread_parameter"}:
                    ptype = child_of_type(
                        param,
                        "type_identifier",
                        "scoped_type_identifier",
                        "generic_type",
                        "array_type",
                    )
                    emit_type_uses(sid, ptype, enclosing_types, in_test)
                    pident = child_of_type(param, "identifier")
                    if pident is None:
                        vdecl = child_of_type(param, "variable_declarator_id")
                        if vdecl is not None:
                            pident = child_of_type(vdecl, "identifier")
                    base_t = _base_type_name(data, ptype)
                    if pident is not None:
                        pname = node_text(data, pident)
                        local_types[pname] = base_t or "?"

        if body_block is None:
            return

        _scan_java_expressions(
            body_block,
            sid,
            class_sid,
            enclosing_types,
            field_types,
            own_methods,
            overload_arities,
            local_types,
            superclass_target,
            in_test,
        )
        edges.extend(
            _java_read_edges(
                body_block,
                sid,
                (
                    data,
                    class_sid,
                    enclosing_types,
                    field_types,
                    local_types,
                    field_types_by_sid,
                    resolve_type_ref,
                    module,
                    package,
                    wildcard_pkgs,
                ),
            )
        )

    def _handle_method_invocation(
        call_node,
        sid: str,
        class_sid: str,
        enclosing_types: list[str],
        field_types: dict[str, str],
        own_methods: set[str],
        overload_arities: dict[str, dict[int, list[tuple[tuple[str | None, ...], str]]]],
        local_types: dict[str, str],
        superclass_target: str | None,
        in_test: bool,
    ):
        line = start_line(call_node)
        arg_list = child_of_type(call_node, "argument_list")
        arg_nodes = _extract_call_args(arg_list)
        non_arg_children = [
            c
            for c in call_node.children
            if c.type not in {"argument_list", "type_arguments", "."}
        ]
        if not non_arg_children:
            return
        callee_ident = non_arg_children[-1]
        if callee_ident.type != "identifier":
            return
        mname = node_text(data, callee_ident)
        own_targets = _select_overload_targets(
            mname,
            arg_nodes,
            class_sid,
            overload_arities,
            data,
            local_types,
            field_types,
        )

        if len(non_arg_children) == 1:
            if mname in imports:
                emit(sid, imports[mname], "CALLS", line, in_test)
            elif mname in own_methods:
                for ot in own_targets:
                    emit(sid, ot, "CALLS", line, in_test)
            elif superclass_target:
                emit(sid, f"{superclass_target}.{mname}", "CALLS", line, in_test)
            else:
                emit(sid, f"{module}{MODULE_END}{mname}", "CALLS", line, in_test)
            return

        receiver = non_arg_children[0]
        if receiver.type == "this":
            for ot in own_targets:
                emit(sid, ot, "CALLS", line, in_test)
            return
        if receiver.type == "super":
            if superclass_target:
                emit(sid, f"{superclass_target}.{mname}", "CALLS", line, in_test)
            return
        if receiver.type == "field_access":
            fchildren = [c for c in receiver.children if c.type != "."]
            if len(fchildren) == 2 and fchildren[0].type == "this" and fchildren[1].type == "identifier":
                fname = node_text(data, fchildren[1])
                ftype = field_types.get(fname)
                if ftype:
                    resolved = resolve_type_ref(ftype, enclosing_types)
                    if resolved:
                        emit(sid, f"{resolved}.{mname}", "CALLS", line, in_test)
                        return
                emit(sid, f"?this.{fname}.{mname}", "CALLS", line, in_test)
                return
        if receiver.type in {"identifier", "scoped_identifier"}:
            rname = node_text(data, receiver)
            if rname in local_types:
                ltype = local_types[rname]
                if ltype and ltype != "?":
                    resolved = resolve_type_ref(ltype, enclosing_types)
                    if resolved:
                        emit(sid, f"{resolved}.{mname}", "CALLS", line, in_test)
                        return
                if mname not in _JAVA_BUILTIN_METHODS and ltype not in _JAVA_BUILTINS:
                    emit(sid, f"?{rname}.{mname}", "CALLS", line, in_test)
                return
            if rname in field_types:
                ftype = field_types[rname]
                resolved = resolve_type_ref(ftype, enclosing_types)
                if resolved:
                    emit(sid, f"{resolved}.{mname}", "CALLS", line, in_test)
                    return
                if ftype in _JAVA_BUILTINS:
                    return
            if rname in _JAVA_BUILTINS or rname.startswith("System."):
                return
            resolved_static = resolve_type_ref(rname, enclosing_types)
            if resolved_static:
                emit(sid, f"{resolved_static}.{mname}", "CALLS", line, in_test)
                return
        raw_recv = node_text(data, receiver).strip()
        if (
            receiver.type
            not in {
                "method_invocation",
                "object_creation_expression",
                "parenthesized_expression",
                "cast_expression",
                "array_access",
            }
            and "(" not in raw_recv
            and "\n" not in raw_recv
            and not raw_recv.startswith("System.")
            and mname not in _JAVA_BUILTIN_METHODS
        ):
            emit(sid, f"?{raw_recv}.{mname}", "CALLS", line, in_test)

    for child in root.children:
        if child.type in _JAVA_TYPE_NODES:
            visit_type_decl(child, [])

    symbols.extend(_java_field_symbols_for_file(data, root, module, lines))
    skeleton = build_brace_skeleton(data, block_nodes)
    symbols.insert(
        0, Symbol(f"{module}:", "module", module, text, 1, max(1, len(lines)), 1)
    )
    return FileAnalysis(
        path,
        module,
        hashlib.sha256(source).hexdigest(),
        skeleton,
        tuple(symbols),
        tuple(sorted(set(edges), key=lambda e: (e.source, e.target, e.kind, e.line))),
    )
