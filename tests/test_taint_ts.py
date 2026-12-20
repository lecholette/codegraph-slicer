"""TypeScript/JavaScript taint provider tests.

The fixtures below contain `eval`, `yaml.load`, `exec`, and `innerHTML` calls
on purpose: they are source text for the analyzer to flag from a synced SQLite
snapshot. None of it is imported or executed by the tests.
"""

import json

from codegraph_slicer import GraphStore, query_taint
from codegraph_slicer.cli import main


def _snapshot(tmp_path, files):
    root = tmp_path / "src"
    root.mkdir()
    for name, body in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    db = tmp_path / "graph.sqlite"
    with GraphStore(db) as store:
        store.sync_workspace(root)
    return root, db


def _query(tmp_path, files, spec="typescript", **kwargs):
    _snapshot(tmp_path, files)
    with GraphStore(tmp_path / "graph.sqlite", readonly=True) as store:
        return query_taint(store, spec=spec, **kwargs)


def _cwes(report):
    data = report if isinstance(report, dict) else report.to_dict()
    return sorted(finding["cwe"] for finding in data["findings"])


def test_three_file_route_to_shell_reports_cwe_78(tmp_path):
    report = _query(tmp_path, {
        "util.ts": """import {execSync} from "child_process";
export function sh(cmd: string) { return execSync(cmd); }
""",
        "svc.ts": """import {sh} from "./util";
export function runJob(n: string) { return sh("build " + n); }
""",
        "routes.ts": """import {runJob} from "./svc";
app.get("/run", (req, res) => { const name = req.query.name as string; res.json(runJob(name)); });
""",
    }).to_dict()
    assert report["schema"] == "typescript-interprocedural-taint-v1"
    assert report["language"] == "typescript"
    assert len(report["findings"]) == 1
    finding = report["findings"][0]
    assert finding["cwe"] == "CWE-78"
    assert finding["hops"] == 3
    assert finding["source"]["expr"] == "req.query.name"
    assert finding["source"]["file"].endswith("routes.ts")
    assert finding["sink"]["call"] == "execSync"
    assert finding["sink"]["file"].endswith("util.ts")
    kinds = [step["kind"] for step in finding["steps"]]
    assert kinds == ["source", "assign", "param", "param", "sink"]


def test_named_function_handler_composes_through_helpers(tmp_path):
    report = _query(tmp_path, {
        "util.ts": """import {execSync} from "child_process";
export function sh(cmd: string) { return execSync(cmd); }
""",
        "svc.ts": """import {sh} from "./util";
export function runJob(n: string) { return sh("build " + n); }
""",
        "routes.ts": """import {runJob} from "./svc";
function handler(req, res) { res.json(runJob(req.query.name)); }
app.get("/run", handler);
""",
    }).to_dict()
    assert len(report["findings"]) == 1
    assert report["findings"][0]["cwe"] == "CWE-78"
    assert report["findings"][0]["sink"]["call"] == "execSync"


def test_class_method_sql_sink_reports_cwe_89(tmp_path):
    report = _query(tmp_path, {
        "repo.ts": """import { Pool } from "pg";

class Repo {
  constructor(private db: Pool) {}
  find(id: string) {
    return this.db.query(`SELECT * FROM t WHERE id = ${id}`);
  }
}

export function handler(req: any, res: any) {
  const repo = new Repo(pool);
  repo.find(req.params.id);
}
""",
    }).to_dict()
    assert len(report["findings"]) == 1
    finding = report["findings"][0]
    assert finding["cwe"] == "CWE-89"
    assert finding["sink"]["call"] == "this.db.query"


def test_commonjs_path_join_reports_cwe_22_only(tmp_path):
    report = _query(tmp_path, {
        "app.js": """const fs = require("fs");
const path = require("path");

function read(p) {
  return fs.readFileSync(path.join("/data", p));
}

app.get("/f", (req, res) => res.send(read(req.query.p)));
""",
    }, spec="javascript").to_dict()
    assert report["language"] == "javascript"
    assert _cwes(report) == ["CWE-22"]
    assert report["findings"][0]["sink"]["call"] == "fs.readFileSync"


def test_next_route_handler_fetch_reports_cwe_918(tmp_path):
    report = _query(tmp_path, {
        "route.ts": """import { NextRequest } from "next/server";

export async function GET(request: NextRequest) {
  const u = request.nextUrl.searchParams.get("u");
  const r = await fetch(u!);
  return Response.json(await r.json());
}
""",
    }).to_dict()
    assert len(report["findings"]) == 1
    finding = report["findings"][0]
    assert finding["cwe"] == "CWE-918"
    assert finding["sink"]["call"] == "fetch"


def test_destructured_request_body_reports_cwe_78(tmp_path):
    report = _query(tmp_path, {
        "run.ts": """import { exec } from "child_process";

export function handler(req: any) {
  const { cmd } = req.body;
  exec(cmd);
}
""",
    }).to_dict()
    assert len(report["findings"]) == 1
    finding = report["findings"][0]
    assert finding["cwe"] == "CWE-78"
    assert finding["source"]["expr"] == "req.body"


