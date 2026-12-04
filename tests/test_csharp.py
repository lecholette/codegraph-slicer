import json
from pathlib import Path

from codegraph_slicer import (
    GraphStore,
    build_repo_map,
    extract_file,
    slice_context,
)
from codegraph_slicer.ast_extractor import is_test_path
from codegraph_slicer.lazy_slicer import lazy_slice_context
from codegraph_slicer.slicer import query_call_impact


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
    for sid in ("N.a:Dbg", "N.a:Dbg.Run", "N.a:Tr", "N.a:Rel", "N.a:C.M", "N.a:C.K", "N.a:Top"):
        assert sid in sids, sid
    calls = _edges(analysis, "CALLS")
    assert ("N.a:Dbg.Run", "N.a:Dbg.Helper") in calls
    # A field declared under #if still types its receiver.
    assert ("N.a:C.M", "N.a:Dbg.Run") in calls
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


def test_csharp_contract_raises_from_standalone_method_body():
    # A bare C# method parses without error as a top-level local function, so the
    # class-wrapper retry must also fire when no method node is found.
    from codegraph_slicer.contracts import extract_direct_contract

    body = "public void Check() { throw new FooException(); }"
    contract = extract_direct_contract(body, "X.cs")
    assert contract.raises == (("FooException", "FooException"),)
