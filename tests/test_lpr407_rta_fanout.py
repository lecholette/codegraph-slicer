"""ATDD & Red-First tests for [LPR-407] Rapid Type Analysis (RTA) Subtype Pruning
and Megamorphic Dispatch Cap across Python, Java, and TypeScript.
"""
from __future__ import annotations

from pathlib import Path

from codegraph_slicer.slicer import query_call_impact, slice_context
from codegraph_slicer.store import GraphStore, sync_atomically


def _write_tree(root: Path, files: dict[str, str]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")


def test_python_rta_prunes_test_only_and_uninstantiated_subtypes_from_prod_raises(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "py_rta"
    _write_tree(
        repo,
        {
            "pkg/__init__.py": "",
            "pkg/backend.py": (
                "from abc import ABC, abstractmethod\n\n"
                "class StorageBackend(ABC):\n"
                "    @abstractmethod\n"
                "    def write_record(self, key: str) -> None:\n"
                "        ...\n\n"
                "class ProdS3Backend(StorageBackend):\n"
                "    def write_record(self, key: str) -> None:\n"
                "        if not key:\n"
                '            raise ValueError("empty_key")\n\n'
                "class DeadTapeBackend(StorageBackend):\n"
                "    def write_record(self, key: str) -> None:\n"
                '        raise RuntimeError("dead_tape_offline")\n'
            ),
            "pkg/fakes.py": (
                "from pkg.backend import StorageBackend\n\n"
                "class FakeBrokenBackend(StorageBackend):\n"
                "    def write_record(self, key: str) -> None:\n"
                '        raise ConnectionError("injected_test_chaos")\n'
            ),
            "pkg/service.py": (
                "from pkg.backend import ProdS3Backend, StorageBackend\n\n"
                "def build_default() -> ProdS3Backend:\n"
                "    return ProdS3Backend()\n\n"
                "def persist_item(backend: StorageBackend, key: str) -> None:\n"
                '    """Persist key into configured backend."""\n'
                "    cleaned = key.strip()\n"
                "    backend.write_record(cleaned)\n\n"
                "def api_entry(backend: StorageBackend, key: str) -> None:\n"
                "    persist_item(backend, key)\n"
            ),
            "tests/test_service.py": (
                "from pkg.fakes import FakeBrokenBackend\n"
                "from pkg.service import persist_item\n\n"
                "def test_chaos_injection() -> None:\n"
                "    fake = FakeBrokenBackend()\n"
                '    persist_item(fake, "item")\n'
            ),
        },
    )
    db_path = tmp_path / "graph.sqlite"
    sync_atomically(db_path, lambda s: s.sync_workspace(repo))

    with GraphStore(db_path, readonly=True) as store:
        persist_targets = {
            r["target_id"]
            for r in store.rows(
                "SELECT target_id FROM edges WHERE source_id=? AND kind='CALLS'",
                ("pkg.service:persist_item",),
            )
        }
        assert persist_targets == {
            "pkg.backend:StorageBackend.write_record",
            "pkg.backend:ProdS3Backend.write_record",
        }

        sliced = slice_context(
            store, ["pkg.service:api_entry"], max_tokens=8000, contracts=True
        )
        dep_text = "\n".join(
            entry["text"] for entry in sliced["sections"]["downstream_dependencies"]
        )
        assert '@raises: ValueError("empty_key") [via write_record]' in dep_text
        assert "injected_test_chaos" not in dep_text
        assert "dead_tape_offline" not in dep_text


def test_java_and_typescript_rta_prune_test_instantiated_implementations(
    tmp_path: Path,
) -> None:
    java_repo = tmp_path / "java_rta"
    _write_tree(
        java_repo,
        {
            "src/main/java/com/acme/Gateway.java": (
                "package com.acme;\n"
                "public interface Gateway {\n"
                "    void charge(int cents);\n"
                "}\n"
            ),
            "src/main/java/com/acme/ProdGateway.java": (
                "package com.acme;\n"
                "public class ProdGateway implements Gateway {\n"
                "    public void charge(int cents) {\n"
                "        if (cents <= 0) {\n"
                '            throw new IllegalArgumentException("invalid_amount");\n'
                "        }\n"
                "    }\n"
                "}\n"
            ),
            "src/main/java/com/acme/FakeBrokenGateway.java": (
                "package com.acme;\n"
                "public class FakeBrokenGateway implements Gateway {\n"
                "    public void charge(int cents) {\n"
                '        throw new IllegalStateException("fake_gateway_down");\n'
                "    }\n"
                "}\n"
            ),
            "src/main/java/com/acme/Checkout.java": (
                "package com.acme;\n"
                "public class Checkout {\n"
                "    public static Gateway defaultGateway() {\n"
                "        return new ProdGateway();\n"
                "    }\n"
                "    public static void executeCharge(Gateway gw, int cents) {\n"
                "        int total = cents;\n"
                "        int fee = 0;\n"
                "        int net = total + fee;\n"
                "        int a = net + 1;\n"
                "        int b = a - 1;\n"
                "        int c = b;\n"
                "        int d = c;\n"
                "        int e = d;\n"
                "        int f = e;\n"
                "        int g = f;\n"
                "        int h = g;\n"
                "        int i = h;\n"
                "        int j = i;\n"
                "        int k = j;\n"
                "        int l = k;\n"
                "        int m = l;\n"
                "        int n = m;\n"
                "        int o = n;\n"
                "        gw.charge(o);\n"
                "    }\n"
                "    public static void submit(Gateway gw, int cents) {\n"
                "        executeCharge(gw, cents);\n"
                "    }\n"
                "}\n"
            ),
            "src/test/java/com/acme/CheckoutTest.java": (
                "package com.acme;\n"
                "public class CheckoutTest {\n"
                "    public void testBroken() {\n"
                "        Gateway g = new FakeBrokenGateway();\n"
                "        Checkout.executeCharge(g, 100);\n"
                "    }\n"
                "}\n"
            ),
        },
    )
    java_db = tmp_path / "java.sqlite"
    sync_atomically(java_db, lambda s: s.sync_workspace(java_repo))
    with GraphStore(java_db, readonly=True) as jstore:
        j_sliced = slice_context(
            jstore, ["com.acme.Checkout:Checkout.submit"], max_tokens=8000, contracts=True
        )
        j_dep = "\n".join(
            e["text"] for e in j_sliced["sections"]["downstream_dependencies"]
        )
        assert 'IllegalArgumentException("invalid_amount") [via charge]' in j_dep
        assert "fake_gateway_down" not in j_dep

    ts_repo = tmp_path / "ts_rta"
    _write_tree(
        ts_repo,
        {
            "src/mailer.ts": (
                "export interface Mailer {\n"
                "  deliver(to: string): void;\n"
                "}\n"
                "export class ProdMailer implements Mailer {\n"
                "  deliver(to: string): void {\n"
                "    if (!to) {\n"
                '      throw new RangeError("missing_recipient");\n'
                "    }\n"
                "  }\n"
                "}\n"
                "export class FakeBrokenMailer implements Mailer {\n"
                "  deliver(to: string): void {\n"
                '    throw new Error("fake_mailer_boom");\n'
                "  }\n"
                "}\n"
            ),
            "src/notify.ts": (
                'import { Mailer, ProdMailer } from "./mailer";\n'
                "export function createMailer(): Mailer {\n"
                "  return new ProdMailer();\n"
                "}\n"
                "export function dispatchMail(mailer: Mailer, to: string): void {\n"
                "  const a = to.trim();\n"
                "  const b = a;\n"
                "  const c = b;\n"
                "  const d = c;\n"
                "  const e = d;\n"
                "  const f = e;\n"
                "  const g = f;\n"
                "  const h = g;\n"
                "  const i = h;\n"
                "  const j = i;\n"
                "  const k = j;\n"
                "  const l = k;\n"
                "  const m = l;\n"
                "  const n = m;\n"
                "  const o = n;\n"
                "  const p = o;\n"
                "  const q = p;\n"
                "  const r = q;\n"
                "  const s = r;\n"
                "  mailer.deliver(s);\n"
                "}\n"
                "export function sendReceipt(mailer: Mailer, to: string): void {\n"
                "  dispatchMail(mailer, to);\n"
                "}\n"
            ),
            "src/mailer.test.ts": (
                'import { FakeBrokenMailer } from "./mailer";\n'
                'import { dispatchMail } from "./notify";\n'
                "export function runTest(): void {\n"
                "  const m = new FakeBrokenMailer();\n"
                '  dispatchMail(m, "a@b.com");\n'
                "}\n"
            ),
        },
    )
    ts_db = tmp_path / "ts.sqlite"
    sync_atomically(ts_db, lambda s: s.sync_workspace(ts_repo))
    with GraphStore(ts_db, readonly=True) as tstore:
        t_sliced = slice_context(
            tstore, ["notify:sendReceipt"], max_tokens=8000, contracts=True
        )
        t_dep = "\n".join(
            e["text"] for e in t_sliced["sections"]["downstream_dependencies"]
        )
        assert 'RangeError("missing_recipient") [via deliver]' in t_dep
        assert "fake_mailer_boom" not in t_dep


def test_megamorphic_dispatch_cap_bounds_fanout_and_emits_contract_marker(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "mega_repo"
    subclasses = "\n".join(
        f"class Handler{i:02d}(EventHandler):\n"
        f"    def handle(self, ev: str) -> None:\n"
        f"        if not ev:\n"
        f'            raise ValueError("err_{i:02d}")\n'
        for i in range(20)
    )
    instantiations = "\n".join(f"        Handler{i:02d}()," for i in range(20))
    _write_tree(
        repo,
        {
            "pkg/__init__.py": "",
            "pkg/handlers.py": (
                "from abc import ABC, abstractmethod\n\n"
                "class EventHandler(ABC):\n"
                "    @abstractmethod\n"
                "    def handle(self, ev: str) -> None:\n"
                "        ...\n\n"
                f"{subclasses}"
            ),
            "pkg/boot.py": (
                "from pkg.handlers import (\n"
                + ",\n".join(f"    Handler{i:02d}" for i in range(20))
                + ",\n)\n\n"
                "def build_all() -> list:\n"
                f"    return [\n{instantiations}\n    ]\n"
            ),
            "pkg/dispatcher.py": (
                "from pkg.handlers import EventHandler\n\n"
                "def dispatch_one(handler: EventHandler, ev: str) -> None:\n"
                '    """Dispatch single event."""\n'
                "    norm = ev.strip()\n"
                "    handler.handle(norm)\n\n"
                "def entrypoint(handler: EventHandler, ev: str) -> None:\n"
                "    dispatch_one(handler, ev)\n"
            ),
        },
    )
    db_default = tmp_path / "default16.sqlite"
    with GraphStore(db_default) as store:
        store.sync_workspace(repo)

    with GraphStore(db_default, readonly=True) as store:
        fanned = sorted(
            r["target_id"]
            for r in store.rows(
                "SELECT target_id FROM edges WHERE source_id=? AND kind='CALLS' "
                "AND target_id != 'pkg.handlers:EventHandler.handle'",
                ("pkg.dispatcher:dispatch_one",),
            )
        )
        assert fanned == [f"pkg.handlers:Handler{i:02d}.handle" for i in range(16)]

        sliced = slice_context(
            store, ["pkg.dispatcher:entrypoint"], max_tokens=8000, contracts=True
        )
        dep_text = "\n".join(
            e["text"] for e in sliced["sections"]["downstream_dependencies"]
        )
        assert "@megamorphic_dispatch_unbounded(count=20)" in dep_text
        assert sliced["megamorphic_dispatches"] == [
            {
                "symbol": "pkg.dispatcher:dispatch_one",
                "target": "pkg.handlers:EventHandler.handle",
                "count": 20,
                "max_subtype_fanout": 16,
            }
        ]

    db_cap3 = tmp_path / "cap3.sqlite"
    with GraphStore(db_cap3, max_subtype_fanout=3) as store3:
        store3.sync_workspace(repo)
    with GraphStore(db_cap3, readonly=True) as store3:
        fanned3 = sorted(
            r["target_id"]
            for r in store3.rows(
                "SELECT target_id FROM edges WHERE source_id=? AND kind='CALLS' "
                "AND target_id != 'pkg.handlers:EventHandler.handle'",
                ("pkg.dispatcher:dispatch_one",),
            )
        )
        assert fanned3 == [f"pkg.handlers:Handler{i:02d}.handle" for i in range(3)]
        sliced3 = slice_context(
            store3,
            ["pkg.dispatcher:entrypoint"],
            max_tokens=8000,
            contracts=True,
            max_subtype_fanout=3,
        )
        assert "@megamorphic_dispatch_unbounded(count=20)" in "\n".join(
            e["text"] for e in sliced3["sections"]["downstream_dependencies"]
        )


def test_b2_rta_retains_dict_registered_factory_and_di_decorated_prod_subtypes(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "rta_registry_di"
    _write_tree(
        repo,
        {
            "pkg/__init__.py": "",
            "pkg/di.py": (
                "def service_component(cls):\n"
                "    return cls\n"
            ),
            "pkg/backends.py": (
                "from abc import ABC, abstractmethod\n"
                "from pkg.di import service_component\n\n"
                "class Backend(ABC):\n"
                "    @abstractmethod\n"
                "    def send(self, payload: str) -> None:\n"
                "        ...\n\n"
                "class ProdA(Backend):\n"
                "    def send(self, payload: str) -> None:\n"
                "        if not payload:\n"
                '            raise ValueError("prod_a_empty")\n\n'
                "class ProdB(Backend):\n"
                "    def send(self, payload: str) -> None:\n"
                "        if payload == 'bad':\n"
                '            raise KeyError("prod_b_bad_key")\n\n'
                "@service_component\n"
                "class ProdDecorated(Backend):\n"
                "    def send(self, payload: str) -> None:\n"
                "        if payload == 'timeout':\n"
                '            raise TimeoutError("prod_decorated_timeout")\n\n'
                "class DeadUnreferencedBackend(Backend):\n"
                "    def __init__(self) -> None:\n"
                "        self._endpoint = 'unused'\n"
                "    def send(self, payload: str) -> None:\n"
                "        _ = self._endpoint\n"
                '        raise RuntimeError("dead_unreferenced_error")\n'
            ),
            "pkg/runner.py": (
                "from pkg.backends import Backend, ProdA, ProdB\n\n"
                "HANDLERS = {'b': ProdB}\n\n"
                "def make_backend(kind: str) -> Backend:\n"
                "    if kind in HANDLERS:\n"
                "        cls = HANDLERS[kind]\n"
                "        return cls()\n"
                "    return ProdA()\n\n"
                "def dispatch_send(backend: Backend, payload: str) -> None:\n"
                '    """Dispatch payload to active production backend."""\n'
                "    msg = payload.strip()\n"
                "    backend.send(msg)\n\n"
                "def run_api(backend: Backend, payload: str) -> None:\n"
                "    dispatch_send(backend, payload)\n"
            ),
            "tests/test_runner.py": (
                "from pkg.backends import Backend\n"
                "from pkg.runner import dispatch_send\n\n"
                "class FakeTestBackend(Backend):\n"
                "    def send(self, payload: str) -> None:\n"
                '        raise ConnectionError("fake_test_only")\n\n'
                "def test_fake() -> None:\n"
                "    dispatch_send(FakeTestBackend(), 'x')\n"
            ),
        },
    )
    db_path = tmp_path / "registry.sqlite"
    sync_atomically(db_path, lambda s: s.sync_workspace(repo))

    with GraphStore(db_path, readonly=True) as store:
        targets = {
            r["target_id"]
            for r in store.rows(
                "SELECT target_id FROM edges WHERE source_id=? AND kind='CALLS'",
                ("pkg.runner:dispatch_send",),
            )
        }
        assert targets == {
            "pkg.backends:Backend.send",
            "pkg.backends:ProdA.send",
            "pkg.backends:ProdB.send",
            "pkg.backends:ProdDecorated.send",
        }

        sliced = slice_context(
            store, ["pkg.runner:run_api"], max_tokens=8000, contracts=True
        )
        dep_text = "\n".join(
            e["text"] for e in sliced["sections"]["downstream_dependencies"]
        )
        assert 'ValueError("prod_a_empty") [via send]' in dep_text
        assert 'KeyError("prod_b_bad_key") [via send]' in dep_text
        assert 'TimeoutError("prod_decorated_timeout") [via send]' in dep_text
        assert "dead_unreferenced_error" not in dep_text
        assert "fake_test_only" not in dep_text


def test_b2_megamorphic_impact_traverses_17th_plus_subtype_and_flags_fallback(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "mega_impact"
    subclasses = "\n".join(
        f"class Handler{i:02d}(EventHandler):\n"
        f"    def handle(self, ev: str) -> None:\n"
        f"        if not ev:\n"
        f'            raise ValueError("err_{i:02d}")\n'
        for i in range(20)
    )
    instantiations = "\n".join(f"        Handler{i:02d}()," for i in range(20))
    _write_tree(
        repo,
        {
            "pkg/__init__.py": "",
            "pkg/handlers.py": (
                "from abc import ABC, abstractmethod\n\n"
                "class EventHandler(ABC):\n"
                "    @abstractmethod\n"
                "    def handle(self, ev: str) -> None:\n"
                "        ...\n\n"
                f"{subclasses}"
            ),
            "pkg/boot.py": (
                "from pkg.handlers import (\n"
                + ",\n".join(f"    Handler{i:02d}" for i in range(20))
                + ",\n)\n\n"
                "def build_all() -> list:\n"
                f"    return [\n{instantiations}\n    ]\n"
            ),
            "pkg/dispatcher.py": (
                "from pkg.handlers import EventHandler\n\n"
                "def dispatch_one(handler: EventHandler, ev: str) -> None:\n"
                "    handler.handle(ev)\n\n"
                "def entrypoint(handler: EventHandler, ev: str) -> None:\n"
                "    dispatch_one(handler, ev)\n"
            ),
            "tests/test_dispatch.py": (
                "from pkg.boot import build_all\n"
                "from pkg.dispatcher import entrypoint\n\n"
                "def test_all_handlers() -> None:\n"
                "    for h in build_all():\n"
                '        entrypoint(h, "ok")\n'
            ),
        },
    )
    db_path = tmp_path / "mega_impact.sqlite"
    sync_atomically(db_path, lambda s: s.sync_workspace(repo))

    with GraphStore(db_path, readonly=True) as store:
        imp19 = query_call_impact(
            store, "pkg.handlers:Handler19.handle", max_depth=4
        )
        raw_callers = imp19["callers"]
        if isinstance(raw_callers, dict):
            caller_rows = [
                dict(zip(raw_callers["columns"], r)) for r in raw_callers["rows"]
            ]
        else:
            caller_rows = raw_callers
        caller_syms = [r["symbol"] for r in caller_rows]
        assert "pkg.dispatcher:dispatch_one" in caller_syms
        assert "pkg.dispatcher:entrypoint" in caller_syms
        assert "tests.test_dispatch:test_all_handlers" in caller_syms
        assert imp19["full_suite_fallback_required"] is True
