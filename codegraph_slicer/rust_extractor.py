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
_DEFERRED_PREFIX = "__fieldof__"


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


def _cargo_crate_name(crate_dir: Path) -> str | None:
    cargo = crate_dir / "Cargo.toml"
    try:
        data = tomllib.loads(cargo.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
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


def _crate_dir_for(path: str, root: str = "") -> tuple[Path | None, list[str]]:
    """Locate the nearest Cargo.toml above *path*; return (dir, crate-relative parts)."""
    pure = PurePosixPath(path)
    parts = list(pure.parts)
    if root:
        base = (Path(root) / Path(*parts)).resolve()
        limit = Path(root).resolve()
    else:
        base = Path(path).resolve()
        limit = None
    crate_dir: Path | None = None
    current = base.parent
    while True:
        if (current / "Cargo.toml").is_file():
            crate_dir = current
            break
        if limit is not None and current == limit:
            break
        if current == current.parent:
            break
        current = current.parent
    if crate_dir is not None:
        try:
            rel = base.relative_to(crate_dir)
            return crate_dir, list(rel.parts)
        except ValueError:
            return crate_dir, parts
    return None, parts


def _path_crate_fallback(parts: list[str], root: str) -> tuple[str, list[str]]:
    """Crate name and crate-relative parts when no Cargo.toml can be read."""
    for idx, part in enumerate(parts[:-1]):
        if part == "src":
            if idx >= 2 and parts[0] == "crates":
                return _normalize_crate_name(parts[1]), parts[idx:]
            if idx == 1:
                return _normalize_crate_name(parts[0]), parts[idx:]
            break
    if parts and parts[0] == "crates" and len(parts) >= 2:
        return _normalize_crate_name(parts[1]), parts[2:]
    if root:
        return _normalize_crate_name(Path(root).name), parts
    return "", parts


def rust_module_name(path: str, source_root: str = "", root: str = "") -> str:
    """Dotted module path for a Rust file: crate name plus its module path."""
    parts = list(PurePosixPath(path).parts)
    crate_dir, crate_parts = _crate_dir_for(path, root)
    crate = _cargo_crate_name(crate_dir) if crate_dir is not None else None
    if not crate:
        crate, crate_parts = _path_crate_fallback(parts, root)
    rel = list(crate_parts)
    if rel and rel[0] == "src":
        rel = rel[1:]
    leaf = rel[-1][:-3] if rel and rel[-1].endswith(".rs") else (rel[-1] if rel else "")
    if leaf in {"lib", "main"}:
        mod_parts: list[str] = []
    elif leaf == "mod":
        mod_parts = rel[:-1]
    else:
        mod_parts = [*rel[:-1], leaf] if leaf else rel[:-1]
    pieces = [crate, *mod_parts] if crate else mod_parts
    return ".".join(p for p in pieces if p)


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
        base = _core_type_name(data, node.child_by_field_name("type"))
        if base in _SMART_POINTERS:
            args = child_of_type(node, "type_arguments")
            if args is not None:
                for arg in args.children:
                    if arg.type not in {"<", ">", ","}:
                        inner = _core_type_name(data, arg)
                        if inner:
                            return inner
        return base
    if kind == "reference_type":
        for child in node.children:
            if child.type not in {"&", "mutable_specifier", "lifetime"}:
                return _core_type_name(data, child)
        return None
    if kind == "dynamic_type":
        return _core_type_name(
            data, child_of_type(node, "type_identifier", "generic_type")
        )
    if kind in {"array_type", "slice_type"}:
        return _core_type_name(
            data, child_of_type(node, "type_identifier", "generic_type")
        )
    return None


def _element_type_name(data: bytes, node) -> str | None:
    """Element type of an array/slice/Vec/Option type annotation."""
    if node is None:
        return None
    if node.type in {"reference_type", "readonly_type"}:
        for child in node.children:
            if child.type not in {"&", "mutable_specifier", "lifetime"}:
                return _element_type_name(data, child)
        return None
    if node.type in {"array_type", "slice_type"}:
        return _core_type_name(
            data, child_of_type(node, "type_identifier", "generic_type")
        )
    if node.type == "generic_type":
        base = _core_type_name(data, node.child_by_field_name("type"))
        if base in {"Vec", "VecDeque", "Option", "Box", "Rc", "Arc"}:
            args = child_of_type(node, "type_arguments")
            if args is not None:
                for arg in args.children:
                    if arg.type not in {"<", ">", ","}:
                        return _core_type_name(data, arg)
    return None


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
    value = node.child_by_field_name("value")
    field = node.child_by_field_name("field")
    if value is None or field is None:
        children = [c for c in node.children if c.type != "."]
        if len(children) == 2:
            value, field = children
    return value, field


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
    def _collect_types(self, nodes, scope: list[str]):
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
            if node.type in _TYPE_ITEMS and node.type != "union_item":
                ident = node.child_by_field_name("name") or child_of_type(
                    node, "type_identifier"
                )
                if ident is None:
                    continue
                name = node_text(self.data, ident)
                sid = self._sid(scope, name)
                qual = ".".join([*scope, name])
                self.local_types_defined[qual] = sid
                if not scope:
                    self.local_types_defined[name] = sid
                if node.type == "struct_item":
                    self._collect_struct_fields(node, sid)
            elif node.type == "mod_item":
                ident = child_of_type(node, "identifier")
                body = child_of_type(node, "declaration_list")
                if ident is not None and body is not None:
                    self._collect_types(
                        body.children, [*scope, node_text(self.data, ident)]
                    )

    def _collect_struct_fields(self, node, sid: str):
        body = child_of_type(node, "field_declaration_list")
        types: dict[str, str] = {}
        names: set[str] = set()
        elems: dict[str, str] = {}
        if body is not None:
            for decl in body.children:
                if decl.type != "field_declaration":
                    continue
                fident = decl.child_by_field_name("name") or child_of_type(
                    decl, "field_identifier"
                )
                type_node = decl.child_by_field_name("type")
                if fident is None or type_node is None:
                    continue
                fname = node_text(self.data, fident)
                core = _core_type_name(self.data, type_node)
                if core:
                    types[fname] = core
                    names.add(fname)
                    elem = _element_type_name(self.data, type_node)
                    if elem:
                        elems[fname] = elem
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
                if param.type != "type_parameter":
                    continue
                ident = param.child_by_field_name("name") or child_of_type(
                    param, "type_identifier", "identifier"
                )
                if ident is None:
                    continue
                pname = node_text(self.data, ident)
                bounds: list[str] = []
                for ref in _type_refs(
                    self.data, child_of_type(param, "trait_bounds")
                ):
                    target = self._resolve_type_name(ref, scope, class_sid)
                    if target:
                        bounds.append(target)
                if bounds:
                    out[pname] = bounds
        where = child_of_type(node, "where_clause")
        if where is not None:
            for pred in where.children:
                if pred.type != "where_predicate":
                    continue
                left = pred.child_by_field_name("left")
                if left is None:
                    left = child_of_type(pred, "type_identifier")
                if left is None:
                    continue
                pname = _core_type_name(self.data, left)
                bounds = []
                for ref in _type_refs(
                    self.data, child_of_type(pred, "trait_bounds")
                ):
                    target = self._resolve_type_name(ref, scope, class_sid)
                    if target:
                        bounds.append(target)
                if pname and bounds:
                    out.setdefault(pname, []).extend(bounds)
        return out

    # -- name resolution ------------------------------------------------
    def _resolve_use_segments(self, segments: list[str]) -> list[str] | None:
        if not segments:
            return None
        head = segments[0]
        mod_parts = self.module.split(".")
        if head == "crate":
            return [self.crate_name, *segments[1:]]
        if head == "self":
            return [*mod_parts, *segments[1:]]
        if head == "super":
            rest = list(segments)
            base = list(mod_parts)
            while rest and rest[0] == "super":
                rest.pop(0)
                if len(base) > 1:
                    base.pop()
            return [*base, *rest]
        return segments

    def _as_symbol_target(self, dotted: str) -> str:
        """`module.path.Type` owner path -> `module.path:Type` symbol id for impl methods."""
        if not dotted or ":" in dotted:
            return dotted
        head, _, tail = dotted.rpartition(".")
        return f"{head}:{tail}" if head else dotted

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
            dotted = self._resolve_use_segments(name.split("::"))
            return ".".join(dotted) if dotted else None
        if ":" in name:
            return name
        if name in self.local_types_defined:
            return self.local_types_defined[name]
        if scope:
            qual = ".".join([*scope, name])
            if qual in self.local_types_defined:
                return self.local_types_defined[qual]
        if name in self.bindings:
            return self.bindings[name]
        dot = name.find(".")
        if dot > 0:
            head, tail = name[:dot], name[dot + 1 :]
            if head in self.bindings:
                return f"{self.bindings[head]}.{tail}"
        return f"{self.module}:{name}"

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
            return [([node_text(self.data, node)], None, False)]
        if kind == "scoped_identifier":
            return [(node_text(self.data, node).split("::"), None, False)]
        if kind == "scoped_use_list":
            base_node = node.child_by_field_name("path") or node.children[0]
            base = node_text(self.data, base_node).split("::")
            lst = child_of_type(node, "use_list")
            if lst is None:
                return []
            out: list[tuple[list[str], str | None, bool]] = []
            for entry in self._flatten_use(lst):
                out.append(([*base, *entry[0]], entry[1], entry[2]))
            return out
        if kind == "use_list":
            out = []
            for child in node.children:
                if child.type in {"{", "}", ","}:
                    continue
                out.extend(self._flatten_use(child))
            return out
        if kind == "use_as_clause":
            children = [c for c in node.children if c.type != "as"]
            if len(children) < 2:
                return []
            return [
                (
                    node_text(self.data, children[0]).split("::"),
                    node_text(self.data, children[-1]),
                    False,
                )
            ]
        if kind == "use_wildcard":
            children = [c for c in node.children if c.type not in {"::", "*"}]
            if not children:
                return []
            return [
                (node_text(self.data, children[0]).split("::"), None, True)
            ]
        return []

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
            resolved = self._resolve_use_segments(segments)
            if not resolved:
                continue
            target = ".".join(resolved)
            self._emit(f"{self.module}:", target, "IMPORTS", line)
            if wildcard:
                continue
            local = alias or (segments[-1] if segments else "")
            if not local:
                continue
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

    def _emit_impl(self, node, scope: list[str]):
        type_node = node.child_by_field_name("type")
        if type_node is None:
            return
        generic_params = self._type_param_names(node)
        if _core_type_name(self.data, type_node) in generic_params:
            return
        type_target = self._type_target(type_node, scope, None)
        if not type_target or self._is_foreign_type(type_target):
            return
        owner_sid = self._as_symbol_target(type_target)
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
        callee_field_ids: set[int] = set()
        for desc in scoped_descendants(root_expr, _ITEM_SKIP):
            if desc.type == "call_expression":
                fn = desc.child_by_field_name("function")
                if fn is not None and fn.type == "field_expression":
                    callee_field_ids.add(fn.id)
        for desc in scoped_descendants(root_expr, _ITEM_SKIP):
            kind = desc.type
            if kind == "let_declaration":
                self._bind_let(
                    desc, owner_sid, class_sid, local_types, bounds, scope
                )
            elif kind == "call_expression":
                self._handle_call(
                    desc, owner_sid, class_sid, local_types, bounds, scope
                )
            elif kind == "struct_expression":
                name_node = desc.child_by_field_name("name") or child_of_type(
                    desc, "type_identifier", "scoped_type_identifier"
                )
                target = self._type_target(name_node, scope, class_sid)
                self._emit(owner_sid, target, "CALLS", start_line(desc))
            elif kind == "field_expression":
                if desc.id in callee_field_ids or desc.id in write_ids:
                    continue
                target = self._read_target(desc, class_sid, local_types, bounds)
                self._emit(owner_sid, target, "READS", start_line(desc))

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

    def _infer_value_type(self, value):
        if value is None:
            return None
        if value.type == "struct_expression":
            name_node = value.child_by_field_name("name") or child_of_type(
                value, "type_identifier", "scoped_type_identifier"
            )
            return _core_type_name(self.data, name_node)
        if value.type == "call_expression":
            fn = value.child_by_field_name("function")
            if fn is not None and fn.type == "scoped_identifier":
                parts = node_text(self.data, fn).split("::")
                if len(parts) >= 2 and parts[0][:1].isupper():
                    return parts[0]
            return None
        if value.type in {"reference_expression", "unary_expression"}:
            inner = next(
                (c for c in value.children if c.type not in {"&", "mut", "*"}),
                None,
            )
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
            value, field = _field_expression_parts(self.data, fn)
            if value is None or field is None:
                return
            mname = node_text(self.data, field)
            key, _, _ = self._expr_owner(
                value, class_sid, local_types, bounds
            )
            if key:
                self._emit(owner_sid, f"{key}.{mname}", "CALLS", line)
            return
        if fn.type == "scoped_identifier":
            parts = node_text(self.data, fn).split("::")
            if len(parts) < 2:
                return
            head, mname = parts[0], parts[-1]
            target_owner: str | None = None
            if head == "Self":
                target_owner = class_sid
            elif head in local_types:
                target_owner = self._resolve_type_name(
                    local_types[head], scope, class_sid
                )
            elif head in self.bindings:
                target_owner = self.bindings[head]
            elif head in bounds:
                target_owner = bounds[head][0] if bounds[head] else None
            elif head[:1].isupper():
                target_owner = self._resolve_type_name(head, scope, class_sid)
            if target_owner:
                self._emit(owner_sid, f"{target_owner}.{mname}", "CALLS", line)
                if mname == "new":
                    self._emit(owner_sid, target_owner, "CALLS", line)
            else:
                resolved = self._resolve_use_segments(parts)
                if resolved:
                    self._emit(owner_sid, ".".join(resolved), "CALLS", line)
            return
        if fn.type == "identifier":
            name = node_text(self.data, fn)
            if name in self.bindings:
                self._emit(owner_sid, self.bindings[name], "CALLS", line)
            else:
                self._emit(owner_sid, self._sid(scope, name), "CALLS", line)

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
        kind = expr.type
        if kind == "parenthesized_expression":
            inner = next(
                (c for c in expr.children if c.type not in {"(", ")"}), None
            )
            return self._expr_owner(
                inner, class_sid, local_types, bounds, depth + 1
            )
        if kind in {"reference_expression", "unary_expression"}:
            inner = next(
                (c for c in expr.children if c.type not in {"&", "mut", "*"}),
                None,
            )
            return self._expr_owner(
                inner, class_sid, local_types, bounds, depth + 1
            )
        if kind in {"try_expression", "await_expression"}:
            inner = next(
                (c for c in expr.children if c.type not in {"?", "."}), None
            )
            return self._expr_owner(
                inner, class_sid, local_types, bounds, depth + 1
            )
        if kind in {"identifier", "self"}:
            name = node_text(self.data, expr)
            if name in {"self", "Self"}:
                return (
                    class_sid,
                    self.field_names_by_sid.get(class_sid or "", set()),
                    self.field_types_by_sid.get(class_sid or ""),
                )
            declared = local_types.get(name)
            if declared:
                if declared in bounds and bounds[declared]:
                    return bounds[declared][0], None, None
                target = self._resolve_type_name(declared, [], class_sid)
                return (
                    target,
                    self.field_names_by_sid.get(target or "", set()),
                    self.field_types_by_sid.get(target or ""),
                )
            if name[:1].isupper():
                target = self._resolve_type_name(name, [], class_sid)
                return (
                    target,
                    self.field_names_by_sid.get(target or "", set()),
                    self.field_types_by_sid.get(target or ""),
                )
            return None, None, None
        if kind == "field_expression":
            value, field = _field_expression_parts(self.data, expr)
            if value is None or field is None:
                return None, None, None
            fname = node_text(self.data, field)
            key, _, field_map = self._expr_owner(
                value, class_sid, local_types, bounds, depth + 1
            )
            if not key:
                return None, None, None
            if field_map is None:
                if key.startswith(_DEFERRED_PREFIX):
                    return f"{key}~{fname}", None, None
                return f"{_DEFERRED_PREFIX}{key}~{fname}", None, None
            declared = field_map.get(fname)
            if declared is None:
                return None, None, None
            if declared in bounds and bounds[declared]:
                return bounds[declared][0], None, None
            target = self._resolve_type_name(declared, [], class_sid)
            return (
                target,
                self.field_names_by_sid.get(target or "", set()),
                self.field_types_by_sid.get(target or ""),
            )
        if kind == "struct_expression":
            name_node = expr.child_by_field_name("name") or child_of_type(
                expr, "type_identifier", "scoped_type_identifier"
            )
            target = self._type_target(name_node, [], class_sid)
            return (
                target,
                self.field_names_by_sid.get(target or "", set()),
                self.field_types_by_sid.get(target or ""),
            )
        if kind == "call_expression":
            fn = expr.child_by_field_name("function")
            if fn is not None and fn.type == "scoped_identifier":
                parts = node_text(self.data, fn).split("::")
                if (
                    len(parts) >= 2
                    and parts[-1] == "new"
                    and parts[0][:1].isupper()
                ):
                    target = self._resolve_type_name(parts[0], [], class_sid)
                    return (
                        target,
                        self.field_names_by_sid.get(target or "", set()),
                        self.field_types_by_sid.get(target or ""),
                    )
            return None, None, None
        if kind == "index_expression":
            value = expr.child_by_field_name("value")
            elem = self._expr_element_type(
                value, class_sid, local_types, bounds
            )
            if not elem:
                return None, None, None
            target = self._resolve_type_name(elem, [], class_sid)
            return (
                target,
                self.field_names_by_sid.get(target or "", set()),
                self.field_types_by_sid.get(target or ""),
            )
        return None, None, None

    def _expr_element_type(self, expr, class_sid, local_types, bounds):
        if expr is None:
            return None
        if expr.type == "field_expression":
            value, field = _field_expression_parts(self.data, expr)
            if value is None or field is None:
                return None
            fname = node_text(self.data, field)
            key, _, _ = self._expr_owner(
                value, class_sid, local_types, bounds
            )
            if not key or key.startswith(_DEFERRED_PREFIX):
                return None
            return self.field_elem_types_by_sid.get(key, {}).get(fname)
        if expr.type in {
            "parenthesized_expression",
            "reference_expression",
            "unary_expression",
        }:
            inner = next(
                (
                    c
                    for c in expr.children
                    if c.type not in {"(", ")", "&", "mut", "*"}
                ),
                None,
            )
            return self._expr_element_type(
                inner, class_sid, local_types, bounds
            )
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
    path: str, source: bytes, source_root: str = "", root: str = ""
) -> FileAnalysis:
    text, data, root_node = parse_tree(source, path, "rust")
    module = rust_module_name(path, source_root, root)
    return _RustExtractor(path, text, data, root_node, module).run()
