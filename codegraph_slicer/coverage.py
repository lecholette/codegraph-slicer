"""Compact slice coverage metadata.

Every slice is a bounded answer. This module records what the bound cut off, so a
consuming model can decide whether to expand:

* ``depth`` -- downstream expansion covers the included functions' direct callees
  only; ``frontier`` names the callees just past that edge.
* ``unresolved`` -- call references the extractor could not bind, with up to
  three name-matched hints (hints are never added to the slice).
* ``overloads`` -- Java/C# overload siblings left out of the slice.
* ``anchor_fallbacks`` -- anchors that resolved to a module or a symbol far wider
  than the requested line.
* ``budget`` -- symbols cut to satisfy ``--max-tokens`` (``dropped``), fields whose
  reader lists were shortened to reader ids (``compacted``; slice the field for read sites),
  and types shown only as their declaration line (``condensed``; slice the type for its body).
* ``next`` -- ready-to-run anchors that would extend the slice.

The block is additive and budgeted: it is measured against the same
``--max-tokens`` budget as the slice and trimmed list-by-list, recording a
``more`` count for anything dropped.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace

MAX_COVERAGE_TOKENS = 600
MIN_COVERAGE_TOKENS = 24

FUNCTION_KINDS = {"function", "method", "async_function", "constructor"}

_FRONTIER_ENTRY_CAP = 8
_FRONTIER_CALLEE_CAP = 6
_UNRESOLVED_CAP = 6
_UNRESOLVED_PER_SOURCE_CAP = 4
_CANDIDATE_CAP = 3
_OVERLOAD_CAP = 4
_OVERLOAD_OTHER_CAP = 6
_FALLBACK_CAP = 3
_DROPPED_CAP = 6
_COMPACTED_CAP = 6
_CONDENSED_CAP = 6
_NEXT_CAP = 3
_WIDE_SYMBOL_LINES = 200

# Overloads are indexed as ``name``, ``name#2``, ``name#3`` (java_extractor); only a terminal
# numeric suffix marks one. JS private methods (``Box.#foo``) also contain ``#``.
_OVERLOAD_SUFFIX_RE = re.compile(r"#\d+$")
# Identifier names across Python, Java, JS/TS (``$`` is legal in JS and Java).
_CALL_NAME_RE = re.compile(r"^#?[A-Za-z_$][\w$]*$")


def overload_base(symbol_id: str) -> str:
    """Symbol id without the extractor's overload suffix (``W.value#7`` -> ``W.value``)."""
    return _OVERLOAD_SUFFIX_RE.sub("", symbol_id)


@dataclass(frozen=True)
class _Frontier:
    symbol: str
    callees: tuple[str, ...]


@dataclass(frozen=True)
class _Unresolved:
    source: str
    line: int
    call: str
    candidates: tuple[str, ...]


@dataclass(frozen=True)
class _Overloads:
    included: str
    others: tuple[str, ...]


@dataclass(frozen=True)
class _Fallback:
    anchor: str
    resolved: str
    reason: str


