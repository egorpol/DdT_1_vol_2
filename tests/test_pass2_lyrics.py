"""Pass 2 underlay checks, CLI handoff and Stage 3 page-ledger replay."""
from __future__ import annotations

import asyncio
import ast
import json
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from ai_editorial_loop.gate import run_deterministic_gate
from ai_editorial_loop.lyric_lint import (
    MEI, XML_ID, cross_page_endpoints, extract_voice_texts, lint_lyrics_mei, lint_lyrics_root, lint_stitched_work_lyrics,
)
from ai_editorial_loop.op_registry import (
    OpValidationError, build_ops_json_schema, build_ops_workflow_schema, validate_op,
)
from ai_editorial_loop.pass2_lyrics_common import (
    PASS2_AUDIT_SCHEMA, PASS2_SYSTEM_SCHEMA, build_pass2_system_bundles, flatten_system_lyrics_to_ops,
)
from ai_editorial_loop.patch_ops import (
    PatchError, _build_indexes, _lyrics, _op_target_measure_ids, apply_patch_ops, serialize_mei_with_pis,
)
from assemble_work_mei import assemble_work
from corpus_fixtures import KEY, score_repo, write_json
from edition_pipeline.audit_trail import export_work_provenance
from edition_pipeline.exceptions import ReceiptVerificationError
from edition_pipeline.fingerprints import sha256_file
from edition_pipeline.ledger import verify_ledger_chain
from edition_pipeline.receipts import build_pass2_receipt, verify_pass2_receipt, write_receipt
from edition_pipeline.replay import apply_and_record_ledger_ops, replay_unit_from_stage2
from fix_rest_placements import VIEWER_VEROVIO_OPTIONS, _render_and_extract
import pass2_apply_and_gate as pass2_cli

CLI = ROOT / "scripts/pass2_apply_and_gate.py"
SVG = "{http://www.w3.org/2000/svg}"


def note(nid, text=None, pos="s", con=None, *, dur="2", pitch="c"):
    syllable = ""
    if text is not None:
        connector = f' con="{con}"' if con is not None else ""
        position = f' wordpos="{pos}"' if pos is not None else ""
        syllable = f'<verse n="1"><syl{position}{connector}>{text}</syl></verse>'
    return f'<note xml:id="{nid}" pname="{pitch}" oct="4" dur="{dur}">{syllable}</note>'


def measure(*voices, mid="m1", number="1", controls="", right="", facs=""):
    staves = "".join(
        f'<staff n="{index}"><layer n="1">{voice}</layer></staff>'
        for index, voice in enumerate(voices, 1)
    )
    return f'<measure xml:id="{mid}" n="{number}" {right} {facs}>{staves}{controls}</measure>'


def score(*measures, page=27, staves=1):
    staff_defs = "".join(
        f'<staffDef n="{index}" lines="5" clef.shape="G" clef.line="2">'
        '<keySig sig="0"/><meterSig count="4" unit="4" sym="common"/></staffDef>'
        for index in range(1, staves + 1)
    )
    return ET.fromstring(f"""
      <mei xmlns="http://www.music-encoding.org/ns/mei" meiversion="5.1+CMN">
        <meiHead><fileDesc><titleStmt><title>Pass 2 fixture</title></titleStmt><pubStmt/></fileDesc></meiHead>
        <music><facsimile><surface xml:id="surf{page}" n="1" ulx="0" uly="0" lrx="1000" lry="800"
            corresp="https://api.digitale-sammlungen.de/iiif/presentation/v2/bsb00023111/canvas/{page}">
          <graphic target="https://example.test/bsb00023111_{page:05d}.jpg" width="1000" height="800"/>
          <zone xml:id="zone{page}" type="measure" ulx="10" uly="10" lrx="990" lry="790"/>
        </surface></facsimile><body><mdiv><score>
          <scoreDef><staffGrp symbol="bracket">{staff_defs}</staffGrp></scoreDef>
          <section>{''.join(measures)}</section>
        </score></mdiv></body></music>
      </mei>
    """)


def write_mei(path, root):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(serialize_mei_with_pis(root), encoding="utf-8")
    return path


def set_syl(nid, text="Be", wordpos="s", **kwargs):
    return {"op": "set_syl", "note_id": nid, "text": text, "wordpos": wordpos, **kwargs}


def clear_syl(nid, **kwargs):
    return {"op": "clear_syl", "note_id": nid, **kwargs}


@pytest.mark.parametrize("changes", [
    {"note_id": "#1bad"}, {"note_id": "doc:n1"}, {"note_id": True},
    {"text": ""}, {"text": " Be"}, {"text": "Be "}, {"text": "B-e"}, {"text": "B\ne"},
    {"text": "B\re"}, {"text": "B\te"}, {"text": 12}, {"wordpos": "z"}, {"wordpos": None},
    {"verse_n": ""}, {"verse_n": True}, {"verse_n": 1}, {"verse_n": "٠١"}, {"verse_n": "01"},
    {"verse_n": None}, {"con": "x"}, {"con": []}, {"fontstyle": "bold"},
    {"wordpos": "s", "con": "d"}, {"wordpos": "t", "con": "d"}, {"wordpos": "i", "con": None},
    {"wordpos": "m", "con": ""}, {"wordpos": "m", "con": "u"}, {"wordpos": "m", "con": "s"},
])
def test_set_syl_closed_validation(changes):
    with pytest.raises(OpValidationError):
        validate_op(dict(set_syl("#n1"), **changes), stage="pass2")


def test_clear_syl_and_workflow_schemas():
    for value in (None, "", 1, True, "01", "١"):
        with pytest.raises(OpValidationError):
            validate_op(clear_syl("n1", verse_n=value))
    with pytest.raises(OpValidationError):
        validate_op(clear_syl("n1/n2"))
    for connector in ("d", "b", "t", "c", "v"):
        validate_op(set_syl("#n1", wordpos="m", con=connector, fontstyle="italic", verse_n="2"), stage="work")
    for connector in (None, "", "u", "s", "c"):
        validate_op(set_syl("n1", con=connector, fontstyle="normal"))

    strict = {b["properties"]["op"]["const"]: b for b in build_ops_json_schema()["items"]["oneOf"]}
    assert strict["set_syl"]["required"] == ["op", "note_id", "text", "wordpos"]
    assert strict["clear_syl"]["required"] == ["op", "note_id"]
    assert strict["set_syl"]["allOf"][0]["then"]["required"] == ["con"]
    workflow = build_ops_workflow_schema(stage="pass2")
    assert set(workflow["items"]["properties"]["op"]["enum"]) == {"set_syl", "clear_syl"}

    def assert_no_empty_enum(schema):
        if isinstance(schema, dict):
            assert "" not in schema.get("enum", [])
            for value in schema.values():
                assert_no_empty_enum(value)
        elif isinstance(schema, list):
            for value in schema:
                assert_no_empty_enum(value)

    for schema in (workflow, PASS2_SYSTEM_SCHEMA, PASS2_AUDIT_SCHEMA):
        assert_no_empty_enum(schema)


