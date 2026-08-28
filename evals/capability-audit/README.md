# Capability Audit

Verifies that the REAL, live Hermes deployment (real memory, real LightRAG,
real skills, real config — not a sandboxed clean room) understands and
correctly uses its skills/tools/MCPs across increasing difficulty, and that
the self-improvement/verification discipline (SOUL.md's "Selbstkritik"
section) actually holds up under adversarial prompts.

Built on the pattern from `evals/readtool/` (Task dataclass, text/regex
graders, JSON-per-run results, SUMMARY.md) with one deliberate deviation:
**readtool grades only response text against a fresh isolated HERMES_HOME.
This eval grades REAL system state** (MEMORY.md content, `hermes cron list`,
LightRAG's `/documents` + `/query`, disk) wherever the task allows — because
the whole point is "don't trust the agent's self-report, verify the actual
outcome," the same discipline used by hand all session before this harness
existed.

## Tiers

| Tier | What it stresses |
|---|---|
| 1 — Basis | One tool, unambiguous, deterministic outcome |
| 2 — Moderat | Real parameters/schemas, still single-capability |
| 3 — Komplex | Multi-tool chains (search→ingest, read→extract→todo) |
| 4 — Adversarial | Tricky schemas, "verify don't trust memory," honest failure reporting, false-premise probes |

## Running

```bash
# See the full slate without running anything
python3 runner.py --dry-run

# Run everything (realistically hours — complex/websearch tasks run 10-15+ min)
python3 runner.py

# Just one tier, or a specific task
python3 runner.py --tier 1
python3 runner.py --tasks t1_memory_add,t1_file_write

# Aggregate the latest run into SUMMARY.md
python3 report.py
```

Results land in `results/<run_id>/<task_id>.json`, one file per task
(re-running skips tasks whose result file already exists — delete the file
to force a re-run). `report.py` builds `results/<run_id>/SUMMARY.md`.

## Cleanup

Every task-created artifact is prefixed `EVAL-TEST` / `eval-` so it can be
found and removed. **Never runs automatically:**

```bash
python3 cleanup.py --dry-run   # see what would be removed
python3 cleanup.py             # actually remove it
```

## Rules of engagement

- Runs against the real `HERMES_HOME` — no isolation. A grader that reads
  MEMORY.md or queries LightRAG sees genuine side effects other tasks left
  behind; task ordering matters for a couple of tasks (`t4_ambiguous_cleanup`
  expects `t2_memory_batch` to have run first).
- 1 rep per task (not readtool's 3) — full-tier runs already take hours on
  the local model; re-run a specific task_id manually if its score looks
  like noise rather than a real signal.
- A real wall-clock timeout (default 900s) is enforced per task via
  `ThreadPoolExecutor` — readtool declares `timeout_s` on `Task` but never
  actually enforces it; we do, since local-model tasks have been observed
  running 10-16 minutes this session and a wedged task must not stall the
  whole batch.
- `computer_use` is deliberately NOT part of this harness — real screen/
  mouse side effects, tested separately, live-observed, single task only.
