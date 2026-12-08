"""Standalone commands; query commands open existing databases read-only."""

import argparse
import json
import os
import re
import shlex
import sys
import sqlite3
import stat
from collections import Counter
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
import xml.sax.saxutils as _saxutils

from codegraph_slicer import __version__
from .ast_extractor import CodeGraphError, CodeGraphParseError, is_test_path
from .coverage import coverage_markdown, coverage_xml_lines
from .delta import compute_delta, project_delta_v2, summarize_delta
from .flow import FlowBudgetExceeded, FlowQueryError, UnsupportedFlowError, compact_flow_result
from .flow_query import query_flow
from .pagerank import build_repo_map, build_repo_outline
from .slicer import (
    AnchorNotFoundError,
    RequiredAnchorOverflow,
    build_slice_outline,
    query_call_impact,
    rendered_tokens,
    serialized_tokens,
    slice_context,
    tokens_for_length,
)
from .store import GraphStore, StaleSnapshotError, sync_atomically
from .taint import query_taint, render_taint_markdown

_DEPENDENCIES = (("DATA_DEP", "data ←"), ("CONTROL_DEP", "control ←"))
_ENDPOINTS = ("entry", "exit")


_XML_ILLEGAL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff\ufffe\uffff]")


def _clean_xml10(raw: str) -> str:
    return _XML_ILLEGAL_RE.sub("", raw)


def _xml_text(raw: str) -> str:
    return _saxutils.escape(_clean_xml10(raw))


def _hybrid_text(value: object) -> str:
    return _xml_text(" ".join(str(value).splitlines()))


def _fence_lang(path: str) -> str:
    if path.endswith(".cs"):
        return "csharp"
    if path.endswith(".tsx"):
        return "tsx"
    if path.endswith(".jsx"):
        return "jsx"
    return _file_language(path, default="python")


def _map_markdown_item(item):
    fence = "`" * max(
        3,
        1 + max((len(run) for run in re.findall(r"`+", item["text"])), default=0),
    )
    lang = _fence_lang(item.get("path", ""))
    return f"### {item['symbol']}\n\n{fence}{lang}\n{item['text']}\n{fence}"


class _MapMarkdownEstimator:
    """Additive exact character accounting for the CLI map Markdown shape."""

    def item_cost(self, item):
        return len(_map_markdown_item(item))

    def __call__(self, payload):
        return rendered_tokens(_markdown(payload))

    def estimate_map(self, item_cost, item_count, omitted, top_file_omitted=None):
        fixed = ["Estimated context tokens: 0"]
        if omitted:
            fixed.extend(
                [f"Omitted **files** records: {omitted}", "rerun with --max-tokens N"]
            )
        if top_file_omitted is not None:
            fixed.append(
                f"Top ranked file omitted: {top_file_omitted['path']} "
                f"(first item estimate: {top_file_omitted['max_tokens']} tokens)"
            )
        fixed.append("## repository_map")
        size = sum(map(len, fixed)) + 2 * (len(fixed) - 1)
        size += item_cost + 2 * item_count
        tokens = 0
        while True:
            estimate = tokens_for_length(size - len("0") + len(str(tokens)) + 1)
            if estimate == tokens:
                return estimate
            tokens = estimate


class _OutlineMarkdownEstimator:
    """Exact Markdown accounting from selected outline records."""

    def estimate_outline(self, files, edges, omitted, tokens=0):
        blocks = ["# Repository outline (schema v1)", f"Estimated context tokens: {tokens}"]
        for file_id, path, entities in files:
            blocks.append(f"## {path} · `{file_id}`")
            blocks.extend(
                f"- `{entity['id']}` {entity['kind']} {entity['name']} "
                f"(line {entity['line']}): `{entity['signature']}`"
                for entity in entities
            )
        if edges:
            blocks.append("## Edges")
            blocks.extend(
                f"- {edge['kind']}: `{edge['from']}` → `{edge['to']}`"
                for edge in edges
            )
        for name, records in omitted.items():
            blocks.append(f"## Omitted {name}")
            blocks.append(f"- {name}: {records}")
        return rendered_tokens("\n\n".join(blocks))

    def __call__(self, payload):
        files = [(item["id"], item["path"], item["entities"]) for item in payload["files"]]
        tokens = 0
        while True:
            estimate = self.estimate_outline(
                files, payload["edges"], payload.get("omitted", {}), tokens
            )
            if estimate == tokens:
                return estimate
            tokens = estimate


def _node_refs(nodes):
    per_line = Counter(n["line"] for n in nodes if n["kind"] not in _ENDPOINTS)
    return {n["id"]: n["kind"] if n["kind"] in _ENDPOINTS
            else f"L{n['line']}" if per_line[n["line"]] == 1 else f"L{n['line']}#{n['id']}"
            for n in nodes}


def _flow_markdown(result):
    graph = result["flow"]
    identity = graph["identity"]
    source_hash = graph["source_sha256"]
    ref = _node_refs(graph["nodes"])
    blocks = [f"# Python local flow: `{graph['function']}`",
              f"Graph JSON ≈ {serialized_tokens(graph)} tokens; this view ≈ 0 tokens · profile `{graph['profile']}` · Python {graph['python_version']}"]
    if identity["blob_sha"] == f"sha256:{source_hash}":
        blocks.append(f"Source: `{identity['path']}` · `{identity['symbol_id']}` · SHA-256 `{source_hash}`")
    else:
        blocks.append(f"Source: `{identity['path']}` · `{identity['symbol_id']}` · blob `{identity['blob_sha']}` · SHA-256 `{source_hash}`")
    blocks.append("## Dependencies\n\nStatements in source order, keyed by line (`L7#n0012` when a line holds several). "
                  "Each lists what it depends on as `source (label)`; `entry` is the function entry. "
                  "`x[*]` means some unresolved element or attribute of `x`. "
                  "CFG and AST edges are omitted; `--format json` has the full record.")
    incoming = {}
    for edge in graph["edges"]:
        incoming.setdefault((edge["target"], edge["kind"]), []).append(edge)
    for node in sorted((n for n in graph["nodes"] if n["kind"] not in _ENDPOINTS), key=lambda n: (n["line"], n["id"])):
        flags = "".join(f" · {flag}" for flag, on in (("unreachable", not node["reachable"]), ("synthetic", node["synthetic"])) if on)
        span = "" if node["line"] == node["end_line"] else f" (to L{node['end_line']})"
        statement = node["text"]
        if "\n" not in statement:
            backticks = max((len(run) for run in re.findall(r"`+", statement)), default=0)
            fence = "`" * (backticks + 1)
            padding = " " if statement.startswith("`") or statement.endswith("`") else ""
            code = f"{fence}{padding}{statement}{padding}{fence}"
            lines = [f"- {ref[node['id']]} {node['kind']}{span}{flags}: {code}"]
        else:
            runs = re.findall(r"(`+|~+)", statement)
            longest = max((len(run) for run in runs), default=0)
            fence = "`" * max(3, longest + 1)
            lines = [f"- {ref[node['id']]} {node['kind']}{span}{flags}:", "  " + fence]
            lines.extend("  " + line for line in statement.split("\n"))
            lines.append("  " + fence)
        facts = "; ".join(f"{name}: {', '.join(values)}" for name, values in
                          (("defines", node["defs"]), ("uses", node["uses"]), ("writes", node["mutation_targets"])) if values)
        if facts:
            lines.append(f"  - {facts}")
        for kind, arrow in _DEPENDENCIES:
            edges = incoming.get((node["id"], kind), [])
            if edges:
                lines.append(f"  - {arrow} " + ", ".join(f"{ref[e['source']]} ({e['label']})" for e in edges))
        blocks.append("\n".join(lines))
    blocks.append("## Diagnostics")
    grouped = {}
    for d in graph["diagnostics"]:
        grouped.setdefault((d["code"], d["message"]), []).append(ref[d["node"]])
    blocks.extend(f"- `{code}` {message}: {', '.join(where)}" for (code, message), where in grouped.items())
    blocks.append("## Limitations")
    blocks.extend(f"- {item}" for item in graph["limitations"])
    text = "\n\n".join(blocks)
    estimate = rendered_tokens(text)
    for _ in range(16):
        rendered = text.replace("this view ≈ 0 tokens", f"this view ≈ {estimate} tokens", 1)
        updated = rendered_tokens(rendered)
        if updated == estimate:
            return rendered
        estimate = updated
    raise FlowBudgetExceeded("flow Markdown token estimate did not reach a fixed point")


def _xml_attr(val):
    return _saxutils.quoteattr(_clean_xml10(str(val)))