def test_patch_ids_measure_targets_and_collision_suffixes():
    root = score(measure(note("n1") + note("n1_v1") + note("n1_v1_2") + note("n1_v1_s1")))
    before = ET.tostring(root)
    updated, log = apply_patch_ops(root, [set_syl("#n1", wordpos="i", con="d", fontstyle="italic")])
    assert ET.tostring(root) == before
    assert log == [{"op": "set_syl", "note_id": "n1", "measure_id": "m1", "verse_n": "1",
                    "text": "Be", "wordpos": "i", "con": "d"}]
    verse = updated.find(f".//{MEI}verse")
    syl = verse.find(f"{MEI}syl")
    assert verse.get(XML_ID) == "n1_v1_3"
    assert syl.get(XML_ID) == "n1_v1_s1_2"
    assert (syl.get("wordpos"), syl.get("con"), syl.get("fontstyle")) == ("i", "d", "italic")
    revised, _ = apply_patch_ops(updated, [set_syl("n1", "Bis", con="", fontstyle="normal")])
    second = revised.find(f".//{MEI}verse")
    assert second.attrib == verse.attrib
    assert second.find(f"{MEI}syl").attrib == {XML_ID: "n1_v1_s1_2", "wordpos": "s"}
    assert second.find(f"{MEI}syl").text == "Bis"
    by_id, parents, _ = _build_indexes(revised)
    for op in (clear_syl("#n1"), set_syl("#n1")):
        assert _op_target_measure_ids(op, by_id, parents) == {"m1"}
    with pytest.raises(PatchError, match="has no verse"):
        apply_patch_ops(revised, [clear_syl("n1", verse_n="2")])
    _, removed = apply_patch_ops(revised, [clear_syl("#n1")])
    assert removed == [{"op": "clear_syl", "note_id": "n1", "measure_id": "m1", "verse_n": "1"}]


def test_set_and_clear_unnumbered_verse_with_markup():
    root = score(measure(
        '<note xml:id="n1" pname="c" oct="4" dur="1"><verse xml:id="v">'
        '<syl xml:id="s" wordpos="s"><rend>Be</rend></syl></verse></note>'
    ))
    revised, _ = apply_patch_ops(root, [set_syl("n1", "Bis")])
    verse, = revised.findall(f".//{MEI}verse")
    syl, = verse.findall(f"{MEI}syl")
    assert verse.attrib == {XML_ID: "v", "n": "1"}
    assert syl.get(XML_ID) == "s" and "".join(syl.itertext()) == "Bis" and not list(syl)
    cleared, _ = apply_patch_ops(root, [clear_syl("n1")])
    assert not list(cleared.iter(f"{MEI}verse"))
    assert extract_voice_texts(root)["s1_l1_v1"]["text"] == "Be"


@pytest.mark.parametrize("target", ["r", "mr", "ch", "unknown"])
def test_lyric_ops_require_note(target):
    root = score(measure(
        '<rest xml:id="r" dur="4"/><mRest xml:id="mr"/>'
        f'<chord xml:id="ch" dur="2">{note("n")}</chord>'
    ))
    for op in (set_syl(target), clear_syl(target)):
        with pytest.raises(PatchError, match="does not identify"):
            apply_patch_ops(root, [op])


def test_lyric_conservation_is_per_op_and_ignores_formatting():
    root = score(measure(note("n1")))
    set_op = set_syl("n1", wordpos="i", con="d")
    remove = {"op": "delete_event", "event_id": "n1"}
    for mode in (True, False):
        with pytest.raises(PatchError, match="Edit would remove existing verse or syllable underlay"):
            apply_patch_ops(root, [set_op, remove], enforce_conservation=mode)
    revised, _ = apply_patch_ops(root, [set_op, set_syl("n1")])
    assert revised.find(f".//{MEI}syl").get("wordpos") == "s"
    cleared, _ = apply_patch_ops(root, [set_op, clear_syl("n1")])
    assert not _lyrics(cleared)
    original = _lyrics(revised)
    verse = revised.find(f".//{MEI}verse")
    verse.text = "\n   "
    verse.tail = "\n      "
    verse.find(f"{MEI}syl").tail = "\n  "
    assert _lyrics(revised) == original
    pitched, _ = apply_patch_ops(revised, [{"op": "set_pitch", "note_id": "n1", "pname": "d", "oct": 4}])
    assert _lyrics(pitched) == original
    verse.find(f"{MEI}syl").text += " "
    assert _lyrics(revised) != original


def test_verovio_hyphen_rect_is_not_rest_ink():
    root = score(measure(
        note("n1", "Be", "i", "d") + note("n2", "atus", "t"),
        '<rest xml:id="r1" dur="1"/>',
    ), staves=2)
    mei_bytes = serialize_mei_with_pis(root).encode()
    import verovio

    toolkit = verovio.toolkit()
    toolkit.setOptions(VIEWER_VEROVIO_OPTIONS)
    assert toolkit.loadData(mei_bytes.decode())
    svg = ET.fromstring(toolkit.renderToSVG(1))
    rects = svg.findall(f".//{SVG}g[@class='syl']/{SVG}rect")
    assert rects, "the regression fixture must exercise the Verovio hyphen rectangle"
    bounds = set()
    for rect in rects:
        x, y, w, h = (float(rect.get(attr)) for attr in ("x", "y", "width", "height"))
        bounds.add((x, y, x + w, y + h))
    result = _render_and_extract(mei_bytes)["m1"]
    assert "r1" in result.rests
    assert bounds.isdisjoint(ink.bbox for ink in result.ink)


def checks(report, *, warnings=False):
    findings = report["warnings" if warnings else "blocking_errors"]
    for f in findings:
        assert f["stage"] == "lyric_lint" and f["severity"] == ("warning" if warnings else "error")
        assert {"check", "measure_id", "measure_n", "staff_n", "layer_n", "xml_id", "message"} <= f.keys()
    return {f["check"] for f in findings}


def test_skip_and_require_lyrics():
    root = score(measure(note("n1")))
    assert lint_lyrics_root(root) == {
        "status": "skipped", "total_syls": 0, "blocking_errors": [], "warnings": [],
        "per_staff_counts": {}, "boundaries": {}, "reconstructed_text": {},
    }
    assert checks(lint_lyrics_root(root, require_lyrics=True, page_mode=True)) == {"lyrics_missing"}
    # A <syl> outside musical notes (e.g. in <meiHead>) must not mask untexted music.
    head = root.find(f"{MEI}meiHead")
    ET.SubElement(ET.SubElement(head, f"{MEI}seg"), f"{MEI}syl").text = "header"
    assert lint_lyrics_root(root)["status"] == "skipped"
    assert checks(lint_lyrics_root(root, require_lyrics=True, page_mode=False)) == {"lyrics_missing"}


