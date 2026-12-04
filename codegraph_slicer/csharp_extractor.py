"""Static Tree-sitter extractor for C# source files (.cs)."""

import hashlib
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

_CS_TYPE_NODES = {
    "class_declaration",
    "record_declaration",
    "struct_declaration",
    "interface_declaration",
    "enum_declaration",
}

_CS_DECISIONS = {
    "if_statement",
    "for_statement",
    "foreach_statement",
    "while_statement",
    "do_statement",
    "catch_clause",
    "conditional_expression",
    "switch_section",
    "switch_expression_arm",
}

_CS_BUILTINS = {
    "bool",
    "byte",
    "sbyte",
    "char",
    "decimal",
    "double",
    "float",
    "int",
    "uint",
    "long",
    "ulong",
    "short",
    "ushort",
    "object",
    "string",
    "void",
    "var",
    "dynamic",
    "nint",
    "nuint",
    "Object",
    "String",
    "Boolean",
    "Byte",
    "SByte",
    "Char",
    "Decimal",
    "Double",
    "Single",
    "Int16",
    "Int32",
    "Int64",
    "UInt16",
    "UInt32",
    "UInt64",
    "Guid",
    "DateTime",
    "DateTimeOffset",
    "TimeSpan",
    "DateOnly",
    "TimeOnly",
    "Task",
    "ValueTask",
    "Exception",
    "SystemException",
    "ArgumentException",
    "ArgumentNullException",
    "ArgumentOutOfRangeException",
    "InvalidOperationException",
    "NotImplementedException",
    "NotSupportedException",
    "KeyNotFoundException",
    "TimeoutException",
    "OperationCanceledException",
    "TaskCanceledException",
    "List",
    "IList",
    "IEnumerable",
    "IAsyncEnumerable",
    "IReadOnlyList",
    "IReadOnlyCollection",
    "ICollection",
    "Dictionary",
    "IDictionary",
    "IReadOnlyDictionary",
    "HashSet",
    "ISet",
    "IReadOnlySet",
    "Queue",
    "Stack",
    "ConcurrentDictionary",
    "Array",
    "Enumerable",
    "Console",
    "Math",
    "Convert",
    "Environment",
    "CancellationToken",
    "CancellationTokenSource",
    "Action",
    "Func",
    "Predicate",
    "EventHandler",
    "Attribute",
    "Type",
    "IDisposable",
    "IAsyncDisposable",
    "IEquatable",
    "IComparable",
    "Span",
    "ReadOnlySpan",
    "Memory",
    "ReadOnlyMemory",
    "Nullable",
    "KeyValuePair",
    "Tuple",
    "ValueTuple",
    "Uri",
    "Stream",
    "MemoryStream",
    "StringBuilder",
    "Regex",
    "JsonSerializer",
    "HttpStatusCode",
}

_CS_BUILTIN_METHODS = {
    "ToString",
    "Equals",
    "GetHashCode",
    "GetType",
    "Add",
    "AddRange",
    "Remove",
    "RemoveAll",
    "Contains",
    "ContainsKey",
    "TryGetValue",
    "Clear",
    "ToList",
    "ToArray",
    "ToDictionary",
    "ToHashSet",
    "FirstOrDefault",
    "First",
    "LastOrDefault",
    "Last",
    "SingleOrDefault",
    "Single",
    "Any",
    "All",
    "Where",
    "Select",
    "SelectMany",
    "OrderBy",
    "OrderByDescending",
    "ThenBy",
    "ThenByDescending",
    "GroupBy",
    "Distinct",
    "Skip",
    "Take",
    "Count",
    "CountAsync",
    "ToListAsync",
    "FirstOrDefaultAsync",
    "SingleOrDefaultAsync",
    "AnyAsync",
    "Append",
    "AppendLine",
    "Format",
    "Join",
    "Split",
    "Trim",
    "TrimStart",
    "TrimEnd",
    "Replace",
    "StartsWith",
    "EndsWith",
    "Substring",
    "ToLower",
    "ToLowerInvariant",
    "ToUpper",
    "ToUpperInvariant",
    "IsNullOrEmpty",
    "IsNullOrWhiteSpace",
    "Parse",
    "TryParse",
    "ConfigureAwait",
    "FromResult",
    "WhenAll",
    "WhenAny",
    "Delay",
    "Run",
    "Dispose",
    "DisposeAsync",
}

