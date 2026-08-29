"""First-class LightRAG knowledge-graph tool.

Registers four LLM-callable tools against the local LightRAG server:
- ``lightrag_query``           -- ask the graph (vector + graph retrieval)
- ``lightrag_ingest_text``     -- feed raw text into the graph
- ``lightrag_status``          -- document processing status + pipeline health
- ``lightrag_delete_document`` -- remove one document by id

Why this exists
---------------
LightRAG's write endpoints require an ``X-API-Key`` header (the ``/health``
field ``auth_mode`` misreports ``disabled`` -- it is not reliable). The old
``lightrag`` skill had the model fetch that key itself via ``terminal`` +
``cat .env``, which trips the "dangerous command: secrets access" approval
prompt on every call and hangs forever in headless contexts (cron, kanban
workers, capability-audit) where nobody can answer it.

This tool resolves the key server-side and attaches the header internally --
exactly the pattern ``tools/web_tools.py`` already uses for the Firecrawl
key. The model calls ``lightrag_query(...)`` etc. and never sees the key;
there is no ``.env`` read left on the query/ingest/status/delete path that
could raise the prompt.

Key resolution order (both server-side, key never enters the model context):
1. ``LIGHTRAG_API_KEY`` via ``hermes_cli.config.get_env_value`` -- os.environ
   (scope-aware) then ``~/.hermes/.env``. Exact parity with how
   ``tools/web_tools.py`` reads ``FIRECRAWL_API_KEY``.
2. Fallback: the ``LIGHTRAG_API_KEY`` line of the LightRAG server's own
   ``.env`` (``<HERMES_HOME>/lightrag/LightRAG/.env``), read directly in
   Python. Lets the tool work before the key is hoisted into the Hermes
   ``.env`` without introducing a new secret store.

Base URL is ``http://127.0.0.1:9623``; override with ``LIGHTRAG_URL``
(matches ``evals/capability-audit/context.py``).
"""

import json
import logging
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional, Tuple

# Data-quality gate in front of the only write path into the graph. Kept in its
# own module so the rules (and the audit findings that motivated them) are
# readable and testable without the HTTP plumbing around them.
from tools import lightrag_quality as _q

# get_env_value (not agent.secret_scope.get_secret) so a key set via
# `hermes config set` — which lands in ~/.hermes/.env, NOT os.environ for a
# fresh CLI process — is actually picked up. This is the exact helper
# tools/web_tools.py uses for FIRECRAWL_API_KEY (`_gev`); it is still
# scope-aware for the os.environ read, then falls back to the .env file.
from hermes_cli.config import get_env_value as _gev

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

_DEFAULT_URL = "http://127.0.0.1:9623"

# Per-operation HTTP timeouts (seconds). Query runs graph traversal plus LLM
# synthesis against the local model, which on CPU legitimately takes 30-120 s
# for hybrid mode -- hence the wide budget. The availability probe is
# deliberately short so a dead server strips the toolset fast rather than
# stalling schema builds.
_TIMEOUT_QUERY = 180
# only_need_context=True: no synthesis, but retrieval still hits the local
# embedding model + graph traversal (~25-30 s observed on a loaded CPU box).
_TIMEOUT_CONTEXT = 60
_TIMEOUT_INGEST = 30
_TIMEOUT_STATUS = 15
_TIMEOUT_DELETE = 30
_TIMEOUT_HEALTH = 3


def _base_url() -> str:
    """LightRAG base URL: ``LIGHTRAG_URL`` override or the local default."""
    return (_gev("LIGHTRAG_URL") or _DEFAULT_URL).rstrip("/")


def _server_env_candidates() -> list[Path]:
    """Paths to try for the LightRAG server's own ``.env`` (fallback key source)."""
    candidates: list[Path] = []
    try:
        from hermes_constants import get_hermes_home

        home = get_hermes_home()
        candidates.append(home / "lightrag" / "LightRAG" / ".env")
        candidates.append(home / "lightrag" / ".env")
    except Exception:  # noqa: BLE001 -- fallback is best-effort only
        logger.debug("could not resolve HERMES_HOME for LightRAG .env fallback", exc_info=True)
    return candidates