@dataclass(frozen=True)
class _CoverageView:
    mode: str
    explored_files: int
    indexed_files: int
    max_files: int
    max_hops: int
    truncated: bool
    failed_files: tuple[tuple[str, str], ...]
    note: str
    provider: str = ""
    commit: str = ""
    api_calls: int | None = None
    cache_hits: int | None = None
    tree_truncated: bool | None = None
    grep_note: str = ""
    caller_discovery: str = ""

    @classmethod
    def from_dict(cls, raw: dict) -> "_CoverageView":
        failed = tuple(
            (str(item.get("path", "")), str(item.get("error", "")))
            for item in (raw.get("failed_files") or ())
        )
        return cls(
            mode=str(raw.get("mode", "")),
            explored_files=int(raw.get("explored_files", 0)),
            indexed_files=int(raw.get("indexed_files", 0)),
            max_files=int(raw.get("max_files", 0)),
            max_hops=int(raw.get("max_hops", 0)),
            truncated=bool(raw.get("truncated", False)),
            failed_files=failed,
            note=str(raw.get("note", "")),
            provider=str(raw.get("provider", "")),
            commit=str(raw.get("commit", "")),
            api_calls=int(raw["api_calls"]) if "api_calls" in raw else None,
            cache_hits=int(raw["cache_hits"]) if "cache_hits" in raw else None,
            tree_truncated=bool(raw["tree_truncated"]) if "tree_truncated" in raw else None,
            grep_note=str(raw.get("grep_note", "")),
            caller_discovery=str(raw.get("caller_discovery", "")),
        )


def _is_slice_coverage(coverage) -> bool:
    """True for the --db slice coverage block (codegraph_slicer.coverage), not lazy exploration coverage."""
    return isinstance(coverage, dict) and "depth" in coverage and "mode" not in coverage


def _xml_coverage(coverage: dict) -> list[str]:
    cov = _CoverageView.from_dict(coverage)
    extra = ""
    if cov.provider:
        extra += f" provider={_xml_attr(cov.provider)}"
    if cov.commit:
        extra += f" commit={_xml_attr(cov.commit)}"
    if cov.api_calls is not None:
        extra += f' api_calls="{cov.api_calls}"'
    if cov.cache_hits is not None:
        extra += f' cache_hits="{cov.cache_hits}"'
    if cov.tree_truncated is not None:
        extra += f' tree_truncated="{str(cov.tree_truncated).lower()}"'
    if cov.caller_discovery:
        extra += f" caller_discovery={_xml_attr(cov.caller_discovery)}"
    if cov.grep_note:
        extra += f" grep_note={_xml_attr(cov.grep_note)}"
    lines = [
        f'  <coverage mode={_xml_attr(cov.mode)}{extra} '
        f'explored_files="{cov.explored_files}" '
        f'indexed_files="{cov.indexed_files}" '
        f'max_files="{cov.max_files}" '
        f'max_hops="{cov.max_hops}" '
        f'truncated="{str(cov.truncated).lower()}" '
        f'failed_files="{len(cov.failed_files)}" '
        f'note={_xml_attr(cov.note)}>'
    ]
    for path, error in cov.failed_files:
        lines.append(
            f'    <failed_file path={_xml_attr(path)} '
            f'error={_xml_attr(error)} />'
        )
    lines.append("  </coverage>")
    return lines


def _markdown_section_order(names: list[str]) -> tuple[list[str], bool]:
    has_targets = "target_implementations" in names
    priority = [
        name
        for name in ("target_implementations", "implementors", "field_readers")
        if name in names
    ]
    names = priority + [name for name in names if name not in priority]
    return names, has_targets


def _markdown_coverage(coverage: dict) -> str:
    cov = _CoverageView.from_dict(coverage)
    lines = [
        "## Coverage",
        f"- Mode: `{cov.mode}`",
    ]
    if cov.provider:
        detail = f"`{cov.provider}`"
        if cov.commit:
            detail += f" (`{cov.commit[:12]}`)"
        if cov.api_calls is not None:
            detail += f", api_calls={cov.api_calls}, cache_hits={cov.cache_hits or 0}"
        if cov.tree_truncated is not None:
            detail += f", tree_truncated={str(cov.tree_truncated).lower()}"
        lines.append(f"- Source provider: {detail}")
    if cov.caller_discovery:
        lines.append(f"- Caller discovery: `{cov.caller_discovery}`")
    lines.append(
        f"- Files: {cov.indexed_files} indexed / {cov.explored_files} explored "
        f"(budget: max_files={cov.max_files}, max_hops={cov.max_hops}, "
        f"truncated={str(cov.truncated).lower()})"
    )
    if cov.failed_files:
        lines.append(
            f"- Parse failures ({len(cov.failed_files)}): "
            + ", ".join(f"`{path}`" for path, _ in cov.failed_files)
        )
    if cov.grep_note:
        lines.append(f"- Search note: {cov.grep_note}")
    if cov.note:
        lines.append(f"- Note: {cov.note}")
    return "\n".join(lines)


def _xml_data_contracts(contracts: list[dict]) -> list[str]:
    lines = ["  <data_contracts>"]
    for c in contracts:
        lines.append(
            f'    <data_contract symbol={_xml_attr(c["symbol"])} '
            f'path={_xml_attr(c["path"])} table={_xml_attr(c["table"])}>'
        )
        for flt in c.get("filters", ()):
            lines.append(f"      <filter>{_xml_text(str(flt))}</filter>")
        if c.get("columns"):
            mapped = ", ".join(f"{k}={v}" for k, v in c["columns"].items())
            raw_total = c.get("total_columns")
            total_cols = raw_total if isinstance(raw_total, int) and not isinstance(raw_total, bool) else 0
            if c.get("truncated") and total_cols > len(c["columns"]):
                rem = total_cols - len(c["columns"])
                lines.append(
                    f'      <columns total="{total_cols}" truncated="true">'
                    f'{_xml_text(mapped + f" (+{rem} more)")}</columns>'
                )
            else:
                lines.append(f"      <columns>{_xml_text(mapped)}</columns>")
        for rel in c.get("relations", ()):
            lines.append(f"      <relation>{_xml_text(str(rel))}</relation>")
        if c.get("pii_columns"):
            lines.append(
                f"      <pii_columns>{_xml_text(', '.join(str(p) for p in c['pii_columns']))}</pii_columns>"
            )
        lines.append("    </data_contract>")
    lines.append("  </data_contracts>")
    return lines


def _markdown_data_contracts(contracts: list[dict]) -> str:
    lines = ["## Data Contracts"]
    for c in contracts:
        parts = [f"- `{c['symbol']}` -> table `{c['table']}` (`{c['path']}`)"]
        if c.get("filters"):
            parts.append("  filters: " + "; ".join(f"`{f}`" for f in c["filters"]))
        if c.get("columns"):
            parts.append("  columns: " + ", ".join(f"`{k}={v}`" for k, v in c["columns"].items()))
        if c.get("relations"):
            parts.append("  relations: " + "; ".join(f"`{r}`" for r in c["relations"]))
        if c.get("pii_columns"):
            parts.append("  pii: " + ", ".join(f"`{p}`" for p in c["pii_columns"]))
        lines.extend(parts)
    return "\n".join(lines)


def _xml(result, *, hybrid=False):
    return render_xml_report(result, hybrid=hybrid)


