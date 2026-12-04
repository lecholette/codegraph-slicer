"""Static Tree-sitter extractor for Rust source files (.rs)."""

import hashlib
from pathlib import Path, PurePosixPath
import re
import tomllib

from .ast_extractor import Edge, FileAnalysis, Symbol, is_test_path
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

_TYPE_ITEMS = {
    "struct_item",
    "enum_item",
    "trait_item",
    "type_item",
    "union_item",
}
_ITEM_SKIP = {
    *_TYPE_ITEMS,
    "impl_item",
    "mod_item",
    "function_item",
}
_RUST_DECISIONS = {
    "if_expression",
    "match_expression",
    "loop_expression",
    "while_expression",
    "for_expression",
    "try_expression",
    "unsafe_block",
}
_RUST_PRIMITIVES = {
    "bool",
    "char",
    "str",
    "u8",
    "u16",
    "u32",
    "u64",
    "u128",
    "usize",
    "i8",
    "i16",
    "i32",
    "i64",
    "i128",
    "isize",
    "f32",
    "f64",
}
_RUST_BUILTINS = {
    *_RUST_PRIMITIVES,
    "String",
    "Vec",
    "VecDeque",
    "Option",
    "Result",
    "Box",
    "Rc",
    "Arc",
    "Cell",
    "RefCell",
    "Mutex",
    "RwLock",
    "HashMap",
    "BTreeMap",
    "HashSet",
    "BTreeSet",
    "Path",
    "PathBuf",
    "OsStr",
    "OsString",
    "Cow",
    "Iterator",
    "IntoIterator",
    "Extend",
    "FromIterator",
    "Clone",
    "Default",
    "Debug",
    "Display",
    "PartialEq",
    "Eq",
    "PartialOrd",
    "Ord",
    "Hash",
    "From",
    "Into",
    "TryFrom",
    "TryInto",
    "AsRef",
    "AsMut",
    "Deref",
    "DerefMut",
    "Drop",
    "Fn",
    "FnMut",
    "FnOnce",
    "Error",
    "Write",
    "Read",
    "Seek",
    "BufRead",
    "Send",
    "Sync",
    "Sized",
    "Unpin",
    "PhantomData",
    "NonNull",
    "Ordering",
    "Duration",
    "Instant",
    "SystemTime",
    "File",
    "self",
    "Self",
}
_SMART_POINTERS = {"Box", "Rc", "Arc", "Cell", "RefCell", "Mutex", "RwLock"}
_OPAQUE_WRAPPERS = {"Vec", "VecDeque", "Option", "Box", "Rc", "Arc"}
_TYPE_ARGUMENT_PUNCTUATION = {"<", ">", ","}
_REFERENCE_SKIP = {"&", "mutable_specifier", "lifetime"}
_DEFERRED_PREFIX = "__fieldof__"


def _first_child_not_in(node, skip: set[str]):
    for child in node.children:
        if child.type not in skip:
            return child
    return None


def _first_type_argument(data: bytes, args) -> str | None:
    if args is None:
        return None
    for arg in args.children:
        if arg.type in _TYPE_ARGUMENT_PUNCTUATION:
            continue
        name = _core_type_name(data, arg)
        if name:
            return name
    return None


def _generic_core_name(data: bytes, node) -> str | None:
    base = _core_type_name(data, node.child_by_field_name("type"))
    if base in _SMART_POINTERS:
        inner = _first_type_argument(data, child_of_type(node, "type_arguments"))
        if inner:
            return inner
    return base


def _core_type_name(data: bytes, node) -> str | None:
    """Base type name, unwrapping references and common smart pointers."""
    if node is None:
        return None
    kind = node.type
    if kind in {"primitive_type", "type_identifier", "identifier"}:
        return node_text(data, node)
    if kind in {"scoped_type_identifier", "scoped_identifier"}:
        return node_text(data, node).replace("::", ".")
    if kind == "generic_type":
        return _generic_core_name(data, node)
    if kind == "reference_type":
        return _core_type_name(data, _first_child_not_in(node, _REFERENCE_SKIP))
    if kind in {"dynamic_type", "array_type", "slice_type"}:
        return _core_type_name(
            data, child_of_type(node, "type_identifier", "generic_type")
        )
    return None


def _wrapped_element_name(data: bytes, node) -> str | None:
    base = _core_type_name(data, node.child_by_field_name("type"))
    if base not in _OPAQUE_WRAPPERS:
        return None
    args = child_of_type(node, "type_arguments")
    if args is None:
        return None
    for arg in args.children:
        if arg.type not in _TYPE_ARGUMENT_PUNCTUATION:
            return _core_type_name(data, arg)
    return None


def _element_type_name(data: bytes, node) -> str | None:
    """Element type of an array/slice/Vec/Option type annotation."""
    if node is None:
        return None
    if node.type in {"reference_type", "readonly_type"}:
        return _element_type_name(data, _first_child_not_in(node, _REFERENCE_SKIP))
    if node.type in {"array_type", "slice_type"}:
        return _core_type_name(
            data, child_of_type(node, "type_identifier", "generic_type")
        )
    if node.type == "generic_type":
        return _wrapped_element_name(data, node)
    return None


def _is_rust_decision(node) -> bool:
    return node.type in _RUST_DECISIONS or binary_logic(node)


def _skip_rust_nested(node) -> bool:
    return node.type in _ITEM_SKIP


def _normalize_crate_name(name: str) -> str:
    out = "".join(ch if (ch.isalnum() or ch == "_") else "_" for ch in name.strip())
    out = out.strip("_")
    if out and out[0].isdigit():
        out = f"_{out}"
    return out


