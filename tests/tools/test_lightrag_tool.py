"""Tests for the LightRAG tool module.

Network-free: every test either exercises pure parsing/validation logic or
monkeypatches ``_request`` / ``_resolve_api_key``. No live LightRAG server
is required.
"""

import json

import pytest

import tools.lightrag_tool as lr


# ---------------------------------------------------------------------------
# .env fallback key parsing
# ---------------------------------------------------------------------------


class TestReadKeyFromEnvFile:
    def test_plain(self, tmp_path):
        p = tmp_path / ".env"
        p.write_text("FOO=1\nLIGHTRAG_API_KEY=abc123\nBAR=2\n", encoding="utf-8")
        assert lr._read_key_from_env_file(p) == "abc123"

    def test_bom_and_quotes_and_export(self, tmp_path):
        p = tmp_path / ".env"
        p.write_text('﻿export LIGHTRAG_API_KEY="q u o t e d"\n', encoding="utf-8")
        assert lr._read_key_from_env_file(p) == "q u o t e d"

    def test_missing_file(self, tmp_path):
        assert lr._read_key_from_env_file(tmp_path / "nope.env") is None

    def test_key_absent(self, tmp_path):
        p = tmp_path / ".env"
        p.write_text("OTHER=x\n", encoding="utf-8")
        assert lr._read_key_from_env_file(p) is None

    def test_empty_value_ignored(self, tmp_path):
        p = tmp_path / ".env"
        p.write_text("LIGHTRAG_API_KEY=\n", encoding="utf-8")
        assert lr._read_key_from_env_file(p) is None


class TestResolveApiKey:
    def test_env_wins_over_file(self, tmp_path, monkeypatch):
        monkeypatch.setattr(lr, "_gev", lambda name: "from-env")
        monkeypatch.setattr(
            lr, "_server_env_candidates", lambda: [tmp_path / "unused.env"]
        )
        assert lr._resolve_api_key() == "from-env"

    def test_file_fallback_when_env_unset(self, tmp_path, monkeypatch):
        monkeypatch.setattr(lr, "_gev", lambda name: None)
        env = tmp_path / ".env"
        env.write_text("LIGHTRAG_API_KEY=from-file\n", encoding="utf-8")
        monkeypatch.setattr(lr, "_server_env_candidates", lambda: [env])
        assert lr._resolve_api_key() == "from-file"

    def test_none_when_nothing_resolves(self, monkeypatch):
        monkeypatch.setattr(lr, "_gev", lambda name: None)
        monkeypatch.setattr(lr, "_server_env_candidates", lambda: [])
        assert lr._resolve_api_key() is None


# ---------------------------------------------------------------------------
# Input validation (no network — guards return before _request)
# ---------------------------------------------------------------------------


class TestValidation:
    def test_query_empty(self):
        assert json.loads(lr.lightrag_query(""))["error"]

    def test_query_bad_mode(self):
        err = json.loads(lr.lightrag_query("q", mode="banana"))["error"]
        assert "invalid mode" in err

    def test_ingest_empty_text(self):
        assert json.loads(lr.lightrag_ingest_text("", "s.md"))["error"]

    def test_ingest_rejects_stub_text(self):
        # file_source is no longer required (the path is generated from
        # category/trust/topic), but the quality gate rejects a 4-char body.
        err = json.loads(lr.lightrag_ingest_text("body", ""))["error"]
        assert "zu kurz" in err

    def test_delete_missing_id(self):
        assert json.loads(lr.lightrag_delete_document(""))["error"]


# ---------------------------------------------------------------------------
# Response handling (monkeypatched _request)
# ---------------------------------------------------------------------------


class TestQuery:
    def test_unwraps_response_field(self, monkeypatch):
        monkeypatch.setattr(
            lr, "_request", lambda *a, **k: (True, {"response": "the answer"})
        )
        out = json.loads(lr.lightrag_query("q", mode="local"))
        assert out == {
            "mode": "local",
            "context_only": False,
            "response": "the answer",
        }

    def test_transport_error_becomes_tool_error(self, monkeypatch):
        monkeypatch.setattr(lr, "_request", lambda *a, **k: (False, "server down"))
        assert json.loads(lr.lightrag_query("q"))["error"] == "server down"

    def test_only_need_context_sets_payload_and_short_timeout(self, monkeypatch):
        seen = {}

        def fake_request(method, path, payload=None, timeout=None):
            seen["payload"] = payload
            seen["timeout"] = timeout
            return True, {"response": "ctx"}

        monkeypatch.setattr(lr, "_request", fake_request)
        out = json.loads(lr.lightrag_query("q", only_need_context=True))
        assert seen["payload"]["only_need_context"] is True
        assert seen["timeout"] == lr._TIMEOUT_CONTEXT
        assert out["context_only"] is True

    def test_full_query_uses_long_timeout_and_no_context_flag(self, monkeypatch):
        seen = {}

        def fake_request(method, path, payload=None, timeout=None):
            seen["payload"] = payload
            seen["timeout"] = timeout
            return True, {"response": "prose"}

        monkeypatch.setattr(lr, "_request", fake_request)
        lr.lightrag_query("q")
        assert "only_need_context" not in seen["payload"]
        assert seen["timeout"] == lr._TIMEOUT_QUERY