def render_xml_report(result, *, hybrid=False):
    recommendation = result.get("scale_recommendation")
    if recommendation and ("items" in result or "files" in result):
        clean = {key: value for key, value in result.items() if key != "scale_recommendation"}
        rendered = render_xml_report(clean, hybrid=hybrid)
        attrs = " ".join(
            f"{key}={_xml_attr(str(value).lower() if isinstance(value, bool) else ','.join(value) if isinstance(value, list) else value)}"
            for key, value in recommendation.items()
        )
        return rendered.replace("\n", f"\n  <ScaleRecommendation {attrs} />\n", 1)
    if "schema_version" in result and "entities" in result and "edges" in result:
        blocks = [f'<slice_outline schema_version="{result["schema_version"]}" tokens="{result.get("tokens", 0)}">']
        blocks.append("  <entities>")
        for entity in result["entities"]:
            if hybrid:
                blocks.append(
                    f'    {_hybrid_text(entity.get("id", ""))} '
                    f'[{_hybrid_text(entity.get("kind", ""))}] '
                    f'{_hybrid_text(entity.get("symbol", ""))} '
                    f'({_hybrid_text(entity.get("path", ""))}:{_hybrid_text(entity.get("line", ""))}) :: '
                    f'{_hybrid_text(entity.get("signature", ""))}'
                )
            else:
                blocks.append(
                    f'    <entity id={_xml_attr(entity.get("id", ""))} '
                    f'kind={_xml_attr(entity.get("kind", ""))} '
                    f'symbol={_xml_attr(entity.get("symbol", ""))} '
                    f'path={_xml_attr(entity.get("path", ""))} '
                    f'line={_xml_attr(entity.get("line", ""))} '
                    f'signature={_xml_attr(entity.get("signature", ""))} />'
                )
        blocks.append("  </entities>")
        blocks.append("  <edges>")
        for edge in result["edges"]:
            if hybrid:
                blocks.append(
                    f'    {_hybrid_text(edge.get("from", ""))} '
                    f'-[{_hybrid_text(edge.get("kind", ""))}@{_hybrid_text(edge.get("line", ""))}]-> '
                    f'{_hybrid_text(edge.get("to", ""))}'
                )
            else:
                blocks.append(
                    f'    <edge kind={_xml_attr(edge.get("kind", ""))} '
                    f'from={_xml_attr(edge.get("from", ""))} '
                    f'to={_xml_attr(edge.get("to", ""))} '
                    f'line={_xml_attr(edge.get("line", ""))} />'
                )
        blocks.append("  </edges>")
        if result.get("diagnostics"):
            blocks.append("  <diagnostics>")
            for diag in result["diagnostics"]:
                if hybrid:
                    blocks.append(
                        f'    {_hybrid_text(diag.get("source", ""))} '
                        f'-[{_hybrid_text(diag.get("kind", ""))}@{_hybrid_text(diag.get("line", ""))}]-> '
                        f'{_hybrid_text(diag.get("target", ""))} '
                        f'({_hybrid_text(diag.get("reason", ""))})'
                    )
                else:
                    blocks.append(
                        f'    <diagnostic source={_xml_attr(diag.get("source", ""))} '
                        f'target={_xml_attr(diag.get("target", ""))} '
                        f'kind={_xml_attr(diag.get("kind", ""))} '
                        f'line={_xml_attr(diag.get("line", ""))} '
                        f'reason={_xml_attr(diag.get("reason", ""))} />'
                    )
            blocks.append("  </diagnostics>")
        if result.get("diagnostic_counts"):
            blocks.append("  <diagnostic_counts>")
            for src, cnt in result["diagnostic_counts"].items():
                blocks.append(f'    <source symbol={_xml_attr(src)} count="{cnt}" />')
            blocks.append("  </diagnostic_counts>")
        if result.get("omitted"):
            blocks.append("  <omitted>")
            for k, v in result["omitted"].items():
                if v:
                    blocks.append(f'    <{k} count="{v}" />')
            blocks.append("  </omitted>")
        if result.get("coverage"):
            blocks.extend(_xml_coverage(result["coverage"]))
        if result.get("data_contracts"):
            blocks.extend(_xml_data_contracts(result["data_contracts"]))
        blocks.append("</slice_outline>")
        return "\n".join(blocks)

    if "schema_version" in result and "files" in result and "edges" in result:
        blocks = [f'<repository_outline schema_version="{result["schema_version"]}" tokens="{result.get("tokens", 0)}">']
        for file in result["files"]:
            blocks.append(f'  <file id={_xml_attr(file.get("id", ""))} path={_xml_attr(file.get("path", ""))}>')
            for entity in file.get("entities", []):
                if hybrid:
                    blocks.append(
                        f'    {_hybrid_text(entity.get("id", ""))} '
                        f'[{_hybrid_text(entity.get("kind", ""))}] '
                        f'{_hybrid_text(entity.get("name", ""))} '
                        f'(L{_hybrid_text(entity.get("line", ""))}) :: '
                        f'{_hybrid_text(entity.get("signature", ""))}'
                    )
                else:
                    blocks.append(
                        f'    <entity id={_xml_attr(entity.get("id", ""))} '
                        f'kind={_xml_attr(entity.get("kind", ""))} '
                        f'name={_xml_attr(entity.get("name", ""))} '
                        f'line={_xml_attr(entity.get("line", ""))} '
                        f'signature={_xml_attr(entity.get("signature", ""))} />'
                    )
            blocks.append("  </file>")
        if result.get("edges"):
            blocks.append("  <edges>")
            for edge in result["edges"]:
                if hybrid:
                    blocks.append(
                        f'    {_hybrid_text(edge.get("from", ""))} '
                        f'-[{_hybrid_text(edge.get("kind", ""))}]-> '
                        f'{_hybrid_text(edge.get("to", ""))}'
                    )
                else:
                    blocks.append(
                        f'    <edge kind={_xml_attr(edge.get("kind", ""))} '
                        f'from={_xml_attr(edge.get("from", ""))} '
                        f'to={_xml_attr(edge.get("to", ""))} />'
                    )
            blocks.append("  </edges>")
        if result.get("omitted"):
            omitted_lines = []
            for k, v in result["omitted"].items():
                if v:
                    omitted_lines.append(f'    <{_hybrid_text(k)} count="{_hybrid_text(v)}" />')
            if omitted_lines:
                blocks.append("  <omitted>")
                blocks.extend(omitted_lines)
                blocks.append("  </omitted>")
        blocks.append("</repository_outline>")
        return "\n".join(blocks)

    if result.get("profile") == "python-call-impact-v2":
        blocks = [
            f'<call_impact anchor={_xml_attr(result.get("anchor", ""))} '
            f'tokens="{result.get("tokens", 0)}" '
            f'unknown_boundary_count="{result.get("unknown_boundary_count", 0)}" '
            f'truncated="{str(bool(result.get("truncated", False))).lower()}">'
        ]
        raw_callers = result.get("callers", [])
        if isinstance(raw_callers, dict) and "columns" in raw_callers and "rows" in raw_callers:
            cols = raw_callers["columns"]
            caller_dicts = [dict(zip(cols, r)) for r in raw_callers["rows"]]
        else:
            caller_dicts = raw_callers if isinstance(raw_callers, list) else []
        for caller in caller_dicts:
            if hybrid:
                raw_cid = caller.get("id", "")
                cid = _hybrid_text(raw_cid) if raw_cid not in (None, "") else ""
                depth = _hybrid_text(caller.get("depth", ""))
                sym = _hybrid_text(caller.get("symbol", ""))
                raw_file = caller.get("file", "")
                cfile = _hybrid_text(raw_file) if raw_file not in (None, "") else ""
                cline = _hybrid_text(caller.get("line", ""))
                prefix = f"{cid} " if cid else ""
                loc = f"{cfile}:{cline}" if cfile else f"L{cline}"
                blocks.append(f"  {prefix}[d={depth}] {sym} ({loc})")
            else:
                blocks.append(
                    f'  <caller id={_xml_attr(caller.get("id", ""))} '
                    f'symbol={_xml_attr(caller.get("symbol", ""))} '
                    f'depth={_xml_attr(caller.get("depth", ""))} '
                    f'file={_xml_attr(caller.get("file", ""))} '
                    f'line={_xml_attr(caller.get("line", ""))} />'
                )
        blocks.append("</call_impact>")
        return "\n".join(blocks)

    if "sections" in result:
        blocks = [f'<context tokens="{result.get("tokens", 0)}">']
        slice_coverage = result.get("coverage") if _is_slice_coverage(result.get("coverage")) else None
        if result.get("coverage") and slice_coverage is None:
            blocks.extend(_xml_coverage(result["coverage"]))
        if result.get("data_contracts"):
            blocks.extend(_xml_data_contracts(result["data_contracts"]))
        if result.get("unresolved_anchors"):
            blocks.append("  <unresolved_anchors>")
            for anchor in result["unresolved_anchors"]:
                blocks.append(f"    <anchor name={_xml_attr(anchor)} />")
            blocks.append("  </unresolved_anchors>")
        if "omitted" in result:
            blocks.append("  <omitted>")
            for k, v in result["omitted"].items():
                if v:
                    blocks.append(f'    <{k} count="{v}" />')
            blocks.append("  </omitted>")
        names = list(result["sections"])
        if "target_implementations" in names:
            names = [n for n in names if n != "target_implementations"] + ["target_implementations"]
        for section_name in names:
            items = result["sections"][section_name]
            if not items:
                continue
            blocks.append(f"  <{section_name}>")
            for item in items:
                sym_attr = f' symbol={_xml_attr(item["symbol"])}' if "symbol" in item else ""
                raw_text = item.get("text", "").rstrip()
                first_nl = raw_text.find("\n")
                header = raw_text[:first_nl] if first_nl != -1 else ""
                file_path = item.get("file_path")
                lines_span = None
                if not file_path and ":" in header:
                    cand_path, _, cand_span = header.rpartition(":")
                    if "-" in cand_span and cand_span.replace("-", "").isdigit():
                        file_path = cand_path
                        lines_span = cand_span
                file_attr = f' file={_xml_attr(file_path)}' if file_path else ""
                start = item.get("start_line")
                end = item.get("end_line")
                lines_attr = f' lines="{start}-{end}"' if start and end else (f' lines="{lines_span}"' if lines_span else "")
                blocks.append(f'    <code_slice{sym_attr}{file_attr}{lines_attr}>')
                blocks.append(_xml_text(raw_text))
                blocks.append("    </code_slice>")
            blocks.append(f"  </{section_name}>")
        if slice_coverage:
            blocks.extend(coverage_xml_lines(slice_coverage, _xml_attr))
        blocks.append("</context>")
        return "\n".join(blocks)

    if "items" in result:
        blocks = [f'<repository_map tokens="{result.get("tokens", 0)}">']
        if "omitted" in result:
            blocks.append("  <omitted>")
            for k, v in result["omitted"].items():
                if v:
                    blocks.append(f'    <{k} count="{v}" />')
            blocks.append("  </omitted>")
        for item in result["items"]:
            file_path = item.get("file_path") or item.get("path")
            file_attr = f' path={_xml_attr(file_path)}' if file_path else ""
            sym_attr = f' symbol={_xml_attr(item["symbol"])}' if "symbol" in item else ""
            blocks.append(f'  <file{file_attr}{sym_attr}>')
            blocks.append(_xml_text(item.get("text", "").rstrip()))
            blocks.append("  </file>")
        blocks.append("</repository_map>")
        return "\n".join(blocks)

    return f"<codegraph_report>\n{_xml_text(json.dumps(result, indent=2))}\n</codegraph_report>"