@dataclass(frozen=True)
class Coverage:
    """Immutable coverage record; the JSON payload is derived via ``to_dict``."""

    callee_levels: int = 1
    frontier: tuple[_Frontier, ...] = ()
    unresolved: tuple[_Unresolved, ...] = ()
    overloads: tuple[_Overloads, ...] = ()
    fallbacks: tuple[_Fallback, ...] = ()
    dropped: tuple[str, ...] = ()
    compacted: tuple[str, ...] = ()
    condensed: tuple[str, ...] = ()
    next_anchors: tuple[str, ...] = ()
    more: tuple[tuple[str, int], ...] = ()

    def is_empty(self) -> bool:
        """True when the slice reached everything the graph knows about (nothing to report)."""
        return not (
            self.frontier
            or self.unresolved
            or self.overloads
            or self.fallbacks
            or self.dropped
            or self.compacted
            or self.condensed
            or self.next_anchors
        )

    def to_dict(self) -> dict:
        depth: dict = {"callee_levels": self.callee_levels}
        if self.frontier:
            depth["frontier"] = [
                {"symbol": item.symbol, "unexpanded_callees": list(item.callees)}
                for item in self.frontier
            ]
        block: dict = {"depth": depth}
        if self.unresolved:
            block["unresolved"] = [
                {
                    "from": item.source,
                    "line": item.line,
                    "call": item.call,
                    "candidates": list(item.candidates),
                }
                for item in self.unresolved
            ]
        if self.overloads:
            block["overloads"] = [
                {"included": item.included, "others": list(item.others)}
                for item in self.overloads
            ]
        if self.fallbacks:
            block["anchor_fallbacks"] = [
                {"anchor": item.anchor, "resolved": item.resolved, "reason": item.reason}
                for item in self.fallbacks
            ]
        budget = {}
        if self.dropped:
            budget["dropped"] = list(self.dropped)
        if self.compacted:
            budget["compacted"] = list(self.compacted)
        if self.condensed:
            budget["condensed"] = list(self.condensed)
        if budget:
            block["budget"] = budget
        if self.next_anchors:
            block["next"] = list(self.next_anchors)
        if self.more:
            block["more"] = dict(self.more)
        return block

    @classmethod
    def from_dict(cls, block: dict) -> "Coverage":
        depth = block.get("depth") or {}
        return cls(
            callee_levels=int(depth.get("callee_levels", 1)),
            frontier=_frontier_from(depth.get("frontier")),
            unresolved=_unresolved_from(block.get("unresolved")),
            overloads=_overloads_from(block.get("overloads")),
            fallbacks=_fallbacks_from(block.get("anchor_fallbacks")),
            dropped=_dropped_from(block.get("budget")),
            compacted=tuple(str(s) for s in (block.get("budget") or {}).get("compacted") or ()),
            condensed=tuple(str(s) for s in (block.get("budget") or {}).get("condensed") or ()),
            next_anchors=tuple(str(s) for s in block.get("next") or ()),
            more=_more_from(block.get("more")),
        )


def _frontier_from(raw) -> tuple[_Frontier, ...]:
    return tuple(
        _Frontier(
            symbol=str(entry.get("symbol", "")),
            callees=tuple(str(c) for c in entry.get("unexpanded_callees") or ()),
        )
        for entry in raw or ()
    )


def _unresolved_from(raw) -> tuple[_Unresolved, ...]:
    return tuple(
        _Unresolved(
            source=str(entry.get("from", "")),
            line=int(entry.get("line", 0)),
            call=str(entry.get("call", "")),
            candidates=tuple(str(c) for c in entry.get("candidates") or ()),
        )
        for entry in raw or ()
    )


def _overloads_from(raw) -> tuple[_Overloads, ...]:
    return tuple(
        _Overloads(
            included=str(entry.get("included", "")),
            others=tuple(str(o) for o in entry.get("others") or ()),
        )
        for entry in raw or ()
    )


def _fallbacks_from(raw) -> tuple[_Fallback, ...]:
    return tuple(
        _Fallback(
            anchor=str(entry.get("anchor", "")),
            resolved=str(entry.get("resolved", "")),
            reason=str(entry.get("reason", "")),
        )
        for entry in raw or ()
    )


def _dropped_from(budget) -> tuple[str, ...]:
    return tuple(str(s) for s in (budget or {}).get("dropped") or ())


def _more_from(raw) -> tuple[tuple[str, int], ...]:
    return tuple(sorted((str(k), int(v)) for k, v in (raw or {}).items()))


def _tokens(text: str) -> int:
    return len(text) // 4 + 1


def _chunks(values, size=400):
    values = list(values)
    for i in range(0, len(values), size):
        yield values[i : i + size]