def _read_key_from_env_file(path: Path) -> Optional[str]:
    """Return the ``LIGHTRAG_API_KEY`` value from an ``.env`` file, or None.

    Tolerates a UTF-8 BOM, surrounding quotes and ``export`` prefixes. The
    value is returned to the caller only; it is never logged.
    """
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if not line.startswith("LIGHTRAG_API_KEY"):
            continue
        _, _, value = line.partition("=")
        value = value.strip().strip('"').strip("'").strip()
        if value:
            return value
    return None


def _resolve_api_key() -> Optional[str]:
    """Resolve the LightRAG API key server-side (never returned to the model)."""
    env_key = (_gev("LIGHTRAG_API_KEY") or "").strip()
    if env_key:
        return env_key
    for path in _server_env_candidates():
        file_key = _read_key_from_env_file(path)
        if file_key:
            logger.debug(
                "LIGHTRAG_API_KEY not in the Hermes environment; using the "
                "LightRAG server .env fallback (%s). Set it via "
                "`hermes config set LIGHTRAG_API_KEY ...` for env parity.",
                path,
            )
            return file_key
    return None


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


def _request(
    method: str,
    path: str,
    payload: Optional[dict] = None,
    timeout: int = _TIMEOUT_STATUS,
) -> Tuple[bool, object]:
    """Call the LightRAG API. Returns ``(ok, parsed_json_or_error_message)``.

    Never raises: transport failures, HTTP errors and JSON decode failures
    all come back as ``(False, "<human message>")`` so the model can report
    honestly instead of crashing. The ``X-API-Key`` header is attached here
    and never appears in the return value or logs.
    """
    key = _resolve_api_key()
    if not key:
        return False, (
            "LightRAG API key not found. Set LIGHTRAG_API_KEY in ~/.hermes/.env "
            "or ensure the LightRAG server's .env is present."
        )

    url = f"{_base_url()}{path}"
    headers = {"X-API-Key": key}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
        except Exception:  # noqa: BLE001
            pass
        if exc.code in (401, 403):
            return False, (
                f"LightRAG rejected the API key ({exc.code}). The key in "
                f"~/.hermes/.env or the server .env is stale. {detail}".strip()
            )
        return False, f"LightRAG HTTP {exc.code} on {method} {path}. {detail}".strip()
    except (urllib.error.URLError, TimeoutError) as exc:
        return False, (
            f"LightRAG not reachable at {_base_url()} ({exc}). "
            "Is the LightRAG server running on port 9623?"
        )

    if not body.strip():
        return True, {}
    try:
        return True, json.loads(body)
    except json.JSONDecodeError:
        return True, body


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------

_VALID_MODES = ("hybrid", "local", "global", "naive", "mix")


def lightrag_query(
    query: str, mode: str = "hybrid", only_need_context: bool = False
) -> str:
    """Query the LightRAG graph. Returns the graph's answer as JSON text.

    ``only_need_context=True`` skips the graph LLM synthesis step and returns
    just the retrieved entities/relationships/chunks -- much faster, and
    enough when the caller only needs to confirm what is in the graph
    (e.g. verifying a fresh ingest).
    """
    query = (query or "").strip()
    if not query:
        return tool_error("query must not be empty")
    mode = (mode or "hybrid").strip().lower()
    if mode not in _VALID_MODES:
        return tool_error(
            f"invalid mode {mode!r}. Use one of: {', '.join(_VALID_MODES)}"
        )

    payload = {"query": query, "mode": mode}
    if only_need_context:
        payload["only_need_context"] = True
    # Retrieval-only skips synthesis but still runs embedding + traversal.
    timeout = _TIMEOUT_CONTEXT if only_need_context else _TIMEOUT_QUERY

    ok, result = _request("POST", "/query", payload, timeout=timeout)
    if not ok:
        return tool_error(str(result))

    response = result.get("response") if isinstance(result, dict) else result
    return json.dumps(
        {"mode": mode, "context_only": only_need_context, "response": response},
        ensure_ascii=False,
    )


