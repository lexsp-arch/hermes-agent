"""Data-quality gate in front of the LightRAG ingest path.

Why this exists
---------------
On 2026-08-29 an audit of the (then 5-document) graph found that three of the
five entries were defective:

* ``auto-research-2026-08-23`` and ``auto-research-2026-08-25`` made **directly
  contradictory** claims about the same LightRAG bugs ("still open" vs "all
  closed"). Both sat in the graph as equals, so a query retrieved both and the
  model had no way to tell which one superseded the other.
* ``hermes-selbstkonfiguration.md`` asserted that a "Dreaming plugin" runs via
  ``plugins.dreaming.schedule`` -- there is no such key in ``config.yaml`` and
  the cron prompt itself calls the plugin "never built".
* ``live-test-2026-08-22.md`` (86 characters) was a process artefact, not
  knowledge.

Three of five entries -- and the graph held roughly 1000 tokens in total. The
cheapest possible moment to put a gate in front of the only write path.

What the gate does
------------------
``check()`` rejects, ``build_header()`` annotates, ``superseded_doc_ids()``
replaces:

1. **Too short** -- below ``MIN_CHARS`` a text is a note, not knowledge.
2. **Process noise** -- "test successful", "verification ok" and friends.
3. **Duplicate** -- normalised content fingerprint already ingested.
4. **Unsourced automation** -- ``trust="auto"`` without any source marker.
   Automated research without a source is exactly the hallucination surface
   the nightly-research prompt tries to avoid; the gate makes that structural.

Everything that passes gets a header line carrying category, trust level, date
and source. That line becomes part of the chunk, so it shows up in retrieval
context -- the model can see that a passage is unverified automation instead of
presenting it as fact.

The fingerprint index lives beside the graph (``ingest_index.json``) and is
self-healing: a hit whose document no longer exists in the graph is dropped and
the ingest proceeds.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import date as _date
from pathlib import Path
from typing import Iterable, Optional

logger = logging.getLogger(__name__)

# --- vocabulary -------------------------------------------------------------
# Deliberately small and closed. A free-form category field degenerates into
# synonyms ("tools"/"tooling"/"werkzeuge") within a week and then groups
# nothing. Add a category here when a real one is missing, not ad hoc.
CATEGORIES: dict[str, str] = {
    "hermes-betrieb": "Eigene Installation: Config, Server, Cron, Betriebswissen",
    "tooling":        "Werkzeuge um Hermes herum: LightRAG, llama.cpp, MCP-Server",
    "modelle":        "LLMs, Embedder, Quantisierung, Benchmarks",
    "protokolle":     "Spezifikationen und APIs: MCP, OpenAI-API, Standards",
    "security":       "Schwachstellen, Angriffsflaechen, Haertung",
    "sonstiges":      "Passt in keine der obigen Kategorien",
}

TRUST_LEVELS: dict[str, str] = {
    "verifiziert":  "vom Nutzer geprueft oder aus eigenem Code/Config gelesen",
    "auto":         "automatisierte Recherche mit Quelle, vom Nutzer UNGEPRUEFT",
    "unbestaetigt": "ohne belastbare Quelle - nur als Hinweis behandeln",
}

# --- gate thresholds --------------------------------------------------------
MIN_CHARS = 120

# Process/test chatter. These need to describe the *outcome of a run* rather
# than a fact worth remembering, so a genuine note that merely mentions a test
# still passes.
_NOISE_PATTERNS = [
    r"\b(live-?test|smoke-?test)\b.{0,80}\b(erfolgreich|ok|bestanden|passed)\b",
    r"\bverifikation\b.{0,40}\b(erfolgreich|ok|bestanden)\b",
    r"^\s*(test|check)\s*(ok|erfolgreich|passed)\s*[.!]?\s*$",
    r"\balles\s+(laeuft|funktioniert)\s+(wie\s+erwartet|einwandfrei)\b",
]

# Anything that looks like an attribution: a URL, an issue reference, or an
# explicit "Quelle:" marker.
_SOURCE_MARKERS = [
    r"https?://",
    r"\bQuelle\s*:",
    r"\bSource\s*:",
    r"#\d{3,}",
]

_SLUG_RE = re.compile(r"[^a-z0-9]+")


class GateError(ValueError):
    """Raised when a text must not enter the graph. Message is user-facing."""


# --- helpers ----------------------------------------------------------------
def slugify(value: str, max_len: int = 40) -> str:
    """Lowercase ASCII slug used in file_source paths."""
    value = (value or "").lower()
    for src, dst in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        value = value.replace(src, dst)
    value = _SLUG_RE.sub("-", value).strip("-")
    return value[:max_len].strip("-") or "ohne-thema"


def fingerprint(text: str) -> str:
    """Stable hash over normalised content (whitespace/case insensitive)."""
    norm = re.sub(r"\s+", " ", (text or "")).strip().lower()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def build_source_path(category: str, trust: str, topic: str,
                      when: Optional[str] = None) -> str:
    """``<kategorie>__<trust>__<datum>-<thema>.md`` -- the file_source convention.

    Double underscores, NOT slashes: LightRAG stores only the basename of
    ``file_source`` (verified 2026-08-29 -- ``tooling/auto/x.md`` came back as
    ``x.md``), which would strip the category and trust level and leave
    supersede without a grouping key. The separator has to survive
    ``Path(...).name``.

    This is the only structural metadata LightRAG carries through to retrieval
    output, so it doubles as the grouping key for supersede.
    """
    when = when or _date.today().isoformat()
    return "{}__{}__{}-{}.md".format(category, trust, when, slugify(topic))


def parse_source_path(file_source: str) -> Optional[dict]:
    """Inverse of :func:`build_source_path`; ``None`` when it does not match.

    Tolerates a leading directory in case a caller (or a future LightRAG
    version) hands the value back with one.
    """
    name = (file_source or "").strip().replace("\\", "/").split("/")[-1]
    m = re.match(r"^([a-z-]+)__([a-z]+)__(\d{4}-\d{2}-\d{2})-(.+)\.md$", name)
    if not m:
        return None
    return {"category": m.group(1), "trust": m.group(2),
            "date": m.group(3), "topic": m.group(4)}


def build_header(category: str, trust: str, source: str = "",
                 when: Optional[str] = None) -> str:
    """One-line provenance banner prepended to the ingested text.

    It has to survive chunking as readable prose, because its whole purpose is
    to be visible to the model in the retrieved context.
    """
    when = when or _date.today().isoformat()
    parts = [
        "Kategorie: {}".format(category),
        "Vertrauen: {} ({})".format(trust, TRUST_LEVELS.get(trust, "unbekannt")),
        "Stand: {}".format(when),
    ]
    if source:
        parts.append("Quelle: {}".format(source))
    return "[" + " | ".join(parts) + "]"


def has_source(text: str) -> bool:
    return any(re.search(p, text, re.I) for p in _SOURCE_MARKERS)


# --- the gate ---------------------------------------------------------------
def check(text: str, category: str, trust: str, source: str = "",
          known_fingerprints: Optional[dict] = None) -> None:
    """Raise :class:`GateError` when *text* must not enter the graph."""
    text = (text or "").strip()

    if category not in CATEGORIES:
        raise GateError(
            "unbekannte Kategorie '{}'. Erlaubt: {}".format(
                category, ", ".join(sorted(CATEGORIES)))
        )
    if trust not in TRUST_LEVELS:
        raise GateError(
            "unbekannte Vertrauensstufe '{}'. Erlaubt: {}".format(
                trust, ", ".join(sorted(TRUST_LEVELS)))
        )
    if len(text) < MIN_CHARS:
        raise GateError(
            "zu kurz ({} < {} Zeichen). Kurze Statusnotizen gehoeren nicht in "
            "den Wissensgraph - sie verduennen das Retrieval.".format(
                len(text), MIN_CHARS)
        )
    for pat in _NOISE_PATTERNS:
        if re.search(pat, text, re.I | re.M):
            raise GateError(
                "sieht nach Prozess-/Testnotiz aus ('Test erfolgreich' o.ae.). "
                "Der Graph speichert Wissen, nicht Laufprotokolle."
            )
    if trust == "auto" and not has_source(text):
        raise GateError(
            "trust='auto' ohne Quellenangabe. Automatisierte Recherche ohne "
            "Quelle ist genau die Halluzinationsflaeche, die der Graph nicht "
            "aufnehmen soll - URL, 'Quelle:' oder Issue-Referenz ergaenzen, "
            "oder trust='unbestaetigt' setzen."
        )
    if known_fingerprints:
        fp = fingerprint(text)
        hit = known_fingerprints.get(fp)
        if hit:
            raise GateError(
                "inhaltsgleich zu '{}' (Fingerprint {}) - bereits im Graph. "
                "Statt Duplikat: das bestehende Dokument ersetzen.".format(hit, fp)
            )


def superseded_doc_ids(documents: Iterable[dict], category: str, topic: str,
                       when: Optional[str] = None) -> list:
    """Documents on the same category+topic that this ingest replaces.

    This is the structural answer to the 23.08/25.08 contradiction: a newer
    note on the same subject *replaces* its predecessor instead of sitting
    beside it with equal weight.

    The date comparison is ``<=``, not ``<``: a correction on the same day must
    replace the morning's version too, otherwise both end up under the very
    same generated ``file_source`` and the graph holds two documents at one
    path. Identical *content* never reaches this point -- the fingerprint check
    in :func:`check` rejects it earlier -- so ``<=`` only ever collapses a real
    revision, never a duplicate ingest of the same text.
    """
    when = when or _date.today().isoformat()
    topic_slug = slugify(topic)
    out = []
    for doc in documents or []:
        meta = parse_source_path(doc.get("file_path") or "")
        if not meta:
            continue
        if (meta["category"] == category and meta["topic"] == topic_slug
                and meta["date"] <= when):
            out.append(doc.get("id"))
    return [d for d in out if d]


# --- fingerprint index ------------------------------------------------------
def index_path(base: Path) -> Path:
    return base / "ingest_index.json"


def load_index(base: Path) -> dict:
    try:
        return json.loads(index_path(base).read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_index(base: Path, data: dict) -> None:
    try:
        index_path(base).write_text(
            json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        logger.debug("ingest index not writable at %s", base, exc_info=True)


def prune_index(data: dict, live_sources: set) -> dict:
    """Drop entries whose document is gone, so the index cannot block forever."""
    return {fp: src for fp, src in (data or {}).items() if src in live_sources}
