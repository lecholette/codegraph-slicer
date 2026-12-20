import json

from codegraph_slicer import GraphStore, query_taint
from codegraph_slicer.cli import main


def _snapshot(tmp_path, files):
    root = tmp_path / "src"
    root.mkdir()
    for name, body in files.items():
        (root / name).write_text(body)
    db = tmp_path / "graph.sqlite"
    with GraphStore(db) as store:
        store.sync_workspace(root)
    return root, db


def _query(tmp_path, source, **kwargs):
    _, db = _snapshot(tmp_path, {"app.py": source})
    with GraphStore(db, readonly=True) as store:
        return query_taint(store, **kwargs)


def _kinds(finding):
    return [step["kind"] for step in finding["steps"]]


def test_route_helper_sink_reports_cwe_78_with_step_path(tmp_path):
    report = _query(tmp_path, """from flask import request
import subprocess


def helper(cmd):
    subprocess.run(cmd, shell=True)


def route():
    name = request.args.get("name")
    cmd = "echo " + name
    helper(cmd)
""").to_dict()
    assert report["stats"]["findings"] == 1
    finding = report["findings"][0]
    assert finding["cwe"] == "CWE-78"
    assert finding["hops"] == 2
    assert finding["sink"]["call"] == "subprocess.run"
    assert finding["source"]["expr"] == 'request.args.get("name")'
    assert _kinds(finding) == ["source", "assign", "assign", "param", "sink"]
    assert [step["symbol"] for step in finding["steps"]][-2:] == ["helper", "helper"]


def test_sanitized_argument_produces_no_finding(tmp_path):
    report = _query(tmp_path, """from flask import request
import shlex
import subprocess


def route():
    name = request.args.get("name")
    cmd = "echo " + shlex.quote(name)
    subprocess.run(cmd, shell=True)
""").to_dict()
    assert report["findings"] == []


def test_sql_fstring_across_three_functions_and_parametrized_execute(tmp_path):
    report = _query(tmp_path, """from flask import request


def build(name):
    return f"SELECT * FROM t WHERE n = {name}"


def run_sql(sql):
    return cursor.execute(sql)


def route():
    name = request.args.get("id")
    query = build(name)
    run_sql(query)


def safe(name):
    return cursor.execute("SELECT * FROM t WHERE n = %s", (name,))
""").to_dict()
    assert len(report["findings"]) == 1
    finding = report["findings"][0]
    assert finding["cwe"] == "CWE-89"
    assert finding["hops"] == 3
    assert finding["sink"]["line"] == 9
    assert finding["steps"][0]["symbol"] == "route"


def test_mutual_recursion_terminates(tmp_path):
    report = _query(tmp_path, """from flask import request


def a(value):
    return b(value)


def b(value):
    return a(value)


def start():
    a(request.args.get("value"))
""").to_dict()
    assert report["diagnostics"]["iteration_cap"] is None
    assert report["diagnostics"]["iterations"] >= 2
    assert report["findings"] == []


def test_unresolved_decorator_is_transparent(tmp_path):
    report = _query(tmp_path, """from flask import request
import subprocess


@unknown_decorator
def handler(value):
    subprocess.run(value, shell=True)


def start():
    handler(request.args.get("cmd"))
""").to_dict()
    assert len(report["findings"]) == 1
    finding = report["findings"][0]
    assert finding["cwe"] == "CWE-78"
    assert finding["hops"] == 2


def test_opaque_function_reports_diagnostic_and_propagates_conservatively(tmp_path):
    report = _query(tmp_path, """from flask import request
import subprocess


COUNTER = 0


def opaque(value):
    global COUNTER
    return value


def start():
    forwarded = opaque(request.args.get("cmd"))
    subprocess.run(forwarded, shell=True)
""").to_dict()
    opaque = report["diagnostics"]["opaque_functions"]
    assert [entry["symbol_id"] for entry in opaque] == ["app:opaque"]
    assert any(
        entry["code"] == "opaque-function"
        for entry in report["diagnostics"]["messages"]
    )
    assert len(report["findings"]) == 1
    assert report["findings"][0]["cwe"] == "CWE-78"