def test_negatives_produce_no_findings(tmp_path):
    report = _query(tmp_path, {
        "neg.ts": """import { execSync, spawn } from "child_process";
import * as path from "path";
import * as fs from "fs";
import { quote } from "shell-quote";

export function constant() { execSync("ls"); }

export function quoted(n: string) { execSync("build " + quote([n])); }

export function parametrized(db: any, id: string) {
  db.query("SELECT * FROM t WHERE id = $1", [id]);
}

export function safePath(p: string) {
  return fs.readFileSync(path.join("/data", path.basename(p)));
}

export function noShell(ref: string) { spawn("git", ["log", ref]); }

export function noShellFlag(ref: string) { spawn("git " + ref, []); }

export function numeric(n: string, db: any) {
  const x = parseInt(n);
  db.query(`SELECT * FROM t WHERE id = ${x}`);
}

export function entry(req: any, db: any) {
  constant();
  quoted(req.query.a);
  parametrized(db, req.query.id);
  safePath(req.query.p);
  noShell(req.query.ref);
  noShellFlag(req.query.ref);
  numeric(req.query.n, db);
}
""",
    }).to_dict()
    assert report["findings"] == []


def test_spawn_with_shell_true_and_timer_string_are_sinks(tmp_path):
    report = _query(tmp_path, {
        "m.ts": """import { spawn } from "child_process";

export function shellOpt(ref: string) {
  return spawn("git " + ref, [], { shell: true });
}

export function timerString(x: string) { setTimeout(x, 100); }

export function entry(req: any) {
  shellOpt(req.query.ref);
  timerString(req.query.code);
}
""",
    }).to_dict()
    assert _cwes(report) == ["CWE-78", "CWE-95"]
    assert {finding["sink"]["call"] for finding in report["findings"]} == {
        "spawn", "setTimeout",
    }


def test_propagation_forms_carry_taint(tmp_path):
    report = _query(tmp_path, {
        "p.ts": """export function templateLit(x: string) { return `hi ${x}`; }
export function concatUse(x: string) { return "a".concat(x); }
export function objField(x: string) { return { a: x }; }
export function arr(x: string) { return [x]; }
export function optional(x: any) { return x?.y?.z; }
export function asCast(x: any) { return x as string; }
export function nonNull(x: any) { return x!; }

export function entry(req: any) {
  eval(templateLit(req.query.a));
  eval(concatUse(req.query.b));
  eval(objField(req.query.c).a);
  eval(arr(req.query.d)[0]);
  eval(optional(req.query.e));
  eval(asCast(req.query.f));
  eval(nonNull(req.query.g));
}
""",
    }).to_dict()
    assert len(report["findings"]) == 7
    assert set(_cwes(report)) == {"CWE-95"}


def test_html_and_deserialization_sinks(tmp_path):
    report = _query(tmp_path, {
        "h.ts": """import * as yaml from "js-yaml";

export function htmlAttr(el: any, x: string) { el.innerHTML = x; }
export function yamlLoad(x: string) { return yaml.load(x); }

export function entry(req: any) {
  htmlAttr(undefined, req.query.h);
  yamlLoad(req.body.doc);
}
""",
    }).to_dict()
    assert _cwes(report) == ["CWE-502", "CWE-79"]


def test_cli_rejects_unknown_spec_language(tmp_path, capsys):
    _, db = _snapshot(tmp_path, {"a.ts": "export function f(x: string) { return x; }\n"})
    try:
        main(["taint", "--db", str(db), "--spec", "cobol"])
    except SystemExit as error:
        assert error.code == 2
    else:
        raise AssertionError("expected the CLI to reject an unknown spec")
    assert "TaintSpecError" in capsys.readouterr().err


