"""Static Tree-sitter extractor for C# source files (.cs)."""

import hashlib
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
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


# CLR metadata names of overloadable operators: (unary, binary). These are the
# names reflection and stack traces show, and they stay anchorable identifiers.
_CS_OPERATOR_NAMES: dict[str, tuple[str | None, str | None]] = {
    "+": ("UnaryPlus", "Addition"),
    "-": ("UnaryNegation", "Subtraction"),
    "*": (None, "Multiply"),
    "/": (None, "Division"),
    "%": (None, "Modulus"),
    "&": (None, "BitwiseAnd"),
    "|": (None, "BitwiseOr"),
    "^": (None, "ExclusiveOr"),
    "<<": (None, "LeftShift"),
    ">>": (None, "RightShift"),
    ">>>": (None, "UnsignedRightShift"),
    "==": (None, "Equality"),
    "!=": (None, "Inequality"),
    "<": (None, "LessThan"),
    ">": (None, "GreaterThan"),
    "<=": (None, "LessThanOrEqual"),
    ">=": (None, "GreaterThanOrEqual"),
    "!": ("LogicalNot", None),
    "~": ("OnesComplement", None),
    "++": ("Increment", None),
    "--": ("Decrement", None),
    "true": ("True", None),
    "false": ("False", None),
}

# Members other than methods and constructors whose bodies run code.
_CS_ACCESSOR_MEMBERS = frozenset({"property_declaration", "indexer_declaration", "event_declaration"})
_CS_EXECUTABLE_MEMBERS = frozenset(
    {
        "method_declaration",
        "constructor_declaration",
        "operator_declaration",
        "conversion_operator_declaration",
        "destructor_declaration",
        *_CS_ACCESSOR_MEMBERS,
    }
)

# Members named by the CLR rather than by their declaration.
_CS_FIXED_MEMBER_NAMES = {"indexer_declaration": "Item", "destructor_declaration": "Finalize"}

_CS_NAMESPACE_DECLS = frozenset({"file_scoped_namespace_declaration", "namespace_declaration"})
_CS_FUNCTION_EXPRS = frozenset({"lambda_expression", "anonymous_method_expression"})
_CS_THIS = frozenset({"this", "this_expression"})
_CS_BASE = frozenset({"base", "base_expression"})

# `T?` and `T[]` name the type of their element; the field is missing on some
# grammar versions, so fall back to the first child that names a type.
_CS_WRAPPER_TYPE_CHILDREN = {
    "nullable_type": ("identifier", "qualified_name", "generic_name", "predefined_type", "array_type"),
    "array_type": ("identifier", "qualified_name", "generic_name", "predefined_type", "nullable_type"),
}

# Literal argument types, for overload selection.
_CS_LITERAL_TYPES = {
    "string_literal": "string",
    "interpolated_string_expression": "string",
    "verbatim_string_literal": "string",
    "boolean_literal": "bool",
    "character_literal": "char",
}

# Receivers whose member call text is not a stable name: the call result,
# a construction, a cast or an index.
_CS_COMPUTED_RECEIVERS = frozenset(
    {
        "invocation_expression",
        "object_creation_expression",
        "implicit_object_creation_expression",
        "parenthesized_expression",
        "cast_expression",
        "element_access_expression",
    }
)


@dataclass(frozen=True)
class _Overload:
    """One declaration of a method name: the types of its parameters before any
    `params` array, how many of them lack a default, and whether a `params`
    array takes any further arguments."""

    sid: str
    ptypes: tuple[str | None, ...]
    required: int
    variadic: bool

    def admits(self, n_args: int) -> bool:
        return self.required <= n_args and (self.variadic or n_args <= len(self.ptypes))

    def exact(self, n_args: int) -> bool:
        """Every parameter gets an argument: no default and no params array,
        which a lone argument may fill in normal or expanded form."""
        return not self.variadic and n_args == len(self.ptypes)


OverloadIndex = dict[str, list[_Overload]]


def _executable_body(node):
    """The node holding a member's executable code, or None when it has none.
    An auto-property (`{ get; set; }`) has none: its initializer belongs to the
    type, as a field initializer does."""
    if node.type in _CS_ACCESSOR_MEMBERS:
        value = node.child_by_field_name("value")
        if value is not None and value.type == "arrow_expression_clause":
            return value
        accessors = node.child_by_field_name("accessors")
        if accessors is not None and any(
            a.child_by_field_name("body") is not None for a in accessors.named_children
        ):
            return accessors
        return None
    return node.child_by_field_name("body")


def _operator_clr_name(op_text: str, n_params: int) -> str | None:
    """CLR name of an overloadable operator; `-` with one operand is unary."""
    unary, binary = _CS_OPERATOR_NAMES.get(op_text, (None, None))
    return (unary if n_params == 1 else binary) or unary or binary


def _operator_symbol_name(data: bytes, node) -> str | None:
    op = node.child_by_field_name("operator")
    if op is None:
        return None
    params = node.child_by_field_name("parameters")
    n_params = sum(1 for p in params.named_children if p.type == "parameter") if params else 0
    base = _operator_clr_name(node_text(data, op), n_params)
    if base is None:
        return None
    checked = any(c.type == "checked" for c in node.children)
    return f"op_{'Checked' if checked else ''}{base}"


def _member_symbol_name(data: bytes, node) -> str | None:
    """Symbol name of an executable member: its own name for methods,
    constructors, properties and events, the CLR name for the rest."""
    if node.type == "operator_declaration":
        return _operator_symbol_name(data, node)
    if node.type == "conversion_operator_declaration":
        return "op_Implicit" if any(c.type == "implicit" for c in node.children) else "op_Explicit"
    fixed = _CS_FIXED_MEMBER_NAMES.get(node.type)
    if fixed is not None:
        return fixed
    ident = node.child_by_field_name("name")
    return node_text(data, ident) if ident is not None else None


def _overload_sid(owner_sid: str, name: str, count: int) -> str:
    """Id of the count-th member named `name`: overloads after the first get `#N`.
    Overload indexing and member visiting must agree on it."""
    return f"{owner_sid}.{name}" if count == 1 else f"{owner_sid}.{name}#{count}"


