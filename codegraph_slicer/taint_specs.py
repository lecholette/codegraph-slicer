"""Language-neutral taint source, sink, and sanitizer specifications.

The default Python specification is a plain Python dictionary so it ships
with the package without relying on package-data configuration. A user
supplied JSON file with the same shape extends (or, by ``id``, overrides)
these entries. JSON is deserialized exactly once, at the boundary, into the
typed frozen dataclasses below; the rest of the package never sees a raw
spec dictionary.
"""

import json
from dataclasses import dataclass

from .ast_extractor import CodeGraphError


class TaintSpecError(CodeGraphError):
    """Raised for a malformed taint specification."""


# Pattern semantics: a pattern is matched against a dotted call/attribute
# chain. ``*`` matches one dot-free segment. Dotted patterns may match any
# dotted suffix of a chain (so ``request.args`` matches ``flask.request.args``);
# a bare pattern such as ``eval`` matches an exact dotted segment.
DEFAULT_PYTHON_SPEC = {
    "language": "python",
    "sources": [
        {"id": "flask.request.args", "patterns": ["request.args"]},
        {"id": "flask.request.form", "patterns": ["request.form"]},
        {"id": "flask.request.values", "patterns": ["request.values"]},
        {"id": "flask.request.json", "patterns": ["request.json", "request.get_json"]},
        {"id": "flask.request.cookies", "patterns": ["request.cookies"]},
        {"id": "flask.request.headers", "patterns": ["request.headers"]},
        {"id": "flask.request.files", "patterns": ["request.files"]},
        {"id": "django.request.GET", "patterns": ["request.GET"]},
        {"id": "django.request.POST", "patterns": ["request.POST"]},
        {"id": "django.request.body", "patterns": ["request.body"]},
        {"id": "starlette.request.json", "patterns": ["request.json"]},
        {"id": "builtins.input", "patterns": ["input"]},
        {"id": "sys.argv", "patterns": ["sys.argv"]},
        {"id": "os.environ", "patterns": ["os.environ"]},
    ],
    "sinks": [
        {
            "id": "subprocess.shell",
            "patterns": ["subprocess.*", "asyncio.create_subprocess_shell"],
            "cwe": "CWE-78",
            "all_args": True,
            "require_kwarg_truthy": "shell",
        },
        {
            "id": "os.system",
            "patterns": ["os.system", "os.popen"],
            "cwe": "CWE-78",
            "all_args": True,
        },
        {
            "id": "sql.execute",
            # DB-API cursors, connections, and sessions all expose these
            # methods, so match the method name regardless of receiver.
            "patterns": ["execute", "executemany", "raw"],
            "match": "method",
            "cwe": "CWE-89",
            "arg_index": 0,
            "require_nonconstant_arg": 0,
            "parametrized_safe": True,
        },
        {
            "id": "dynamic-code",
            "patterns": ["eval", "exec", "compile"],
            "cwe": "CWE-95",
            "arg_index": 0,
            "arg_name": "source",
        },
        {
            "id": "path.open",
            "patterns": ["open", "io.open", "send_file"],
            "cwe": "CWE-22",
            "arg_index": 0,
            "arg_name": "file",
        },
        {
            "id": "path.join",
            "patterns": ["os.path.join", "pathlib.Path", "Path"],
            "cwe": "CWE-22",
            "all_args": True,
        },
        {
            "id": "pickle.loads",
            "patterns": ["pickle.loads", "pickle.load", "marshal.loads"],
            "cwe": "CWE-502",
            "arg_index": 0,
        },
        {
            "id": "yaml.load",
            "patterns": ["yaml.load"],
            "cwe": "CWE-502",
            "arg_index": 0,
            "arg_name": "stream",
            "require_safe_loader": True,
        },
        {
            "id": "outbound-request",
            "patterns": ["requests.*", "httpx.*", "urllib.request.urlopen"],
            "cwe": "CWE-918",
            "all_args": True,
        },
        {
            "id": "template-injection",
            "patterns": [
                "render_template_string", "Markup", "markupsafe.Markup",
                "flask.Markup",
            ],
            "cwe": "CWE-79",
            "all_args": True,
        },
    ],
    "sanitizers": [
        {"id": "shlex.quote", "patterns": ["shlex.quote"]},
        {"id": "int", "patterns": ["int"]},
        {"id": "float", "patterns": ["float"]},
        {"id": "uuid.UUID", "patterns": ["uuid.UUID"]},
        {"id": "os.path.basename", "patterns": ["os.path.basename"]},
        {"id": "secure_filename", "patterns": ["werkzeug.utils.secure_filename", "secure_filename"]},
        {"id": "html.escape", "patterns": ["html.escape"]},
        {"id": "markupsafe.escape", "patterns": ["markupsafe.escape", "flask.escape"]},
        {"id": "bleach.clean", "patterns": ["bleach.clean"]},
    ],
}