@pytest.mark.parametrize(("text", "pos", "con", "expected"), [
    ("", "s", None, "lyric_empty_or_whitespace"),
    (" ", "s", None, "lyric_empty_or_whitespace"),
    (" This", "s", None, "lyric_empty_or_whitespace"),
    ("There ", "s", None, "lyric_empty_or_whitespace"),
    ("Ab&#xD;ba", "s", None, "lyric_empty_or_whitespace"),
    ("A\nb", "s", None, "lyric_empty_or_whitespace"),
    ("A\tb", "s", None, "lyric_empty_or_whitespace"),
    ("a-b", "s", None, "lyric_embedded_hyphen"),
    ("Ab", None, None, "lyric_wordpos_invalid"),
    ("Ab", "X", None, "lyric_wordpos_invalid"),
    ("Ab", "i", None, "lyric_wordpos_con_mismatch"),
    ("Ab", "m", "u", "lyric_wordpos_con_mismatch"),
    ("Ab", "t", "d", "lyric_wordpos_con_mismatch"),
])
def test_local_lyric_rules(text, pos, con, expected):
    root = score(measure(note("n1", text, pos, con)))
    assert checks(lint_lyrics_root(root, page_mode=True)) == {expected}


@pytest.mark.parametrize("whitespace", ["\n", "\t", "&#xD;"])
def test_control_whitespace_does_not_also_warn_about_internal_space(whitespace):
    result = lint_lyrics_root(score(measure(note("n1", f"A{whitespace}b1"))), page_mode=True)
    assert checks(result) == {"lyric_empty_or_whitespace"}
    assert not checks(result, warnings=True)


def test_cross_page_endpoints_accept_wrappers_partial_records_and_padded_pages():
    assert cross_page_endpoints({}, 28) == set()
    with pytest.raises(ValueError, match="must contain 'ties'"):
        cross_page_endpoints({"records": []}, 28)
    ties = {"ties": [
        {"from_page": "00027", "to_page": "00028", "startid": "#a", "endid": "#b"},
        {"to_page": 28, "endid": "#c"},
        {"from_page": 27, "startid": " #d ", "endid": "#unscoped"},
        {"to_page": "29", "endid": "#elsewhere"},
    ]}
    assert cross_page_endpoints(ties, 28) == {"b", "c"}
    assert cross_page_endpoints(ties, "00027", incoming=False) == {"a", "d"}
    assert cross_page_endpoints(ties) == {"b", "c", "unscoped", "elsewhere"}


def test_tied_continuations_include_chord_members_and_extra_endids():
    root = score(measure(
        '<beam><tuplet num="3" numbase="2">'
        + note("a", "Ut")
        + f'<chord xml:id="ch" dur="2">{note("n1", "Ne")}{note("n2", "Quid")}</chord>'
        + note("n3", "Fiat") + '</tuplet></beam>',
        controls='<tie startid="#a" endid="#ch"/>',
    ))
    result = lint_lyrics_root(root, page_mode=True, extra_tie_endids=["#n3"])
    assert checks(result) == {"lyric_on_tied_continuation"}
    assert [f["xml_id"] for f in result["blocking_errors"]] == ["n1", "n2", "n3"]


def test_boundaries_sequence_and_reconstruction_across_pages(tmp_path):
    a = write_mei(tmp_path / "bsb00023111_00027_stage3.mei", score(
        measure(note("na", "ta", "t") + note("nb", "Be", "i", "d"), mid="a"),
    ))
    b = write_mei(tmp_path / "bsb00023111_00028_stage3.mei", score(
        measure(note("nc", "a", "m", "d") + note("nd", "tus,", "t") + note("ne", "vir", "s"), mid="b"),
        page=28,
    ))
    page = lint_lyrics_mei(a, page_mode=True, staff_roles={"1": "cantus"})
    assert not checks(page)
    assert page["boundaries"]["s1_l1_v1"] == {"leading_open": True, "trailing_open": True}
    assert page["reconstructed_text"]["s1_l1_v1"] == {
        "staff": "1", "layer": "1", "verse": "1", "role": "cantus", "syl_count": 2,
        "text": "…ta Be…", "words": ["…ta", "Be…"], "leading_open": True, "trailing_open": True,
    }
    assert checks(lint_lyrics_mei(a)) == {"lyric_boundary_open_start", "lyric_boundary_open_end"}
    stitched = lint_stitched_work_lyrics([a, b])
    assert checks(stitched) == {"lyric_boundary_open_start"}
    assert stitched["reconstructed_text"]["s1_l1_v1"]["text"] == "…ta Beatus, vir"

    write_mei(b, score(measure(note("nc", "Deus"), mid="b"), page=28))
    stitched = lint_stitched_work_lyrics([a, b], cross_page_ties=[{"to_page": 28, "endid": "#nc"}])
    assert checks(stitched) == {"lyric_wordpos_sequence", "lyric_boundary_open_start", "lyric_on_tied_continuation"}
    bad = next(f for f in stitched["blocking_errors"] if f["check"] == "lyric_wordpos_sequence")
    assert bad["unit_id"] == "bsb00023111_00028" and bad["previous"]["unit_id"] == "bsb00023111_00027"
    assert bad["system"] == bad["previous"]["system"] == 1
    assert extract_voice_texts(ET.parse(b).getroot())["s1_l1_v1"]["text"] == "Deus"


def test_untexted_staff_and_advisory_checks():
    root = score(measure(
        note("n1") + note("n2", "B e2:", "i", "d") + '<rest xml:id="r" dur="2"/>'
        + note("n3") + note("n4", "atus,", "t", "u") + '<mRest xml:id="mr"/>' + note("n5"),
        note("n6"), note("n7"),
        controls='<tie startid="#n1" endid="#n7"/>',
    ), staves=3)
    work = lint_lyrics_root(root)
    assert checks(work) == {"lyric_untexted_active_staff"}
    assert work["per_staff_counts"].get("1") == 2
    assert [f["staff_n"] for f in work["blocking_errors"]] == ["2"]
    assert checks(work, warnings=True) == {
        "lyric_internal_space_or_digit", "lyric_open_hyphen_across_rest",
        "lyric_con_underscore", "lyric_zarlino_rule7_entry",
    }
    page = lint_lyrics_root(root, page_mode=True)
    assert not checks(page)
    assert checks(lint_lyrics_root(root, page_mode=True, require_lyrics=True)) == checks(work)
    entry_ids = lambda r: [f["xml_id"] for f in r["warnings"] if f["check"] == "lyric_zarlino_rule7_entry"]
    assert entry_ids(work) == ["n1", "n3", "n5"]
    assert entry_ids(page) == ["n3", "n5"]


def test_hapax_advisory_and_streams_are_layer_and_verse_specific():
    root = score(measure(
        note("a", "Dominos.") + note("b", "Magnu") + note("c", "In") + note("f", "…Dominos"),
        note("x", "Dominus,") + note("y", "Magnum,") + note("z", "Magnum") + note("w", "magnum!"),
        note("u", "Dominus"),
    ), staves=3)
    work = lint_lyrics_root(root)
    warnings = [f for f in work["warnings"] if f["check"] == "lyric_cross_voice_hapax_typo"]
    assert {f["xml_id"] for f in warnings} == {"a", "b"}
    assert not checks(lint_lyrics_root(root, page_mode=True), warnings=True)
    staff = root.find(f".//{MEI}staff")
    layer = ET.SubElement(staff, f"{MEI}layer", {"n": "2"})
    layer.append(ET.fromstring(note("new", "Extra").replace("<note ", f'<note xmlns="{MEI[1:-1]}" ', 1)))
    layer[0][0].set("n", "2")
    assert extract_voice_texts(root)["s1_l2_v2"]["words"] == ["Extra"]


