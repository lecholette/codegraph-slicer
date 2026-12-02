"""Deterministic <2ms reversible tool-output compactor and KV-prefix canonicalizer."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_FAST_PROTECTED_RE = re.compile(
    r"FAILED|ERROR|Traceback|AssertionError|\[(?:DM|SM|ER|EC|SEC)00|Caused by:"
    r"|Error:|Exception:|^\s*E   |^\s+at\s+\S+|^\s*File\s+\"[^\"]+\",\s+line\s+\d+",
    re.MULTILINE,
)

_PROTECTED_LINE_RE = re.compile(
    r"(?:^\s*E   "
    r"|\b[A-Za-z_][\w$.]*(?:Error|Exception):"
    r"|^\s*Caused by:"
    r"|^\s+at\s+\S+"
    r"|^\s*File\s+\"[^\"]+\",\s+line\s+\d+)"
)

_PASSED_TAIL_RE = re.compile(r"::\S+\s+PASSED(?:\s+\[\s*\d+%\])?\s*$")
_DOT_PROGRESS_RE = re.compile(r"^\.{4,}(?:\s+\[\s*\d+%\])?\s*$")
_SETUP_LINE_RE = re.compile(r"^\s*(?:SETUP|TEARDOWN)\s+[SMFC]\s+\S+")

_FAILURE_SECTION_START_RE = re.compile(r"^={5,}\s*(?:FAILURES|ERRORS)\s*={5,}\s*$")
_SECTION_BOUNDARY_RE = re.compile(
    r"^={5,}\s*(?:short test summary info|[\d]+ (?:passed|failed|error|skipped|xfailed).*)\s*={5,}\s*$"
)

_PYTEST_TMP_RE = re.compile(r"(?:(?:/private)?/tmp(?:/pytest)?)/pytest-of-[^/\s]+/pytest-\d+")
_ISO_TS_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})\b"
)
_DURATION_RE = re.compile(r"\bin \d+(?:\.\d+)?s\b")
_HEX_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]{8,16}\b")
_ASSERTION_LINE_RE = re.compile(r"(?:^\s*(?:E\s{2,}|>\s+|assert\b)|AssertionError)")


def _decode_strict_utf8(raw_bytes_or_str: bytes | bytearray | memoryview | str) -> tuple[bytes, str]:
    if isinstance(raw_bytes_or_str, (bytes, bytearray, memoryview)):
        raw_bytes = bytes(raw_bytes_or_str)
        if b"\x00" in raw_bytes:
            raise ValueError("NUL byte encountered in binary stream; refusing compaction")
        try:
            text = raw_bytes.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise ValueError(f"invalid UTF-8 tool output: {exc}") from exc
        return raw_bytes, text
    if isinstance(raw_bytes_or_str, str):
        if "\x00" in raw_bytes_or_str:
            raise ValueError("NUL byte encountered in binary stream; refusing compaction")
        try:
            raw_bytes = raw_bytes_or_str.encode("utf-8", errors="strict")
        except UnicodeEncodeError as exc:
            raise ValueError(f"invalid UTF-8 tool output: {exc}") from exc
        return raw_bytes, raw_bytes_or_str
    raise TypeError("raw_bytes_or_str must be bytes or str")


def _is_protected_line(line: str) -> bool:
    if (
        "FAILED" in line
        or "ERROR" in line
        or "Traceback" in line
        or "AssertionError" in line
        or "Caused by:" in line
    ):
        return True
    if "[" in line and (
        "[DM00" in line
        or "[SM00" in line
        or "[ER00" in line
        or "[EC00" in line
        or "[SEC00" in line
    ):
        return True
    if (
        "E   " in line
        or "Error:" in line
        or "Exception:" in line
        or 'File "' in line
        or (line[:1] in (" ", "\t") and "at " in line)
    ):
        return _PROTECTED_LINE_RE.search(line) is not None
    return False


def _is_passed_line(line: str) -> bool:
    if "PASSED" in line:
        if "::" in line and _PASSED_TAIL_RE.search(line) is not None:
            return True
        if line.startswith("PASSED "):
            return True
    if line.startswith("...."):
        return _DOT_PROGRESS_RE.match(line) is not None
    return False


_JSON_ALERT_STR_RE = re.compile(
    r"fail|err|violat|block|panic|crash|timeout|timed_out|traceback|assert|exception"
    r"|\[(?:dm|sm|er|ec|sec)|caused by:",
    re.IGNORECASE,
)
_JSON_ALERT_KEY_RE = re.compile(
    r"fail|err|violat|block|panic|crash|timeout|timed_out|traceback|assert|exception",
    re.IGNORECASE,
)
_POS_BOOL_KEYS = frozenset(
    {
        "passed",
        "ok",
        "success",
        "succeeded",
        "valid",
        "clean",
        "healthy",
        "is_valid",
        "is_ok",
        "is_clean",
    }
)
_EXIT_CODE_KEYS = frozenset(
    {
        "exit_code",
        "exitcode",
        "returncode",
        "return_code",
        "rc",
        "code",
        "signal",
        "errno",
    }
)
_HTTP_STATUS_KEYS = frozenset(
    {"status_code", "statuscode", "http_status", "http_code"}
)
_ERROR_COUNT_KEYS = frozenset(
    {
        "errors",
        "error_count",
        "failures",
        "failure_count",
        "failed_count",
        "violations",
        "violation_count",
        "panics",
        "crashes",
        "timeouts",
    }
)


def _contains_protected_marker(val: Any) -> bool:
    t = type(val)
    if t is str:
        if not val:
            return False
        return _JSON_ALERT_STR_RE.search(val) is not None or _is_protected_line(val)
    if t is list:
        return any(_contains_protected_marker(x) for x in val)
    if t is dict:
        for k, v in val.items():
            k_str = str(k)
            k_low = k_str.lower()
            vt = type(v)
            if vt is bool:
                if v is False and k_low in _POS_BOOL_KEYS:
                    return True
                if v is True and _JSON_ALERT_KEY_RE.search(k_low) is not None:
                    return True
            elif vt is int:
                if k_low in _EXIT_CODE_KEYS and v != 0:
                    return True
                if k_low in _HTTP_STATUS_KEYS and (v >= 400 or v < 100):
                    return True
                if k_low in _ERROR_COUNT_KEYS and v > 0:
                    return True
            elif vt in (list, dict):
                if v and _JSON_ALERT_KEY_RE.search(k_low) is not None:
                    return True
            if _is_protected_line(k_str) or _contains_protected_marker(v):
                return True
        return False
    return False


def _json_type_name(val: Any) -> str:
    if val is None:
        return "null"
    t = type(val)
    if t is bool:
        return "bool"
    if t is int:
        return "int"
    if t is float:
        return "float"
    if t is str:
        return "str"
    if t is list:
        return "array"
    if t is dict:
        return "object"
    return t.__name__


def _homogeneous_schema(arr: list[Any]) -> dict[str, str] | str | None:
    first = arr[0]
    first_t = type(first)
    if first_t is dict:
        if not first:
            return None
        expected_keys = set(first.keys())
        if len(expected_keys) > 32:
            return None
        key_types: dict[str, set[str]] = {k: set() for k in expected_keys}
        for item in arr:
            if type(item) is not dict or set(item.keys()) != expected_keys:
                return None
            for k, v in item.items():
                key_types[k].add(_json_type_name(v))
        return {k: " | ".join(sorted(ts)) for k, ts in sorted(key_types.items())}
    if first_t in (str, int, float, bool):
        if all(type(item) is first_t for item in arr):
            return _json_type_name(first)
    return None


def _compact_json_value(val: Any, max_array_exemplars: int) -> tuple[Any, bool]:
    if type(val) is list:
        if len(val) > max_array_exemplars * 2:
            schema = _homogeneous_schema(val)
            if schema is not None:
                head_raw = val[:max_array_exemplars]
                tail_raw = val[len(val) - max_array_exemplars :] if max_array_exemplars > 0 else []
                mid_end = len(val) - max_array_exemplars if max_array_exemplars > 0 else len(val)
                middle = val[max_array_exemplars:mid_end]
                alerts = [item for item in middle if _contains_protected_marker(item)]
                omitted_count = len(middle) - len(alerts)
                if omitted_count > 0:
                    head_comp = [
                        _compact_json_value(x, max_array_exemplars)[0]
                        for x in head_raw
                    ]
                    tail_comp = [
                        _compact_json_value(x, max_array_exemplars)[0]
                        for x in tail_raw
                    ]
                    summary_body: dict[str, Any] = {
                        "total_count": len(val),
                        "omitted_count": omitted_count,
                        "schema": schema,
                        "head": head_comp,
                        "tail": tail_comp,
                    }
                    if alerts:
                        summary_body["preserved_diagnostics"] = alerts
                    return {"__compacted_array__": summary_body}, True
        changed_any = False
        out_list = []
        for item in val:
            c_item, c_flag = _compact_json_value(item, max_array_exemplars)
            out_list.append(c_item)
            if c_flag:
                changed_any = True
        return (out_list, True) if changed_any else (val, False)

    if type(val) is dict:
        changed_dict = False
        out_dict: dict[str, Any] = {}
        for k, v in val.items():
            c_val, c_flag = _compact_json_value(v, max_array_exemplars)
            out_dict[k] = c_val
            if c_flag:
                changed_dict = True
        return (out_dict, True) if changed_dict else (val, False)

    return val, False


def _try_compact_json_line(line: str, max_array_exemplars: int) -> str | None:
    stripped = line.strip()
    if len(stripped) < 16:
        return None
    c0, c1 = stripped[0], stripped[-1]
    if not ((c0 == "[" and c1 == "]") or (c0 == "{" and c1 == "}")):
        return None
    if stripped.startswith(("[DM00", "[SM00", "[ER00", "[EC00", "[SEC00")):
        return None
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return None
    compacted_obj, changed = _compact_json_value(parsed, max_array_exemplars)
    if not changed:
        return None
    return json.dumps(compacted_obj, ensure_ascii=False, separators=(",", ":"))


def canonicalize_kv_prefix_text(text: str) -> str:
    """Canonicalize volatile pytest tempdirs, wall durations, ISO timestamps, and non-assertion hex addresses."""
    if "\x00" in text:
        raise ValueError("NUL byte encountered in text")
    out_lines: list[str] = []
    for line in text.splitlines(keepends=True):
        norm = _PYTEST_TMP_RE.sub("/tmp/pytest-<RUN>", line)
        norm = _ISO_TS_RE.sub("<ISO_TS>", norm)
        norm = _DURATION_RE.sub("in <DUR>s", norm)
        if _ASSERTION_LINE_RE.search(norm) is None:
            norm = _HEX_ADDR_RE.sub("0x<ADDR>", norm)
        out_lines.append(norm)
    return "".join(out_lines)


def _persist_cas_blob(cas_dir: Path, sha256_hex: str, raw_bytes: bytes) -> None:
    cas_dir.mkdir(parents=True, exist_ok=True)
    target = cas_dir / f"{sha256_hex}.raw"
    if target.exists():
        if target.is_symlink() or not target.is_file():
            raise ValueError(f"invalid CAS entry at {target}")
        existing = target.read_bytes()
        if hashlib.sha256(existing).hexdigest() != sha256_hex:
            raise ValueError(f"CAS sha256 mismatch on existing blob: {target}")
        return
    fd, tmp_name = tempfile.mkstemp(prefix=".cas_", suffix=".tmp", dir=str(cas_dir))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw_bytes)
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def compact_tool_output(
    raw_bytes_or_str: bytes | bytearray | memoryview | str,
    *,
    cas_dir: Path | str | None = None,
    max_pass_exemplars: int = 3,
    max_array_exemplars: int = 3,
    canonicalize_kv: bool = False,
) -> str:
    if (
        not isinstance(max_pass_exemplars, int)
        or isinstance(max_pass_exemplars, bool)
        or max_pass_exemplars < 0
    ):
        raise ValueError("max_pass_exemplars must be a non-negative integer")
    if (
        not isinstance(max_array_exemplars, int)
        or isinstance(max_array_exemplars, bool)
        or max_array_exemplars < 0
    ):
        raise ValueError("max_array_exemplars must be a non-negative integer")

    raw_bytes, text = _decode_strict_utf8(raw_bytes_or_str)
    if not text:
        return ""

    trailing_nl = text.endswith("\n")
    stripped_whole = text.strip()
    compacted: str | None = None
    was_compacted = False

    if stripped_whole and (
        (stripped_whole[0] == "[" and stripped_whole[-1] == "]")
        or (stripped_whole[0] == "{" and stripped_whole[-1] == "}")
    ):
        try:
            whole_parsed = json.loads(stripped_whole)
        except ValueError:
            whole_parsed = None
        if whole_parsed is not None:
            c_obj, changed = _compact_json_value(whole_parsed, max_array_exemplars)
            if changed:
                compacted = json.dumps(c_obj, ensure_ascii=False, separators=(",", ":")) + (
                    "\n" if trailing_nl else ""
                )
                was_compacted = True
            else:
                compacted = text

    if compacted is None:
        lines = text.splitlines()
        out_lines: list[str] = []
        run_kind: str | None = None
        run_buf: list[str] = []
        in_failure_section = False
        in_traceback = False

        def _flush_run() -> None:
            nonlocal run_kind, run_buf, was_compacted
            if not run_buf:
                return
            if len(run_buf) > max_pass_exemplars:
                out_lines.extend(run_buf[:max_pass_exemplars])
                collapsed_n = len(run_buf) - max_pass_exemplars
                out_lines.append(
                    f"... [collapsed {collapsed_n} repetitive PASSED/setup lines]"
                )
                was_compacted = True
            else:
                out_lines.extend(run_buf)
            run_kind = None
            run_buf = []

        idx = 0
        total_lines = len(lines)
        while idx < total_lines:
            line = lines[idx]

            if _FAILURE_SECTION_START_RE.match(line):
                _flush_run()
                in_failure_section = True
                out_lines.append(line)
                idx += 1
                continue

            if in_failure_section and _SECTION_BOUNDARY_RE.match(line):
                in_failure_section = False
                in_traceback = False

            if line.startswith("Traceback (most recent call last):"):
                _flush_run()
                in_traceback = True
                out_lines.append(line)
                idx += 1
                continue

            if in_failure_section or in_traceback or _is_protected_line(line):
                _flush_run()
                out_lines.append(line)
                if (
                    in_traceback
                    and line
                    and not line[0].isspace()
                    and not line.startswith("Traceback ")
                ):
                    in_traceback = False
                idx += 1
                continue

            # Single-line or multi-line top-level JSON array/object block
            lstrip = line.lstrip()
            if lstrip.startswith(("[", "{")) and not lstrip.startswith(
                ("[DM00", "[SM00", "[ER00", "[EC00", "[SEC00")
            ):
                single_json = _try_compact_json_line(line, max_array_exemplars)
                if single_json is not None:
                    _flush_run()
                    out_lines.append(single_json)
                    was_compacted = True
                    idx += 1
                    continue
                if lstrip in ("[", "{"):
                    close_tok = "]" if lstrip == "[" else "}"
                    end_idx = idx + 1
                    while end_idx < total_lines and lines[end_idx].strip() != close_tok:
                        end_idx += 1
                    if end_idx < total_lines:
                        candidate_block = "\n".join(lines[idx : end_idx + 1])
                        compact_block = _try_compact_json_line(
                            candidate_block, max_array_exemplars
                        )
                        if compact_block is not None:
                            _flush_run()
                            out_lines.append(compact_block)
                            was_compacted = True
                            idx = end_idx + 1
                            continue

            if (
                line[:5] in ("SETUP", "TEARD")
                or (line[:1] in (" ", "\t") and ("SETUP " in line or "TEARDOWN " in line))
            ) and _SETUP_LINE_RE.match(line):
                if run_kind not in (None, "setup"):
                    _flush_run()
                run_kind = "setup"
                run_buf.append(line)
                idx += 1
                continue

            if _is_passed_line(line):
                if run_kind not in (None, "passed"):
                    _flush_run()
                run_kind = "passed"
                run_buf.append(line)
                idx += 1
                continue

            _flush_run()
            out_lines.append(line)
            idx += 1

        _flush_run()
        if was_compacted:
            compacted = "\n".join(out_lines) + ("\n" if trailing_nl else "")
        else:
            compacted = text

    if canonicalize_kv:
        compacted = canonicalize_kv_prefix_text(compacted)

    was_compacted = compacted != text
    if cas_dir is not None and was_compacted:
        sha_hex = hashlib.sha256(raw_bytes).hexdigest()
        _persist_cas_blob(Path(cas_dir), sha_hex, raw_bytes)
        tag = f"[cas_sha256={sha_hex} bytes={len(raw_bytes)}]"
        if compacted.endswith("\n"):
            compacted = f"{compacted}{tag}\n"
        else:
            compacted = f"{compacted}\n{tag}"

    return compacted


def restore_tool_output(cas_dir: Path | str, sha256: str) -> str:
    if not isinstance(sha256, str) or _SHA256_RE.match(sha256) is None:
        raise ValueError(f"invalid sha256 digest: {sha256!r}")
    blob_path = Path(cas_dir) / f"{sha256}.raw"
    if blob_path.is_symlink() or not blob_path.is_file():
        raise ValueError(f"CAS blob not found for sha256={sha256}")
    data = blob_path.read_bytes()
    if b"\x00" in data:
        raise ValueError(f"corrupt CAS blob contains NUL byte: sha256={sha256}")
    actual_sha = hashlib.sha256(data).hexdigest()
    if actual_sha != sha256:
        raise ValueError(f"CAS sha256 mismatch: expected {sha256}, got {actual_sha}")
    try:
        return data.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ValueError(f"corrupt CAS blob invalid UTF-8: {exc}") from exc