# TypeScript and JavaScript share one specification: both are parsed with the
# same tree-sitter grammars, and the analyzer is receiver-agnostic where the
# language makes precise resolution impossible.
DEFAULT_TYPESCRIPT_SPEC = {
    "language": "typescript",
    "sources": [
        {"id": "express.req.query", "patterns": [
            "req.query", "request.query", "ctx.request.query",
        ]},
        {"id": "express.req.body", "patterns": [
            "req.body", "request.body", "ctx.request.body",
        ]},
        {"id": "express.req.params", "patterns": [
            "req.params", "request.params", "ctx.request.params",
        ]},
        {"id": "express.req.headers", "patterns": [
            "req.headers", "request.headers", "ctx.request.headers",
        ]},
        {"id": "express.req.cookies", "patterns": [
            "req.cookies", "request.cookies", "ctx.request.cookies",
        ]},
        {"id": "node.process.argv", "patterns": ["process.argv"]},
        {"id": "next.request.searchParams", "patterns": [
            "request.nextUrl.searchParams", "req.nextUrl.searchParams",
            "searchParams",
        ]},
        {"id": "next.request.json", "patterns": ["request.json", "req.json"]},
        {"id": "browser.location", "patterns": [
            "location.search", "location.hash",
            "window.location.search", "window.location.hash",
        ]},
        {"id": "browser.document.cookie", "patterns": ["document.cookie"]},
    ],
    "sinks": [
        {
            "id": "child_process.exec",
            "patterns": ["exec", "execSync"],
            "cwe": "CWE-78",
            "arg_index": 0,
        },
        {
            "id": "child_process.spawn",
            "patterns": ["spawn", "spawnSync", "execFile", "execFileSync"],
            "cwe": "CWE-78",
            "arg_index": 0,
            "require_object_property_truthy": "shell",
        },
        {
            "id": "dynamic-code",
            "patterns": ["eval", "Function", "vm.runInNewContext",
                         "vm.runInThisContext"],
            "cwe": "CWE-95",
            "arg_index": 0,
        },
        {
            "id": "timer-string-code",
            "patterns": ["setTimeout", "setInterval"],
            "cwe": "CWE-95",
            "arg_index": 0,
            "require_nonconstant_arg": 0,
        },
        {
            "id": "sql.execute",
            "patterns": ["query", "execute", "raw", "$queryRawUnsafe",
                         "$executeRawUnsafe"],
            "match": "method",
            "cwe": "CWE-89",
            "arg_index": 0,
        },
        {
            "id": "path.fs",
            "patterns": ["readFile", "readFileSync", "createReadStream",
                         "writeFile", "writeFileSync", "appendFile",
                         "appendFileSync", "sendFile"],
            "match": "method",
            "cwe": "CWE-22",
            "arg_index": 0,
        },
        {
            "id": "outbound-request",
            "patterns": ["fetch", "got", "axios.get", "axios.post",
                         "axios.put", "axios.delete", "axios.request",
                         "http.get", "http.request", "https.get",
                         "https.request"],
            "cwe": "CWE-918",
            "arg_index": 0,
        },
        {
            "id": "response-write",
            "patterns": ["send", "write", "document.write"],
            "match": "method",
            "cwe": "CWE-79",
            "arg_index": 0,
        },
        {
            "id": "dom-html-property",
            "patterns": ["innerHTML", "outerHTML", "dangerouslySetInnerHTML"],
            "match": "property",
            "cwe": "CWE-79",
            "all_args": True,
        },
        {
            "id": "deserialize",
            "patterns": ["unserialize", "yaml.load"],
            "cwe": "CWE-502",
            "arg_index": 0,
        },
    ],
    "sanitizers": [
        {"id": "parseInt", "patterns": ["parseInt"]},
        {"id": "parseFloat", "patterns": ["parseFloat"]},
        {"id": "Number", "patterns": ["Number"]},
        {"id": "encodeURIComponent", "patterns": ["encodeURIComponent"]},
        {"id": "path.basename", "patterns": ["path.basename", "basename"]},
        {"id": "escape-html", "patterns": ["escape"]},
        {"id": "validator.escape", "patterns": ["validator.escape"]},
        {"id": "shell-quote", "patterns": ["quote"]},
        {"id": "DOMPurify", "patterns": ["DOMPurify.sanitize"]},
    ],
}

_SPEC_KEYS = ("sources", "sinks", "sanitizers")


@dataclass(frozen=True)
class SpecEntry:
    """One typed source, sink, or sanitizer entry.

    ``cwe`` is required for sinks; the JSON boundary rejects sink entries
    without one. Source and sanitizer entries leave the sink-only fields at
    their defaults.
    """

    id: str
    patterns: tuple[str, ...]
    cwe: str | None = None
    arg_index: int | None = None
    arg_name: str | None = None
    # ``name`` matches a full dotted call chain (module functions); ``method``
    # matches the final attribute name regardless of receiver; ``property``
    # matches an assignment target or object-literal key (TypeScript/JS DOM
    # sinks such as ``innerHTML``).
    match: str = "name"
    all_args: bool = False
    require_kwarg_truthy: str | None = None
    require_object_property_truthy: str | None = None
    require_nonconstant_arg: int | None = None
    require_safe_loader: bool = False
    parametrized_safe: bool = False


