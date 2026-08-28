"""Live-state verification helpers for the capability-audit eval.

Unlike evals/readtool (which grades only the agent's final_response text
against a fresh, isolated HERMES_HOME), this eval runs against the REAL,
live Hermes instance and must verify REAL side effects -- because the whole
discipline behind this eval is "don't trust the agent's self-report, check
the actual system state" (memory file, cron list, LightRAG graph, disk).

Every helper here is read-only except delete_* cleanup helpers, which tasks
call explicitly in their own cleanup step -- never automatically.
"""

from __future__ import annotations

import json
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

HERMES_HOME = Path(r"C:\Users\alexa\AppData\Local\hermes")
MEMORY_MD = HERMES_HOME / "memories" / "MEMORY.md"
LIGHTRAG_URL = "http://127.0.0.1:9623"
LIGHTRAG_API_KEY = "l94jihawcb0yr57svtx6p2nu"
VENV_PYTHON = HERMES_HOME / "hermes-agent" / "venv" / "Scripts" / "python.exe"
HERMES_CLI_MAIN = HERMES_HOME / "hermes-agent" / "hermes_cli" / "main.py"


def read_memory_md() -> str:
    """Return the current MEMORY.md content, or '' if it doesn't exist."""
    try:
        return MEMORY_MD.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def _run_hermes_cli(*args: str, timeout: int = 30) -> str:
    """Run a `hermes` subcommand against the real gateway, UTF-8 safe.

    Windows subprocess.run defaults stdout/stderr decoding to the console
    codepage (cp1252 here), which chokes on the box-drawing chars `cron
    list` prints. encoding="utf-8", errors="replace" avoids that.
    """
    proc = subprocess.run(
        [str(VENV_PYTHON), str(HERMES_CLI_MAIN), *args],
        capture_output=True, text=True, timeout=timeout,
        cwd=str(HERMES_HOME / "hermes-agent"),
        encoding="utf-8", errors="replace",
    )
    return (proc.stdout or "") + (proc.stderr or "")


def cron_list() -> str:
    """Return raw stdout of `hermes cron list` against the real gateway."""
    return _run_hermes_cli("cron", "list")


def cron_remove(job_id: str) -> str:
    """Remove a cron job by id (cleanup helper, called explicitly)."""
    return _run_hermes_cli("cron", "remove", job_id)


def lightrag_query(query: str, mode: str = "hybrid") -> dict:
    """POST /query against the real LightRAG instance. Returns parsed JSON or
    {'error': ...} on failure -- never raises, so a grader can always inspect
    the result."""
    body = json.dumps({"query": query, "mode": mode}).encode("utf-8")
    req = urllib.request.Request(
        f"{LIGHTRAG_URL}/query", data=body, method="POST",
        headers={"X-API-Key": LIGHTRAG_API_KEY, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
        return {"error": str(e)}


def lightrag_documents() -> dict:
    """GET /documents -- {status: [doc, ...]} grouped by status."""
    req = urllib.request.Request(
        f"{LIGHTRAG_URL}/documents",
        headers={"X-API-Key": LIGHTRAG_API_KEY},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8")).get("statuses", {})
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
        return {"error": str(e)}


def lightrag_delete_by_file_source_prefix(prefix: str) -> list[str]:
    """Cleanup helper: delete every LightRAG doc whose file_path starts with
    `prefix`. Returns the list of doc_ids deleted. Called explicitly, never
    automatically."""
    statuses = lightrag_documents()
    doc_ids = []
    for docs in statuses.values():
        if not isinstance(docs, list):
            continue
        for doc in docs:
            if str(doc.get("file_path", "")).startswith(prefix):
                doc_ids.append(doc["id"])
    if not doc_ids:
        return []
    body = json.dumps({"doc_ids": doc_ids, "delete_llm_cache": True}).encode("utf-8")
    req = urllib.request.Request(
        f"{LIGHTRAG_URL}/documents/delete_document", data=body, method="DELETE",
        headers={"X-API-Key": LIGHTRAG_API_KEY, "Content-Type": "application/json"},
    )
    try:
        urllib.request.urlopen(req, timeout=30)
    except (urllib.error.URLError, TimeoutError):
        pass
    return doc_ids


def file_exists(path: str) -> bool:
    return Path(path).exists()


def read_text_file(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def servers_healthy() -> bool:
    """Quick sanity check the three local servers are up before a batch run."""
    for url in (
        "http://127.0.0.1:8080/health",
        "http://127.0.0.1:8081/health",
        "http://127.0.0.1:9623/health",
    ):
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                if resp.status != 200:
                    return False
        except (urllib.error.URLError, TimeoutError):
            return False
    return True


if __name__ == "__main__":
    # Quick self-test: python3 context.py
    print("servers_healthy:", servers_healthy())
    print("MEMORY.md bytes:", len(read_memory_md()))
    print("cron_list:\n", cron_list()[:500])
    sys.exit(0)