def test_cli_json_schema_for_typescript(tmp_path, capsys):
    _, db = _snapshot(tmp_path, {"a.ts": """import { exec } from "child_process";
export function handler(req: any) { exec(req.query.cmd); }
"""})
    assert main(["taint", "--db", str(db), "--spec", "typescript"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["schema"] == "typescript-interprocedural-taint-v1"
    assert report["language"] == "typescript"
    assert report["stats"]["findings"] == 1


def test_module_scope_singleton_receiver_reports_cwe_89(tmp_path):
    report = _query(tmp_path, {
        "repo.ts": """import { Pool } from "pg";
const db = new Pool();
class S { private db = new Pool(); find(id: string) { return this.db.query("SELECT " + id); } }
const st = new S();
export function h(req: any) { return st.find(req.params.id); }
export function h2(req: any) { return db.query("SELECT " + req.params.id); }
""",
    }).to_dict()
    assert _cwes(report) == ["CWE-89", "CWE-89"]
    assert {finding["sink"]["call"] for finding in report["findings"]} == {
        "this.db.query", "db.query",
    }
    assert {finding["source"]["expr"] for finding in report["findings"]} == {
        "req.params.id",
    }


def test_module_singleton_parameterized_sibling_stays_safe(tmp_path):
    report = _query(tmp_path, {
        "repo.ts": """import { Pool } from "pg";
class S {
  private db = new Pool();
  findSafe(id: string) { return this.db.query("SELECT $1", [id]); }
  find(id: string) { return this.db.query("SELECT " + id); }
}
const st = new S();
export function safe(req: any) { return st.findSafe(req.params.id); }
""",
    }).to_dict()
    assert report["findings"] == []


def test_imported_module_singleton_receiver_reports_cwe_89(tmp_path):
    report = _query(tmp_path, {
        "store.ts": """import { Pool } from "pg";
export class UserStore {
  private db = new Pool();
  find(id: string) { return this.db.query("SELECT " + id); }
  findSafe(id: string) { return this.db.query("SELECT $1", [id]); }
}
export const store = new UserStore();
""",
        "routes.ts": """import { store } from "./store";
export function h(req: any) { return store.find(req.params.id); }
export function hSafe(req: any) { return store.findSafe(req.params.id); }
""",
    }).to_dict()
    assert _cwes(report) == ["CWE-89"]
    assert report["findings"][0]["sink"]["call"] == "this.db.query"
    assert report["findings"][0]["source"]["file"].endswith("routes.ts")


def test_class_field_initialized_constructor_is_resolved(tmp_path):
    report = _query(tmp_path, {
        "outer.ts": """class Inner {
  private db: any;
  run(id: string) { return this.db.query("SELECT " + id); }
}
class Outer {
  private inner = new Inner();
  find(id: string) { return this.inner.run(id); }
}
export function h(req: any) { return new Outer().find(req.params.id); }
""",
    }).to_dict()
    assert _cwes(report) == ["CWE-89"]
    assert report["findings"][0]["sink"]["call"] == "this.db.query"


def test_object_literal_helpers_report_cwe_78(tmp_path):
    report = _query(tmp_path, {
        "handle.js": """const { execSync } = require("child_process");
const helpers = { sh: (c) => execSync(c), run(c) { return execSync(c); } };
module.exports.handle = function (req, res) { helpers.sh("w " + req.query.w); helpers.run(req.query.v); };
""",
    }, spec="javascript").to_dict()
    assert _cwes(report) == ["CWE-78", "CWE-78"]
    assert {finding["source"]["expr"] for finding in report["findings"]} == {
        "req.query.w", "req.query.v",
    }
    assert {finding["sink"]["call"] for finding in report["findings"]} == {
        "execSync",
    }


def test_object_literal_helper_constant_argument_stays_safe(tmp_path):
    report = _query(tmp_path, {
        "handle.js": """const { execSync } = require("child_process");
const helpers = { sh: (c) => execSync(c), run(c) { return execSync(c); } };
module.exports.handle = function (req, res) { helpers.sh("ls"); helpers.run("pwd"); };
""",
    }, spec="javascript").to_dict()
    assert report["findings"] == []


def test_route_factory_nested_handler_reports_cwe_78(tmp_path):
    report = _query(tmp_path, {
        "a.ts": """import { execSync } from "child_process";
export function h() { return (req: any, res: any) => { execSync("x " + req.query.c); }; }
""",
    }).to_dict()
    assert _cwes(report) == ["CWE-78"]
    assert report["findings"][0]["source"]["expr"] == "req.query.c"
    assert report["findings"][0]["sink"]["call"] == "execSync"


def test_destructured_handler_parameter_reports_cwe_78(tmp_path):
    report = _query(tmp_path, {
        "a.ts": """import { execSync } from "child_process";
export const h = ({ query }: any, res: any) => { execSync("x " + query.c); };
""",
    }).to_dict()
    assert _cwes(report) == ["CWE-78"]
    assert report["findings"][0]["source"]["expr"] == "req.query"
    assert report["findings"][0]["sink"]["call"] == "execSync"


def test_callback_closure_sees_enclosing_taint(tmp_path):
    report = _query(tmp_path, {
        "a.ts": """import { execSync } from "child_process";
export const h = (req: any, res: any) => { Promise.resolve(1).then(() => { execSync("x " + req.query.c); }); };
""",
    }).to_dict()
    assert _cwes(report) == ["CWE-78"]
    assert report["findings"][0]["source"]["expr"] == "req.query.c"


def test_callback_parameter_is_clean_and_does_not_crash(tmp_path):
    report = _query(tmp_path, {
        "a.ts": """import { execSync } from "child_process";
export const h = (req: any) => { Promise.resolve(req.query.c).then((x: any) => { execSync("x " + x); }); };
""",
    }).to_dict()
    assert report["findings"] == []
    assert report["stats"]["opaque_functions"] == 0


def test_nested_callback_with_constant_argument_stays_safe(tmp_path):
    report = _query(tmp_path, {
        "a.ts": """[1].map((x) => execSync("ls"));
""",
    }).to_dict()
    assert report["findings"] == []
