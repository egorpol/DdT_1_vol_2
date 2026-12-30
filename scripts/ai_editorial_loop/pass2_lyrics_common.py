"""Pure-stdlib evidence bundles, schemas and prompt builders for Pass 2 lyrics."""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from collections import defaultdict
from fractions import Fraction
from pathlib import Path

from edition_pipeline.edition_config import opening_staff_clefs

from .dsl import _xml_event_quarters
from .lyric_lint import MEI, RESTS, XML_ID, cross_page_endpoints, local, measures_with_systems, note_syllables, tie_note_ids
from .op_registry import LYRIC_CONNECTORS, LYRIC_WORDPOS, build_ops_workflow_schema, render_ops_prompt_reference, validate_ops

PASS2_WORKFLOW_VERSION = "1"

_STRING = {"type": "string"}
_INTEGER = {"type": "integer"}
_BOOLEAN = {"type": "boolean"}


def _array(items: dict) -> dict:
    return {"type": "array", "items": items}


def _object(**fields: dict) -> dict:
    return {"type": "object", "properties": fields, "required": list(fields)}


def _enum(values, *, nullable=False) -> dict:
    choices = sorted(values)
    if nullable:
        return {"type": ["string", "null"], "enum": [*choices, None]}
    return {"type": "string", "enum": choices}


PASS2_SYSTEM_SCHEMA = _object(
    system=_INTEGER,
    measures=_array(_object(
        measure_id=_STRING, measure_n=_STRING,
        syllables=_array(_object(
            note_id=_STRING, text=_STRING, wordpos=_enum(LYRIC_WORDPOS),
            con=_enum(LYRIC_CONNECTORS, nullable=True), verse_n={"type": "string", "enum": ["1"]},
            fontstyle=_enum({"italic", "normal"}, nullable=True),
        )),
        doubts=_array(_STRING),
    )),
    leading_open_staves=_array(_STRING),
    trailing_open_staves=_array(_STRING),
    system_notes=_STRING,
)

PASS2_AUDIT_SCHEMA = _object(
    unit_id=_STRING,
    systems_audited=_array(_INTEGER),
    verified_clean=_BOOLEAN,
    findings=_array(_object(
        measure_id=_STRING, measure_n=_STRING, staff=_STRING, note_id=_STRING,
        severity=_enum({"error", "warning"}), description=_STRING,
    )),
    ops=build_ops_workflow_schema(stage="pass2"),
    summary=_STRING,
)


def normalize_lyric_op(op: dict) -> dict:
    normalized = dict(op)
    if normalized.get("op") == "set_syl":
        wordpos = normalized.get("wordpos")
        if wordpos in {"i", "m"} and normalized.get("con") in {None, ""}:
            normalized["con"] = "d"
        elif wordpos in {"s", "t"}:
            normalized["con"] = None
        if normalized.get("fontstyle") in {None, "", "normal"}:
            normalized.pop("fontstyle", None)
    return normalized


def flatten_system_lyrics_to_ops(sys_result) -> list[dict]:
    ops = []
    seen = set()
    for measure in sys_result["measures"]:
        for syl in measure["syllables"]:
            note_id = syl["note_id"].strip().removeprefix("#")
            verse_n = syl.get("verse_n", "1")
            key = note_id, verse_n
            if key in seen:
                raise ValueError(f"Duplicate syllable for {key!r}")
            seen.add(key)
            ops.append(normalize_lyric_op({
                "op": "set_syl", "note_id": note_id, "text": syl["text"], "wordpos": syl["wordpos"],
                "verse_n": verse_n, "con": syl.get("con"), "fontstyle": syl.get("fontstyle"),
            }))
    return validate_ops(ops, scope="page", stage="pass2")


def bundle_note_measures(bundle):
    return {
        note["note_id"]: measure["measure_id"]
        for measure in bundle["measures"] for staff in measure["staves"]
        for layer in staff["layers"] for note in layer["notes"]
    }


def system_lyrics_ops(result, bundle) -> list[dict]:
    """Validate a complete system reading against its source note anchors."""
    number = bundle["system"]
    if result["system"] != number or [m["measure_id"] for m in result["measures"]] != [
        m["measure_id"] for m in bundle["measures"]
    ]:
        raise ValueError(f"System {number}: the supplied measure sequence does not match the bundle")
    note_measures = bundle_note_measures(bundle)
    for measure in result["measures"]:
        for syllable in measure["syllables"]:
            note_id = syllable["note_id"].strip().removeprefix("#")
            if note_measures.get(note_id) != measure["measure_id"]:
                raise ValueError(f"System {number}: note {note_id!r} is outside measure {measure['measure_id']}")
    return flatten_system_lyrics_to_ops(result)