GOOD_TEXT = (
    "LightRAG Bug-Status 2026-08-25: Alle drei kritischen Bugs sind geschlossen, "
    "#3679 und #3688 und #3681. Der Faiss-Workaround ist damit hinfaellig. "
    "Quelle: github.com/HKUDS/LightRAG"
)


@pytest.fixture
def isolated_index(monkeypatch):
    """Keep the fingerprint index out of the real LightRAG directory."""
    store = {}
    monkeypatch.setattr(lr._q, "load_index", lambda base: dict(store))
    monkeypatch.setattr(lr._q, "save_index", lambda base, data: store.update(data))
    return store


class TestIngest:
    def test_success_shape(self, monkeypatch, isolated_index):
        monkeypatch.setattr(
            lr, "_request", lambda *a, **k: (True, {"status": "success"})
        )
        out = json.loads(
            lr.lightrag_ingest_text(
                GOOD_TEXT, category="tooling", trust="auto",
                topic="LightRAG Bug-Status", source="github.com/HKUDS/LightRAG",
            )
        )
        assert out["status"] == "success"
        assert out["category"] == "tooling"
        assert out["trust"] == "auto"
        # Generated path carries the metadata LightRAG would otherwise drop.
        assert out["file_source"].startswith("tooling__auto__")
        assert out["file_source"].endswith("-lightrag-bug-status.md")
        assert "background" in out["note"]

    def test_provenance_header_is_prepended(self, monkeypatch, isolated_index):
        seen = {}

        def fake_request(method, path, payload=None, timeout=None):
            if path == "/documents/text":
                seen["text"] = payload["text"]
            return True, {"status": "success"}

        monkeypatch.setattr(lr, "_request", fake_request)
        lr.lightrag_ingest_text(
            GOOD_TEXT, category="tooling", trust="auto",
            topic="LightRAG Bug-Status", source="github.com/HKUDS/LightRAG",
        )
        # The header must be part of the chunk: its whole purpose is to reach
        # the model in retrieved context.
        assert seen["text"].startswith("[Kategorie: tooling | Vertrauen: auto")
        assert GOOD_TEXT in seen["text"]

    def test_gate_blocks_process_note(self, monkeypatch, isolated_index):
        monkeypatch.setattr(
            lr, "_request", lambda *a, **k: (True, {"status": "success"})
        )
        noise = (
            "Hermes-Live-Test 2026-08-22: die MCP- und Skill-Verifikation nach dem "
            "BOM-Fix war erfolgreich, alles laeuft wie erwartet und ohne Auffaelligkeiten."
        )
        err = json.loads(
            lr.lightrag_ingest_text(
                noise, category="hermes-betrieb", trust="verifiziert", topic="live-test"
            )
        )["error"]
        assert "Prozess-" in err or "Testnotiz" in err

    def test_gate_blocks_unsourced_automation(self, monkeypatch, isolated_index):
        monkeypatch.setattr(
            lr, "_request", lambda *a, **k: (True, {"status": "success"})
        )
        err = json.loads(
            lr.lightrag_ingest_text(
                "Qwen3.8-27B gilt als dominante Wahl fuer lokale Inferenz, mit sehr "
                "vielen Downloads und Likes auf der Plattform, deutlich vor allen "
                "anderen Modellen dieser Groessenklasse.",
                category="modelle", trust="auto", topic="Qwen Modell-Landschaft",
            )
        )["error"]
        assert "ohne Quellenangabe" in err

    def test_same_name_predecessor_is_deleted_before_insert(
        self, monkeypatch, isolated_index
    ):
        """LightRAG refuses a duplicate file_source, so the old one must go first."""
        calls = []
        existing = lr._q.build_source_path("tooling", "auto", "LightRAG Bug-Status")

        def fake_request(method, path, payload=None, timeout=None):
            calls.append((method, path))
            if path == "/documents":
                return True, {
                    "statuses": {
                        "processed": [{"id": "doc-old", "file_path": existing}]
                    }
                }
            return True, {"status": "success"}

        monkeypatch.setattr(lr, "_request", fake_request)
        out = json.loads(
            lr.lightrag_ingest_text(
                GOOD_TEXT, category="tooling", trust="auto",
                topic="LightRAG Bug-Status", source="github.com/HKUDS/LightRAG",
            )
        )
        assert out["superseded"] == ["doc-old"]
        ordered = [p for m, p in calls if p != "/documents"]
        assert ordered.index("/documents/delete_document") < ordered.index(
            "/documents/text"
        )

    def test_failed_insert_after_delete_is_reported_loudly(
        self, monkeypatch, isolated_index
    ):
        existing = lr._q.build_source_path("tooling", "auto", "LightRAG Bug-Status")

        def fake_request(method, path, payload=None, timeout=None):
            if path == "/documents":
                return True, {
                    "statuses": {
                        "processed": [{"id": "doc-old", "file_path": existing}]
                    }
                }
            if path == "/documents/text":
                return False, "LightRAG HTTP 500"
            return True, {"status": "success"}

        monkeypatch.setattr(lr, "_request", fake_request)
        err = json.loads(
            lr.lightrag_ingest_text(
                GOOD_TEXT, category="tooling", trust="auto",
                topic="LightRAG Bug-Status", source="github.com/HKUDS/LightRAG",
            )
        )["error"]
        assert "bereits geloescht" in err


