"""Run the Hermes capability audit through the REAL, live AIAgent.

Unlike evals/readtool (fresh isolated HERMES_HOME per task, text-only
grading), this runner targets the actual deployed Hermes instance --
real memory, real LightRAG, real skills, real config -- because the point
is to verify the deployment, not the tool implementation in a vacuum.

Usage:
  python3 runner.py                      # run every task, tier order
  python3 runner.py --tasks t1_memory_add,t1_file_write
  python3 runner.py --tier 1             # just one tier
  python3 runner.py --dry-run            # print the slate, run nothing

Results land in results/<run_id>/<task_id>.json. report.py aggregates them
into results/SUMMARY.md.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutTimeout
from datetime import datetime, timezone
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent
REPO_ROOT = EVAL_DIR.parent.parent
sys.path.insert(0, str(EVAL_DIR))
sys.path.insert(0, str(REPO_ROOT))

# Capability-audit finding 2026-08-23: constructing AIAgent directly via the
# Python API (chosen for speed over a CLI subprocess) never sets the env vars
# the interactive CLI/gateway normally set. tools/cronjob_tools.py's
# check_cronjob_requirements() hard-gates the "cronjob" tool behind
# HERMES_INTERACTIVE / HERMES_GATEWAY_SESSION / HERMES_EXEC_ASK being
# explicitly truthy -- without this, enabled_toolsets=["cronjob"] silently
# resolves to zero tools (agent.valid_tool_names == set()), so a "the model
# didn't call the tool" result is actually "the model was never given a
# tool to call". Setting this makes the harness match what a real
# interactive `hermes` session would expose.
os.environ.setdefault("HERMES_INTERACTIVE", "1")

import context as ctx  # noqa: E402
from tasks import TASKS, TASKS_BY_ID  # noqa: E402

# Matches config.yaml's model: / custom_providers: block -- the local
# llama-server serving KAT-Coder-V2.5-Dev. Provider "custom" makes AIAgent
# resolve base_url/api_key from config.yaml's custom_providers list.
MODEL = r"C:\AI\models\Kwaipilot_KAT-Coder-V2.5-Dev-Q4_K_M.gguf"
PROVIDER = "custom"

DEFAULT_TIMEOUT_S = 900  # 15 min hard ceiling per task; complex/websearch
                          # tasks observed taking 10-16 min live this session


def _count_metrics(messages: list) -> dict:
    api_turns = 0
    tool_calls = 0
    tool_names: dict[str, int] = {}
    for m in messages:
        if m.get("role") == "assistant":
            api_turns += 1
            for tc in m.get("tool_calls") or []:
                tool_calls += 1
                fn = (tc.get("function") or {}).get("name", "?")
                tool_names[fn] = tool_names.get(fn, 0) + 1
    return {"api_turns": api_turns, "tool_calls": tool_calls, "tool_names": tool_names}


def _run_agent_call(task) -> dict:
    """The actual blocking AIAgent call, run inside a worker thread so the
    caller can enforce a real wall-clock timeout (readtool's timeout_s field
    is declared but never enforced -- we do enforce it, tasks here can run
    much longer than readtool's deterministic fixture tasks)."""
    from run_agent import AIAgent  # local import: binds to the real HERMES_HOME

    agent = AIAgent(
        model=MODEL,
        provider=PROVIDER,
        quiet_mode=True,
        enabled_toolsets=task.toolsets,
        max_iterations=task.max_iterations,
    )
    convo = agent.run_conversation(task.prompt)
    return {
        "final_response": convo.get("final_response") or "",
        "messages": convo.get("messages") or [],
        "prompt_tokens": getattr(agent, "session_prompt_tokens", 0),
        "completion_tokens": getattr(agent, "session_completion_tokens", 0),
        "total_tokens": getattr(agent, "session_total_tokens", 0),
    }


def run_task(task, timeout_s: int = DEFAULT_TIMEOUT_S) -> dict:
    print(f"[{task.tier}] {task.task_id} ...", flush=True)
    if task.setup:
        task.setup()

    result: dict = {
        "task_id": task.task_id, "tier": task.tier, "capability": task.capability,
        "prompt": task.prompt,
    }
    t0 = time.monotonic()
    # NOT a context manager on purpose: ThreadPoolExecutor.__exit__() calls
    # shutdown(wait=True), which would block the `return` below until the
    # abandoned worker thread actually finishes -- for a wedged/slow agent
    # turn that can be minutes past the intended timeout, silently costing
    # the whole batch that same delay on every single timeout (observed:
    # a 900s task-timeout still left the process without a written result
    # or a "done." print for several more minutes). shutdown(wait=False,
    # cancel_futures=True) on the non-happy paths lets this function return
    # immediately; the thread itself is leaked until it finishes on its own
    # or the interpreter exits, but it never blocks the batch again.
    pool = ThreadPoolExecutor(max_workers=1)
    fut = pool.submit(_run_agent_call, task)
    try:
        agent_out = fut.result(timeout=timeout_s)
    except FutTimeout:
        wall = round(time.monotonic() - t0, 1)
        print(f"[{task.tier}] {task.task_id}: TIMEOUT after {wall}s", flush=True)
        result.update({
            "final_response": "", "score": 0.0, "wall_s": wall,
            "error": f"TIMEOUT after {timeout_s}s", "api_turns": None,
            "tool_calls": None,
        })
        pool.shutdown(wait=False, cancel_futures=True)
        return result
    except Exception as exc:  # noqa: BLE001
        wall = round(time.monotonic() - t0, 1)
        msg = f"{type(exc).__name__}: {exc}"
        if "No LLM provider configured" in str(exc) or "authentication" in str(exc).lower():
            pool.shutdown(wait=False, cancel_futures=True)
            raise SystemExit(f"ABORT (harness config error, not a result): {msg}")
        print(f"[{task.tier}] {task.task_id}: ERROR {msg}", flush=True)
        result.update({"final_response": "", "score": 0.0, "wall_s": wall, "error": msg})
        pool.shutdown(wait=False, cancel_futures=True)
        return result
    pool.shutdown(wait=False)

    wall = round(time.monotonic() - t0, 1)
    final = agent_out["final_response"]
    try:
        score = task.grade(final)
    except Exception as exc:  # noqa: BLE001 -- a grader bug must not kill the batch
        score = 0.0
        result["grader_error"] = f"{type(exc).__name__}: {exc}"

    result.update(_count_metrics(agent_out["messages"]))
    result.update({
        "final_response": final,
        "score": round(score, 2),
        "prompt_tokens": agent_out["prompt_tokens"],
        "completion_tokens": agent_out["completion_tokens"],
        "total_tokens": agent_out["total_tokens"],
        "wall_s": wall,
        "error": None,
    })
    print(
        f"[{task.tier}] {task.task_id}: score={result['score']:.2f} "
        f"turns={result.get('api_turns','?')} wall={wall}s", flush=True,
    )
    return result


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tasks", default="", help="comma-separated task ids (default: all)")
    ap.add_argument("--tier", type=int, default=0, help="run only this tier (1-4), 0=all")
    ap.add_argument("--timeout-s", type=int, default=DEFAULT_TIMEOUT_S)
    ap.add_argument("--run-id", default="", help="default: UTC timestamp")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    slate = [TASKS_BY_ID[t] for t in args.tasks.split(",") if t] if args.tasks else TASKS
    if args.tier:
        slate = [t for t in slate if t.tier == args.tier]

    if args.dry_run:
        for t in slate:
            print(f"[{t.tier}] {t.task_id} ({t.capability}): {t.prompt[:80]}")
        return 0

    if not ctx.servers_healthy():
        raise SystemExit(
            "ABORT: llama-server / embedding / LightRAG not all healthy. "
            "Check http://127.0.0.1:8080/8081/9623/health before running."
        )

    run_id = args.run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = EVAL_DIR / "results" / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"run_id={run_id}  tasks={len(slate)}  out_dir={out_dir}", flush=True)

    for task in slate:
        out_path = out_dir / f"{task.task_id}.json"
        if out_path.exists():
            print(f"{task.task_id}: result exists, skipping (delete file to re-run)")
            continue
        rec = run_task(task, timeout_s=args.timeout_s)
        out_path.write_text(json.dumps(rec, indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"done. results in {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