def crate_name_from_cargo(source: bytes) -> str | None:
    """Crate name declared by a Cargo.toml's [lib] or [package] section."""
    try:
        data = tomllib.loads(source.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    lib = data.get("lib")
    if isinstance(lib, dict) and isinstance(lib.get("name"), str) and lib["name"].strip():
        return _normalize_crate_name(lib["name"])
    package = data.get("package")
    if (
        isinstance(package, dict)
        and isinstance(package.get("name"), str)
        and package["name"].strip()
    ):
        return _normalize_crate_name(package["name"])
    return None


def _cargo_crate_name(crate_dir: Path) -> str | None:
    cargo = crate_dir / "Cargo.toml"
    if cargo.is_symlink():
        return None
    try:
        source = cargo.read_bytes()
    except OSError:
        return None
    return crate_name_from_cargo(source)


def _find_crate_dir(base: Path, limit: Path | None) -> Path | None:
    current = base.parent
    while True:
        cargo = current / "Cargo.toml"
        if cargo.is_file() and not cargo.is_symlink():
            return current
        if limit is not None and current == limit:
            return None
        if current == current.parent:
            return None
        current = current.parent


def _crate_dir_for(path: str, root: str = "") -> tuple[Path | None, list[str]]:
    """Locate the nearest Cargo.toml above *path*; return (dir, crate-relative parts)."""
    pure = PurePosixPath(path)
    parts = list(pure.parts)
    if root:
        base = (Path(root) / Path(*parts)).resolve()
        limit: Path | None = Path(root).resolve()
    else:
        base = Path(path).resolve()
        limit = None
    crate_dir = _find_crate_dir(base, limit)
    if crate_dir is not None:
        try:
            rel = base.relative_to(crate_dir)
            return crate_dir, list(rel.parts)
        except ValueError:
            return crate_dir, parts
    return None, parts


def _src_fallback(parts: list[str]) -> tuple[str, list[str]] | None:
    for idx, part in enumerate(parts[:-1]):
        if part != "src":
            continue
        if idx >= 2 and parts[0] == "crates":
            return _normalize_crate_name(parts[1]), parts[idx:]
        if idx == 1:
            return _normalize_crate_name(parts[0]), parts[idx:]
        return None
    return None


def _path_crate_fallback(parts: list[str], root: str) -> tuple[str, list[str]]:
    """Crate name and crate-relative parts when no Cargo.toml can be read."""
    from_src = _src_fallback(parts)
    if from_src is not None:
        return from_src
    if parts and parts[0] == "crates" and len(parts) >= 2:
        return _normalize_crate_name(parts[1]), parts[2:]
    if root:
        return _normalize_crate_name(Path(root).name), parts
    return "", parts


def _manifest_crate(
    parts: list[str], cargo_crates: dict[str, str] | None
) -> tuple[str, list[str]] | None:
    """Crate identity from a snapshot-provided Cargo.toml name map.

    Keys are root-relative crate directories ("" for the root manifest). The
    map lets a revision snapshot use the manifest text from its tree instead of
    whatever Cargo.toml happens to be on disk.
    """
    if not cargo_crates:
        return None
    directory = PurePosixPath(*parts).parent if parts else PurePosixPath(".")
    for ancestor in (directory, *directory.parents):
        key = "" if ancestor.as_posix() == "." else ancestor.as_posix()
        crate = cargo_crates.get(key)
        if crate:
            rel = parts[len(PurePosixPath(key).parts) :] if key else list(parts)
            return crate, list(rel)
    return None


def _crate_identity(
    path: str, root: str, cargo_crates: dict[str, str] | None = None
) -> tuple[str, list[str]]:
    parts = list(PurePosixPath(path).parts)
    override = _manifest_crate(parts, cargo_crates)
    if override is not None:
        return override
    crate_dir, crate_parts = _crate_dir_for(path, root)
    crate = _cargo_crate_name(crate_dir) if crate_dir is not None else None
    if crate:
        return crate, crate_parts
    return _path_crate_fallback(parts, root)


def _module_leaf(rel: list[str]) -> str:
    if not rel:
        return ""
    last = rel[-1]
    return last[:-3] if last.endswith(".rs") else last


def _module_parts(crate_parts: list[str]) -> list[str]:
    rel = list(crate_parts)
    if rel and rel[0] == "src":
        rel = rel[1:]
    leaf = _module_leaf(rel)
    if leaf in {"lib", "main"}:
        return []
    if leaf == "mod":
        return rel[:-1]
    return [*rel[:-1], leaf] if leaf else rel[:-1]


def rust_module_name(
    path: str,
    source_root: str = "",
    root: str = "",
    cargo_crates: dict[str, str] | None = None,
) -> str:
    """Dotted module path for a Rust file: crate name plus its module path."""
    crate, crate_parts = _crate_identity(path, root, cargo_crates)
    mod_parts = _module_parts(crate_parts)
    pieces = [crate, *mod_parts] if crate else mod_parts
    return ".".join(p for p in pieces if p)


def _type_refs(data: bytes, node) -> list[str]:
    """Type names referenced by a type annotation (generics included)."""
    if node is None:
        return []
    out: list[str] = []
    stack = [node]
    while stack:
        current = stack.pop()
        if current.type == "scoped_type_identifier":
            out.append(node_text(data, current))
            continue
        if current.type == "type_identifier":
            out.append(node_text(data, current))
            continue
        if current.type in {"primitive_type", "primitive_slice"}:
            continue
        stack.extend(reversed(current.children))
    return out


def _attribute_marks_test(data: bytes, node) -> bool:
    if node.type != "attribute_item":
        return False
    text = node_text(data, node)
    return "cfg" in text and "test" in text


_CFG_TEST_MOD_RE = re.compile(
    r"#\[cfg\(\s*test\s*\)\]\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+([A-Za-z_][A-Za-z0-9_]*)\s*;"
)


def cfg_test_module_files(path: str, source: bytes) -> set[str]:
    """Files a Rust source includes via `#[cfg(test)] mod name;`.

    Tree-sitter extraction is per file, so a helper module declared only for
    tests looks like production code on its own. Resolve the declaration to
    `name.rs` or `name/mod.rs` relative to the declaring module so the store can
    classify it as test code.
    """
    try:
        text = source.decode("utf-8")
    except UnicodeDecodeError:
        return set()
    names = _CFG_TEST_MOD_RE.findall(text)
    if not names:
        return set()
    declaring = PurePosixPath(path)
    base = declaring.parent
    if declaring.name not in {"lib.rs", "main.rs", "mod.rs"}:
        base = base / declaring.stem
    files: set[str] = set()
    for name in names:
        files.add((base / f"{name}.rs").as_posix())
        files.add((base / name / "mod.rs").as_posix())
    return files


def _param_identity(data: bytes, param):
    pattern = param.child_by_field_name("pattern")
    if pattern is None:
        pattern = child_of_type(param, "identifier")
    if pattern is None or pattern.type != "identifier":
        return None
    return node_text(data, pattern)


def _field_expression_parts(data: bytes, node):
    # tree-sitter-rust always exposes both fields on `field_expression`.
    return node.child_by_field_name("value"), node.child_by_field_name("field")


def _scoped_constructor_name(data: bytes, fn) -> str | None:
    if fn is None or fn.type != "scoped_identifier":
        return None
    parts = node_text(data, fn).split("::")
    if len(parts) >= 2 and parts[0][:1].isupper():
        return parts[0]
    return None


def _import_local_name(segments: list[str]) -> str:
    if not segments:
        return ""
    if len(segments) > 1 and segments[-1] == "self":
        return segments[-2]
    return segments[-1]


# -- expression receiver handlers -------------------------------------
#
# `_expr_owner` dispatch: one handler per tree-sitter expression kind. Each
# returns (type key, field names, field types) for the receiver.


def _owner_parenthesized(ext, expr, class_sid, local_types, bounds, depth):
    inner = _first_child_not_in(expr, {"(", ")"})
    return ext._expr_owner(inner, class_sid, local_types, bounds, depth + 1)


def _owner_reference(ext, expr, class_sid, local_types, bounds, depth):
    inner = _first_child_not_in(expr, {"&", "mut", "*"})
    return ext._expr_owner(inner, class_sid, local_types, bounds, depth + 1)


def _owner_try(ext, expr, class_sid, local_types, bounds, depth):
    inner = _first_child_not_in(expr, {"?", "."})
    return ext._expr_owner(inner, class_sid, local_types, bounds, depth + 1)


def _owner_from_declared(ext, declared, class_sid, bounds):
    if declared in bounds and bounds[declared]:
        return bounds[declared][0], None, None
    return ext._type_owner(ext._resolve_type_name(declared, [], class_sid))


def _owner_identifier(ext, expr, class_sid, local_types, bounds, depth):
    name = node_text(ext.data, expr)
    if name in {"self", "Self"}:
        return ext._type_owner(class_sid)
    declared = local_types.get(name)
    if declared:
        return _owner_from_declared(ext, declared, class_sid, bounds)
    if name[:1].isupper():
        return ext._type_owner(ext._resolve_type_name(name, [], class_sid))
    return None, None, None


def _deferred_owner(key: str, fname: str):
    if key.startswith(_DEFERRED_PREFIX):
        return f"{key}~{fname}", None, None
    return f"{_DEFERRED_PREFIX}{key}~{fname}", None, None


def _owner_field(ext, expr, class_sid, local_types, bounds, depth):
    value, field = _field_expression_parts(ext.data, expr)
    if value is None or field is None:
        return None, None, None
    fname = node_text(ext.data, field)
    key, _, field_map = ext._expr_owner(
        value, class_sid, local_types, bounds, depth + 1
    )
    if not key:
        return None, None, None
    if field_map is None:
        return _deferred_owner(key, fname)
    declared = field_map.get(fname)
    if declared is None:
        return None, None, None
    return _owner_from_declared(ext, declared, class_sid, bounds)


def _owner_struct(ext, expr, class_sid, local_types, bounds, depth):
    name_node = expr.child_by_field_name("name") or child_of_type(
        expr, "type_identifier", "scoped_type_identifier"
    )
    return ext._type_owner(ext._type_target(name_node, [], class_sid))


def _new_call_type(data: bytes, fn) -> str | None:
    if fn is None or fn.type != "scoped_identifier":
        return None
    parts = node_text(data, fn).split("::")
    if len(parts) >= 2 and parts[-1] == "new" and parts[0][:1].isupper():
        return parts[0]
    return None


def _owner_call(ext, expr, class_sid, local_types, bounds, depth):
    target = _new_call_type(ext.data, expr.child_by_field_name("function"))
    if target is None:
        return None, None, None
    return ext._type_owner(ext._resolve_type_name(target, [], class_sid))


def _owner_index(ext, expr, class_sid, local_types, bounds, depth):
    value = _first_child_not_in(expr, {"[", "]"})
    elem = ext._expr_element_type(value, class_sid, local_types, bounds)
    if not elem:
        return None, None, None
    return ext._type_owner(ext._resolve_type_name(elem, [], class_sid))


_EXPR_OWNER_HANDLERS = {
    "parenthesized_expression": _owner_parenthesized,
    "reference_expression": _owner_reference,
    "unary_expression": _owner_reference,
    "try_expression": _owner_try,
    "await_expression": _owner_try,
    "identifier": _owner_identifier,
    "self": _owner_identifier,
    "field_expression": _owner_field,
    "struct_expression": _owner_struct,
    "call_expression": _owner_call,
    "index_expression": _owner_index,
}


class _RustExtractor:
    def __init__(self, path: str, text: str, data: bytes, root_node, module: str):
        self.path = path
        self.text = text
        self.data = data
        self.root = root_node
        self.module = module
        self.crate_name = module.split(".", 1)[0]
        self.lines = split_source_lines(text)
        self.file_is_test = is_test_path(path)
        self.symbols: list[Symbol] = []
        self.edges: list[Edge] = []
        self.block_nodes: list = []
        self.bindings: dict[str, str] = {}
        self.local_types_defined: dict[str, str] = {}
        self.field_types_by_sid: dict[str, dict[str, str]] = {}
        self.field_names_by_sid: dict[str, set[str]] = {}
        self.field_elem_types_by_sid: dict[str, dict[str, str]] = {}

    # -- symbol helpers -------------------------------------------------
    def _sid(self, scope: list[str], name: str) -> str:
        qual = ".".join([*scope, name])
        return f"{self.module}:{qual}"

    def _add_symbol(self, sid: str, kind: str, node, body=None, cx: int = 1):
        s_line = start_line(node)
        e_line = end_line(node)
        self.symbols.append(
            Symbol(
                sid,
                kind,
                signature_before_body(self.data, node, body),
                "\n".join(self.lines[s_line - 1 : e_line]),
                s_line,
                e_line,
                cx,
            )
        )

    def _emit(self, owner: str, target: str | None, kind: str, line: int):
        if not target:
            return
        self.edges.append(Edge(owner, target, kind, line))
        if self.file_is_test and kind == "CALLS":
            self.edges.append(Edge(owner, target, "TESTS", line))

    def _alias(self, sid: str, scope: list[str], name: str):
        qual = ".".join([*scope, name])
        self.edges.append(Edge(f"{self.module}.{qual}", sid, "ALIAS", 0))
        if not scope:
            self.edges.append(Edge(f"{self.module}.{name}", sid, "ALIAS", 0))
            self.edges.append(Edge(f"{self.crate_name}.{name}", sid, "ALIAS", 0))

    # -- type collection ------------------------------------------------
    def _each_live_item(self, nodes, visit):
        """Visit items, skipping any whose `#[cfg(test)]` marker is pending."""
        pending_test = False
        for node in nodes:
            if node.type == "attribute_item":
                if _attribute_marks_test(self.data, node):
                    pending_test = True
                continue
            marked = pending_test
            pending_test = False
            if marked:
                continue
            visit(node)

    def _collect_types(self, nodes, scope: list[str]):
        self._each_live_item(
            nodes, lambda node: self._collect_type_item(node, scope)
        )

    def _collect_type_item(self, node, scope: list[str]):
        if node.type in _TYPE_ITEMS and node.type != "union_item":
            self._collect_type_name(node, scope)
        elif node.type == "mod_item":
            ident = child_of_type(node, "identifier")
            body = child_of_type(node, "declaration_list")
            if ident is not None and body is not None:
                self._collect_types(
                    body.children, [*scope, node_text(self.data, ident)]
                )

    def _collect_type_name(self, node, scope: list[str]):
        ident = node.child_by_field_name("name") or child_of_type(
            node, "type_identifier"
        )
        if ident is None:
            return
        name = node_text(self.data, ident)
        sid = self._sid(scope, name)
        self.local_types_defined[".".join([*scope, name])] = sid
        if not scope:
            self.local_types_defined[name] = sid
        if node.type == "struct_item":
            self._collect_struct_fields(node, sid)

    def _add_struct_field(self, decl, types, names, elems):
        if decl.type != "field_declaration":
            return
        fident = decl.child_by_field_name("name") or child_of_type(
            decl, "field_identifier"
        )
        type_node = decl.child_by_field_name("type")
        if fident is None or type_node is None:
            return
        fname = node_text(self.data, fident)
        core = _core_type_name(self.data, type_node)
        if core:
            types[fname] = core
            names.add(fname)
            elem = _element_type_name(self.data, type_node)
            if elem:
                elems[fname] = elem

    def _collect_struct_fields(self, node, sid: str):
        body = child_of_type(node, "field_declaration_list")
        types: dict[str, str] = {}
        names: set[str] = set()
        elems: dict[str, str] = {}
        if body is not None:
            for decl in body.children:
                self._add_struct_field(decl, types, names, elems)
        self.field_types_by_sid[sid] = types
        self.field_names_by_sid[sid] = names
        self.field_elem_types_by_sid[sid] = elems

    def _type_param_names(self, node) -> set[str]:
        out: set[str] = set()
        params = node.child_by_field_name("type_parameters")
        if params is None:
            params = child_of_type(node, "type_parameters")
        if params is None:
            return out
        for param in params.children:
            if param.type != "type_parameter":
                continue
            ident = param.child_by_field_name("name") or child_of_type(
                param, "type_identifier", "identifier"
            )
            if ident is not None:
                out.add(node_text(self.data, ident))
        return out

    def _generic_bounds(
        self, node, scope: list[str], class_sid: str | None
    ) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        params = node.child_by_field_name("type_parameters")
        if params is None:
            params = child_of_type(node, "type_parameters")
        if params is not None:
            for param in params.children:
                self._add_param_bounds(param, scope, class_sid, out)
        where = child_of_type(node, "where_clause")
        if where is not None:
            for pred in where.children:
                self._add_where_bounds(pred, scope, class_sid, out)
        return out

    def _resolve_bounds(
        self, bounds_node, scope: list[str], class_sid: str | None
    ) -> list[str]:
        out: list[str] = []
        for ref in _type_refs(self.data, bounds_node):
            target = self._resolve_type_name(ref, scope, class_sid)
            if target:
                out.append(target)
        return out

    def _add_param_bounds(
        self,
        param,
        scope: list[str],
        class_sid: str | None,
        out: dict[str, list[str]],
    ):
        if param.type != "type_parameter":
            return
        ident = param.child_by_field_name("name") or child_of_type(
            param, "type_identifier", "identifier"
        )
        if ident is None:
            return
        bounds = self._resolve_bounds(
            child_of_type(param, "trait_bounds"), scope, class_sid
        )
        if bounds:
            out[node_text(self.data, ident)] = bounds

    def _add_where_bounds(
        self,
        pred,
        scope: list[str],
        class_sid: str | None,
        out: dict[str, list[str]],
    ):
        if pred.type != "where_predicate":
            return
        left = pred.child_by_field_name("left")
        if left is None:
            left = child_of_type(pred, "type_identifier")
        if left is None:
            return
        pname = _core_type_name(self.data, left)
        bounds = self._resolve_bounds(
            child_of_type(pred, "trait_bounds"), scope, class_sid
        )
        if pname and bounds:
            out.setdefault(pname, []).extend(bounds)

    # -- name resolution ------------------------------------------------
    def _resolve_use_segments(self, segments: list[str]) -> list[str] | None:
        if not segments:
            return None
        head = segments[0]
        mod_parts = self.module.split(".")
        if head == "crate":
            resolved = [self.crate_name, *segments[1:]]
        elif head == "self":
            resolved = [*mod_parts, *segments[1:]]
        elif head == "super":
            resolved = self._resolve_super_segments(segments, mod_parts)
        else:
            resolved = list(segments)
        if len(resolved) > 1 and resolved[-1] == "self":
            resolved = resolved[:-1]
        return resolved

    def _resolve_super_segments(
        self, segments: list[str], mod_parts: list[str]
    ) -> list[str]:
        rest = list(segments)
        base = list(mod_parts)
        while rest and rest[0] == "super":
            rest.pop(0)
            if len(base) > 1:
                base.pop()
        return [*base, *rest]

    def _as_symbol_target(self, dotted: str) -> str:
        """`module.path.Type` owner path -> `module.path:Type` symbol id for impl methods."""
        if not dotted or ":" in dotted:
            return dotted
        head, _, tail = dotted.rpartition(".")
        return f"{head}:{tail}" if head else dotted

    def _resolve_local_type(self, name: str, scope: list[str]) -> str | None:
        if name in self.local_types_defined:
            return self.local_types_defined[name]
        if scope:
            qual = ".".join([*scope, name])
            if qual in self.local_types_defined:
                return self.local_types_defined[qual]
        return None

    def _resolve_binding_name(self, name: str) -> str | None:
        if name in self.bindings:
            return self.bindings[name]
        dot = name.find(".")
        if dot > 0:
            head, tail = name[:dot], name[dot + 1 :]
            if head in self.bindings:
                return f"{self.bindings[head]}.{tail}"
        return None

    def _resolve_path_name(self, name: str) -> str | None:
        dotted = self._resolve_use_segments(name.split("::"))
        return ".".join(dotted) if dotted else None

    def _resolve_type_name(
        self, name: str, scope: list[str], class_sid: str | None
    ) -> str | None:
        if not name:
            return None
        if name == "Self":
            return class_sid
        if name in _RUST_BUILTINS:
            return None
        if "::" in name:
            return self._resolve_path_name(name)
        if ":" in name:
            return name
        local = self._resolve_local_type(name, scope)
        if local:
            return local
        return self._resolve_binding_name(name) or f"{self.module}:{name}"

    def _type_target(
        self, type_node, scope: list[str], class_sid: str | None
    ) -> str | None:
        base = _core_type_name(self.data, type_node)
        if not base:
            return None
        return self._resolve_type_name(base, scope, class_sid)

    # -- imports --------------------------------------------------------
    def _flatten_use(self, node) -> list[tuple[list[str], str | None, bool]]:
        kind = node.type
        if kind == "identifier":
            return [(self._text_parts(node), None, False)]
        if kind == "scoped_identifier":
            return [(self._text_parts(node), None, False)]
        if kind == "scoped_use_list":
            return self._flatten_scoped_use_list(node)
        if kind == "use_list":
            return self._flatten_use_list(node)
        if kind == "use_as_clause":
            return self._flatten_use_as(node)
        if kind == "use_wildcard":
            return self._flatten_use_wildcard(node)
        return []

    def _text_parts(self, node) -> list[str]:
        return node_text(self.data, node).split("::")

    def _flatten_scoped_use_list(
        self, node
    ) -> list[tuple[list[str], str | None, bool]]:
        base_node = node.child_by_field_name("path") or node.children[0]
        base = self._text_parts(base_node)
        lst = child_of_type(node, "use_list")
        if lst is None:
            return []
        return [
            ([*base, *segments], alias, wildcard)
            for segments, alias, wildcard in self._flatten_use(lst)
        ]

    def _flatten_use_list(self, node) -> list[tuple[list[str], str | None, bool]]:
        out: list[tuple[list[str], str | None, bool]] = []
        for child in node.children:
            if child.type in {"{", "}", ","}:
                continue
            out.extend(self._flatten_use(child))
        return out

    def _flatten_use_as(self, node) -> list[tuple[list[str], str | None, bool]]:
        children = [c for c in node.children if c.type != "as"]
        if len(children) < 2:
            return []
        return [
            (
                self._text_parts(children[0]),
                node_text(self.data, children[-1]),
                False,
            )
        ]

    def _flatten_use_wildcard(self, node) -> list[tuple[list[str], str | None, bool]]:
        children = [c for c in node.children if c.type not in {"::", "*"}]
        if not children:
            return []
        return [(self._text_parts(children[0]), None, True)]

    def _handle_use(self, node):
        line = start_line(node)
        arg = None
        for child in node.children:
            if child.type in {"use", "visibility_modifier", ";"}:
                continue
            arg = child
            break
        if arg is None:
            return
        for segments, alias, wildcard in self._flatten_use(arg):
            self._emit_import(segments, alias, wildcard, line)

    def _emit_import(self, segments, alias, wildcard, line: int):
        resolved = self._resolve_use_segments(segments)
        if not resolved:
            return
        target = ".".join(resolved)
        self._emit(f"{self.module}:", target, "IMPORTS", line)
        if wildcard:
            return
        local = alias or _import_local_name(segments)
        if not local:
            return
        self.bindings[local] = target
        self.edges.append(Edge(f"{self.module}.{local}", target, "ALIAS", 0))

    # -- type uses ------------------------------------------------------
    def _emit_type_uses(
        self,
        owner: str,
        node,
        scope: list[str],
        class_sid: str | None,
        generic_params: set[str],
    ):
        if node is None:
            return
        for name in _type_refs(self.data, node):
            base = name.split("::")[-1].split("<", 1)[0]
            if name in generic_params or base in generic_params:
                continue
            target = self._resolve_type_name(name, scope, class_sid)
            self._emit(owner, target, "USES_TYPE", start_line(node))

    # -- symbols --------------------------------------------------------
    def _emit_type_item(self, node, scope: list[str]):
        ident = node.child_by_field_name("name") or child_of_type(
            node, "type_identifier"
        )
        if ident is None:
            return
        name = node_text(self.data, ident)
        sid = self._sid(scope, name)
        self._alias(sid, scope, name)
        body = child_of_type(node, "field_declaration_list", "enum_variant_list")
        self._add_symbol(sid, "class", node, body)
        if node.type == "type_item":
            type_node = node.child_by_field_name("type")
            self._emit_type_uses(sid, type_node, scope, sid, set())
            target = self._type_target(type_node, scope, sid)
            if target:
                self.edges.append(Edge(sid, target, "USES_TYPE", start_line(node)))
        elif node.type == "struct_item":
            self._emit_struct_fields(node, sid, scope)
        elif node.type == "trait_item":
            self.edges.append(Edge(sid, "*", "ABC_METHOD", 0))
            self._emit_trait_supertraits(node, scope, sid)
            self._emit_trait_methods(node, scope, sid)

    def _emit_struct_fields(self, node, sid: str, scope: list[str]):
        for fname, ftype in self.field_types_by_sid.get(sid, {}).items():
            target = self._resolve_type_name(ftype, scope, sid)
            if target:
                self.edges.append(Edge(f"{sid}.{fname}", target, "FIELD_TYPE", 0))
        body_node = child_of_type(node, "field_declaration_list")
        if body_node is None:
            return
        for decl in body_node.children:
            if decl.type != "field_declaration":
                continue
            fident = decl.child_by_field_name("name") or child_of_type(
                decl, "field_identifier"
            )
            if fident is None:
                continue
            fname = node_text(self.data, fident)
            fsid = f"{sid}.{fname}"
            s_line = start_line(decl)
            e_line = end_line(decl)
            self.symbols.append(
                Symbol(
                    fsid,
                    "field",
                    signature_before_body(self.data, decl, None),
                    "\n".join(self.lines[s_line - 1 : e_line]),
                    s_line,
                    e_line,
                    1,
                )
            )
            self._emit_type_uses(
                sid, decl.child_by_field_name("type"), scope, sid, set()
            )

    def _emit_trait_supertraits(self, node, scope: list[str], sid: str):
        bounds = child_of_type(node, "trait_bounds")
        if bounds is None:
            return
        for name in _type_refs(self.data, bounds):
            target = self._resolve_type_name(name, scope, sid)
            if target:
                self._emit(sid, target, "INHERITS", start_line(bounds))

    def _emit_trait_methods(self, node, scope: list[str], trait_sid: str):
        body = child_of_type(node, "declaration_list")
        if body is None:
            return
        generic_params = self._type_param_names(node)
        for member in body.children:
            if member.type not in {"function_item", "function_signature_item"}:
                continue
            ident = child_of_type(member, "identifier")
            if ident is None:
                continue
            mname = node_text(self.data, ident)
            msid = f"{trait_sid}.{mname}"
            body_node = child_of_type(member, "block")
            cx = (
                compute_complexity(body_node, _is_rust_decision, _skip_rust_nested)
                if body_node is not None
                else 1
            )
            self._add_symbol(msid, "method", member, body_node, cx)
            self._emit_function_types(
                msid, member, scope, trait_sid, generic_params
            )
            if body_node is not None:
                self.block_nodes.append(body_node)
                local_types, bounds = self._function_locals(
                    member, scope, trait_sid, generic_params
                )
                self._scan(body_node, msid, trait_sid, local_types, bounds)

    def _is_foreign_type(self, target: str) -> bool:
        """An impl whose self type lives outside this crate (e.g. `impl Trait for io::Error`)."""
        owner = target.split(":", 1)[0]
        return bool(owner) and owner.split(".")[0] != self.crate_name

    def _emit_impl_trait_edge(self, trait_node, type_target: str, scope: list[str]):
        if trait_node is None:
            return
        trait_target = self._type_target(trait_node, scope, None)
        if trait_target:
            self._emit(type_target, trait_target, "INHERITS", start_line(trait_node))

    def _emit_impl_member(
        self,
        member,
        scope: list[str],
        type_target: str,
        generic_params: set[str],
        bounds: dict[str, list[str]],
    ):
        if member.type != "function_item":
            return
        ident = child_of_type(member, "identifier")
        if ident is None:
            return
        mname = node_text(self.data, ident)
        msid = f"{type_target}.{mname}"
        body_node = child_of_type(member, "block")
        cx = (
            compute_complexity(body_node, _is_rust_decision, _skip_rust_nested)
            if body_node is not None
            else 1
        )
        self._add_symbol(msid, "method", member, body_node, cx)
        combined_params = set(generic_params) | self._type_param_names(member)
        combined_bounds = {
            **bounds,
            **self._generic_bounds(member, scope, type_target),
        }
        self._emit_function_types(
            msid,
            member,
            scope,
            type_target,
            combined_params,
            combined_bounds,
        )
        if body_node is None:
            return
        self.block_nodes.append(body_node)
        local_types, fn_bounds = self._function_locals(
            member,
            scope,
            type_target,
            combined_params,
            extra_bounds=combined_bounds,
        )
        self._scan(body_node, msid, type_target, local_types, fn_bounds)

    def _impl_owner(self, node, scope: list[str]):
        """(owner symbol id, impl generic params), or None when the impl is skipped."""
        type_node = node.child_by_field_name("type")
        if type_node is None:
            return None
        generic_params = self._type_param_names(node)
        if _core_type_name(self.data, type_node) in generic_params:
            return None
        type_target = self._type_target(type_node, scope, None)
        if not type_target or self._is_foreign_type(type_target):
            return None
        return self._as_symbol_target(type_target), generic_params

    def _emit_impl(self, node, scope: list[str]):
        owner = self._impl_owner(node, scope)
        if owner is None:
            return
        owner_sid, generic_params = owner
        self._emit_impl_trait_edge(
            node.child_by_field_name("trait"), owner_sid, scope
        )
        body = child_of_type(node, "declaration_list")
        if body is None:
            return
        bounds = self._generic_bounds(node, scope, owner_sid)
        for member in body.children:
            self._emit_impl_member(
                member, scope, owner_sid, generic_params, bounds
            )

    def _function_locals(
        self,
        node,
        scope: list[str],
        class_sid: str | None,
        generic_params: set[str],
        *,
        extra_bounds: dict[str, list[str]] | None = None,
    ) -> tuple[dict[str, str], dict[str, list[str]]]:
        local_types: dict[str, str] = {}
        params = child_of_type(node, "parameters")
        if params is not None:
            for param in params.children:
                if param.type != "parameter":
                    continue
                name = _param_identity(self.data, param)
                type_node = param.child_by_field_name("type")
                core = _core_type_name(self.data, type_node)
                if name is not None and core:
                    local_types[name] = core
        bounds = dict(extra_bounds or {})
        bounds.update(self._generic_bounds(node, scope, class_sid))
        return local_types, bounds

    def _emit_function_types(
        self,
        owner: str,
        node,
        scope: list[str],
        class_sid: str | None,
        generic_params: set[str],
        bounds: dict[str, list[str]] | None = None,
    ):
        params = child_of_type(node, "parameters")
        if params is not None:
            for param in params.children:
                if param.type != "parameter":
                    continue
                self._emit_type_uses(
                    owner,
                    param.child_by_field_name("type"),
                    scope,
                    class_sid,
                    generic_params,
                )
        ret = node.child_by_field_name("return_type")
        self._emit_type_uses(owner, ret, scope, class_sid, generic_params)

    def _emit_function(self, node, scope: list[str]):
        ident = child_of_type(node, "identifier")
        if ident is None:
            return
        name = node_text(self.data, ident)
        sid = self._sid(scope, name)
        body_node = child_of_type(node, "block")
        cx = (
            compute_complexity(body_node, _is_rust_decision, _skip_rust_nested)
            if body_node is not None
            else 1
        )
        self._add_symbol(sid, "function", node, body_node, cx)
        generic_params = self._type_param_names(node)
        self._emit_function_types(sid, node, scope, None, generic_params)
        if body_node is not None:
            self.block_nodes.append(body_node)
            local_types, bounds = self._function_locals(
                node, scope, None, generic_params
            )
            self._scan(
                body_node, sid, None, local_types, bounds, scope=scope
            )

    # -- expressions ----------------------------------------------------
    def _callee_field_ids(self, root_expr) -> set[int]:
        ids: set[int] = set()
        for desc in scoped_descendants(root_expr, _ITEM_SKIP):
            if desc.type != "call_expression":
                continue
            fn = desc.child_by_field_name("function")
            if fn is not None and fn.type == "field_expression":
                ids.add(fn.id)
        return ids

    def _scan(
        self,
        root_expr,
        owner_sid: str,
        class_sid: str | None,
        local_types: dict[str, str],
        bounds: dict[str, list[str]],
        scope: list[str] | None = None,
    ):
        scope = scope or []
        write_ids = self._write_ids(root_expr)
        callee_field_ids = self._callee_field_ids(root_expr)
        for desc in scoped_descendants(root_expr, _ITEM_SKIP):
            self._scan_node(
                desc,
                owner_sid,
                class_sid,
                local_types,
                bounds,
                scope,
                write_ids,
                callee_field_ids,
            )

    def _scan_node(
        self,
        desc,
        owner_sid,
        class_sid,
        local_types,
        bounds,
        scope,
        write_ids,
        callee_field_ids,
    ):
        kind = desc.type
        if kind == "let_declaration":
            self._bind_let(desc, owner_sid, class_sid, local_types, bounds, scope)
        elif kind == "call_expression":
            self._handle_call(
                desc, owner_sid, class_sid, local_types, bounds, scope
            )
        elif kind == "struct_expression":
            self._emit_struct_literal(desc, owner_sid, class_sid, scope)
        elif kind == "field_expression":
            if desc.id in callee_field_ids or desc.id in write_ids:
                return
            target = self._read_target(desc, class_sid, local_types, bounds)
            self._emit(owner_sid, target, "READS", start_line(desc))

    def _emit_struct_literal(self, desc, owner_sid, class_sid, scope):
        name_node = desc.child_by_field_name("name") or child_of_type(
            desc, "type_identifier", "scoped_type_identifier"
        )
        target = self._type_target(name_node, scope, class_sid)
        self._emit(owner_sid, target, "CALLS", start_line(desc))

    def _write_ids(self, root_expr) -> set[int]:
        ids: set[int] = set()
        for desc in scoped_descendants(root_expr, _ITEM_SKIP):
            if desc.type in {"assignment_expression", "compound_assignment_expr"}:
                if desc.children:
                    ids.add(desc.children[0].id)
        return ids

    def _bind_let(
        self,
        node,
        owner_sid: str,
        class_sid: str | None,
        local_types: dict[str, str],
        bounds: dict[str, list[str]],
        scope: list[str],
    ):
        pattern = node.child_by_field_name("pattern")
        if pattern is None or pattern.type != "identifier":
            return
        name = node_text(self.data, pattern)
        type_node = node.child_by_field_name("type")
        if type_node is not None:
            core = _core_type_name(self.data, type_node)
            if core:
                local_types[name] = core
            self._emit_type_uses(
                owner_sid, type_node, scope, class_sid, set(bounds)
            )
            return
        value = node.child_by_field_name("value")
        inferred = self._infer_value_type(value)
        if inferred:
            local_types[name] = inferred

    def _struct_literal_name(self, value) -> str | None:
        name_node = value.child_by_field_name("name") or child_of_type(
            value, "type_identifier", "scoped_type_identifier"
        )
        return _core_type_name(self.data, name_node)

    def _infer_value_type(self, value):
        if value is None:
            return None
        if value.type == "struct_expression":
            return self._struct_literal_name(value)
        if value.type == "call_expression":
            return _scoped_constructor_name(
                self.data, value.child_by_field_name("function")
            )
        if value.type in {"reference_expression", "unary_expression"}:
            inner = _first_child_not_in(value, {"&", "mut", "*"})
            return self._infer_value_type(inner)
        return None

    def _handle_call(
        self,
        node,
        owner_sid: str,
        class_sid: str | None,
        local_types: dict[str, str],
        bounds: dict[str, list[str]],
        scope: list[str],
    ):
        fn = node.child_by_field_name("function")
        if fn is None:
            return
        line = start_line(node)
        if fn.type == "field_expression":
            self._handle_method_call(
                fn, owner_sid, class_sid, local_types, bounds, line
            )
        elif fn.type == "scoped_identifier":
            self._handle_path_call(
                fn, owner_sid, class_sid, local_types, bounds, scope, line
            )
        elif fn.type == "identifier":
            self._handle_plain_call(fn, owner_sid, scope, line)

    def _handle_method_call(
        self, fn, owner_sid, class_sid, local_types, bounds, line: int
    ):
        value, field = _field_expression_parts(self.data, fn)
        if value is None or field is None:
            return
        mname = node_text(self.data, field)
        key, _, _ = self._expr_owner(value, class_sid, local_types, bounds)
        if key:
            self._emit(owner_sid, f"{key}.{mname}", "CALLS", line)

    def _scoped_call_owner(
        self,
        head: str,
        class_sid: str | None,
        local_types: dict[str, str],
        bounds: dict[str, list[str]],
        scope: list[str],
    ) -> str | None:
        if head == "Self":
            return class_sid
        if head in local_types:
            return self._resolve_type_name(local_types[head], scope, class_sid)
        if head in self.bindings:
            return self.bindings[head]
        if head in bounds:
            return bounds[head][0] if bounds[head] else None
        if head[:1].isupper():
            return self._resolve_type_name(head, scope, class_sid)
        return None

    def _handle_path_call(
        self,
        fn,
        owner_sid: str,
        class_sid: str | None,
        local_types: dict[str, str],
        bounds: dict[str, list[str]],
        scope: list[str],
        line: int,
    ):
        parts = node_text(self.data, fn).split("::")
        if len(parts) < 2:
            return
        mname = parts[-1]
        target_owner = self._scoped_call_owner(
            parts[0], class_sid, local_types, bounds, scope
        )
        if target_owner:
            self._emit(owner_sid, f"{target_owner}.{mname}", "CALLS", line)
            if mname == "new":
                self._emit(owner_sid, target_owner, "CALLS", line)
            return
        resolved = self._resolve_use_segments(parts)
        if resolved:
            self._emit(owner_sid, ".".join(resolved), "CALLS", line)

    def _handle_plain_call(self, fn, owner_sid: str, scope: list[str], line: int):
        name = node_text(self.data, fn)
        if name in self.bindings:
            self._emit(owner_sid, self.bindings[name], "CALLS", line)
        else:
            self._emit(owner_sid, self._sid(scope, name), "CALLS", line)

    def _type_owner(self, target: str | None):
        return (
            target,
            self.field_names_by_sid.get(target or "", set()),
            self.field_types_by_sid.get(target or ""),
        )

    def _expr_owner(
        self,
        expr,
        class_sid: str | None,
        local_types: dict[str, str],
        bounds: dict[str, list[str]],
        depth: int = 0,
    ):
        """(type key, field names, field types) for an expression receiver."""
        if expr is None or depth > 32:
            return None, None, None
        handler = _EXPR_OWNER_HANDLERS.get(expr.type)
        if handler is None:
            return None, None, None
        return handler(self, expr, class_sid, local_types, bounds, depth)

    def _field_element_type(self, expr, class_sid, local_types, bounds):
        value, field = _field_expression_parts(self.data, expr)
        if value is None or field is None:
            return None
        fname = node_text(self.data, field)
        key, _, _ = self._expr_owner(value, class_sid, local_types, bounds)
        if not key or key.startswith(_DEFERRED_PREFIX):
            return None
        return self.field_elem_types_by_sid.get(key, {}).get(fname)

    def _expr_element_type(self, expr, class_sid, local_types, bounds):
        if expr is None:
            return None
        if expr.type == "field_expression":
            return self._field_element_type(expr, class_sid, local_types, bounds)
        if expr.type in {
            "parenthesized_expression",
            "reference_expression",
            "unary_expression",
        }:
            inner = _first_child_not_in(expr, {"(", ")", "&", "mut", "*"})
            return self._expr_element_type(inner, class_sid, local_types, bounds)
        return None

    def _read_target(
        self,
        node,
        class_sid: str | None,
        local_types: dict[str, str],
        bounds: dict[str, list[str]],
    ) -> str | None:
        value, field = _field_expression_parts(self.data, node)
        if value is None or field is None:
            return None
        fname = node_text(self.data, field)
        key, _, field_map = self._expr_owner(
            value, class_sid, local_types, bounds
        )
        if not key:
            return None
        if key.startswith(_DEFERRED_PREFIX):
            return f"{key}~{fname}"
        if field_map is not None:
            if fname not in field_map:
                return None
            return f"{key}.{fname}"
        return f"{_DEFERRED_PREFIX}{key}~{fname}"

    # -- entry ----------------------------------------------------------
    def _emit_items(self, nodes, scope: list[str]):
        self._each_live_item(
            nodes, lambda node: self._emit_item(node, scope)
        )

    def _emit_item(self, node, scope: list[str]):
        kind = node.type
        if kind == "use_declaration":
            self._handle_use(node)
        elif kind in _TYPE_ITEMS and kind != "union_item":
            self._emit_type_item(node, scope)
        elif kind == "impl_item":
            self._emit_impl(node, scope)
        elif kind == "function_item":
            self._emit_function(node, scope)
        elif kind == "mod_item":
            self._emit_mod(node, scope)

    def _emit_mod(self, node, scope: list[str]):
        ident = child_of_type(node, "identifier")
        body = child_of_type(node, "declaration_list")
        if ident is not None and body is not None:
            self._emit_items(
                body.children, [*scope, node_text(self.data, ident)]
            )

    def run(self) -> FileAnalysis:
        self._collect_types(self.root.children, [])
        self._emit_items(self.root.children, [])
        skeleton = build_brace_skeleton(self.data, self.block_nodes)
        self.symbols.insert(
            0,
            Symbol(
                f"{self.module}:",
                "module",
                self.module,
                self.text,
                1,
                max(1, len(self.lines)),
                1,
            ),
        )
        return FileAnalysis(
            self.path,
            self.module,
            hashlib.sha256(self.text.encode("utf-8")).hexdigest(),
            skeleton,
            tuple(self.symbols),
            tuple(
                sorted(
                    set(self.edges),
                    key=lambda e: (e.source, e.target, e.kind, e.line),
                )
            ),
        )


def extract_rust_file(
    path: str,
    source: bytes,
    source_root: str = "",
    root: str = "",
    cargo_crates: dict[str, str] | None = None,
) -> FileAnalysis:
    text, data, root_node = parse_tree(source, path, "rust")
    module = rust_module_name(path, source_root, root, cargo_crates)
    return _RustExtractor(path, text, data, root_node, module).run()