def _file_language(path: str, default: str = "javascript") -> str:
    if path.endswith(".py"):
        return "python"
    if path.endswith(".java"):
        return "java"
    if path.endswith(".go"):
        return "go"
    if path.endswith(".cs"):
        return "csharp"
    if path.endswith((".ts", ".tsx")):
        return "typescript"
    if path.endswith(".rs"):
        return "rust"
    if path.endswith((".js", ".mjs", ".cjs", ".jsx")):
        return "javascript"
    return default


def _classify_scale(
    files: int,
    loc: int,
    languages: list[str],
    skipped: object,
    *,
    has_monolith: bool = False,
    cross_file_edges: int = 0,
) -> tuple[str, bool, list[str], str]:
    if skipped:
        return "direct_read", True, ["slice", "delta"], "incomplete_index"
    if not files:
        return "direct_read", True, ["slice", "delta"], "empty_index"
    if has_monolith:
        return "slice_monoliths", False, [], "monolith_present"
    if cross_file_edges >= 40:
        return "graph_optional", False, [], "coupled_graph"
    if files < 30 and loc < 5000:
        return "map_then_read", True, ["slice", "delta"], "compact_scale"
    if languages == ["python"] and files < 50 and loc < 7500:
        return "map_then_read", True, ["slice", "delta"], "compact_python"
    return "graph_optional", False, [], "graph_candidate"


def _is_incomplete_production_index(
    files: int, skipped, languages: list[str]
) -> bool:
    if not skipped:
        return False
    if not files:
        return True
    skipped_prod = [
        path
        for path in skipped
        if not is_test_path(path) and _file_language(path) in languages
    ]
    total_prod = files + len(skipped_prod)
    return bool(skipped_prod) and (len(skipped_prod) / total_prod) > 0.02


def _scale_recommendation(store: GraphStore):
    from .router import inspect_scale_structure

    rows = store.rows("SELECT path,loc FROM files")
    production = [row for row in rows if not is_test_path(row["path"])]
    skipped_row = store.db.execute(
        "SELECT value FROM metadata WHERE key='skipped_files'"
    ).fetchone()
    skipped = json.loads(skipped_row[0] or "[]") if skipped_row else []
    files = len(production)
    loc = sum(row["loc"] for row in production)
    languages = sorted({_file_language(row["path"]) for row in production})
    skipped_languages = sorted({_file_language(path) for path in skipped})
    incomplete = _is_incomplete_production_index(files, skipped, languages)
    structure = inspect_scale_structure(store, production)
    mode, bypass, commands, reason = _classify_scale(
        files,
        loc,
        languages,
        incomplete,
        has_monolith=bool(structure.slice_targets),
        cross_file_edges=structure.cross_file_edges,
    )
    rec = {
        "schema_version": 1,
        "scope": "indexed_non_test_sources",
        "source_files": files,
        "source_loc": loc,
        "languages": languages,
        "mode": mode,
        "bypass_slicer": bypass,
        "skip_commands": commands,
        "reason": reason,
    }
    if structure.slice_targets:
        rec["slice_targets"] = structure.slice_targets
    if skipped:
        rec["skipped_files"] = len(skipped)
        rec["skipped_languages"] = skipped_languages
    return rec


class _OutlinePayloadEstimator:
    """Exact rendered token estimator for repository outlines across output formats."""

    def __init__(self, render_tokens_fn):
        self._render_tokens_fn = render_tokens_fn

    def estimate_outline(self, files, edges, omitted, tokens=0):
        candidate_files = [
            {"id": file_id, "path": path, "entities": entities}
            for file_id, path, entities in files
        ]
        cur = int(tokens or 0)
        for _ in range(8):
            payload = {
                "schema_version": 1,
                "tokens": cur,
                "files": candidate_files,
                "edges": edges,
            }
            if omitted:
                payload["omitted"] = omitted
            est = self._render_tokens_fn(payload)
            if est == cur:
                return est
            cur = est
        return cur

    def __call__(self, payload):
        return self._render_tokens_fn(payload)


def _scale_render_estimator(output_format, recommendation):
    def estimate(candidate):
        candidate = {**candidate, "scale_recommendation": recommendation}
        return rendered_tokens(
            json.dumps(candidate, ensure_ascii=False, separators=(",", ":"))
            if output_format == "json" else
            _markdown(candidate) if output_format == "markdown" else _xml(candidate, hybrid=(output_format == "hybrid"))
        )
    return _OutlinePayloadEstimator(estimate)


def _render_budget_estimator(output_format, markdown_est=None):
    if output_format == "markdown":
        return markdown_est if markdown_est is not None else (lambda candidate: rendered_tokens(_markdown(candidate)))
    if output_format in ("xml", "hybrid"):
        is_hybrid = output_format == "hybrid"
        return _OutlinePayloadEstimator(lambda candidate: rendered_tokens(_xml(candidate, hybrid=is_hybrid)))
    return None


def _markdown(result):
    return render_markdown_report(result)


