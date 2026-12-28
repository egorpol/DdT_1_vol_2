"""Verify Hermann Gehrmann's 68 Kritischer Commentar entries transcription and lookup helpers."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from ai_editorial_loop.context_bundle import load_kritische_bemerkungen, lookup_kritische_bemerkungen

KB_PATH = ROOT / "validation" / "kritische_bemerkungen.json"


def test_kritische_bemerkungen_counts_and_integrity():
    data = json.loads(KB_PATH.read_text(encoding="utf-8"))
    entries = data["entries"]
    assert len(entries) == data["counts"]["total"] == 68
    assert {e["id"] for e in entries} == {f"kb_{n:02}" for n in range(1, 69)}
    for entry in entries:
        assert entry["bsb_image"] == f"bsb00023111_{entry['printed_page'] + 20:05d}"
        assert entry["source_image"] in data["source"]["bsb_images"]
        assert len(entry["text"].strip()) > 15


def test_kritischer_commentar_lookup():
    entries = load_kritische_bemerkungen(KB_PATH)
    assert lookup_kritische_bemerkungen(entries, printed_page=7) == []
    hit, = lookup_kritische_bemerkungen(entries, printed_page=10, system=2, system_measure=1)
    assert hit["id"] == "kb_01"
    assert "Tenor" in hit["text"]
    assert not lookup_kritische_bemerkungen(entries, printed_page=10, system=2, system_measure=2)
    assert not lookup_kritische_bemerkungen(entries, printed_page=10, system=1)
    assert any(e["id"] == "kb_03" for e in lookup_kritische_bemerkungen(entries, printed_page=24))
