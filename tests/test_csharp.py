import json
import subprocess
from pathlib import Path

import pytest

from codegraph_slicer import (
    GraphStore,
    build_repo_map,
    extract_file,
    slice_context,
)
from codegraph_slicer.ast_extractor import is_test_path
from codegraph_slicer.lazy_slicer import _resolve_head_to_path, _resolve_target_to_paths, lazy_slice_context
from codegraph_slicer.slicer import query_call_impact
from codegraph_slicer.store import StaleSnapshotError


def _write(root: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def test_csharp_namespaces_types_and_usings():
    src = b"""global using System;
using static System.Math;
using AliasSvc = MyApp.Services.OrderService;
using MyApp.Models;

namespace MyApp.Controllers;

[ApiController]
[Route("api/[controller]")]
[Authorize]
public class OrdersController(IOrderService svc) : ControllerBase, IDisposable
{
    private readonly ILogger _logger;
    public string Title { get; set; } = "default";

    public OrdersController() : this(null!) {}

    [HttpGet("{id}")]
    [AllowAnonymous]
    public async Task<OrderDto> GetOrder(int id)
    {
        var item = new OrderItem();
        var res = await svc.GetAsync(id);
        this.Helper(res);
        return res;
    }

    private void Helper(OrderDto dto)
    {
        if (dto != null)
        {
            _logger?.Log(dto);
        }
    }

    public void Dispose() {}
}

public record OrderDto(int Id, string Name);
public struct Point { public int X; }
public interface IOrderService { Task<OrderDto> GetAsync(int id); }
public enum OrderStatus { Pending, Completed }
"""
    analysis = extract_file("src/Controllers/OrdersController.cs", src)
    assert analysis.module == "MyApp.Controllers.OrdersController"
    by_id = {s.symbol_id: s for s in analysis.symbols}
    assert "MyApp.Controllers.OrdersController:" in by_id
    ctrl = by_id["MyApp.Controllers.OrdersController:OrdersController"]
    assert "[Authorize]" in ctrl.signature
    assert "[ApiController]" in ctrl.signature
    get_order = by_id["MyApp.Controllers.OrdersController:OrdersController.GetOrder"]
    assert "[AllowAnonymous]" in get_order.signature
    assert "[HttpGet(\"{id}\")]" in get_order.signature
    assert "MyApp.Controllers.OrdersController:OrderDto" in by_id
    assert "MyApp.Controllers.OrdersController:Point" in by_id
    assert "MyApp.Controllers.OrdersController:IOrderService" in by_id
    assert "MyApp.Controllers.OrdersController:OrderStatus" in by_id

    edges_by_kind: dict[str, set[tuple[str, str]]] = {}
    for e in analysis.edges:
        edges_by_kind.setdefault(e.kind, set()).add((e.source, e.target))

    assert (ctrl.symbol_id, "MyApp.Controllers.OrdersController|ControllerBase") in edges_by_kind["INHERITS"]
    assert (ctrl.symbol_id, "MyApp.Controllers.OrdersController|Authorize") in edges_by_kind["USES_TYPE"]
    assert (get_order.symbol_id, "MyApp.Controllers.OrdersController|AllowAnonymous") in edges_by_kind["USES_TYPE"]
    assert (
        get_order.symbol_id,
        "MyApp.Controllers.OrdersController:IOrderService.GetAsync",
    ) in edges_by_kind["CALLS"]
    assert (
        get_order.symbol_id,
        "MyApp.Controllers.OrdersController:OrdersController.Helper",
    ) in edges_by_kind["CALLS"]
    assert (
        get_order.symbol_id,
        "MyApp.Controllers.OrdersController|OrderItem",
    ) in edges_by_kind["CALLS"]


def test_csharp_block_scoped_namespace_and_nested_types():
    src = b"""namespace MyApp.Domain
{
    public class Outer
    {
        public class Inner
        {
            public int Value() => 42;
        }
    }
}
"""
    analysis = extract_file("Domain/Outer.cs", src)
    assert analysis.module == "MyApp.Domain.Outer"
    sids = {s.symbol_id for s in analysis.symbols}
    assert "MyApp.Domain.Outer:Outer" in sids
    assert "MyApp.Domain.Outer:Outer.Inner" in sids
    assert "MyApp.Domain.Outer:Outer.Inner.Value" in sids


def test_csharp_sync_slice_impact_and_lazy(tmp_path):
    root = tmp_path / "cs_repo"
    _write(
        root,
        {
            "src/Models/Order.cs": """namespace Acme.Models;

public record Order(int Id, string Reference);
""",
            "src/Services/IOrderService.cs": """using Acme.Models;

namespace Acme.Services;

public interface IOrderService
{
    Order GetOrder(int id);
}
""",
            "src/Services/OrderService.cs": """using Acme.Models;

namespace Acme.Services;

public class OrderService : IOrderService
{
    public Order GetOrder(int id)
    {
        return new Order(id, "REF");
    }
}
""",
            "src/Controllers/OrdersController.cs": """using Acme.Models;
using Acme.Services;

namespace Acme.Controllers;

[Authorize]
public class OrdersController
{
    private readonly IOrderService _service;

    public OrdersController(IOrderService service)
    {
        _service = service;
    }

    [HttpGet("{id}")]
    [AllowAnonymous]
    public Order Get(int id)
    {
        return _service.GetOrder(id);
    }
}
""",
            "tests/Acme.Tests/OrdersControllerTests.cs": """using Acme.Controllers;
using Acme.Services;

namespace Acme.Tests;

public class OrdersControllerTests
{
    [Fact]
    public void Get_ReturnsOrder()
    {
        var svc = new OrderService();
        var ctrl = new OrdersController(svc);
        ctrl.Get(1);
    }
}
""",
        },
    )

    assert is_test_path("tests/Acme.Tests/OrdersControllerTests.cs")
    assert not is_test_path("src/Controllers/OrdersController.cs")

    db_path = tmp_path / "graph.sqlite"
    with GraphStore(db_path) as store:
        store.sync_workspace(root)
        assert len(store.rows("SELECT path FROM files")) == 5

        slice_res = slice_context(
            store,
            ["Acme.Controllers.OrdersController:OrdersController.Get"],
            max_tokens=4000,
        )
        slice_text = json.dumps(slice_res)
        assert "Get(int id)" in slice_text
        assert "IOrderService" in slice_text

        impact = query_call_impact(
            store,
            "Acme.Services.IOrderService:IOrderService.GetOrder",
            max_depth=2,
        )
        assert "Acme.Controllers.OrdersController:OrdersController.Get" in json.dumps(impact)

        repo_map = build_repo_map(store, max_tokens=4000)
        map_text = json.dumps(repo_map)
        assert "OrdersController" in map_text
        assert "OrderService" in map_text

    lazy_res = lazy_slice_context(root, ["src/Controllers/OrdersController.cs:OrdersController.Get"], max_tokens=4000)
    assert "Get(int id)" in json.dumps(lazy_res)


def test_csharp_namespaced_incremental_sync_reuses_unchanged_files(tmp_path):
    # A namespace-derived module (Acme.Core.A) differs from the path-derived
    # stem (Foo.A). That is not a disambiguation rename, so editing one file
    # must not force every namespaced file to be re-extracted.
    root = tmp_path / "repo"
    _write(
        root,
        {
            f"src/Foo/{n}.cs": f"namespace Acme.Core;\npublic class {n} {{ public void M() {{}} }}\n"
            for n in ("A", "B", "C")
        },
    )
    db = tmp_path / "graph.sqlite"
    with GraphStore(db) as store:
        first = store.sync_workspace(root)
        assert first["parsed_files"] == 3
        modules = {r["path"]: r["module"] for r in store.rows("SELECT path,module FROM files")}
        assert modules["src/Foo/A.cs"] == "Acme.Core.A"
    with (root / "src/Foo/A.cs").open("a", encoding="utf-8") as fh:
        fh.write("// edit\n")
    with GraphStore(db) as store:
        second = store.sync_workspace(root)
        assert (second["parsed_files"], second["cached_files"]) == (1, 2)
        store.assert_fresh()


def test_csharp_disambiguated_module_is_revisited_when_collision_clears(tmp_path):
    # Two files whose namespace+stem collide: one is renamed with a suffix.
    # Deleting the other must let the survivor reclaim the natural module.
    root = tmp_path / "repo"
    _write(
        root,
        {
            "src/A/Util.cs": "namespace Acme;\npublic class Util { public void M() {} }\n",
            "src/B/Util.cs": "namespace Acme;\npublic class Helper { public void N() {} }\n",
        },
    )
    db = tmp_path / "graph.sqlite"
    with GraphStore(db) as store:
        store.sync_workspace(root)
        modules = {r["path"]: r["module"] for r in store.rows("SELECT path,module FROM files")}
        assert sorted(modules.values()) == ["Acme.Util", "Acme.Util_cs"]
        renamed = next(p for p, m in modules.items() if m == "Acme.Util_cs")
        natural = next(p for p, m in modules.items() if m == "Acme.Util")
    (root / natural).unlink()
    with GraphStore(db) as store:
        store.sync_workspace(root)
        modules = {r["path"]: r["module"] for r in store.rows("SELECT path,module FROM files")}
        assert modules == {renamed: "Acme.Util"}


def _edges(analysis, kind: str) -> set[tuple[str, str]]:
    return {(e.source, e.target) for e in analysis.edges if e.kind == kind}


def test_csharp_types_in_sibling_namespaces_get_distinct_ids(tmp_path):
    # One file, two namespaces declaring the same type name, plus a nested
    # namespace block. Each type needs its own id, and the second class's
    # base edge and alias must not attach to the first class.
    src = b"""namespace One { public class Service { public void A() {} } }
namespace Two { public class Service : Base { public void B() {} } }
namespace One { namespace Inner { public class Service {} } }
"""
    analysis = extract_file("X.cs", src)
    assert analysis.module == "One.X"
    class_ids = [s.symbol_id for s in analysis.symbols if s.kind == "class"]
    assert len(class_ids) == len(set(class_ids)) == 3
    assert set(class_ids) == {"One.X:Service", "One.X:Two.Service", "One.X:One.Inner.Service"}
    method_ids = {s.symbol_id for s in analysis.symbols if s.kind == "method"}
    assert method_ids == {"One.X:Service.A", "One.X:Two.Service.B"}

    aliases = _edges(analysis, "ALIAS")
    assert ("One.Service", "One.X:Service") in aliases
    assert ("Two.Service", "One.X:Two.Service") in aliases
    assert ("One.Inner.Service", "One.X:One.Inner.Service") in aliases
    assert ("Two.Service", "One.X:Service") not in aliases
    inherits = _edges(analysis, "INHERITS")
    assert {src for src, _ in inherits} == {"One.X:Two.Service"}

    root = tmp_path / "repo"
    _write(
        root,
        {
            "X.cs": src.decode(),
            "Base.cs": "namespace Two;\npublic class Base { public void Run() {} }\n",
        },
    )
    with GraphStore(tmp_path / "g.sqlite") as store:
        store.sync_workspace(root)
        rows = {
            (r["source_id"], r["target_id"], r["kind"])
            for r in store.rows("SELECT source_id,target_id,kind FROM edges")
        }
    assert ("One.X:Two.Service", "Two.Base:Base", "INHERITS") in rows
    assert not any(s == "One.X:Service" and k == "INHERITS" for s, _, k in rows)
    assert ("One.X:", "One.X:Two.Service", "DEFINES") in rows
    assert ("One.X:Two.Service", "One.X:Two.Service.B", "DEFINES") in rows


def test_csharp_generic_arity_is_part_of_type_identity(tmp_path):
    src = b"""namespace N;
public class Foo {}
public class Foo<T> {}
public class Holder {
    private Foo<int> g;
    private Foo f;
    private List<Foo> all;
    public void Run() { Get<int>(); }
    private void Get<T>() {}
}
"""
    analysis = extract_file("N/A.cs", src)
    class_ids = [s.symbol_id for s in analysis.symbols if s.kind == "class"]
    assert len(class_ids) == len(set(class_ids))
    assert {"N.A:Foo", "N.A:Foo`1", "N.A:Holder"} == set(class_ids)
    uses = _edges(analysis, "USES_TYPE")
    assert ("N.A:Holder", "N.A:Foo`1") in uses
    assert ("N.A:Holder", "N.A:Foo") in uses
    assert not any(t.endswith("List") or t.endswith("List`1") for _, t in uses)
    assert ("N.Foo`1", "N.A:Foo`1") in _edges(analysis, "ALIAS")
    # A generic method invocation still names the method, not an arity-tagged type.
    assert ("N.A:Holder.Run", "N.A:Holder.Get") in _edges(analysis, "CALLS")

    root = tmp_path / "repo"
    _write(
        root,
        {
            "N/A.cs": src.decode(),
            "N/B.cs": "namespace N;\npublic class User { private Foo<string> x; private Foo y; }\n",
        },
    )
    with GraphStore(tmp_path / "g.sqlite") as store:
        store.sync_workspace(root)
        rows = {
            (r["source_id"], r["target_id"])
            for r in store.rows("SELECT source_id,target_id FROM edges WHERE kind='USES_TYPE'")
        }
    assert ("N.B:User", "N.A:Foo`1") in rows
    assert ("N.B:User", "N.A:Foo") in rows


def test_csharp_lone_generic_type_is_anchorable_by_source_name(tmp_path):
    # R1: arity only disambiguates `Foo` from `Foo<T>` in one scope. A lone
    # generic type keeps its source name in ids, so source-name anchors resolve.
    root = tmp_path / "repo"
    _write(
        root,
        {
            "src/App/Repo.cs": "namespace App;\npublic class Repo<T> {\n"
            "    public void Save(T i) { }\n"
            "    public class Page<U> { public void Next() { } }\n}\n",
            "src/App/Use.cs": "namespace App;\npublic class Use {\n"
            "    private Repo<int> r;\n"
            "    public void Run() { r.Save(1); new Repo<string>(); }\n}\n",
        },
    )
    anchors = {
        "Repo.Save": "App.Repo:Repo.Save",
        "App.Repo.Save": "App.Repo:Repo.Save",
        "src/App/Repo.cs:Repo.Save": "App.Repo:Repo.Save",
        "App.Repo": "App.Repo:Repo",
        "src/App/Repo.cs:Repo.Page.Next": "App.Repo:Repo.Page.Next",
    }
    with GraphStore(tmp_path / "g.sqlite") as store:
        store.sync_workspace(root)
        edges = {
            (r["source_id"], r["target_id"], r["kind"])
            for r in store.rows("SELECT source_id,target_id,kind FROM edges")
        }
        for anchor, sid in anchors.items():
            res = slice_context(store, [anchor], max_tokens=4000)
            assert [d["symbol"] for d in res["sections"]["target_implementations"]] == [sid], anchor
    # Cross-file `Repo<int>` references still bind by arity to the generic type.
    assert ("App.Use:Use", "App.Repo:Repo", "USES_TYPE") in edges
    assert ("App.Use:Use.Run", "App.Repo:Repo.Save", "CALLS") in edges
    assert ("App.Use:Use.Run", "App.Repo:Repo", "CALLS") in edges
    for anchor, sid in anchors.items():
        lazy = lazy_slice_context(root, [anchor], max_tokens=4000)
        assert [d["symbol"] for d in lazy["sections"]["target_implementations"]] == [sid], anchor


def test_csharp_partial_class_calls_resolve_across_parts(tmp_path):
    root = tmp_path / "repo"
    _write(
        root,
        {
            "Foo.cs": "namespace N;\npartial class Foo {\n"
            "    void Work() { Help(); this.Assist(); Run(); }\n}\n",
            "Foo.Helper.cs": "namespace N;\npartial class Foo : Base {\n"
            "    void Help() {}\n    void Assist() {}\n}\n",
            "Base.cs": "namespace N;\npublic class Base { public void Run() {} }\n",
        },
    )
    with GraphStore(tmp_path / "g.sqlite") as store:
        stats = store.sync_workspace(root)
        calls = {
            (r["source_id"], r["target_id"])
            for r in store.rows("SELECT source_id,target_id FROM edges WHERE kind='CALLS'")
        }
    assert ("N.Foo:Foo.Work", "N.Foo.Helper:Foo.Help") in calls
    assert ("N.Foo:Foo.Work", "N.Foo.Helper:Foo.Assist") in calls
    assert ("N.Foo:Foo.Work", "N.Base:Base.Run") in calls
    assert stats["unresolved_references"] == 0


def _impact_callers(store, sid: str) -> str:
    return json.dumps(query_call_impact(store, sid, max_depth=2))


def test_csharp_receiver_call_reaches_every_overload_of_another_type(tmp_path):
    # A09: the extractor cannot see another type's overload list, so `s.Act("hi")`
    # names Service.Act without a suffix. The string overload (Act#2) must still
    # see the caller; calls inside Service keep their argument-matched overload.
    root = tmp_path / "repo"
    _write(
        root,
        {
            "Service.cs": "namespace App;\npublic class Service {\n"
            "    public void Act(int x) {}\n"
            "    public void Act(string x) {}\n"
            "    public void Self(Service other) { Act(1); other.Act(\"s\"); }\n}\n",
            "Client.cs": "namespace App;\npublic class Client {\n"
            "    public void Run(Service s) { s.Act(\"hi\"); }\n}\n",
        },
    )
    with GraphStore(tmp_path / "g.sqlite") as store:
        store.sync_workspace(root)
        calls = {
            (r["source_id"], r["target_id"])
            for r in store.rows("SELECT source_id,target_id FROM edges WHERE kind='CALLS'")
        }
        assert "App.Client:Client.Run" in _impact_callers(store, "App.Service:Service.Act#2")
        assert "App.Client:Client.Run" in _impact_callers(store, "App.Service:Service.Act")
    assert ("App.Service:Service.Self", "App.Service:Service.Act") in calls
    assert ("App.Service:Service.Self", "App.Service:Service.Act#2") in calls
    self_targets = {t for s, t in calls if s == "App.Service:Service.Self"}
    assert self_targets == {"App.Service:Service.Act", "App.Service:Service.Act#2"}
    analysis = extract_file("Service.cs", (root / "Service.cs").read_bytes())
    own = {t for s, t in _edges(analysis, "CALLS") if s.endswith("Service.Self")}
    # Act(1) picks the int overload; other.Act("s") picks the string overload.
    assert own == {"App.Service:Service.Act", "App.Service:Service.Act#2"}
    lines = {
        (e.target, e.line) for e in analysis.edges if e.kind == "CALLS" and e.source.endswith("Service.Self")
    }
    assert lines == {("App.Service:Service.Act", 5), ("App.Service:Service.Act#2", 5)}


def test_csharp_same_type_receiver_call_selects_overload_by_argument(tmp_path):
    src = b"""namespace App;
public class Service {
    public void Act(int x) {}
    public void Act(string x) {}
    public void Self(Service other) { other.Act("s"); }
}
"""
    analysis = extract_file("Service.cs", src)
    own = {t for s, t in _edges(analysis, "CALLS") if s.endswith("Service.Self")}
    assert own == {"App.Service:Service.Act#2"}


def test_csharp_global_using_applies_to_every_file(tmp_path):
    # A10: `global using Lib;` in one file binds `Service` in every other file.
    root = tmp_path / "repo"
    _write(
        root,
        {
            "Lib/Service.cs": "namespace Lib;\npublic class Service { public void Run() {} }\n",
            "Client.cs": "namespace App;\npublic class Client { public void Go(Service s) { s.Run(); } }\n",
            "Globals.cs": "global using Lib;\n",
        },
    )
    with GraphStore(tmp_path / "g.sqlite") as store:
        store.sync_workspace(root)
        assert "App.Client:Client.Go" in _impact_callers(store, "Lib.Service:Service.Run")
        uses = {
            (r["source_id"], r["target_id"])
            for r in store.rows("SELECT source_id,target_id FROM edges WHERE kind='USES_TYPE'")
        }
    assert ("App.Client:Client.Go", "Lib.Service:Service") in uses


def test_csharp_top_level_statements_emit_calls(tmp_path):
    # A12: Program.cs with top-level statements and no type declarations.
    program = b"using App;\nvar svc = new Service();\nsvc.Run();\n"
    analysis = extract_file("Program.cs", program)
    calls = _edges(analysis, "CALLS")
    assert ("Program:", "Program|Service") in calls
    assert ("Program:", "Program|Service.Run") in calls

    root = tmp_path / "repo"
    _write(
        root,
        {
            "Program.cs": program.decode(),
            "Service.cs": "namespace App;\npublic class Service { public void Run() {} }\n",
        },
    )
    with GraphStore(tmp_path / "g.sqlite") as store:
        store.sync_workspace(root)
        stored = {
            (r["source_id"], r["target_id"])
            for r in store.rows("SELECT source_id,target_id FROM edges WHERE kind='CALLS'")
        }
    # query_call_impact leaves module-level callers out for every language
    # (Python module code too), so check the resolved edge itself.
    assert ("Program:", "App.Service:Service.Run") in stored
    assert ("Program:", "App.Service:Service") in stored


def test_csharp_attribute_usage_resolves_attribute_suffixed_class():
    # A16: `[Audit]` refers to class AuditAttribute.
    src = b"namespace N { class AuditAttribute : System.Attribute {} [Audit] class Service {} }"
    analysis = extract_file("N/A.cs", src)
    uses = _edges(analysis, "USES_TYPE")
    assert ("N.A:Service", "N.A:AuditAttribute") in uses
    assert ("N.A:Service", "N.A|Audit") not in uses
    # An attribute class declared without the suffix still binds by its own name.
    plain = extract_file("N/B.cs", b"namespace N { class Audit : System.Attribute {} [Audit] class Service {} }")
    assert ("N.B:Service", "N.B:Audit") in _edges(plain, "USES_TYPE")


def test_csharp_attribute_suffixed_class_in_another_file(tmp_path):
    root = tmp_path / "repo"
    _write(
        root,
        {
            "Audit.cs": "namespace N;\npublic class AuditAttribute : System.Attribute {}\n",
            "Service.cs": "namespace N;\n[Audit]\npublic class Service {}\n",
        },
    )
    with GraphStore(tmp_path / "g.sqlite") as store:
        store.sync_workspace(root)
        uses = {
            (r["source_id"], r["target_id"])
            for r in store.rows("SELECT source_id,target_id FROM edges WHERE kind='USES_TYPE'")
        }
    assert ("N.Service:Service", "N.Audit:AuditAttribute") in uses


def test_csharp_single_letter_and_framework_named_local_types_resolve():
    # A17: a concrete `class R` (or a local `class Task`) declared in the file is
    # not a type parameter or the framework type.
    src = b"""namespace N {
  public class R { public R() {} }
  public class Task { }
  public class User {
    public void Do(R p, Task t) { var x = new R(); }
    public void Gen<T>(T item) {}
  }
}"""
    analysis = extract_file("N/a.cs", src)
    uses = _edges(analysis, "USES_TYPE")
    calls = _edges(analysis, "CALLS")
    assert ("N.a:User.Do", "N.a:R") in uses
    assert ("N.a:User.Do", "N.a:R") in calls
    assert ("N.a:User.Do", "N.a:Task") in uses
    # A type parameter that names no declared type still produces no edge.
    assert not any(s == "N.a:User.Gen" for s, _ in uses)


def test_csharp_declarations_inside_conditional_compilation_are_indexed():
    # A11: #if/#elif/#else sections wrap declarations in preproc nodes; every
    # branch is indexed, as statement-level code inside #if already is.
    src = b"""#if DEBUG
using Dbg.Tools;
#endif
namespace N {
#if DEBUG
public class Dbg { public void Run() { Helper(); } void Helper() {} }
#elif TRACE
public class Tr { }
#else
public class Rel { }
#endif
public class C {
#if DEBUG
  private Dbg d;
  public void M() { d.Run(); }
#endif
  public void K() {}
}
}
#if DEBUG
public class Top { }
#endif
"""
    analysis = extract_file("N/a.cs", src)
    sids = {s.symbol_id for s in analysis.symbols}
    # Top is a root-level type outside any namespace block: it is global, so the
    # module is path-named and the types of block N carry their namespace.
    for sid in ("N.a:N.Dbg", "N.a:N.Dbg.Run", "N.a:N.Tr", "N.a:N.Rel", "N.a:N.C.M", "N.a:N.C.K", "N.a:Top"):
        assert sid in sids, sid
    calls = _edges(analysis, "CALLS")
    assert ("N.a:N.Dbg.Run", "N.a:N.Dbg.Helper") in calls
    # A field declared under #if still types its receiver.
    assert ("N.a:N.C.M", "N.a:N.Dbg.Run") in calls
    assert ("N.a:", "Dbg.Tools") in _edges(analysis, "IMPORTS")


def test_csharp_block_scoped_local_does_not_leak_past_its_block():
    # A14: a local declared in an inner block (or a foreach variable) that
    # shadows a field must not retype the field's later uses.
    src = b"""namespace N {
public class Other { public void Run() {} }
public class Real { public void Run() {} }
public class C {
  private Real service;
  public void M(bool b, Other[] xs) {
    if (b) { Other service = new Other(); service.Run(); }
    service.Run();
    foreach (Other service in xs) { service.Run(); }
    service.Run();
    switch (b) { case true: Other service = null; service.Run(); break; }
    service.Run();
  }
}
}
"""
    analysis = extract_file("N/C.cs", src)
    by_line = {(e.target, e.line) for e in analysis.edges if e.kind == "CALLS" and e.source == "N.C:C.M"}
    assert ("N.C:Other.Run", 7) in by_line
    assert ("N.C:Real.Run", 8) in by_line
    assert ("N.C:Other.Run", 8) not in by_line
    assert ("N.C:Other.Run", 9) in by_line
    assert ("N.C:Real.Run", 10) in by_line
    assert ("N.C:Other.Run", 10) not in by_line
    assert ("N.C:Other.Run", 11) in by_line
    assert ("N.C:Real.Run", 12) in by_line
    assert ("N.C:Other.Run", 12) not in by_line


def test_csharp_lambda_parameters_are_locals_of_the_lambda_body():
    # Every lambda and anonymous-method parameter shape binds a local for the
    # body: typed params resolve their member calls, untyped ones (including the
    # lone `x => ...`) are unknown receivers, not static calls on a type `x`.
    # The parameter ends with the lambda: the later `w.Spin()` is not a Widget call.
    src = b"""namespace N {
public class Widget { public void Spin() {} }
public class C {
  public void M(System.Collections.Generic.List<Widget> xs) {
    xs.ForEach((Widget w) => w.Spin());
    xs.Select(x => x.Foo());
    xs.Select((a, b) => a.Bar());
    Run(delegate(Widget d) { d.Spin(); });
    w.Spin();
  }
}
}
"""
    analysis = extract_file("N/C.cs", src)
    by_line = {(e.target, e.line) for e in analysis.edges if e.kind == "CALLS" and e.source == "N.C:C.M"}
    assert ("N.C:Widget.Spin", 5) in by_line
    assert ("?x.Foo", 6) in by_line
    assert ("N.C|x.Foo", 6) not in by_line
    assert ("?a.Bar", 7) in by_line
    assert ("N.C:Widget.Spin", 8) in by_line
    assert ("N.C:Widget.Spin", 9) not in by_line
    uses = {(e.target, e.line) for e in analysis.edges if e.kind == "USES_TYPE" and e.source == "N.C:C.M"}
    assert {("N.C:Widget", 5), ("N.C:Widget", 8)} <= uses


_RECEIVER_SHAPES_SRC = b"""using System.Collections.Generic;
namespace N {
public class Base { public void Hello() {} }
public class Repo { public void Save() {} }
public class Svc : Base {
  private string name;
  private Repo repo;
  public Svc() {}
  public Svc(int n) {}
  public void Put(decimal d) {}
  public void Put(Repo r) {}
  public void Put(char c) {}
  public void Put(float f) {}
  public void M(Repo r) {
    base.Hello();
    String.Join(",", name);
    System.Console.WriteLine();
    name.Trim();
    r.Holder.Save();
    var s = new Svc(5);
    repo?.Save();
    Put(1.5m);
    Put(new Repo());
    Put('x');
    Put(2.0f);
    Put(Compute());
    Put(r);
  }
}
public class Kid(Repo r) : Base(r) { }
public class Bag : List<Repo> { }
public class Solo {
  public static Solo Make() { return new Solo(); }
  public void G<T>(T item, string s) { Math.Clamp(1, 0, 2); item.Foo(); s.Foo(); }
}
}
"""


def _calls_by_line(analysis, source: str) -> dict[int, set[str]]:
    out: dict[int, set[str]] = {}
    for e in analysis.edges:
        if e.kind == "CALLS" and e.source == source:
            out.setdefault(e.line, set()).add(e.target)
    return out


def test_csharp_member_call_receiver_shapes():
    analysis = extract_file("N/C.cs", _RECEIVER_SHAPES_SRC)
    calls = _calls_by_line(analysis, "N.C:Svc.M")
    assert calls[15] == {"N.C:Base.Hello"}
    # Framework receivers (a builtin type name, System.*, a builtin-typed field)
    # are not project calls.
    assert 16 not in calls and 17 not in calls and 18 not in calls
    # A chained receiver with an unknown head stays an unresolved receiver call.
    assert calls[19] == {"?r.Holder.Save"}
    # `new` of the enclosing type also calls the argument-matched constructor.
    assert calls[20] == {"N.C:Svc", "N.C:Svc.Svc#2"}
    assert calls[21] == {"N.C:Repo.Save"}
    # A primary-constructor base and a generic base's type arguments.
    assert ("N.C:Kid", "N.C:Base") in _edges(analysis, "INHERITS")
    uses = _edges(analysis, "USES_TYPE")
    assert ("N.C:Kid", "N.C:Repo") in uses and ("N.C:Bag", "N.C:Repo") in uses


def test_csharp_same_type_call_selects_overload_by_literal_and_construction_argument():
    calls = _calls_by_line(extract_file("N/C.cs", _RECEIVER_SHAPES_SRC), "N.C:Svc.M")
    assert calls[22] == {"N.C:Svc.Put"}  # 1.5m is decimal
    assert calls[23] == {"N.C:Repo", "N.C:Svc.Put#2"}  # new Repo()
    assert calls[24] == {"N.C:Svc.Put#3"}  # 'x' is char
    assert calls[25] == {"N.C:Svc.Put#4"}  # 2.0f is float
    # An argument of unknown type keeps every same-arity overload; the bare
    # call it makes falls back to the base class.
    assert calls[26] == {"N.C:Svc.Put", "N.C:Svc.Put#2", "N.C:Svc.Put#3", "N.C:Svc.Put#4", "N.C:Base.Compute"}
    assert calls[27] == {"N.C:Svc.Put#2"}  # r is a Repo parameter


def test_csharp_construction_and_calls_on_builtin_or_type_parameter_receivers():
    analysis = extract_file("N/C.cs", _RECEIVER_SHAPES_SRC)
    # No explicit constructor: `new Solo()` calls the type only.
    assert _calls_by_line(analysis, "N.C:Solo.Make") == {33: {"N.C:Solo"}}
    # A framework static (Math.Clamp) and a method on a builtin-typed local are
    # not project calls; a call on a type-parameter-typed local stays an
    # unresolved receiver.
    assert _calls_by_line(analysis, "N.C:Solo.G") == {34: {"?item.Foo"}}


class _ListProvider:
    def __init__(self, paths: list[str]):
        self.paths = paths

    def list_files(self) -> list[str]:
        return list(self.paths)

    def file_exists(self, rel_path: str) -> bool:
        return rel_path in self.paths


def test_csharp_lazy_heads_and_call_targets_find_files_off_the_namespace_path():
    # A C# namespace need not mirror folders. A dotted head or call target finds
    # its file under a source root, else by path suffix, else as the one file
    # named after the class; two such files are ambiguous.
    provider = _ListProvider(
        ["src/Acme/Root.cs", "lib/Acme/Svc.cs", "Project/Services/Billing.cs", "a/Dup.cs", "b/Dup.cs"]
    )
    assert _resolve_head_to_path(provider, "Acme.Root") == "src/Acme/Root.cs"
    assert _resolve_head_to_path(provider, "Acme.Svc") == "lib/Acme/Svc.cs"
    assert _resolve_head_to_path(provider, "Acme.Core.Billing") == "Project/Services/Billing.cs"
    assert _resolve_head_to_path(provider, "Acme.Dup") is None
    assert _resolve_head_to_path(provider, "Dup") is None
    by_name = {"Billing.cs": ["Project/Services/Billing.cs"], "Svc.cs": ["lib/Acme/Svc.cs"]}
    src = "src/Acme/Root.cs"
    assert _resolve_target_to_paths(provider, "Acme.Core|Billing.Charge", src, [], by_name) == [
        "Project/Services/Billing.cs"
    ]
    assert _resolve_target_to_paths(provider, "Acme|Svc.Run", src, [], by_name) == ["lib/Acme/Svc.cs"]
    assert _resolve_target_to_paths(provider, "Acme.Root|Root.Go", src, [], by_name) == ["src/Acme/Root.cs"]
    assert _resolve_target_to_paths(provider, "?x.Go", src, [], by_name) == []


def test_csharp_contract_raises_from_standalone_method_body():
    # A bare C# method parses without error as a top-level local function, so the
    # class-wrapper retry must also fire when no method node is found.
    from codegraph_slicer.contracts import extract_direct_contract

    body = "public void Check() { throw new FooException(); }"
    contract = extract_direct_contract(body, "X.cs")
    assert contract.raises == (("FooException", "FooException"),)


def test_csharp_return_hint_ignores_local_functions_and_lambdas(tmp_path):
    root = tmp_path / "src"
    _write(
        root,
        {
            "Svc.cs": (
                "public class Svc\n{\n"
                "    public int Foo(int x)\n    {\n"
                + "        // filler\n" * 22
                + "        return x + 1;\n"
                "        int Local() { return 99; }\n"
                "    }\n"
                "    public int Bar(int x)\n    {\n"
                + "        // filler\n" * 22
                + "        return x + 2;\n"
                "        Func<int, int> f = a => { return 77; };\n"
                "    }\n}\n"
            ),
            "Use.cs": (
                "public class Use\n{\n"
                "    public int Run(Svc s) { return s.Foo(1) + s.Bar(1); }\n}\n"
            ),
        },
    )
    with GraphStore(tmp_path / "g.sqlite") as g:
        g.sync_workspace(root)
        res = slice_context(g, ["Use.cs:Use.Run"], max_tokens=4000)
    txt = "\n".join(d["text"] for d in res["sections"]["downstream_dependencies"])
    assert "returns: x + 1;" in txt
    assert "returns: x + 2;" in txt
    assert "returns: 99;" not in txt
    assert "returns: 77;" not in txt


def _sync_rows(tmp_path, files: dict[str, str]):
    root = tmp_path / "repo"
    _write(root, files)
    with GraphStore(tmp_path / "g.sqlite") as store:
        stats = store.sync_workspace(root)
        edges = {
            (r["source_id"], r["target_id"], r["kind"])
            for r in store.rows("SELECT source_id,target_id,kind FROM edges")
        }
        diags = [
            (r["source_id"], r["target"], r["kind"])
            for r in store.rows("SELECT source_id,target,kind FROM diagnostics")
        ]
    return stats, edges, diags


def test_csharp_unresolved_attribute_reports_one_diagnostic(tmp_path):
    # R4: `[HttpGet]` names HttpGetAttribute or HttpGet; one reference, one row.
    stats, _, diags = _sync_rows(
        tmp_path, {"C.cs": "namespace N;\npublic class C {\n [HttpGet]\n public void Get() {}\n}\n"}
    )
    uses = [d for d in diags if d[2] == "USES_TYPE"]
    assert len(uses) == 1, uses
    assert uses[0][1].endswith("HttpGetAttribute")
    assert stats["unresolved_references"] == 1


def test_csharp_attribute_bound_in_another_file_leaves_no_diagnostic(tmp_path):
    # R4: once `[Audit]` binds to AuditAttribute, the `Audit` spelling is not a miss.
    _, edges, diags = _sync_rows(
        tmp_path,
        {
            "Audit.cs": "namespace N.Svc;\npublic class AuditAttribute {}\n",
            "S.cs": "namespace N.Svc;\n[Audit]\npublic class Service {}\n",
        },
    )
    assert ("N.Svc.S:Service", "N.Svc.Audit:AuditAttribute", "USES_TYPE") in edges
    assert diags == []


def test_csharp_attribute_without_suffix_binds_across_files(tmp_path):
    # R4: an attribute class named without the suffix still binds by its own name.
    _, edges, diags = _sync_rows(
        tmp_path,
        {
            "Audit.cs": "namespace N;\npublic class Audit {}\n",
            "S.cs": "namespace N;\n[Audit]\npublic class Service {}\n",
        },
    )
    assert ("N.S:Service", "N.Audit:Audit", "USES_TYPE") in edges
    assert diags == []


def test_csharp_namespace_qualified_static_call_binds_the_type(tmp_path):
    # C8: `Lib.Other.Run()` parses as a member access chain; a chain headed by
    # no local or field names a type, while `loc.Inner.Make()` stays an instance
    # call and a generic step keeps the chain off the type path.
    _, edges, diags = _sync_rows(
        tmp_path,
        {
            "a.cs": (
                "namespace Lib { public class Other { public static void Run() {} } }\n"
                "namespace App { public class A { Svc fld; public void Go(Svc loc) {"
                " Lib.Other.Run(); Util.Tools.Helper.Make(); loc.Inner.Make(); fld.Inner.Make();"
                " Lib.Box<int>.Make(); } } }\n"
            ),
            "U.cs": "namespace Util.Tools;\npublic static class Helper { public static int Make() => 1; }\n",
            "S.cs": "namespace App;\npublic class Svc { public Svc Inner; public void Make() {} }\n",
        },
    )
    calls = {t for s, t, k in edges if s == "Lib.a:App.A.Go" and k == "CALLS"}
    assert calls == {"Lib.a:Other.Run", "Util.Tools.U:Helper.Make"}
    assert sorted(t for _, t, k in diags if k == "CALLS") == ["?Lib.Box<int>.Make", "?fld.Inner.Make", "?loc.Inner.Make"]


def test_csharp_overloads_admit_optional_and_params_arities():
    # C7: an overload needing defaults or a params expansion is admissible; an
    # exact parameter count still wins a tie, and nothing admissible falls back
    # to the unsuffixed name.
    src = b"""namespace N;
class C {
  void M(string x) {}
  void M(int x = 0) {}
  void P(int a) {}
  void P(params int[] a) {}
  void Q(int a, int b) {}
  void Q(string s, int b = 0) {}
  void R(int a) {}
  void R(int a, int b = 0) {}
  void S(int a) {}
  void V(int a) {}
  void V(params int[] a) {}
  void W(string s) {}
  void W(int a, int b = 0) {}
  void X(int a) {}
  void X(int a, params int[] r) {}
  void Go() { M(); P(1,2,3); Q("s"); R(1); S(); V(5); W(5); X(1); }
}
"""
    calls = {e.target for e in extract_file("N/C.cs", src).edges if e.kind == "CALLS"}
    assert calls == {"N.C:C.M#2", "N.C:C.P#2", "N.C:C.Q#2", "N.C:C.R", "N.C:C.S", "N.C:C.V", "N.C:C.W#2", "N.C:C.X"}


def test_csharp_constructor_initializer_calls_are_scanned():
    # C6: `: this(...)` and `: base(...)` run their arguments with the
    # constructor's parameters in scope, then call the delegated constructor.
    src = b"""namespace A;
public class Base { public Base(int x) {} }
public class Svc : Base {
    public Svc() : this(Helper()) {}
    public Svc(int a) : base(Helper2(a)) {}
    public Svc(Base b, int c) : this(b.Size()) {}
    static int Helper() => 1;
    static int Helper2(int v) => v;
}
"""
    calls = {(e.source, e.target) for e in extract_file("A/Svc.cs", src).edges if e.kind == "CALLS"}
    assert calls == {
        ("A.Svc:Svc.Svc", "A.Svc:Svc.Helper"),
        ("A.Svc:Svc.Svc", "A.Svc:Svc.Svc#2"),
        ("A.Svc:Svc.Svc#2", "A.Svc:Svc.Helper2"),
        ("A.Svc:Svc.Svc#2", "A.Svc:Base"),
        ("A.Svc:Svc.Svc#3", "A.Svc:Base.Size"),
        ("A.Svc:Svc.Svc#3", "A.Svc:Svc.Svc#2"),
    }


def test_csharp_extension_method_call_links_static_method(tmp_path):
    # F14: `g.Twice()` on a Foo receiver calls the extension Ext.Twice(this Foo).
    stats, edges, diags = _sync_rows(
        tmp_path,
        {
            "A.cs": (
                "namespace N;\nclass Foo {}\n"
                "static class Ext { public static int Twice(this Foo f) { return 2; } }\n"
                "class U { int Go(Foo g) { return g.Twice(); } }\n"
            ),
        },
    )
    assert ("N.A:U.Go", "N.A:Ext.Twice", "CALLS") in edges
    assert diags == []


def test_csharp_extension_method_in_another_file_reaches_subtype_receiver(tmp_path):
    # F14: the extension lives in another file and extends the receiver's base.
    _, edges, diags = _sync_rows(
        tmp_path,
        {
            "Foo.cs": "namespace N;\npublic class Foo {}\npublic class Bar : Foo {}\n",
            "Ext.cs": "namespace N.X;\npublic static class Ext { public static int Twice(this N.Foo f) => 2; }\n",
            "U.cs": "namespace N;\nusing N.X;\nclass U { int Go(Bar b) { return b.Twice(); } }\n",
        },
    )
    assert ("N.U:U.Go", "N.X.Ext:Ext.Twice", "CALLS") in edges
    assert [d for d in diags if d[2] == "CALLS"] == []


def test_csharp_instance_method_wins_over_extension(tmp_path):
    # F14: an inherited instance member of the same name hides the extension method.
    _, edges, _ = _sync_rows(
        tmp_path,
        {
            "Foo.cs": "namespace N;\npublic class Foo { public int Twice() => 1; }\npublic class Bar : Foo {}\n",
            "Ext.cs": "namespace N;\npublic static class Ext { public static int Twice(this Foo f) => 2; }\n",
            "U.cs": "namespace N;\nclass U { int Go(Bar b) { return b.Twice(); } }\n",
        },
    )
    assert ("N.U:U.Go", "N.Foo:Foo.Twice", "CALLS") in edges
    assert ("N.U:U.Go", "N.Ext:Ext.Twice", "CALLS") not in edges


def test_csharp_extension_method_needs_its_namespace_in_scope(tmp_path):
    # C5: two namespaces extend the same type; the caller imports only one.
    _, edges, _ = _sync_rows(
        tmp_path,
        {
            "Svc.cs": "namespace Shared;\npublic class Svc {}\n",
            "A.cs": "namespace ExtA;\npublic static class ExtA { public static int M(this Shared.Svc s) => 1; }\n",
            "B.cs": "namespace ExtB;\npublic static class ExtB { public static int M(this Shared.Svc s) => 2; }\n",
            "U.cs": "namespace App;\nusing ExtB;\nclass U { int Go(Shared.Svc s) { return s.M(); } }\n",
        },
    )
    calls = {t for s, t, k in edges if s == "App.U:U.Go" and k == "CALLS"}
    assert calls == {"ExtB.B:ExtB.M"}


def test_csharp_extension_method_in_enclosing_global_or_static_imported_scope(tmp_path):
    # C5: an enclosing namespace, the global namespace and `using static` all
    # bring extension methods into scope without a namespace `using`.
    _, edges, _ = _sync_rows(
        tmp_path,
        {
            "Svc.cs": "namespace Shared;\npublic class Svc {}\n",
            "Outer.cs": "namespace App;\npublic static class OuterExt { public static int A(this Shared.Svc s) => 1; }\n",
            "Glob.cs": "public static class GlobExt { public static int B(this Shared.Svc s) => 2; }\n",
            "Stat.cs": "namespace Lib;\npublic static class StatExt { public static int C(this Shared.Svc s) => 3; }\n",
            "U.cs": (
                "namespace App.Inner;\nusing static Lib.StatExt;\n"
                "class U { int Go(Shared.Svc s) { return s.A() + s.B() + s.C(); } }\n"
            ),
        },
    )
    calls = {t for s, t, k in edges if s == "App.Inner.U:U.Go" and k == "CALLS"}
    assert calls == {"App.Outer:OuterExt.A", "Glob:GlobExt.B", "Lib.Stat:StatExt.C"}


def test_csharp_tuple_names_and_type_params_are_not_type_uses():
    # F17: tuple element names and multi-letter type parameters name no type.
    src = b"""namespace N {
class Foo {}
class C {
  (Foo a, Foo b) Pair() { return default; }
  Foo M<TKey>(TKey k) { TKey local = k; return null; }
}
class G<TValue> { TValue v; Foo Get(TValue x) => null; }
}"""
    uses = _edges(extract_file("N/C.cs", src), "USES_TYPE")
    targets = {t for _, t in uses}
    assert ("N.C:C.Pair", "N.C:Foo") in uses
    assert ("N.C:G.Get", "N.C:Foo") in uses
    assert not {t for t in targets if t.endswith(("|a", "|b", "|TKey", "|TValue"))}, targets


def test_csharp_attribute_alternatives_survive_module_disambiguation(tmp_path):
    # R4: a renamed module rewrites the alternatives together with their edges.
    _, _, diags = _sync_rows(
        tmp_path,
        {
            "A/Z.py": "def f():\n    return 1\n",
            "Z.cs": "namespace A;\npublic class C {\n [HttpGet]\n public void Get() {}\n}\n",
        },
    )
    assert diags == [("A.Z_cs:C.Get", "A.Z_cs.HttpGetAttribute", "USES_TYPE")]


def test_csharp_operator_indexer_event_destructor_and_accessor_bodies_get_symbols():
    # F11: every executable member is a symbol that owns the calls in its body,
    # named as the CLR names it (op_Addition, Item, Finalize, op_Explicit).
    src = b"""namespace N;
public class A { public void Go() {} }
public class B {
    A a = new A();
    public static B operator +(B x, B y) { var q = new A(); q.Go(); return x; }
    public int this[int i] { get { var q = new A(); q.Go(); return i; } }
    public event System.Action E { add { var q = new A(); q.Go(); } remove { } }
    ~B() { var q = new A(); q.Go(); }
    public int P { get { var q = new A(); q.Go(); return 1; } }
    public static explicit operator int(B b) { var q = new A(); q.Go(); return 1; }
    public static B operator -(B x) => x.Neg();
    public int Q => new A().Go2();
    public int Auto { get; set; } = 3;
    B Neg() => this;
}
"""
    fa = extract_file("X.cs", src)
    sids = {s.symbol_id for s in fa.symbols}
    calls = {(e.source, e.target, e.line) for e in fa.edges if e.kind == "CALLS"}
    for line, member in [
        (5, "op_Addition"),
        (6, "Item"),
        (7, "E"),
        (8, "Finalize"),
        (9, "P"),
        (10, "op_Explicit"),
    ]:
        sid = f"N.X:B.{member}"
        assert sid in sids, (sid, sorted(sids))
        assert (sid, "N.X:A.Go", line) in calls, (sid, sorted(calls))
        assert ("N.X:B", "N.X:A.Go", line) not in calls
    assert ("N.X:B.op_UnaryNegation", "N.X:B.Neg", 11) in calls
    assert "N.X:B.Q" in sids and ("N.X:B.Q", "N.X:A", 12) in calls
    assert "N.X:B.Auto" not in sids
    assert ("N.X:B", "N.X:A", 4) in calls


def test_csharp_constructor_field_init_is_not_a_mutation_like_java():
    from codegraph_slicer.contracts import extract_direct_contract

    java = extract_direct_contract(
        'public Foo(Repo r){ this.repo = r; if(r==null) throw new IllegalArgumentException("r"); }', "A.java"
    )
    cs = extract_direct_contract(
        'public Foo(Repo r){ this._repo = r; if(r==null) throw new ArgumentNullException("r"); }', "A.cs"
    )
    assert java.mutates == ()
    assert cs.mutates == ()


def test_csharp_method_contract_matches_java_shape():
    from codegraph_slicer.contracts import extract_direct_contract

    body = """public void Save(Item x) {
  if (x == null) throw new ArgumentNullException("x");
  int neg = -this.offset;
  this.items.Add(x);
  this.count++;
  this.flag = !this.flag;
  try { Helper(); } catch (IOException ex) { Log(ex); }
  Action r = () => { this.other = 1; throw new InvalidOperationException("lam"); };
  Func<int> d = delegate { this.dele = 3; return 1; };
  void Local() { this.local = 2; throw new NotSupportedException("loc"); }
}"""
    c = extract_direct_contract(body, "Store.cs")
    assert c.requires == (("not (x == null)", "ArgumentNullException"),)
    assert c.raises == (('ArgumentNullException("x")', "ArgumentNullException"),)
    assert c.mutates == ("this.items", "this.count", "this.flag")
    caught = dict(c.caught_by_callee)
    assert caught["Helper"] == frozenset({"IOException"})
    assert caught["Log"] == frozenset()
    assert caught["Add"] == frozenset()


def test_csharp_contract_catch_declaration_and_qualified_throw():
    from codegraph_slicer.contracts import extract_direct_contract

    covered = extract_direct_contract(
        "public void A() { try { throw new System.ArgumentException(\"a\"); } catch (ArgumentException) { } }",
        "A.cs",
    )
    assert covered.raises == ()
    filtered = extract_direct_contract(
        "public void B() { try { throw new System.ArgumentException(\"b\"); }"
        " catch (ArgumentException ex) when (ex.ParamName == null) { } }",
        "B.cs",
    )
    assert filtered.raises == (('System.ArgumentException("b")', "ArgumentException"),)
    guarded = extract_direct_contract(
        "public void C(int n) { if ((n < 0) || (n > 9)) { throw new ArgumentOutOfRangeException(\"n\", 7); } }",
        "C.cs",
    )
    assert guarded.requires == (("not ((n < 0) || (n > 9))", "ArgumentOutOfRangeException"),)
    assert guarded.raises == (('ArgumentOutOfRangeException("n")', "ArgumentOutOfRangeException"),)
    narrow = extract_direct_contract(
        "public void D() { try { throw new CodeException(42); } catch (IOException) { } }",
        "D.cs",
    )
    assert narrow.raises == (("CodeException(42)", "CodeException"),)


def test_csharp_contracts_on_callee_stub_match_java(tmp_path):
    pad = "".join(f"        int v{i} = amount + {i};\n" for i in range(12))
    root = tmp_path / "src"
    _write(
        root,
        {
            "OrderValidator.cs": "namespace Acme;\n\npublic class OrderValidator {\n"
            "    private int validationCount = 0;\n\n"
            "    public void ValidateAmount(int amount, string currency) {\n"
            "        if (amount <= 0) {\n"
            '            throw new ArgumentException("E_SCHEMA: amount must be > 0");\n'
            "        }\n"
            "        this.validationCount = this.validationCount + 1;\n"
            f"{pad}    }}\n}}\n",
            "CheckoutHandler.cs": "namespace Acme;\n\npublic class CheckoutHandler {\n"
            "    private readonly OrderValidator _validator;\n\n"
            "    public CheckoutHandler(OrderValidator validator) {\n"
            "        this._validator = validator;\n    }\n\n"
            "    public string Checkout(int amount, string currency) {\n"
            "        this._validator.ValidateAmount(amount, currency);\n"
            '        return "OK";\n    }\n}\n',
        },
    )
    with GraphStore(tmp_path / "graph.sqlite") as store:
        store.sync_workspace(root)
        res = slice_context(
            store, ["Acme.CheckoutHandler:CheckoutHandler.Checkout"], max_tokens=8000, contracts=True
        )
    text = "\n".join(e["text"] for group in res["sections"].values() for e in group)
    assert "// @requires: not (amount <= 0)" in text
    assert '// @raises: ArgumentException("E_SCHEMA: amount must be > 0")' in text
    assert "// @mutates: this.validationCount" in text


def _module_and_symbol_ids(db: Path) -> tuple[list, list]:
    with GraphStore(db) as store:
        files = sorted((r["path"], r["module"]) for r in store.rows("SELECT path,module FROM files"))
        syms = sorted((r["file_path"], r["symbol_id"]) for r in store.rows("SELECT file_path,symbol_id FROM symbols"))
    return files, syms


def test_csharp_namespace_collision_ids_do_not_depend_on_sync_history(tmp_path):
    # B/Util.cs holds the natural module Lib.Util. Adding A/Util.cs in the same
    # namespace must reassign both the way a clean sync would (path order), so
    # the unchanged holder B is a collision participant too.
    src = "namespace Lib { public class Util { public void M() {} } }\n"
    root = tmp_path / "repo"
    _write(root, {"B/Util.cs": src})
    incremental = tmp_path / "inc.sqlite"
    with GraphStore(incremental) as store:
        store.sync_workspace(root)
    _write(root, {"A/Util.cs": src})
    with GraphStore(incremental) as store:
        store.sync_workspace(root)
        store.assert_fresh()
    clean = tmp_path / "clean.sqlite"
    with GraphStore(clean) as store:
        store.sync_workspace(root)
    assert _module_and_symbol_ids(incremental) == _module_and_symbol_ids(clean)
    files, _ = _module_and_symbol_ids(incremental)
    assert files == [("A/Util.cs", "Lib.Util"), ("B/Util.cs", "Lib.Util_cs")]


def test_csharp_global_type_before_block_namespace_keeps_its_own_identity():
    # C2: only a file-scoped namespace moves root-level types into a namespace.
    # A root-level type next to a block namespace is in the global namespace.
    src = b"class Foo { void A(){} }\nnamespace N { class Foo { void B(){} } }\n"
    analysis = extract_file("X.cs", src)
    kinds = sorted((s.kind, s.symbol_id) for s in analysis.symbols if s.kind != "module")
    assert analysis.module == "X"
    assert kinds == [("class", "X:Foo"), ("class", "X:N.Foo"), ("method", "X:Foo.A"), ("method", "X:N.Foo.B")]
    aliases = _edges(analysis, "ALIAS")
    assert ("N.Foo", "X:N.Foo") in aliases
    assert ("__default_ns__.Foo", "X:Foo") in aliases


def test_csharp_namespace_block_usings_do_not_leak_into_sibling_blocks(tmp_path):
    # C3: a using directive inside a namespace block is visible only in that block.
    src = b"""using Shared = Lib.Base;
namespace A { using Tool = Lib.One; class X { void M(){ Tool.Go(); Shared.Run(); } } }
namespace B { using Tool = Lib.Two; class Y { void M(){ Tool.Go(); } } }
namespace C { class Z { void M(){ Tool.Go(); } } }
"""
    calls = _edges(extract_file("a.cs", src), "CALLS")
    assert ("A.a:X.M", "Lib.One.Go") in calls
    assert ("A.a:X.M", "Lib.Two.Go") not in calls
    assert ("A.a:X.M", "Lib.Base.Run") in calls
    assert ("A.a:B.Y.M", "Lib.Two.Go") in calls
    assert ("A.a:B.Y.M", "Lib.One.Go") not in calls
    assert not any(src_id == "A.a:C.Z.M" and t.startswith("Lib.") for src_id, t in calls)
    lib = "namespace Lib { class Base { public static void Run(){} } class One { public static void Go(){} } class Two { public static void Go(){} } }\n"
    _, edges, _ = _sync_rows(tmp_path, {"a.cs": src.decode(), "Lib.cs": lib})
    linked = {(s, t) for s, t, k in edges if k == "CALLS"}
    assert ("A.a:X.M", "Lib.Lib:One.Go") in linked
    assert ("A.a:X.M", "Lib.Lib:Base.Run") in linked
    assert ("A.a:B.Y.M", "Lib.Lib:Two.Go") in linked
    assert not any(s == "A.a:C.Z.M" for s, _ in linked)


def test_csharp_global_using_alias_applies_to_every_file(tmp_path):
    # C4: `global using Gateway = Lib.Service;` binds Gateway in every file of the
    # project, for type uses and for calls through a Gateway-typed receiver.
    _, edges, _ = _sync_rows(
        tmp_path,
        {
            "Lib/S.cs": "namespace Lib;\npublic class Service { public void Run() {} }\n",
            "G.cs": "global using Gateway = Lib.Service;\n",
            "C.cs": "namespace App;\npublic class Client { public void Go(Gateway g) { g.Run(); } }\n",
        },
    )
    assert ("App.C:Client.Go", "Lib.S:Service", "USES_TYPE") in edges
    assert ("App.C:Client.Go", "Lib.S:Service.Run", "CALLS") in edges


_TWO_PROJECTS = {
    "A/A.csproj": "<Project/>",
    "B/B.csproj": "<Project/>",
    "A/G.cs": "global using LibA;\nglobal using Gateway = LibA.Service;\n",
    "B/G.cs": "global using LibB;\n",
    "LibA/S.cs": "namespace LibA;\npublic class Service { public void Run() {} }\n",
    "LibB/S.cs": "namespace LibB;\npublic class Service { public void Run() {} }\n",
    "B/C.cs": "namespace AppB;\npublic class Client { public void Go(Service s) { s.Run(); } }\n",
    "B/D.cs": "namespace AppB;\npublic class Other { public void Go(Gateway g) {} }\n",
}


def _client_type_uses(edges) -> set[tuple[str, str]]:
    return {(s, t) for s, t, k in edges if k == "USES_TYPE" and s.startswith("AppB.")}


def test_csharp_global_using_is_scoped_to_its_csproj(tmp_path):
    # C4: a global using applies to its own project (nearest enclosing .csproj),
    # so project B's Service is LibB's and project A's alias is unknown in B.
    _, edges, _ = _sync_rows(tmp_path, _TWO_PROJECTS)
    assert _client_type_uses(edges) == {("AppB.C:Client.Go", "LibB.S:Service")}
    assert ("AppB.C:Client.Go", "LibB.S:Service.Run", "CALLS") in edges


def test_csharp_global_using_applies_repo_wide_without_csproj(tmp_path):
    files = {k: v for k, v in _TWO_PROJECTS.items() if not k.endswith(".csproj")}
    files.pop("B/G.cs")
    _, edges, _ = _sync_rows(tmp_path, files)
    assert _client_type_uses(edges) == {
        ("AppB.C:Client.Go", "LibA.S:Service"),
        ("AppB.D:Other.Go", "LibA.S:Service"),
    }


def test_csharp_csproj_change_rebinds_and_marks_snapshot_stale(tmp_path):
    # With no .csproj every global using is repo-wide; adding B/B.csproj alone
    # (no source change) must rescope them on the next sync.
    files = {k: v for k, v in _TWO_PROJECTS.items() if not k.endswith(".csproj")}
    root = tmp_path / "repo"
    _write(root, files)
    db = tmp_path / "g.sqlite"
    with GraphStore(db) as store:
        store.sync_workspace(root)
        edges = {(r["source_id"], r["target_id"], r["kind"]) for r in store.rows("SELECT source_id,target_id,kind FROM edges")}
    assert ("AppB.C:Client.Go", "LibA.S:Service") in _client_type_uses(edges)
    _write(root, {"B/B.csproj": "<Project/>"})
    with GraphStore(db) as store:
        with pytest.raises(StaleSnapshotError):
            store.assert_fresh()
        store.sync_workspace(root)
        store.assert_fresh()
        edges = {(r["source_id"], r["target_id"], r["kind"]) for r in store.rows("SELECT source_id,target_id,kind FROM edges")}
    assert _client_type_uses(edges) == {("AppB.C:Client.Go", "LibB.S:Service")}


def test_csharp_global_using_is_scoped_to_its_csproj_in_a_git_snapshot(tmp_path):
    root = tmp_path / "repo"
    _write(root, _TWO_PROJECTS)
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.email=f@example.invalid", "-c", "user.name=F", "commit", "-qm", "x"]):
        subprocess.run(["git", *args], cwd=root, check=True)
    with GraphStore(tmp_path / "g.sqlite") as store:
        store.sync_git_tree(root, "HEAD")
        store.assert_fresh()
        edges = {(r["source_id"], r["target_id"], r["kind"]) for r in store.rows("SELECT source_id,target_id,kind FROM edges")}
    assert _client_type_uses(edges) == {("AppB.C:Client.Go", "LibB.S:Service")}


def test_csharp_scoped_sync_finds_the_csproj_above_its_scope(tmp_path):
    # B/B.csproj sits above the indexed scope B/Src; its files are still project B
    # and do not take the global using of Tools/, which is in no project.
    root = tmp_path / "repo"
    _write(
        root,
        {
            "B/B.csproj": "<Project/>",
            "B/Src/G.cs": "global using LibB;\n",
            "B/Src/C.cs": _TWO_PROJECTS["B/C.cs"],
            "Tools/G.cs": "global using LibA;\n",
            "LibA/S.cs": _TWO_PROJECTS["LibA/S.cs"],
            "LibB/S.cs": _TWO_PROJECTS["LibB/S.cs"],
        },
    )
    with GraphStore(tmp_path / "g.sqlite") as store:
        store.sync_workspace(root, scope=["B/Src", "Tools", "LibA", "LibB"])
        store.assert_fresh()
        edges = {(r["source_id"], r["target_id"], r["kind"]) for r in store.rows("SELECT source_id,target_id,kind FROM edges")}
    assert _client_type_uses(edges) == {("AppB.C:Client.Go", "LibB.S:Service")}


def test_csharp_symbol_body_is_its_declaration_span_not_its_lines():
    # Two methods on one line: each body is its own declaration, so a slice of G
    # does not show F and G's contract does not inherit F's throw. Lines stay whole
    # for locations, and the indentation before a declaration is kept.
    from codegraph_slicer.contracts import extract_direct_contract
    from codegraph_slicer.csharp_extractor import extract_csharp_file

    src = (
        b"class A { void F() { if (x) throw new E(); } void G() { return; } }\n"
        b"class B\n{\n    void H()\n    {\n    }\n}\n"
    )
    bodies = {s.symbol_id: (s.body, s.start, s.end) for s in extract_csharp_file("A.cs", src).symbols}
    assert bodies["A:A.F"] == ("void F() { if (x) throw new E(); }", 1, 1)
    assert bodies["A:A.G"] == ("void G() { return; }", 1, 1)
    assert bodies["A:A"] == (src.decode().splitlines()[0], 1, 1)
    assert bodies["A:B.H"] == ("    void H()\n    {\n    }", 4, 6)
    assert extract_direct_contract(bodies["A:A.G"][0], "A.cs").raises == ()
    crlf = {s.symbol_id: s.body for s in extract_csharp_file("A.cs", src.replace(b"\n", b"\r\n")).symbols}
    assert crlf["A:B.H"] == bodies["A:B.H"][0]
