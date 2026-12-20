"""Scoring tests for the OWASP BenchmarkPython harness.

These tests exercise the pure functions in ``bench/owasp_python.py`` with fake
rows and fake findings. They must never need a benchmark checkout or network.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

BENCH = Path(__file__).resolve().parent.parent / "bench" / "owasp_python.py"


def _load():
    spec = importlib.util.spec_from_file_location("bench_owasp_python", BENCH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


bench = _load()


def _case(name, category, expected, cwe):
    return bench.ExpectedCase(name=name, category=category, expected=expected, cwe=cwe)


def test_parse_expected_skips_comments_and_blanks():
    cases = bench.parse_expected([
        "# test name, category, real vulnerability, cwe, Benchmark version: 0.1\n",
        "\n",
        "BenchmarkTest00001,pathtraver,true,22\n",
        "BenchmarkTest00002,weakrand,false,330\n",
    ])
    assert cases == [
        _case("BenchmarkTest00001", "pathtraver", True, 22),
        _case("BenchmarkTest00002", "weakrand", False, 330),
    ]


def test_parse_expected_rejects_malformed_rows():
    with pytest.raises(ValueError):
        bench.parse_expected(["BenchmarkTest00001,pathtraver,maybe,22\n"])
    with pytest.raises(ValueError):
        bench.parse_expected(["BenchmarkTest00001,pathtraver,true\n"])


def test_parse_cwe_accepts_both_report_and_csv_forms():
    assert bench.parse_cwe(22) == 22
    assert bench.parse_cwe("22") == 22
    assert bench.parse_cwe("CWE-78") == 78
    assert bench.parse_cwe("cwe_502") == 502


def test_cwe_94_and_95_are_the_same_weakness():
    assert bench.cwe_matches("CWE-95", 94)
    assert bench.cwe_matches("CWE-94", 95)
    assert bench.cwe_matches("CWE-95", 95)
    assert not bench.cwe_matches("CWE-78", 94)


def test_score_cases_counts_tp_fn_fp_tn():
    cases = [
        _case("BenchmarkTest00001", "cmdi", True, 78),   # TP
        _case("BenchmarkTest00002", "cmdi", True, 78),   # FN
        _case("BenchmarkTest00003", "cmdi", False, 78),  # FP
        _case("BenchmarkTest00004", "cmdi", False, 78),  # TN
    ]
    findings = {
        "BenchmarkTest00001": [78],
        "BenchmarkTest00003": [78],
    }
    outcomes = bench.score_cases(cases, findings)
    assert [outcome.flagged for outcome in outcomes] == [True, False, True, False]

    totals = bench.aggregate(outcomes)
    assert (totals["tp"], totals["fn"], totals["fp"], totals["tn"]) == (1, 1, 1, 1)
    assert totals["tpr"] == pytest.approx(0.5)
    assert totals["fpr"] == pytest.approx(0.5)
    assert totals["score"] == pytest.approx(0.0)


def test_finding_of_wrong_cwe_does_not_flag_a_case():
    cases = [_case("BenchmarkTest00001", "sqli", True, 89)]
    outcomes = bench.score_cases(cases, {"BenchmarkTest00001": [78]})
    assert outcomes[0].flagged is False
    assert outcomes[0].finding_cwes == (78,)


def test_codeinj_case_flagged_by_cwe_95_finding():
    cases = [_case("BenchmarkTest00073", "codeinj", True, 94)]
    outcomes = bench.score_cases(cases, {"BenchmarkTest00073": [95]})
    assert outcomes[0].flagged is True
    assert bench.aggregate(outcomes)["tp"] == 1


def test_out_of_scope_categories_are_not_scored():
    cases = [
        _case("BenchmarkTest00001", "cmdi", True, 78),
        _case("BenchmarkTest00002", "weakrand", True, 330),
        _case("BenchmarkTest00003", "hash", False, 328),
    ]
    outcomes = bench.score_cases(cases, {})
    assert [outcome.test for outcome in outcomes] == ["BenchmarkTest00001"]
    assert bench.aggregate(outcomes)["fn"] == 1
    assert bench.not_modeled_breakdown(cases) == [
        {"category": "hash", "cases": 1},
        {"category": "weakrand", "cases": 1},
    ]


def test_attribute_uses_sink_file_then_source_file():
    known = {
        "BenchmarkTest00001": _case("BenchmarkTest00001", "sqli", True, 89),
        "BenchmarkTest00002": _case("BenchmarkTest00002", "sqli", True, 89),
    }
    sink_match = bench.FindingRecord(
        cwe=89, source_file="helpers/utils.py",
        sink_file="testcode/BenchmarkTest00001.py",
    )
    source_fallback = bench.FindingRecord(
        cwe=89, source_file="testcode/BenchmarkTest00002.py",
        sink_file="helpers/db_sqlite.py",
    )
    nowhere = bench.FindingRecord(
        cwe=89, source_file="helpers/utils.py", sink_file="helpers/db_sqlite.py",
    )
    assert bench.attribute_case(sink_match, known) == "BenchmarkTest00001"
    assert bench.attribute_case(source_fallback, known) == "BenchmarkTest00002"
    assert bench.attribute_case(nowhere, known) is None


def test_case_name_from_path_ignores_non_case_files():
    assert bench.case_name_from_path("testcode/BenchmarkTest01230.py") == "BenchmarkTest01230"
    assert bench.case_name_from_path("helpers/utils.py") is None
    assert bench.case_name_from_path("") is None


def test_group_findings_and_unattributed_count():
    known = {"BenchmarkTest00001": _case("BenchmarkTest00001", "xss", True, 79)}
    findings = [
        bench.FindingRecord(cwe=79, source_file="testcode/BenchmarkTest00001.py",
                            sink_file="testcode/BenchmarkTest00001.py"),
        bench.FindingRecord(cwe=79, source_file="helpers/utils.py", sink_file="helpers/utils.py"),
    ]
    grouped = bench.group_findings_by_case(findings, known)
    assert grouped == {"BenchmarkTest00001": [79]}
    assert bench.unattributed_findings(findings, known) == 1


def test_cross_category_findings_counts_mismatched_cwes():
    cases = [
        _case("BenchmarkTest00001", "sqli", True, 89),
        _case("BenchmarkTest00002", "sqli", False, 89),
    ]
    findings = {
        "BenchmarkTest00001": [89, 78],   # one matches, one is noise
        "BenchmarkTest00002": [78],       # noise on a safe case
    }
    assert bench.cross_category_findings(cases, findings) == 2


def test_aggregate_handles_empty_category():
    totals = bench.aggregate([])
    assert (totals["tp"], totals["fn"], totals["fp"], totals["tn"]) == (0, 0, 0, 0)
    assert totals["score"] == 0.0


def test_category_breakdown_covers_every_in_scope_category():
    outcomes = bench.score_cases(
        [_case("BenchmarkTest00001", "cmdi", True, 78)],
        {"BenchmarkTest00001": [78]},
    )
    rows = bench.category_breakdown(outcomes)
    assert [row["category"] for row in rows] == [name for name, _ in bench.IN_SCOPE]
    cmdi = rows[0]
    assert (cmdi["cases"], cmdi["tp"], cmdi["score"]) == (1, 1, 1.0)
    assert rows[1]["cases"] == 0