_TEST_ATTRIBUTES = {
    "Fact",
    "Theory",
    "Test",
    "TestMethod",
    "TestCase",
    "TestFixture",
}

# #if/#elif/#else sections nest declarations one level down (#elif and #else
# are children of the preceding section).
_CS_PREPROC_SECTIONS = frozenset({"preproc_if", "preproc_elif", "preproc_else"})

# Statements whose locals go out of scope at their end. A foreach variable is
# scoped to its statement; a switch body is one declaration space.
_CS_LOCAL_SCOPES = frozenset({"block", "foreach_statement", "switch_body"})


def _decl_children(container):
    """Children of a declaration container with conditional-compilation sections
    flattened. Every branch is indexed (the union over build configurations), as
    statement-level code inside #if already is."""
    for child in container.children:
        if child.type in _CS_PREPROC_SECTIONS:
            yield from _decl_children(child)
        else:
            yield child


def _is_cs_decision(node) -> bool:
    return node.type in _CS_DECISIONS or binary_logic(node, ("&&", "||", "??"))


def _skip_cs_nested(node) -> bool:
    return node.type in _CS_TYPE_NODES or node.type in {
        "declaration_list",
        "enum_member_declaration_list",
        "lambda_expression",
        "anonymous_method_expression",
    }


def _strip_cs_source_root(path: str, source_root: str) -> str:
    rel = path.removeprefix(source_root)
    for prefix in ("src/", "app/"):
        if rel.startswith(prefix):
            return rel[len(prefix) :]
        marker = "/" + prefix
        if marker in rel:
            return rel.split(marker, 1)[1]
    return rel


def csharp_module_name(path: str, namespace: str | None, source_root: str = "") -> str:
    stem = PurePosixPath(path).stem
    if namespace:
        return f"{namespace}.{stem}"
    rel = _strip_cs_source_root(path, source_root)
    if rel.endswith(".cs"):
        rel = rel[:-3]
    return rel.replace("/", ".")


def _extract_namespace(data: bytes, root) -> str | None:
    for child in _decl_children(root):
        if child.type in {"file_scoped_namespace_declaration", "namespace_declaration"}:
            name_node = child.child_by_field_name("name")
            if name_node is not None:
                return node_text(data, name_node)
    return None


def _arity_suffix(params_node) -> str:
    """A backtick plus N for a type parameter or argument list of N entries, else ``""``.

    Generic arity is part of a C# type's identity (``Foo`` and ``Foo<T>`` are
    distinct types), so ids and lookups use the .NET metadata name ``Foo`1``.
    Counting commas also covers unbound ``Foo<,>``.
    """
    if params_node is None:
        return ""
    return f"`{sum(1 for c in params_node.children if c.type == ',') + 1}"


def _strip_arity(name: str) -> str:
    return name.split("`", 1)[0]


def _is_cs_builtin(type_name: str) -> bool:
    return _strip_arity(type_name) in _CS_BUILTINS


def _type_decl_name(data: bytes, decl_node, ident) -> str:
    return node_text(data, ident) + _arity_suffix(child_of_type(decl_node, "type_parameter_list"))


def _generic_name_text(data: bytes, generic_node) -> str | None:
    ident = child_of_type(generic_node, "identifier")
    if ident is None:
        return None
    return node_text(data, ident) + _arity_suffix(child_of_type(generic_node, "type_argument_list"))


def _base_type_name(data: bytes, type_node) -> str | None:
    if type_node is None:
        return None
    if type_node.type in {"predefined_type", "implicit_type"}:
        return node_text(data, type_node).strip()
    if type_node.type == "nullable_type":
        inner = type_node.child_by_field_name("type") or child_of_type(
            type_node, "identifier", "qualified_name", "generic_name", "predefined_type", "array_type"
        )
        return _base_type_name(data, inner)
    if type_node.type == "array_type":
        inner = type_node.child_by_field_name("type") or child_of_type(
            type_node, "identifier", "qualified_name", "generic_name", "predefined_type", "nullable_type"
        )
        return _base_type_name(data, inner)
    if type_node.type == "generic_name":
        return _generic_name_text(data, type_node)
    if type_node.type == "qualified_name":
        right = type_node.child_by_field_name("name")
        if right is not None and right.type == "generic_name":
            qual = type_node.child_by_field_name("qualifier")
            inner = _generic_name_text(data, right)
            if qual is not None and inner is not None:
                return f"{node_text(data, qual)}.{inner}"
        return node_text(data, type_node)
    if type_node.type in {"identifier", "alias_qualified_name"}:
        return node_text(data, type_node)
    return None