def _layer_timeline(layer: ET.Element):
    """Yield each timed event with its onset in written quarter-note units."""
    onset = Fraction(0)

    def visit(container, ratio):
        nonlocal onset
        for event in container:
            kind = local(event)
            if kind in {"beam", "ligature", "tuplet", "graceGrp"}:
                scale = Fraction(int(event.get("numbase", "2")), int(event.get("num", "3"))) if kind == "tuplet" else 1
                yield from visit(event, ratio * scale if kind != "graceGrp" else Fraction(0))
            elif kind in {"note", "chord", "space", "mSpace"} | RESTS:
                yield event, str(onset)
                if event.get("grace") is None:
                    onset += ratio * _xml_event_quarters(event)

    yield from visit(layer, Fraction(1))


def _pitch(note: ET.Element) -> str:
    accid = note.get("accid")
    if accid is None:
        accid = next((el.get("accid") for el in note.findall(f"{MEI}accid") if el.get("accid")), None)
    sign = {"s": "#", "f": "b", "n": "♮", "ss": "##", "ff": "bb"}.get(accid, accid or "")
    return f"{note.get('pname', '')}{sign}{note.get('oct', '')}"


def _unruled(path) -> str | None:
    if path and "facs_ruler" not in Path(path).parts:
        return str(path)
    return None


def note_underlay(note: ET.Element) -> list[dict]:
    return [
        {"text": "".join(syl.itertext()), "wordpos": syl.get("wordpos"),
         "verse_n": verse, "con": syl.get("con"), "fontstyle": syl.get("fontstyle")}
        for verse, syl in note_syllables(note)
    ]


def build_pass2_system_bundles(stage3_mei, *, stage0_page_rec, cross_page_ties=None,
                               verovio_crops=None, edition_config=None) -> list[dict]:
    """Pair aligned Stage 0 source crops with fresh Stage 3 note anchors and renders."""
    root = ET.parse(stage3_mei).getroot()
    rec = stage0_page_rec
    page = rec["bsb_image_number"]
    unit = rec.get("unit_id") or rec["bsb_stem"]
    crops = rec["facs_crops"]
    roles = edition_config.roles_for_clefs(opening_staff_clefs(root)) if edition_config else {}
    facs_systems = {int(system["system"]): system for system in crops["systems"]}
    rendered = {int(system["system"]): system for system in (verovio_crops or {}).get("systems", [])}
    facs_measures = {mid: path for mid, path in crops.get("measure_pngs", {}).items() if _unruled(path)}
    facs_measures.update({
        m["measure_id"]: path for system in facs_systems.values() for m in system.get("measures", [])
        if (path := _unruled(m.get("png")))
    })
    facs_measures.update({
        mid: path for mid, value in crops.get("unruled_measure_pngs", {}).items() if (path := _unruled(value))
    })
    tie_in = tie_note_ids(root, extra=cross_page_endpoints(cross_page_ties, page))
    tie_out = tie_note_ids(root, incoming=False, extra=cross_page_endpoints(cross_page_ties, page, incoming=False))
    systems = defaultdict(list)
    after_rest = {}
    seen_measures = set()

    for system, measure in measures_with_systems(root):
        mid = measure.get(XML_ID)
        if not mid or mid in seen_measures:
            raise ValueError(f"{unit}: missing or duplicate Stage 3 measure ID {mid!r}")
        seen_measures.add(mid)
        facs = _unruled(facs_measures.get(mid))
        if not facs:
            raise ValueError(f"{unit} system {system}: no unruled facsimile measure crop for {mid}")
        staves = []
        for staff in measure.findall(f"{MEI}staff"):
            staff_n = staff.get("n", "1")
            layers = []
            for layer in staff.findall(f"{MEI}layer"):
                layer_n = layer.get("n", "1")
                voice = staff_n, layer_n
                notes = []
                for event, onset in _layer_timeline(layer):
                    kind = local(event)
                    if kind not in {"note", "chord"}:
                        after_rest[voice] = kind in RESTS
                        continue
                    members = [event] if kind == "note" else event.findall(f"{MEI}note")
                    for note in members:
                        nid = note.get(XML_ID)
                        if not nid:
                            raise ValueError(f"{unit} measure {mid}: Stage 3 note has no xml:id")
                        notes.append({
                            "note_id": nid, "pitch": _pitch(note), "dur": note.get("dur") or event.get("dur"),
                            "dots": int(note.get("dots") or event.get("dots") or "0"), "onset": onset,
                            "tie_in": nid in tie_in, "tie_out": nid in tie_out,
                            "after_rest": after_rest.get(voice, False),
                            "existing_syl": note_underlay(note),
                        })
                    if any(note.get(XML_ID) not in tie_in for note in members):
                        after_rest[voice] = False
                layers.append({"layer_n": layer_n, "notes": notes})
            staves.append({"staff_n": staff_n, "role": roles.get(staff_n), "layers": layers})
        systems[system].append({
            "measure_id": mid, "measure_n": measure.get("n", ""), "facs_measure_png": facs, "staves": staves,
        })

    bundles = []
    for system, measures in systems.items():
        facs = facs_systems.get(system, {})
        facs_path = _unruled(facs.get("png"))
        if not facs_path:
            raise ValueError(f"{unit} system {system}: no unruled facsimile system crop")
        mids = [measure["measure_id"] for measure in measures]
        for kind, crop in (("facsimile", facs), ("Verovio", rendered.get(system, {}))):
            ids = crop.get("measure_ids") or [m["measure_id"] for m in crop.get("measures", [])]
            if ids and mids != ids:
                raise ValueError(f"{unit} system {system}: {kind} measure IDs disagree with Stage 3")
        verovio_path = rendered.get(system, {}).get("png")
        if verovio_crops is not None and not verovio_path:
            raise ValueError(f"{unit} system {system}: no fresh Stage 3 Verovio system crop")
        bundles.append({
            "system": system, "unit_id": unit, "bsb_image_number": page, "printed_page": rec.get("printed_page"),
            "facs_system_png": facs_path, "verovio_system_png": verovio_path, "measures": measures,
        })
    return bundles


