import json
import sqlite3

import pytest

from codegraph_slicer import cli
from codegraph_slicer.ast_extractor import CodeGraphError
from codegraph_slicer.cli import main

BAD_SOURCE = "def broken(:\n    return 1\n"
GOOD_SOURCE = "def fine():\n    return 1\n"


def _write(root, rel, source=GOOD_SOURCE):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)
    return path


def _patch_limit(monkeypatch, limit=2):
    real = cli._check_large_sync_preflight
    monkeypatch.setattr(
        cli,
        "_check_large_sync_preflight",
        lambda root, scopes, **_kwargs: real(root, scopes, limit=limit),
    )


def _files(db_path):
    with sqlite3.connect(db_path) as db:
        return {row[0] for row in db.execute("SELECT path FROM files")}


def test_preflight_refuses_at_limit(tmp_path):
    root = tmp_path / "root"
    _write(root, "a.py")
    _write(root, "b.py")
    with pytest.raises(CodeGraphError, match="refusing slow full sync"):
        cli._check_large_sync_preflight(str(root), None, limit=2)


def test_preflight_error_includes_scope(tmp_path):
    root = tmp_path / "root"
    _write(root, "pkg/a.py")
    _write(root, "pkg/b.py")
    with pytest.raises(CodeGraphError, match=r"scope=pkg"):
        cli._check_large_sync_preflight(str(root), ["pkg"], limit=2)


def test_preflight_ignores_skip_dirs_and_dot_dirs(tmp_path):
    root = tmp_path / "root"
    _write(root, "real.py")
    _write(root, "node_modules/a.py")
    _write(root, "target/b.py")
    _write(root, ".hidden/c.py")
    _write(root, ".git/d.py")
    cli._check_large_sync_preflight(str(root), None, limit=2)


def test_preflight_narrow_scope_passes_while_unscoped_fails(tmp_path):
    root = tmp_path / "root"
    _write(root, "narrow/a.py")
    _write(root, "wide/b.py")
    _write(root, "wide/c.py")
    with pytest.raises(CodeGraphError):
        cli._check_large_sync_preflight(str(root), None, limit=2)
    cli._check_large_sync_preflight(str(root), ["narrow"], limit=2)


def test_preflight_via_main_exits_2(tmp_path, monkeypatch, capsys):
    _patch_limit(monkeypatch)
    root = tmp_path / "root"
    _write(root, "a.py")
    _write(root, "b.py")
    db = tmp_path / "graph.sqlite"
    with pytest.raises(SystemExit) as excinfo:
        main(["sync", str(root), "--db", str(db)])
    assert excinfo.value.code == 2
    assert "refusing slow full sync" in capsys.readouterr().err


def test_allow_large_sync_skips_preflight(tmp_path, monkeypatch):
    _patch_limit(monkeypatch)
    root = tmp_path / "root"
    _write(root, "a.py")
    _write(root, "b.py")
    db = tmp_path / "graph.sqlite"
    assert main(["sync", str(root), "--db", str(db), "--allow-large-sync"]) == 0
    assert {"a.py", "b.py"} <= _files(db)


def test_revision_sync_skips_preflight(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "_check_large_sync_preflight", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(cli, "sync_atomically", lambda db, fn: {"parsed_files": 0})
    root = tmp_path / "root"
    _write(root, "a.py")
    assert main(["sync", str(root), "--db", str(tmp_path / "g.sqlite"), "--revision", "HEAD"]) == 0
    assert calls == []


def test_default_sync_skips_unparseable(tmp_path, capsys):
    root = tmp_path / "root"
    _write(root, "good.py")
    _write(root, "bad.py", BAD_SOURCE)
    db = tmp_path / "graph.sqlite"
    assert main(["sync", str(root), "--db", str(db)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert "bad.py" in result["skipped_unparseable"]
    files = _files(db)
    assert "good.py" in files
    assert "bad.py" not in files


def test_strict_sync_exits_2_and_hints_lazy_slice(tmp_path, capsys):
    root = tmp_path / "root"
    _write(root, "good.py")
    _write(root, "bad.py", BAD_SOURCE)
    db = tmp_path / "graph.sqlite"
    with pytest.raises(SystemExit) as excinfo:
        main(["sync", str(root), "--db", str(db), "--strict"])
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "CodeGraphParseError" in err
    assert "--outline-on-overflow" in err
    assert "--scope" in err


def test_strict_with_skip_unparseable_keeps_skipping(tmp_path, capsys):
    root = tmp_path / "root"
    _write(root, "good.py")
    _write(root, "bad.py", BAD_SOURCE)
    db = tmp_path / "graph.sqlite"
    assert main(["sync", str(root), "--db", str(db), "--strict", "--skip-unparseable"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert "bad.py" in result["skipped_unparseable"]
