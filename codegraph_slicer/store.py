"""Transactional index, retaining raw references for rebinding across snapshots."""

from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
import contextlib
import glob
from dataclasses import dataclass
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
    NON_CALLBACK_EXTERNAL_BASES,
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
    is_fallback_config_or_native_path,
    is_supported_source_path,
    is_test_file,
    is_test_path,
    module_name,
    plain_target,
    valid_path,
)

DEFAULT_MAX_SUBTYPE_FANOUT = 16
_RAW_SOURCE_EXTS = tuple(ext.encode("ascii") for ext in SUPPORTED_EXTENSIONS)
_RAW_EXCLUDED_EXTS = (b".d.ts", b".min.js", b".bundle.js", b".min.mjs", b".min.cjs")
_BATCH_SIZE = 200
_PARALLEL_THRESHOLD = 64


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


def _extract_worker(task):
    path, raw, packages, source_root, path_aliases = task
    try:
        if path_aliases is not None:
            return path, extract_file(path, raw, packages, source_root, path_aliases), None
        return path, extract_file(path, raw, packages, source_root), None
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
    if path.endswith(TS_JS_EXTENSIONS):
        return "ts"
    return ""


def _raw_stem_module(path: str, source_root: str) -> str:
    if path.endswith(".py"):
        return module_name(path, source_root)
    if path.endswith(TS_JS_EXTENSIONS):
        from .ts_extractor import ts_module_name

        return ts_module_name(path, source_root)
    p = PurePosixPath(path).with_suffix("").as_posix()
    for pfx in ("src/main/java/", "src/test/java/", "src/", "app/", "java/"):
        if p.startswith(pfx):
            p = p[len(pfx) :]
            break
    return p.replace("/", ".")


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

    def _rewrite(ref: str) -> str:
        if ref == old_mod:
            return candidate
        for sep in (":", ".", MODULE_END):
            prefix = f"{old_mod}{sep}"
            if ref.startswith(prefix):
                return f"{candidate}{sep}{ref[len(prefix):]}"
        return ref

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
    new_edges = tuple(
        Edge(_rewrite(e.source), _rewrite(e.target), e.kind, e.line)
        for e in analysis.edges
    )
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
    base: Path, include_hidden: bool, found: set[Path]
) -> None:
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        dirnames[:] = [
            d
            for d in dirnames
            if d not in _SKIP_DIRS and (include_hidden or not d.startswith("."))
        ]
        for fname in filenames:
            if (include_hidden or not fname.startswith(".")) and is_supported_source_path(fname):
                found.add(Path(dirpath) / fname)


def _iter_workspace_files(
    root: Path, scopes: tuple[str, ...] = (), *, include_hidden: bool = False
) -> list[Path]:
    found: set[Path] = set()
    roots = [root / s for s in scopes] if scopes else [root]
    for base in roots:
        if base.is_file():
            if is_supported_source_path(base.name):
                found.add(base)
            continue
        if base.is_dir():
            _walk_workspace_dir(base, include_hidden, found)
    return sorted(found)