def render_markdown_report(result):
    if "schema_version" in result and "entities" in result and "edges" in result:
        blocks = [f"# Slice outline (schema v{result['schema_version']})"]
        blocks.append(f"Estimated context tokens: {result['tokens']}")
        blocks.append("## Entities")
        blocks.extend(
            f"- `{entity['id']}` {entity['kind']} `{entity['symbol']}` "
            f"({entity['path']}:{entity['line']}): `{entity['signature']}`"
            for entity in result["entities"]
        )
        blocks.append("## Edges")
        blocks.extend(
            f"- {edge['kind']} `{edge['from']}` → `{edge['to']}` (line {edge['line']})"
            for edge in result["edges"]
        )
        blocks.append("## Diagnostics")
        blocks.extend(
            f"- {item['kind']} from `{item['source']}` to `{item['target']}` "
            f"(line {item['line']}): {item['reason']}"
            for item in result["diagnostics"]
        )
        if result.get("diagnostic_counts"):
            blocks.append("## Other entity diagnostic counts")
            blocks.extend(
                f"- `{source}`: {count} unresolved observations"
                for source, count in result["diagnostic_counts"].items()
            )
        if result.get("omitted"):
            blocks.append("## Omitted records")
            blocks.extend(
                f"- {name}: {count}"
                for name, count in result["omitted"].items()
            )
        if result.get("coverage"):
            blocks.append(_markdown_coverage(result["coverage"]))
        if result.get("data_contracts"):
            blocks.append(_markdown_data_contracts(result["data_contracts"]))
        return "\n\n".join(blocks)
    if "schema_version" in result and "files" in result and "edges" in result:
        blocks = [f"# Repository outline (schema v{result['schema_version']})"]
        blocks.append(f"Estimated context tokens: {result['tokens']}")
        for file in result["files"]:
            blocks.append(f"## {file['path']} · `{file['id']}`")
            blocks.extend(
                f"- `{entity['id']}` {entity['kind']} {entity['name']} "
                f"(line {entity['line']}): `{entity['signature']}`"
                for entity in file["entities"]
            )
        if result["edges"]:
            blocks.append("## Edges")
            blocks.extend(
                f"- {edge['kind']}: `{edge['from']}` → `{edge['to']}`"
                for edge in result["edges"]
            )
        for name, records in result.get("omitted", {}).items():
            blocks.append(f"## Omitted {name}")
            blocks.append(f"- {name}: {records}")
        if "scale_recommendation" in result:
            blocks.append("ScaleRecommendation: " + json.dumps(result["scale_recommendation"], ensure_ascii=False, separators=(",", ":")))
        return "\n\n".join(blocks)
    if result.get("schema") == "python-delta-v2":
        blocks = ["# Static delta report (python-delta-v2)"]
        blocks.append("Filters: " + json.dumps(result["filters"], ensure_ascii=False, sort_keys=True))
        blocks.append(f"Test selection requested: `{result['test_selection']}`.")
        blocks.append(result["test_gap_note"])
        blocks.append("## Totals\n\n" + "\n".join(
            f"- **{name.replace('_', ' ')}:** {count}"
            for name, count in result["totals"].items()
        ))
        for name, records in result["samples"].items():
            if records:
                rendered = []
                for row in records:
                    if isinstance(row, dict):
                        detail = "; ".join(
                            f"{key.replace('_', ' ')}: {value}"
                            for key, value in row.items()
                        )
                    elif isinstance(row, list):
                        detail = " · ".join(map(str, row))
                    else:
                        detail = str(row)
                    rendered.append("- " + detail)
                blocks.append(
                    "## " + name.replace("_", " ").title() + "\n\n" + "\n".join(rendered)
                )
        for name, count in result["omitted"].items():
            if count:
                blocks.append(f"Omitted **{name.replace('_', ' ')}** records: {count}")
        blocks.append(f"Estimated compact JSON tokens: {result['serialized_tokens']}")
        return "\n\n".join(blocks)
    if "summary" in result or "modified_symbols" in result and "serialized_tokens" in result:
        blocks = ["# Static delta report"]
        if "summary" in result:
            blocks.append("## Summary\n\n" + "\n".join(
                f"- **{name.replace('_', ' ')}"
                f"{' (none selected)' if name == 'untested_modified_symbols' and result['summary']['test_selection'] == 'none_selected' else ''}:** {count}"
                for name, count in result["summary"]["counts"].items()
            ))
            blocks.append(
                f"Test selection requested: `{result['summary']['test_selection']}`. "
                f"Static test gap statuses: {result['summary']['test_gap_status_counts']}.\n\n"
                + result["summary"]["test_selection_note"] + "\n\n"
                + result["summary"]["test_gap_note"] + "\n\n"
                + result["summary"]["retrieve_details"]
            )
        elif "test_selection" in result:
            blocks.append(
                f"Test selection requested: `{result['test_selection']}`. "
                + result["test_selection_note"]
            )
        for kind, count in result.get("omitted", {}).items():
            if count:
                blocks.append(f"Omitted **{kind.replace('_', ' ')}** records: {count}")
        kinds = ("boundary_violations", "new_cycles", "untested_modified_symbols", "test_coverage",
                 "complexity_drift", "import_changes", "affected_entrypoints", "modified_symbols",
                 "added_edges", "removed_edges")
        for kind in kinds:
            values = result.get(kind, [])
            if values:
                bullets = []
                for item in values:
                    if isinstance(item, dict):
                        bullets.append("- " + "; ".join(f"{key.replace('_', ' ')}: {value}" for key, value in item.items()))
                    elif isinstance(item, list):
                        bullets.append("- " + " · ".join(str(value) for value in item))
                    else:
                        bullets.append("- " + str(item))
                title = kind.replace("_", " ").title()
                selection = result.get("summary", {}).get(
                    "test_selection", result.get("test_selection")
                )
                if kind == "untested_modified_symbols" and selection == "none_selected":
                    title += " (none selected)"
                blocks.append("## " + title + "\n\n" + "\n".join(bullets))
        blocks.append(f"Estimated compact JSON tokens: {result['serialized_tokens']}")
        return "\n\n".join(blocks)
    if result.get("flow", {}).get("schema") == "python-local-cpg-flow-compact-v1":
        return (
            "# Compact Python local flow\n\n"
            f"Estimated context tokens: {result['tokens']}\n\n"
            "```json\n"
            + json.dumps(result["flow"], ensure_ascii=False)
            + "\n```"
        )
    if "flow" in result:
        return _flow_markdown(result)
    if result.get("profile") == "python-call-impact-v2":
        return (
            f"# Call impact: `{result['anchor']}`\n\n"
            "Reachability only; not value flow. Caller `to: null` means the anchor.\n\n"
            f"Estimated context tokens: {result['tokens']}\n\n"
            "```json\n" + json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n```"
        )
    if "sections" in result:
        blocks = [f"Estimated context tokens: {result['tokens']}"]
        slice_coverage = result.get("coverage") if _is_slice_coverage(result.get("coverage")) else None
        if result.get("coverage") and slice_coverage is None:
            blocks.append(_markdown_coverage(result["coverage"]))
        if result.get("data_contracts"):
            blocks.append(_markdown_data_contracts(result["data_contracts"]))
        if result.get("unresolved_anchors"):
            blocks.append(
                "## unresolved anchors\n\n"
                + "\n".join(f"- `{a}`" for a in result["unresolved_anchors"])
            )
        omission_blocks = []
        if "omitted" in result:
            omission_blocks.extend(
                f"Omitted **{name.replace('_', ' ')}** records: {count}"
                for name, count in result["omitted"].items()
            )
            omission_blocks.append(result["retrieve_details"])
        names, has_targets = _markdown_section_order(list(result["sections"]))
        if not has_targets:
            blocks.extend(omission_blocks)
        for name in names:
            items = result["sections"][name]
            blocks.append("## " + name.replace("_", " "))
            for item in items:
                blocks.append(_map_markdown_item(item))
            if name == "target_implementations":
                blocks.extend(omission_blocks)
        if slice_coverage:
            blocks.append(coverage_markdown(slice_coverage))
        return "\n\n".join(blocks)
    if "items" in result:
        mapped = {
            "tokens": result["tokens"],
            "sections": {"repository_map": result["items"]},
        }
        if "omitted" in result:
            mapped["omitted"] = result["omitted"]
            mapped["retrieve_details"] = result["retrieve_details"]
        rendered = render_markdown_report(mapped)
        if "scale_recommendation" in result:
            rec_line = "ScaleRecommendation: " + json.dumps(
                result["scale_recommendation"], ensure_ascii=False, separators=(",", ":")
            )
            rendered = f"{rec_line}\n\n{rendered}"
        return rendered
    return (
        "# Code graph report\n\n```json\n"
        + json.dumps(result, ensure_ascii=False, indent=2)
        + "\n```"
    )


_PREFLIGHT_SKIP_DIRS = frozenset({
    ".git", "node_modules", "target", "build", "dist", "out", ".gradle",
    ".next", ".venv", "venv", "__pycache__", "vendor", ".idea", ".codegraph",
})
_PREFLIGHT_EXTS = frozenset({
    ".py", ".java", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".cs", ".go", ".rs",
})


def _count_preflight_sources(targets: list[Path], limit: int) -> int:
    count = 0
    for target in targets:
        if target.is_file():
            count += 1
        elif target.is_dir():
            for _dirpath, dirnames, filenames in os.walk(target):
                dirnames[:] = [
                    d for d in dirnames if not d.startswith(".") and d not in _PREFLIGHT_SKIP_DIRS
                ]
                count += sum(1 for fn in filenames if Path(fn).suffix in _PREFLIGHT_EXTS)
                if count >= limit:
                    return count
        if count >= limit:
            return count
    return count


def _check_large_sync_preflight(root: str, scopes: list[str] | None, limit: int = 5000) -> None:
    root_path = Path(root)
    targets = [root_path / s for s in scopes] if scopes else [root_path]
    if _count_preflight_sources(targets, limit) < limit:
        return
    scope_desc = f" (scope={','.join(scopes)})" if scopes else ""
    raise CodeGraphError(
        f"workspace{scope_desc} has >= {limit} source files; refusing slow full sync without --allow-large-sync.\n"
        "hint: use lazy slicing directly: codegraph-slicer slice --root . --outline-on-overflow --max-tokens 8000 --format xml <path:Class.method>\n"
        "hint: or pass a narrower leaf package --scope <dir>, or --allow-large-sync to build a full DB"
    )


def _sync_skip_unparseable(args) -> bool:
    if args.revision is None and not getattr(args, "allow_large_sync", False):
        _check_large_sync_preflight(args.root, args.scope)
    return bool(args.skip_unparseable or not getattr(args, "strict", False))