def _decl_children(container):
    """Children of a declaration container with conditional-compilation sections
    flattened. Every branch is indexed (the union over build configurations), as
    statement-level code inside #if already is."""
    for child in container.children:
        if child.type in _CS_PREPROC_SECTIONS:
            yield from _decl_children(child)
        elif child.type == "file_scoped_namespace_declaration":
            # tree-sitter-c-sharp >= 0.24 nests the declarations after `namespace X;`
            # inside this node; 0.23 left them as root siblings. Yield both shapes flat.
            yield child
            name = child.child_by_field_name("name")
            yield from (c for c in _decl_children(child) if c != name)
        else:
            yield child


def _decl_text(data: bytes, node) -> str:
    """`node`'s source by its byte span, not its lines, so a declaration sharing a
    line with another holds only itself. The indentation before a declaration
    that starts its line is kept, and CRLF reads as LF, as in the file's lines."""
    line_start = data.rfind(b"\n", 0, node.start_byte) + 1
    start = line_start if data[line_start : node.start_byte].isspace() else node.start_byte
    return data[start : node.end_byte].decode("utf-8").replace("\r\n", "\n")


def _body_decls(node):
    """Declarations in `node`'s body; none when it has no body."""
    body = node.child_by_field_name("body")
    return _decl_children(body) if body is not None else ()


def _has_modifier(data: bytes, node, word: str) -> bool:
    return any(c.type == "modifier" and node_text(data, c).strip() == word for c in node.children)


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
    """The namespace of the file's root-level types, which names its module.

    A file-scoped namespace holds every root-level type. Without one, root-level
    types are in the global namespace (None); a file with none is named after
    its first namespace block.
    """
    first_block = None
    for child in _decl_children(root):
        if child.type in _CS_TYPE_NODES:
            return None
        name_node = child.child_by_field_name("name") if child.type in _CS_NAMESPACE_DECLS else None
        if name_node is None:
            continue
        if child.type == "file_scoped_namespace_declaration":
            return node_text(data, name_node)
        first_block = first_block or node_text(data, name_node)
    return first_block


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


def _qualified_type_name(data: bytes, type_node) -> str:
    """`A.B.Foo<T>` as `A.B.Foo`1`: arity goes on the rightmost name only."""
    right = type_node.child_by_field_name("name")
    if right is not None and right.type == "generic_name":
        qual = type_node.child_by_field_name("qualifier")
        inner = _generic_name_text(data, right)
        if qual is not None and inner is not None:
            return f"{node_text(data, qual)}.{inner}"
    return node_text(data, type_node)


def _base_type_name(data: bytes, type_node) -> str | None:
    if type_node is None:
        return None
    kind = type_node.type
    if kind in {"predefined_type", "implicit_type"}:
        return node_text(data, type_node).strip()
    if kind in _CS_WRAPPER_TYPE_CHILDREN:
        inner = type_node.child_by_field_name("type") or child_of_type(type_node, *_CS_WRAPPER_TYPE_CHILDREN[kind])
        return _base_type_name(data, inner)
    if kind == "generic_name":
        return _generic_name_text(data, type_node)
    if kind == "qualified_name":
        return _qualified_type_name(data, type_node)
    if kind in {"identifier", "alias_qualified_name"}:
        return node_text(data, type_node)
    return None


def _present(node) -> list:
    return [node] if node is not None else []


def _qualified_type_args(qualified) -> list:
    """Type argument list of a qualified type name, on itself or its rightmost name."""
    targs = child_of_type(qualified, "type_argument_list")
    if targs is not None:
        return [targs]
    right = qualified.child_by_field_name("name")
    if right is not None and right.type == "generic_name":
        return _present(child_of_type(right, "type_argument_list"))
    return []


def _type_ref_step(data: bytes, node) -> tuple[str | None, list]:
    """The type name `node` itself references, if any, and the children that
    may reference more."""
    kind = node.type
    if kind in {"predefined_type", "implicit_type"}:
        return None, []
    if kind == "qualified_name":
        return _base_type_name(data, node), _qualified_type_args(node)
    if kind == "generic_name":
        return _generic_name_text(data, node), _present(child_of_type(node, "type_argument_list"))
    if kind == "identifier":
        return node_text(data, node), []
    if kind == "tuple_element":
        # `(Foo a, Foo b)`: the element name is not a type.
        return None, _present(node.child_by_field_name("type"))
    return None, list(reversed(node.children))


def _all_type_identifiers(data: bytes, node) -> list[tuple[str, int]]:
    found: list[tuple[str, int]] = []
    stack = _present(node)
    while stack:
        current = stack.pop()
        name, children = _type_ref_step(data, current)
        if name:
            found.append((name, start_line(current)))
        stack.extend(children)
    return found


def _type_param_names(data: bytes, decl_node) -> frozenset[str]:
    tparams = child_of_type(decl_node, "type_parameter_list")
    if tparams is None:
        return frozenset()
    return frozenset(
        node_text(data, name)
        for tp in tparams.children
        if tp.type == "type_parameter" and (name := tp.child_by_field_name("name")) is not None
    )


def _extract_call_args(arg_list) -> list:
    if arg_list is None:
        return []
    return [c for c in arg_list.children if c.type == "argument"]


def _overload_of(data: bytes, sid: str, param_list) -> _Overload:
    params = [c for c in param_list.children if c.type == "parameter"] if param_list is not None else []
    ptypes = tuple(_base_type_name(data, c.child_by_field_name("type")) for c in params)
    required = sum(1 for c in params if child_of_type(c, "=") is None)
    # The grammar puts `params T[] name` beside the parameters, not in one.
    variadic = param_list is not None and child_of_type(param_list, "params") is not None
    return _Overload(sid, ptypes, required, variadic)


def _arg_expression(arg_node):
    """The value expression of an argument, past any `name:` label."""
    expr = None
    for ch in arg_node.children:
        if ch.is_named and ch.type != "identifier" or (ch.type == "identifier" and ch.next_sibling is None):
            expr = ch
    return expr


def _numeric_literal_type(data: bytes, literal) -> str:
    txt = node_text(data, literal).strip()
    if literal.type == "integer_literal":
        return "long" if txt.endswith(("L", "l")) else "int"
    return "decimal" if txt.endswith(("M", "m")) else ("float" if txt.endswith(("F", "f")) else "double")