def _rows_by_id(store, ids) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for chunk in _chunks(ids):
        if not chunk:
            continue
        placeholders = ",".join("?" * len(chunk))
        for row in store.rows(
            f"SELECT symbol_id,file_path,module,qualname,kind,start_line,end_line "
            f"FROM symbols WHERE symbol_id IN ({placeholders})",
            tuple(chunk),
        ):
            out[row["symbol_id"]] = row
    return out


def _call_targets(store, ids) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for chunk in _chunks(ids):
        if not chunk:
            continue
        placeholders = ",".join("?" * len(chunk))
        for row in store.rows(
            f"SELECT source_id,target_id FROM edges WHERE kind='CALLS' "
            f"AND source_id IN ({placeholders})",
            tuple(chunk),
        ):
            out.setdefault(row["source_id"], set()).add(row["target_id"])
    return out


def _same_module_prefix(left: str, right: str) -> bool:
    if not left or not right:
        return left == right
    return left == right or left.startswith(right + ".") or right.startswith(left + ".")


def _call_leaf(call_text: str) -> str:
    """Final name segment of an unresolved call target, or "" if it is not a plain name."""
    leaf = call_text.lstrip("?").rsplit(".", 1)[-1]
    return leaf if _CALL_NAME_RE.match(leaf) else ""


def _candidates_by_leaf(store, leaves: set[str], emitted: set[str]) -> dict[str, list[dict]]:
    """One pass over ``symbols`` for every leaf name: qualname == leaf or ends with ``.leaf``."""
    out: dict[str, list[dict]] = {}
    leaves = {leaf for leaf in leaves if leaf}
    if not leaves:
        return out
    ordered = sorted(leaves)
    clauses = " OR ".join(["qualname IN (" + ",".join("?" * len(ordered)) + ")"]
                          + ["qualname GLOB ?"] * len(ordered))
    params = (*ordered, *(f"*.{_glob_escape(leaf)}" for leaf in ordered))
    for row in store.rows(
        f"SELECT symbol_id,file_path,module,qualname,kind FROM symbols "
        f"WHERE kind != 'module' AND ({clauses})",
        params,
    ):
        if row["symbol_id"] in emitted:
            continue
        leaf = row["qualname"].rsplit(".", 1)[-1]
        if leaf in leaves:
            out.setdefault(leaf, []).append(row)
    return out


def _glob_escape(text: str) -> str:
    return re.sub(r"([*?\[])", r"[\1]", text)


def _rank_candidates(rows: list[dict], source_row: dict) -> tuple[str, ...]:
    ranked = sorted(
        rows,
        key=lambda row: (
            0 if row["file_path"] == source_row.get("file_path") else 1,
            0 if _same_module_prefix(row["module"], source_row.get("module", "")) else 1,
            len(row["qualname"]),
            row["symbol_id"],
        ),
    )
    return tuple(row["symbol_id"] for row in ranked[:_CANDIDATE_CAP])


def _unresolved_entries(
    store, sources: dict[str, dict], emitted: set[str]
) -> tuple[tuple[_Unresolved, ...], int]:
    """Unresolved CALLS from the anchors, plus how many were left out by the caps."""
    if not sources:
        return (), 0
    diagnostics: dict[str, list[dict]] = {}
    for chunk in _chunks(sources):
        placeholders = ",".join("?" * len(chunk))
        for row in store.rows(
            f"SELECT source_id,target,kind,line FROM diagnostics "
            f"WHERE kind='CALLS' AND source_id IN ({placeholders})",
            tuple(chunk),
        ):
            diagnostics.setdefault(row["source_id"], []).append(row)
    kept: list[tuple[str, dict]] = []
    total = 0
    for sid in sorted(diagnostics):
        seen: set[tuple[str, int]] = set()
        per_source = 0
        for row in sorted(diagnostics[sid], key=lambda r: (r["line"], r["target"])):
            key = (row["target"], int(row["line"]))
            if key in seen:
                continue
            seen.add(key)
            total += 1
            if per_source < _UNRESOLVED_PER_SOURCE_CAP and len(kept) < _UNRESOLVED_CAP:
                kept.append((sid, row))
                per_source += 1
    by_leaf = _candidates_by_leaf(store, {_call_leaf(row["target"]) for _, row in kept}, emitted)
    entries = tuple(
        _Unresolved(
            source=sid,
            line=int(row["line"]),
            call=row["target"].lstrip("?"),
            candidates=_rank_candidates(by_leaf.get(_call_leaf(row["target"]), []), sources[sid]),
        )
        for sid, row in kept
    )
    return entries, total - len(entries)