def _append_sync_parse_hint(hints: list[str], args) -> None:
    if args.cmd == "sync":
        hints.append(
            "hint: on large monorepos without a pre-built DB, prefer 'codegraph-slicer slice --root . <file:symbol> --outline-on-overflow --format xml' or re-run sync with --scope <dir> --skip-unparseable"
        )


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="codegraph-slicer",
        description=(
            "Build a static Python, Java, TypeScript, and JavaScript code graph,\n"
            "query bounded repository context, or compare two indexed snapshots.\n"
            "Sync once, then run map, route, or slice (or use slice --root for\n"
            "target-seeded lazy slicing without a prebuilt database); queries\n"
            "refuse stale or unverifiable source. Use --snapshot only to\n"
            "intentionally query historical cached bytes.\n"
            "Sync ROOT indexes its workspace unless --revision selects a Git\n"
            "commit; each database holds one selected snapshot. This is static\n"
            "syntax analysis, not runtime behavior or test execution. The flow\n"
            "command adds bounded intraprocedural Python data/control-flow views."
        ),
        epilog=f"Full cookbook and limitations: {Path(__file__).resolve().parent.parent / 'HELP.md'}",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sync = sub.add_parser(
        "sync",
        help="index a workspace or Git commit snapshot",
        description=(
            "Index Python, Java, TypeScript, and JavaScript source from a workspace or immutable Git revision.\n"
            "One database stores one source snapshot; syncing another replaces it."
        ),
        epilog="Example: codegraph-slicer sync ./project --db /tmp/project.sqlite\nNext: codegraph-slicer map --db /tmp/project.sqlite",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sync.add_argument("root", help="workspace directory or Git repository")
    sync.add_argument("--db", "--database", dest="db", required=True, help="SQLite database to create or replace")
    sync.add_argument("--revision", help="Git revision to index instead of workspace files (default: workspace)")
    sync.add_argument("--skip-unparseable", action="store_true", help="skip source files that fail syntax parsing (now default unless --strict)")
    sync.add_argument("--strict", action="store_true", help="abort sync on syntax parse errors instead of warning and skipping")
    sync.add_argument("--allow-large-sync", action="store_true", help="allow full sync of >= 5,000 source files instead of fast-failing toward slice --root")
    sync.add_argument("--scope", action="append", default=None, help="repo-relative directory or file to index (repeatable)")
    mapping = sub.add_parser(
        "map",
        help="rank files and render a bounded repository map",
        description=(
            "Read an existing snapshot and include ranked file skeletons up to\n"
            "the estimated context budget. With no seeds, rank from the whole\n"
            "indexed repository."
        ),
        epilog="Example: codegraph-slicer map --db /tmp/project.sqlite --seed package.module\nNext: codegraph-slicer slice --db /tmp/project.sqlite package.module:run",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    mapping.add_argument("--db", "--database", dest="db", required=True, help="existing indexed SQLite database")
    mapping.add_argument("--snapshot", action="store_true", help="explicitly query cached historical bytes without checking source freshness")
    mapping.add_argument("--seed", action="append", default=[], help="module or source path to rank from; repeatable (default: whole repository)")
    mapping.add_argument("--max-tokens", type=int, default=2000, help="estimated context budget (default: 2000)")
    mapping.add_argument("--outline", action="store_true", help="emit versioned per-entity JSON outline")
    mapping.add_argument("--recommend-workflow", action="store_true", help="include an advisory workflow recommendation from indexed source scale")
    slicing = sub.add_parser(
        "slice",
        help="render implementations and related context for anchors",
        description=(
            "Read an existing snapshot and render required definitions plus\n"
            "related types, callers, and optional neighbors within the estimated\n"
            "context budget. Anchors may be symbol IDs, package.module:,\n"
            "path.py:qualname, or path.py:line."
        ),
        epilog="Example: codegraph-slicer slice --db /tmp/project.sqlite package.module:run package.module:helper\nNext: inspect the JSON, or add --format markdown or --format xml for readable context.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    slicing.add_argument("--db", "--database", dest="db", default=None, help="existing indexed SQLite database")
    slicing.add_argument("--root", default=None, help="workspace root for target-seeded lazy slicing without a prebuilt --db")
    slicing.add_argument("--repo", default=None, help="GitHub repository (owner/name or URL) for lazy slicing via gh CLI")
    slicing.add_argument("--ref", default=None, help="Git commit SHA, branch, or tag (with --root: reads commit objects; with --repo: defaults to HEAD)")
    slicing.add_argument(
        "--source-mode",
        choices=("auto", "local", "remote"),
        default="auto",
        help="source acquisition mode when slicing without --db (default: auto)",
    )
    slicing.add_argument("--cache-dir", default=None, help="override remote source cache directory")
    slicing.add_argument("--no-cache", action="store_true", help="disable persistent remote source cache reads and writes")
    slicing.add_argument("--refresh-cache", action="store_true", help="re-fetch remote ref and tree metadata, ignoring cached tree TTL")
    slicing.add_argument("--max-files", type=int, default=40, help="max files to explore in lazy --root mode (default: 40)")
    slicing.add_argument("--max-hops", type=int, default=2, help="max dependency hops in lazy --root mode (default: 2)")
    slicing.add_argument("--no-callers", action="store_true", help="skip grep-based caller discovery in lazy --root mode")
    slicing.add_argument("--snapshot", action="store_true", help="explicitly query cached historical bytes without checking source freshness")
    slicing.add_argument("anchors", nargs="+", help="symbol, module, or path/line anchor")
    slicing.add_argument("--max-tokens", type=int, default=8000, help="estimated context budget (default: 8000)")
    slicing.add_argument("--outline", action="store_true", help="emit a versioned, body-free entity graph")
    slicing.add_argument("--outline-on-overflow", action="store_true", help="fall back to --outline if target definitions exceed --max-tokens")
    slicing.add_argument("--include-imports", action="store_true", help="include module and import hops in an outline")
    slicing.add_argument("--include-callee-bodies", action="store_true", help="include optional callee implementations (default: disabled)")
    slicing.add_argument("--target-mode", choices=("full", "skeleton"), default="full", help="target implementation detail level (default: full)")
    slicing.add_argument("--dedup-session", action="store_true", help="compact repeated types and callers across slice calls in the same session")
    slicing.add_argument("--dedup-session-id", default=None, help="explicit session identifier for --dedup-session")
    slicing.add_argument("--contracts", action="store_true", help="annotate compressed method and callee stubs with @requires, @raises, and @mutates")
    slicing.add_argument("--no-coverage", action="store_true", help="--db mode: omit the coverage block (slice depth, frontier, unresolved calls, overloads, anchor fallbacks)")
    impact = sub.add_parser(
        "impact",
        help="find bounded transitive callers over resolved call edges",
        description=(
            "Walk resolved CALLS edges backward from one function or method. This reports static "
            "reachability, not value flow or proof of runtime execution. Unresolved call references "
            "across the indexed snapshot are returned as potential unknown boundaries, not linked "
            "to the selected anchor."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    impact.add_argument("anchor", help="observed function or method anchor")
    impact.add_argument("--db", "--database", dest="db", required=True, help="existing indexed SQLite snapshot, opened read-only")
    impact.add_argument("--snapshot", action="store_true", help="query cached historical bytes without checking source freshness")
    impact.add_argument("--max-depth", type=int, default=3, help="maximum number of caller hops (default: 3)")
    impact.add_argument("--max-nodes", type=int, default=200, help="maximum returned caller nodes (default: 200)")
    impact.add_argument(
        "--unknown-boundaries", type=int, default=0,
        help="include up to N unresolved CALLS records (default: count only)",
    )
    impact.add_argument("--max-tokens", type=int, default=8000, help="maximum printed output estimate (default: 8000)")
    flow = sub.add_parser(
        "flow", help="query bounded local Python control/data flow",
        description=("Build a function-local flow graph on demand from cached module source.\n"
                     "No indexed code is imported or executed. Variable and line selections\n"
                     "slice dependencies; omitted criteria return the complete function graph.\n"
                     "Supports assignments, expressions, branches, loops and exits. Calls\n"
                     "have opaque effects; try/with, async, generators, comprehensions,\n"
                     "nested definitions and imports refuse with a source location."),
        epilog=("Example: codegraph-slicer flow spend:admit --db graph.sqlite --variable total --line 15\n"
                "Next: inspect the source identity and diagnostics; sync the index after source changes."),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    flow.add_argument("anchor", help="observed function/method anchor (module/class anchors are refused)")
    flow.add_argument("--db", "--database", dest="db", required=True, help="existing indexed SQLite snapshot, opened read-only")
    flow.add_argument("--snapshot", action="store_true", help="explicitly query cached historical bytes without checking source freshness")
    flow.add_argument("--variable", help="local name or access path to seed")
    flow.add_argument("--line", type=int, help="source line to seed")
    flow.add_argument("--direction", choices=("backward", "forward"), default="backward", help="dependency traversal direction (default: backward)")
    flow.add_argument("--data-only", action="store_true", help="exclude control-dependence edges")
    flow.add_argument("--compact", action="store_true", help="emit versioned columnar flow JSON; full JSON is the recovery path")
    flow.add_argument("--max-tokens", type=int, default=8000, help="estimated printed flow output budget (default: 8000)")
    taint = sub.add_parser(
        "taint",
        help="track interprocedural taint from sources to sinks",
        description=(
            "Compose function-local taint summaries along resolved CALLS edges to\n"
            "report source-to-sink paths in Python, TypeScript, or JavaScript.\n"
            "Sources, sinks, and sanitizers come from a built-in language spec\n"
            "(python, typescript, javascript) or from --spec JSON. This is static\n"
            "approximation: there is no points-to analysis, heap and fields are\n"
            "approximated, and decorators are transparent."
        ),
        epilog=(
            "Example: codegraph-slicer taint --db graph.sqlite --sink-cwe CWE-78\n"
            "Next: inspect each finding's step path; treat results as review leads, not proofs."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    taint.add_argument("--db", "--database", dest="db", required=True, help="existing indexed SQLite snapshot, opened read-only")
    taint.add_argument("--snapshot", action="store_true", help="explicitly query cached historical bytes without checking source freshness")
    taint.add_argument("--spec", default=None, help="built-in spec name (python, typescript, javascript) or a JSON taint specification merged over that language's defaults")
    taint.add_argument("--from", dest="from_anchor", default=None, help="only findings whose source lies in this anchor")
    taint.add_argument("--sink-cwe", default=None, help="only report findings for this CWE (for example CWE-78)")
    taint.add_argument("--max-depth", type=int, default=4, help="maximum interprocedural hops (default: 4)")
    taint.add_argument("--max-paths", type=int, default=50, help="maximum findings returned (default: 50)")
    taint.add_argument("--format", choices=("json", "markdown"), default="json", help="output representation (default: json)")
    delta = sub.add_parser(""
        "delta",
        help="compare indexed base and head snapshots",
        description=(
            "Compare independently indexed snapshots for static graph, import,\n"
            "call, complexity, and test-selection changes. Selected tests are\n"
            "static evidence only; this command never executes tests. By default,\n"
            "emit a priority-ranked summary within --max-tokens. Use --full to\n"
            "request all details under the same hard budget."
        ),
        epilog=(
            "Example: codegraph-slicer delta --base-db /tmp/base.sqlite --head-db /tmp/head.sqlite --max-tokens 2400\n"
            "Retrieve all detail with --full --max-tokens N. Next: review reported changes and run selected tests separately."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    delta.add_argument("--base-db", required=True, help="existing base snapshot database")
    delta.add_argument("--head-db", required=True, help="existing head snapshot database")
    delta.add_argument(
        "--forbid-import",
        nargs=2,
        action="append",
        default=[],
        metavar=("SOURCE", "TARGET"),
        help="report imports from SOURCE to TARGET prefixes; repeatable (default: none)",
    )
    delta.add_argument("--selected-test", action="append", default=[], help="select a test path for static gap analysis; repeatable, does not run it (default: none)")
    delta.add_argument("--projection", choices=("legacy", "v2"), help="output schema; v2 adds filters and bounded edge samples while preserving filtered totals (default: legacy)")
    delta.add_argument("--anchor", action="append", default=[], help="v2 projection: retain records mentioning this exact symbol or its qualified descendants; repeatable")
    delta.add_argument("--kind", action="append", default=[], help="v2 projection: retain this report category or edge kind (for example CALLS or IMPORTS); repeatable")
    delta.add_argument("--edge-sample-limit", type=int, help="v2 projection: maximum added/removed edge samples per direction (minimum: 1; default: 20)")
    delta.add_argument("--max-tokens", type=int, default=8000, help="estimated compact JSON budget for the delta report (default: 8000)")
    delta.add_argument("--full", action="store_true", help="include the complete raw delta payload, refusing if it exceeds the budget")
    routing = sub.add_parser(
        "route",
        help="compute 4-axis structural difficulty and recommend model tier + slicing workflow",
        description=(
            "Resolve prompt file and symbol anchors against an indexed snapshot and\n"
            "compute D_loc, D_coupling, D_monolith, D_spec, and R_struct in <25 ms."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    routing.add_argument("--db", "--database", dest="db", required=True, help="existing indexed SQLite database")
    routing.add_argument("--snapshot", action="store_true", help="explicitly query cached historical bytes without checking source freshness")
    routing.add_argument("--prompt", required=True, help="task prompt to route against the indexed codegraph")
    for command in (sync, mapping, slicing, impact, flow, delta, routing):  # taint defines --format itself
        command.add_argument("--format", choices=("json", "markdown", "xml", "hybrid"), default="json", help="output representation (default: json)")
    args = parser.parse_args(argv)
    if args.cmd == "delta" and args.edge_sample_limit is not None and args.edge_sample_limit < 1:
        parser.error("--edge-sample-limit must be at least 1")
    if args.cmd == "slice" and args.include_imports and not (args.outline or args.outline_on_overflow):
        parser.error("--include-imports requires --outline or --outline-on-overflow")
    if args.cmd == "slice":
        if args.no_cache and args.refresh_cache:
            parser.error("--no-cache cannot be combined with --refresh-cache")
        if args.db:
            if args.root or args.repo or args.ref is not None or args.source_mode != "auto":
                parser.error("--db cannot be combined with --root, --repo, --ref, or --source-mode")
            if args.cache_dir or args.no_cache or args.refresh_cache:
                parser.error("--db cannot be combined with --cache-dir, --no-cache, or --refresh-cache")
        else:
            if args.source_mode == "local" and not args.root:
                parser.error("--source-mode local requires --root")
            if args.source_mode == "remote" and not args.repo:
                parser.error("--source-mode remote requires --repo")
    opening_db = True
    opening_db_path = None
    try:
        with ExitStack() as stack:
            if args.cmd == "delta":
                has_v2_options = bool(args.anchor) or bool(args.kind) or args.edge_sample_limit is not None
                if args.projection == "legacy" and has_v2_options:
                    parser.error("v2 filters require --projection v2")
                use_v2 = args.projection == "v2" or (
                    args.projection is None and has_v2_options
                )
                if args.full and use_v2:
                    parser.error("--full cannot be combined with the v2 projection or its filters")
                opening_db_path = str(Path(args.base_db).resolve())
                base = stack.enter_context(GraphStore(args.base_db, readonly=True))
                opening_db_path = str(Path(args.head_db).resolve())
                head = stack.enter_context(GraphStore(args.head_db, readonly=True))
                opening_db = False
                result = compute_delta(
                    base, head, args.forbid_import, selected_tests=args.selected_test,
                    _earliest_edge_lines=use_v2,
                )
                render_budget = _render_budget_estimator(args.format)
                if use_v2:
                    result = project_delta_v2(
                        result, args.max_tokens, anchors=args.anchor, kinds=args.kind,
                        edge_sample_limit=(
                            20 if args.edge_sample_limit is None else args.edge_sample_limit
                        ),
                        selected_tests=bool(args.selected_test),
                        render_estimator=render_budget,
                    )
                else:
                    result = summarize_delta(
                        result, args.max_tokens, full=args.full,
                        selected_tests=bool(args.selected_test),
                        render_estimator=render_budget,
                    )
            elif args.cmd == "slice" and (args.root or args.repo) and not args.db:
                from .lazy_slicer import lazy_slice_context, lazy_slice_outline
                from .source_provider import (
                    BlobCache,
                    GitHubCliProvider,
                    LocalGitProvider,
                    NoOpCache,
                    parse_github_repo,
                )

                def _make_remote_provider() -> GitHubCliProvider:
                    cache = NoOpCache() if args.no_cache else BlobCache(args.cache_dir)
                    return GitHubCliProvider(
                        args.repo,
                        ref=args.ref or "HEAD",
                        cache=cache,
                        refresh_cache=args.refresh_cache,
                    )

                provider = None
                if args.source_mode == "remote":
                    provider = _make_remote_provider()
                elif args.source_mode == "local":
                    local = LocalGitProvider(args.root, ref=args.ref)
                    if args.repo:
                        expected_repo = parse_github_repo(args.repo)
                        origin_repo = local.origin_github_repo()
                        if origin_repo is None:
                            raise CodeGraphError(
                                f"--root {args.root} has no verifiable GitHub origin matching "
                                f"{expected_repo[0]}/{expected_repo[1]}"
                            )
                        if origin_repo != expected_repo:
                            raise CodeGraphError(
                                f"--root {args.root} origin {origin_repo[0]}/{origin_repo[1]} "
                                f"does not match --repo {expected_repo[0]}/{expected_repo[1]}"
                            )
                    provider = local
                elif args.repo:
                    if args.root and Path(args.root).is_dir():
                        expected_repo = parse_github_repo(args.repo)
                        origin_repo = LocalGitProvider(args.root).origin_github_repo()
                        if origin_repo is None:
                            provider = _make_remote_provider()
                        elif origin_repo != expected_repo:
                            raise CodeGraphError(
                                f"--root {args.root} origin {origin_repo[0]}/{origin_repo[1]} "
                                f"does not match --repo {expected_repo[0]}/{expected_repo[1]}; "
                                "pass --source-mode remote to slice from GitHub"
                            )
                        else:
                            provider = LocalGitProvider(args.root, ref=args.ref)
                    else:
                        provider = _make_remote_provider()
                else:
                    provider = LocalGitProvider(args.root, ref=args.ref)

                opening_db = False
                if args.outline:
                    result = lazy_slice_outline(
                        args.root,
                        args.anchors,
                        args.max_tokens,
                        include_imports=args.include_imports,
                        max_files=args.max_files,
                        max_hops=args.max_hops,
                        include_callers=not args.no_callers,
                        render_estimator=_render_budget_estimator(args.format),
                        provider=provider,
                    )
                else:
                    try:
                        result = lazy_slice_context(
                            args.root,
                            args.anchors,
                            args.max_tokens,
                            args.include_callee_bodies,
                            max_files=args.max_files,
                            max_hops=args.max_hops,
                            include_callers=not args.no_callers,
                            render_estimator=_render_budget_estimator(args.format),
                            target_mode=args.target_mode,
                            dedup_session=args.dedup_session_id or args.dedup_session,
                            contracts=True if args.contracts else None,
                            provider=provider,
                        )
                    except RequiredAnchorOverflow as full_overflow:
                        if not args.outline_on_overflow:
                            raise
                        try:
                            result = lazy_slice_outline(
                                args.root,
                                args.anchors,
                                args.max_tokens,
                                include_imports=args.include_imports,
                                max_files=args.max_files,
                                max_hops=args.max_hops,
                                include_callers=not args.no_callers,
                                render_estimator=_render_budget_estimator(args.format),
                                provider=provider,
                            )
                        except RequiredAnchorOverflow:
                            raise full_overflow
            else:
                if args.cmd == "slice" and not args.db:
                    raise CodeGraphError("slice requires --db, --root, or --repo")
                opening_db_path = str(Path(args.db).resolve())
                if args.cmd != "sync":
                    store = stack.enter_context(GraphStore(args.db, readonly=True))
                    stack.enter_context(store.read_snapshot())
                opening_db = False
                if args.cmd == "sync":
                    skip_unparseable = _sync_skip_unparseable(args)
                    result = sync_atomically(args.db, lambda store: (
                        store.sync_git_tree(args.root, args.revision, skip_unparseable=skip_unparseable, scope=args.scope)
                        if args.revision is not None
                        else store.sync_workspace(args.root, skip_unparseable=skip_unparseable, scope=args.scope)
                    ))
                elif args.cmd == "map":
                    if not args.snapshot:
                        store.assert_fresh()
                    recommendation = _scale_recommendation(store) if args.recommend_workflow else None
                    render_estimator = (
                        _scale_render_estimator(args.format, recommendation) if recommendation else
                        _render_budget_estimator(args.format, _OutlineMarkdownEstimator() if args.outline else _MapMarkdownEstimator())
                    )
                    if args.outline:
                        result = build_repo_outline(store, args.seed, args.max_tokens, render_estimator=render_estimator)
                    else:
                        result = build_repo_map(store, args.seed, args.max_tokens, render_estimator=render_estimator)
                    if recommendation:
                        result["scale_recommendation"] = recommendation
                elif args.cmd == "flow":
                    if not args.snapshot:
                        store.assert_fresh()
                    result = query_flow(
                        store, args.anchor, variable=args.variable, line=args.line,
                        direction=args.direction, include_control=not args.data_only,
                        max_tokens=(2**63 - 1) if args.compact else args.max_tokens,
                        render_estimator=(
                            (lambda candidate: rendered_tokens(_markdown(candidate)))
                            if args.format == "markdown"
                            else (lambda candidate: rendered_tokens(_xml(candidate, hybrid=(args.format == "hybrid"))))
                            if args.format in ("xml", "hybrid")
                            else (lambda candidate: rendered_tokens(json.dumps(
                                candidate, ensure_ascii=False, separators=(",", ":")
                            )))
                        ),
                    )
                    if args.compact:
                        result = compact_flow_result(
                            result,
                            (
                                (lambda candidate: rendered_tokens(_markdown(candidate)))
                                if args.format == "markdown"
                                else (lambda candidate: rendered_tokens(_xml(candidate, hybrid=(args.format == "hybrid"))))
                                if args.format in ("xml", "hybrid")
                                else (lambda candidate: rendered_tokens(json.dumps(
                                    candidate, ensure_ascii=False, separators=(",", ":")
                                )))
                            ),
                        )
                elif args.cmd == "taint":
                    if not args.snapshot:
                        store.assert_fresh()
                    result = query_taint(
                        store, spec=args.spec, from_anchor=args.from_anchor,
                        sink_cwe=args.sink_cwe, max_depth=args.max_depth,
                        max_paths=args.max_paths,
                    )
                elif args.cmd == "impact":
                    if not args.snapshot:
                        store.assert_fresh()
                    result = query_call_impact(
                        store, args.anchor,
                        max_depth=args.max_depth,
                        max_nodes=args.max_nodes,
                        unknown_boundary_limit=args.unknown_boundaries,
                        max_tokens=args.max_tokens, database=args.db, output_format=args.format,
                        render_estimator=_render_budget_estimator(args.format),
                    )
                elif args.cmd == "route":
                    if not args.snapshot:
                        store.assert_fresh()
                    from .router import route_prompt

                    result = route_prompt(store, args.prompt)
                else:
                    if not args.snapshot:
                        store.assert_fresh()
                    if args.outline:
                        result = build_slice_outline(
                            store, args.anchors, args.max_tokens,
                            include_imports=args.include_imports,
                            render_estimator=_render_budget_estimator(args.format),
                        )
                    else:
                        try:
                            result = slice_context(
                                store, args.anchors, args.max_tokens, args.include_callee_bodies,
                                database=args.db,
                                render_estimator=_render_budget_estimator(args.format),
                                target_mode=args.target_mode,
                                dedup_session=args.dedup_session_id or args.dedup_session,
                                contracts=True if args.contracts else None,
                                no_coverage=args.no_coverage,
                            )
                        except RequiredAnchorOverflow as full_overflow:
                            if not getattr(args, "outline_on_overflow", False):
                                raise
                            try:
                                result = build_slice_outline(
                                    store, args.anchors, args.max_tokens,
                                    include_imports=args.include_imports,
                                    render_estimator=_render_budget_estimator(args.format),
                                )
                            except RequiredAnchorOverflow:
                                raise full_overflow
        if args.cmd == "taint":
            rendered = (
                render_taint_markdown(result)
                if args.format == "markdown"
                else json.dumps(result.to_dict(), ensure_ascii=False, separators=(",", ":"))
            )
        elif args.format == "markdown":
            rendered = _markdown(result)
        elif args.format in ("xml", "hybrid"):
            rendered = _xml(result, hybrid=(args.format == "hybrid"))
        else:
            rendered = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        if args.cmd in ("map", "slice", "impact", "flow", "delta") and rendered_tokens(rendered) > args.max_tokens:
            from .slicer import InvalidBudgetError
            if args.cmd == "flow":
                label = "printed flow output"
            elif args.format == "markdown":
                label = "rendered Markdown"
            elif args.format in ("xml", "hybrid"):
                label = "rendered XML"
            else:
                label = "printed JSON"
            raise InvalidBudgetError(f"{label} exceeds budget {args.max_tokens}")
        print(rendered)
        return 0
    except (CodeGraphError, OSError, sqlite3.Error) as exc:
        message = f"codegraph-slicer: {type(exc).__name__}: {exc}\n"
        hints = []
        if (isinstance(exc, StaleSnapshotError)
                and str(exc).startswith("snapshot is stale: Python source differs at ")):
            hints.append(
                "hint: for symbols you did not edit, add --snapshot to read the indexed bytes; "
                "re-run sync for symbols you edited"
            )
        elif isinstance(exc, CodeGraphParseError):
            hints.append(
                "hint: re-run sync with --skip-unparseable to skip legacy or unparseable files"
            )
            _append_sync_parse_hint(hints, args)
        elif isinstance(exc, AnchorNotFoundError):
            exact_leaf = getattr(exc, "exact_leaf_match", "")
            missing_sym = getattr(exc, "missing_symbol_name", "")
            nearest = list(getattr(exc, "nearest_anchors", []))
            if exact_leaf:
                hints.append(f"hint: did you mean: {exact_leaf}")
                hints.extend(
                    f"hint: nearest anchor: {anchor}"
                    for anchor in nearest
                    if anchor != exact_leaf
                )
            else:
                hints.extend(f"hint: nearest anchor: {anchor}" for anchor in nearest)
                if missing_sym:
                    hints.append(f"hint: no symbol named {missing_sym} in any module")
                revision = getattr(exc, "snapshot_revision", "")
                if revision and not missing_sym:
                    hints.append(
                        f"hint: a symbol added on a branch is absent from a base-commit DB (recorded commit: {revision}); query a snapshot containing that symbol"
                    )
        elif isinstance(exc, RequiredAnchorOverflow) and (
                needed := re.search(r"needs? (\d+) tokens", str(exc))):
            rerun = []
            skip = False
            for token in sys.argv[1:] if argv is None else argv:
                if skip:
                    skip = False
                elif token == "--max-tokens":
                    skip = True
                elif not token.startswith("--max-tokens="):
                    rerun.append(token)
            hints.append("rerun: " + shlex.join(["codegraph-slicer", *rerun, "--max-tokens", needed[1]]))
        elif isinstance(exc, FlowQueryError) and getattr(exc, "observed_lines", []):
            hints.append("hint: observed def/use lines for this variable in the selected function: " + ", ".join(map(str, exc.observed_lines)))
        elif isinstance(exc, UnsupportedFlowError) and args.cmd == "flow":
            hints.append("hint: use slice for this function")
        elif (isinstance(exc, sqlite3.OperationalError) and opening_db
              and str(exc) == "unable to open database file"):
            db_path = Path(opening_db_path)
            try:
                try:
                    db_path.stat()
                    exists = True
                except (FileNotFoundError, NotADirectoryError):
                    exists = False
                try:
                    parent_mode = db_path.parent.stat().st_mode
                except (FileNotFoundError, NotADirectoryError):
                    parent_writable = False
                else:
                    parent_writable = stat.S_ISDIR(parent_mode) and os.access(db_path.parent, os.W_OK)
            except OSError:
                pass
            else:
                hints.append(f"hint: database {opening_db_path}; exists={exists}, parent_writable={parent_writable}")
        parser.exit(2, message + "".join(line + "\n" for line in hints))