def _iter_fallback_workspace_files(
    root: Path, scopes: tuple[str, ...] = (), *, include_hidden: bool = False
) -> dict[str, str]:
    fallback: dict[str, str] = {}
    roots = [root / s for s in scopes] if scopes else [root]
    for base in roots:
        if base.is_file() and not base.is_symlink():
            rel = base.relative_to(root).as_posix()
            if is_fallback_config_or_native_path(rel):
                fallback[rel] = "sha256:" + hashlib.sha256(base.read_bytes()).hexdigest()
            continue
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            dirnames[:] = [
                d
                for d in dirnames
                if d not in _SKIP_DIRS and (include_hidden or not d.startswith("."))
            ]
            for fname in filenames:
                if not include_hidden and fname.startswith("."):
                    continue
                if not is_fallback_config_or_native_path(fname):
                    continue
                fpath = Path(dirpath) / fname
                if fpath.is_symlink():
                    continue
                rel_p = fpath.relative_to(root)
                if _should_skip_rel_path(rel_p.parts, include_hidden):
                    continue
                fallback[rel_p.as_posix()] = (
                    "sha256:" + hashlib.sha256(fpath.read_bytes()).hexdigest()
                )
    return fallback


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
    def __init__(
        self,
        path,
        *,
        readonly=False,
        max_subtype_fanout: int = DEFAULT_MAX_SUBTYPE_FANOUT,
    ):
        if (
            not isinstance(max_subtype_fanout, int)
            or isinstance(max_subtype_fanout, bool)
            or max_subtype_fanout < 1
        ):
            raise CodeGraphError("max_subtype_fanout must be a positive integer")
        self.max_subtype_fanout = max_subtype_fanout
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
        for path in _iter_workspace_files(root, scopes, include_hidden=include_hidden):
            rel = path.relative_to(root)
            if _should_skip_rel_path(rel.parts, include_hidden):
                continue
            if path.is_symlink() or any(
                parent.is_symlink()
                for parent in path.parents
                if parent != root and root in parent.parents
            ):
                raise CodeGraphError(f"symlink source refused: {rel.as_posix()}")
            name = valid_path(rel.as_posix())
            data = path.read_bytes()
            files[name] = ("sha256:" + hashlib.sha256(data).hexdigest(), path)
        tsconfig_bytes = _read_ts_or_js_config(root)
        fallback_files = _iter_fallback_workspace_files(
            root, scopes, include_hidden=include_hidden
        )
        return self._sync(
            files,
            loader=lambda p: p.read_bytes(),
            snapshot_root=str(root),
            snapshot_kind="workspace",
            tsconfig_bytes=tsconfig_bytes,
            include_hidden=include_hidden,
            skip_unparseable=skip_unparseable,
            scopes=scopes,
            fallback_files=fallback_files,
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
        files = {}
        fallback_files: dict[str, str] = {}
        tsconfig_oid = None
        jsconfig_oid = None
        for entry in git("ls-tree", "-r", "-z", rev).split(b"\0"):
            if not entry:
                continue
            meta, raw_path = entry.split(b"\t", 1)
            mode, typ, oid = meta.split()
            if typ == b"blob":
                raw_text = raw_path.decode("utf8", "ignore")
                if (
                    raw_text
                    and is_fallback_config_or_native_path(raw_text)
                    and not _should_skip_rel_path(PurePosixPath(raw_text).parts, include_hidden)
                    and _in_scopes(raw_text, scopes)
                ):
                    fallback_files[raw_text] = "git:" + oid.decode("ascii")
            if raw_path == b"tsconfig.json" and typ == b"blob":
                tsconfig_oid = oid.decode("ascii")
                continue
            if raw_path == b"jsconfig.json" and typ == b"blob":
                jsconfig_oid = oid.decode("ascii")
                continue
            if not raw_path.endswith(_RAW_SOURCE_EXTS) or raw_path.endswith(_RAW_EXCLUDED_EXTS):
                continue
            if typ != b"blob" or mode not in {b"100644", b"100755"}:
                raise CodeGraphError(f"non-regular Python source refused: {raw_path!r}")
            try:
                name = valid_path(raw_path.decode("utf8"))
            except UnicodeError as exc:
                raise CodeGraphError(f"non-UTF8 Python path: {raw_path!r}") from exc
            if _should_skip_rel_path(PurePosixPath(name).parts, include_hidden) or not _in_scopes(name, scopes):
                continue
            files[name] = ("git:" + oid.decode("ascii"), oid.decode("ascii"))
        cfg_oid = tsconfig_oid or jsconfig_oid
        tsconfig_bytes = git("cat-file", "blob", cfg_oid) if cfg_oid else b""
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
            fallback_files=fallback_files,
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
        fallback_files: dict[str, str] | None = None,
    ):
        started = monotonic()
        base_digest = hashlib.sha256()
        for source_name in (
            "ast_extractor.py",
            "treesitter_support.py",
            "java_extractor.py",
            "ts_extractor.py",
            "store.py",
        ):
            source_path = Path(__file__).with_name(source_name)
            if source_path.exists():
                base_digest.update(source_path.read_bytes())
                base_digest.update(b"\0")
        base_digest.update(
            f"{sys.version_info.major}.{sys.version_info.minor}\0fanout:{self.max_subtype_fanout}".encode()
        )
        for pkg_name in (
            "tree-sitter",
            "tree-sitter-java",
            "tree-sitter-typescript",
            "tree-sitter-javascript",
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
            skipped = {}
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
                    stem_groups[_raw_stem_module(p, source_root)].add(p)
                affected_stems = {
                    _raw_stem_module(p, source_root) for p in (changed_set | deleted)
                }
                for p, mod in old_modules.items():
                    raw_m = _raw_stem_module(p, source_root)
                    if mod != raw_m:
                        affected_stems.add(raw_m)
                        affected_stems.add(mod)
                for stem in affected_stems:
                    for p in stem_groups.get(stem, ()):
                        if p in files and p not in skipped:
                            changed_set.add(p)
            changed = sorted(changed_set)
            for path in sorted(deleted | set(changed)):
                self.db.execute("DELETE FROM files WHERE path=?", (path,))
            taken_modules = {
                row[0] for row in self.db.execute("SELECT module FROM files")
            }
            parsed_count = 0

            def _insert_analysis(raw_analysis: FileAnalysis) -> None:
                nonlocal parsed_count
                analysis = _dedupe_analysis_symbols(
                    _disambiguate_analysis(raw_analysis, taken_modules)
                )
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
                        for symbol in analysis.symbols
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
                            tasks.append((path, raw, packages, source_root, path_aliases))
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
                        raw_analysis = extract_file(
                            path,
                            raw,
                            packages,
                            source_root,
                            *( [path_aliases] if path_aliases else [] ),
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
            removed = deleted | (set(old) & set(skipped))
            for path in sorted(set(old) & set(skipped)):
                self.db.execute("DELETE FROM files WHERE path=?", (path,))
            if changed or removed:
                self._rebind(source_root=source_root)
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
                ("tsconfig_sha", tsconfig_sha),
                ("skipped_files", json.dumps(skipped, sort_keys=True)),
                ("scopes", json.dumps(list(scopes))),
                ("fallback_files", json.dumps(fallback_files or {}, sort_keys=True)),
            ):
                self.db.execute(
                    "INSERT INTO metadata(key,value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, value),
                )
            res = {
                "parsed_files": parsed_count,
                "cached_files": len(files) - parsed_count - len(skipped),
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
                "SELECT key,value FROM metadata WHERE key IN ('snapshot_root','snapshot_kind','snapshot_revision','include_hidden','tsconfig_sha','skipped_files','scopes')"
            )
        }
        root_text = metadata.get("snapshot_root")
        kind = metadata.get("snapshot_kind")
        include_hidden = metadata.get("include_hidden") == "1"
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
                for path in _iter_workspace_files(root, scopes, include_hidden=include_hidden):
                    rel = path.relative_to(root)
                    if _should_skip_rel_path(rel.parts, include_hidden):
                        continue
                    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents if parent != root and root in parent.parents):
                        raise StaleSnapshotError(f"snapshot is stale: symlink source refused: {rel.as_posix()}")
                    name = valid_path(rel.as_posix())
                    actual[name] = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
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
                for entry in git("ls-tree", "-r", "-z", head).split(b"\0"):
                    if not entry:
                        continue
                    meta, raw_path = entry.split(b"\t", 1)
                    mode, typ, oid = meta.split()
                    if not raw_path.endswith(_RAW_SOURCE_EXTS) or raw_path.endswith(_RAW_EXCLUDED_EXTS):
                        continue
                    if typ != b"blob" or mode not in {b"100644", b"100755"}:
                        raise StaleSnapshotError(f"snapshot source cannot be verified: non-regular Python source {raw_path!r}")
                    name = valid_path(raw_path.decode("utf8"))
                    if _should_skip_rel_path(PurePosixPath(name).parts, include_hidden) or not _in_scopes(name, scopes):
                        continue
                    actual[name] = "git:" + oid.decode("ascii")
                working = {}
                for path in _iter_workspace_files(root, scopes, include_hidden=True):
                    rel = path.relative_to(root)
                    if ".git" in rel.parts:
                        continue
                    if _should_skip_rel_path(rel.parts, include_hidden) and rel.as_posix() not in actual:
                        continue
                    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents if parent != root and root in parent.parents):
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

    def _rebind(self, source_root: str = ""):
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
            raw_mod = _raw_stem_module(row["path"], source_root)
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
            "PYTEST_FIXTURE",
            "PYTEST_FIXTURE_PARAM",
            "MODULE_SIDE_EFFECT",
            "PURE_BARREL_INIT",
            "INSTANTIATES",
            "CLASS_REF",
            "CLASS_DECORATED",
        )
        self.db.execute("DELETE FROM edges")
        self.db.execute("DELETE FROM diagnostics")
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
        if resolved_edge_rows:
            self.db.executemany(
                "INSERT OR IGNORE INTO edges VALUES(?,?,?,?,?)",
                resolved_edge_rows,
            )
        self._resolve_pytest_fixtures(aliases, resolve)
        self._resolve_cross_file_calls(
            symbols, file_lang, _rewrite_lang_target, resolve, unresolved_rows
        )
        defines_rows = [
            (
                row["file_path"],
                row["module"] + ":" + row["qualname"].rpartition(".")[0],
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
            if is_test_path(src_file):
                edge_buf.append((src_file, src_id, tgt, "TESTS", line))
            return
        self.db.execute(
            "INSERT OR IGNORE INTO edges VALUES(?,?,?,?,?)",
            (src_file, src_id, tgt, "CALLS", line),
        )
        if is_test_path(src_file):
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
        self, row, raw_target: str, symbols, return_types, resolve, mro_method, edge_buf=None
    ) -> bool:
        ref = UnresolvedCallRef.from_row(row)
        if ref.kind != "CALLS" or "." not in raw_target or raw_target.startswith("?"):
            return False
        prefix, _, mname = raw_target.rpartition(".")
        owner_sid = resolve(prefix)
        candidates = (
            [owner_sid]
            if owner_sid in symbols and symbols[owner_sid] in ("class", "interface")
            else return_types.get(owner_sid or "", [])
        )
        resolved = [mt for c in candidates if (mt := mro_method(c, mname))]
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
        self, symbols, file_lang, rewrite_target, resolve, unresolved_rows
    ):
        class_bases, return_types, field_types = self._load_type_facts(
            file_lang, rewrite_target, resolve
        )

        mro_memo: dict[str, tuple[str, ...]] = {}

        def mro_method(cls_sid: str, mname: str) -> str | None:
            mro = mro_memo.get(cls_sid)
            if mro is None:
                mro = compute_c3_mro(cls_sid, class_bases)
                mro_memo[cls_sid] = mro
            return next(
                (f"{b}.{mname}" for b in mro if f"{b}.{mname}" in symbols),
                None,
            )

        edge_buf: list[tuple[str, str, str, str, int]] = []
        diag_buf: list[tuple[str, str, str, str, int, str]] = []
        for row, raw_target in unresolved_rows:
            if not self._resolve_unresolved_call(
                row, raw_target, symbols, return_types, resolve, mro_method, edge_buf
            ):
                self._emit_diagnostic(
                    row["source_file"],
                    row["source_id"],
                    plain_target(raw_target).replace(".__cjs__", "."),
                    row["kind"],
                    row["line"],
                    diag_buf,
                )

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

        self._fanout_subtype_calls(
            symbols, class_bases, mro_method, file_lang, rewrite_target, resolve
        )

    def _resolve_pytest_fixtures(self, aliases: dict[str, str], resolve) -> None:
        fixture_rows = self.db.execute(
            "SELECT source_file,source_id,target_id FROM raw_edges "
            "WHERE kind='PYTEST_FIXTURE' ORDER BY source_file,line,source_id"
        ).fetchall()
        if not fixture_rows:
            return
        param_rows = self.db.execute(
            "SELECT source_file,source_id,target_id,line FROM raw_edges "
            "WHERE kind='PYTEST_FIXTURE_PARAM' ORDER BY source_file,source_id,line"
        ).fetchall()
        if not param_rows:
            return

        all_fixture_sids: dict[str, str] = {}
        file_fixtures: dict[tuple[str, str], str] = {}
        class_fixtures: dict[tuple[str, str], str] = {}
        mod_fixtures: dict[tuple[str, str], str] = {}
        conftest_fixtures: dict[str, dict[str, str]] = defaultdict(dict)

        for r in fixture_rows:
            sfile = r["source_file"]
            sid = r["source_id"]
            fname = r["target_id"]
            all_fixture_sids[sid] = fname
            mod_part, _, qual_part = sid.partition(":")
            if "." in qual_part:
                cls_sid = f"{mod_part}:{qual_part.rpartition('.')[0]}"
                class_fixtures[(cls_sid, fname)] = sid
            else:
                file_fixtures[(sfile, fname)] = sid
                mod_fixtures[(mod_part, fname)] = sid
                if sfile == "conftest.py" or sfile.endswith("/conftest.py"):
                    cdir = "" if sfile == "conftest.py" else sfile[: -len("/conftest.py")]
                    conftest_fixtures[cdir][fname] = sid

        imported_mods: dict[str, list[str]] = defaultdict(list)
        for r in self.db.execute(
            "SELECT source_file,target_id FROM edges WHERE kind='IMPORTS' AND target_id LIKE '%:'"
        ):
            tmod = r["target_id"][:-1]
            if tmod not in imported_mods[r["source_file"]]:
                imported_mods[r["source_file"]].append(tmod)

        fixture_edge_buf: list[tuple[str, str, str, str, int]] = []
        for r in param_rows:
            sfile = r["source_file"]
            sid = r["source_id"]
            pname = r["target_id"]
            line = r["line"]
            smod, _, squal = sid.partition(":")
            matched_sid: str | None = None

            if "." in squal:
                cls_sid = f"{smod}:{squal.rpartition('.')[0]}"
                cand = class_fixtures.get((cls_sid, pname))
                if cand and cand != sid:
                    matched_sid = cand

            if matched_sid is None:
                cand = file_fixtures.get((sfile, pname))
                if cand and cand != sid:
                    matched_sid = cand

            if matched_sid is None:
                alias_target = aliases.get(f"{smod}.{pname}")
                if alias_target:
                    resolved_sym = resolve(alias_target)
                    if resolved_sym in all_fixture_sids and resolved_sym != sid:
                        matched_sid = resolved_sym
                    elif resolved_sym and resolved_sym.endswith(":"):
                        cand = mod_fixtures.get((resolved_sym[:-1], pname))
                        if cand and cand != sid:
                            matched_sid = cand

            if matched_sid is None:
                for imp_mod in imported_mods.get(sfile, ()):
                    cand = mod_fixtures.get((imp_mod, pname))
                    if cand and cand != sid:
                        matched_sid = cand
                        break

            if matched_sid is None and conftest_fixtures:
                rel_dir = "" if "/" not in sfile else sfile.rsplit("/", 1)[0]
                anc_dirs: list[str] = []
                cur = rel_dir
                while cur:
                    anc_dirs.append(cur)
                    cur = "" if "/" not in cur else cur.rsplit("/", 1)[0]
                anc_dirs.append("")
                for cdir in anc_dirs:
                    cand = conftest_fixtures.get(cdir, {}).get(pname)
                    if cand and cand != sid:
                        matched_sid = cand
                        break

            if matched_sid is not None:
                self._emit_resolved_call(sfile, sid, matched_sid, line, fixture_edge_buf)

        if fixture_edge_buf:
            self.db.executemany(
                "INSERT OR IGNORE INTO edges VALUES(?,?,?,?,?)", fixture_edge_buf
            )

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

    def _fanout_subtype_calls(
        self,
        symbols,
        class_bases,
        mro_method,
        file_lang=None,
        rewrite_target=None,
        resolve=None,
        *,
        max_subtype_fanout: int | None = None,
    ):
        impls_of = self._load_subtype_impls(symbols, class_bases)
        if not impls_of:
            return
        cap = self.max_subtype_fanout if max_subtype_fanout is None else max_subtype_fanout
        sym_files = {
            r["symbol_id"]: r["file_path"]
            for r in self.db.execute(
                "SELECT symbol_id,file_path FROM symbols WHERE kind IN ('class','interface')"
            )
        }
        prod_live_classes: set[str] = set()
        test_live_classes: set[str] = set()
        if resolve is not None and rewrite_target is not None and file_lang is not None:
            for r in self.db.execute(
                "SELECT source_file,source_id,target_id,kind FROM raw_edges "
                "WHERE kind IN ('INSTANTIATES','CLASS_REF','CLASS_DECORATED')"
            ):
                rk = r["kind"]
                if rk == "CLASS_DECORATED":
                    inst_sid = r["source_id"]
                else:
                    lg = file_lang.get(r["source_file"], "py")
                    inst_sid = resolve(rewrite_target(r["target_id"], lg))
                if inst_sid in symbols and symbols[inst_sid] == "class":
                    if rk == "CLASS_REF":
                        src_id = r["source_id"]
                        if src_id == inst_sid or src_id.startswith(inst_sid + "."):
                            continue
                    if is_test_file(r["source_file"]):
                        test_live_classes.add(inst_sid)
                    else:
                        prod_live_classes.add(inst_sid)

        overload_siblings: dict[str, list[str]] = defaultdict(list)
        for sid in symbols:
            if "#" in sid:
                overload_siblings[sid.partition("#")[0]].append(sid)
        fanout_rows: list[tuple[str, str, str, str, int]] = []
        mega_diag_rows: list[tuple[str, str, str, str, int, str]] = []
        for row in self.db.execute(
            "SELECT source_file,source_id,target_id,line FROM edges WHERE kind='CALLS'"
        ).fetchall():
            cls_part, _, mname = row["target_id"].rpartition(".")
            raw_impls = impls_of.get(cls_part)
            if not raw_impls:
                continue
            if is_test_file(row["source_file"]):
                eligible_impls = list(raw_impls)
            else:
                non_test_impls = [
                    c
                    for c in raw_impls
                    if not (
                        (is_test_file(sym_files.get(c, "")) and c not in prod_live_classes)
                        or (c in test_live_classes and c not in prod_live_classes)
                    )
                ]
                prod_live = [c for c in non_test_impls if c in prod_live_classes]
                eligible_impls = prod_live if prod_live else non_test_impls
            resolved = sorted(
                dict.fromkeys(
                    mt
                    for csid in eligible_impls
                    if (mt := mro_method(csid, mname)) is not None and mt != row["target_id"]
                )
            )
            if not resolved:
                continue
            if len(resolved) > cap:
                count_str = str(len(resolved))
                mega_diag_rows.append(
                    (
                        row["source_file"],
                        row["source_id"],
                        row["target_id"],
                        "MEGAMORPHIC_CALL",
                        row["line"],
                        count_str,
                    )
                )
                for ov_mt in resolved[cap:]:
                    for ov_tgt in (ov_mt, *overload_siblings.get(ov_mt, ())):
                        mega_diag_rows.append(
                            (
                                row["source_file"],
                                row["source_id"],
                                ov_tgt,
                                "MEGAMORPHIC_SUBTYPE",
                                row["line"],
                                count_str,
                            )
                        )
                selected_targets = resolved[:cap]
            else:
                selected_targets = resolved
            for mt in selected_targets:
                for tgt in (mt, *overload_siblings.get(mt, ())):
                    fanout_rows.append(
                        (row["source_file"], row["source_id"], tgt, "CALLS", row["line"])
                    )
        if fanout_rows:
            self.db.executemany(
                "INSERT OR IGNORE INTO edges VALUES(?,?,?,?,?)",
                fanout_rows,
            )
        if mega_diag_rows:
            self.db.executemany(
                "INSERT INTO diagnostics VALUES(?,?,?,?,?,?)",
                mega_diag_rows,
            )

    def is_external_callback_reachable(self, symbol_id: str) -> bool:
        row = self.db.execute(
            "SELECT file_path,module,qualname,kind FROM symbols WHERE symbol_id=?",
            (symbol_id,),
        ).fetchone()
        if (
            row is None
            or row["kind"] != "method"
            or not row["file_path"].endswith(".py")
            or "." not in row["qualname"]
        ):
            return False
        cls_sid = f"{row['module']}:{row['qualname'].rpartition('.')[0]}"
        class_bases_list: dict[str, list[str]] = defaultdict(list)
        for r in self.db.execute(
            "SELECT source_id,target_id FROM edges WHERE kind='INHERITS' ORDER BY line"
        ):
            if r["target_id"] not in class_bases_list[r["source_id"]]:
                class_bases_list[r["source_id"]].append(r["target_id"])
        mro = compute_c3_mro(cls_sid, class_bases_list)
        for anc in mro:
            for dr in self.db.execute(
                "SELECT target FROM diagnostics WHERE source_id=? AND kind='INHERITS'",
                (anc,),
            ):
                leaf = dr["target"].rsplit(".", 1)[-1].rsplit(":", 1)[-1].lstrip("?")
                if leaf and leaf not in NON_CALLBACK_EXTERNAL_BASES:
                    return True
        return False

    def rows(self, sql, args=()):
        return [dict(row) for row in self.db.execute(sql, args)]

    def _upstream_with_imports(self, symbol_id: str, import_cond: str) -> list[str]:
        sql = f"""
            WITH RECURSIVE
            pure_barrels(node) AS (
                SELECT DISTINCT source_id FROM raw_edges WHERE kind='PURE_BARREL_INIT'
            ),
            all_edges(source_id, target_id, kind) AS (
                SELECT source_id, target_id, kind FROM edges
                UNION ALL
                SELECT source_id, target, 'CALLS' FROM diagnostics WHERE kind='MEGAMORPHIC_SUBTYPE'
            ),
            upstream(node) AS (
                SELECT ?
                UNION SELECT e.source_id FROM all_edges e JOIN upstream u ON e.target_id=u.node
                    WHERE e.kind='TESTS'
                       OR (
                           e.kind='IMPORTS'
                           AND ({import_cond})
                           AND NOT (u.node != ? AND u.node IN (SELECT node FROM pure_barrels))
                       )
                       OR (e.kind='CALLS' AND NOT (e.source_id LIKE '%:' AND u.node LIKE e.source_id || '%'))
                       OR (e.kind='DEFINES' AND e.source_id NOT LIKE '%:')
            ) SELECT node FROM upstream ORDER BY node
        """
        return [row["node"] for row in self.db.execute(sql, (symbol_id, symbol_id))]

    def upstream(self, symbol_id):
        """Reverse static reachability, excluding module-level DEFINES and self-module entrypoint hub climbing."""
        return self._upstream_with_imports(symbol_id, "1=1")

    def test_upstream(self, symbol_id):
        """Reverse call/test reachability for test coverage, excluding import-only edges to non-module symbols."""
        return self._upstream_with_imports(symbol_id, "u.node LIKE '%:'")