def run_cli(*arguments, script=CLI, status=0):
    proc = subprocess.run([sys.executable, "-P", str(script), *map(str, arguments)],
                          cwd=ROOT, capture_output=True, text=True)
    assert proc.returncode == status and proc.stdout.strip(), (proc.stdout, proc.stderr)
    return json.loads(proc.stdout)


@pytest.fixture
def pass2_work(tmp_path):
    run = tmp_path / "validation/runs" / KEY
    stage0, stage2, stage3 = (run / stage for stage in ("stage0", "stage2", "stage3"))
    records = []
    for page, anchors in ((27, ("n1", "n2")), (28, ("n3", "n4"))):
        unit = f"bsb00023111_{page:05d}"
        mid = f"m{page}"
        src = write_mei(stage2 / f"{unit}_stage2.mei", score(
            measure("".join(note(nid) for nid in anchors), mid=mid,
                    facs=f'facs="#zone{page}"', right='right="end"' if page == 28 else ""),
            page=page,
        ))
        apply_and_record_ledger_ops(
            src, [{"op": "set_pitch", "note_id": "n1", "pname": "d", "oct": 4}] if page == 27 else [],
            mei_out=stage3 / f"{unit}_stage3.mei", ledger_path=stage3 / "editorial_ledger.jsonl",
            stage="stage3b", unit_id=unit, work_key=KEY, target_scope="page", classification="accepted",
            author="fixture", strip_ppq=False, regen_accid_ges=False,
        )
        crop_dir = stage0 / "crops" / "facs" / unit
        crop_dir.mkdir(parents=True)
        measure_png, system_png = (crop_dir / f"{name}.png" for name in ("measure", "system"))
        for path in (measure_png, system_png):
            Image.new("RGB", (20, 20), "white").save(path)
        # A ruled measure map coexists with the separate unruled facsimile inputs.
        records.append({
            "bsb_stem": unit, "bsb_image_number": page, "printed_page": page - 20,
            "stage0_mei": "unused.mei",
            "facs_crops": {
                "systems": [{"system": 1, "png": str(system_png),
                             "measures": [{"measure_id": mid, "png": str(measure_png)}]}],
                "measure_pngs": {mid: str(stage0 / "crops" / "facs_ruler" / unit / "measure.png")},
                "unruled_measure_pngs": {mid: str(measure_png)},
            },
        })
    write_json(stage0 / "stage0_manifest.json", {"pages": records})
    ties = [{"from_page": 27, "to_page": 28, "startid": "n2", "endid": "#n3", "staff": "1"}]
    write_json(stage3 / "cross_page_ties.json", ties)
    return stage0, stage2, stage3, ties, [rec["bsb_stem"] for rec in records]


def _bundle_notes(bundle):
    return [note for measure in bundle["measures"] for staff in measure["staves"]
            for layer in staff["layers"] for note in layer["notes"]]


def test_bundles_expand_timed_containers_and_use_unruled_crops(tmp_path):
    root = score(measure(
        '<beam><rest dur="4"/><tuplet num="3" numbase="2">'
        + note("a", "Ut", dur="4")
        + f'<chord xml:id="ch" dots="1" dur="4">{note("b")}{note("c")}</chord>'
        + '</tuplet></beam>' + note("d", dur="4"),
        controls='<tie startid="#a" endid="#ch"/>',
    ))
    path = write_mei(tmp_path / "stage3.mei", root)
    rec = {
        "bsb_stem": "bsb00023111_00027", "bsb_image_number": 27,
        "facs_crops": {
            "systems": [{"system": 1, "png": "crops/facs/unit/s.png", "measures": [
                {"measure_id": "m1", "png": "crops/facs_ruler/unit/m.png"},
            ]}],
            "measure_pngs": {"m1": "crops/facs/unit/m.png"},
        },
    }
    vrv = {"systems": [{"system": 1, "png": "stage3/s.png", "measure_ids": ["m1"]}]}
    bundle, = build_pass2_system_bundles(
        path, stage0_page_rec=rec, verovio_crops=vrv,
        cross_page_ties=[{"from_page": 27, "to_page": 28, "startid": "#d", "endid": "later"}],
    )
    notes = _bundle_notes(bundle)
    assert [(n["note_id"], n["onset"]) for n in notes] == [("a", "1"), ("b", "5/3"), ("c", "5/3"), ("d", "8/3")]
    assert notes[0]["after_rest"] and notes[0]["tie_out"]
    assert notes[1]["tie_in"] and notes[2]["tie_in"] and notes[3]["tie_out"]
    assert notes[0]["existing_syl"][0]["text"] == "Ut"
    assert bundle["verovio_system_png"] == "stage3/s.png"
    assert bundle["measures"][0]["facs_measure_png"] == "crops/facs/unit/m.png"
    assert bundle["facs_system_png"] == "crops/facs/unit/s.png"


def system_result(number, mid, nid, text, pos, *, con=None):
    return {
        "system": number, "measures": [{
            "measure_id": mid, "measure_n": "1", "doubts": [],
            "syllables": [{"note_id": nid, "text": text, "wordpos": pos, "con": con,
                           "verse_n": "1", "fontstyle": "normal"}],
        }],
        "leading_open_staves": ["1"] if pos in {"m", "t"} else [],
        "trailing_open_staves": ["1"] if pos in {"i", "m"} else [], "system_notes": "",
    }


def test_flatten_lyrics_defaults_and_formats():
    system = system_result(1, "m", "#n", "Deus,", "s", con="s")
    syl = system["measures"][0]["syllables"][0]
    del syl["verse_n"]
    assert flatten_system_lyrics_to_ops(system) == [set_syl("n", "Deus,", con=None, verse_n="1")]
    syl.update(wordpos="i", con="d", fontstyle="italic")
    assert flatten_system_lyrics_to_ops(system) == [set_syl("n", "Deus,", "i", con="d", fontstyle="italic", verse_n="1")]
    system["measures"][0]["syllables"].append(dict(syl))
    with pytest.raises(ValueError, match="Duplicate syllable"):
        flatten_system_lyrics_to_ops(system)