def _delete_with_retry(doc_id: str, attempts: int = 3, delay: int = 5) -> bool:
    """Delete one document, tolerating a transiently busy pipeline.

    The freshly submitted ingest keeps the pipeline busy for a moment, and
    LightRAG refuses deletes while it is. A short bounded retry covers that
    without turning the tool call into a minute-long wait; a still-failing
    delete is reported as ``superseded_pending`` rather than swallowed.
    """
    for i in range(attempts):
        ok, _ = _request(
            "DELETE",
            "/documents/delete_document",
            {"doc_ids": [doc_id], "delete_file": False},
            timeout=_TIMEOUT_DELETE,
        )
        if ok:
            return True
        if i < attempts - 1:
            time.sleep(delay)
    return False


def _request_ingest_with_retry(text: str, file_source: str,
                               attempts: int = 5, delay: int = 6):
    """POST the document, retrying only the transient "pipeline busy" 409.

    LightRAG uses 409 for two very different things: a pipeline that is busy
    clearing or deleting (retry, it clears in seconds) and a name that is
    already taken (retrying is pointless -- the caller must delete first).
    Retrying the second would burn 30 s to produce the same error.
    """
    last = None
    for i in range(attempts):
        ok, result = _request(
            "POST",
            "/documents/text",
            {"text": text, "file_source": file_source},
            timeout=_TIMEOUT_INGEST,
        )
        if ok:
            return True, result
        last = result
        transient = "clearing or deleting" in str(result).lower()
        if not transient or i == attempts - 1:
            return False, result
        time.sleep(delay)
    return False, last


def _live_documents() -> list:
    """All documents currently in the graph (any status), or [] on failure."""
    ok, data = _request("GET", "/documents", timeout=_TIMEOUT_STATUS)
    if not ok or not isinstance(data, dict):
        return []
    out = []
    for bucket in (data.get("statuses") or {}).values():
        if isinstance(bucket, list):
            out.extend(d for d in bucket if isinstance(d, dict))
    return out


