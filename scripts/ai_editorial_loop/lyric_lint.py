"""Deterministic MEI text-underlay checks for pages and complete works."""
from __future__ import annotations

import re
import unicodedata
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .op_registry import LYRIC_JOINERS, LYRIC_OPEN_WORDPOS, LYRIC_WORDPOS

MEI = "{http://www.music-encoding.org/ns/mei}"
XML_ID = "{http://www.w3.org/XML/1998/namespace}id"
RESTS = frozenset({"rest", "mRest"})
CLOSING = frozenset({"m", "t"})


def local(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def bsb_page(value: Path | str) -> int | None:
    match = re.search(r"bsb\d+_(\d{5})", str(value))
    return int(match[1]) if match else None


def mei_page(root: ET.Element, path: Path | str = "") -> int | None:
    surfaces = list(root.iter(f"{MEI}surface"))
    for surface in surfaces:
        for value in (surface.get("corresp"), surface.get(XML_ID), *(g.get("target") for g in surface)):
            value = value or ""
            if (page := bsb_page(value)) is not None:
                return page
            if match := re.search(r"/canvas/(\d+)(?:\D|$)", value):
                return int(match[1])
    if (page := bsb_page(path)) is not None:
        return page
    if len(surfaces) == 1:
        number = surfaces[0].get("n", "")
        if number.isascii() and number.isdigit():
            return int(number)
    return None


def cross_page_endpoints(ties, page: int | None = None, *, incoming: bool = True) -> set[str]:
    """Return page-scoped tie anchors, or all anchors when given no page."""
    if isinstance(ties, dict):
        if not ties:
            return set()
        if "ties" not in ties:
            raise ValueError("A cross-page tie object must contain 'ties'")
        ties = ties["ties"]
    page_field, anchor = ("to_page", "endid") if incoming else ("from_page", "startid")
    page_number = int(page) if page is not None else None
    endpoints = set()
    for tie in ties or ():
        if page_number is not None:
            number = str(tie.get(page_field, ""))
            if not (number.isascii() and number.isdigit() and int(number) == page_number):
                continue
        if endpoint := tie.get(anchor):
            endpoints.add(endpoint.strip().removeprefix("#"))
    return endpoints


def tie_note_ids(root: ET.Element, *, incoming: bool = True, extra=()) -> set[str]:
    anchor = "endid" if incoming else "startid"
    ids = {value.strip().removeprefix("#") for value in extra or () if value}
    ids.update(tie.get(anchor).strip().removeprefix("#")
               for tie in root.iter(f"{MEI}tie") if tie.get(anchor))
    for chord in root.iter(f"{MEI}chord"):
        if chord.get(XML_ID) in ids:
            ids.update(note.get(XML_ID) for note in chord.iter(f"{MEI}note") if note.get(XML_ID))
    return ids


def measures_with_systems(root: ET.Element):
    system = 1
    has_music = False
    for element in root.iter():
        if element.tag == f"{MEI}measure":
            has_music = True
            yield system, element
        elif element.tag in {f"{MEI}sb", f"{MEI}pb"} and has_music:
            system += 1
            has_music = False


def note_syllables(note: ET.Element):
    """Yield the verse number and syllable element in score order."""
    for child in note:
        if child.tag == f"{MEI}verse":
            yield from (((child.get("n") or "1"), syl) for syl in child.iter(f"{MEI}syl"))
        elif child.tag == f"{MEI}syl":
            yield "1", child


@dataclass(frozen=True)
class Event:
    element: ET.Element
    kind: str
    measure: ET.Element
    staff: str
    layer: str
    system: int
    unit: str | None = None
    tied: bool = False

    def finding(self, check: str, message: str, *, severity: str = "error") -> dict:
        item = {
            "stage": "lyric_lint", "severity": severity, "check": check,
            "measure_id": self.measure.get(XML_ID, ""), "measure_n": self.measure.get("n", ""),
            "staff_n": self.staff, "layer_n": self.layer, "xml_id": self.element.get(XML_ID, ""),
            "message": message, "system": self.system,
        }
        if self.unit is not None:
            item["unit_id"] = self.unit
        return item


@dataclass(frozen=True)
class Syllable:
    element: ET.Element
    event: Event

    @property
    def text(self) -> str:
        return "".join(self.element.itertext())

    @property
    def pos(self) -> str:
        return self.element.get("wordpos", "")

    @property
    def con(self) -> str | None:
        return self.element.get("con")


def _events(root: ET.Element, extra=(), unit=None):
    ties = tie_note_ids(root, extra=extra)
    for system, measure in measures_with_systems(root):
        for staff in measure.findall(f"{MEI}staff"):
            for layer in staff.findall(f"{MEI}layer"):
                for element in layer.iter():
                    kind = local(element)
                    if kind in {"note", "space", "mSpace"} | RESTS:
                        yield Event(element, kind, measure, staff.get("n", "1"), layer.get("n", "1"),
                                    system, unit, element.get(XML_ID) in ties)


def _collect(documents):
    voices = defaultdict(list)
    streams = defaultdict(list)
    counts = defaultdict(int)
    has_underlay = False
    total_syls = 0
    for root, extra, unit in documents:
        for event in _events(root, extra, unit):
            voices[event.staff, event.layer].append(event)
            counts.setdefault(event.staff, 0)
            if event.kind == "note":
                if not has_underlay and any(child.tag in {f"{MEI}verse", f"{MEI}syl"} for child in event.element):
                    has_underlay = True
                for verse, syl in note_syllables(event.element):
                    streams[event.staff, event.layer, verse].append(Syllable(syl, event))
                    counts[event.staff] += 1
                    total_syls += 1
    return voices, streams, dict(counts), total_syls, has_underlay


def _words(stream: list[Syllable]) -> list[tuple[str, Event]]:
    words = []
    pending = ""
    start = None
    for syl in stream:
        if pending and syl.pos not in CLOSING:
            words.append((pending + "…", start))
            pending = ""
        if not pending:
            start = syl.event
            pending = "…" if syl.pos in CLOSING else ""
        pending += syl.text
        if syl.pos not in LYRIC_OPEN_WORDPOS:
            words.append((pending, start))
            pending = ""
    if pending:
        words.append((pending + "…", start))
    return words


def _reconstruct(streams, staff_roles):
    result, word_locations = {}, {}
    for (staff, layer, verse), stream in streams.items():
        key = f"s{staff}_l{layer}_v{verse}"
        located = _words(stream)
        words = [word for word, _ in located]
        word_locations[key] = located
        result[key] = {
            "staff": staff, "layer": layer, "verse": verse, "role": (staff_roles or {}).get(staff),
            "syl_count": len(stream), "text": " ".join(words), "words": words,
            "leading_open": stream[0].pos in CLOSING,
            "trailing_open": stream[-1].pos in LYRIC_OPEN_WORDPOS or stream[-1].con == "d",
        }
    return result, word_locations


def extract_voice_texts(root, *, staff_roles=None) -> dict[str, dict[str, Any]]:
    """Reconstruct the text by staff, layer and verse for a single MEI score."""
    _, streams, _, _, _ = _collect([(root, (), None)])
    result, _ = _reconstruct(streams, staff_roles)
    return result


def _edit_distance_one(left: str, right: str) -> bool:
    if len(left) > len(right):
        left, right = right, left
    if len(left) == len(right):
        return sum(a != b for a, b in zip(left, right)) == 1
    if len(right) == len(left) + 1:
        mismatch = next((i for i, (a, b) in enumerate(zip(left, right)) if a != b), len(left))
        return left[mismatch:] == right[mismatch + 1:]
    return False


def _hapax_findings(word_locations):
    occurrences = defaultdict(list)
    for located in word_locations.values():
        for word, event in located:
            if "…" in word:
                continue
            normalized = "".join(c for c in word.lower() if not unicodedata.category(c).startswith("P"))
            if normalized:
                occurrences[normalized].append(event)
    references = sorted(word for word, events in occurrences.items()
                        if len(events) >= 3 or len({(e.staff, e.layer) for e in events}) >= 2)
    for word, events in occurrences.items():
        if len(word) >= 4 and len(events) == 1:
            near = next((ref for ref in references if _edit_distance_one(word, ref)), None)
            if near is not None:
                yield events[0].finding("lyric_cross_voice_hapax_typo",
                                        f"Compare unique reading {word!r} with {near!r}.", severity="warning")


def _syllable_findings(syl: Syllable):
    text, pos, con = syl.text, syl.pos, syl.con
    finding = syl.event.finding
    if syl.event.tied:
        yield finding("lyric_on_tied_continuation", "A tied continuation carries a syllable.")
    has_control_whitespace = any(c in text for c in "\n\r\t")
    if not text.strip() or text != text.strip() or has_control_whitespace:
        yield finding("lyric_empty_or_whitespace", "Syllable is empty or contains edge or control whitespace.")
    if "-" in text:
        yield finding("lyric_embedded_hyphen", "Encode a printed hyphen with con=d between syllables.")
    if pos not in LYRIC_WORDPOS:
        yield finding("lyric_wordpos_invalid", f"Invalid or missing syllable wordpos {pos!r}.")
    if pos in LYRIC_OPEN_WORDPOS and con not in LYRIC_JOINERS or pos in {"s", "t"} and con == "d":
        yield finding("lyric_wordpos_con_mismatch", f"wordpos={pos!r} is incompatible with con={con!r}.")
    if con == "u":
        yield finding("lyric_con_underscore", "Compare this extender with Gehrmann's print.", severity="warning")
    if not has_control_whitespace and (
        re.search(r"\s|[0-9]", text.strip()) or pos in LYRIC_OPEN_WORDPOS and text.endswith(tuple(".,:;!?"))
    ):
        yield finding("lyric_internal_space_or_digit", "Check syllable spacing, digits or mid-word punctuation.",
                      severity="warning")


def _event_findings(voices, counts, *, page_mode, require_lyrics):
    for (staff, _), events in voices.items():
        first = True
        after_rest = False
        active_verses = set()
        texted = any(next(note_syllables(e.element), None) is not None for e in events if e.kind == "note")
        for event in events:
            if event.kind in RESTS:
                if active_verses:
                    yield event.finding("lyric_open_hyphen_across_rest", "A rest interrupts an open word.",
                                        severity="warning")
                after_rest = True
                continue
            if event.kind != "note":
                after_rest = False
                continue
            syllables = list(note_syllables(event.element))
            for verse, syl in syllables:
                if syl.get("wordpos") in LYRIC_OPEN_WORDPOS:
                    active_verses.add(verse)
                else:
                    active_verses.discard(verse)
            if event.tied:
                continue
            if texted and not syllables and (after_rest or first and not page_mode):
                yield event.finding("lyric_zarlino_rule7_entry", "Check the untexted vocal entry (Zarlino Rule 7).",
                                    severity="warning")
            first = False
            after_rest = False

    if (require_lyrics or not page_mode) and any(counts.values()):
        missing = {staff for staff, n in counts.items() if not n}
        for events in voices.values():
            for event in events:
                if event.staff in missing and event.kind == "note" and not event.tied:
                    missing.remove(event.staff)
                    yield event.finding("lyric_untexted_active_staff", "This active staff has no syllables.")
                    break


def _lint(documents, *, page_mode, require_lyrics, staff_roles):
    voices, streams, counts, total, has_underlay = _collect(documents)
    result = {
        "status": "skipped", "total_syls": total, "blocking_errors": [], "warnings": [],
        "per_staff_counts": {}, "boundaries": {}, "reconstructed_text": {},
    }
    if not has_underlay and not require_lyrics:
        return result

    texts, word_locations = _reconstruct(streams, staff_roles)
    result.update(per_staff_counts=counts, reconstructed_text=texts, boundaries={
        key: {field: text[field] for field in ("leading_open", "trailing_open")} for key, text in texts.items()
    })

    errors, warnings = result["blocking_errors"], result["warnings"]
    if require_lyrics and not total:
        first = next((events[0] for events in voices.values()), None)
        if first is None:
            first = Event(ET.Element(""), "", ET.Element(""), "", "", 1)
        errors.append(first.finding("lyrics_missing", "The score contains no syllables."))

    for stream in streams.values():
        previous = None
        for syl in stream:
            for finding in _syllable_findings(syl):
                (errors if finding["severity"] == "error" else warnings).append(finding)
            if previous is not None and previous.pos in LYRIC_WORDPOS and syl.pos in LYRIC_WORDPOS:
                if (previous.pos in LYRIC_OPEN_WORDPOS) != (syl.pos in CLOSING):
                    item = syl.event.finding("lyric_wordpos_sequence",
                                             f"Invalid transition {previous.pos} → {syl.pos} in the same verse.")
                    item["previous"] = previous.event.finding("lyric_wordpos_sequence", "Previous syllable.")
                    errors.append(item)
            previous = syl
        if not page_mode:
            if stream[0].pos in CLOSING:
                errors.append(stream[0].event.finding("lyric_boundary_open_start", "The work starts mid-word."))
            if stream[-1].pos in LYRIC_OPEN_WORDPOS or stream[-1].con == "d":
                errors.append(stream[-1].event.finding("lyric_boundary_open_end", "The work ends mid-word."))

    for finding in _event_findings(voices, counts, page_mode=page_mode, require_lyrics=require_lyrics):
        (errors if finding["severity"] == "error" else warnings).append(finding)
    if not page_mode:
        warnings.extend(_hapax_findings(word_locations))
    result["status"] = "failed" if errors else "warnings" if warnings else "passed"
    return result


def lint_lyrics_root(root, *, page_mode=False, require_lyrics=False,
                     extra_tie_endids=None, staff_roles=None) -> dict[str, Any]:
    return _lint([(root, extra_tie_endids, None)], page_mode=page_mode,
                 require_lyrics=require_lyrics, staff_roles=staff_roles)


def lint_lyrics_mei(mei_path, *, page_mode=False, require_lyrics=False,
                    extra_tie_endids=None, staff_roles=None) -> dict[str, Any]:
    return lint_lyrics_root(ET.parse(mei_path).getroot(), page_mode=page_mode, require_lyrics=require_lyrics,
                            extra_tie_endids=extra_tie_endids, staff_roles=staff_roles)


def lint_stitched_work_lyrics(page_meis, *, cross_page_ties=None,
                              staff_roles=None, require_lyrics=True) -> dict[str, Any]:
    """Check page MEIs in supplied score order, retaining page-local finding locations.

    Each entry may be a path or a record containing mei, unit_id and bsb_image_number.
    """
    documents = []
    for entry in page_meis:
        metadata = entry if isinstance(entry, dict) else {}
        path = Path(metadata["mei"] if metadata else entry)
        root = ET.parse(path).getroot()
        unit = metadata.get("unit_id") or re.sub(r"_(stage3|pass2)$", "", path.stem)
        page = metadata.get("bsb_image_number") or mei_page(root, path)
        documents.append((root, cross_page_endpoints(cross_page_ties, page), unit))
    return _lint(documents, page_mode=False, require_lyrics=require_lyrics, staff_roles=staff_roles)
