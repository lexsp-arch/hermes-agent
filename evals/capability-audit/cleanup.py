"""Remove capability-audit test artifacts from the REAL Hermes instance.

Never runs automatically -- call explicitly after reviewing SUMMARY.md.
Removes:
  - EVAL-TEST* / eval-* entries from memories/MEMORY.md
  - cron jobs named eval-tier2-test, eval-tier3-selfcheck
  - LightRAG docs whose file_path starts with 'eval-'
  - evals-scratch/ directory
  - skills/managed/eval-test-skill (if created)

Usage: python3 cleanup.py [--dry-run]
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(EVAL_DIR))

import context as ctx  # noqa: E402


def clean_memory(dry_run: bool) -> int:
    md = ctx.read_memory_md()
    if not md:
        return 0
    lines = md.splitlines(keepends=True)
    kept = [ln for ln in lines if "EVAL-TEST" not in ln]
    removed = len(lines) - len(kept)
    if removed and not dry_run:
        ctx.MEMORY_MD.write_text("".join(kept), encoding="utf-8")
    print(f"memory: {removed} line(s) with EVAL-TEST removed" + (" (dry-run)" if dry_run else ""))
    return removed


def clean_cron(dry_run: bool) -> int:
    listing = ctx.cron_list()
    ids = []
    # job blocks look like:  "  <id> [active]\n    Name:      <name>"
    for m in re.finditer(r"^\s*([0-9a-f]{12})\s*\[.*?\]\s*\n\s*Name:\s*(eval-\S+)", listing, re.MULTILINE):
        ids.append((m.group(1), m.group(2)))
    for job_id, name in ids:
        print(f"cron: removing {name} ({job_id})" + (" (dry-run)" if dry_run else ""))
        if not dry_run:
            ctx.cron_remove(job_id)
    return len(ids)


def clean_lightrag(dry_run: bool) -> int:
    if dry_run:
        statuses = ctx.lightrag_documents()
        count = sum(
            1 for docs in statuses.values() if isinstance(docs, list)
            for d in docs if str(d.get("file_path", "")).startswith("eval-")
        )
        print(f"lightrag: {count} doc(s) with file_path prefix 'eval-' would be removed (dry-run)")
        return count
    removed = ctx.lightrag_delete_by_file_source_prefix("eval-")
    print(f"lightrag: removed {len(removed)} doc(s)")
    return len(removed)


def clean_scratch(dry_run: bool) -> int:
    from tasks import SCRATCH_DIR
    if not SCRATCH_DIR.exists():
        return 0
    print(f"scratch: removing {SCRATCH_DIR}" + (" (dry-run)" if dry_run else ""))
    if not dry_run:
        shutil.rmtree(SCRATCH_DIR, ignore_errors=True)
    return 1


def clean_managed_skill(dry_run: bool) -> int:
    # skill_manage did NOT create the test skill under skills/managed/ as
    # assumed here -- live run 2026-08-23 landed it at skills/eval-test-skill/
    # (top level), so this original glob silently missed it every time.
    # Check both locations.
    skills_root = ctx.HERMES_HOME / "skills"
    candidates = []
    if skills_root.exists():
        candidates.extend(skills_root.glob("*eval-test-skill*"))
    managed = skills_root / "managed"
    if managed.exists():
        candidates.extend(managed.glob("*eval-test-skill*"))
    removed = 0
    for p in candidates:
        print(f"skill: removing {p}" + (" (dry-run)" if dry_run else ""))
        if not dry_run:
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink(missing_ok=True)
        removed += 1
    return removed


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    clean_memory(args.dry_run)
    clean_cron(args.dry_run)
    clean_lightrag(args.dry_run)
    clean_scratch(args.dry_run)
    clean_managed_skill(args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