def lightrag_ingest_text(
    text: str,
    file_source: str = "",
    category: str = "",
    trust: str = "",
    topic: str = "",
    source: str = "",
    supersede: bool = True,
) -> str:
    """Feed text into the graph through the data-quality gate.

    The gate (``tools/lightrag_quality``) rejects process noise, duplicates,
    too-short notes and unsourced automation, prepends a provenance header, and
    replaces older notes on the same category+topic instead of stacking a
    contradiction next to them. See that module for why each rule exists.

    ``category``/``trust``/``topic`` are preferred; a legacy ``file_source`` is
    still accepted and its metadata inferred, so old callers keep working (with
    weaker defaults, which the response points out).
    """
    text = (text or "").strip()
    if not text:
        return tool_error("text must not be empty")

    file_source = (file_source or "").strip()
    parsed = _q.parse_source_path(file_source) if file_source else None

    category = (category or (parsed or {}).get("category") or "sonstiges").strip()
    if trust:
        trust = trust.strip()
    elif parsed:
        trust = parsed["trust"]
    else:
        # Legacy callers named automated research by prefix; honour that rather
        # than silently promoting unchecked research to a trusted entry.
        trust = "auto" if file_source.startswith("auto-research") else "unbestaetigt"

    if not topic:
        if parsed:
            topic = parsed["topic"]
        elif file_source:
            topic = re.sub(r"\.(md|txt)$", "", file_source)
            topic = re.sub(r"^auto-research-?", "", topic)
            topic = re.sub(r"\d{4}-\d{2}-\d{2}", "", topic).strip("-_ ") or "notiz"
        else:
            topic = " ".join(text.split()[:6])

    base = Path(_server_env_candidates()[0]).parent if _server_env_candidates() else Path(".")

    # Prune BEFORE the duplicate check, not after: an index entry whose document
    # was deleted from the graph must not block a re-ingest of that content.
    documents = _live_documents()
    index = _q.prune_index(
        _q.load_index(base), {d.get("file_path") for d in documents}
    )

    try:
        _q.check(text, category, trust, source, known_fingerprints=index)
    except _q.GateError as exc:
        return tool_error(
            "Ingest abgelehnt (Datenqualitaets-Gate): {}".format(exc)
        )

    new_source = _q.build_source_path(category, trust, topic)
    payload_text = _q.build_header(category, trust, source) + "\n\n" + text

    # Deletion order is not cosmetic, both directions were measured on
    # 2026-08-29:
    #   * delete-then-ingest is destructive in general -- LightRAG answers 409
    #     while a delete job runs, so the old document goes and the replacement
    #     never lands (that is exactly what happened, content simply gone).
    #   * but ingest-then-delete is impossible when the replacement carries the
    #     SAME file_source (a correction on the same day): LightRAG refuses with
    #     "Document storage already contains '<name>'. Delete the existing
    #     record before re-inserting."
    # So: only the document occupying the target name is deleted first, and the
    # insert that follows is retried through the transient busy window. Every
    # other superseded document is removed after the insert succeeded.
    replaced, pending = [], []
    to_replace = _q.superseded_doc_ids(documents, category, topic) if supersede else []
    by_id = {d.get("id"): (d.get("file_path") or "") for d in documents}
    blocking = [i for i in to_replace if by_id.get(i) == new_source]
    trailing = [i for i in to_replace if i not in blocking]

    for doc_id in blocking:
        if _delete_with_retry(doc_id):
            replaced.append(doc_id)
        else:
            return tool_error(
                "Das vorhandene Dokument '{}' liess sich nicht loeschen "
                "(Pipeline busy), und LightRAG nimmt denselben file_source "
                "nicht zweimal an. Nichts wurde veraendert - spaeter erneut "
                "versuchen.".format(new_source)
            )

    ok, result = _request_ingest_with_retry(payload_text, new_source)
    if not ok:
        return tool_error(
            str(result)
            + (
                "  ACHTUNG: der vorherige Stand unter diesem Namen wurde bereits "
                "geloescht. Inhalt erneut einspeisen."
                if blocking
                else ""
            )
        )

    for doc_id in trailing:
        if _delete_with_retry(doc_id):
            replaced.append(doc_id)
        else:
            pending.append(doc_id)

    index[_q.fingerprint(text)] = new_source
    _q.save_index(base, index)

    status = result.get("status") if isinstance(result, dict) else None
    out = {
        "status": status or "accepted",
        "file_source": new_source,
        "category": category,
        "trust": trust,
        "superseded": replaced,
        **({"superseded_pending": pending,
           "warning": ("Ersetzte Dokumente konnten nicht geloescht werden "
                       "(Pipeline busy). Mit lightrag_delete_document "
                       "nachholen, sonst stehen zwei Staende nebeneinander.")}
           if pending else {}),
        "note": (
            "Accepted. Entity extraction and graph merge run in the "
            "background; the content is not queryable immediately. Use "
            "lightrag_status to check progress."
        ),
    }
    if not parsed and not (category != "sonstiges" and trust):
        out["hint"] = (
            "Kategorie/Vertrauen wurden geraten. Beim naechsten Mal category= "
            "und trust= explizit setzen, damit das Retrieval sie unterscheiden kann."
        )
    return json.dumps(out, ensure_ascii=False)


def lightrag_status() -> str:
    """Document processing status (counts + failures) plus pipeline health.

    Note on key naming: ``agent/display.py::_detect_tool_failure`` flags any
    tool result whose first 500 chars contain ``"error"`` or ``"failed"`` as a
    failed call. A *successful* status call that merely reports documents in
    LightRAG's ``failed`` state would trip that heuristic and be shown to the
    model as a tool failure. The report therefore uses ``failed_documents`` /
    ``reason`` (which do not match the quoted-key check) so a successful call
    reads as success and a genuine error still surfaces via ``tool_error``.
    """
    ok_docs, docs = _request("GET", "/documents", timeout=_TIMEOUT_STATUS)
    if not ok_docs:
        return tool_error(str(docs))

    statuses = docs.get("statuses", {}) if isinstance(docs, dict) else {}
    counts: dict[str, int] = {}
    failed: list[dict] = []
    for state, items in statuses.items():
        if not isinstance(items, list):
            continue
        if state.lower() == "failed":
            # Not counted under `counts`: the quoted key "failed" would trip
            # the display heuristic (see docstring). The failures are reported
            # in full below, which is strictly more informative than a count.
            for doc in items:
                failed.append(
                    {
                        "id": doc.get("id"),
                        "file_path": doc.get("file_path"),
                        "reason": doc.get("error") or doc.get("error_msg"),
                    }
                )
            continue
        counts[state] = len(items)

    out: dict[str, object] = {"counts": counts}
    if failed:
        out["failed_document_count"] = len(failed)
        out["failed_documents"] = failed

    ok_health, health = _request("GET", "/health", timeout=_TIMEOUT_HEALTH)
    if ok_health and isinstance(health, dict):
        out["pipeline_busy"] = health.get("pipeline_busy")
        if health.get("pipeline_status") is not None:
            out["pipeline_status"] = health.get("pipeline_status")

    return json.dumps(out, ensure_ascii=False)


