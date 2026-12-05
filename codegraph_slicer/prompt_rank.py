"""Rank production files, and the best symbol in each, for a free-text task prompt.

`route_prompt` anchors on explicit paths, `path:symbol` pairs and identifiers. A long spec prompt that only names
an entrypoint gives it nothing to rank, so session-start preinjection came back empty. This ranker scores every
prod file against the whole prompt instead (BM25F over three fields: file name, directories, symbol names):

- prompt terms are word sub-tokens (snake/camel split, light stemming) with sublinear frequency weights, and only
  the `_MAX_QUERY_TERMS` most salient ones (weight x repo IDF) are kept, so a term the spec repeats outranks
  preamble words, and words the code never uses score zero; fenced ``` blocks (example payloads, configs) count
  at `_FENCE_WEIGHT`, and terms found in more than `_MAX_DF` of the files (the package name, `src`) are dropped;
- code-shaped prompt identifiers (`snake_case`, `camelCase`, `UPPER_CASE`) also match file text verbatim, which
  catches option names, attributes and constants that are not symbols themselves;
- files that never call into another prod file (constants, models, formatters) are damped: on the phase-2
  benchmark and on 60 real fix commits the edited files were more often the callers than the leaves; paths the
  router already de-emphasizes (legacy, examples, vendor) are damped the same way.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import re
import sqlite3

from .ast_extractor import is_test_path
from .router import STOPWORDS, _is_deemphasized_path
from .store import GraphStore

_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_DOTTED_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*")
_FENCE_RE = re.compile(r"```.*?(?:```|\Z)", re.S)
_SUBTOKEN_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+")
_CODE_SHAPED_RE = re.compile(
    r"^(?:[A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_]*[A-Za-z0-9]|[a-z]+[A-Z][A-Za-z0-9]*|[A-Z][a-z0-9]+[A-Z][A-Za-z0-9]*)$"
)
_STEM_SUFFIXES = (
    "ations", "ation", "ators", "ator", "ates", "ate", "ings", "ing", "ies", "ers", "ors", "er", "or", "es", "ed", "s", "e"
)
_ENGLISH_STOPWORDS = frozenset({
    "about", "above", "after", "again", "also", "any", "because", "been", "before", "being", "below", "between",
    "both", "but", "does", "doing", "done", "down", "during", "each", "either", "else", "even", "ever", "few",
    "had", "has", "having", "here", "how", "its", "just", "less", "may", "more", "most", "much", "only", "other",
    "our", "out", "over", "same", "should", "since", "some", "such", "than", "their", "them", "then", "there",
    "these", "they", "those", "through", "too", "under", "until", "upon", "very", "was", "were", "what", "when",
    "where", "which", "while", "who", "why", "will", "would", "you", "your", "yet", "one", "two", "now", "like",
    "make", "made", "need", "needs", "still", "instead", "already", "rather", "whether", "within",
})
_SYMBOL_KINDS = ("class", "function", "method")
# BM25F over (file name, directories, symbol names).
_FIELD_WEIGHTS = (3.0, 1.5, 1.0)
_FIELD_B = (0.0, 0.3, 0.75)
_K1 = 1.2
_MAX_QUERY_TERMS = 30
_MAX_EXACT_IDENTS = 12
_LEAF_FACTOR = 0.5
_DEEMPHASIZED_FACTOR = 0.5  # legacy/, examples/, vendor/ ... (the router's own de-emphasis list)
_MAX_DF = 0.5
_FENCE_WEIGHT = 0.25


@dataclass(frozen=True)
class RankedTarget:
    """A prod file scored against the prompt, with the symbol in it that best matches (None if it has none)."""

    file_path: str
    score: float
    symbol_id: str | None
    qualname: str | None


def stem(token: str) -> str:
    """Strip one common suffix, then truncate to 6 chars, so validator/validation/validate share a stem."""
    low = token.lower()
    for suf in _STEM_SUFFIXES:
        if low.endswith(suf) and len(low) - len(suf) >= 4:
            low = low[: -len(suf)]
            break
    return low[:6]


def _is_stopword(low: str) -> bool:
    return len(low) < 3 or low in STOPWORDS or low in _ENGLISH_STOPWORDS


def _stems(raw: str, memo: dict[str, tuple[str, ...]] | None = None) -> tuple[str, ...]:
    """Stemmed, stopword-free sub-tokens of `raw`; `memo` is a per-call cache (repo names repeat a lot)."""
    if memo is not None and raw in memo:
        return memo[raw]
    out = tuple(stem(t) for t in (m.lower() for m in _SUBTOKEN_RE.findall(raw)) if not _is_stopword(t))
    if memo is not None:
        memo[raw] = out
    return out


def _segments(prompt: str) -> list[tuple[str, float]]:
    """Prose at weight 1, fenced ``` blocks (example payloads, configs, logs) at `_FENCE_WEIGHT`."""
    out: list[tuple[str, float]] = []
    pos = 0
    for m in _FENCE_RE.finditer(prompt):
        out.extend(((prompt[pos : m.start()], 1.0), (m.group(0), _FENCE_WEIGHT)))
        pos = m.end()
    out.append((prompt[pos:], 1.0))
    return out


def _sublinear(tf: float) -> float:
    return 1.0 + math.log(tf) if tf >= 1.0 else tf


def prompt_term_weights(prompt: str) -> dict[str, float]:
    """Stemmed prompt terms -> sublinear frequency weight (1 + ln tf), fenced blocks counted at a discount."""
    tf: dict[str, float] = {}
    memo: dict[str, tuple[str, ...]] = {}
    for text, weight in _segments(prompt):
        for raw in _TOKEN_RE.findall(text):
            for term in _stems(raw, memo):
                tf[term] = tf.get(term, 0.0) + weight
    return {t: _sublinear(n) for t, n in tf.items()}


def code_shaped_identifiers(prompt: str) -> dict[str, float]:
    """Code-shaped prompt tokens (dotted tokens use their leaf) -> sublinear weight, most frequent first."""
    counts: dict[str, float] = {}
    for text, weight in _segments(prompt):
        for raw in _DOTTED_RE.findall(text):
            leaf = raw.rstrip(".").rsplit(".", 1)[-1]
            if len(leaf) >= 4 and _CODE_SHAPED_RE.match(leaf):
                counts[leaf] = counts.get(leaf, 0.0) + weight
    return {k: _sublinear(counts[k]) for k in sorted(counts, key=lambda k: -counts[k])}


def _idf(n_files: int, df: int) -> float:
    return math.log(1.0 + (n_files - df + 0.5) / (df + 0.5))


def _term_counts(tokens: tuple[str, ...], terms: dict[str, float]) -> dict[str, int]:
    out: dict[str, int] = {}
    for t in tokens:
        if t in terms:
            out[t] = out.get(t, 0) + 1
    return out


def rank_prompt_targets(store: GraphStore, prompt: str, limit: int = 12) -> list[RankedTarget]:
    """Score prod files (and their best symbol) against `prompt`, highest first; files scoring 0 are dropped."""
    db = store.db
    terms = prompt_term_weights(prompt)
    modules = {str(p): str(m) for p, m in db.execute("SELECT path, module FROM files") if not is_test_path(str(p))}
    if not terms or not modules:
        return []
    memo: dict[str, tuple[str, ...]] = {}

    # Field term counts per file (prompt terms only) and field lengths (all tokens), in field order.
    counts: dict[str, tuple[dict[str, int], dict[str, int], dict[str, int]]] = {}
    lens: dict[str, list[int]] = {}
    for path in modules:
        dirs, _, name = path.rpartition("/")
        name_toks, dir_toks = _stems(name.rsplit(".", 1)[0], memo), _stems(dirs, memo)
        counts[path] = (_term_counts(name_toks, terms), _term_counts(dir_toks, terms), {})
        lens[path] = [len(name_toks), len(dir_toks), 0]
    syms_by_file: dict[str, list[tuple[str, int]]] = {}
    # Covering-index scan (no symbol bodies are read).
    for fpath, qual, cx in db.execute(
        f"SELECT file_path, qualname, COALESCE(cx, 1) FROM symbols WHERE kind IN ({','.join('?' for _ in _SYMBOL_KINDS)})",
        _SYMBOL_KINDS,
    ):
        f_str, qual_s = str(fpath), str(qual)
        if f_str not in modules:
            continue
        leaf_toks = _stems(qual_s.rsplit(".", 1)[-1], memo)
        sym_counts = counts[f_str][2]
        for t in set(leaf_toks) & terms.keys():
            sym_counts[t] = sym_counts.get(t, 0) + 1
        lens[f_str][2] += len(leaf_toks)
        syms_by_file.setdefault(f_str, []).append((qual_s, int(cx or 1)))

    n_files = len(modules)
    avg_len = [max(1e-9, sum(v[i] for v in lens.values()) / n_files) for i in range(3)]
    df: dict[str, int] = {}
    for c in counts.values():
        for t in set(c[0]) | set(c[1]) | set(c[2]):
            df[t] = df.get(t, 0) + 1
    # A term in more than `_MAX_DF` of the files names the repo, not a target (`src`, the package name).
    common = {t for t, n in df.items() if n > _MAX_DF * n_files}
    salient = sorted(set(df) - common, key=lambda t: (-terms[t] * _idf(n_files, df[t]), t))[:_MAX_QUERY_TERMS]
    qw = {t: terms[t] * _idf(n_files, df[t]) for t in salient}
    exact_files, exact_leaf = _exact_identifier_hits(db, prompt, modules)
    callers = _cross_file_callers(db, modules)

    scored: list[tuple[float, str]] = []
    for path, c in counts.items():
        norm = [max(0.25, 1.0 - _FIELD_B[i] + _FIELD_B[i] * lens[path][i] / avg_len[i]) for i in range(3)]
        score = exact_files.get(path, 0.0)
        for t, w in qw.items():
            tfn = sum(_FIELD_WEIGHTS[i] * c[i].get(t, 0) / norm[i] for i in range(3))
            score += w * tfn / (_K1 + tfn)
        if score > 0:
            score *= 1.0 if path in callers else _LEAF_FACTOR
            score *= _DEEMPHASIZED_FACTOR if _is_deemphasized_path(path.lower()) else 1.0
            scored.append((round(score, 4), path))
    scored.sort(key=lambda sp: (-sp[0], sp[1]))

    out: list[RankedTarget] = []
    for score, path in scored[:limit]:
        best: tuple[float, int, str] | None = None
        for qual, cx in syms_by_file.get(path, ()):
            sym_terms = {t for part in qual.split(".") for t in _stems(part, memo)}
            s_score = sum(qw.get(t, 0.0) for t in sym_terms) + 2 * exact_leaf.get(qual.rsplit(".", 1)[-1], 0.0)
            if best is None or (s_score, cx) > best[:2]:
                best = (s_score, cx, qual)
        row = None if best is None else db.execute(
            "SELECT symbol_id FROM symbols WHERE file_path = ? AND qualname = ? LIMIT 1", (path, best[2])
        ).fetchone()
        out.append(RankedTarget(path, score, str(row[0]) if row else None, best[2] if row and best else None))
    return out


def _exact_identifier_hits(
    db: sqlite3.Connection, prompt: str, modules: dict[str, str]
) -> tuple[dict[str, float], dict[str, float]]:
    """Files whose text contains a code-shaped prompt identifier -> summed weight; identifier -> weight."""
    exact = list(code_shaped_identifiers(prompt).items())[:_MAX_EXACT_IDENTS]
    if not exact:
        return {}, {}
    bodies = [(str(f), str(b)) for f, b in db.execute("SELECT file_path, body FROM symbols WHERE kind = 'module'")]
    by_file: dict[str, float] = {}
    by_ident: dict[str, float] = {}
    for ident, weight in exact:
        hits = [f for f, body in bodies if f in modules and ident in body]
        if hits:
            by_ident[ident] = weight * _idf(len(modules), len(hits))
            for f in hits:
                by_file[f] = by_file.get(f, 0.0) + by_ident[ident]
    return by_file, by_ident


def _cross_file_callers(db: sqlite3.Connection, modules: dict[str, str]) -> set[str]:
    """Prod files with at least one CALLS edge into another prod module (edge ids are `module:qualname`)."""
    prod_modules = set(modules.values())
    out: set[str] = set()
    for src, target in db.execute("SELECT source_file, target_id FROM edges WHERE kind = 'CALLS'"):
        src_s = str(src)
        if src_s in out or src_s not in modules:
            continue
        target_mod = str(target).partition(":")[0]
        if target_mod != modules[src_s] and target_mod in prod_modules:
            out.add(src_s)
    return out
