"""Transactional index, retaining raw references for rebinding across snapshots."""

from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
import contextlib
import glob
from dataclasses import dataclass
from functools import partial
import hashlib
import importlib.metadata
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath
from time import monotonic
from urllib.parse import quote
from .ast_extractor import (
    MODULE_END,
    SUPPORTED_EXTENSIONS,
    TS_JS_EXTENSIONS,
    CodeGraphError,
    CodeGraphParseError,
    Edge,
    FileAnalysis,
    Symbol,
    compute_c3_mro,
    detect_layout,
    extract_file,
    is_supported_source_path,
    is_test_path,
    module_name,
    plain_target,
    valid_path,
)

_RAW_SOURCE_EXTS = tuple(ext.encode("ascii") for ext in SUPPORTED_EXTENSIONS)
_RAW_EXCLUDED_EXTS = (b".d.ts", b".min.js", b".bundle.js", b".min.mjs", b".min.cjs")
_BATCH_SIZE = 200
_PARALLEL_THRESHOLD = 64
# Identity recorded in skipped_files for a symlinked source excluded under
# --skip-unparseable. The target is never read, so the identity is a fixed marker.
_SKIPPED_SYMLINK_IDENTITY = "symlink:refused"
# A C# project file: `global using` directives apply within its directory tree.
_CSPROJ_EXT = ".csproj"


