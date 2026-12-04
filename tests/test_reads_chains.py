"""READS edges for chained field access and typed receivers across Java, TS, and Python."""

from codegraph_slicer import GraphStore


def _write(root, files):
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _reads(root):
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        return {
            (row["source_id"], row["target_id"])
            for row in store.rows("SELECT source_id,target_id FROM edges WHERE kind='READS'")
        }


def test_java_chained_reads_through_params_loop_vars_and_locals(tmp_path):
    root = tmp_path / "backup_repo"
    _write(
        root,
        {
            "src/main/java/backup/BackupWindow.java": """package backup;

import java.util.List;

public class BackupWindow {
    public String kind;
    public String at;
    public List<String> days;
}
""",
            "src/main/java/backup/BackupJobDefinition.java": """package backup;

public class BackupJobDefinition {
    public int id;
    public BackupWindow when;
}
""",
            "src/main/java/backup/JobExecutionEngine.java": """package backup;

import java.util.List;

public class JobExecutionEngine {
    private Emitter emitter;

    public void run(List<BackupJobDefinition> jobs, Due due) {
        for (BackupJobDefinition job : jobs) {
            emitter.formatJobEligible(job.id, job.when.kind, due.nowLocalIso);
        }
    }
}
""",
            "src/main/java/backup/CronWindowPlanner.java": """package backup;

public class CronWindowPlanner {
    boolean matchesSchedule(BackupJobDefinition job, String hhmm) {
        if ("daily".equals(job.when.kind)) {
            return hhmm.equals(job.when.at);
        }
        for (String d : job.when.days) {
            if (d.isEmpty()) {
                return false;
            }
        }
        return false;
    }
}
""",
            "src/main/java/backup/StrategyExecutionOutcome.java": """package backup;

public class StrategyExecutionOutcome {
    public int packsCount;
}
""",
            "src/main/java/backup/CompletionSummaryPublisher.java": """package backup;

public class CompletionSummaryPublisher {
    public void publish(StrategyExecutionOutcome outcome) {
        int packs = outcome.packsCount;
    }
}
""",
        },
    )

    reads = _reads(root)
    when = "backup.BackupJobDefinition:BackupJobDefinition.when"
    assert (
        "backup.JobExecutionEngine:JobExecutionEngine.run",
        "backup.BackupJobDefinition:BackupJobDefinition.id",
    ) in reads
    assert ("backup.JobExecutionEngine:JobExecutionEngine.run", when) in reads
    assert ("backup.CronWindowPlanner:CronWindowPlanner.matchesSchedule", when) in reads
    assert ("backup.CronWindowPlanner:CronWindowPlanner.matchesSchedule",
            "backup.BackupJobDefinition:BackupJobDefinition.id") not in reads
    assert (
        "backup.CompletionSummaryPublisher:CompletionSummaryPublisher.publish",
        "backup.StrategyExecutionOutcome:StrategyExecutionOutcome.packsCount",
    ) in reads


def test_java_chained_reads_recurse_through_field_types_in_one_file(tmp_path):
    root = tmp_path / "chain_repo"
    _write(
        root,
        {
            "src/main/java/pkg/Chain.java": """package pkg;

import java.util.List;

class Window {
    String kind;
    List<String> days;
}

class Definition {
    Window when;
}

public class Chain {
    String byParam(Definition job) {
        return job.when.kind;
    }

    String byLocal() {
        Definition job = new Definition();
        return job.when.kind;
    }

    boolean byCatch() {
        try {
            return true;
        } catch (RuntimeException ex) {
            return ex.getMessage() != null;
        }
    }

    String assignmentTarget(Definition job) {
        job.when.kind = "daily";
        return job.when.kind;
    }

    void pureWrite(Definition job) {
        job.when.kind = "hourly";
    }
}
""",
        },
    )

    reads = _reads(root)
    assert ("pkg.Chain:Chain.byParam", "pkg.Chain:Definition.when") in reads
    assert ("pkg.Chain:Chain.byParam", "pkg.Chain:Window.kind") in reads
    assert ("pkg.Chain:Chain.byLocal", "pkg.Chain:Window.kind") in reads
    # `job.when.kind = ...` is a write of kind but still a read of job.when.
    assert ("pkg.Chain:Chain.assignmentTarget", "pkg.Chain:Definition.when") in reads
    assert ("pkg.Chain:Chain.assignmentTarget", "pkg.Chain:Window.kind") in reads
    assert ("pkg.Chain:Chain.pureWrite", "pkg.Chain:Definition.when") in reads
    assert ("pkg.Chain:Chain.pureWrite", "pkg.Chain:Window.kind") not in reads