def _infer_cs_arg_type(
    data: bytes, arg_node, local_types: dict[str, str], field_types: dict[str, str]
) -> str | None:
    expr = _arg_expression(arg_node)
    if expr is None:
        return None
    if expr.type in _CS_LITERAL_TYPES:
        return _CS_LITERAL_TYPES[expr.type]
    if expr.type in {"integer_literal", "real_literal"}:
        return _numeric_literal_type(data, expr)
    if expr.type == "object_creation_expression":
        return _base_type_name(data, expr.child_by_field_name("type"))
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
    overloads: OverloadIndex,
    data: bytes,
    local_types: dict[str, str],
    field_types: dict[str, str],
) -> list[str]:
    """The overloads a call can bind to: those admitting its argument count,
    narrowed to the ones its argument types match, then to the ones needing no
    default or params expansion, as C# breaks such a tie."""
    n_args = len(arg_nodes)
    cands = [o for o in overloads.get(mname, ()) if o.admits(n_args)]
    if not cands:
        return [f"{class_sid}.{mname}"]
    arg_types = [_infer_cs_arg_type(data, a, local_types, field_types) for a in arg_nodes]
    matched = [o for o in cands if all(_param_matches_arg(pt, at) for pt, at in zip(o.ptypes, arg_types))]
    pool = matched or cands
    return [o.sid for o in ([o for o in pool if o.exact(n_args)] or pool)]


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


def _is_test_attribute(attr_name: str) -> bool:
    short = attr_name.rsplit(".", 1)[-1]
    return short in _TEST_ATTRIBUTES or short.removesuffix("Attribute") in _TEST_ATTRIBUTES


def _attribute_class_names(attr_name: str) -> list[str]:
    """`[Audit]` names class AuditAttribute or class Audit; `[AuditAttribute]` only the former."""
    if attr_name.rsplit(".", 1)[-1].endswith("Attribute"):
        return [attr_name]
    return [f"{attr_name}Attribute", attr_name]


def _using_target(using, alias_node):
    """The namespace or type a using directive imports (its last name, past any alias)."""
    target = None
    for c in using.children:
        if c is not alias_node and c.type in {"identifier", "qualified_name", "alias_qualified_name"}:
            target = c
    return target


def _member_call_parts(func_node) -> tuple:
    """(receiver, member name node) of `recv.M(...)` or `recv?.M(...)`."""
    if func_node.type == "member_access_expression":
        return func_node.child_by_field_name("expression"), func_node.child_by_field_name("name")
    if func_node.type == "conditional_access_expression":
        binding = child_of_type(func_node, "member_binding_expression")
        member = binding.child_by_field_name("name") if binding is not None else None
        return func_node.child_by_field_name("condition"), member
    return None, None


def _this_member_name(receiver):
    """The `F` of a `this.F` receiver, else None."""
    if receiver.type != "member_access_expression":
        return None
    sub_expr = receiver.child_by_field_name("expression")
    if sub_expr is None or sub_expr.type not in _CS_THIS:
        return None
    return receiver.child_by_field_name("name")


def _function_expr_params(func) -> list:
    """Parameter nodes of a lambda or anonymous method: the `parameter`s of a
    list, or the lone untyped name of `x => ...`."""
    params = func.child_by_field_name("parameters")
    if params is None:
        return _present(child_of_type(func, "identifier"))
    if params.type == "implicit_parameter":
        return [params]
    return [p for p in params.children if p.type in {"parameter", "identifier"}]


def _declarator_type(data: bytes, declarator, declared: str | None) -> str | None:
    """Type of a declared local: its declared type, or for `var x = new T()` T."""
    if declared is not None and declared != "var":
        return declared
    creation = child_of_type(declarator, "object_creation_expression")
    if creation is None:
        return declared
    return _base_type_name(data, creation.child_by_field_name("type"))


@dataclass
class _TypeScope:
    """What the member bodies of one type resolve names and calls against."""

    class_sid: str
    enclosing_types: list[str]
    superclass_target: str | None = None
    field_types: dict[str, str] = field(default_factory=dict)
    own_methods: set[str] = field(default_factory=set)
    overload_arities: OverloadIndex = field(default_factory=dict)


@dataclass
class _BodyScope:
    """One stretch of executable code: the symbol its calls belong to and the
    locals visible in it."""

    sid: str
    owner: _TypeScope
    local_types: dict[str, str]
    in_test: bool

    def nested(self) -> "_BodyScope":
        """A scope whose own locals end with it while outer ones stay visible."""
        return replace(self, local_types=dict(self.local_types))

    def overload_targets(self, data: bytes, mname: str, arg_nodes: list) -> list[str]:
        owner = self.owner
        return _select_overload_targets(
            mname, arg_nodes, owner.class_sid, owner.overload_arities, data, self.local_types, owner.field_types
        )


@dataclass(frozen=True)
class _CallSite:
    body: _BodyScope
    line: int
    mname: str
    own_targets: list[str]