def _overload_entries(
    store, included: dict[str, dict], emitted: set[str]
) -> tuple[tuple[_Overloads, ...], int]:
    """Overload siblings (``name``, ``name#2``, ...) of included symbols that the slice left out."""
    modules = {row["module"] for row in included.values() if row.get("module")}
    if not modules:
        return (), 0
    siblings: dict[str, set[str]] = {}
    for chunk in _chunks(modules):
        placeholders = ",".join("?" * len(chunk))
        for row in store.rows(
            f"SELECT symbol_id FROM symbols WHERE module IN ({placeholders}) "
            f"AND symbol_id GLOB '*#[0-9]*'",
            tuple(chunk),
        ):
            base = overload_base(row["symbol_id"])
            if base != row["symbol_id"]:
                siblings.setdefault(base, set()).add(row["symbol_id"])
    # The first overload carries no ``#N`` suffix; it is a sibling too when indexed.
    for base in _rows_by_id(store, siblings):
        siblings[base].add(base)
    groups: list[_Overloads] = []
    omitted = 0
    seen_bases: set[str] = set()
    for sid in sorted(included):
        base = overload_base(sid)
        if base in seen_bases:
            continue
        others = sorted(siblings.get(base, set()) - emitted - {sid})
        if not others:
            continue
        seen_bases.add(base)
        if len(groups) >= _OVERLOAD_CAP:
            omitted += len(others)
            continue
        groups.append(_Overloads(included=sid, others=tuple(others[:_OVERLOAD_OTHER_CAP])))
        omitted += max(0, len(others) - _OVERLOAD_OTHER_CAP)
    return tuple(groups), omitted


def _anchor_fallbacks(anchor_rows: dict[str, dict]) -> tuple[tuple[_Fallback, ...], int]:
    entries: list[_Fallback] = []
    for raw, row in anchor_rows.items():
        # Only ``path:line`` anchors can fall back; a symbol id or bare path names
        # exactly what the caller asked for.
        _, sep, tail = raw.rpartition(":")
        if not (sep and tail.isdigit()):
            continue
        reason = ""
        if row.get("kind") == "module":
            reason = "module"
        else:
            span = int(row["end_line"]) - int(row["start_line"]) + 1
            if span > _WIDE_SYMBOL_LINES:
                reason = f"wide ({span} lines)"
        if reason:
            entries.append(_Fallback(anchor=raw, resolved=row["symbol_id"], reason=reason))
    return tuple(entries[:_FALLBACK_CAP]), max(0, len(entries) - _FALLBACK_CAP)


def build_coverage(
    store,
    *,
    anchor_rows: dict[str, dict],
    chosen: dict[str, dict],
    sections: dict,
    callers: dict | None = None,
    callees: dict | None = None,
    types: dict | None = None,
    budget: int = MAX_COVERAGE_TOKENS,
    callee_levels: int = 1,
) -> dict | None:
    """Build a coverage block that fits ``budget`` estimated tokens."""
    coverage = collect_coverage(
        store,
        anchor_rows=anchor_rows,
        chosen=chosen,
        sections=sections,
        callers=callers,
        callees=callees,
        types=types,
        callee_levels=callee_levels,
    )
    return fit_coverage(coverage, budget)


