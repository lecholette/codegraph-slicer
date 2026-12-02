"""ATDD & Red-First tests for [LPR-408] Deterministic <2ms Reversible Tool-Output
Compactor & KV-Prefix Canonicalizer.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from codegraph_slicer.cli import main
from codegraph_slicer.output_compactor import (
    canonicalize_kv_prefix_text,
    compact_tool_output,
    restore_tool_output,
)


def test_compactor_fails_closed_on_invalid_utf8_and_nul_bytes() -> None:
    with pytest.raises(ValueError, match="NUL byte"):
        compact_tool_output(b"tests/test_ok.py::test_a PASSED\n\x00corrupt\n")
    with pytest.raises(ValueError, match="NUL byte"):
        compact_tool_output("line1\n\x00line2")
    with pytest.raises(ValueError, match="invalid UTF-8"):
        compact_tool_output(b"header\n\xff\xfe\xfd\n")


def test_compactor_collapses_homogeneous_json_arrays_and_preserves_failure_lines_verbatim() -> None:
    records = [
        {"id": i, "module": f"pkg.mod_{i:03d}", "ok": True, "ms": 1.25}
        for i in range(40)
    ]
    protected_lines = [
        "FAILED tests/test_auth.py::test_token - AssertionError: bad sig",
        "ERROR at setup of test_db_migration",
        "Traceback (most recent call last):",
        '  File "pkg/auth.py", line 42, in verify_sig',
        "AssertionError: signature digest mismatch",
        "E       assert 401 == 200",
        "Caused by: java.lang.IllegalStateException: pool closed",
        "TypeError: Cannot read properties of undefined (reading 'id')",
        "[DM004] Silent None fallback prohibited in L2 model",
        "[SM002] Unchecked state transition in worker",
        "[ER001] Swallowed exception boundary",
        "[EC003] Empty collection edge case unguarded",
        "[SEC001] Unpinned webhook egress address",
    ]
    pass_lines = [
        f"tests/test_suite.py::test_item_{i:03d} PASSED [ {min(99, i * 2):2d}%]"
        for i in range(30)
    ]
    setup_lines = [f"SETUP    S fixture_{i:02d}" for i in range(12)]

    raw = (
        "\n".join(setup_lines)
        + "\n"
        + "\n".join(pass_lines)
        + "\n"
        + json.dumps(records)
        + "\n"
        + "\n".join(protected_lines)
        + "\n"
    )
    compacted = compact_tool_output(raw, max_pass_exemplars=3, max_array_exemplars=3)

    for exact_line in protected_lines:
        assert exact_line in compacted

    assert "[collapsed 9 repetitive PASSED/setup lines]" in compacted
    assert "[collapsed 27 repetitive PASSED/setup lines]" in compacted

    json_line = next(
        ln for ln in compacted.splitlines() if '"__compacted_array__"' in ln
    )
    parsed = json.loads(json_line)["__compacted_array__"]
    assert parsed["total_count"] == 40
    assert parsed["omitted_count"] == 34
    assert parsed["schema"] == {
        "id": "int",
        "module": "str",
        "ms": "float",
        "ok": "bool",
    }
    assert [r["id"] for r in parsed["head"]] == [0, 1, 2]
    assert [r["id"] for r in parsed["tail"]] == [37, 38, 39]


def test_canonicalize_kv_prefix_text_normalizes_volatile_tokens_preserving_assertion_hex() -> None:
    run1 = (
        "rootdir: /tmp/pytest-of-alice/pytest-101/test_worker0\n"
        "started at 2026-12-01T18:42:44Z\n"
        "fixture=<Connection object at 0x7f8a1234abcd>\n"
        "E       assert mask == 0xdeadbeef01\n"
        "============================== 14 passed in 0.42s ==============================\n"
    )
    run2 = (
        "rootdir: /tmp/pytest-of-bob/pytest-9876/test_worker0\n"
        "started at 2026-12-02T09:15:02.991234+00:00\n"
        "fixture=<Connection object at 0x7ffd99887766>\n"
        "E       assert mask == 0xdeadbeef01\n"
        "============================== 14 passed in 9.87s ==============================\n"
    )
    c1 = canonicalize_kv_prefix_text(run1)
    c2 = canonicalize_kv_prefix_text(run2)
    expected_canonical = (
        "rootdir: /tmp/pytest-<RUN>/test_worker0\n"
        "started at <ISO_TS>\n"
        "fixture=<Connection object at 0x<ADDR>>\n"
        "E       assert mask == 0xdeadbeef01\n"
        "============================== 14 passed in <DUR>s ==============================\n"
    )
    assert c1 == expected_canonical
    assert c2 == expected_canonical


def test_cas_roundtrip_and_tamper_fail_closed_and_cli_compact_output(
    tmp_path: Path, capsys
) -> None:
    cas_dir = tmp_path / "cas"
    raw_text = (
        "\n".join(f"tests/test_x.py::test_{i:03d} PASSED [ 50%]" for i in range(25))
        + "\nFAILED tests/test_x.py::test_bad - ValueError: boom in 1.23s\n"
    )
    raw_bytes = raw_text.encode("utf-8")
    expected_sha = hashlib.sha256(raw_bytes).hexdigest()

    compacted = compact_tool_output(raw_bytes, cas_dir=cas_dir)
    assert f"[cas_sha256={expected_sha} bytes={len(raw_bytes)}]" in compacted
    blob_file = cas_dir / f"{expected_sha}.raw"
    assert blob_file.read_bytes() == raw_bytes
    assert restore_tool_output(cas_dir, expected_sha) == raw_text

    # CLI --input-file + --cas-dir + --canonicalize-kv and CLI --restore
    in_file = tmp_path / "raw_pytest.log"
    in_file.write_bytes(raw_bytes)
    cli_cas = tmp_path / "cli_cas"
    assert (
        main(
            [
                "compact-output",
                "--input-file",
                str(in_file),
                "--cas-dir",
                str(cli_cas),
                "--canonicalize-kv",
            ]
        )
        == 0
    )
    cli_out = capsys.readouterr().out
    assert f"[cas_sha256={expected_sha} bytes={len(raw_bytes)}]" in cli_out
    assert "in <DUR>s" in cli_out

    assert (
        main(["compact-output", "--cas-dir", str(cli_cas), "--restore", expected_sha])
        == 0
    )
    restored_cli = capsys.readouterr().out
    assert restored_cli == raw_text

    # Corrupt CAS bytes -> fail closed with ValueError on hash mismatch
    corrupted = bytearray(blob_file.read_bytes())
    corrupted[0] ^= 0x01
    blob_file.write_bytes(bytes(corrupted))
    with pytest.raises(ValueError, match="CAS sha256 mismatch"):
        restore_tool_output(cas_dir, expected_sha)

    with pytest.raises(ValueError, match="invalid sha256"):
        restore_tool_output(cas_dir, "../outside")


def test_64kb_synthetic_pytest_and_json_compaction_ratio_and_invariants(
    tmp_path: Path,
) -> None:
    pass_block = "\n".join(
        f"tests/unit/test_module_{i // 20:02d}.py::test_behavior_{i:04d} PASSED [ {(i * 100) // 600:2d}%]"
        for i in range(600)
    )
    json_items = [
        {
            "symbol": f"pkg.service_{i:03d}:Handler.process",
            "line": i + 10,
            "tokens": 128,
            "cached": True,
        }
        for i in range(320)
    ]
    failure_tail = (
        "=================================== FAILURES ===================================\n"
        "__________________________ test_critical_invariant _____________________________\n"
        "Traceback (most recent call last):\n"
        '  File "/var/tmp/repo/tests/test_inv.py", line 88, in test_critical_invariant\n'
        "    verify_contract(payload)\n"
        "AssertionError: [SEC001] refused unverified payload signature\n"
        "E   AssertionError: expected valid HMAC\n"
        "FAILED tests/test_inv.py::test_critical_invariant - AssertionError\n"
    )
    payload = f"{pass_block}\n{json.dumps(json_items)}\n{failure_tail}"
    raw_bytes = payload.encode("utf-8")
    assert len(raw_bytes) >= 65536

    cas_dir = tmp_path / "bench_cas"
    compacted = compact_tool_output(raw_bytes, cas_dir=cas_dir)
    compacted_bytes = compacted.encode("utf-8")
    compression_ratio = 1.0 - (len(compacted_bytes) / len(raw_bytes))
    assert compression_ratio >= 0.60

    for critical in (
        "Traceback (most recent call last):",
        "AssertionError: [SEC001] refused unverified payload signature",
        "E   AssertionError: expected valid HMAC",
        "FAILED tests/test_inv.py::test_critical_invariant - AssertionError",
    ):
        assert critical in compacted

    expected_sha = hashlib.sha256(raw_bytes).hexdigest()
    assert re.findall(r"\[cas_sha256=([0-9a-f]{64}) bytes=(\d+)\]", compacted) == [
        (expected_sha, str(len(raw_bytes)))
    ]
    assert restore_tool_output(cas_dir, expected_sha).encode("utf-8") == raw_bytes


def test_b1_json_array_retains_lowercase_boolean_and_nonzero_exit_failures() -> None:
    opus_items = [
        {"name": "t10", "status": "failed", "exit_code": 1}
        if i == 10
        else {"name": f"t{i}", "status": "passed", "exit_code": 0}
        for i in range(20)
    ]
    compacted = compact_tool_output(json.dumps(opus_items), cas_dir=None, max_array_exemplars=3)
    summary = json.loads(compacted)["__compacted_array__"]
    assert summary["total_count"] == 20
    assert summary["omitted_count"] == 13
    assert summary["preserved_diagnostics"] == [
        {"name": "t10", "status": "failed", "exit_code": 1}
    ]

    bool_and_http_items = [
        {"id": 8, "passed": False, "timed_out": False, "status_code": 200}
        if i == 8
        else {"id": 11, "passed": True, "timed_out": True, "status_code": 200}
        if i == 11
        else {"id": 14, "passed": True, "timed_out": False, "status_code": 503}
        if i == 14
        else {"id": i, "passed": True, "timed_out": False, "status_code": 200}
        for i in range(20)
    ]
    compacted_flags = compact_tool_output(
        json.dumps(bool_and_http_items), cas_dir=None, max_array_exemplars=3
    )
    flags_summary = json.loads(compacted_flags)["__compacted_array__"]
    assert flags_summary["omitted_count"] == 11
    assert flags_summary["preserved_diagnostics"] == [
        {"id": 8, "passed": False, "timed_out": False, "status_code": 200},
        {"id": 11, "passed": True, "timed_out": True, "status_code": 200},
        {"id": 14, "passed": True, "timed_out": False, "status_code": 503},
    ]


def test_b1_canonicalize_kv_without_structural_collapse_persists_cas_blob(
    tmp_path: Path,
) -> None:
    cas_dir = tmp_path / "kv_only_cas"
    raw_text = (
        "rootdir: /tmp/pytest-of-alice/pytest-77/test_only0\n"
        "============================== 2 passed in 0.42s ==============================\n"
    )
    raw_bytes = raw_text.encode("utf-8")
    expected_sha = hashlib.sha256(raw_bytes).hexdigest()

    compacted = compact_tool_output(
        raw_bytes, cas_dir=cas_dir, max_pass_exemplars=3, canonicalize_kv=True
    )
    assert "/tmp/pytest-<RUN>/test_only0" in compacted
    assert "2 passed in <DUR>s" in compacted
    assert re.findall(r"\[cas_sha256=([0-9a-f]{64}) bytes=(\d+)\]", compacted) == [
        (expected_sha, str(len(raw_bytes)))
    ]
    assert restore_tool_output(cas_dir, expected_sha) == raw_text