def lightrag_delete_document(doc_id: str) -> str:
    """Delete one document (and its LLM cache) from the graph by id."""
    doc_id = (doc_id or "").strip()
    if not doc_id:
        return tool_error("doc_id is required (see the 'id' field from lightrag_status)")

    ok, result = _request(
        "DELETE",
        "/documents/delete_document",
        {"doc_ids": [doc_id], "delete_llm_cache": True},
        timeout=_TIMEOUT_DELETE,
    )
    if not ok:
        return tool_error(str(result))

    status = result.get("status") if isinstance(result, dict) else None
    if str(status).lower() == "busy":
        return tool_error(
            "LightRAG pipeline is busy; the document was not deleted. Wait "
            "until lightrag_status shows pipeline_busy=false and retry."
        )
    return json.dumps(
        {"status": status or "deleted", "doc_id": doc_id}, ensure_ascii=False
    )


# ---------------------------------------------------------------------------
# Availability
# ---------------------------------------------------------------------------


def check_lightrag_requirements() -> bool:
    """True only when the API key resolves AND the server answers ``/health``.

    Result is TTL-cached by the registry (~30 s), so the probe does not run
    on every schema build.
    """
    if not _resolve_api_key():
        return False
    try:
        req = urllib.request.Request(f"{_base_url()}/health", method="GET")
        with urllib.request.urlopen(req, timeout=_TIMEOUT_HEALTH) as resp:
            return 200 <= resp.status < 500
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


# ---------------------------------------------------------------------------
# Schemas (OpenAI function-calling format)
# ---------------------------------------------------------------------------

LIGHTRAG_QUERY_SCHEMA = {
    "name": "lightrag_query",
    "description": (
        "Query the local LightRAG knowledge graph for past decisions, projects, "
        "infrastructure and how things connect. Real graph RAG: retrieves linked "
        "entities and relationships, not just similar text. Check here before "
        'saying "I don\'t know". No API key or curl needed.'
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "The question to ask the knowledge graph.",
            },
            "mode": {
                "type": "string",
                "enum": list(_VALID_MODES),
                "description": (
                    "Retrieval mode. hybrid (default): vector + graph combined. "
                    "local: concrete entity facts. global: relationships between "
                    "things. naive: plain text similarity. mix: broadest."
                ),
                "default": "hybrid",
            },
            "only_need_context": {
                "type": "boolean",
                "description": (
                    "Skip LLM synthesis and return just the retrieved graph "
                    "context. Much faster; use it to check what is in the "
                    "graph (e.g. verify a fresh ingest). Default false."
                ),
                "default": False,
            },
        },
        "required": ["query"],
    },
}

LIGHTRAG_INGEST_TEXT_SCHEMA = {
    "name": "lightrag_ingest_text",
    "description": (
        "Feed raw text (a note, an insight, a decision) into the LightRAG graph. "
        "Entity extraction and graph merge run in the background, so the content "
        "is not queryable immediately. No API key or curl needed. "
        "A data-quality gate rejects process/test notes, texts under 120 chars, "
        "duplicates, and trust='auto' without a source; it prepends a provenance "
        "header and REPLACES an older note on the same category+topic instead of "
        "adding a contradicting second one."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "text": {
                "type": "string",
                "description": "The text content to ingest.",
            },
            "category": {
                "type": "string",
                "enum": sorted(_q.CATEGORIES),
                "description": (
                    "Topic bucket, closed vocabulary: "
                    + "; ".join(
                        "{} = {}".format(k, v) for k, v in sorted(_q.CATEGORIES.items())
                    )
                ),
            },
            "trust": {
                "type": "string",
                "enum": sorted(_q.TRUST_LEVELS),
                "description": (
                    "How reliable this content is: "
                    + "; ".join(
                        "{} = {}".format(k, v)
                        for k, v in sorted(_q.TRUST_LEVELS.items())
                    )
                    + ". Automated research is 'auto', never 'verifiziert'."
                ),
            },
            "topic": {
                "type": "string",
                "description": (
                    "Short subject line, e.g. 'LightRAG Bug-Status'. Same "
                    "category+topic means a newer note REPLACES the older one, "
                    "so keep it stable across updates on the same subject."
                ),
            },
            "source": {
                "type": "string",
                "description": (
                    "Where the content comes from (URL, issue, file). Required "
                    "in substance for trust='auto'."
                ),
            },
            "file_source": {
                "type": "string",
                "description": (
                    "Legacy free-form name. Prefer category/trust/topic; the "
                    "final path is generated as "
                    "'<category>/<trust>/<date>-<topic>.md'."
                ),
            },
        },
        "required": ["text", "category", "trust", "topic"],
    },
}