def fit_coverage(coverage: Coverage, budget: int) -> dict | None:
    """Trim ``coverage`` to ``budget`` estimated tokens; None if even the minimum won't fit."""
    budget = min(MAX_COVERAGE_TOKENS, max(0, int(budget)))
    if budget < MIN_COVERAGE_TOKENS:
        return None
    fitted = _fit(coverage, budget)
    return fitted.to_dict() if fitted is not None else None


def _ancestors(symbol_id: str) -> list[str]:
    """Enclosing symbol ids, innermost first: ``m:A.B.f`` -> ``m:A.B``, ``m:A``, ``m:``."""
    module, sep, qualname = symbol_id.partition(":")
    if not sep:
        return []
    parts = qualname.split(".")
    return [f"{module}:{'.'.join(parts[:i])}" for i in range(len(parts) - 1, 0, -1)] + [f"{module}:"]


def _bodies(store, ids) -> dict[str, str]:
    out: dict[str, str] = {}
    for chunk in _chunks(ids):
        if not chunk:
            continue
        placeholders = ",".join("?" * len(chunk))
        for row in store.rows(
            f"SELECT symbol_id,body FROM symbols WHERE symbol_id IN ({placeholders})",
            tuple(chunk),
        ):
            out[row["symbol_id"]] = row["body"]
    return out


def _covered_members(store, ids, entry_text: dict[str, str]) -> set[str]:
    """Symbols whose full body is already visible inside an emitted ancestor entry.

    A class emitted in full renders its methods' bodies; a summary does not. Checked by
    content, so summaries and signature stubs never count as coverage.
    """
    nested = {sid for sid in ids if any(anc in entry_text for anc in _ancestors(sid))}
    covered: set[str] = set()
    for sid, body in _bodies(store, nested).items():
        text = body.strip()
        if text and any(text in entry_text.get(anc, "") for anc in _ancestors(sid)):
            covered.add(sid)
    return covered