def _default_jobs(jobs: int | None = None) -> int:
    if jobs is not None and jobs > 0:
        return jobs
    env = os.environ.get("CODEGRAPH_SLICER_JOBS", "").strip()
    if env.isdigit() and int(env) > 0:
        return int(env)
    main_mod = sys.modules.get("__main__")
    main_file = getattr(main_mod, "__file__", None) if main_mod is not None else None
    if not main_file or not Path(main_file).is_file():
        return 1
    cpus = os.cpu_count() or 2
    return max(1, min(4, cpus // 2))


def _worker_init() -> None:
    try:
        os.nice(10)
    except (AttributeError, OSError):
        pass


def _extract_path(path, raw, packages, source_root, path_aliases, root, go_modules=None, cargo_crates=None):
    if path.endswith(".rs"):
        from .rust_extractor import extract_rust_file

        return extract_rust_file(path, raw, source_root, root, cargo_crates)
    args = (path, raw, packages, source_root)
    if path_aliases is not None:
        args = (*args, path_aliases)
    if path.endswith(".go"):
        return extract_file(*args, go_modules=go_modules)
    return extract_file(*args)


def _extract_worker(task):
    path, raw, packages, source_root, path_aliases, root, go_modules, cargo_crates = task
    try:
        return path, _extract_path(
            path, raw, packages, source_root, path_aliases, root, go_modules, cargo_crates
        ), None
    except CodeGraphParseError as exc:
        return path, None, str(exc)


@dataclass(frozen=True)
class UnresolvedCallRef:
    source_file: str
    source_id: str
    kind: str
    line: int

    @classmethod
    def from_row(cls, row) -> "UnresolvedCallRef":
        if isinstance(row, cls):
            return row
        return cls(
            source_file=str(row["source_file"]),
            source_id=str(row["source_id"]),
            kind=str(row["kind"]),
            line=int(row["line"]),
        )

_SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".idea",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    "build",
    "target",
    ".gradle",
    ".next",
}


def _should_skip_rel_path(rel_parts: tuple[str, ...], include_hidden: bool = False) -> bool:
    if not rel_parts:
        return False
    if any(
        part in _SKIP_DIRS or (not include_hidden and part.startswith("."))
        for part in rel_parts[:-1]
    ):
        return True
    if not include_hidden and rel_parts[-1].startswith("."):
        return True
    leaf = rel_parts[-1]
    if leaf.startswith("swagger-ui") and leaf.endswith((".js", ".mjs", ".cjs")):
        return True
    return False


def _lang_group(path: str) -> str:
    if path.endswith(".py"):
        return "py"
    if path.endswith(".java"):
        return "java"
    if path.endswith(".cs"):
        return "cs"
    if path.endswith(".go"):
        return "go"
    if path.endswith(TS_JS_EXTENSIONS):
        return "ts"
    if path.endswith(".rs"):
        return "rust"
    return ""


def _raw_stem_module(
    path: str,
    source_root: str,
    root: str = "",
    go_modules: dict[str, str] | None = None,
    cargo_crates: dict[str, str] | None = None,
) -> str:
    if path.endswith(".py"):
        return module_name(path, source_root)
    if path.endswith(TS_JS_EXTENSIONS):
        from .ts_extractor import ts_module_name

        return ts_module_name(path, source_root)
    if path.endswith(".go"):
        from .go_extractor import go_module_name

        return go_module_name(path, go_modules)
    if path.endswith(".rs"):
        from .rust_extractor import rust_module_name

        return rust_module_name(path, source_root, root, cargo_crates)
    p = PurePosixPath(path).with_suffix("").as_posix()
    for pfx in ("src/main/java/", "src/test/java/", "src/", "app/", "java/"):
        if p.startswith(pfx):
            p = p[len(pfx) :]
            break
    return p.replace("/", ".")


def _rust_cfg_test_files(files, get_raw) -> set[str]:
    """Rust files included only via `#[cfg(test)] mod name;` declarations."""
    from .rust_extractor import cfg_test_module_files

    declared: set[str] = set()
    for path in files:
        if path.endswith(".rs"):
            declared |= cfg_test_module_files(path, get_raw(path))
    return declared & set(files)


def _sync_test_files(db, files, get_raw, changed, deleted, skipped) -> set[str]:
    """Recompute test-file classification, reusing the prior set when nothing changed."""
    if changed or deleted:
        return _rust_cfg_test_files(files, get_raw) - set(skipped)
    row = db.execute("SELECT value FROM metadata WHERE key='test_files'").fetchone()
    try:
        return set(json.loads(row[0])) if row else set()
    except (TypeError, ValueError):
        return set()


def _parse_go_module(raw: bytes) -> str:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("module "):
            return stripped[len("module ") :].strip().strip('"').split()[0]
    return ""


def _cargo_crate_map(manifests: dict[str, bytes]) -> dict[str, str]:
    """Root-relative crate directory -> crate name, from snapshot Cargo.toml text."""
    from .rust_extractor import crate_name_from_cargo

    crates = {}
    for directory, source in manifests.items():
        name = crate_name_from_cargo(source)
        if name:
            crates[directory] = name
    return crates


def _cargo_digest(manifests: dict[str, bytes]) -> bytes:
    digest = hashlib.sha256()
    for directory in sorted(manifests):
        digest.update(directory.encode("utf-8"))
        digest.update(b"\0")
        digest.update(manifests[directory])
        digest.update(b"\0")
    return digest.digest()


def _note_manifest(
    directory: Path, root: Path, filename: str, manifests: dict[str, bytes]
) -> None:
    path = directory / filename
    if path.is_symlink():
        return
    try:
        source = path.read_bytes()
    except OSError:
        return
    rel = PurePosixPath(directory.relative_to(root).as_posix())
    manifests[_posix_dir_name(rel)] = source


def _visible_child_dirs(dirnames: list[str], include_hidden: bool) -> list[str]:
    return [
        d
        for d in dirnames
        if d not in _SKIP_DIRS and (include_hidden or not d.startswith("."))
    ]


def _note_ancestor_manifests(
    start: Path, root: Path, filename: str, manifests: dict[str, bytes]
) -> None:
    """Note every ``filename`` from ``start`` up to (and including) ``root``."""
    for ancestor in (start, *start.parents):
        if ancestor == root or root in ancestor.parents:
            _note_manifest(ancestor, root, filename, manifests)


def _note_subtree_manifests(
    base: Path, root: Path, include_hidden: bool, filename: str,
    manifests: dict[str, bytes],
) -> None:
    """Note every ``filename`` under ``base``."""
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        dirnames[:] = _visible_child_dirs(dirnames, include_hidden)
        if filename in filenames:
            _note_manifest(Path(dirpath), root, filename, manifests)


def _read_workspace_manifests(
    root: Path, scopes: tuple[str, ...], include_hidden: bool, filename: str
) -> dict[str, bytes]:
    """Every ``filename`` under the workspace, keyed by root-relative directory."""
    manifests: dict[str, bytes] = {}
    for base in [root / s for s in scopes] if scopes else [root]:
        start = base if base.is_dir() else base.parent
        _note_ancestor_manifests(start, root, filename, manifests)
        if base.is_dir():
            _note_subtree_manifests(base, root, include_hidden, filename, manifests)
    return manifests


def _read_workspace_cargo_manifests(
    root: Path, scopes: tuple[str, ...], include_hidden: bool
) -> dict[str, bytes]:
    """Every Cargo.toml under the workspace, keyed by root-relative directory."""
    return _read_workspace_manifests(root, scopes, include_hidden, "Cargo.toml")


def _go_module_map(manifests: dict[str, bytes]) -> dict[str, str]:
    """Root-relative go.mod directory -> module path, from snapshot go.mod text."""
    modules = {}
    for directory, source in manifests.items():
        name = _parse_go_module(source)
        if name:
            modules[directory] = name
    return modules


def _go_module_digest(go_modules: dict[str, str] | None) -> bytes:
    digest = hashlib.sha256()
    modules = go_modules or {}
    for directory in sorted(modules):
        digest.update(directory.encode("utf-8"))
        digest.update(b"\0")
        digest.update(modules[directory].encode("utf-8"))
        digest.update(b"\0")
    return digest.digest()


def _is_disambiguated_module(
    path: str,
    module: str,
    source_root: str,
    root: str = "",
    go_modules: dict[str, str] | None = None,
    cargo_crates: dict[str, str] | None = None,
) -> bool:
    """True when ``module`` was renamed by ``_disambiguate_analysis``.

    Java packages and C# namespaces give modules like ``Acme.Core.A`` that differ
    from the path-derived stem but still end in the file stem. A disambiguation
    rename always appends a ``_suffix``, so the module no longer ends in the stem.
    """
    if module == _raw_stem_module(
        path, source_root, root, go_modules, cargo_crates
    ):
        return False
    stem = PurePosixPath(path).stem
    return not (module == stem or module.endswith("." + stem))


def _rename_module_ref(ref: str, old_mod: str, new_mod: str) -> str:
    """``ref`` with module ``old_mod`` renamed to ``new_mod``."""
    if ref == old_mod:
        return new_mod
    for sep in (":", ".", MODULE_END):
        prefix = f"{old_mod}{sep}"
        if ref.startswith(prefix):
            return f"{new_mod}{sep}{ref[len(prefix):]}"
    return ref


def _renamed_edge(e: Edge, rename) -> Edge:
    # An ATTRIBUTE_ALT target lists the alternative USES_TYPE targets.
    target = "\t".join(map(rename, e.target.split("\t"))) if e.kind == "ATTRIBUTE_ALT" else rename(e.target)
    return Edge(rename(e.source), target, e.kind, e.line)


def _is_workspace_symlink(path: Path, root: Path) -> bool:
    """True when ``path`` or a directory between it and ``root`` is a symlink."""
    return path.is_symlink() or any(
        parent.is_symlink() for parent in path.parents if parent != root and root in parent.parents
    )


def _git_source_kind(mode: bytes, typ: bytes, skip_unparseable: bool) -> str | None:
    """``"file"`` for a regular blob, ``"symlink"`` for a symlink skipped under
    --skip-unparseable, None for any entry that must be refused."""
    if typ == b"blob" and mode in {b"100644", b"100755"}:
        return "file"
    if typ == b"blob" and mode == b"120000" and skip_unparseable:
        return "symlink"
    return None


def _warn_skipped_symlink(name: str) -> None:
    sys.stderr.write(f"codegraph-slicer: warning: skipping symlink source {name}: symlink source refused\n")


def _defining_symbol(module: str, qualname: str, symbols) -> str:
    """The symbol that DEFINES ``module:qualname``. A dotted qualname prefix need
    not be a symbol (a C# type in a second namespace of the file carries that
    namespace); the nearest enclosing symbol, else the module, defines it."""
    head = qualname.rpartition(".")[0]
    while head and f"{module}:{head}" not in symbols:
        head = head.rpartition(".")[0]
    return f"{module}:{head}"


def _bind_attribute_alternatives(alt_members, resolved_edge_rows: list, unresolved_rows: list) -> None:
    """Bind each C# attribute reference to its first alternative that resolves;
    report one miss, for the first alternative, when none does."""
    for (*_, group), members in alt_members.items():
        ordered = [members[alt] for alt in group if alt in members]
        hit = next((m for m in ordered if m[2] is not None), None)
        if hit is None:
            unresolved_rows.append(ordered[0][:2])
        else:
            row = hit[0]
            resolved_edge_rows.append((row["source_file"], row["source_id"], hit[2], row["kind"], row["line"]))


def _overload_siblings(symbols) -> dict[str, list[str]]:
    """Every overload id (``M#2``, ...) under its unsuffixed name."""
    siblings: dict[str, list[str]] = defaultdict(list)
    for sid in symbols:
        if "#" in sid:
            siblings[sid.partition("#")[0]].append(sid)
    return siblings


def _receiver_classes(owner_sid: str | None, symbols, return_types) -> list:
    """Classes a call prefix denotes: the class itself, else the return types
    of the function it names."""
    if owner_sid in symbols and symbols[owner_sid] in ("class", "interface"):
        return [owner_sid]
    return return_types.get(owner_sid or "", [])


class _CsNamespaceScope:
    """Where a C# file sees extension methods: the namespaces it declares and
    their enclosing ones, its `using` namespaces and `using static` classes
    (global usings included), and the global namespace."""

    def __init__(self, wildcard_imports, aliases):
        self.wildcard_imports = wildcard_imports
        self.aliases = aliases
        self._own: dict[str, set[str]] | None = None
        self._memo: dict[str, frozenset[str]] = {}

    def _own_namespaces(self) -> dict[str, set[str]]:
        # A namespace binds `{ns}.{Type}` to each type declared in it, so a
        # file declares the imported namespaces that bind one of its types.
        if self._own is None:
            self._own = defaultdict(set)
            for key, val in self.aliases.items():
                ns, mod = key.rpartition(".")[0], val.partition(":")[0]
                if ns in self.wildcard_imports.get(mod, ()):
                    self._own[mod].add(ns)
        return self._own

    def _scopes(self, module: str) -> frozenset[str]:
        if module not in self._memo:
            own = self._own_namespaces().get(module, ())
            enclosing = {ns.rsplit(".", i)[0] for ns in own for i in range(1, ns.count(".") + 1)}
            self._memo[module] = frozenset({*self.wildcard_imports.get(module, ()), *enclosing, "__default_ns__"})
        return self._memo[module]

    def sees(self, module: str, ext_sid: str) -> bool:
        cls_sid = ext_sid.rpartition(".")[0]
        cls_name = cls_sid.rpartition(".")[2].rpartition(":")[2]
        return any(
            self.aliases.get(scope) == cls_sid or self.aliases.get(f"{scope}.{cls_name}") == cls_sid
            for scope in self._scopes(module)
        )


class _MemberLookup:
    """Where a method name resolves on a class: a member of the class (of any
    part, for a C# partial type), else of the first base in C3 order that has
    one; failing both, a C# extension method on the class or a base."""

    def __init__(self, symbols, class_bases, partial_siblings, extensions, cs_scope: "_CsNamespaceScope"):
        self.symbols = symbols
        self.class_bases = class_bases
        self.partial_siblings = partial_siblings
        self.extensions = extensions
        self.cs_scope = cs_scope
        self._mro_memo: dict[str, tuple[str, ...]] = {}

    def _mro(self, cls_sid: str) -> tuple[str, ...]:
        mro = self._mro_memo.get(cls_sid)
        if mro is None:
            mro = self._mro_memo[cls_sid] = compute_c3_mro(cls_sid, self.class_bases)
        return mro

    def _member_of(self, classes, mname: str) -> str | None:
        return next((f"{c}.{mname}" for c in classes if f"{c}.{mname}" in self.symbols), None)

    def mro_method(self, cls_sid: str, mname: str) -> str | None:
        group = (cls_sid, *self.partial_siblings.get(cls_sid, ()))
        # Members of every part come before any base, as for one class.
        return self._member_of(group, mname) or self._base_member(group, mname)

    def _base_member(self, group: tuple[str, ...], mname: str) -> str | None:
        for part in group:
            for base in self._mro(part)[1:]:
                found = self._member_of((base, *self.partial_siblings.get(base, ())), mname)
                if found:
                    return found
        return None

    def extension_method(self, cls_sid: str, mname: str, caller_module: str) -> list[str]:
        if not self.extensions:
            return []
        return next((found for base in self._mro(cls_sid) if (found := self._visible(base, mname, caller_module))), [])

    def _visible(self, cls_sid: str, mname: str, caller_module: str) -> list[str]:
        return [e for e in self.extensions.get((cls_sid, mname), ()) if self.cs_scope.sees(caller_module, e)]


def _disambiguate_analysis(
    analysis: FileAnalysis, taken_modules: set[str]
) -> FileAnalysis:
    old_mod = analysis.module
    if old_mod not in taken_modules:
        taken_modules.add(old_mod)
        return analysis
    ext_tag = PurePosixPath(analysis.path).suffix.lstrip(".")
    candidate = f"{old_mod}_{ext_tag}" if ext_tag else f"{old_mod}_2"
    if candidate in taken_modules:
        path_mod = PurePosixPath(analysis.path).with_suffix("").as_posix().replace("/", ".")
        candidate = f"{path_mod}_{ext_tag}" if path_mod != old_mod else f"{old_mod}_{len(taken_modules)}"
    idx = 2
    base_cand = candidate
    while candidate in taken_modules:
        candidate = f"{base_cand}_{idx}"
        idx += 1
    taken_modules.add(candidate)

    _rewrite = partial(_rename_module_ref, old_mod=old_mod, new_mod=candidate)
    new_symbols = tuple(
        Symbol(
            _rewrite(s.symbol_id),
            s.kind,
            candidate if s.kind == "module" else s.signature,
            s.body,
            s.start,
            s.end,
            s.cx,
        )
        for s in analysis.symbols
    )
    new_edges = tuple(_renamed_edge(e, _rewrite) for e in analysis.edges)
    return FileAnalysis(
        analysis.path,
        candidate,
        analysis.blob_sha,
        analysis.skeleton,
        new_symbols,
        new_edges,
    )


def _dedupe_analysis_symbols(analysis: FileAnalysis) -> FileAnalysis:
    seen: dict[str, int] = {}
    has_dups = False
    for s in analysis.symbols:
        if s.symbol_id in seen:
            has_dups = True
            break
        seen[s.symbol_id] = 1
    if not has_dups:
        return analysis
    seen.clear()
    used: set[str] = set()
    new_symbols: list[Symbol] = []
    for s in analysis.symbols:
        sid = s.symbol_id
        if sid not in used:
            used.add(sid)
            seen[sid] = 1
            new_symbols.append(s)
        else:
            n = seen.get(sid, 1) + 1
            cand = f"{sid}#{n}"
            while cand in used:
                n += 1
                cand = f"{sid}#{n}"
            seen[sid] = n
            used.add(cand)
            new_symbols.append(
                Symbol(cand, s.kind, s.signature, s.body, s.start, s.end, s.cx)
            )
    return FileAnalysis(
        analysis.path,
        analysis.module,
        analysis.blob_sha,
        analysis.skeleton,
        tuple(new_symbols),
        analysis.edges,
    )


def _go_unique_symbols(db, analysis: FileAnalysis) -> tuple:
    """Suffix cross-file duplicate ids (e.g. package-level `init`) with `#n`."""
    used = {
        row[0]
        for row in db.execute(
            "SELECT symbol_id FROM symbols WHERE module=?", (analysis.module,)
        )
    }
    out: list[Symbol] = []
    for symbol in analysis.symbols:
        sid = symbol.symbol_id
        if sid in used and symbol.kind == "module":
            continue
        if sid in used:
            n = 2
            while f"{sid}#{n}" in used:
                n += 1
            sid = f"{sid}#{n}"
            symbol = Symbol(
                sid, symbol.kind, symbol.signature, symbol.body,
                symbol.start, symbol.end, symbol.cx,
            )
        used.add(sid)
        out.append(symbol)
    return tuple(out)


def _prepare_analysis(raw_analysis: FileAnalysis, taken_modules: set[str], db):
    """Deduplicate symbols and, for Go, allow one shared module symbol per package."""
    if not raw_analysis.path.endswith(".go"):
        return (
            _dedupe_analysis_symbols(
                _disambiguate_analysis(raw_analysis, taken_modules)
            ),
            None,
        )
    # Every .go file in a package deliberately shares one module id.
    analysis = _dedupe_analysis_symbols(raw_analysis)
    taken_modules.add(analysis.module)
    return analysis, _go_unique_symbols(db, analysis)


def _symbols_for_insert(analysis: FileAnalysis, go_symbols):
    return analysis.symbols if go_symbols is None else go_symbols


def _normalize_scopes(scope: tuple[str, ...] | list[str] | None) -> tuple[str, ...]:
    if not scope:
        return ()
    out: set[str] = set()
    for raw in scope:
        text = str(raw).replace("\\", "/").strip()
        if not text:
            raise CodeGraphError("invalid empty scope path")
        if text.startswith("/"):
            raise CodeGraphError(f"invalid scope path outside repository: {raw!r}")
        p = PurePosixPath(text.rstrip("/") or ".")
        if p.is_absolute() or ".." in p.parts:
            raise CodeGraphError(f"invalid scope path outside repository: {raw!r}")
        norm = p.as_posix()
        if norm == ".":
            return ()
        out.add(norm)
    return tuple(sorted(out))


def _in_scopes(rel_posix: str, scopes: tuple[str, ...]) -> bool:
    if not scopes:
        return True
    return any(rel_posix == s or rel_posix.startswith(s + "/") for s in scopes)


def _walk_workspace_dir(
    base: Path, include_hidden: bool, found: set[Path], projects: set[Path] | None = None
) -> None:
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        dirnames[:] = [
            d
            for d in dirnames
            if d not in _SKIP_DIRS and (include_hidden or not d.startswith("."))
        ]
        for fname in filenames:
            if include_hidden or not fname.startswith("."):
                _note_workspace_file(Path(dirpath), fname, found, projects)


def _note_workspace_file(dirpath: Path, fname: str, found: set[Path], projects: set[Path] | None) -> None:
    if is_supported_source_path(fname):
        found.add(dirpath / fname)
    elif projects is not None and fname.endswith(_CSPROJ_EXT):
        projects.add(dirpath)


def _ancestor_csproj_dirs(root: Path, base: Path) -> set[Path]:
    """Directories between ``root`` and a scope ``base`` that hold a .csproj:
    that project encloses the scope's C# files."""
    return {d for d in base.parents if (d == root or root in d.parents) and any(d.glob("*" + _CSPROJ_EXT))}


def _iter_workspace_files(
    root: Path,
    scopes: tuple[str, ...] = (),
    *,
    include_hidden: bool = False,
    projects: set[Path] | None = None,
) -> list[Path]:
    """Source files under ``root`` (or its ``scopes``). When ``projects`` is
    given, also collect the directories holding a .csproj into it."""
    found: set[Path] = set()
    roots = [root / s for s in scopes] if scopes else [root]
    for base in roots:
        if projects is not None:
            projects.update(_ancestor_csproj_dirs(root, base))
        if base.is_file():
            if is_supported_source_path(base.name):
                found.add(base)
            continue
        if base.is_dir():
            _walk_workspace_dir(base, include_hidden, found, projects)
    return sorted(found)


def _project_dir_names(root: Path, projects: set[Path]) -> list[str]:
    """Root-relative POSIX names of .csproj directories; ``""`` is the root."""
    return sorted({"" if d == root else d.relative_to(root).as_posix() for d in projects})


def _git_tree_csproj_dirs(ls_tree: bytes, include_hidden: bool) -> list[str]:
    """.csproj directories of a ``git ls-tree -r -z`` listing, as _project_dir_names."""
    dirs = set()
    for entry in ls_tree.split(b"\0"):
        meta, _, raw_path = entry.partition(b"\t")
        if raw_path.endswith(_CSPROJ_EXT.encode()) and meta.split()[1:2] == [b"blob"]:
            rel = PurePosixPath(raw_path.decode("utf8", "replace"))
            if not _should_skip_rel_path(rel.parts, include_hidden):
                dirs.add(_posix_dir_name(rel.parent))
    return sorted(dirs)


def _posix_dir_name(d: PurePosixPath) -> str:
    return "" if d == PurePosixPath(".") else d.as_posix()


def _git_tree_entry(
    entry: bytes, skip_unparseable: bool
) -> tuple[str, str, str] | None:
    """Parsed ``(name, source_kind, oid_text)`` for one ls-tree entry.

    Returns None for entries that are not source blobs of interest.
    """
    if not entry:
        return None
    meta, raw_path = entry.split(b"\t", 1)
    mode, typ, oid = meta.split()
    if not raw_path.endswith(_RAW_SOURCE_EXTS) or raw_path.endswith(
        _RAW_EXCLUDED_EXTS
    ):
        return None
    source_kind = _git_source_kind(mode, typ, skip_unparseable)
    if source_kind is None:
        raise CodeGraphError(f"non-regular Python source refused: {raw_path!r}")
    try:
        name = valid_path(raw_path.decode("utf8"))
    except UnicodeError as exc:
        raise CodeGraphError(f"non-UTF8 Python path: {raw_path!r}") from exc
    return name, source_kind, oid.decode("ascii")


def _git_tree_sources(
    ls_tree: bytes,
    include_hidden: bool,
    scopes: tuple[str, ...],
    skip_unparseable: bool,
) -> tuple[dict[str, tuple[str, str]], dict[str, str]]:
    """Source blobs of a ``git ls-tree -r -z`` listing, with refused symlinks."""
    files: dict[str, tuple[str, str]] = {}
    skipped: dict[str, str] = {}
    for entry in ls_tree.split(b"\0"):
        parsed = _git_tree_entry(entry, skip_unparseable)
        if parsed is None:
            continue
        name, source_kind, oid_text = parsed
        if _should_skip_rel_path(
            PurePosixPath(name).parts, include_hidden
        ) or not _in_scopes(name, scopes):
            continue
        if source_kind == "symlink":
            skipped[name] = _SKIPPED_SYMLINK_IDENTITY
            _warn_skipped_symlink(name)
            continue
        files[name] = ("git:" + oid_text, oid_text)
    return files, skipped


def _note_config_blob(
    path_text: str,
    oid_text: str,
    include_hidden: bool,
    found: dict[str, str],
    go_mods: dict[str, str],
    cargo: dict[str, str],
) -> None:
    """Record one git-tree config blob in the map its path selects."""
    if path_text in {"tsconfig.json", "jsconfig.json"}:
        found[path_text] = oid_text
        return
    rel = PurePosixPath(path_text)
    if _should_skip_rel_path(rel.parts, include_hidden):
        return
    if path_text == "go.mod" or path_text.endswith("/go.mod"):
        go_mods[_posix_dir_name(rel.parent)] = oid_text
    elif path_text == "Cargo.toml" or path_text.endswith("/Cargo.toml"):
        cargo[_posix_dir_name(rel.parent)] = oid_text


def _git_tree_config_blobs(
    ls_tree: bytes, include_hidden: bool
) -> tuple[str | None, str | None, dict[str, str], dict[str, str]]:
    """Blob oids of tsconfig.json, jsconfig.json, every go.mod and Cargo.toml."""
    found: dict[str, str] = {}
    go_mods: dict[str, str] = {}
    cargo: dict[str, str] = {}
    for entry in ls_tree.split(b"\0"):
        if not entry:
            continue
        meta, raw_path = entry.split(b"\t", 1)
        _, typ, oid = meta.split()
        if typ != b"blob":
            continue
        _note_config_blob(
            raw_path.decode("utf8", "replace"),
            oid.decode("ascii"),
            include_hidden,
            found,
            go_mods,
            cargo,
        )
    return (
        found.get("tsconfig.json"),
        found.get("jsconfig.json"),
        go_mods,
        cargo,
    )


def _assert_projects_fresh(metadata: dict[str, str], csproj_dirs: list[str]) -> None:
    """A .csproj added, moved or removed rescopes C# `global using` directives."""
    if "csproj_dirs" in metadata and json.loads(metadata["csproj_dirs"]) != csproj_dirs:
        raise StaleSnapshotError(
            "snapshot is stale: the set of C# .csproj projects changed; run codegraph-slicer sync ROOT --db DB"
        )


def _nearest_project(path: str, project_dirs: frozenset[str]) -> str | None:
    """The .csproj directory nearest above ``path``; None outside every project."""
    parent = PurePosixPath(path).parent
    for d in (parent, *parent.parents):
        name = _posix_dir_name(d)
        if name in project_dirs:
            return name
    return None


def _read_ts_or_js_config(root: Path) -> bytes:
    from .ts_extractor import parse_tsconfig_paths

    for cfg_name in ("tsconfig.json", "tsconfig.base.json", "jsconfig.json"):
        cfg_path = root / cfg_name
        if cfg_path.is_file() and not cfg_path.is_symlink():
            data = cfg_path.read_bytes()
            if cfg_name == "tsconfig.json" and not parse_tsconfig_paths(data):
                base_cfg = root / "tsconfig.base.json"
                if base_cfg.is_file() and not base_cfg.is_symlink():
                    base_data = base_cfg.read_bytes()
                    if parse_tsconfig_paths(base_data):
                        return base_data
            return data
    return b""


class InvalidRevisionError(CodeGraphError):
    pass


class StaleSnapshotError(CodeGraphError):
    pass


def git_env() -> dict[str, str]:
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    env.update(
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
    )
    return env


def _constructor_call_edges(
    kind: str,
    source_file: str,
    source_id: str,
    target: str,
    line: int,
    symbols: dict[str, str],
) -> list[tuple[str, str, str, str, int]]:
    if kind != "CALLS" or symbols.get(target) != "class":
        return []
    short = target.rpartition(":")[2].rpartition(".")[2] or target.rpartition(":")[2]
    for ctor_id in (f"{target}.{short}", f"{target}.constructor"):
        if ctor_id in symbols:
            return [(source_file, source_id, ctor_id, kind, line)]
    return []


def _field_member_target(raw_target: str, symbols: dict[str, str]) -> str | None:
    """Map a dotted cross-file field reference ('pkg.Cls.Cls.f') to its 'module:Qual.f' field symbol."""
    parts = raw_target.split(".")
    for i in range(len(parts) - 1, 0, -1):
        cand = ".".join(parts[:i]) + ":" + ".".join(parts[i:])
        if symbols.get(cand) == "field":
            return cand
    return None


_DEFERRED_READ_PREFIXES = ("__fieldof__", "__elemof__")


def _deferred_read_target(
    raw_target: str, resolve, field_types: dict[tuple[str, str], list[str]], symbols
) -> str | None:
    """Resolve an extractor-deferred READS path through cross-file FIELD_TYPE facts.

    `__fieldof__<owner>~f1~f2` reads field f2 of the type of f1 on <owner>;
    `__elemof__<owner>~f1~f2` starts from the element type of array field f1.
    """
    prefix = next((p for p in _DEFERRED_READ_PREFIXES if raw_target.startswith(p)), None)
    if prefix is None:
        return None
    owner, sep, rest = raw_target[len(prefix) :].partition("~")
    chain = [part for part in rest.split("~") if part]
    cls_sid = resolve(owner) if sep else None
    if not cls_sid or not chain:
        return None
    if prefix == "__elemof__":
        fname, *chain = chain
        candidates = field_types.get((cls_sid, fname), ())
        if not candidates:
            return None
        cls_sid = candidates[0]
    for fname in chain[:-1]:
        candidates = field_types.get((cls_sid, fname), ())
        if not candidates:
            return None
        cls_sid = candidates[0]
    target = f"{cls_sid}.{chain[-1]}"
    return target if target in symbols else _field_member_target(target, symbols)


def _resolve_read_target(raw_target, resolve, field_types, symbols) -> str | None:
    return _deferred_read_target(raw_target, resolve, field_types, symbols) or (
        _field_member_target(raw_target, symbols)
    )


def _arity_ok(req: tuple[int, int | None], cand: tuple[int, int | None]) -> bool:
    r_min, _ = req
    c_min, c_max = cand
    return c_min <= r_min and (c_max is None or c_max >= r_min)


def _satisfies_protocol(
    csid: str,
    reqs: dict[str, tuple[int, int | None]],
    method_arities: dict[str, tuple[int, int | None]],
) -> bool:
    return all(
        f"{csid}.{m}" in method_arities
        and _arity_ok(req_a, method_arities[f"{csid}.{m}"])
        for m, req_a in reqs.items()
    )


def _sync_running(db_path: Path) -> bool:
    """True if a live process is building a temp DB for db_path (see sync_atomically)."""
    for tmp in glob.glob(glob.escape(str(db_path)) + ".sync-*.tmp"):
        try:
            os.kill(int(Path(tmp).name.rsplit(".sync-", 1)[1].split("-", 1)[0]), 0)
        except ValueError:
            continue
        except ProcessLookupError:
            continue
        except OSError:
            pass
        return True
    return False


_REPLACE_LOCK_TIMEOUT = 5.0


def sync_atomically(path, run):
    """Run run(store) on a temp copy of the DB, then os.replace it over path.

    Queries see the previous complete DB, or no file at all, never a partial one.
    Concurrent syncs each build their own temp file; the last to finish wins.
    """
    final = Path(path).resolve()
    fd, tmp_name = tempfile.mkstemp(
        dir=final.parent, prefix=f"{final.name}.sync-{os.getpid()}-", suffix=".tmp"
    )
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        if final.exists():
            src = sqlite3.connect("file:" + quote(str(final), safe="/") + "?mode=rw", uri=True)
            dst = sqlite3.connect(tmp)
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
        with GraphStore(tmp) as store:
            result = run(store)
        # Hold the old DB's write lock across the swap: a writer mid-transaction makes this sync
        # fail with "database is locked" (old DB intact) instead of committing into the orphaned inode.
        guard = sqlite3.connect(final, timeout=_REPLACE_LOCK_TIMEOUT) if final.exists() else None
        try:
            if guard:
                guard.execute("BEGIN EXCLUSIVE")
            os.replace(tmp, final)
            for suffix in ("-wal", "-shm", "-journal"):
                Path(str(final) + suffix).unlink(missing_ok=True)
        finally:
            if guard:
                guard.close()
    finally:
        for suffix in ("", "-wal", "-shm", "-journal"):
            Path(str(tmp) + suffix).unlink(missing_ok=True)
    return result


class GraphStore:
    def __init__(self, path, *, readonly=False):
        if readonly:
            if not Path(path).exists() and _sync_running(Path(path).resolve()):
                raise CodeGraphError(
                    f"no completed sync exists yet for {path}; wait for the running sync to finish, then retry"
                )
            uri = "file:" + quote(str(Path(path).resolve()), safe="/") + "?mode=ro"
            self.db = sqlite3.connect(uri, uri=True)
        else:
            self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA trusted_schema=OFF")
        if readonly:
            self.db.execute("PRAGMA query_only=ON")
            self.db.execute("SELECT path FROM files LIMIT 0")
        else:
            self.db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS files(
                    path TEXT PRIMARY KEY, module TEXT NOT NULL, blob_sha TEXT NOT NULL,
                    loc INTEGER NOT NULL, skeleton TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS symbols(
                    symbol_id TEXT PRIMARY KEY, file_path TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
                    module TEXT NOT NULL, qualname TEXT NOT NULL, kind TEXT NOT NULL,
                    start_line INTEGER NOT NULL, end_line INTEGER NOT NULL, signature TEXT NOT NULL,
                    body TEXT NOT NULL, cx INTEGER NOT NULL, token_est INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS raw_edges(
                    source_file TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
                    source_id TEXT NOT NULL, target_id TEXT NOT NULL, kind TEXT NOT NULL, line INTEGER NOT NULL,
                    PRIMARY KEY(source_file,source_id,target_id,kind,line));
                CREATE TABLE IF NOT EXISTS edges(
                    source_file TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
                    source_id TEXT NOT NULL, target_id TEXT NOT NULL, kind TEXT NOT NULL, line INTEGER NOT NULL,
                    PRIMARY KEY(source_file,source_id,target_id,kind,line));
                CREATE TABLE IF NOT EXISTS diagnostics(
                    source_file TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
                    source_id TEXT NOT NULL, target TEXT NOT NULL, kind TEXT NOT NULL,
                    line INTEGER NOT NULL, reason TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS ei ON edges(source_id,kind);
                CREATE INDEX IF NOT EXISTS et ON edges(target_id,kind);
                CREATE INDEX IF NOT EXISTS sm ON symbols(module);
                CREATE INDEX IF NOT EXISTS sq ON symbols(qualname);
                CREATE INDEX IF NOT EXISTS sf ON symbols(file_path,qualname,kind,cx);
                CREATE INDEX IF NOT EXISTS df ON diagnostics(source_file);
                CREATE INDEX IF NOT EXISTS ds ON diagnostics(source_id);
            """)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self.db.close()

    def test_paths(self) -> set[str]:
        """Files classified as test code at sync time (e.g. Rust cfg(test) modules)."""
        if getattr(self, "_test_paths", None) is None:
            row = self.db.execute(
                "SELECT value FROM metadata WHERE key='test_files'"
            ).fetchone()
            try:
                self._test_paths = set(json.loads(row[0])) if row else set()
            except (TypeError, ValueError):
                self._test_paths = set()
        return self._test_paths

    def is_test_file(self, path: str) -> bool:
        clean = str(path).replace("\\", "/")
        return is_test_path(clean) or clean in self.test_paths()

    @contextlib.contextmanager
    def read_snapshot(self):
        if self.db.in_transaction:
            yield
            return
        self.db.execute("BEGIN DEFERRED")
        try:
            self.db.execute("SELECT 1 FROM metadata LIMIT 1").fetchall()
            yield
        finally:
            if self.db.in_transaction:
                self.db.rollback()

    def sync_workspace(
        self,
        root,
        *,
        include_hidden: bool = False,
        skip_unparseable: bool = False,
        scope=None,
    ):
        root = Path(root).resolve(strict=True)
        if not root.is_dir():
            raise CodeGraphError(f"workspace root is not a directory: {root}")
        if not include_hidden and os.environ.get("CODEGRAPH_INCLUDE_HIDDEN") == "1":
            include_hidden = True
        scopes = _normalize_scopes(scope)
        files = {}
        skipped_symlinks = {}
        projects: set[Path] = set()
        for path in _iter_workspace_files(root, scopes, include_hidden=include_hidden, projects=projects):
            rel = path.relative_to(root)
            if _should_skip_rel_path(rel.parts, include_hidden):
                continue
            if _is_workspace_symlink(path, root):
                if not skip_unparseable:
                    raise CodeGraphError(f"symlink source refused: {rel.as_posix()}")
                name = valid_path(rel.as_posix())
                skipped_symlinks[name] = _SKIPPED_SYMLINK_IDENTITY
                _warn_skipped_symlink(name)
                continue
            name = valid_path(rel.as_posix())
            data = path.read_bytes()
            files[name] = ("sha256:" + hashlib.sha256(data).hexdigest(), path)
        tsconfig_bytes = _read_ts_or_js_config(root)
        return self._sync(
            files,
            loader=lambda p: p.read_bytes(),
            snapshot_root=str(root),
            snapshot_kind="workspace",
            tsconfig_bytes=tsconfig_bytes,
            include_hidden=include_hidden,
            skip_unparseable=skip_unparseable,
            scopes=scopes,
            go_modules=_go_module_map(
                _read_workspace_manifests(root, scopes, include_hidden, "go.mod")
            ),
            cargo_manifests=_read_workspace_cargo_manifests(
                root, scopes, include_hidden
            ),
            preskipped=skipped_symlinks,
            csproj_dirs=_project_dir_names(root, projects),
        )

    def sync_git_tree(
        self,
        root,
        revision,
        *,
        include_hidden: bool = False,
        skip_unparseable: bool = False,
        scope=None,
    ):
        root = Path(root).resolve(strict=True)
        if not include_hidden and os.environ.get("CODEGRAPH_INCLUDE_HIDDEN") == "1":
            include_hidden = True
        if (
            not revision
            or revision.startswith("-")
            or any(ord(c) < 32 for c in revision)
        ):
            raise InvalidRevisionError("invalid revision")

        def git(*args):
            result = subprocess.run(
                ["git", "-C", str(root), *args],
                env=git_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            if result.returncode:
                raise InvalidRevisionError(
                    result.stderr.decode("utf8", "replace").strip()
                )
            return result.stdout

        scopes = _normalize_scopes(scope)
        rev = git("rev-parse", "--verify", revision + "^{commit}").decode().strip()
        ls_tree = git("ls-tree", "-r", "-z", rev)
        files, skipped_symlinks = _git_tree_sources(
            ls_tree, include_hidden, scopes, skip_unparseable
        )
        tsconfig_oid, jsconfig_oid, go_mod_oids, cargo_oids = (
            _git_tree_config_blobs(ls_tree, include_hidden)
        )
        cfg_oid = tsconfig_oid or jsconfig_oid
        tsconfig_bytes = git("cat-file", "blob", cfg_oid) if cfg_oid else b""
        go_modules = _go_module_map(
            {
                directory: git("cat-file", "blob", oid)
                for directory, oid in go_mod_oids.items()
            }
        )
        cargo_manifests = {
            directory: git("cat-file", "blob", oid)
            for directory, oid in cargo_oids.items()
        }
        return self._sync(
            files,
            loader=lambda oid: git("cat-file", "blob", oid),
            snapshot_root=str(root),
            snapshot_kind="git",
            snapshot_revision=rev,
            tsconfig_bytes=tsconfig_bytes,
            include_hidden=include_hidden,
            skip_unparseable=skip_unparseable,
            scopes=scopes,
            go_modules=go_modules,
            cargo_manifests=cargo_manifests,
            preskipped=skipped_symlinks,
            csproj_dirs=_git_tree_csproj_dirs(ls_tree, include_hidden),
        )

    def _sync(
        self,
        files,
        loader=None,
        *,
        snapshot_root,
        snapshot_kind,
        snapshot_revision="",
        tsconfig_bytes=b"",
        include_hidden=False,
        skip_unparseable=False,
        scopes=(),
        go_modules=None,
        cargo_manifests=(),
        preskipped=None,
        csproj_dirs=(),
    ):
        started = monotonic()
        base_digest = hashlib.sha256()
        for source_name in (
            "ast_extractor.py",
            "treesitter_support.py",
            "java_extractor.py",
            "csharp_extractor.py",
            "ts_extractor.py",
            "go_extractor.py",
            "rust_extractor.py",
            "store.py",
        ):
            source_path = Path(__file__).with_name(source_name)
            if source_path.exists():
                base_digest.update(source_path.read_bytes())
                base_digest.update(b"\0")
        base_digest.update(f"{sys.version_info.major}.{sys.version_info.minor}".encode())
        for pkg_name in (
            "tree-sitter",
            "tree-sitter-java",
            "tree-sitter-c-sharp",
            "tree-sitter-typescript",
            "tree-sitter-javascript",
            "tree-sitter-go",
            "tree-sitter-rust",
            "tree-sitter-language-pack",
        ):
            try:
                ver = importlib.metadata.version(pkg_name)
            except importlib.metadata.PackageNotFoundError:
                ver = ""
            base_digest.update(f"\0{pkg_name}:{ver}".encode())
        tsconfig_sha = (
            "sha256:" + hashlib.sha256(tsconfig_bytes).hexdigest()
            if tsconfig_bytes
            else ""
        )
        path_aliases = None
        if tsconfig_bytes:
            from .ts_extractor import parse_tsconfig_paths

            path_aliases = parse_tsconfig_paths(tsconfig_bytes)
        raw_cache = {}

        def get_raw(p):
            if p not in raw_cache:
                data = loader(files[p][1]) if loader else files[p][1]
                expected = files[p][0]
                if expected.startswith("sha256:"):
                    actual = "sha256:" + hashlib.sha256(data).hexdigest()
                    if actual != expected:
                        raise CodeGraphError(f"workspace file modified during sync: {p}")
                raw_cache[p] = data
            return raw_cache[p]


        self.db.execute("BEGIN IMMEDIATE")
        with self.db:
            old_rows = list(self.db.execute("SELECT path,blob_sha,module FROM files"))
            old = {row["path"]: row["blob_sha"] for row in old_rows}
            old_modules = {row["path"]: row["module"] for row in old_rows}
            # preskipped: sources excluded before loading (not in ``files``).
            skipped = dict(preskipped or {})
            if skip_unparseable:
                for path, (identity, _) in sorted(files.items()):
                    if path.endswith("__init__.py") and old.get(path) != identity:
                        try:
                            extract_file(path, get_raw(path))
                        except CodeGraphParseError as exc:
                            skipped[path] = identity
                            sys.stderr.write(
                                f"codegraph-slicer: warning: skipping unparseable file {path}: {exc}\n"
                            )
            source_root, packages = detect_layout(p for p in files if p not in skipped)
            digest = base_digest.copy()
            # A layout change renames modules, so every file is re-extracted.
            digest.update(f"\0{source_root}\0{','.join(sorted(packages))}".encode())
            digest.update(b"\0go:")
            digest.update(_go_module_digest(go_modules))
            cargo_crates = _cargo_crate_map(cargo_manifests)
            digest.update(b"\0cargo:")
            digest.update(_cargo_digest(cargo_manifests))
            if tsconfig_bytes:
                digest.update(b"\0")
                digest.update(tsconfig_bytes)
            engine_sha = digest.hexdigest()
            prior_engine = self.db.execute(
                "SELECT value FROM metadata WHERE key='engine_sha'"
            ).fetchone()
            engine_matches = prior_engine is not None and prior_engine[0] == engine_sha
            deleted = set(old) - set(files)
            changed_set = {
                path
                for path, (identity, _) in files.items()
                if path not in skipped and (not engine_matches or old.get(path) != identity)
            }
            if changed_set or deleted:
                stem_groups: dict[str, set[str]] = defaultdict(set)
                for p in (set(files) - set(skipped)) | set(old):
                    stem_groups[
                        _raw_stem_module(
                            p, source_root, snapshot_root, go_modules, cargo_crates
                        )
                    ].add(p)
                affected_stems = {
                    _raw_stem_module(
                        p, source_root, snapshot_root, go_modules, cargo_crates
                    )
                    for p in (changed_set | deleted)
                }
                for p, mod in old_modules.items():
                    if _is_disambiguated_module(
                        p, mod, source_root, snapshot_root, go_modules, cargo_crates
                    ):
                        raw_m = _raw_stem_module(
                            p, source_root, snapshot_root, go_modules, cargo_crates
                        )
                        affected_stems.add(raw_m)
                        affected_stems.add(mod)
                for stem in affected_stems:
                    for p in stem_groups.get(stem, ()):
                        if p in files and p not in skipped:
                            changed_set.add(p)
            changed = sorted(changed_set)
            self._test_paths = _sync_test_files(
                self.db, files, get_raw, changed, deleted, skipped
            )
            for path in sorted(deleted | set(changed)):
                self.db.execute("DELETE FROM files WHERE path=?", (path,))
            # Modules still owned by files this sync does not re-extract.
            held = {row[1]: row[0] for row in self.db.execute("SELECT path,module FROM files")}
            taken_modules = set(held)
            deferred: list[FileAnalysis] = []
            parsed_count = 0

            def _insert_analysis(raw_analysis: FileAnalysis) -> None:
                nonlocal parsed_count
                # Go files of one package share a module id by design; deferring
                # them would only re-extract a sibling (same ids, extra work).
                if raw_analysis.module in held and not raw_analysis.path.endswith(".go"):
                    deferred.append(raw_analysis)
                    return
                analysis, go_symbols = _prepare_analysis(
                    raw_analysis, taken_modules, self.db
                )
                symbols_to_insert = _symbols_for_insert(analysis, go_symbols)
                self.db.execute(
                    "INSERT INTO files VALUES(?,?,?,?,?)",
                    (
                        analysis.path,
                        analysis.module,
                        files[analysis.path][0],
                        analysis.symbols[0].end,
                        analysis.skeleton,
                    ),
                )
                self.db.executemany(
                    "INSERT INTO symbols VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    [
                        (
                            symbol.symbol_id,
                            analysis.path,
                            analysis.module,
                            symbol.symbol_id.split(":", 1)[1],
                            symbol.kind,
                            symbol.start,
                            symbol.end,
                            symbol.signature,
                            symbol.body,
                            symbol.cx,
                            len(symbol.body) // 4 + 1,
                        )
                        for symbol in symbols_to_insert
                    ],
                )
                self.db.executemany(
                    "INSERT INTO raw_edges VALUES(?,?,?,?,?)",
                    [
                        (analysis.path, e.source, e.target, e.kind, e.line)
                        for e in analysis.edges
                    ],
                )
                parsed_count += 1

            workers = _default_jobs()
            if len(changed) >= _PARALLEL_THRESHOLD and workers > 1:
                with ProcessPoolExecutor(
                    max_workers=workers, initializer=_worker_init
                ) as pool:
                    for offset in range(0, len(changed), _BATCH_SIZE):
                        batch_paths = changed[offset : offset + _BATCH_SIZE]
                        tasks = []
                        for path in batch_paths:
                            raw = get_raw(path)
                            raw_cache.pop(path, None)
                            tasks.append(
                                (
                                    path,
                                    raw,
                                    packages,
                                    source_root,
                                    path_aliases,
                                    snapshot_root,
                                    go_modules,
                                    cargo_crates,
                                )
                            )
                        for path, raw_analysis, err in pool.map(
                            _extract_worker, tasks, chunksize=16
                        ):
                            if err is not None:
                                if not skip_unparseable:
                                    raise CodeGraphParseError(err)
                                skipped[path] = files[path][0]
                                sys.stderr.write(
                                    f"codegraph-slicer: warning: skipping unparseable file {path}: {err}\n"
                                )
                                continue
                            _insert_analysis(raw_analysis)
            else:
                for path in changed:
                    try:
                        raw = get_raw(path)
                        raw_cache.pop(path, None)
                        raw_analysis = _extract_path(
                            path,
                            raw,
                            packages,
                            source_root,
                            path_aliases,
                            snapshot_root,
                            go_modules,
                            cargo_crates,
                        )
                    except CodeGraphParseError as exc:
                        if not skip_unparseable:
                            raise
                        skipped[path] = files[path][0]
                        sys.stderr.write(
                            f"codegraph-slicer: warning: skipping unparseable file {path}: {exc}\n"
                        )
                        continue
                    _insert_analysis(raw_analysis)
            self._reassign_collisions(
                deferred,
                held,
                taken_modules,
                lambda p: _extract_path(
                    p,
                    get_raw(p),
                    packages,
                    source_root,
                    path_aliases,
                    snapshot_root,
                    go_modules,
                    cargo_crates,
                ),
                _insert_analysis,
            )
            removed = deleted | (set(old) & set(skipped))
            for path in sorted(set(old) & set(skipped)):
                self.db.execute("DELETE FROM files WHERE path=?", (path,))
            projects_json = json.dumps(list(csproj_dirs))
            if changed or removed or self._metadata_value("csproj_dirs") != projects_json:
                self._rebind(
                    source_root=source_root,
                    root=snapshot_root,
                    go_modules=go_modules,
                    cargo_crates=cargo_crates,
                    project_dirs=frozenset(csproj_dirs),
                )
            self.db.execute(
                "INSERT INTO metadata(key,value) VALUES('engine_sha',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (engine_sha,),
            )
            for key, value in (
                ("snapshot_root", snapshot_root),
                ("snapshot_kind", snapshot_kind),
                ("snapshot_revision", snapshot_revision),
                ("source_root", source_root),
                ("packages", ",".join(sorted(packages))),
                ("include_hidden", "1" if include_hidden else "0"),
                ("skip_unparseable", "1" if skip_unparseable else "0"),
                ("tsconfig_sha", tsconfig_sha),
                ("skipped_files", json.dumps(skipped, sort_keys=True)),
                ("test_files", json.dumps(sorted(self._test_paths))),
                ("scopes", json.dumps(list(scopes))),
                ("csproj_dirs", projects_json),
            ):
                self.db.execute(
                    "INSERT INTO metadata(key,value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, value),
                )
            res = {
                "parsed_files": parsed_count,
                "cached_files": len(files) - parsed_count - len(set(skipped) & set(files)),
                "deleted_files": len(deleted),
                "total_symbols": self.db.execute(
                    "SELECT count(*) FROM symbols"
                ).fetchone()[0],
                "total_edges": self.db.execute("SELECT count(*) FROM edges").fetchone()[0],
                "unresolved_references": self.db.execute(
                    "SELECT count(*) FROM diagnostics"
                ).fetchone()[0],
                "source_root": source_root,
                "packages": sorted(packages),
                "elapsed_ms": round((monotonic() - started) * 1000, 3),
            }
            if skip_unparseable:
                res["skipped_unparseable"] = sorted(skipped)
            return res

    def assert_fresh(self):
        """Refuse ordinary queries unless the indexed Python source is current."""
        metadata = {
            row["key"]: row["value"]
            for row in self.db.execute(
                "SELECT key,value FROM metadata WHERE key IN ('snapshot_root','snapshot_kind','snapshot_revision','include_hidden','skip_unparseable','tsconfig_sha','skipped_files','scopes','csproj_dirs')"
            )
        }
        root_text = metadata.get("snapshot_root")
        kind = metadata.get("snapshot_kind")
        include_hidden = metadata.get("include_hidden") == "1"
        skip_unparseable = metadata.get("skip_unparseable") == "1"
        scopes = tuple(json.loads(metadata.get("scopes") or "[]"))
        if not root_text or kind not in {"workspace", "git"}:
            raise StaleSnapshotError("snapshot freshness cannot be verified: missing source metadata; run codegraph-slicer sync ROOT --db DB")
        try:
            root = Path(root_text).resolve(strict=True)
            cfg_bytes = _read_ts_or_js_config(root)
            actual_tsconfig_sha = (
                "sha256:" + hashlib.sha256(cfg_bytes).hexdigest()
                if cfg_bytes
                else ""
            )
            if "tsconfig_sha" in metadata and actual_tsconfig_sha != metadata.get("tsconfig_sha", ""):
                raise StaleSnapshotError(
                    "snapshot is stale: Python source differs at tsconfig.json; run codegraph-slicer sync ROOT --db DB"
                )
            if kind == "workspace":
                actual = {}
                projects: set[Path] = set()
                for path in _iter_workspace_files(root, scopes, include_hidden=include_hidden, projects=projects):
                    rel = path.relative_to(root)
                    if _should_skip_rel_path(rel.parts, include_hidden):
                        continue
                    if _is_workspace_symlink(path, root):
                        if skip_unparseable:
                            actual[valid_path(rel.as_posix())] = _SKIPPED_SYMLINK_IDENTITY
                            continue
                        raise StaleSnapshotError(f"snapshot is stale: symlink source refused: {rel.as_posix()}")
                    name = valid_path(rel.as_posix())
                    actual[name] = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
                _assert_projects_fresh(metadata, _project_dir_names(root, projects))
            else:
                def git(*args, input=None):
                    result = subprocess.run(["git", "-C", str(root), *args], env=git_env(), input=input, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
                    if result.returncode:
                        raise StaleSnapshotError("snapshot freshness cannot be verified: " + result.stderr.decode("utf8", "replace").strip())
                    return result.stdout

                head = git("rev-parse", "--verify", "HEAD^{commit}").decode().strip()
                if head != metadata.get("snapshot_revision"):
                    raise StaleSnapshotError("snapshot is stale: repository HEAD moved; run codegraph-slicer sync ROOT --revision HEAD --db DB")
                object_format = git("rev-parse", "--show-object-format").decode("ascii").strip()
                hash_function = {"sha1": hashlib.sha1, "sha256": hashlib.sha256}.get(object_format)
                if hash_function is None:
                    raise StaleSnapshotError(f"snapshot freshness cannot be verified: unsupported Git object format {object_format!r}")
                actual = {}
                ls_tree = git("ls-tree", "-r", "-z", head)
                _assert_projects_fresh(metadata, _git_tree_csproj_dirs(ls_tree, include_hidden))
                for entry in ls_tree.split(b"\0"):
                    if not entry:
                        continue
                    meta, raw_path = entry.split(b"\t", 1)
                    mode, typ, oid = meta.split()
                    if not raw_path.endswith(_RAW_SOURCE_EXTS) or raw_path.endswith(_RAW_EXCLUDED_EXTS):
                        continue
                    source_kind = _git_source_kind(mode, typ, skip_unparseable)
                    if source_kind is None:
                        raise StaleSnapshotError(f"snapshot source cannot be verified: non-regular Python source {raw_path!r}")
                    name = valid_path(raw_path.decode("utf8"))
                    if _should_skip_rel_path(PurePosixPath(name).parts, include_hidden) or not _in_scopes(name, scopes):
                        continue
                    actual[name] = _SKIPPED_SYMLINK_IDENTITY if source_kind == "symlink" else "git:" + oid.decode("ascii")
                working = {}
                for path in _iter_workspace_files(root, scopes, include_hidden=True):
                    rel = path.relative_to(root)
                    if ".git" in rel.parts:
                        continue
                    if _should_skip_rel_path(rel.parts, include_hidden) and rel.as_posix() not in actual:
                        continue
                    if _is_workspace_symlink(path, root):
                        if skip_unparseable:
                            working[valid_path(rel.as_posix())] = _SKIPPED_SYMLINK_IDENTITY
                            continue
                        raise StaleSnapshotError(f"snapshot freshness cannot be verified: symlink source refused: {rel.as_posix()}")
                    name = valid_path(rel.as_posix())
                    data = path.read_bytes()
                    oid = hash_function(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
                    working[name] = "git:" + oid
                if working != actual:
                    changed = sorted(set(working) ^ set(actual) or {path for path in working if working.get(path) != actual.get(path)})
                    detail = changed[0] if changed else "Python file set"
                    raise StaleSnapshotError(f"snapshot is stale: Python source differs at {detail}; run codegraph-slicer sync ROOT --db DB to index the current working tree")
        except StaleSnapshotError:
            raise
        except (OSError, UnicodeError, ValueError) as exc:
            raise StaleSnapshotError(f"snapshot freshness cannot be verified: {exc}; run codegraph-slicer sync ROOT --db DB") from exc
        indexed = {row["path"]: row["blob_sha"] for row in self.db.execute("SELECT path,blob_sha FROM files")}
        if metadata.get("skipped_files"):
            indexed.update(json.loads(metadata["skipped_files"]))
        if actual != indexed:
            changed = sorted(set(actual) ^ set(indexed) or {path for path in actual if actual.get(path) != indexed.get(path)})
            detail = changed[0] if changed else "Python file set"
            raise StaleSnapshotError(f"snapshot is stale: Python source differs at {detail}; run codegraph-slicer sync ROOT --db DB")

    def _add_go_implicit_inherits(self) -> None:
        from .go_extractor import go_implicit_inherit_edges

        symbols = {
            row["symbol_id"]: row["kind"]
            for row in self.db.execute("SELECT symbol_id,kind FROM symbols")
        }
        file_by_sid = {
            row["symbol_id"]: row["file_path"]
            for row in self.db.execute("SELECT symbol_id,file_path FROM symbols")
        }
        interface_ids = {
            row["source_id"]
            for row in self.db.execute(
                "SELECT source_file,source_id FROM raw_edges WHERE kind='ABC_METHOD'"
            )
            if row["source_file"].endswith(".go")
        }
        if not interface_ids:
            return
        interface_bases: dict[str, list[str]] = defaultdict(list)
        for row in self.db.execute(
            "SELECT source_id,target_id FROM edges WHERE kind='INHERITS'"
        ):
            if row["source_id"] in interface_ids and row["target_id"] in interface_ids:
                interface_bases[row["source_id"]].append(row["target_id"])
        found = go_implicit_inherit_edges(
            symbols, file_by_sid, interface_ids, interface_bases
        )
        self.db.executemany(
            "INSERT OR IGNORE INTO edges VALUES(?,?,?,?,?)",
            [
                (file_by_sid[source], source, target, "INHERITS", 0)
                for source, target in found
            ],
        )

    def _metadata_value(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        return row[0] if row is not None else None

    def _reassign_collisions(self, deferred, held, taken_modules, extract, insert) -> None:
        """Insert each module collision group in path order, as a clean sync would.

        ``deferred`` holds re-extracted files whose natural module is owned by a file
        this sync left alone (a C# namespace or Java package module need not match
        the path stem that selects collision participants). That owner is a
        participant too: evict and re-extract it, so the first path keeps the
        natural module whatever order the files were indexed in.
        """
        modules = sorted({analysis.module for analysis in deferred})
        owners = [held.pop(module) for module in modules]
        for path in owners:
            self.db.execute("DELETE FROM files WHERE path=?", (path,))
        taken_modules.difference_update(modules)
        group = deferred + [extract(path) for path in owners]
        for analysis in sorted(group, key=lambda a: a.path):
            insert(analysis)

    def _rebind(
        self,
        source_root: str = "",
        root: str = "",
        go_modules: dict[str, str] | None = None,
        cargo_crates: dict[str, str] | None = None,
        project_dirs: frozenset[str] = frozenset(),
    ):
        symbols = {
            row["symbol_id"]: row["kind"]
            for row in self.db.execute("SELECT symbol_id,kind FROM symbols")
        }
        file_rows = self.db.execute("SELECT path,module FROM files").fetchall()
        modules = {row["module"] for row in file_rows}
        file_lang = {row["path"]: _lang_group(row["path"]) for row in file_rows}
        ts_modules = {row["module"] for row in file_rows if file_lang.get(row["path"]) == "ts"}
        lang_mod_map: dict[tuple[str, str], str] = {}
        for row in file_rows:
            raw_mod = _raw_stem_module(
                row["path"], source_root, root, go_modules, cargo_crates
            )
            if row["module"] != raw_mod:
                lang_mod_map[(_lang_group(row["path"]), raw_mod)] = row["module"]

        rewrite_cache: dict[tuple[str, str], str] = {}

        def _rewrite_lang_target(t: str, lg: str) -> str:
            if not lang_mod_map or t.startswith("?"):
                return t
            key = (t, lg)
            if key in rewrite_cache:
                return rewrite_cache[key]
            out = t
            if MODULE_END in t:
                mod_part, sep, rest = t.partition(MODULE_END)
                mapped = lang_mod_map.get((lg, mod_part))
                if mapped:
                    out = f"{mapped}{sep}{rest}"
            elif ":" in t:
                mod_part, sep, rest = t.partition(":")
                mapped = lang_mod_map.get((lg, mod_part))
                if mapped:
                    out = f"{mapped}{sep}{rest}"
            else:
                parts = t.split(".")
                for idx in range(len(parts), 0, -1):
                    prefix = ".".join(parts[:idx])
                    mapped = lang_mod_map.get((lg, prefix))
                    if mapped:
                        out = ".".join([mapped, *parts[idx:]])
                        break
            rewrite_cache[key] = out
            return out

        # Module-level import bindings: "pkg.Name" -> dotted import target.
        aliases = {
            row["source_id"]: _rewrite_lang_target(
                row["target_id"], file_lang.get(row["source_file"], "py")
            )
            for row in self.db.execute(
                "SELECT source_file,source_id,target_id FROM raw_edges WHERE kind='ALIAS'"
            )
        }
        wildcard_exports = defaultdict(list)
        module_exports: dict[str, set[str]] = {}
        for row in self.db.execute(
            "SELECT source_id,target_id FROM raw_edges WHERE kind='MODULE_EXPORTS'"
        ):
            module_exports[row["source_id"]] = (
                set(row["target_id"].split(",")) if row["target_id"] else set()
            )
        for row in self.db.execute(
            "SELECT source_file,source_id,target_id FROM raw_edges WHERE kind='WILDCARD_EXPORT'"
        ):
            wildcard_exports[row["source_id"]].append(
                _rewrite_lang_target(
                    row["target_id"], file_lang.get(row["source_file"], "py")
                )
            )
        pkg_members: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for key, val in aliases.items():
            if "." in key:
                parent, member = key.rsplit(".", 1)
                pkg_members[parent].append((member, val))
        if wildcard_exports:
            changed_wc = True
            while changed_wc:
                changed_wc = False
                for src_mod, tgt_mods in wildcard_exports.items():
                    for tgt_mod in tgt_mods:
                        for exported, val in list(pkg_members.get(tgt_mod, ())):
                            alias_key = f"{src_mod}.{exported}"
                            if alias_key not in aliases:
                                aliases[alias_key] = val
                                pkg_members[src_mod].append((exported, val))
                                if src_mod in module_exports:
                                    module_exports[src_mod].add(exported)
                                changed_wc = True
        wildcard_imports = defaultdict(list)
        for row in self.db.execute(
            "SELECT source_file,source_id,target_id FROM raw_edges WHERE kind='WILDCARD_IMPORT'"
        ):
            wildcard_imports[row["source_id"]].append(
                _rewrite_lang_target(
                    row["target_id"], file_lang.get(row["source_file"], "py")
                )
            )
        self._apply_global_usings(file_rows, file_lang, wildcard_imports, aliases, _rewrite_lang_target, project_dirs)
        class_members: dict[str, list[tuple[str, str]]] = defaultdict(list)
        if wildcard_imports:
            for sym_id in symbols:
                if "." in sym_id:
                    cls_prefix, member = sym_id.rsplit(".", 1)
                    class_members[cls_prefix].append((member, sym_id))
        for src_mod, tgt_pkgs in wildcard_imports.items():
            for tgt_pkg in tgt_pkgs:
                for member, val in pkg_members.get(tgt_pkg, ()):
                    alias_key = f"{src_mod}.{member}"
                    if alias_key not in aliases:
                        aliases[alias_key] = val
                        pkg_members[src_mod].append((member, val))
                class_sid = aliases.get(tgt_pkg)
                if class_sid and class_sid in symbols:
                    for member, sym_id in class_members.get(class_sid, ()):
                        alias_key = f"{src_mod}.{member}"
                        if alias_key not in aliases:
                            aliases[alias_key] = sym_id
                            pkg_members[src_mod].append((member, sym_id))

        def direct(target, module_parts=1):
            if target in symbols:
                return target
            if target.startswith("?"):
                return None
            if target in modules:
                return target + ":"
            parts = target.split(".")
            # An import's module path names a module, never a package attribute.
            for index in range(len(parts) - 1, max(module_parts, 1) - 1, -1):
                mod_name = ".".join(parts[:index])
                qual = ".".join(parts[index:])
                if mod_name in module_exports and qual.split(".", 1)[0] not in module_exports[mod_name]:
                    continue
                candidate = f"{mod_name}:{qual}"
                if candidate in symbols:
                    return candidate
            return None

        resolve_cache: dict[str, str | None] = {}

        def resolve(target):
            if target in resolve_cache:
                return resolve_cache[target]
            orig_target = target
            applied = set()  # an alias applied twice is a cycle, even if the target grows
            while True:
                # The import system resolves the module path; after it, follow the
                # attribute chain left to right, as Python does: the first prefix bound
                # in its module decides, and the final binding wins over a shadowed
                # definition.
                module_parts = len(target.partition(MODULE_END)[0].split(".")) if MODULE_END in target else 0
                target = plain_target(target)
                parts = target.split(".")
                for index in range(module_parts + 1, len(parts) + 1):
                    prefix = ".".join(parts[:index])
                    bound = aliases.get(prefix)
                    if bound is None or plain_target(bound) == prefix:  # `from . import sub`
                        continue
                    if prefix in applied:
                        resolve_cache[orig_target] = None
                        return None
                    applied.add(prefix)
                    target = ".".join([bound, *parts[index:]])
                    break
                else:
                    found = direct(target, module_parts)
                    if found is not None:
                        resolve_cache[orig_target] = found
                        return found
                    if module_parts >= 1 and len(parts) > module_parts and parts[module_parts].startswith("__cjs__"):
                        mod_prefix = ".".join(parts[:module_parts])
                        rest = [parts[module_parts][len("__cjs__") :], *parts[module_parts + 1 :]]
                        target = ".".join([mod_prefix, *rest])
                        continue
                    resolve_cache[orig_target] = None
                    return None

        _META_KINDS = (
            "ALIAS",
            "WILDCARD_EXPORT",
            "WILDCARD_IMPORT",
            "MODULE_EXPORTS",
            "RETURN_TYPE",
            "FIELD_TYPE",
            "PROTOCOL_METHOD",
            "METHOD_ARITY",
            "ABC_METHOD",
            "DEFERRED_CALL",
            "PARTIAL_TYPE",
            "GLOBAL_USING",
            "GLOBAL_ALIAS",
            "ATTRIBUTE_ALT",
            "EXTENSION_OF",
        )
        self.db.execute("DELETE FROM edges")
        self.db.execute("DELETE FROM diagnostics")
        field_type_facts = self._load_type_facts(
            file_lang, _rewrite_lang_target, resolve
        )[2]
        # C# `[X]` names XAttribute or X: its USES_TYPE rows are one reference.
        attr_alts = self._load_attribute_alternatives()
        alt_members: dict[tuple, dict[str, tuple]] = defaultdict(dict)
        unresolved_rows = []
        resolved_edge_rows: list[tuple[str, str, str, str, int]] = []
        for row in self.db.execute(
            f"SELECT * FROM raw_edges WHERE kind NOT IN ({','.join('?' for _ in _META_KINDS)}) "
            "ORDER BY source_file,source_id,target_id,kind,line",
            _META_KINDS,
        ).fetchall():
            raw_target = _rewrite_lang_target(
                row["target_id"], file_lang.get(row["source_file"], "py")
            )
            target = resolve(raw_target)
            alt_key = (row["source_file"], row["source_id"], row["line"], row["target_id"])
            if row["kind"] == "USES_TYPE" and alt_key in attr_alts:
                alt_members[(*alt_key[:3], attr_alts[alt_key])][row["target_id"]] = (row, raw_target, target)
                continue
            if target is None and row["kind"] == "READS":
                target = _resolve_read_target(
                    raw_target, resolve, field_type_facts, symbols
                )
            if target is None:
                unresolved_rows.append((row, raw_target))
            else:
                resolved_edge_rows.append(
                    (
                        row["source_file"],
                        row["source_id"],
                        target,
                        row["kind"],
                        row["line"],
                    )
                )
                resolved_edge_rows.extend(
                    _constructor_call_edges(
                        row["kind"],
                        row["source_file"],
                        row["source_id"],
                        target,
                        row["line"],
                        symbols,
                    )
                )
        _bind_attribute_alternatives(alt_members, resolved_edge_rows, unresolved_rows)
        if resolved_edge_rows:
            self.db.executemany(
                "INSERT OR IGNORE INTO edges VALUES(?,?,?,?,?)",
                resolved_edge_rows,
            )
        self._resolve_cross_file_calls(
            symbols, file_lang, _rewrite_lang_target, resolve, unresolved_rows,
            _CsNamespaceScope(wildcard_imports, aliases),
        )
        self._add_go_implicit_inherits()
        defines_rows = [
            (
                row["file_path"],
                _defining_symbol(row["module"], row["qualname"], symbols),
                row["symbol_id"],
                "DEFINES",
                0,
            )
            for row in self.db.execute(
                "SELECT symbol_id,file_path,module,qualname FROM symbols WHERE kind!='module'"
            ).fetchall()
        ]
        if defines_rows:
            self.db.executemany(
                "INSERT OR IGNORE INTO edges VALUES(?,?,?,?,?)",
                defines_rows,
            )

    def _load_type_facts(self, file_lang, rewrite_target, resolve):
        class_bases_list: dict[str, list[str]] = defaultdict(list)
        for r in self.db.execute(
            "SELECT source_id,target_id FROM edges WHERE kind='INHERITS' ORDER BY line"
        ):
            if r["target_id"] not in class_bases_list[r["source_id"]]:
                class_bases_list[r["source_id"]].append(r["target_id"])
        class_bases = {k: tuple(v) for k, v in class_bases_list.items()}

        return_types: dict[str, list[str]] = defaultdict(list)
        for r in self.db.execute(
            "SELECT source_file,source_id,target_id FROM raw_edges WHERE kind='RETURN_TYPE'"
        ):
            rt = resolve(rewrite_target(r["target_id"], file_lang.get(r["source_file"], "py")))
            if rt and rt not in return_types[r["source_id"]]:
                return_types[r["source_id"]].append(rt)

        field_types: dict[tuple[str, str], list[str]] = defaultdict(list)
        for r in self.db.execute(
            "SELECT source_file,source_id,target_id FROM raw_edges WHERE kind='FIELD_TYPE'"
        ):
            cls_sid, _, fname = r["source_id"].rpartition(".")
            ft = resolve(rewrite_target(r["target_id"], file_lang.get(r["source_file"], "py")))
            if cls_sid and fname and ft and ft not in field_types[(cls_sid, fname)]:
                field_types[(cls_sid, fname)].append(ft)
        return class_bases, return_types, field_types

    def _emit_resolved_call(
        self, src_file: str, src_id: str, tgt: str, line: int, edge_buf=None
    ):
        if edge_buf is not None:
            edge_buf.append((src_file, src_id, tgt, "CALLS", line))
            if self.is_test_file(src_file):
                edge_buf.append((src_file, src_id, tgt, "TESTS", line))
            return
        self.db.execute(
            "INSERT OR IGNORE INTO edges VALUES(?,?,?,?,?)",
            (src_file, src_id, tgt, "CALLS", line),
        )
        if self.is_test_file(src_file):
            self.db.execute(
                "INSERT OR IGNORE INTO edges VALUES(?,?,?,?,?)",
                (src_file, src_id, tgt, "TESTS", line),
            )

    def _emit_diagnostic(
        self, src_file: str, src_id: str, tgt: str, kind: str, line: int, diag_buf=None
    ):
        row = (
            src_file,
            src_id,
            tgt,
            kind,
            line,
            "external, dynamic, shadowed, or unobserved reference",
        )
        if diag_buf is not None:
            diag_buf.append(row)
            return
        self.db.execute("INSERT INTO diagnostics VALUES(?,?,?,?,?,?)", row)

    def _resolve_unresolved_call(
        self, row, raw_target: str, symbols, return_types, resolve, mro_method, edge_buf=None, extension_method=None
    ) -> bool:
        ref = UnresolvedCallRef.from_row(row)
        if ref.kind != "CALLS" or "." not in raw_target or raw_target.startswith("?"):
            return False
        prefix, _, mname = raw_target.rpartition(".")
        candidates = _receiver_classes(resolve(prefix), symbols, return_types)
        resolved = [mt for c in candidates if (mt := mro_method(c, mname))]
        if not resolved and extension_method is not None:
            # A member of the type hides an extension method of the same name.
            caller_module = ref.source_id.partition(":")[0]
            resolved = [mt for c in candidates for mt in extension_method(c, mname, caller_module)]
        for mt in resolved:
            self._emit_resolved_call(ref.source_file, ref.source_id, mt, ref.line, edge_buf)
        return bool(resolved)

    def _resolve_deferred_targets(
        self, parts: list[str], lg: str, class_bases, return_types, field_types, rewrite_target, resolve, mro_method
    ) -> list[str]:
        if parts[0] == "RET" and len(parts) >= 3:
            fn_sid = resolve(rewrite_target(parts[1], lg))
            return [mt for rt in return_types.get(fn_sid or "", ()) if (mt := mro_method(rt, parts[2]))]
        if parts[0] == "FLD" and len(parts) >= 4:
            cls_sid = resolve(rewrite_target(parts[1], lg))
            if not cls_sid:
                return []
            fname, mname = parts[2], parts[3]
            out = []
            for base in compute_c3_mro(cls_sid, class_bases):
                for ft_sid in field_types.get((base, fname), ()):
                    for cand_cls in return_types.get(ft_sid, [ft_sid]):
                        if mt := mro_method(cand_cls, mname):
                            out.append(mt)
            return out
        return []

    def _resolve_cross_file_calls(
        self, symbols, file_lang, rewrite_target, resolve, unresolved_rows, cs_scope
    ):
        class_bases, return_types, field_types = self._load_type_facts(
            file_lang, rewrite_target, resolve
        )

        lookup = _MemberLookup(
            symbols,
            class_bases,
            self._load_partial_siblings(symbols),
            self._load_extension_methods(symbols, file_lang, rewrite_target, resolve),
            cs_scope,
        )
        mro_method = lookup.mro_method

        edge_buf: list[tuple[str, str, str, str, int]] = []
        diag_buf: list[tuple[str, str, str, str, int, str]] = []
        self._resolve_unresolved_rows(unresolved_rows, symbols, return_types, resolve, lookup, edge_buf, diag_buf)

        for row in self.db.execute(
            "SELECT * FROM raw_edges WHERE kind='DEFERRED_CALL' ORDER BY source_file,source_id,line"
        ).fetchall():
            lg = file_lang.get(row["source_file"], "py")
            parts = row["target_id"].split("\t")
            targets = self._resolve_deferred_targets(
                parts, lg, class_bases, return_types, field_types, rewrite_target, resolve, mro_method
            )
            for mt in targets:
                self._emit_resolved_call(
                    row["source_file"], row["source_id"], mt, row["line"], edge_buf
                )
            if not targets and len(parts) >= 4 and parts[-1].startswith("?"):
                self._emit_diagnostic(
                    row["source_file"], row["source_id"], parts[-1], "CALLS", row["line"], diag_buf
                )

        if edge_buf:
            self.db.executemany("INSERT OR IGNORE INTO edges VALUES(?,?,?,?,?)", edge_buf)
        if diag_buf:
            self.db.executemany("INSERT INTO diagnostics VALUES(?,?,?,?,?,?)", diag_buf)

        self._fanout_subtype_calls(symbols, class_bases, mro_method)
        self._fanout_cs_receiver_overloads(symbols, file_lang)

    def _resolve_unresolved_rows(self, unresolved_rows, symbols, return_types, resolve, lookup, edge_buf, diag_buf):
        for row, raw_target in unresolved_rows:
            if not self._resolve_unresolved_call(
                row, raw_target, symbols, return_types, resolve, lookup.mro_method, edge_buf, lookup.extension_method
            ):
                self._emit_diagnostic(
                    row["source_file"],
                    row["source_id"],
                    plain_target(raw_target).replace(".__cjs__", "."),
                    row["kind"],
                    row["line"],
                    diag_buf,
                )

    def _load_partial_siblings(self, symbols) -> dict[str, tuple[str, ...]]:
        """C# partial types: each part is a file-specific class symbol; parts
        sharing a namespace-qualified name are one type for member lookup."""
        partial_groups: dict[str, list[str]] = defaultdict(list)
        for r in self.db.execute(
            "SELECT source_id,target_id FROM raw_edges WHERE kind='PARTIAL_TYPE' ORDER BY source_id"
        ):
            if r["source_id"] in symbols:
                partial_groups[r["target_id"]].append(r["source_id"])
        return {
            sid: tuple(p for p in parts if p != sid)
            for parts in partial_groups.values()
            if len(parts) > 1
            for sid in parts
        }

    def _load_extension_methods(self, symbols, file_lang, rewrite_target, resolve) -> dict[tuple[str, str], list[str]]:
        """C# extension methods: `static M(this T t)` is callable as `t.M()` on T
        and its subtypes. Keyed by (T, M)."""
        extensions: dict[tuple[str, str], list[str]] = defaultdict(list)
        for r in self.db.execute(
            "SELECT source_file,source_id,target_id FROM raw_edges WHERE kind='EXTENSION_OF' ORDER BY source_id"
        ):
            ext_type = resolve(rewrite_target(r["target_id"], file_lang.get(r["source_file"], "py")))
            if ext_type and r["source_id"] in symbols:
                ext_name = r["source_id"].rpartition(".")[2].partition("#")[0]
                extensions[(ext_type, ext_name)].append(r["source_id"])
        return extensions

    def _load_attribute_alternatives(self) -> dict[tuple[str, str, int, str], tuple[str, ...]]:
        """Each USES_TYPE row of a C# `[X]` reference, keyed by (file, source,
        line, target), mapped to its ordered alternatives (XAttribute, X)."""
        attr_alts: dict[tuple[str, str, int, str], tuple[str, ...]] = {}
        for row in self.db.execute(
            "SELECT source_file,source_id,target_id,line FROM raw_edges WHERE kind='ATTRIBUTE_ALT'"
        ):
            group = tuple(row["target_id"].split("\t"))
            for alt in group:
                attr_alts[(row["source_file"], row["source_id"], row["line"], alt)] = group
        return attr_alts

    def _load_global_usings(self, rewrite_target, project_dirs: frozenset[str]):
        """C# `global using` namespaces and aliases, keyed by the project (nearest
        .csproj directory, None outside every project) of the declaring file."""
        namespaces: dict[str | None, list[str]] = defaultdict(list)
        global_aliases: dict[str | None, dict[str, str]] = defaultdict(dict)
        for row in self.db.execute(
            "SELECT source_file,source_id,target_id,kind FROM raw_edges "
            "WHERE kind IN ('GLOBAL_USING','GLOBAL_ALIAS') ORDER BY target_id,source_file"
        ):
            project = _nearest_project(row["source_file"], project_dirs)
            target = rewrite_target(row["target_id"], "cs")
            if row["kind"] == "GLOBAL_ALIAS":
                global_aliases[project].setdefault(row["source_id"].rpartition(".")[2], target)
            elif target not in namespaces[project]:
                namespaces[project].append(target)
        return namespaces, global_aliases

    def _apply_global_usings(self, file_rows, file_lang, wildcard_imports, aliases, rewrite_target, project_dirs) -> None:
        """C# `global using` imports into every C# file of its project, or of the
        repository when no .csproj is known. An alias binds as a file's own
        using alias does; a type the file declares keeps its name."""
        namespaces, global_aliases = self._load_global_usings(rewrite_target, project_dirs)
        if not namespaces and not global_aliases:
            return
        for row in file_rows:
            if file_lang.get(row["path"]) != "cs":
                continue
            project = _nearest_project(row["path"], project_dirs)
            own = wildcard_imports[row["module"]]
            own.extend(g for g in namespaces.get(project, ()) if g not in own)
            for name, target in global_aliases.get(project, {}).items():
                aliases.setdefault(f"{row['module']}.{name}", target)

    def _fanout_cs_receiver_overloads(self, symbols, file_lang):
        # A C# call on another type's receiver names the method without an
        # overload suffix: that type's overload list lives in its own file. Link
        # the call to every overload, as subtype fan-out does. A call from inside
        # the declaring type was already narrowed by argument types; keep it.
        overload_siblings = _overload_siblings(symbols)
        if not overload_siblings:
            return
        rows: list[tuple[str, str, str, str, int]] = []
        for row in self.db.execute(
            "SELECT source_file,source_id,target_id,kind,line FROM edges WHERE kind IN ('CALLS','TESTS')"
        ).fetchall():
            siblings = overload_siblings.get(row["target_id"])
            if not siblings or file_lang.get(row["source_file"]) != "cs":
                continue
            owner = row["target_id"].rpartition(".")[0]
            src = row["source_id"]
            if src == owner or src.partition("#")[0].rpartition(".")[0] == owner:
                continue
            rows.extend((row["source_file"], src, s, row["kind"], row["line"]) for s in siblings)
        if rows:
            self.db.executemany("INSERT OR IGNORE INTO edges VALUES(?,?,?,?,?)", rows)

    def _read_protocol_and_abc_contracts(self, symbols):
        method_arities = {
            r["source_id"]: (int(p[0]), int(p[1]) if p[1] else None)
            for r in self.db.execute("SELECT source_id,target_id FROM raw_edges WHERE kind='METHOD_ARITY'")
            if len(p := r["target_id"].split("\t")) == 2
        }
        protocol_reqs: dict[str, dict[str, tuple[int, int | None]]] = defaultdict(dict)
        for r in self.db.execute("SELECT source_id,target_id FROM raw_edges WHERE kind='PROTOCOL_METHOD'"):
            p = r["target_id"].split("\t")
            protocol_reqs[r["source_id"]][p[0]] = (
                (int(p[1]), int(p[2]) if p[2] else None) if len(p) == 3 else (0, None)
            )
        abc_sids = {
            r["source_id"] for r in self.db.execute("SELECT source_id FROM raw_edges WHERE kind='ABC_METHOD'")
        } | {sid for sid, k in symbols.items() if k == "interface"}
        return method_arities, protocol_reqs, abc_sids

    def _load_subtype_impls(self, symbols, class_bases) -> dict[str, list[str]]:
        method_arities, protocol_reqs, abc_sids = self._read_protocol_and_abc_contracts(symbols)
        if not abc_sids and not protocol_reqs:
            return {}
        sym_lang = {
            r["symbol_id"]: _lang_group(r["file_path"])
            for r in self.db.execute("SELECT symbol_id,file_path FROM symbols WHERE kind IN ('class','interface')")
        }
        concrete = sorted(
            sid for sid, k in symbols.items() if k == "class" and sid not in abc_sids and sid not in protocol_reqs
        )
        mro_cache = {csid: set(compute_c3_mro(csid, class_bases)) for csid in concrete}
        by_base: dict[str, list[str]] = defaultdict(list)
        for c in concrete:
            for base in mro_cache[c]:
                if base != c:
                    by_base[base].append(c)
        impls_of = {
            isid: [c for c in by_base.get(isid, ()) if sym_lang.get(c) == sym_lang.get(isid, "py")]
            for isid in abc_sids
        }
        for psid, reqs in protocol_reqs.items():
            lg = sym_lang.get(psid, "py")
            impls_of[psid] = [
                c
                for c in concrete
                if sym_lang.get(c) == lg
                and (psid in mro_cache[c] or _satisfies_protocol(c, reqs, method_arities))
            ]
        return impls_of

    def _fanout_subtype_calls(self, symbols, class_bases, mro_method):
        impls_of = self._load_subtype_impls(symbols, class_bases)
        if not impls_of:
            return
        overload_siblings: dict[str, list[str]] = defaultdict(list)
        for sid in symbols:
            if "#" in sid:
                overload_siblings[sid.partition("#")[0]].append(sid)
        fanout_rows: list[tuple[str, str, str, str, int]] = []
        for row in self.db.execute(
            "SELECT source_file,source_id,target_id,line FROM edges WHERE kind='CALLS'"
        ).fetchall():
            cls_part, _, mname = row["target_id"].rpartition(".")
            resolved = [
                mt
                for csid in impls_of.get(cls_part, ())
                if (mt := mro_method(csid, mname)) is not None and mt != row["target_id"]
            ]
            if 1 <= len(resolved) <= 4:
                for mt in resolved:
                    for tgt in (mt, *overload_siblings.get(mt, ())):
                        fanout_rows.append(
                            (row["source_file"], row["source_id"], tgt, "CALLS", row["line"])
                        )
        if fanout_rows:
            self.db.executemany(
                "INSERT OR IGNORE INTO edges VALUES(?,?,?,?,?)",
                fanout_rows,
            )

    def rows(self, sql, args=()):
        return [dict(row) for row in self.db.execute(sql, args)]

    def _upstream_with_imports(self, symbol_id: str, import_cond: str) -> list[str]:
        sql = f"""
            WITH RECURSIVE upstream(node) AS (
                SELECT ?
                UNION SELECT e.source_id FROM edges e JOIN upstream u ON e.target_id=u.node
                    WHERE e.kind='TESTS'
                       OR (e.kind='IMPORTS' AND {import_cond})
                       OR (e.kind='CALLS' AND NOT (e.source_id LIKE '%:' AND u.node LIKE e.source_id || '%'))
                       OR (e.kind='DEFINES' AND e.source_id NOT LIKE '%:')
            ) SELECT node FROM upstream ORDER BY node
        """
        return [row["node"] for row in self.db.execute(sql, (symbol_id,))]

    def upstream(self, symbol_id):
        """Reverse static reachability, excluding module-level DEFINES and self-module entrypoint hub climbing."""
        return self._upstream_with_imports(symbol_id, "1=1")

    def test_upstream(self, symbol_id):
        """Reverse call/test reachability for test coverage, excluding import-only edges to non-module symbols."""
        return self._upstream_with_imports(symbol_id, "u.node LIKE '%:'")