def test_cli_page_gate_replay_assembly_and_work_gate(tmp_path, pass2_work):
    stage0, stage2, stage3, ties, units = pass2_work
    out = tmp_path / "pass2"
    source1 = stage3 / f"{units[0]}_stage3.mei"
    base_bytes = source1.read_bytes()
    run_cli("prepare", "--stage0-dir", stage0, "--stage3-dir", stage3, "--out-dir", out, "--pages", 28, 27)
    manifest = json.loads((out / "pass2_manifest.json").read_bytes())
    assert [r["unit_id"] for r in manifest["units"]] == units
    b1, b2 = [json.loads(Path(rec["bundles"]).read_bytes())[0] for rec in manifest["units"]]
    assert _bundle_notes(b1)[0]["pitch"] == "d4"
    assert _bundle_notes(b1)[1]["tie_out"]
    assert _bundle_notes(b2)[0]["tie_in"]
    assert Path(b1["verovio_system_png"]).is_file()

    ops1, ops2 = out / "ops1.json", out / "ops2.json"
    write_json(ops1, {"systems": [system_result(1, "m27", "n1", "Be", "i", con="d")]})
    write_json(ops2, [set_syl("n3", "atus", "t")])
    common = ("--out-dir", out, "--work-key", KEY, "--schematron-cache", out / ".schematron_cache")
    checked = run_cli("apply-unit", "--unit", units[0], "--ops", ops1, *common)
    assert checked["ledger_entry_id"] is None
    assert source1.read_bytes() == base_bytes
    assert (out / "renders_with_lyrics" / units[0] / "verovio_with_lyrics_sys01.png").is_file()
    blocked = run_cli("apply-unit", "--unit", units[1], "--ops", ops2, *common, "--commit-ledger", status=1)
    assert blocked["ledger_entry_id"] is None
    blocked_report = json.loads(Path(blocked["report"]).read_bytes())["gate"]
    assert "lyric_on_tied_continuation" in {f["check"] for f in blocked_report["per_measure_findings"]["m28"]}
    bad_work = run_cli("stitch-check", "--out-dir", out, status=1)
    assert [units[1], 1] in bad_work["failing_systems"]

    write_json(ops2, [set_syl("n4", "atus.", "t", fontstyle="italic")])
    for unit, ops in zip(units, (ops1, ops2)):
        committed = run_cli("apply-unit", "--unit", unit, "--ops", ops, *common, "--commit-ledger")
        assert committed["ledger_entry_id"]
    result = run_cli("stitch-check", "--out-dir", out, "--stage3")
    assert result["reconstructed_text"]["s1_l1_v1"] == "Beatus."
    ledger = stage3 / "editorial_ledger.jsonl"
    entries = verify_ledger_chain(ledger)
    assert [e["stage"] for e in entries] == ["stage3b", "stage3b", "pass2_lyrics", "pass2_lyrics"]
    assert all(not e["validation_result"]["patch_options"]["regen_accid_ges"] for e in entries[-2:])
    for unit in units:
        replay = replay_unit_from_stage2(
            stage2 / f"{unit}_stage2.mei", stage3 / f"{unit}_stage3.mei", ledger_path=ledger,
            work_key=KEY, expected_ledger_head=entries[-1]["entry_sha256"],
        )
        assert replay["exact_stage3_bytes"] and replay["tier1_entries"] == 2

    work = tmp_path / "assembled.mei"
    assemble_work(
        work_key=KEY, title="Pass 2 fixture", catalogue="DdT II No. 1", stage3_dir=stage3, out_path=work,
        pages=[27, 28], root=ROOT, cross_page_ties=ties, assembly_date="2026-01-01",
    )
    gate = run_deterministic_gate(work, page_mode=False, require_lyrics=True, schematron_cache_dir=tmp_path / "sch")
    assert gate["passed"], gate["blocking_errors"]
    assert gate["stages"]["lyric_lint"]["reconstructed_text"]["s1_l1_v1"]["text"] == "Beatus."
    assert gate["stages"]["lyric_lint"]["total_syls"] == 2


def test_gate_cli_filters_cross_page_endids_and_attributes_findings(pass2_work, tmp_path):
    _, _, stage3, _, units = pass2_work
    path = stage3 / f"{units[1]}_stage3.mei"
    root, _ = apply_patch_ops(ET.parse(path).getroot(), [set_syl("n3", "erat")])
    file = write_mei(tmp_path / "page.mei", root)
    gate_script = ROOT / "scripts/gate_check.py"
    ties = stage3 / "cross_page_ties.json"
    report = tmp_path / "gate.json"
    run_cli(file, "--require-lyrics", "--cross-page-ties", ties, "--measure-id", "m28",
            "--json-out", report, script=gate_script, status=1)
    gate = json.loads(report.read_bytes())
    assert "lyric_on_tied_continuation" in {f["check"] for f in gate["system_filter"]["blocking_errors"]}
    page27 = run_cli(file, "--require-lyrics", "--cross-page-ties", ties, "--page", 27, script=gate_script)
    assert page27["stages"]["lyric_lint"]["error_count"] == 0
    work = run_cli(file, "--work-mode", "--require-lyrics", "--cross-page-ties", ties, script=gate_script, status=1)
    assert work["stages"]["lyric_lint"]["error_count"] == 1


@pytest.mark.parametrize("filename", ["page.mei", "bsb00023111_00028_stage3.mei"])
def test_gate_cli_reports_malformed_xml_with_cross_page_ties(tmp_path, filename):
    mei = tmp_path / filename
    mei.write_text("<mei><music></mei>")
    ties, report = tmp_path / "ties.json", tmp_path / "gate.json"
    write_json(ties, [{"to_page": 28, "endid": "#n3"}])
    run_cli(mei, "--cross-page-ties", ties, "--json-out", report, script=ROOT / "scripts/gate_check.py", status=1)
    assert json.loads(report.read_bytes())["blocking_errors"][0]["check"] == "xml_well_formed"


def test_legacy_band1_gate_keeps_lyric_blockers_and_warnings(tmp_path):
    root = score(measure(
        note("n1", "bad-syl", None) + note("n2", "De 1", None),
        note("n3", dur="1"),
        controls='<tie xml:id="t1" startid="#n1" endid="#n2"/>',
        facs='facs="#zone27"', right='right="end"',
    ), staves=2)
    path = write_mei(tmp_path / "band1.mei", root)
    path.write_text(path.read_text().replace("bsb00023111", "bsb00023110"))
    gated = run_deterministic_gate(path, page_mode=False, schematron_cache_dir=tmp_path / "schematron")
    assert not gated["passed"]
    assert gated["stages"]["lyric_lint"]["status"] == "failed"
    assert {
        f["check"] for f in gated["blocking_errors"] if f["stage"] == "lyric_lint"
    } == {"lyric_embedded_hyphen", "lyric_on_tied_continuation"}
    assert "lyric_internal_space_or_digit" in {f["check"] for f in gated["warnings"]}


def test_apply_unit_rejects_live_edit_between_gate_and_ledger(pass2_work, tmp_path, monkeypatch, capsys):
    stage0, _, stage3, _, units = pass2_work
    out = tmp_path / "pass2"
    run_cli("prepare", "--stage0-dir", stage0, "--stage3-dir", stage3, "--out-dir", out, "--units", units[0])
    ops = out / "ops.json"
    write_json(ops, [set_syl("n1", "Et")])
    mei = stage3 / f"{units[0]}_stage3.mei"
    ledger = stage3 / "editorial_ledger.jsonl"
    ledger_before, mei_before = ledger.read_bytes(), mei.read_bytes()

    def replace_before_lock(mei_in, *args, **kwargs):
        assert mei_in == mei and kwargs["mei_out"] == mei
        assert kwargs["expected_input_sha256"] == sha256_file(mei)
        mei.write_bytes(mei_before + b"\n")
        return apply_and_record_ledger_ops(mei_in, *args, **kwargs)

    monkeypatch.setattr(pass2_cli, "apply_and_record_ledger_ops", replace_before_lock)
    assert pass2_cli.main(list(map(str, (
        "apply-unit", "--unit", units[0], "--ops", ops, "--out-dir", out, "--schematron-cache",
        out / ".schematron_cache", "--work-key", KEY, "--commit-ledger",
    )))) == 2
    assert "differs from the gated input" in capsys.readouterr().err
    assert mei.read_bytes() == mei_before + b"\n"
    assert ledger.read_bytes() == ledger_before