def test_typescript_chained_reads_and_for_of_loop_variable(tmp_path):
    root = tmp_path / "ts_chain"
    _write(
        root,
        {
            "src/models.ts": """export class BackupWindow {
  kind: string = "";
  at: string = "";
  days: string[] = [];
}

export class BackupJobDefinition {
  id: number = 0;
  when: BackupWindow = new BackupWindow();
}
""",
            "src/engine.ts": """import { BackupJobDefinition } from './models';

export function run(jobs: BackupJobDefinition[]): string[] {
  const out: string[] = [];
  for (const job of jobs) {
    out.push(job.when.kind);
    out.push(job.when.at);
  }
  return out;
}

export function chain(job: BackupJobDefinition): string {
  const current: BackupJobDefinition = job;
  return current.when.kind;
}

export function pureWrite(job: BackupJobDefinition): void {
  job.when.at = "daily";
}
""",
            "src/local.ts": """import { BackupJobDefinition } from './models';

export function localChain(): string {
  const job: BackupJobDefinition = new BackupJobDefinition();
  return job.when.kind;
}
""",
        },
    )

    reads = _reads(root)
    when = "models:BackupJobDefinition.when"
    assert ("engine:run", when) in reads
    assert ("engine:chain", when) in reads
    assert ("local:localChain", when) in reads
    assert ("engine:pureWrite", when) in reads
    assert ("engine:pureWrite", "models:BackupJobDefinition.at") not in reads


def test_python_chained_reads_through_params_and_annotated_loops(tmp_path):
    root = tmp_path / "py_chain"
    _write(
        root,
        {
            "pkg/models.py": """from dataclasses import dataclass


@dataclass
class BackupWindow:
    kind: str = ""
    at: str = ""


@dataclass
class BackupJobDefinition:
    id: int = 0
    when: BackupWindow = BackupWindow()
""",
            "pkg/engine.py": """from typing import List

from pkg.models import BackupJobDefinition


def run(jobs: List[BackupJobDefinition]) -> list[str]:
    out: list[str] = []
    for job in jobs:
        out.append(job.when.kind)
        out.append(job.when.at)
    return out


def chain(job: BackupJobDefinition) -> str:
    return job.when.kind


class Publisher:
    def __init__(self, job: BackupJobDefinition) -> None:
        self.job = job

    def publish(self) -> str:
        return self.job.when.kind
""",
        },
    )

    reads = _reads(root)
    when = "pkg.models:BackupJobDefinition.when"
    assert ("pkg.engine:run", when) in reads
    assert ("pkg.engine:chain", when) in reads
    assert ("pkg.engine:Publisher.publish", when) in reads


def test_field_member_target_maps_dotted_cross_file_reference():
    from codegraph_slicer.store import _field_member_target

    symbols = {"com.x.model.Job:Job.when": "field", "com.x.model.Job:Job": "class"}
    assert _field_member_target("com.x.model.Job.Job.when", symbols) == "com.x.model.Job:Job.when"
    assert _field_member_target("com.x.model.Job.Job.missing", symbols) is None
    assert _field_member_target("com.x.model.Job.Job", symbols) is None
