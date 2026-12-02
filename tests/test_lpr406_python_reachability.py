"""ATDD & Red-First tests for [LPR-406] 3-Tier Python Static Name Reachability,
pytest fixture call edges, barrel re-export isolation, external-callback guards,
and non-.py config/schema/native fallback flags.
"""
from __future__ import annotations

import json
from pathlib import Path

from codegraph_slicer import GraphStore, compute_delta, extract_file
from codegraph_slicer.cli import main
from codegraph_slicer.slicer import query_call_impact


def _write_tree(root: Path, files: dict[str, str | bytes]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            p.write_bytes(content)
        else:
            p.write_text(content, encoding="utf-8")


def _unpack_callers(impact_payload: dict) -> list[tuple[str, int]]:
    raw = impact_payload["callers"]
    if isinstance(raw, dict):
        rows = [dict(zip(raw["columns"], r)) for r in raw["rows"]]
    else:
        rows = raw
    return [(r["symbol"], r["depth"]) for r in rows]


def test_pytest_fixture_edges_from_conftest_and_imported_modules_select_consumers(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _write_tree(
        repo,
        {
            "tests/conftest.py": (
                "import pytest\n\n"
                "@pytest.fixture\n"
                "def db_conn():\n"
                "    return 'pg://test'\n\n"
                "@pytest.fixture(name='auth_tok')\n"
                "def _make_token(db_conn):\n"
                "    return f'tok:{db_conn}'\n\n"
                "@pytest.fixture\n"
                "def scoped_cfg():\n"
                "    return 'root'\n"
            ),
            "tests/fixtures_cache.py": (
                "from pytest import fixture\n\n"
                "@fixture\n"
                "def redis_cache():\n"
                "    return {}\n"
            ),
            "tests/unit/conftest.py": (
                "import pytest\n\n"
                "@pytest.fixture\n"
                "def scoped_cfg():\n"
                "    return 'unit'\n"
            ),
            "tests/test_orders.py": (
                "from tests.fixtures_cache import redis_cache\n\n"
                "def helper_fn(db_conn):\n"
                "    return str(db_conn)\n\n"
                "def test_create_order(db_conn, redis_cache):\n"
                "    assert helper_fn(db_conn) == 'pg://test'\n\n"
                "def test_auth_flow(auth_tok):\n"
                "    assert auth_tok.startswith('tok:')\n"
            ),
            "tests/unit/test_scoped.py": (
                "def test_unit_cfg(scoped_cfg):\n"
                "    assert scoped_cfg == 'unit'\n"
            ),
        },
    )
    db = tmp_path / "graph.sqlite"
    with GraphStore(db) as store:
        store.sync_workspace(repo)

    with GraphStore(db, readonly=True) as store:
        db_impact = query_call_impact(store, "tests.conftest:db_conn", max_depth=3)
        assert _unpack_callers(db_impact) == [
            ("tests.conftest:_make_token", 1),
            ("tests.test_orders:test_create_order", 1),
            ("tests.test_orders:test_auth_flow", 2),
        ]

        redis_impact = query_call_impact(store, "tests.fixtures_cache:redis_cache", max_depth=3)
        assert _unpack_callers(redis_impact) == [
            ("tests.test_orders:test_create_order", 1),
        ]

        unit_cfg_impact = query_call_impact(store, "tests.unit.conftest:scoped_cfg", max_depth=3)
        assert _unpack_callers(unit_cfg_impact) == [
            ("tests.unit.test_scoped:test_unit_cfg", 1),
        ]

        root_cfg_impact = query_call_impact(store, "tests.conftest:scoped_cfg", max_depth=3)
        assert _unpack_callers(root_cfg_impact) == []


def test_barrel_init_reexports_do_not_couple_sibling_tests_when_helper_changes(
    tmp_path: Path,
) -> None:
    common = {
        "pkg/__init__.py": (
            "from .alpha import compute\n"
            "from .beta import helper\n"
            "__all__ = ['compute', 'helper']\n"
        ),
        "pkg/alpha.py": "def compute() -> int:\n    return 10\n",
        "tests/test_alpha.py": (
            "from pkg import compute\n\n"
            "def test_compute() -> None:\n"
            "    assert compute() == 10\n"
        ),
        "tests/test_beta.py": (
            "from pkg import helper\n\n"
            "def test_helper() -> None:\n"
            "    assert helper() == 20\n"
        ),
    }
    base_root = tmp_path / "base"
    head_root = tmp_path / "head"
    _write_tree(base_root, {**common, "pkg/beta.py": "def helper() -> int:\n    return 20\n"})
    _write_tree(head_root, {**common, "pkg/beta.py": "def helper() -> int:\n    return 21\n"})

    with GraphStore(":memory:") as base, GraphStore(":memory:") as head:
        base.sync_workspace(base_root)
        head.sync_workspace(head_root)

        up_helper = set(head.upstream("pkg.beta:helper"))
        assert "tests.test_beta:test_helper" in up_helper
        assert "tests.test_alpha:test_compute" not in up_helper
        assert "tests.test_alpha:" not in up_helper

        up_beta_mod = set(head.upstream("pkg.beta:"))
        assert "tests.test_alpha:test_compute" not in up_beta_mod
        assert "tests.test_alpha:" not in up_beta_mod

        delta = compute_delta(base, head, selected_tests=["tests/test_alpha.py"])
        cov = {item["symbol"]: item for item in delta["test_coverage"]}
        assert cov["pkg.beta:helper"]["reachable_tests"] == [
            "tests.test_beta:",
            "tests.test_beta:test_helper",
        ]
        assert cov["pkg.beta:helper"]["updated_or_selected_tests"] == []
        assert "tests.test_alpha:" not in cov["pkg.beta:"]["reachable_tests"]
        assert delta["module_init_side_effect"] is False
        assert delta["full_suite_fallback_required"] is False


def test_module_top_level_side_effect_edits_mark_fallback_required(
    tmp_path: Path,
) -> None:
    pure_src = (
        '"""Pure module with main guard and type checking."""\n'
        "from typing import TYPE_CHECKING\n"
        "REGISTRY: list[str] = []\n"
        "if TYPE_CHECKING:\n"
        "    import os\n"
        "def get_items() -> list[str]:\n"
        "    return REGISTRY\n"
        "if __name__ == '__main__':\n"
        "    print(get_items())\n"
    )
    effect_src = (
        '"""Module with import-time registration call."""\n'
        "REGISTRY: list[str] = []\n"
        "register_default_plugins(REGISTRY)\n"
        "def get_items() -> list[str]:\n"
        "    return REGISTRY\n"
    )
    pure_analysis = extract_file("pkg/registry.py", pure_src.encode("utf-8"))
    effect_analysis = extract_file("pkg/registry.py", effect_src.encode("utf-8"))
    assert pure_analysis.module_init_side_effect is False
    assert effect_analysis.module_init_side_effect is True

    base_root = tmp_path / "base"
    head_root = tmp_path / "head"
    _write_tree(base_root, {"pkg/__init__.py": "", "pkg/registry.py": pure_src})
    _write_tree(head_root, {"pkg/__init__.py": "", "pkg/registry.py": effect_src})

    with GraphStore(":memory:") as base, GraphStore(":memory:") as head:
        base.sync_workspace(base_root)
        head.sync_workspace(head_root)
        delta = compute_delta(base, head)

    assert delta["module_init_side_effect"] is True
    assert delta["module_init_side_effects"] == ["pkg.registry:"]
    assert delta["full_suite_fallback_required"] is True
    assert delta["fallback_reasons"] == ["module_init_side_effect:pkg.registry:"]


def test_external_base_class_methods_marked_external_callback_reachable(
    tmp_path: Path,
) -> None:
    visitor_src = (
        "import ast\n"
        "from abc import ABC\n"
        "from external_web import BaseView\n\n"
        "class CallCounter(ast.NodeVisitor):\n"
        "    def visit_Call(self, node: ast.Call) -> None:\n"
        "        self.generic_visit(node)\n\n"
        "class SubCounter(CallCounter):\n"
        "    def visit_Name(self, node: ast.Name) -> None:\n"
        "        pass\n\n"
        "class OrderView(BaseView):\n"
        "    def get(self) -> str:\n"
        "        return '200'\n\n"
        "class InternalService(ABC):\n"
        "    def dead_method(self) -> int:\n"
        "        return 0\n"
    )
    analysis = extract_file(
        "pkg/visitors.py", visitor_src.encode("utf-8"), packages=frozenset({"pkg"})
    )
    by_sid = {s.symbol_id: s for s in analysis.symbols}
    assert by_sid["pkg.visitors:CallCounter.visit_Call"].external_callback_reachable is True
    assert by_sid["pkg.visitors:SubCounter.visit_Name"].external_callback_reachable is True
    assert by_sid["pkg.visitors:OrderView.get"].external_callback_reachable is True
    assert by_sid["pkg.visitors:InternalService.dead_method"].external_callback_reachable is False

    repo = tmp_path / "repo"
    _write_tree(repo, {"pkg/__init__.py": "", "pkg/visitors.py": visitor_src})
    db = tmp_path / "graph.sqlite"
    with GraphStore(db) as store:
        store.sync_workspace(repo)

    with GraphStore(db, readonly=True) as store:
        imp_visit = query_call_impact(store, "pkg.visitors:CallCounter.visit_Call")
        assert imp_visit["external_callback_reachable"] is True
        assert imp_visit["callers"] == []

        imp_sub = query_call_impact(store, "pkg.visitors:SubCounter.visit_Name")
        assert imp_sub["external_callback_reachable"] is True

        imp_dead = query_call_impact(store, "pkg.visitors:InternalService.dead_method")
        assert imp_dead.get("external_callback_reachable", False) is False


def test_non_py_config_schema_and_native_paths_flag_full_suite_fallback(
    tmp_path: Path, capsys
) -> None:
    base_root = tmp_path / "base"
    head_root = tmp_path / "head"
    _write_tree(
        base_root,
        {
            "pyproject.toml": "[project]\nname = 'demo'\nversion = '0.1.0'\n",
            "config/schema.yaml": "version: 1\n",
            "pkg/core.py": "def run() -> int:\n    return 1\n",
        },
    )
    _write_tree(
        head_root,
        {
            "pyproject.toml": "[project]\nname = 'demo'\nversion = '0.2.0'\n",
            "config/schema.yaml": "version: 1\n",
            "pkg/core.py": "def run() -> int:\n    return 1\n",
        },
    )
    base_db = tmp_path / "base.sqlite"
    head_db = tmp_path / "head.sqlite"
    with GraphStore(base_db) as bstore, GraphStore(head_db) as hstore:
        bstore.sync_workspace(base_root)
        hstore.sync_workspace(head_root)

    with GraphStore(head_db, readonly=True) as hstore:
        for non_py in (
            "pyproject.toml",
            "config/schema.yaml",
            "config/rules.yml",
            "config/spec.json",
            "native/fast.pyx",
            "native/_accel.so",
        ):
            imp = query_call_impact(hstore, non_py)
            assert imp["full_suite_fallback_required"] is True
            assert imp["fallback_reasons"] == [f"non_py_config_or_native_path:{non_py}"]

        imp_with_changed = query_call_impact(
            hstore, "pkg.core:run", changed_paths=["config/schema.yaml", "native/fast.pyx"]
        )
        assert imp_with_changed["full_suite_fallback_required"] is True
        assert imp_with_changed["fallback_reasons"] == [
            "non_py_config_or_native_path:config/schema.yaml",
            "non_py_config_or_native_path:native/fast.pyx",
        ]

    with GraphStore(base_db, readonly=True) as bstore, GraphStore(head_db, readonly=True) as hstore:
        auto_delta = compute_delta(bstore, hstore)
        assert auto_delta["full_suite_fallback_required"] is True
        assert auto_delta["fallback_reasons"] == [
            "non_py_config_or_native_path:pyproject.toml"
        ]

    assert main(["delta", "--base-db", str(base_db), "--head-db", str(head_db)]) == 0
    cli_delta = json.loads(capsys.readouterr().out)
    assert cli_delta["full_suite_fallback_required"] is True
    assert cli_delta["summary"]["full_suite_fallback_required"] is True


def test_barrel_reexport_impact_selects_exact_test_per_submodule_without_cross_coupling(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "barrel_impact"
    _write_tree(
        repo,
        {
            "pkg/__init__.py": (
                "from .alpha import compute\n"
                "from .beta import helper\n"
                "from .sub import transform\n"
            ),
            "pkg/alpha.py": "def compute() -> int:\n    return 10\n",
            "pkg/beta.py": "def helper() -> int:\n    return 20\n",
            "pkg/sub/__init__.py": "from .gamma import _transform as transform\n",
            "pkg/sub/gamma.py": "def _transform(x: int) -> int:\n    return x * 2\n",
            "tests/test_alpha.py": (
                "from pkg import compute\n\n"
                "def test_alpha_compute() -> None:\n"
                "    assert compute() == 10\n"
            ),
            "tests/test_beta.py": (
                "from pkg import helper\n\n"
                "def test_beta_helper() -> None:\n"
                "    assert helper() == 20\n"
            ),
            "tests/test_gamma.py": (
                "import pkg\n\n"
                "def test_gamma_transform() -> None:\n"
                "    assert pkg.transform(3) == 6\n"
            ),
        },
    )
    db = tmp_path / "barrel.sqlite"
    with GraphStore(db) as store:
        store.sync_workspace(repo)

    with GraphStore(db, readonly=True) as store:
        alpha_imp = query_call_impact(store, "pkg/alpha.py:compute", max_depth=3)
        assert _unpack_callers(alpha_imp) == [
            ("tests.test_alpha:test_alpha_compute", 1)
        ]

        beta_imp = query_call_impact(store, "pkg/beta.py:helper", max_depth=3)
        assert _unpack_callers(beta_imp) == [
            ("tests.test_beta:test_beta_helper", 1)
        ]

        gamma_imp = query_call_impact(store, "pkg/sub/gamma.py:_transform", max_depth=3)
        assert _unpack_callers(gamma_imp) == [
            ("tests.test_gamma:test_gamma_transform", 1)
        ]