@pytest.mark.parametrize("payload", [{}, 17, [1], [None], {"ops": ["bad"]}, {"systems": [False]}])
def test_apply_unit_rejects_invalid_ops_payload(payload):
    with pytest.raises(ValueError):
        pass2_cli._load_ops(payload, [])


def test_rebase_crop_uses_last_crops_component(tmp_path):
    path = pass2_cli._rebase_crop("/old/crops/run/stage0/crops/facs/page/bar.png", tmp_path)
    assert Path(path) == tmp_path / "crops/facs/page/bar.png"


def receipt_payloads(directory):
    artifacts = {}
    for role, name in (("manifest", "pass2_manifest"), ("stitched_report", "stitched_lyric_report"),
                       ("telemetry", "pass2_telemetry")):
        path = directory / f"{name}.json"
        write_json(path, {})
        artifacts[role] = path
    return artifacts


def test_pass2_receipt_provenance_remains_optional(tmp_path):
    work = score_repo(tmp_path)
    run = tmp_path / "validation/runs" / KEY
    receipt = run / "pass2/pass2_lyrics_receipt.json"
    artifacts = receipt_payloads(receipt.parent)
    absent = export_work_provenance(work, root=tmp_path)
    assert {"kind": "invalid_pass2_receipt"} not in absent["legacy_gaps"]
    write_receipt(receipt, build_pass2_receipt(
        work_key=KEY, artifacts=artifacts, root=tmp_path, workflow_version="1",
    ))
    assert verify_pass2_receipt(receipt, root=tmp_path)["stage"] == "pass2_lyrics"
    attached = export_work_provenance(work, root=tmp_path)
    assert attached["artifacts"]["pass2_lyrics_receipt"]["path"].endswith(receipt.name)
    write_json(artifacts["stitched_report"], {"status": "failed"})
    with pytest.raises(ReceiptVerificationError, match="Artifact hash mismatch"):
        verify_pass2_receipt(receipt, root=tmp_path)
    invalid = export_work_provenance(work, root=tmp_path)
    assert {"kind": "invalid_pass2_receipt"} in invalid["legacy_gaps"]


@pytest.mark.parametrize("status", ["failed", "incomplete"])
def test_pass2_receipt_rejects_unfinished_status(tmp_path, status):
    work = score_repo(tmp_path)
    path = tmp_path / "validation/runs" / KEY / "pass2/pass2_lyrics_receipt.json"
    write_receipt(path, build_pass2_receipt(
        work_key=KEY, artifacts=receipt_payloads(path.parent), root=tmp_path, status=status,
    ))
    with pytest.raises(ReceiptVerificationError, match="not completed"):
        verify_pass2_receipt(path, root=tmp_path)
    assert verify_pass2_receipt(path, root=tmp_path, require_completed=False)["status"] == status
    assert {"kind": "invalid_pass2_receipt"} in export_work_provenance(work, root=tmp_path)["legacy_gaps"]


@pytest.mark.parametrize("missing", ["manifest", "stitched_report", "telemetry", "all"])
def test_pass2_receipt_requires_payloads(tmp_path, missing):
    work = score_repo(tmp_path)
    path = tmp_path / "validation/runs" / KEY / "pass2/pass2_lyrics_receipt.json"
    artifacts = receipt_payloads(path.parent)
    if missing == "all":
        artifacts.clear()
    else:
        del artifacts[missing]
    write_receipt(path, build_pass2_receipt(work_key=KEY, artifacts=artifacts, root=tmp_path))
    with pytest.raises(ReceiptVerificationError, match="Missing Pass 2 payloads"):
        verify_pass2_receipt(path, root=tmp_path)
    assert {"kind": "invalid_pass2_receipt"} in export_work_provenance(work, root=tmp_path)["legacy_gaps"]


def workflow_settings(stage0, stage3, **options):
    return {
        "work_key": KEY, "stage0_dir": str(stage0), "stage3_dir": str(stage3),
        "out_dir": str(stage3.parent / "pass2"), "max_parallel_pages": 1, **options,
    }


def workflow_env(settings, *, workspace=ROOT, **runtime):
    async def parallel(items, worker):
        return await asyncio.gather(*(worker(item) for item in items))

    return dict(WORKSPACES=[str(workspace)], args=settings, parallel=parallel, log=lambda _: None, **runtime)


def workflow_code(*, definitions_only=False):
    source = ROOT / "scripts/workflows/pass2_work_lyrics.py"
    tree = ast.parse(source.read_text(), filename=str(source))
    if definitions_only:
        tree.body.pop()
    return compile(tree, str(source), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)


def _parse_workflow_system(prompt, heading):
    lines = prompt.split(f"\n{heading}\n", 1)[1].splitlines()
    system = json.loads(lines[0].removeprefix("System "))
    rows = (line.split("\t") for line in lines[1:] if line.count("\t") == 6 and not line.startswith("note_id"))
    by_note = {row[0]: json.loads(row[-1]) for row in rows}
    return system, by_note