def test_cli_json_schema_and_exit_code(tmp_path, capsys):
    _, db = _snapshot(tmp_path, {"app.py": """from flask import request
import subprocess


def route():
    name = request.args.get("name")
    subprocess.run(name, shell=True)
"""})
    assert main(["taint", "--db", str(db)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["schema"] == "python-interprocedural-taint-v1"
    assert report["language"] == "python"
    assert set(report) == {
        "schema", "language", "query", "findings", "diagnostics", "stats",
    }
    finding = report["findings"][0]
    assert set(finding) == {"cwe", "rule", "source", "sink", "steps", "hops"}
    assert set(finding["source"]) == {"file", "line", "expr"}
    assert set(finding["sink"]) == {"file", "line", "call", "arg"}
    assert set(finding["steps"][0]) == {"file", "line", "symbol", "kind"}


def test_cli_max_depth_cuts_long_path(tmp_path, capsys):
    _, db = _snapshot(tmp_path, {"app.py": """from flask import request
import subprocess


def deepest(cmd):
    subprocess.run(cmd, shell=True)


def middle(cmd):
    deepest(cmd)


def outer(cmd):
    middle(cmd)


def entry():
    outer(request.args.get("cmd"))
"""})
    assert main(["taint", "--db", str(db), "--max-depth", "2"]) == 0
    assert json.loads(capsys.readouterr().out)["findings"] == []
    assert main(["taint", "--db", str(db), "--max-depth", "4"]) == 0
    findings = json.loads(capsys.readouterr().out)["findings"]
    assert len(findings) == 1
    assert findings[0]["hops"] == 4


def test_method_sink_matches_receiver_agnostic(tmp_path):
    report = _query(tmp_path, """from flask import request


def q(cur):
    u = request.args.get("id")
    cur.execute("S " + u)
""").to_dict()
    assert len(report["findings"]) == 1
    finding = report["findings"][0]
    assert finding["cwe"] == "CWE-89"
    assert finding["sink"]["call"] == "cur.execute"
    assert finding["source"]["expr"] == 'request.args.get("id")'


def test_method_sink_matches_attribute_receivers(tmp_path):
    report = _query(tmp_path, """from flask import request


class Db:
    def __init__(self):
        self.cur = None
        self.session = None


class Service:
    def __init__(self):
        self.db = Db()

    def run(self):
        u = request.args.get("id")
        self.cur.execute("S " + u)
        self.db.session.execute("S " + u)


def run(conn2):
    u = request.args.get("id")
    conn2.executemany("S " + u, [])
""").to_dict()
    assert len(report["findings"]) == 3
    assert {finding["cwe"] for finding in report["findings"]} == {"CWE-89"}
    calls = sorted(finding["sink"]["call"] for finding in report["findings"])
    assert calls == [
        "conn2.executemany", "self.cur.execute", "self.db.session.execute",
    ]


def test_module_sink_does_not_match_unrelated_receiver(tmp_path):
    report = _query(tmp_path, """from flask import request


class Box:
    def system(self, value):
        return value


def route():
    value = request.args.get("cmd")
    Box().system(value)
""").to_dict()
    assert report["findings"] == []


def test_bound_method_call_composes_constructor_receiver(tmp_path):
    report = _query(tmp_path, """from flask import request


class R:
    def find(self, u):
        self.cur.execute("S " + u)


def q():
    u = request.args.get("id")
    R().find(u)
""").to_dict()
    assert len(report["findings"]) == 1
    finding = report["findings"][0]
    assert finding["cwe"] == "CWE-89"
    assert finding["sink"]["call"] == "self.cur.execute"
    assert finding["source"]["expr"] == 'request.args.get("id")'


def test_bound_method_call_composes_local_variable_receiver(tmp_path):
    report = _query(tmp_path, """from flask import request


class R:
    def find(self, u):
        self.cur.execute("S " + u)


def q():
    u = request.args.get("id")
    r = R()
    r.find(u)
""").to_dict()
    assert len(report["findings"]) == 1
    assert report["findings"][0]["cwe"] == "CWE-89"


def test_self_method_call_composes_within_class(tmp_path):
    report = _query(tmp_path, """from flask import request


class R:
    def helper(self, u):
        self.cur.execute("S " + u)

    def find(self, u):
        self.helper(u)


def q():
    u = request.args.get("id")
    R().find(u)
""").to_dict()
    assert len(report["findings"]) == 1
    assert report["findings"][0]["cwe"] == "CWE-89"


def test_keyword_argument_maps_to_callee_param(tmp_path):
    report = _query(tmp_path, """from flask import request
import subprocess


def h(c):
    subprocess.run(c, shell=True)


def run():
    n = request.args.get("x")
    h(c=n)
""").to_dict()
    assert len(report["findings"]) == 1
    finding = report["findings"][0]
    assert finding["cwe"] == "CWE-78"
    assert finding["sink"]["call"] == "subprocess.run"


def test_keyword_sink_argument_is_inspected(tmp_path):
    report = _query(tmp_path, """from flask import request
import subprocess


def run():
    n = request.args.get("x")
    subprocess.run(args=n, shell=True)
""").to_dict()
    assert len(report["findings"]) == 1
    assert report["findings"][0]["cwe"] == "CWE-78"


def test_negative_keyword_constant_and_sanitized(tmp_path):
    report = _query(tmp_path, """from flask import request
import shlex
import subprocess


def h(c):
    subprocess.run(c, shell=True)


def constant():
    h(c="ls")


def sanitized():
    n = request.args.get("x")
    h(c=shlex.quote(n))
""").to_dict()
    assert report["findings"] == []


def test_negative_parametrized_execute_and_basename_join(tmp_path):
    report = _query(tmp_path, """from flask import request
import os


def parametrized(cur):
    u = request.args.get("id")
    cur.execute("S ?", (u,))


def path_safe(p):
    return open(os.path.join("/d", os.path.basename(p)))
""").to_dict()
    assert report["findings"] == []


def test_spec_file_adds_custom_sink(tmp_path, capsys):
    spec = tmp_path / "custom-spec.json"
    spec.write_text(json.dumps({
        "sinks": [{
            "id": "custom.sink",
            "patterns": ["danger.sink"],
            "cwe": "CWE-999",
            "all_args": True,
        }],
    }))
    _, db = _snapshot(tmp_path, {"app.py": """from flask import request


def route():
    value = request.args.get("value")
    danger.sink(value)
"""})
    assert main(["taint", "--db", str(db), "--spec", str(spec)]) == 0
    findings = json.loads(capsys.readouterr().out)["findings"]
    assert [finding["cwe"] for finding in findings] == ["CWE-999"]
    assert findings[0]["sink"]["call"] == "danger.sink"


def test_function_local_imports_do_not_make_handlers_opaque(tmp_path):
    report = _query(tmp_path, """from flask import request


def handler():
    import json
    import subprocess
    from os import path as _p
    data = json.loads(request.args.get("payload"))
    subprocess.run(data, shell=True)
""").to_dict()
    assert report["diagnostics"]["opaque_functions"] == []
    assert [finding["cwe"] for finding in report["findings"]] == ["CWE-78"]


def test_unresolved_method_on_tainted_receiver_propagates(tmp_path):
    report = _query(tmp_path, """from flask import request
import subprocess


def handler():
    data = request.get_json()
    cmd = data.get("cmd").strip()
    subprocess.run(cmd, shell=True)
""").to_dict()
    assert [finding["cwe"] for finding in report["findings"]] == ["CWE-78"]