def _all_type_identifiers(data: bytes, node) -> list[tuple[str, int]]:
    if node is None:
        return []
    found: list[tuple[str, int]] = []
    stack = [node]
    while stack:
        current = stack.pop()
        if current.type in {"predefined_type", "implicit_type"}:
            continue
        if current.type == "qualified_name":
            bname = _base_type_name(data, current)
            if bname:
                found.append((bname, start_line(current)))
            targs = child_of_type(current, "type_argument_list")
            if targs is not None:
                stack.append(targs)
            else:
                right = current.child_by_field_name("name")
                if right is not None and right.type == "generic_name":
                    rtargs = child_of_type(right, "type_argument_list")
                    if rtargs is not None:
                        stack.append(rtargs)
            continue
        if current.type == "generic_name":
            gname = _generic_name_text(data, current)
            if gname is not None:
                found.append((gname, start_line(current)))
            targs = child_of_type(current, "type_argument_list")
            if targs is not None:
                stack.append(targs)
            continue
        if current.type == "identifier":
            found.append((node_text(data, current), start_line(current)))
            continue
        stack.extend(reversed(current.children))
    return found


def _extract_call_args(arg_list) -> list:
    if arg_list is None:
        return []
    return [c for c in arg_list.children if c.type == "argument"]


def _extract_param_types(data: bytes, param_list) -> tuple[str | None, ...]:
    if param_list is None:
        return ()
    out: list[str | None] = []
    for c in param_list.children:
        if c.type == "parameter":
            pt_node = c.child_by_field_name("type")
            out.append(_base_type_name(data, pt_node))
    return tuple(out)


def _infer_cs_arg_type(
    data: bytes, arg_node, local_types: dict[str, str], field_types: dict[str, str]
) -> str | None:
    expr = None
    for ch in arg_node.children:
        if ch.is_named and ch.type != "identifier" or (ch.type == "identifier" and ch.next_sibling is None):
            expr = ch
    if expr is None:
        return None
    if expr.type == "integer_literal":
        txt = node_text(data, expr).strip()
        return "long" if txt.endswith(("L", "l")) else "int"
    if expr.type == "real_literal":
        txt = node_text(data, expr).strip()
        return "decimal" if txt.endswith(("M", "m")) else ("float" if txt.endswith(("F", "f")) else "double")
    if expr.type in {"string_literal", "interpolated_string_expression", "verbatim_string_literal"}:
        return "string"
    if expr.type == "boolean_literal":
        return "bool"
    if expr.type == "character_literal":
        return "char"
    if expr.type == "object_creation_expression":
        tn = expr.child_by_field_name("type")
        return _base_type_name(data, tn)
    if expr.type == "identifier":
        name = node_text(data, expr)
        return local_types.get(name) or field_types.get(name)
    return None


def _param_matches_arg(pt: str | None, at: str | None) -> bool:
    if not at or not pt or at == "?":
        return True
    if pt == at:
        return True
    if {pt, at} in ({"string", "String"}, {"int", "Int32"}, {"long", "Int64"}, {"bool", "Boolean"}, {"object", "Object"}):
        return True
    return False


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
    cands = by_arity.get(len(arg_nodes), [])
    if not cands:
        return [f"{class_sid}.{mname}"]
    arg_types = [_infer_cs_arg_type(data, a, local_types, field_types) for a in arg_nodes]
    matched = [
        m_sid
        for ptypes, m_sid in cands
        if all(_param_matches_arg(pt, at) for pt, at in zip(ptypes, arg_types))
    ]
    if matched:
        return matched
    return [m_sid for _, m_sid in cands]


def _extract_attributes(data: bytes, decl_node) -> list[tuple[str, int]]:
    attrs: list[tuple[str, int]] = []
    for child in decl_node.children:
        if child.type == "attribute_list":
            for attr in child.children:
                if attr.type == "attribute":
                    name_node = attr.child_by_field_name("name")
                    if name_node is not None:
                        attrs.append((node_text(data, name_node), start_line(attr)))
    return attrs