def collect_coverage(
    store,
    *,
    anchor_rows: dict[str, dict],
    chosen: dict[str, dict],
    sections: dict,
    callers: dict | None = None,
    callees: dict | None = None,
    types: dict | None = None,
    call_seeds: set[str] | None = None,
    callee_levels: int = 1,
    compacted_readers: list[str] | None = None,
    condensed_types: list[str] | None = None,
) -> Coverage:
    """Gather the untrimmed coverage record for a finished slice (all DB reads happen here).

    ``call_seeds`` are the symbols whose calls the slicer expanded for each anchor (the
    anchor itself, plus a class anchor's member methods). Defaults to the anchors.
    ``compacted_readers`` are field ids whose ``field_readers`` entry was cut to reader ids.
    ``condensed_types`` are type ids shown only as their declaration line.
    """
    entry_text: dict[str, str] = {}
    for items in (sections or {}).values():
        for entry in items or []:
            if entry.get("symbol"):
                entry_text[entry["symbol"]] = entry_text.get(entry["symbol"], "") + (entry.get("text") or "")
    emitted = set(entry_text)
    seeds = set(call_seeds) if call_seeds is not None else set(chosen)
    rows = {}
    for source in (types or {}, callers or {}, callees or {}, chosen):
        rows.update(source)
    # Frontier sources: emitted functions, the anchors' call seeds, and (below) members
    # whose bodies are visible inside an emitted class or module entry.
    sources = {
        sid for sid, row in rows.items() if sid in emitted and row.get("kind") in FUNCTION_KINDS
    } | seeds
    covered: set[str] = set(emitted) | set(chosen)
    call_targets: dict[str, set[str]] = {}
    pending = set(sources)
    while pending:
        found = _call_targets(store, pending)
        call_targets.update({sid: found.get(sid, set()) for sid in pending})
        targets = {t for ts in found.values() for t in ts} - covered
        newly = _covered_members(store, targets, entry_text)
        covered |= newly
        pending = newly - sources
        sources |= newly
    target_rows = _rows_by_id(
        store,
        {target for targets in call_targets.values() for target in targets} - covered,
    )
    anchor_reach: dict[str, int] = {}
    for anchor_id in seeds:
        anchor_reach[anchor_id] = anchor_reach.get(anchor_id, 0) + 1
        for target in call_targets.get(anchor_id, ()):
            anchor_reach[target] = anchor_reach.get(target, 0) + 1

    frontier: list[_Frontier] = []
    frontier_omitted = 0
    for sid in sorted(sources):
        # Same eligibility as downstream expansion: any indexed CALLS target (functions,
        # methods, and classes via constructor calls) that the slice does not show.
        targets = sorted(
            target
            for target in call_targets.get(sid, ())
            if target != sid
            and target not in covered
            and target in target_rows
            and target_rows[target].get("kind") != "module"
        )
        if targets:
            frontier.append(_Frontier(symbol=sid, callees=tuple(targets[:_FRONTIER_CALLEE_CAP])))
            frontier_omitted += max(0, len(targets) - _FRONTIER_CALLEE_CAP)
    frontier.sort(
        key=lambda item: (
            -anchor_reach.get(item.symbol, 0),
            -len(item.callees),
            item.symbol,
        )
    )
    frontier_omitted += sum(len(item.callees) for item in frontier[_FRONTIER_ENTRY_CAP:])
    frontier = frontier[:_FRONTIER_ENTRY_CAP]

    seed_rows = _rows_by_id(store, seeds)
    unresolved, unresolved_omitted = _unresolved_entries(store, seed_rows, covered)
    included = {sid: row for sid, row in rows.items() if sid in emitted and row.get("kind") in FUNCTION_KINDS}
    overloads, overloads_omitted = _overload_entries(store, included, covered)
    fallbacks, fallbacks_omitted = _anchor_fallbacks(anchor_rows)

    all_dropped = sorted(
        {
            sid
            for candidate in (callers or {}, callees or {}, types or {})
            for sid in candidate
            if sid not in covered
        }
    )
    dropped = tuple(all_dropped[:_DROPPED_CAP])

    next_anchors: list[str] = []
    for entry in frontier:
        for target in entry.callees:
            if target not in next_anchors:
                next_anchors.append(target)
    for entry in unresolved:
        for candidate in entry.candidates:
            if candidate not in next_anchors:
                next_anchors.append(candidate)
    next_all = [sid for sid in next_anchors if sid not in covered]

    more = {
        "frontier": frontier_omitted,
        "unresolved": unresolved_omitted,
        "overloads": overloads_omitted,
        "anchor_fallbacks": fallbacks_omitted,
        "dropped": len(all_dropped) - len(dropped),
        "compacted": max(0, len(compacted_readers or ()) - _COMPACTED_CAP),
        "condensed": max(0, len(condensed_types or ()) - _CONDENSED_CAP),
        "next": max(0, len(next_all) - _NEXT_CAP),
    }
    return Coverage(
        callee_levels=int(callee_levels),
        frontier=tuple(frontier),
        unresolved=unresolved,
        overloads=overloads,
        fallbacks=fallbacks,
        dropped=dropped,
        compacted=tuple(sorted(compacted_readers or ())[:_COMPACTED_CAP]),
        condensed=tuple(sorted(condensed_types or ())[:_CONDENSED_CAP]),
        next_anchors=tuple(next_all[:_NEXT_CAP]),
        more=tuple(sorted((key, count) for key, count in more.items() if count)),
    )


def _inc(more: tuple[tuple[str, int], ...], key: str, n: int = 1) -> tuple[tuple[str, int], ...]:
    counts = dict(more)
    counts[key] = counts.get(key, 0) + n
    return tuple(sorted(counts.items()))