class _CSharpFileExtractor:
    """Symbols and edges of one C# file."""

    def __init__(self, path: str, source: bytes, source_root: str):
        self.path = path
        self.source = source
        self.text, self.data, self.root = parse_tree(source, path, "c_sharp")
        self.namespace = _extract_namespace(self.data, self.root)
        self.module = csharp_module_name(path, self.namespace, source_root)
        self.lines = split_source_lines(self.text)
        self.file_is_test = is_test_path(path)
        self.pkg_scope = self.namespace or "__default_ns__"
        self.symbols: list[Symbol] = []
        self.edges: list[Edge] = [Edge(self.module, self.pkg_scope, "WILDCARD_IMPORT", 0)]
        self.block_nodes: list = []
        self.imports: dict[str, str] = {}
        self.local_types_defined: dict[str, str] = {}
        self.type_sids: dict[tuple[int, int], str] = {}
        self.partial_sids: set[str] = set()
        # Type parameters of the enclosing type and method declarations, innermost
        # last; a type parameter shadows any type of the same name.
        self.type_param_scopes: list[frozenset[str]] = []

    def run(self) -> FileAnalysis:
        type_decls: list = []
        for child in _decl_children(self.root):
            self._collect_local_types(child, [], None, type_decls)
        self._assign_type_ids(type_decls)
        self._collect_usings(self.root, file_wide=True)
        # Top-level statements (C# 9) run in a synthesized entry point; attribute
        # their calls to the module, as module-level code is for Python and TS.
        # Locals declared by one statement stay in scope for the following ones.
        module_sid = f"{self.module}:"
        self._visit_top(self.root, None, _BodyScope(module_sid, _TypeScope(module_sid, []), {}, False))
        skeleton = build_brace_skeleton(self.data, self.block_nodes)
        self.symbols.insert(0, Symbol(module_sid, "module", self.module, self.text, 1, max(1, len(self.lines)), 1))
        return FileAnalysis(
            self.path,
            self.module,
            hashlib.sha256(self.source).hexdigest(),
            skeleton,
            tuple(self.symbols),
            tuple(sorted(set(self.edges), key=lambda e: (e.source, e.target, e.kind, e.line))),
        )

    # -- declared types and usings ------------------------------------------

    def _ns_prefix(self, ns: str | None) -> list[str]:
        # The module is named after the file's first namespace; a type declared in
        # any other namespace of the same file carries that namespace in its
        # qualname so same-named types in sibling namespaces get distinct ids.
        if ns is None or ns == self.namespace:
            return []
        return ns.split(".")

    def _child_ns(self, ns_decl, outer_ns: str | None) -> str | None:
        ns_node = ns_decl.child_by_field_name("name")
        if ns_node is None:
            return outer_ns
        name = node_text(self.data, ns_node)
        return f"{outer_ns}.{name}" if outer_ns else name

    def _collect_local_types(self, node, type_scope: list[str], cur_ns: str | None, type_decls: list):
        # cur_ns is None at the root: root-level types belong to the file-scoped
        # namespace, or are treated as the file's primary namespace.
        if node.type in _CS_NAMESPACE_DECLS:
            self._collect_namespace_types(node, type_scope, cur_ns, type_decls)
        elif node.type in _CS_TYPE_NODES:
            self._collect_type_decl(node, type_scope, cur_ns, type_decls)

    def _collect_namespace_types(self, node, type_scope: list[str], cur_ns: str | None, type_decls: list):
        ns_name = self._child_ns(node, cur_ns)
        if ns_name and ns_name != self.namespace:
            self.edges.append(Edge(self.module, ns_name, "WILDCARD_IMPORT", 0))
        if node.type == "namespace_declaration":
            for ch in _body_decls(node):
                self._collect_local_types(ch, type_scope, ns_name, type_decls)

    def _collect_type_decl(self, node, type_scope: list[str], cur_ns: str | None, type_decls: list):
        ident = node.child_by_field_name("name")
        if ident is None:
            return
        eff_ns = cur_ns if cur_ns is not None else self.namespace
        tparts = [*type_scope, _type_decl_name(self.data, node, ident)]
        type_decls.append(((node.start_byte, node.end_byte), self._ns_prefix(eff_ns), tparts, eff_ns))
        for ch in _body_decls(node):
            self._collect_local_types(ch, tparts, cur_ns, type_decls)

    def _assign_type_ids(self, type_decls: list):
        # Lookup names carry generic arity (`Foo`1`) so `Foo<int>` binds to `Foo<T>`.
        # Ids keep the source name and add arity only where `Foo` and `Foo<T>` share
        # a scope in this file, so source-name anchors resolve.
        arities_by_scope: dict[tuple[str, ...], dict[str, set[str]]] = {}
        for _span, prefix, tparts, _ns in type_decls:
            scope_names = arities_by_scope.setdefault((*prefix, *tparts[:-1]), {})
            scope_names.setdefault(_strip_arity(tparts[-1]), set()).add(tparts[-1])
        for span, prefix, tparts, eff_ns in type_decls:
            id_parts = list(prefix)
            for i, part in enumerate(tparts):
                same_bare = arities_by_scope[(*prefix, *tparts[:i])][_strip_arity(part)]
                id_parts.append(_strip_arity(part) if len(same_bare) == 1 else part)
            sid = f"{self.module}:{'.'.join(id_parts)}"
            self.type_sids[span] = sid
            qualname = ".".join([*prefix, *tparts])
            self.local_types_defined[qualname] = sid
            self.edges.append(Edge(f"{self.module}.{qualname}", sid, "ALIAS", 0))
            self.edges.append(Edge(f"{eff_ns or self.pkg_scope}.{'.'.join(tparts)}", sid, "ALIAS", 0))
            if len(tparts) == 1 and not prefix:
                self.local_types_defined[tparts[0]] = sid

    def _collect_usings(self, container, file_wide: bool):
        """Record the using directives declared directly in `container`."""
        for child in _decl_children(container):
            if child.type == "using_directive":
                self._record_using(child, file_wide)

    @contextmanager
    def _block_usings(self, ns_body):
        """A namespace block's usings bind names only inside that block."""
        outer = self.imports
        self.imports = dict(outer)
        try:
            self._collect_usings(ns_body, file_wide=False)
            yield
        finally:
            self.imports = outer

    def _record_using(self, using, file_wide: bool):
        alias_node = using.child_by_field_name("name")
        target_node = _using_target(using, alias_node)
        if target_node is None:
            return
        line = start_line(using)
        imp_target = node_text(self.data, target_node)
        self.edges.append(Edge(f"{self.module}:", imp_target, "IMPORTS", line))
        if self.file_is_test:
            self.edges.append(Edge(f"{self.module}:", imp_target, "TESTS", line))
        if alias_node is not None:
            self._record_alias_using(using, node_text(self.data, alias_node), imp_target, file_wide)
        else:
            self._record_namespace_using(using, imp_target)

    def _record_alias_using(self, using, alias_name: str, imp_target: str, file_wide: bool):
        self.imports[alias_name] = imp_target
        if not file_wide:
            # A block's alias is bound by this extractor inside the block; a
            # module-wide binding would leak it into sibling blocks.
            return
        self.edges.append(Edge(f"{self.module}.{alias_name}", imp_target, "ALIAS", 0))
        if any(c.type == "global" for c in using.children):
            # Binds the alias in every file of the project; the store fans it out.
            self.edges.append(Edge(f"{self.module}.{alias_name}", imp_target, "GLOBAL_ALIAS", 0))

    def _record_namespace_using(self, using, imp_target: str):
        self.edges.append(Edge(self.module, imp_target, "WILDCARD_IMPORT", 0))
        if any(c.type == "global" for c in using.children):
            # Applies to every file of the project; the store fans it out.
            self.edges.append(Edge(self.module, imp_target, "GLOBAL_USING", 0))
        if any(c.type == "static" for c in using.children):
            self.imports[imp_target.rsplit(".", 1)[-1]] = imp_target

    # -- type references --------------------------------------------------

    def resolve_type_ref(self, type_name: str, enclosing_types: list[str]) -> str | None:
        if not type_name or any(type_name in scope for scope in self.type_param_scopes):
            return None
        if "." in type_name:
            return self._resolve_dotted_type_ref(type_name)
        declared = self._declared_type(type_name, enclosing_types)
        if declared is not None:
            return declared
        return self._undeclared_type_ref(type_name, enclosing_types)

    def _resolve_dotted_type_ref(self, type_name: str) -> str:
        if type_name in self.local_types_defined:
            return self.local_types_defined[type_name]
        head, _, tail = type_name.partition(".")
        if head in self.imports:
            return f"{self.imports[head]}.{tail}"
        if head in self.local_types_defined:
            return f"{self.local_types_defined[head]}.{tail}"
        return type_name

    def _declared_type(self, type_name: str, enclosing_types: list[str]) -> str | None:
        """Id of the type this file declares that `type_name` names from inside
        `enclosing_types`, innermost scope first."""
        for depth in range(len(enclosing_types), 0, -1):
            cand = ".".join([*enclosing_types[:depth], type_name])
            if cand in self.local_types_defined:
                return self.local_types_defined[cand]
        return self.local_types_defined.get(type_name)

    def _undeclared_type_ref(self, type_name: str, enclosing_types: list[str]) -> str | None:
        # A type declared in this file wins over these guesses: a lone capital
        # is presumed a type parameter, a builtin name a framework type.
        if _is_cs_builtin(type_name) or (len(type_name) == 1 and type_name.isupper()):
            return None
        if type_name in enclosing_types:
            return f"{self.module}:{type_name}"
        if type_name in self.imports:
            return self.imports[type_name]
        return f"{self.module}{MODULE_END}{type_name}"

    @contextmanager
    def _type_params(self, decl_node):
        self.type_param_scopes.append(_type_param_names(self.data, decl_node))
        try:
            yield
        finally:
            self.type_param_scopes.pop()

    # -- edges and symbols --------------------------------------------------

    def emit(self, owner_sid: str, target: str, kind: str, line: int, in_test: bool = False):
        self.edges.append(Edge(owner_sid, target, kind, line))
        if (self.file_is_test or in_test) and kind == "CALLS":
            self.edges.append(Edge(owner_sid, target, "TESTS", line))

    def emit_type_uses(self, owner_sid: str, node, enclosing_types: list[str], in_test: bool = False):
        for tname, line in _all_type_identifiers(self.data, node):
            resolved = self.resolve_type_ref(tname, enclosing_types)
            if resolved is not None:
                self.emit(owner_sid, resolved, "USES_TYPE", line, in_test)

    def _body_type_uses(self, body: _BodyScope, node):
        self.emit_type_uses(body.sid, node, body.owner.enclosing_types, body.in_test)

    def emit_attribute_uses(self, owner_sid: str, decl_node, enclosing_types: list[str], in_test: bool = False) -> bool:
        has_test_attr = False
        for attr_name, line in _extract_attributes(self.data, decl_node):
            has_test_attr = has_test_attr or _is_test_attribute(attr_name)
            chosen = self._attribute_targets(attr_name, enclosing_types)
            for resolved in chosen:
                self.emit(owner_sid, resolved, "USES_TYPE", line, in_test or has_test_attr)
            if len(chosen) > 1:
                self.edges.append(Edge(owner_sid, "\t".join(chosen), "ATTRIBUTE_ALT", line))
        return has_test_attr

    def _attribute_targets(self, attr_name: str, enclosing_types: list[str]) -> list[str]:
        # Prefer the attribute class this file declares; otherwise leave both
        # candidates for the store to bind, and mark them as one reference so it
        # binds the first and reports one miss.
        resolved_all = [
            r for n in _attribute_class_names(attr_name) if (r := self.resolve_type_ref(n, enclosing_types)) is not None
        ]
        declared_here = [r for r in resolved_all if r.startswith(f"{self.module}:")]
        return declared_here[:1] or resolved_all

    def _append_symbol(self, sid: str, kind: str, node, body_node, complexity: int):
        s_line = start_line(node)
        e_line = end_line(node)
        sig = signature_before_body(self.data, node, body_node)
        self.symbols.append(Symbol(sid, kind, sig, _decl_text(self.data, node), s_line, e_line, complexity))

    # -- type declarations --------------------------------------------------

    def _visit_top(self, container, cur_ns: str | None, top_level: _BodyScope):
        for child in _decl_children(container):
            if child.type == "global_statement":
                self._scan_cs_expressions(child, top_level)
            elif child.type in _CS_TYPE_NODES:
                self.visit_type_decl(child, [], cur_ns if cur_ns is not None else self.namespace)
            elif child.type == "namespace_declaration":
                body = child.child_by_field_name("body")
                if body is not None:
                    with self._block_usings(body):
                        self._visit_top(body, self._child_ns(child, cur_ns), top_level)

    def visit_type_decl(self, node, type_scope: list[str], ns: str | None):
        ident = node.child_by_field_name("name")
        if ident is None:
            return
        type_parts = [*type_scope, _type_decl_name(self.data, node, ident)]
        qual_parts = [*self._ns_prefix(ns), *type_parts]
        sid = self.type_sids[(node.start_byte, node.end_byte)]
        with self._type_params(node):
            self._emit_type_header(node, sid, ns, type_parts, qual_parts)
            type_is_test = self.emit_attribute_uses(sid, node, qual_parts)
            scope = _TypeScope(sid, qual_parts, self._emit_bases(node, sid, qual_parts, type_is_test))
            self._record_primary_ctor_params(node, scope, type_is_test)
            body_node = node.child_by_field_name("body")
            if body_node is not None:
                self._index_members(body_node, scope, type_is_test)
                self._visit_members(body_node, scope, type_parts, ns, type_is_test)

    def _emit_type_header(self, node, sid: str, ns: str | None, type_parts: list[str], qual_parts: list[str]):
        self._append_symbol(sid, "class", node, node.child_by_field_name("body"), 1)
        if len(qual_parts) > 1:
            self.edges.append(Edge(f"{self.module}.{'.'.join(qual_parts)}", sid, "ALIAS", 0))
        if _has_modifier(self.data, node, "partial"):
            # Parts of one partial type live in different files under file-specific
            # ids; the store joins them by their namespace-qualified name.
            self.partial_sids.add(sid)
            self.edges.append(Edge(sid, f"{ns or self.pkg_scope}.{'.'.join(type_parts)}", "PARTIAL_TYPE", 0))
        if node.type == "interface_declaration":
            self.edges.append(Edge(sid, "*", "ABC_METHOD", 0))

    def _emit_bases(self, node, sid: str, qual_parts: list[str], type_is_test: bool) -> str | None:
        """Emit INHERITS for each base; return the base class a bare call falls back to."""
        base_list = child_of_type(node, "base_list")
        if base_list is None:
            return None
        superclass_target: str | None = None
        for base_child in base_list.children:
            if base_child.type in {":", ","}:
                continue
            resolved = self._emit_base(base_child, sid, qual_parts, type_is_test)
            if superclass_target is None and node.type != "interface_declaration":
                superclass_target = resolved
        return superclass_target

    def _emit_base(self, base_child, sid: str, qual_parts: list[str], type_is_test: bool) -> str | None:
        target_type_node = base_child
        if base_child.type == "primary_constructor_base_type":
            target_type_node = base_child.child_by_field_name("type") or base_child.children[0]
        resolved = None
        base_name = _base_type_name(self.data, target_type_node)
        if base_name:
            resolved = self.resolve_type_ref(base_name, qual_parts)
            if resolved:
                self.emit(sid, resolved, "INHERITS", start_line(base_child), type_is_test)
        if target_type_node is not None and target_type_node.type == "generic_name":
            targs = child_of_type(target_type_node, "type_argument_list")
            self.emit_type_uses(sid, targs, qual_parts, type_is_test)
        return resolved

    def _record_member_type(self, scope: _TypeScope, type_node, name_nodes: list, type_is_test: bool):
        """Emit the uses of a field-like member's declared type and remember it as
        the type of each named member, for calls made through the member."""
        self.emit_type_uses(scope.class_sid, type_node, scope.enclosing_types, type_is_test)
        base_t = _base_type_name(self.data, type_node)
        if base_t is None:
            return
        for ident in name_nodes:
            if ident is not None:
                scope.field_types[node_text(self.data, ident)] = base_t

    def _record_primary_ctor_params(self, node, scope: _TypeScope, type_is_test: bool):
        primary_params = child_of_type(node, "parameter_list")
        if primary_params is None:
            return
        for param in primary_params.children:
            if param.type == "parameter":
                type_node = param.child_by_field_name("type")
                self._record_member_type(scope, type_node, [param.child_by_field_name("name")], type_is_test)

    def _index_members(self, body_node, scope: _TypeScope, type_is_test: bool):
        """Record methods, overloads and field-like member types before any body
        is visited, so calls bind to members declared later in the type."""
        pre_counts: dict[str, int] = {}
        for member in _decl_children(body_node):
            if member.type in {"method_declaration", "constructor_declaration"}:
                self._index_overload(member, scope, pre_counts)
            elif member.type == "field_declaration":
                vdecl = child_of_type(member, "variable_declaration")
                if vdecl is not None:
                    names = [d.child_by_field_name("name") for d in vdecl.children if d.type == "variable_declarator"]
                    self._record_member_type(scope, vdecl.child_by_field_name("type"), names, type_is_test)
            elif member.type == "property_declaration":
                type_node = member.child_by_field_name("type")
                self._record_member_type(scope, type_node, [member.child_by_field_name("name")], type_is_test)
                self.emit_attribute_uses(scope.class_sid, member, scope.enclosing_types, type_is_test)

    def _index_overload(self, member, scope: _TypeScope, pre_counts: dict[str, int]):
        m_ident = member.child_by_field_name("name")
        if m_ident is None:
            return
        m_name = node_text(self.data, m_ident)
        scope.own_methods.add(m_name)
        pre_counts[m_name] = pre_counts.get(m_name, 0) + 1
        m_sid = _overload_sid(scope.class_sid, m_name, pre_counts[m_name])
        overload = _overload_of(self.data, m_sid, member.child_by_field_name("parameters"))
        scope.overload_arities.setdefault(m_name, []).append(overload)

    def _visit_members(self, body_node, scope: _TypeScope, type_parts: list[str], ns: str | None, type_is_test: bool):
        method_counts: dict[str, int] = {}
        for member in _decl_children(body_node):
            if member.type in _CS_TYPE_NODES:
                self.visit_type_decl(member, type_parts, ns)
            elif member.type in _CS_EXECUTABLE_MEMBERS and (
                member.type not in _CS_ACCESSOR_MEMBERS or _executable_body(member) is not None
            ):
                self.visit_executable(member, scope, method_counts, type_is_test)
            elif member.type in {"field_declaration", "property_declaration"}:
                # Initializers run as part of the type.
                self._scan_cs_expressions(member, _BodyScope(scope.class_sid, scope, {}, type_is_test))

    # -- executable members ------------------------------------------------

    def visit_executable(self, node, scope: _TypeScope, method_counts: dict[str, int], type_is_test: bool):
        mname = _member_symbol_name(self.data, node)
        if mname is None:
            return
        method_counts[mname] = method_counts.get(mname, 0) + 1
        sid = _overload_sid(scope.class_sid, mname, method_counts[mname])
        body_block = _executable_body(node)
        self._register_blocks(body_block)
        cx = compute_complexity(node, _is_cs_decision, _skip_cs_nested) if body_block is not None else 1
        self._append_symbol(sid, "method", node, body_block, cx)
        with self._type_params(node):
            in_test = type_is_test or self.emit_attribute_uses(sid, node, scope.enclosing_types, type_is_test)
            body = _BodyScope(sid, scope, {}, in_test)
            self._body_type_uses(body, node.child_by_field_name("returns") or node.child_by_field_name("type"))
            self._record_params(node, body)
            self._scan_ctor_initializer(child_of_type(node, "constructor_initializer"), mname, body)
            if body_block is not None:
                self._scan_cs_expressions(body_block, body)

    def _scan_ctor_initializer(self, init, ctor_name: str, body: _BodyScope):
        """`: this(...)` or `: base(...)` runs before the body with the
        constructor's parameters in scope, then calls the delegated constructor:
        an overload of this one, or the base type as `new Base(...)` would."""
        if init is None:
            return
        args = child_of_type(init, "argument_list")
        if args is not None:
            self._scan_cs_expressions(args, body)
        line = start_line(init)
        if child_of_type(init, "this") is not None:
            call = _CallSite(body, line, ctor_name, body.overload_targets(self.data, ctor_name, _extract_call_args(args)))
            self._emit_calls(call, call.own_targets)
        elif body.owner.superclass_target is not None:
            self.emit(body.sid, body.owner.superclass_target, "CALLS", line, body.in_test)

    def _register_blocks(self, body_block):
        """Queue the brace blocks of a member body for the skeleton."""
        if body_block is None:
            return
        if body_block.type == "block":
            self.block_nodes.append(body_block)
        elif body_block.type == "accessor_list":
            for accessor in body_block.named_children:
                acc_body = accessor.child_by_field_name("body")
                if acc_body is not None and acc_body.type == "block":
                    self.block_nodes.append(acc_body)

    def _declare_param(self, body: _BodyScope, param):
        ptype = param.child_by_field_name("type")
        self._body_type_uses(body, ptype)
        pident = param.child_by_field_name("name")
        if pident is not None:
            body.local_types[node_text(self.data, pident)] = _base_type_name(self.data, ptype) or "?"

    def _record_params(self, member, body: _BodyScope):
        params = member.child_by_field_name("parameters")
        if params is None:
            return
        for param in params.children:
            if param.type == "parameter":
                self._declare_param(body, param)
        first_param = child_of_type(params, "parameter")
        if first_param is None or not _has_modifier(self.data, first_param, "this"):
            return
        # `static R M(this T t)` is an extension method: `t.M()` calls it.
        extended_name = _base_type_name(self.data, first_param.child_by_field_name("type")) or ""
        extended = self.resolve_type_ref(extended_name, body.owner.enclosing_types)
        if extended is not None:
            self.edges.append(Edge(body.sid, extended, "EXTENSION_OF", start_line(member)))

    # -- expressions -------------------------------------------------------

    def _scan_cs_expressions(self, root_expr, body: _BodyScope):
        for desc in scoped_descendants(
            root_expr,
            {*_CS_TYPE_NODES, *_CS_LOCAL_SCOPES, *_CS_FUNCTION_EXPRS},
            {*_CS_LOCAL_SCOPES, *_CS_FUNCTION_EXPRS},
        ):
            nested = desc.id != root_expr.id
            if nested and desc.type in _CS_LOCAL_SCOPES:
                # Locals declared inside end with the scope; outer ones stay visible.
                self._scan_cs_expressions(desc, body.nested())
            elif nested and desc.type in _CS_FUNCTION_EXPRS:
                self._scan_function_expr(desc, body.nested())
            else:
                handler = self._EXPRESSION_HANDLERS.get(desc.type)
                if handler is not None:
                    handler(self, desc, body)

    def _scan_function_expr(self, func, body: _BodyScope):
        """A lambda or anonymous method: its parameters are locals of its body."""
        for p in _function_expr_params(func):
            if p.type == "parameter":
                self._declare_param(body, p)
            else:
                body.local_types[node_text(self.data, p)] = "?"
        self._scan_cs_expressions(func.child_by_field_name("body") or func.children[-1], body)

    def _scan_local_decl(self, stmt, body: _BodyScope):
        vdecl = child_of_type(stmt, "variable_declaration")
        if vdecl is None:
            return
        ltype = vdecl.child_by_field_name("type")
        self._body_type_uses(body, ltype)
        base_t = _base_type_name(self.data, ltype)
        for decl in vdecl.children:
            vident = decl.child_by_field_name("name") if decl.type == "variable_declarator" else None
            if vident is not None:
                body.local_types[node_text(self.data, vident)] = _declarator_type(self.data, decl, base_t) or "?"

    def _scan_foreach(self, stmt, body: _BodyScope):
        ftype = stmt.child_by_field_name("type")
        self._body_type_uses(body, ftype)
        left = stmt.child_by_field_name("left")
        base_t = _base_type_name(self.data, ftype)
        if left is not None and left.type == "identifier" and base_t and base_t != "var":
            body.local_types[node_text(self.data, left)] = base_t

    def _scan_object_creation(self, creation, body: _BodyScope):
        ctype = creation.child_by_field_name("type")
        if ctype is not None:
            self._body_type_uses(body, ctype)
        base_t = _base_type_name(self.data, ctype)
        resolved_t = self.resolve_type_ref(base_t, body.owner.enclosing_types) if base_t else None
        if not base_t or not resolved_t:
            return
        line = start_line(creation)
        self.emit(body.sid, resolved_t, "CALLS", line, body.in_test)
        ctor_name = _strip_arity(base_t)
        if resolved_t == body.owner.class_sid and ctor_name in body.owner.own_methods:
            ctor_args = _extract_call_args(creation.child_by_field_name("arguments"))
            call = _CallSite(body, line, ctor_name, body.overload_targets(self.data, ctor_name, ctor_args))
            self._emit_calls(call, call.own_targets)

    # -- invocations -------------------------------------------------------

    def _emit_calls(self, call: _CallSite, targets: list[str]):
        for target in targets:
            self.emit(call.body.sid, target, "CALLS", call.line, call.body.in_test)

    def _superclass_targets(self, call: _CallSite) -> list[str]:
        sup = call.body.owner.superclass_target
        return [f"{sup}.{call.mname}"] if sup else []

    def _handle_invocation(self, call_node, body: _BodyScope):
        func_node = call_node.child_by_field_name("function")
        if func_node is None:
            return
        arg_nodes = _extract_call_args(call_node.child_by_field_name("arguments"))
        line = start_line(call_node)
        bare = func_node.type in {"identifier", "generic_name"}
        if bare:
            receiver, member_node = None, func_node
        else:
            receiver, member_node = _member_call_parts(func_node)
            if member_node is None:
                return
        mname = _strip_arity(_base_type_name(self.data, member_node) or "")
        if not mname:
            return
        if member_node.type == "generic_name":
            self._body_type_uses(body, child_of_type(member_node, "type_argument_list"))
        call = _CallSite(body, line, mname, body.overload_targets(self.data, mname, arg_nodes))
        if bare:
            self._emit_calls(call, self._bare_call_targets(call))
        else:
            self._handle_member_call(receiver, call)

    def _bare_call_targets(self, call: _CallSite) -> list[str]:
        """Targets of `M(...)` with no receiver expression at all."""
        owner = call.body.owner
        if call.mname in self.imports:
            return [self.imports[call.mname]]
        if call.mname in owner.own_methods:
            return call.own_targets
        if owner.class_sid in self.partial_sids:
            # May live in another part or in a base declared by another part;
            # the store resolves it through the joined parts' MRO.
            return [f"{owner.class_sid}.{call.mname}"]
        return self._superclass_targets(call) or [f"{self.module}{MODULE_END}{call.mname}"]

    def _handle_member_call(self, receiver, call: _CallSite):
        if receiver is None:
            own = call.mname in call.body.owner.own_methods
            self._emit_calls(call, call.own_targets if own else self._superclass_targets(call))
            return
        if receiver.type in _CS_THIS:
            self._emit_calls(call, call.own_targets)
            return
        if receiver.type in _CS_BASE:
            self._emit_calls(call, self._superclass_targets(call))
            return
        this_member = _this_member_name(receiver)
        if this_member is not None:
            self._call_on_this_field(node_text(self.data, this_member), call)
        elif not self._call_on_named_receiver(receiver, call):
            self._call_on_unresolved_receiver(receiver, call)

    def _emit_member_calls(self, owner_sid: str, call: _CallSite):
        # A receiver of this very type keeps the argument-matched overload; for
        # another type the overload list lives in its file, so the store links
        # every overload of the unsuffixed name.
        own = call.body.owner
        if owner_sid == own.class_sid and call.mname in own.own_methods:
            self._emit_calls(call, call.own_targets)
        else:
            self._emit_calls(call, [f"{owner_sid}.{call.mname}"])

    def _call_on_typed_receiver(self, call: _CallSite, type_name: str | None) -> bool:
        """Emit the call on a receiver of a known type; False when the type is
        unknown (`?`) or does not resolve."""
        if not type_name or type_name == "?":
            return False
        resolved = self.resolve_type_ref(type_name, call.body.owner.enclosing_types)
        if not resolved:
            return False
        self._emit_member_calls(resolved, call)
        return True

    def _call_on_this_field(self, fname: str, call: _CallSite):
        if not self._call_on_typed_receiver(call, call.body.owner.field_types.get(fname)):
            self._emit_calls(call, [f"?this.{fname}.{call.mname}"])

    def _call_on_local(self, rname: str, call: _CallSite):
        ltype = call.body.local_types[rname]
        if self._call_on_typed_receiver(call, ltype):
            return
        if call.mname not in _CS_BUILTIN_METHODS and not _is_cs_builtin(ltype):
            self._emit_calls(call, [f"?{rname}.{call.mname}"])

    def _call_on_named_receiver(self, receiver, call: _CallSite) -> bool:
        """Handle `name.M(...)` for a local, field, or type name; False to leave
        the call to the unresolved-receiver fallback."""
        if receiver.type not in {"identifier", "qualified_name", "member_access_expression"}:
            return False
        rname = node_text(self.data, receiver)
        if rname in call.body.local_types:
            self._call_on_local(rname, call)
            return True
        ftype = call.body.owner.field_types.get(rname)
        if ftype is not None and (self._call_on_typed_receiver(call, ftype) or _is_cs_builtin(ftype)):
            return True
        if rname in _CS_BUILTINS or rname.startswith("System."):
            return True
        return self._names_type(receiver, call.body) and self._call_on_typed_receiver(call, rname)

    def _names_type(self, receiver, body: _BodyScope) -> bool:
        """A receiver that can only name a type: a bare or qualified name, or an
        identifier chain like `Lib.Other`, which the grammar parses as member
        access, whose head is no local or field."""
        head = receiver
        while head.type == "member_access_expression":
            name = head.child_by_field_name("name")
            if name is None or name.type != "identifier":
                return False
            head = head.child_by_field_name("expression")
        if head is receiver:
            return receiver.type in {"identifier", "qualified_name"}
        head_name = node_text(self.data, head) if head.type == "identifier" else None
        return head_name is not None and head_name not in body.local_types and head_name not in body.owner.field_types

    def _call_on_unresolved_receiver(self, receiver, call: _CallSite):
        raw_recv = node_text(self.data, receiver).strip()
        if (
            receiver.type not in _CS_COMPUTED_RECEIVERS
            and "(" not in raw_recv
            and "\n" not in raw_recv
            and not raw_recv.startswith("System.")
            and call.mname not in _CS_BUILTIN_METHODS
        ):
            self._emit_calls(call, [f"?{raw_recv}.{call.mname}"])

    _EXPRESSION_HANDLERS = {
        "local_declaration_statement": _scan_local_decl,
        "foreach_statement": _scan_foreach,
        "object_creation_expression": _scan_object_creation,
        "invocation_expression": _handle_invocation,
    }


def extract_csharp_file(path: str, source: bytes, source_root: str = "") -> FileAnalysis:
    return _CSharpFileExtractor(path, source, source_root).run()