def pass2_standing_instructions(cfg) -> str:
    return f"""You are READ-ONLY. Never modify files on disk and never run shell commands (`run_command`).
Only use `read_file` to inspect the provided PNG crops, then return strict JSON via `finish`.

Transcribe the Latin vocal text underlay for {cfg.edition.composer}'s {cfg.edition.title}
from Gehrmann's 1894 print (Vorwort IX–X). Read the unruled facsimile before assigning
syllables to the existing Stage 3 note IDs. Keep the notes, rests, ties and all other notation intact.
Use verse_n="1". Use wordpos i/m/t for initial/medial/terminal syllables and s for one-syllable words.
Encode printed tight baseline hyphens with con="d" on i/m, including across melismas, bars, systems
and pages. Always emit con="d" for wordpos "i" or "m" (never con=null on "i"/"m"), do not include an
ASCII hyphen in the text, and do not use underscore extenders. Set con=null on s/t. Keep attached
punctuation and use italic only where printed. Leave melisma continuations and tie-in notes untexted.
Check each renewed entry after a rest (Zarlino Rule 7).
Report unreadable text or ambiguous anchors in doubts and preserve open words at system boundaries."""


def pass2_audit_standing_instructions(cfg) -> str:
    return (
        pass2_standing_instructions(cfg)
        + "\nStay strictly READ-ONLY (never call `run_command`; inspect only the provided PNG crops via `read_file`). "
          "Independently verify every syllable against the facsimile and its rendered alignment. "
          "Check the reconstructed Latin for omissions and inconsistencies, then confirm each issue in print. "
          "Return lyric fixes only for your assigned measures. Use clear_syl when removing a syllable."
        + "\n" + render_ops_prompt_reference(stage="pass2")
    )


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _bundle_table(bundle) -> str:
    lines = ["System " + _json({k: v for k, v in bundle.items() if k not in {"measures", "work_context"}})]
    for measure in bundle["measures"]:
        lines.append("Measure " + _json({k: v for k, v in measure.items() if k != "staves"}))
        for staff in measure["staves"]:
            for layer in staff["layers"]:
                lines.append(f"Staff {staff['staff_n']} ({staff.get('role') or '-'}) / layer {layer['layer_n']}")
                lines.append("note_id\tpitch\tdur\tdots\tonset\tflags\texisting_syl")
                for note in layer["notes"]:
                    values = [str(note[key]) for key in ("note_id", "pitch", "dur", "dots", "onset")]
                    flags = ",".join(key for key in ("tie_in", "tie_out", "after_rest") if note[key])
                    lines.append("\t".join([*values, flags or "-", _json(note["existing_syl"])]))
    return "\n".join(lines)


def build_pass2_round1_prompt(bundle, *, work_context) -> str:
    return (
        "Read the facs_system_png and each facs_measure_png using read_file. Compare with "
        "verovio_system_png to align the text to notes. Return every listed measure in order, "
        "even when it has no syllables. Return a complete reading for this system.\n"
        "Note flags list the true values of tie_in, tie_out, and after_rest.\n"
        f"Work context\n{_json(work_context)}\nSystem bundle\n{_bundle_table(bundle)}"
    )


def build_pass2_retry_prompt(bundle, findings, round_num) -> str:
    return (
        f"Round {round_num}. Recheck the following findings against the print. Return a complete "
        "replacement reading for this system, including correct syllables from the prior round.\n"
        f"Findings\n{_json(findings)}\n{build_pass2_round1_prompt(bundle, work_context=bundle.get('work_context'))}"
    )


def build_pass2_audit_prompt(bundles, *, reconstructed_text, warnings, work_context=None) -> str:
    return (
        "Read each facs_system_png and corresponding verovio_with_lyrics crop with read_file. "
        "Verify this slice independently. Report all findings, marking verified_clean only if each "
        "assigned system is correct. Return set_syl or clear_syl operations for confirmed fixes.\n"
        f"Work context\n{_json(work_context)}\nVoice texts\n{_json(reconstructed_text)}\n"
        f"Lyric lint warnings\n{_json(warnings)}\n"
        "Note flags list the true values of tie_in, tie_out, and after_rest.\n"
        "Systems\n" + "\n".join(_bundle_table(bundle) for bundle in bundles)
    )