def _trim_step(coverage: Coverage) -> Coverage | None:
    """Return a smaller record, or None when nothing optional is left.

    Trims the least decision-relevant list first: ``dropped`` (also in ``omitted`` /
    ``retrieve_details``), then overload siblings, unresolved calls, frontier callees,
    the short ``next`` and ``anchor_fallbacks`` lists, then ``condensed`` type ids (their
    signatures are in the slice), and last ``compacted`` field ids (a few ids that say a
    reader list is lossy). ``more`` counts are in list units: frontier callees, unresolved
    calls, overload siblings, fallbacks, dropped symbols, condensed types, compacted fields,
    next anchors.
    """
    if coverage.dropped:
        return replace(
            coverage,
            dropped=coverage.dropped[:-1],
            more=_inc(coverage.more, "dropped"),
        )
    if coverage.overloads:
        return replace(
            coverage,
            overloads=coverage.overloads[:-1],
            more=_inc(coverage.more, "overloads", len(coverage.overloads[-1].others)),
        )
    if coverage.unresolved:
        return replace(
            coverage,
            unresolved=coverage.unresolved[:-1],
            more=_inc(coverage.more, "unresolved"),
        )
    if coverage.frontier:
        last = coverage.frontier[-1]
        if len(last.callees) > 1:
            smaller = _Frontier(symbol=last.symbol, callees=last.callees[:-1])
            frontier = coverage.frontier[:-1] + (smaller,)
        else:
            frontier = coverage.frontier[:-1]
        return replace(coverage, frontier=frontier, more=_inc(coverage.more, "frontier"))
    if coverage.next_anchors:
        return replace(
            coverage,
            next_anchors=coverage.next_anchors[:-1],
            more=_inc(coverage.more, "next"),
        )
    if coverage.fallbacks:
        return replace(
            coverage,
            fallbacks=coverage.fallbacks[:-1],
            more=_inc(coverage.more, "anchor_fallbacks"),
        )
    if coverage.condensed:
        return replace(
            coverage,
            condensed=coverage.condensed[:-1],
            more=_inc(coverage.more, "condensed"),
        )
    if coverage.compacted:
        return replace(
            coverage,
            compacted=coverage.compacted[:-1],
            more=_inc(coverage.more, "compacted"),
        )
    return None


def _fit(coverage: Coverage, budget: int) -> Coverage | None:
    while _estimate(coverage) > budget:
        smaller = _trim_step(coverage)
        if smaller is None:
            break
        coverage = smaller
    return coverage if _estimate(coverage) <= budget else None


def _estimate(coverage: Coverage) -> int:
    serialized = json.dumps(coverage.to_dict(), ensure_ascii=False, separators=(",", ":"))
    return max(
        _tokens(serialized),
        _tokens(_render_markdown(coverage)),
        _tokens("\n".join(_render_xml(coverage))),
    )


def estimate_coverage_tokens(block: dict) -> int:
    return _estimate(Coverage.from_dict(block))


def coverage_markdown(block: dict) -> str:
    return _render_markdown(Coverage.from_dict(block))


def coverage_xml_lines(block: dict, attr=None) -> list[str]:
    """XML lines for ``block``; ``attr`` quotes attribute values (the CLI passes its XML-1.0 sanitizer)."""
    return _render_xml(Coverage.from_dict(block), attr)


