"""Whole-prompt lexical ranking (`prompt_rank`) and the router's frequency-ordered prompt keywords."""
from __future__ import annotations

from pathlib import Path

from codegraph_slicer import GraphStore
from codegraph_slicer.prompt_rank import prompt_term_weights, rank_prompt_targets, stem
from codegraph_slicer.router import extract_prompt_signals

# 30+ distinct words, each said once, ahead of the spec: the shape of an agent harness preamble.
PREAMBLE = (
    "You are working in a large multi package enterprise monorepo with many services. Start from the entrypoint "
    "and trace the active call graph, helper modules and classes. Work strictly inside the current directory, "
    "keep commits small, verify behaviour directly, avoid spawning sub agents, then report back clearly.\n\n"
)
SPEC = (
    "# Task\nInvoice lines must render the tax rules for each region. Invoice totals include tax. "
    "When an invoice has no lines, render an empty invoice and skip the tax rules.\n"
)


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _ranked(root: Path, prompt: str) -> list[str]:
    with GraphStore(root / "graph.sqlite") as store:
        store.sync_workspace(root)
        return [t.file_path for t in rank_prompt_targets(store, prompt)]


def test_router_keywords_keep_repeated_spec_terms_behind_a_long_preamble() -> None:
    keywords = extract_prompt_signals(PREAMBLE + SPEC).keywords
    assert len(keywords) == 24
    assert {"invoice", "tax", "rules", "lines"} <= set(keywords)


def test_rank_surfaces_spec_files_not_preamble_files(tmp_path: Path) -> None:
    _write(tmp_path, "app/cli/main.py", "from billing.invoice_renderer import render_invoice\n\n\ndef main():\n    return render_invoice([])\n")
    _write(
        tmp_path,
        "billing/invoice_renderer.py",
        "from billing.tax_rules import apply_tax_rules\n\n\n"
        "def render_invoice(lines):\n    return [apply_tax_rules(line) for line in lines]\n",
    )
    _write(tmp_path, "billing/tax_rules.py", "def apply_tax_rules(line):\n    return line\n")
    _write(
        tmp_path,
        "ops/large_package_workspace.py",
        "def trace_active_call_graph():\n    return 'working monorepo services helper modules'\n\n\n"
        "def verify_behaviour_directly():\n    return None\n",
    )
    # The decoy matches eight preamble words once each; the renderer matches the two words the spec repeats.
    ranked = _ranked(tmp_path, PREAMBLE + SPEC)
    assert ranked[0] == "billing/invoice_renderer.py"
    assert "billing/tax_rules.py" in ranked


def test_files_that_call_other_prod_files_outrank_equal_leaf_files(tmp_path: Path) -> None:
    # Same file name and symbol name in both packages; only beta's report calls into another prod file.
    _write(tmp_path, "alpha/report.py", "def build_report(rows):\n    return list(rows)\n")
    _write(
        tmp_path,
        "beta/report.py",
        "from util.helpers import normalize\n\n\ndef build_report(rows):\n    return normalize(rows)\n",
    )
    _write(tmp_path, "util/helpers.py", "def normalize(rows):\n    return sorted(rows)\n")
    ranked = _ranked(tmp_path, "Fix build_report dropping rows from the report")
    assert ranked[:2] == ["beta/report.py", "alpha/report.py"]


def test_example_and_legacy_copies_rank_below_the_live_file(tmp_path: Path) -> None:
    body = "def parse_header(raw):\n    return raw.strip()\n"
    _write(tmp_path, "examples/headers/header_parser.py", body)
    _write(tmp_path, "lib/header_parser.py", body)
    assert _ranked(tmp_path, "Fix parse_header trimming the header value")[0] == "lib/header_parser.py"


def test_code_shaped_identifier_matches_file_text_that_is_not_a_symbol(tmp_path: Path) -> None:
    _write(tmp_path, "conf/defaults.py", "SETTINGS = {\"max_retry_budget\": 3}\n")
    _write(tmp_path, "net/client.py", "def send(request):\n    return request\n")
    assert "conf/defaults.py" in _ranked(tmp_path, "Raise max_retry_budget to five")


def test_terms_shared_by_most_files_do_not_rank_a_file(tmp_path: Path) -> None:
    _write(tmp_path, "shop/pricing.py", "def bulk_discount(amount):\n    return amount * 0.9\n")
    _write(tmp_path, "shop/shipping.py", "def shipping_cost(weight):\n    return weight * 2\n")
    _write(tmp_path, "tests/test_pricing.py", "from shop.pricing import bulk_discount\n\n\ndef test_bulk():\n    assert bulk_discount(10)\n")
    assert _ranked(tmp_path, "In the shop package, fix the bulk discount for the shop") == ["shop/pricing.py"]


def test_fenced_examples_weigh_less_than_prose() -> None:
    weights = prompt_term_weights('Update the ledger.\n```json\n{"widget": 1, "widget": 2, "widget": 3}\n```\n')
    assert weights[stem("widget")] < weights[stem("ledger")]


def test_stem_conflates_role_noun_variants() -> None:
    assert stem("validator") == stem("validation") == stem("validate") == stem("validators")
    assert stem("orchestrator") == stem("orchestration")
    assert stem("handler") == stem("handlers") == stem("handle")