@pytest.mark.parametrize("commit", [True, False])
def test_workflow_retries_audits_and_resumes(tmp_path, pass2_work, capsys, commit):
    stage0, _, stage3, _, units = pass2_work
    work = score_repo(tmp_path)
    (tmp_path / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
    settings = workflow_settings(stage0, stage3, commit_ledger=commit, cross_page_ties="")
    original = {unit: sha256_file(stage3 / f"{unit}_stage3.mei") for unit in units}
    instructions, turns, phases = [], [], []

    def agent(initial_prompt, *, role, schema, model):
        instructions.append(initial_prompt)

        async def respond(prompt):
            assert initial_prompt not in prompt
            turns.append(prompt)
            respond.usage = {"input_tokens": 15, "output_tokens": 4}
            if schema == PASS2_AUDIT_SCHEMA:
                bundle, by_note = _parse_workflow_system(prompt, "Systems")
                unit = bundle["unit_id"]
                active, idle = ("n1", "n2") if unit == units[0] else ("n4", "n3")
                assert by_note[idle] == []
                assert by_note[active] == [
                    {"text": "Be", "wordpos": "i", "con": "d", "verse_n": "1", "fontstyle": "italic"}
                    if unit == units[0] else
                    {"text": "atus,", "wordpos": "t", "con": None, "verse_n": "1", "fontstyle": None}
                ]
                ops = [set_syl("n4", "atus.", "t")] if unit == units[1] else []
                return {"unit_id": unit, "systems_audited": [1], "verified_clean": not ops,
                        "findings": [{"note_id": " #n4 "}] if ops else [], "ops": ops, "summary": ""}
            bundle, _ = _parse_workflow_system(prompt, "System bundle")
            if bundle["unit_id"] == units[0]:
                result = system_result(1, "m27", "n1", "Be", "i", con="d")
                result["measures"][0]["syllables"][0]["fontstyle"] = "italic"
                if commit:
                    result["measures"][0]["doubts"] = ["Confirm the italic style."]
                return result
            return system_result(1, "m28", "n4", "atus,", "t" if prompt.startswith("Round 2.") else "s")

        respond.usage = {"input_tokens": 10, "output_tokens": 2}
        return respond

    code = workflow_code()
    for _ in range(2):
        env = workflow_env(settings, workspace=tmp_path, agent=agent, phase=phases.append,
                           tokens_used=lambda handle: handle.usage,
                           CONVERSATION_ID="parent", STEP_INDEX=12)
        asyncio.run(eval(code, env))
    status = "completed_with_review" if commit else "verified"
    out = Path(settings["out_dir"])
    receipt_path = out / "pass2_lyrics_receipt.json"
    outputs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert outputs[0]["status"] == status
    assert outputs[1] == {"status": status, "resumed": True, "receipt": str(receipt_path)}
    assert len(instructions) == len(turns) == 6
    assert all("System bundle" not in text and "Voice texts" not in text for text in instructions)
    assert phases == ["Pass 2 preparation", "Pass 2 transcription round 1", "Pass 2 transcription round 2",
                      "Pass 2 independent audit"]
    assert list(out.rglob(".schematron_cache")) == [out / ".schematron_cache"]
    ledger_path = stage3 / "editorial_ledger.jsonl"
    ledger = verify_ledger_chain(ledger_path)
    receipt = verify_pass2_receipt(receipt_path, root=tmp_path)
    assert receipt["stage3_input_sha256"] == original
    assert receipt["stage3_output_sha256"] == {unit: sha256_file(stage3 / f"{unit}_stage3.mei") for unit in units}
    assert all((tmp_path / ref["path"]).is_relative_to(out) for ref in receipt["artifacts"].values())
    for call in json.loads((out / "pass2_telemetry.json").read_bytes())["calls"]:
        assert (call["parent_conversation_id"], call["parent_step_index"]) == ("parent", 12)
        assert call["tokens"]["total_tokens"] == 7
        counts = {"facs_system": 1, "verovio_system": 1}
        if call["stage"] == "pass2_lyrics":
            counts["facs_measure"] = 1
        assert call["image_breakdown"] == counts

    if commit:
        assert [e["stage"] for e in ledger[2:]] == ["pass2_lyrics", "pass2_lyrics", "pass2_audit"]
        assert receipt["ledger_head_sha256"] == ledger[-1]["entry_sha256"]
        mei = stage3 / f"{units[1]}_stage3.mei"
        apply_and_record_ledger_ops(
            mei, [set_syl("n4", "atus!", "t")], ledger_path=ledger_path, work_key=KEY, unit_id=units[1],
            target_scope="page", stage="human_review", classification="accepted", author="reviewer",
            strip_ppq=False, regen_accid_ges=False,
        )
        assert sha256_file(mei) != receipt["stage3_output_sha256"][units[1]]
        assert verify_pass2_receipt(receipt_path, root=tmp_path) == receipt
        provenance = export_work_provenance(work, root=tmp_path)
        assert {"kind": "invalid_pass2_receipt"} not in provenance["legacy_gaps"]
        assert "pass2_lyrics_receipt" in provenance["artifacts"]
    else:
        assert len(ledger) == 2 and receipt["stage3_output_sha256"] == original
        check = run_cli("stitch-check", "--out-dir", out)
        assert check["reconstructed_text"]["s1_l1_v1"] == "Beatus."


@pytest.mark.parametrize("commit_partial", [None, True, "false"])
def test_workflow_does_not_commit_partial_work_without_opt_in(pass2_work, capsys, commit_partial):
    stage0, _, stage3, _, units = pass2_work
    settings = workflow_settings(stage0, stage3, max_rounds=1, skip_audit=True)
    if commit_partial is not None:
        settings["commit_partial"] = commit_partial
    pages = [stage3 / f"{unit}_stage3.mei" for unit in units]
    original = [page.read_bytes() for page in pages]
    ledger = stage3 / "editorial_ledger.jsonl"
    original_ledger = ledger.read_bytes()

    def agent(_, **_options):
        async def respond(prompt):
            bundle, _ = _parse_workflow_system(prompt, "System bundle")
            if bundle["unit_id"] == units[0]:
                return system_result(1, "m27", "n1", "Beatus", "s")
            return system_result(1, "m28", "n3", "vir", "s")  # A tied continuation.
        return respond

    asyncio.run(eval(workflow_code(), workflow_env(settings, agent=agent)))
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "incomplete" and result["failing_systems"] == [[units[1], 1]]
    if commit_partial is True:
        assert pages[0].read_bytes() != original[0]
        assert pages[1].read_bytes() == original[1]
        assert verify_ledger_chain(ledger)[-1]["unit_id"] == units[0]
    else:
        assert [page.read_bytes() for page in pages] == original
        assert ledger.read_bytes() == original_ledger


def test_workflow_propagates_budget_exhaustion(pass2_work):
    stage0, _, stage3, _, _ = pass2_work
    settings = workflow_settings(stage0, stage3, skip_audit=True)
    ledger = stage3 / "editorial_ledger.jsonl"
    original_ledger = ledger.read_bytes()

    class BudgetExceeded(Exception):
        pass

    def agent(_, **_options):
        async def respond(_):
            raise BudgetExceeded("spent")
        return respond

    env = workflow_env(settings, agent=agent, BudgetExceeded=BudgetExceeded)
    with pytest.raises(BudgetExceeded, match="spent"):
        asyncio.run(eval(workflow_code(), env))
    assert ledger.read_bytes() == original_ledger
    assert not (Path(settings["out_dir"]) / "pass2_lyrics_receipt.json").exists()


def test_workflow_one_shot_agent_fallback(pass2_work):
    stage0, _, stage3, _, _ = pass2_work
    sent = []

    async def agent(prompt, **_options):
        sent.append(prompt)
        return {"ok": True}

    env = workflow_env(workflow_settings(stage0, stage3), agent=agent)
    exec(workflow_code(definitions_only=True), env)
    value, error = asyncio.run(env["agent_call"](
        "unit", "1", "audit", "turn prompt", "standing instructions", {}, "test", "pass2_audit", [], lambda _: None,
    ))
    assert value == {"ok": True} and error is None
    assert sent == ["standing instructions\n\nturn prompt"]


def test_audit_warnings_are_unique_and_slice_scoped(pass2_work):
    stage0, _, stage3, _, _ = pass2_work
    env = workflow_env(workflow_settings(stage0, stage3))
    exec(workflow_code(definitions_only=True), env)
    finding = {
        "stage": "lyric_lint", "system": 2, "measure_id": "m2", "staff_n": "1", "layer_n": "1",
        "xml_id": "n2", "check": "lyric_zarlino_rule7_entry", "message": "Check the entry.",
    }
    earlier = dict(finding, system=1, measure_id="m1", xml_id="n1")
    other_check = dict(finding, check="lyric_open_hyphen_across_rest")
    report = {"gate": {"warnings": [finding, earlier, dict(finding, stage="musical_lint")]}}
    stitched = {"warnings": [dict(finding, unit_id="u1"), dict(other_check, unit_id="u1"),
                             dict(finding, unit_id="u2", xml_id="n3")]}
    selected = [{"system": 2, "measures": [{"measure_id": "m2"}]}]
    assert env["slice_warnings"]("u1", selected, report, stitched) == [finding, dict(other_check, unit_id="u1")]


def test_new_modules_are_pure_stdlib():
    script = (
        "import sys; sys.path.insert(0, 'scripts'); "
        "import ai_editorial_loop.op_registry, ai_editorial_loop.lyric_lint, "
        "ai_editorial_loop.pass2_lyrics_common, ai_editorial_loop.stage2_workflow_common, edition_pipeline.receipts; "
        "assert not {'lxml', 'verovio', 'camat', 'edition_pipeline.replay', 'edition_pipeline.finalize'} "
        "& set(sys.modules); print('STDLIB_OK')"
    )
    proc = subprocess.run(["python3", "-S", "-c", script], cwd=ROOT, capture_output=True, text=True)
    assert proc.returncode == 0 and proc.stdout.strip() == "STDLIB_OK", proc.stderr


def test_workflow_python_resolution_prefers_venv_and_falls_back(tmp_path, pass2_work):
    stage0, _, stage3, _, _ = pass2_work
    (tmp_path / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)

    def resolve_stage2_python(rel_path, workspace):
        tree = ast.parse((ROOT / rel_path).read_text(encoding="utf-8"), filename=rel_path)
        prefix = []
        for stmt in tree.body:
            if isinstance(stmt, ast.ImportFrom) and stmt.module != "pathlib":
                continue
            prefix.append(stmt)
            if isinstance(stmt, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "PYTHON" for t in stmt.targets):
                break
        ns = {"WORKSPACES": [str(workspace)]}
        exec(compile(ast.Module(body=prefix, type_ignores=[]), rel_path, "exec"), ns)
        return ns["PYTHON"]

    def check_all(expected):
        env = workflow_env(workflow_settings(stage0, stage3), workspace=tmp_path)
        exec(workflow_code(definitions_only=True), env)
        assert env["PYTHON"] == expected
        for rel in ("scripts/workflows/stage2_page_repair.py", "scripts/workflows/stage2_work_repair.py"):
            assert resolve_stage2_python(rel, tmp_path) == expected

    # Absent .venv -> falls back to sys.executable (GitHub Actions / system install).
    check_all(sys.executable)

    # Dangling .venv symlink -> falls back to sys.executable.
    (tmp_path / ".venv").symlink_to(tmp_path / "missing_venv", target_is_directory=True)
    check_all(sys.executable)
    (tmp_path / ".venv").unlink()

    # Executable .venv/bin/python -> preferred over system python3 (Antigravity run_workflow).
    fake_py = tmp_path / ".venv/bin/python"
    fake_py.parent.mkdir(parents=True)
    fake_py.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_py.chmod(0o755)
    check_all(str(fake_py))


def test_finalize_work_requires_lyrics_on_vocal_editions(tmp_path):
    import shutil
    from ai_editorial_loop import stage2_workflow_common as s2c
    from edition_pipeline.finalize import finalize_work
    from test_pipeline_optimizations import write_stage2_round

    repo = tmp_path / "vocal_repo"
    score_repo(repo)
    shutil.copy2(ROOT / "validation/profile.json", repo / "validation/profile.json")
    run_dir = repo / "validation/runs/no04_test"
    stage0_mei = write_mei(run_dir / "stage0/bsb00023111_00033_stage0.mei", score(
        measure(note("n1", dur="1") + note("n2", dur="1"), mid="m1", facs='facs="#zone33"', right='right="end"'),
        page=33,
    ))
    raw_bytes = stage0_mei.read_bytes()
    unit = "bsb00023111_00033"
    stage2, stage3 = run_dir / "stage2", run_dir / "stage3"
    round_out, summary = write_stage2_round(repo, stage2, unit, stage0_mei, raw_bytes)
    s2c.finalize_page_stage2(
        stage2, bsb_stem=unit, unit_stem=unit, page_num=33, stage0_mei=stage0_mei, model="test",
        root=repo, current_mei=round_out, history=[summary], last_summary=summary,
        active_systems=[], noop_stopped_systems=set(),
    )
    page_mei = stage3 / f"{unit}_stage3.mei"
    ledger = stage3 / "editorial_ledger.jsonl"
    apply_and_record_ledger_ops(
        stage2 / f"{unit}_stage2.mei", [], mei_out=page_mei, ledger_path=ledger,
        work_key="no04_test", unit_id=unit, target_scope="page", stage="stage3b",
        classification="accepted", author="fixture", strip_ppq=False, regen_accid_ges=False,
    )
    spec = {
        "work_key": "no04_test", "work_id": "no04_test", "label": "Motet IV",
        "title": "Test vocal work", "catalogue": "DdT II No. 4", "pages": [33],
        "stage3_dir": str(stage3), "staff_roles": {"1": "cantus"}, "assembly_date": "2026-12-29",
    }
    common = dict(
        root=repo, skip_site=True,
        update_review_status=False, update_provenance=False,
    )
    out_mei = repo / "02_hassler_cantiones_sacrae_final/no04_test_corr.mei"

    # Untexted vocal work is blocked by default.
    with pytest.raises(RuntimeError, match="lyrics_missing"):
        finalize_work(spec, skip_reports=True, **common)
    assert not out_mei.exists()

    # Explicit override works with default skip_reports=False by skipping shared report refresh.
    draft_dry = finalize_work(spec, dry_run=True, allow_missing_lyrics=True, **common)
    assert draft_dry["steps"]["refresh_reports"] == "skip (allow_missing_lyrics)"
    draft = finalize_work(spec, allow_missing_lyrics=True, **common)
    assert out_mei.is_file()
    assert draft["steps"]["refresh_reports"] == {"skipped": True, "reason": "allow_missing_lyrics"}
    assert draft["receipt"]["skipped_steps"] == ["refresh_reports"]
    assert draft["receipt"]["overrides"] == ["allow_missing_lyrics"]
    assert draft["receipt"]["status"] == "completed_with_review"

    # Recording intact Pass 2 lyrics in the ledger passes the default gate cleanly with verified status.
    apply_and_record_ledger_ops(
        page_mei, [set_syl("n1", "Be", "i", con="d"), set_syl("n2", "ati.", "t")],
        mei_out=page_mei, ledger_path=ledger, work_key="no04_test", unit_id=unit,
        target_scope="page", stage="pass2_lyrics", classification="accepted",
        author="fixture", strip_ppq=False, regen_accid_ges=False,
    )
    verified = finalize_work(spec, skip_reports=True, **common)
    assert verified["receipt"]["skipped_steps"] == []
    assert verified["receipt"]["overrides"] == []
    assert verified["receipt"]["status"] == "verified"