@dataclass(frozen=True)
class TaintSpec:
    language: str
    sources: tuple[SpecEntry, ...]
    sinks: tuple[SpecEntry, ...]
    sanitizers: tuple[SpecEntry, ...]


def _match_mode(value, entry_id):
    """Validate a sink ``match`` mode, defaulting to dotted-name matching."""
    if value is None:
        return "name"
    if value not in ("name", "method", "property"):
        raise TaintSpecError(
            f"taint spec 'match' for {entry_id!r} must be "
            "'name', 'method', or 'property'"
        )
    return value


def _arg_alias(value, entry_id):
    """Validate an optional sink keyword-argument alias."""
    if value is not None and not isinstance(value, str):
        raise TaintSpecError(
            f"taint spec 'arg_name' for {entry_id!r} must be a string"
        )
    return value


def _spec_from_mapping(mapping):
    """The single JSON boundary in this module: raw mapping in, TaintSpec out."""
    if not isinstance(mapping, dict):
        raise TaintSpecError("taint spec must be a JSON object")
    language = mapping.get("language", "python")
    if not isinstance(language, str) or not language:
        raise TaintSpecError("taint spec 'language' must be a non-empty string")
    buckets = {key: [] for key in _SPEC_KEYS}
    for key in _SPEC_KEYS:
        entries = mapping.get(key, [])
        if not isinstance(entries, list):
            raise TaintSpecError(f"taint spec {key!r} must be a list")
        for entry in entries:
            if not isinstance(entry, dict):
                raise TaintSpecError(f"taint spec {key} entries must be objects")
            entry_id = entry.get("id")
            if not isinstance(entry_id, str) or not entry_id:
                raise TaintSpecError(f"taint spec {key} entries need a non-empty 'id'")
            patterns = entry.get("patterns")
            if not isinstance(patterns, list) or not all(
                isinstance(pattern, str) and pattern for pattern in patterns
            ):
                raise TaintSpecError(
                    f"taint spec patterns for {entry_id!r} must be non-empty strings"
                )
            cwe = entry.get("cwe")
            if key == "sinks" and (not isinstance(cwe, str) or not cwe):
                raise TaintSpecError(f"taint sink {entry_id!r} needs a non-empty 'cwe'")
            buckets[key].append(SpecEntry(
                id=entry_id,
                patterns=tuple(patterns),
                cwe=cwe if isinstance(cwe, str) else None,
                arg_index=entry.get("arg_index"),
                arg_name=_arg_alias(entry.get("arg_name"), entry_id),
                match=_match_mode(entry.get("match", "name"), entry_id),
                all_args=bool(entry.get("all_args", False)),
                require_kwarg_truthy=entry.get("require_kwarg_truthy"),
                require_object_property_truthy=_arg_alias(
                    entry.get("require_object_property_truthy"), entry_id,
                ),
                require_nonconstant_arg=entry.get("require_nonconstant_arg"),
                require_safe_loader=bool(entry.get("require_safe_loader", False)),
                parametrized_safe=bool(entry.get("parametrized_safe", False)),
            ))
    return TaintSpec(
        language=language,
        sources=tuple(buckets["sources"]),
        sinks=tuple(buckets["sinks"]),
        sanitizers=tuple(buckets["sanitizers"]),
    )


def _merge_entries(base, additions):
    replacement = {entry.id: entry for entry in additions}
    known = {entry.id for entry in base}
    kept = tuple(replacement.get(entry.id, entry) for entry in base)
    appended = tuple(entry for entry in additions if entry.id not in known)
    return kept + appended


def merge_spec(base, custom):
    """Extend typed ``base`` with typed ``custom``; same-id entries are replaced."""
    if custom is None:
        return base
    return TaintSpec(
        language=custom.language or base.language,
        sources=_merge_entries(base.sources, custom.sources),
        sinks=_merge_entries(base.sinks, custom.sinks),
        sanitizers=_merge_entries(base.sanitizers, custom.sanitizers),
    )


_DEFAULT_SPECS = {
    "python": DEFAULT_PYTHON_SPEC,
    "typescript": DEFAULT_TYPESCRIPT_SPEC,
    "javascript": {**DEFAULT_TYPESCRIPT_SPEC, "language": "javascript"},
}


def default_spec(language="python"):
    """The built-in spec for ``language``, or an empty spec when unknown."""
    mapping = _DEFAULT_SPECS.get(language)
    if mapping is None:
        return TaintSpec(language=language, sources=(), sinks=(), sanitizers=())
    return _spec_from_mapping(mapping)


def spec_language_names():
    """Languages with a built-in default specification."""
    return tuple(_DEFAULT_SPECS)


def load_spec(path):
    """Load ``path`` and merge it over the built-in spec for its ``language``."""
    if path is None:
        return default_spec("python")
    try:
        with open(path, encoding="utf-8") as handle:
            custom = json.load(handle)
    except OSError as error:
        raise TaintSpecError(f"cannot read taint spec {path}: {error}") from error
    except json.JSONDecodeError as error:
        raise TaintSpecError(f"invalid taint spec JSON in {path}: {error}") from error
    typed = _spec_from_mapping(custom)
    return merge_spec(default_spec(typed.language), typed)