def extract_csharp_file(
    path: str, source: bytes, source_root: str = ""
) -> FileAnalysis:
    text, data, root = parse_tree(source, path, "c_sharp")
    namespace = _extract_namespace(data, root)
    module = csharp_module_name(path, namespace, source_root)
    lines = split_source_lines(text)
    file_is_test = is_test_path(path)

    symbols: list[Symbol] = []
    edges: list[Edge] = []
    block_nodes: list = []

    imports: dict[str, str] = {}
    local_types_defined: dict[str, str] = {}
    partial_sids: set[str] = set()
    pkg_scope = namespace or "__default_ns__"

    edges.append(Edge(module, pkg_scope, "WILDCARD_IMPORT", 0))

    def _ns_prefix(ns: str | None) -> list[str]:
        # The module is named after the file's first namespace; a type declared in
        # any other namespace of the same file carries that namespace in its
        # qualname so same-named types in sibling namespaces get distinct ids.
        if ns is None or ns == namespace:
            return []
        return ns.split(".")

    def _child_ns(ns_decl, outer_ns: str | None) -> str | None:
        ns_node = ns_decl.child_by_field_name("name")
        if ns_node is None:
            return outer_ns
        name = node_text(data, ns_node)
        return f"{outer_ns}.{name}" if outer_ns else name

    def _collect_local_types(node, type_scope: list[str], cur_ns: str | None):
        # cur_ns is None at the root: root-level types belong to the file-scoped
        # namespace, or are treated as the file's primary namespace.
        if node.type in {"file_scoped_namespace_declaration", "namespace_declaration"}:
            ns_name = _child_ns(node, cur_ns)
            if ns_name and ns_name != namespace:
                edges.append(Edge(module, ns_name, "WILDCARD_IMPORT", 0))
            if node.type == "namespace_declaration":
                body = node.child_by_field_name("body")
                if body is not None:
                    for ch in _decl_children(body):
                        _collect_local_types(ch, type_scope, ns_name)
            return
        if node.type in _CS_TYPE_NODES:
            ident = node.child_by_field_name("name")
            if ident is not None:
                eff_ns = cur_ns if cur_ns is not None else namespace
                prefix = _ns_prefix(eff_ns)
                tname = _type_decl_name(data, node, ident)
                tparts = [*type_scope, tname]
                type_qual = ".".join(tparts)
                qualname = ".".join([*prefix, *tparts])
                sid = f"{module}:{qualname}"
                local_types_defined[qualname] = sid
                ns_scope = eff_ns or pkg_scope
                edges.append(Edge(f"{module}.{qualname}", sid, "ALIAS", 0))
                edges.append(Edge(f"{ns_scope}.{type_qual}", sid, "ALIAS", 0))
                if not type_scope and not prefix:
                    local_types_defined[tname] = sid
                bnode = node.child_by_field_name("body")
                if bnode is not None:
                    for ch in _decl_children(bnode):
                        _collect_local_types(ch, tparts, cur_ns)

    for child in _decl_children(root):
        _collect_local_types(child, [], None)

    def _collect_usings(container):
        for child in _decl_children(container):
            if child.type == "using_directive":
                line = start_line(child)
                alias_node = child.child_by_field_name("name")
                is_static = any(c.type == "static" for c in child.children)
                target_node = None
                for c in child.children:
                    if c is alias_node:
                        continue
                    if c.type in {"identifier", "qualified_name", "alias_qualified_name"}:
                        target_node = c
                if target_node is None:
                    continue
                imp_target = node_text(data, target_node)
                edges.append(Edge(f"{module}:", imp_target, "IMPORTS", line))
                if file_is_test:
                    edges.append(Edge(f"{module}:", imp_target, "TESTS", line))
                if alias_node is not None:
                    alias_name = node_text(data, alias_node)
                    imports[alias_name] = imp_target
                    edges.append(Edge(f"{module}.{alias_name}", imp_target, "ALIAS", 0))
                else:
                    edges.append(Edge(module, imp_target, "WILDCARD_IMPORT", 0))
                    if any(c.type == "global" for c in child.children):
                        # Applies to every file of the project; the store fans it out.
                        edges.append(Edge(module, imp_target, "GLOBAL_USING", 0))
                    if is_static:
                        short = imp_target.rsplit(".", 1)[-1]
                        imports[short] = imp_target
            elif child.type == "namespace_declaration":
                body = child.child_by_field_name("body")
                if body is not None:
                    _collect_usings(body)

    _collect_usings(root)

    def resolve_type_ref(type_name: str, enclosing_types: list[str]) -> str | None:
        if not type_name:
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
        # A type declared in this file wins over these guesses: a lone capital
        # is presumed a type parameter, a builtin name a framework type.
        if _is_cs_builtin(type_name) or (len(type_name) == 1 and type_name.isupper()):
            return None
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

    def emit_attribute_uses(owner_sid: str, decl_node, enclosing_types: list[str], in_test: bool = False) -> bool:
        has_test_attr = False
        for attr_name, line in _extract_attributes(data, decl_node):
            short = attr_name.rsplit(".", 1)[-1]
            if short in _TEST_ATTRIBUTES or short.removesuffix("Attribute") in _TEST_ATTRIBUTES:
                has_test_attr = True
            # `[Audit]` names class AuditAttribute or class Audit. Prefer whichever
            # this file declares; otherwise leave both for the store to bind.
            names = [attr_name] if short.endswith("Attribute") else [f"{attr_name}Attribute", attr_name]
            resolved_all = [r for n in names if (r := resolve_type_ref(n, enclosing_types)) is not None]
            declared_here = [r for r in resolved_all if r.startswith(f"{module}:")]
            for resolved in declared_here[:1] or resolved_all:
                emit(owner_sid, resolved, "USES_TYPE", line, in_test or has_test_attr)
        return has_test_attr

    def visit_type_decl(node, type_scope: list[str], ns: str | None):
        ident = node.child_by_field_name("name")
        if ident is None:
            return
        type_name = _type_decl_name(data, node, ident)
        type_parts = [*type_scope, type_name]
        qual_parts = [*_ns_prefix(ns), *type_parts]
        qualname = ".".join(qual_parts)
        sid = f"{module}:{qualname}"
        body_node = node.child_by_field_name("body")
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
        if len(qual_parts) > 1:
            edges.append(Edge(f"{module}.{qualname}", sid, "ALIAS", 0))
        if any(c.type == "modifier" and node_text(data, c).strip() == "partial" for c in node.children):
            # Parts of one partial type live in different files under file-specific
            # ids; the store joins them by their namespace-qualified name.
            partial_sids.add(sid)
            edges.append(Edge(sid, f"{ns or pkg_scope}.{'.'.join(type_parts)}", "PARTIAL_TYPE", 0))
        if node.type == "interface_declaration":
            edges.append(Edge(sid, "*", "ABC_METHOD", 0))

        type_is_test = emit_attribute_uses(sid, node, qual_parts)

        superclass_target: str | None = None
        base_list = child_of_type(node, "base_list")
        if base_list is not None:
            for base_child in base_list.children:
                if base_child.type in {":", ","}:
                    continue
                target_type_node = base_child
                if base_child.type == "primary_constructor_base_type":
                    target_type_node = base_child.child_by_field_name("type") or base_child.children[0]
                base_name = _base_type_name(data, target_type_node)
                if base_name:
                    resolved_base = resolve_type_ref(base_name, qual_parts)
                    if resolved_base:
                        if superclass_target is None and node.type != "interface_declaration":
                            superclass_target = resolved_base
                        emit(sid, resolved_base, "INHERITS", start_line(base_child), type_is_test)
                if target_type_node is not None and target_type_node.type == "generic_name":
                    targs = child_of_type(target_type_node, "type_argument_list")
                    emit_type_uses(sid, targs, qual_parts, type_is_test)

        field_types: dict[str, str] = {}
        primary_params = child_of_type(node, "parameter_list")
        if primary_params is not None:
            for param in primary_params.children:
                if param.type == "parameter":
                    ptype_node = param.child_by_field_name("type")
                    pident = param.child_by_field_name("name")
                    emit_type_uses(sid, ptype_node, qual_parts, type_is_test)
                    base_t = _base_type_name(data, ptype_node)
                    if pident is not None and base_t is not None:
                        field_types[node_text(data, pident)] = base_t

        if body_node is None:
            return

        own_methods: set[str] = set()
        overload_arities: dict[str, dict[int, list[tuple[tuple[str | None, ...], str]]]] = {}
        pre_counts: dict[str, int] = {}
        for member in _decl_children(body_node):
            if member.type in {"method_declaration", "constructor_declaration"}:
                m_ident = member.child_by_field_name("name")
                if m_ident is not None:
                    m_name = node_text(data, m_ident)
                    own_methods.add(m_name)
                    cnt = pre_counts.get(m_name, 0) + 1
                    pre_counts[m_name] = cnt
                    m_sid = f"{sid}.{m_name}" if cnt == 1 else f"{sid}.{m_name}#{cnt}"
                    m_params = member.child_by_field_name("parameters")
                    ptypes = _extract_param_types(data, m_params)
                    overload_arities.setdefault(m_name, {}).setdefault(
                        len(ptypes), []
                    ).append((ptypes, m_sid))
            elif member.type == "field_declaration":
                vdecl = child_of_type(member, "variable_declaration")
                if vdecl is not None:
                    ftype_node = vdecl.child_by_field_name("type")
                    emit_type_uses(sid, ftype_node, qual_parts, type_is_test)
                    base_t = _base_type_name(data, ftype_node)
                    for decl in vdecl.children:
                        if decl.type == "variable_declarator":
                            fident = decl.child_by_field_name("name")
                            if fident is not None and base_t is not None:
                                field_types[node_text(data, fident)] = base_t
            elif member.type == "property_declaration":
                ptype_node = member.child_by_field_name("type")
                pident = member.child_by_field_name("name")
                emit_type_uses(sid, ptype_node, qual_parts, type_is_test)
                emit_attribute_uses(sid, member, qual_parts, type_is_test)
                base_t = _base_type_name(data, ptype_node)
                if pident is not None and base_t is not None:
                    field_types[node_text(data, pident)] = base_t

        method_counts: dict[str, int] = {}
        for member in _decl_children(body_node):
            if member.type in _CS_TYPE_NODES:
                visit_type_decl(member, type_parts, ns)
            elif member.type in {"method_declaration", "constructor_declaration"}:
                visit_executable(
                    member,
                    sid,
                    qual_parts,
                    field_types,
                    own_methods,
                    overload_arities,
                    superclass_target,
                    method_counts,
                    type_is_test,
                )
            elif member.type in {"field_declaration", "property_declaration"}:
                _scan_cs_expressions(
                    member,
                    sid,
                    sid,
                    qual_parts,
                    field_types,
                    own_methods,
                    overload_arities,
                    {},
                    superclass_target,
                    type_is_test,
                )

    def _scan_cs_expressions(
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
        for desc in scoped_descendants(
            root_expr,
            {*_CS_TYPE_NODES, *_CS_LOCAL_SCOPES, "lambda_expression", "anonymous_method_expression"},
            {*_CS_LOCAL_SCOPES, "lambda_expression", "anonymous_method_expression"},
        ):
            if desc.id != root_expr.id and desc.type in _CS_LOCAL_SCOPES:
                # Locals declared inside end with the scope; outer ones stay visible.
                _scan_cs_expressions(
                    desc,
                    sid,
                    class_sid,
                    enclosing_types,
                    field_types,
                    own_methods,
                    overload_arities,
                    dict(local_types),
                    superclass_target,
                    in_test,
                )
                continue
            if desc.id != root_expr.id and desc.type in {"lambda_expression", "anonymous_method_expression"}:
                cb_local_types = dict(local_types)
                lparams = desc.child_by_field_name("parameters")
                if lparams is not None:
                    for p in lparams.children:
                        if p.type == "parameter":
                            ptype = p.child_by_field_name("type")
                            emit_type_uses(sid, ptype, enclosing_types, in_test)
                            pident = p.child_by_field_name("name")
                            base_t = _base_type_name(data, ptype)
                            if pident is not None:
                                cb_local_types[node_text(data, pident)] = base_t or "?"
                        elif p.type == "identifier":
                            cb_local_types[node_text(data, p)] = "?"
                else:
                    single_p = child_of_type(desc, "identifier")
                    if single_p is not None:
                        cb_local_types[node_text(data, single_p)] = "?"
                lbody = desc.child_by_field_name("body") or desc.children[-1]
                _scan_cs_expressions(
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
            if desc.type == "local_declaration_statement":
                vdecl = child_of_type(desc, "variable_declaration")
                if vdecl is not None:
                    ltype = vdecl.child_by_field_name("type")
                    emit_type_uses(sid, ltype, enclosing_types, in_test)
                    base_t = _base_type_name(data, ltype)
                    for decl in vdecl.children:
                        if decl.type == "variable_declarator":
                            vident = decl.child_by_field_name("name")
                            init_creation = child_of_type(decl, "object_creation_expression")
                            inferred_t = base_t
                            if (inferred_t is None or inferred_t == "var") and init_creation is not None:
                                ctype = init_creation.child_by_field_name("type")
                                inferred_t = _base_type_name(data, ctype)
                            if vident is not None:
                                local_types[node_text(data, vident)] = inferred_t or "?"
            elif desc.type == "foreach_statement":
                ftype = desc.child_by_field_name("type")
                emit_type_uses(sid, ftype, enclosing_types, in_test)
                left = desc.child_by_field_name("left")
                base_t = _base_type_name(data, ftype)
                if left is not None and left.type == "identifier" and base_t and base_t != "var":
                    local_types[node_text(data, left)] = base_t
            elif desc.type == "object_creation_expression":
                ctype = desc.child_by_field_name("type")
                base_t = _base_type_name(data, ctype)
                if base_t:
                    resolved_t = resolve_type_ref(base_t, enclosing_types)
                    if resolved_t:
                        emit(sid, resolved_t, "CALLS", start_line(desc), in_test)
                        ctor_name = _strip_arity(base_t)
                        if resolved_t == class_sid and ctor_name in own_methods:
                            ctor_args = _extract_call_args(desc.child_by_field_name("arguments"))
                            for ct in _select_overload_targets(
                                ctor_name,
                                ctor_args,
                                class_sid,
                                overload_arities,
                                data,
                                local_types,
                                field_types,
                            ):
                                emit(sid, ct, "CALLS", start_line(desc), in_test)
                if ctype is not None:
                    emit_type_uses(sid, ctype, enclosing_types, in_test)
            elif desc.type == "invocation_expression":
                _handle_invocation(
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
        type_is_test: bool,
    ):
        ident = node.child_by_field_name("name")
        if ident is None:
            return
        mname = node_text(data, ident)
        count = method_counts.get(mname, 0) + 1
        method_counts[mname] = count
        primary_sid = f"{class_sid}.{mname}"
        sid = primary_sid if count == 1 else f"{primary_sid}#{count}"

        body_block = node.child_by_field_name("body")
        if body_block is not None and body_block.type == "block":
            block_nodes.append(body_block)

        s_line = start_line(node)
        e_line = end_line(node)

        sig = signature_before_body(data, node, body_block)
        cx = (
            compute_complexity(node, _is_cs_decision, _skip_cs_nested)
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

        in_test = type_is_test or emit_attribute_uses(sid, node, enclosing_types, type_is_test)

        ret_type = node.child_by_field_name("returns")
        emit_type_uses(sid, ret_type, enclosing_types, in_test)

        local_types: dict[str, str] = {}
        params = node.child_by_field_name("parameters")
        if params is not None:
            for param in params.children:
                if param.type == "parameter":
                    ptype = param.child_by_field_name("type")
                    emit_type_uses(sid, ptype, enclosing_types, in_test)
                    pident = param.child_by_field_name("name")
                    base_t = _base_type_name(data, ptype)
                    if pident is not None:
                        local_types[node_text(data, pident)] = base_t or "?"

        if body_block is None:
            return

        _scan_cs_expressions(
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

    def _handle_invocation(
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
        arg_list = call_node.child_by_field_name("arguments")
        arg_nodes = _extract_call_args(arg_list)
        func_node = call_node.child_by_field_name("function")
        if func_node is None:
            return

        if func_node.type in {"identifier", "generic_name"}:
            mname = _strip_arity(_base_type_name(data, func_node) or "")
            if not mname:
                return
            own_targets = _select_overload_targets(
                mname, arg_nodes, class_sid, overload_arities, data, local_types, field_types
            )
            if mname in imports:
                emit(sid, imports[mname], "CALLS", line, in_test)
            elif mname in own_methods:
                for ot in own_targets:
                    emit(sid, ot, "CALLS", line, in_test)
            elif class_sid in partial_sids:
                # May live in another part or in a base declared by another part;
                # the store resolves it through the joined parts' MRO.
                emit(sid, f"{class_sid}.{mname}", "CALLS", line, in_test)
            elif superclass_target:
                emit(sid, f"{superclass_target}.{mname}", "CALLS", line, in_test)
            else:
                emit(sid, f"{module}{MODULE_END}{mname}", "CALLS", line, in_test)
            if func_node.type == "generic_name":
                emit_type_uses(sid, child_of_type(func_node, "type_argument_list"), enclosing_types, in_test)
            return

        receiver = None
        member_node = None
        if func_node.type == "member_access_expression":
            receiver = func_node.child_by_field_name("expression")
            member_node = func_node.child_by_field_name("name")
        elif func_node.type == "conditional_access_expression":
            receiver = func_node.child_by_field_name("condition")
            binding = child_of_type(func_node, "member_binding_expression")
            if binding is not None:
                member_node = binding.child_by_field_name("name")

        if member_node is None:
            return
        mname = _strip_arity(_base_type_name(data, member_node) or "")
        if not mname:
            return
        if member_node.type == "generic_name":
            emit_type_uses(sid, child_of_type(member_node, "type_argument_list"), enclosing_types, in_test)

        own_targets = _select_overload_targets(
            mname, arg_nodes, class_sid, overload_arities, data, local_types, field_types
        )

        def emit_member_calls(owner: str):
            # A receiver of this very type keeps the argument-matched overload; for
            # another type the overload list lives in its file, so the store links
            # every overload of the unsuffixed name.
            for t in own_targets if owner == class_sid and mname in own_methods else [f"{owner}.{mname}"]:
                emit(sid, t, "CALLS", line, in_test)

        if receiver is None:
            if mname in own_methods:
                for ot in own_targets:
                    emit(sid, ot, "CALLS", line, in_test)
            elif superclass_target:
                emit(sid, f"{superclass_target}.{mname}", "CALLS", line, in_test)
            return

        if receiver.type in {"this", "this_expression"}:
            for ot in own_targets:
                emit(sid, ot, "CALLS", line, in_test)
            return
        if receiver.type in {"base", "base_expression"}:
            if superclass_target:
                emit(sid, f"{superclass_target}.{mname}", "CALLS", line, in_test)
            return
        if receiver.type == "member_access_expression":
            sub_expr = receiver.child_by_field_name("expression")
            sub_name = receiver.child_by_field_name("name")
            if sub_expr is not None and sub_expr.type in {"this", "this_expression"} and sub_name is not None:
                fname = node_text(data, sub_name)
                ftype = field_types.get(fname)
                if ftype:
                    resolved = resolve_type_ref(ftype, enclosing_types)
                    if resolved:
                        emit_member_calls(resolved)
                        return
                emit(sid, f"?this.{fname}.{mname}", "CALLS", line, in_test)
                return

        if receiver.type in {"identifier", "qualified_name", "member_access_expression"}:
            rname = node_text(data, receiver)
            if rname in local_types:
                ltype = local_types[rname]
                if ltype and ltype != "?":
                    resolved = resolve_type_ref(ltype, enclosing_types)
                    if resolved:
                        emit_member_calls(resolved)
                        return
                if mname not in _CS_BUILTIN_METHODS and not _is_cs_builtin(ltype):
                    emit(sid, f"?{rname}.{mname}", "CALLS", line, in_test)
                return
            if rname in field_types:
                ftype = field_types[rname]
                resolved = resolve_type_ref(ftype, enclosing_types)
                if resolved:
                    emit_member_calls(resolved)
                    return
                if _is_cs_builtin(ftype):
                    return
            if rname in _CS_BUILTINS or rname.startswith("System."):
                return
            if receiver.type in {"identifier", "qualified_name"}:
                resolved_static = resolve_type_ref(rname, enclosing_types)
                if resolved_static:
                    emit_member_calls(resolved_static)
                    return

        raw_recv = node_text(data, receiver).strip()
        if (
            receiver.type
            not in {
                "invocation_expression",
                "object_creation_expression",
                "implicit_object_creation_expression",
                "parenthesized_expression",
                "cast_expression",
                "element_access_expression",
            }
            and "(" not in raw_recv
            and "\n" not in raw_recv
            and not raw_recv.startswith("System.")
            and mname not in _CS_BUILTIN_METHODS
        ):
            emit(sid, f"?{raw_recv}.{mname}", "CALLS", line, in_test)

    # Top-level statements (C# 9) run in a synthesized entry point; attribute
    # their calls to the module, as module-level code is for Python and TS.
    # Locals declared by one statement stay in scope for the following ones.
    top_level_locals: dict[str, str] = {}

    def _visit_top(container, cur_ns: str | None):
        for child in _decl_children(container):
            if child.type == "global_statement":
                _scan_cs_expressions(
                    child, f"{module}:", f"{module}:", [], {}, set(), {}, top_level_locals, None, False
                )
            elif child.type in _CS_TYPE_NODES:
                visit_type_decl(child, [], cur_ns if cur_ns is not None else namespace)
            elif child.type == "namespace_declaration":
                body = child.child_by_field_name("body")
                if body is not None:
                    _visit_top(body, _child_ns(child, cur_ns))

    _visit_top(root, None)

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