class TestStatus:
    def test_counts_and_failed_and_pipeline(self, monkeypatch):
        def fake_request(method, path, *a, **k):
            if path == "/documents":
                return True, {
                    "statuses": {
                        "processed": [{"id": "a"}, {"id": "b"}],
                        "failed": [
                            {"id": "c", "file_path": "x.md", "error": "boom"}
                        ],
                    }
                }
            if path == "/health":
                return True, {"pipeline_busy": True, "pipeline_status": "extracting"}
            raise AssertionError(path)

        monkeypatch.setattr(lr, "_request", fake_request)
        out = json.loads(lr.lightrag_status())
        assert out["counts"] == {"processed": 2}
        assert out["failed_document_count"] == 1
        assert out["failed_documents"][0] == {
            "id": "c", "file_path": "x.md", "reason": "boom",
        }
        assert out["pipeline_busy"] is True
        assert out["pipeline_status"] == "extracting"

    def test_successful_status_is_not_flagged_as_a_tool_failure(self, monkeypatch):
        """A status call that merely *reports* failed docs must read as success.

        agent/display.py::_detect_tool_failure flags any result whose first
        500 chars contain the quoted keys "error" or "failed". Pinning the
        real invariant (not just the key name) so a future rename can't
        silently reintroduce "successful call shown to the model as failed".
        """
        from agent.display import _detect_tool_failure

        def fake_request(method, path, *a, **k):
            if path == "/documents":
                return True, {
                    "statuses": {
                        "processed": [{"id": "a"}],
                        "failed": [
                            {"id": "c", "file_path": "x.md", "error": "boom"}
                        ],
                    }
                }
            return True, {"pipeline_busy": False}

        monkeypatch.setattr(lr, "_request", fake_request)
        result = lr.lightrag_status()
        is_failure, _ = _detect_tool_failure("lightrag_status", result)
        assert is_failure is False, result[:200]

    def test_health_failure_is_non_fatal(self, monkeypatch):
        def fake_request(method, path, *a, **k):
            if path == "/documents":
                return True, {"statuses": {"processed": [{"id": "a"}]}}
            return False, "health unreachable"

        monkeypatch.setattr(lr, "_request", fake_request)
        out = json.loads(lr.lightrag_status())
        assert out["counts"] == {"processed": 1}
        assert "pipeline_busy" not in out


class TestDelete:
    def test_busy_guard(self, monkeypatch):
        monkeypatch.setattr(
            lr, "_request", lambda *a, **k: (True, {"status": "busy"})
        )
        err = json.loads(lr.lightrag_delete_document("doc-1"))["error"]
        assert "busy" in err

    def test_success(self, monkeypatch):
        monkeypatch.setattr(
            lr, "_request", lambda *a, **k: (True, {"status": "success"})
        )
        out = json.loads(lr.lightrag_delete_document("doc-1"))
        assert out == {"status": "success", "doc_id": "doc-1"}


# ---------------------------------------------------------------------------
# _request: missing key short-circuits before any HTTP
# ---------------------------------------------------------------------------


def test_request_without_key_returns_error(monkeypatch):
    monkeypatch.setattr(lr, "_resolve_api_key", lambda: None)
    ok, msg = lr._request("GET", "/documents")
    assert ok is False
    assert "API key not found" in msg


# ---------------------------------------------------------------------------
# check_lightrag_requirements gating
# ---------------------------------------------------------------------------


def test_requirements_false_without_key(monkeypatch):
    monkeypatch.setattr(lr, "_resolve_api_key", lambda: None)
    assert lr.check_lightrag_requirements() is False


# ---------------------------------------------------------------------------
# Registry wiring
# ---------------------------------------------------------------------------


def test_tools_registered():
    from tools.registry import registry

    for name in (
        "lightrag_query",
        "lightrag_ingest_text",
        "lightrag_status",
        "lightrag_delete_document",
    ):
        entry = registry.get_entry(name)
        assert entry is not None, f"{name} not registered"
        assert entry.toolset == "lightrag"
        assert entry.check_fn is lr.check_lightrag_requirements


def test_toolset_in_toolsets_map():
    import toolsets

    assert "lightrag" in toolsets.TOOLSETS
    assert set(toolsets.TOOLSETS["lightrag"]["tools"]) == {
        "lightrag_query",
        "lightrag_ingest_text",
        "lightrag_status",
        "lightrag_delete_document",
    }
    assert "lightrag_query" in toolsets._HERMES_CORE_TOOLS