def _render_markdown(coverage: Coverage) -> str:
    lines = ["## Coverage"]
    levels = coverage.callee_levels
    lines.append(
        f"- Downstream depth: direct callees of included symbols only "
        f"({levels} level{'s' if levels != 1 else ''}); frontier callees are not included."
    )
    if coverage.frontier:
        lines.append("- Frontier (included symbol -> unexpanded callees):")
        for entry in coverage.frontier:
            callees = ", ".join(f"`{callee}`" for callee in entry.callees)
            lines.append(f"  - `{entry.symbol}`: {callees}")
    if coverage.unresolved:
        lines.append("- Unresolved calls (hints only; not added to the slice):")
        for entry in coverage.unresolved:
            hint = ", ".join(f"`{c}`" for c in entry.candidates)
            suffix = f" -> {hint}" if hint else ""
            lines.append(f"  - `{entry.source}` line {entry.line}: `{entry.call}`{suffix}")
    if coverage.overloads:
        lines.append("- Overloads not included:")
        for entry in coverage.overloads:
            others = ", ".join(f"`{other}`" for other in entry.others)
            lines.append(f"  - `{entry.included}`: {others}")
    if coverage.fallbacks:
        lines.append("- Anchor fallbacks:")
        for entry in coverage.fallbacks:
            lines.append(
                f"  - `{entry.anchor}` resolved to `{entry.resolved}` ({entry.reason})"
            )
    if coverage.dropped:
        lines.append(
            "- Dropped by --max-tokens: " + ", ".join(f"`{sid}`" for sid in coverage.dropped)
        )
    if coverage.compacted:
        lines.append(
            "- Field readers shortened to reader ids (slice the field for read sites): "
            + ", ".join(f"`{sid}`" for sid in coverage.compacted)
        )
    if coverage.condensed:
        lines.append(
            "- Types shown as signatures only (slice the type for its body): "
            + ", ".join(f"`{sid}`" for sid in coverage.condensed)
        )
    if coverage.next_anchors:
        lines.append(
            "- Next anchors: " + ", ".join(f"`{sid}`" for sid in coverage.next_anchors)
        )
    if coverage.more:
        lines.append(
            "- Not shown: " + ", ".join(f"{key} +{count}" for key, count in coverage.more)
        )
    return "\n".join(lines)


_XML10_ILLEGAL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff\ufffe\uffff]")


def _quote_attr(value) -> str:
    """Fallback attribute quoting; drops characters XML 1.0 forbids (as cli._xml_attr does)."""
    text = (
        _XML10_ILLEGAL_RE.sub("", str(value))
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )
    return f'"{text}"'


def _render_xml(coverage: Coverage, attr=None) -> list[str]:
    _xml_attr = attr or _quote_attr
    lines = [
        f'  <coverage mode="slice" callee_levels="{coverage.callee_levels}">'
    ]
    if coverage.frontier:
        lines.append("    <depth>")
        for entry in coverage.frontier:
            callees = " ".join(entry.callees)
            lines.append(
                f"      <frontier symbol={_xml_attr(entry.symbol)} "
                f"unexpanded_callees={_xml_attr(callees)} />"
            )
        lines.append("    </depth>")
    for entry in coverage.unresolved:
        lines.append(
            f"    <unresolved from={_xml_attr(entry.source)} "
            f"line={_xml_attr(entry.line)} call={_xml_attr(entry.call)}>"
        )
        for candidate in entry.candidates:
            lines.append(f"      <candidate symbol={_xml_attr(candidate)} />")
        lines.append("    </unresolved>")
    for entry in coverage.overloads:
        lines.append(
            f"    <overloads included={_xml_attr(entry.included)} "
            f"others={_xml_attr(' '.join(entry.others))} />"
        )
    for entry in coverage.fallbacks:
        lines.append(
            f"    <anchor_fallback anchor={_xml_attr(entry.anchor)} "
            f"resolved={_xml_attr(entry.resolved)} reason={_xml_attr(entry.reason)} />"
        )
    if coverage.dropped or coverage.compacted or coverage.condensed:
        attrs = [
            f"{key}={_xml_attr(' '.join(values))}"
            for key, values in (
                ("dropped", coverage.dropped),
                ("compacted", coverage.compacted),
                ("condensed", coverage.condensed),
            )
            if values
        ]
        lines.append(f"    <budget {' '.join(attrs)} />")
    if coverage.next_anchors:
        lines.append("    <next>")
        for sid in coverage.next_anchors:
            lines.append(f"      <anchor symbol={_xml_attr(sid)} />")
        lines.append("    </next>")
    if coverage.more:
        attrs = " ".join(f"{key}_more={_xml_attr(count)}" for key, count in coverage.more)
        lines.append(f"    <more {attrs} />")
    lines.append("  </coverage>")
    return lines