LIGHTRAG_STATUS_SCHEMA = {
    "name": "lightrag_status",
    "description": (
        "Show LightRAG document processing status: per-state document counts, "
        "details of any failed documents (failed_documents[].reason), and whether "
        "the ingestion pipeline is "
        "still busy (check this before deleting a document). No API key needed."
    ),
    "parameters": {"type": "object", "properties": {}, "required": []},
}

LIGHTRAG_DELETE_DOCUMENT_SCHEMA = {
    "name": "lightrag_delete_document",
    "description": (
        "Delete one document from the LightRAG graph by id (also clears its LLM "
        "cache). Get the id from lightrag_status. Fails if the pipeline is busy. "
        "No API key or curl needed."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "doc_id": {
                "type": "string",
                "description": "The document id (the 'id' field from lightrag_status).",
            },
        },
        "required": ["doc_id"],
    },
}


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

from tools.registry import registry, tool_error  # noqa: E402

registry.register(
    name="lightrag_query",
    toolset="lightrag",
    schema=LIGHTRAG_QUERY_SCHEMA,
    handler=lambda args, **kw: lightrag_query(
        args.get("query", ""),
        mode=args.get("mode", "hybrid"),
        only_need_context=bool(args.get("only_need_context", False)),
    ),
    check_fn=check_lightrag_requirements,
    requires_env=["LIGHTRAG_API_KEY", "LIGHTRAG_URL"],
    emoji="🕸️",
    max_result_size_chars=100_000,
)

registry.register(
    name="lightrag_ingest_text",
    toolset="lightrag",
    schema=LIGHTRAG_INGEST_TEXT_SCHEMA,
    handler=lambda args, **kw: lightrag_ingest_text(
        args.get("text", ""),
        file_source=args.get("file_source", ""),
        category=args.get("category", ""),
        trust=args.get("trust", ""),
        topic=args.get("topic", ""),
        source=args.get("source", ""),
    ),
    check_fn=check_lightrag_requirements,
    requires_env=["LIGHTRAG_API_KEY", "LIGHTRAG_URL"],
    emoji="🕸️",
)

registry.register(
    name="lightrag_status",
    toolset="lightrag",
    schema=LIGHTRAG_STATUS_SCHEMA,
    handler=lambda args, **kw: lightrag_status(),
    check_fn=check_lightrag_requirements,
    requires_env=["LIGHTRAG_API_KEY", "LIGHTRAG_URL"],
    emoji="🕸️",
)

registry.register(
    name="lightrag_delete_document",
    toolset="lightrag",
    schema=LIGHTRAG_DELETE_DOCUMENT_SCHEMA,
    handler=lambda args, **kw: lightrag_delete_document(args.get("doc_id", "")),
    check_fn=check_lightrag_requirements,
    requires_env=["LIGHTRAG_API_KEY", "LIGHTRAG_URL"],
    emoji="🕸️",
)


if __name__ == "__main__":
    """Smoke test against the running local server."""
    print("🕸️  LightRAG tool module")
    print("=" * 40)
    print(f"Base URL: {_base_url()}")
    print(f"API key resolved: {'yes' if _resolve_api_key() else 'NO'}")
    print(f"check_lightrag_requirements(): {check_lightrag_requirements()}")
    if check_lightrag_requirements():
        print("\nlightrag_status():")
        print(lightrag_status())
