"""Unit and Band 1 regression tests for classical CV notehead-position verification."""
from __future__ import annotations

import copy
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from ai_editorial_loop import notehead_geometry as ng
from ai_editorial_loop import patch_ops, review_3pane
from ai_editorial_loop import stage2_workflow_common as s2c
from ai_editorial_loop.dsl import MEI, XML_ID

# ---------------------------------------------------------------------------
# Synthetic scan & MEI builder (runs in CI without external BSB scans)
# ---------------------------------------------------------------------------

def _stamp_template(canvas_bw: np.ndarray, tpl: np.ndarray, cx: int, cy: int) -> None:
    th, tw = tpl.shape
    hh, hw = th // 2, tw // 2
    H, W = canvas_bw.shape
    y0, y1 = max(0, cy - hh), min(H, cy + hh + 1)
    x0, x1 = max(0, cx - hw), min(W, cx + hw + 1)
    ty0, tx0 = y0 - (cy - hh), x0 - (cx - hw)
    patch = tpl[ty0:ty0 + (y1 - y0), tx0:tx0 + (x1 - x0)] > 0.45
    canvas_bw[y0:y1, x0:x1] |= patch


def _stamp_breve(canvas_bw: np.ndarray, cx: int, cy: int, staff_space: float = 18.4) -> None:
    """Stamp a classic 1892 hollow breve (two thick horizontal bars >= 32 px + double vertical sides)."""
    H, W = canvas_bw.shape
    half_w = 18  # 37 px wide
    half_h = int(round(0.45 * staff_space))
    # Top and bottom thick horizontal rims (6 px thick)
    for dy in range(-half_h - 3, -half_h + 3):
        if 0 <= cy + dy < H:
            canvas_bw[cy + dy, max(0, cx - half_w):min(W, cx + half_w + 1)] = True
    for dy in range(half_h - 2, half_h + 4):
        if 0 <= cy + dy < H:
            canvas_bw[cy + dy, max(0, cx - half_w):min(W, cx + half_w + 1)] = True
    # Left & right vertical bars
    for dx in (-half_w, -half_w + 1, half_w - 1, half_w):
        if 0 <= cx + dx < W:
            canvas_bw[max(0, cy - half_h - 5):min(H, cy + half_h + 6), cx + dx] = True


def _make_synthetic_page(
    tmp_path: Path,
    *,
    tilt_px: float = 4.0,
) -> tuple[Path, list[list[dict]], Path, ng.NoteheadTemplates]:
    """Create a synthetic 2-staff, 2-bar scan (with slight warp) and matching MEI."""
    tpl = ng.get_default_templates()
    d = tpl.staff_space_px
    W, H = 960, 620
    bw = np.zeros((H, W), dtype=bool)

    s1_y0_left = 180.0
    s2_y0_left = 360.0

    def line_y(y0_l: float, k: int, x: float) -> float:
        return y0_l + tilt_px * (x / W) + k * d

    # Draw 5 lines (3 px thick) for both staves across x in [40..920]
    xs = np.arange(40, 920)
    for y0_l in (s1_y0_left, s2_y0_left):
        for k in range(5):
            yc = np.round(y0_l + tilt_px * (xs / W) + k * d).astype(np.int32)
            for dy in (-1, 0, 1):
                bw[yc + dy, xs] = True

    def pos_y(y0_l: float, pos: float, x: float) -> int:
        return int(round(y0_l + tilt_px * (x / W) + (8.0 - pos) * 0.5 * d))

    # Measure 1 (x in 80..480): G2 staff 1: g4(2,4), b4(4,4), d5(6,2); F4 staff 2: c3(3,2), e3(5,2)
    # Also draw a ledger line note c4 (-2) at x=420 on staff 1? Keep clean inside+ledger!
    # Measure 1 onsets: t=0 (x=150), t=1 (x=240), t=2 (x=340)
    _stamp_template(bw, tpl.filled, 150, pos_y(s1_y0_left, 2.0, 150))  # g4 quarter
    _stamp_template(bw, tpl.half,   150, pos_y(s2_y0_left, 3.0, 150))  # c3 half
    _stamp_template(bw, tpl.filled, 240, pos_y(s1_y0_left, 4.0, 240))  # b4 quarter
    _stamp_template(bw, tpl.half,   340, pos_y(s1_y0_left, 6.0, 340))  # d5 half
    _stamp_template(bw, tpl.half,   340, pos_y(s2_y0_left, 5.0, 340))  # e3 half

    # Measure 2 (x in 500..880): G2 staff 1: c4 (-2, whole on lower ledger line) + stem/ledger line;
    # F4 staff 2: d3 (4, breve)
    lx = 660
    ly_c4 = pos_y(s1_y0_left, -2.0, lx)
    bw[ly_c4 - 1:ly_c4 + 2, lx - 24:lx + 25] = True  # ledger line
    _stamp_template(bw, tpl.whole, lx, ly_c4)
    _stamp_breve(bw, lx, pos_y(s2_y0_left, 4.0, lx), staff_space=d)

    # Convert bw (True=black) to 8-bit grayscale PNG
    gray = np.where(bw, 20, 245).astype(np.uint8)
    scan_path = tmp_path / "synth_page.png"
    Image.fromarray(gray, mode="L").save(scan_path)

    zone_systems = [[
        {"zone_id": "z1", "measure_id": "m1", "measure_n": "1", "ulx": 80, "uly": 140, "lrx": 480, "lry": 470},
        {"zone_id": "z2", "measure_id": "m2", "measure_n": "2", "ulx": 500, "uly": 140, "lrx": 880, "lry": 470},
    ]]

    mei_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<mei xmlns="http://www.music-encoding.org/ns/mei" meiversion="5.1">
  <meiHead><fileDesc><titleStmt><title>Synthetic</title></titleStmt><pubStmt/></fileDesc></meiHead>
  <music>
    <facsimile>
      <surface xml:id="surf1" ulx="0" uly="0" lrx="{W}" lry="{H}">
        <graphic target="{scan_path.name}" width="{W}" height="{H}"/>
        <zone xml:id="z1" type="measure" ulx="80" uly="140" lrx="480" lry="470"/>
        <zone xml:id="z2" type="measure" ulx="500" uly="140" lrx="880" lry="470"/>
      </surface>
    </facsimile>
    <body>
      <mdiv><score>
        <scoreDef>
          <staffGrp>
            <staffDef n="1" lines="5" clef.shape="G" clef.line="2" meter.count="4" meter.unit="4"/>
            <staffDef n="2" lines="5" clef.shape="F" clef.line="4" meter.count="4" meter.unit="4"/>
          </staffGrp>
        </scoreDef>
        <section>
          <pb n="1" facs="#surf1"/>
          <measure xml:id="m1" n="1" facs="#z1">
            <staff n="1"><layer n="1">
              <note xml:id="n1" pname="g" oct="4" dur="4"/>
              <note xml:id="n2" pname="b" oct="4" dur="4"/>
              <note xml:id="n3" pname="d" oct="5" dur="2"/>
            </layer></staff>
            <staff n="2"><layer n="1">
              <note xml:id="n4" pname="c" oct="3" dur="2"/>
              <note xml:id="n5" pname="e" oct="3" dur="2"/>
            </layer></staff>
          </measure>
          <measure xml:id="m2" n="2" facs="#z2">
            <staff n="1"><layer n="1">
              <note xml:id="n6" pname="c" oct="4" dur="1"/>
            </layer></staff>
            <staff n="2"><layer n="1">
              <note xml:id="n7" pname="d" oct="3" dur="breve"/>
            </layer></staff>
          </measure>
        </section>
      </score></mdiv>
    </body>
  </music>
</mei>
"""
    mei_path = tmp_path / "synth.mei"
    mei_path.write_text(mei_xml, encoding="utf-8")
    return scan_path, zone_systems, mei_path, tpl


# ---------------------------------------------------------------------------
# Pure unit tests
# ---------------------------------------------------------------------------

def test_pitch_to_staff_pos_and_labels_all_clefs():
    # G2: L1=e4(0), L2=g4(2), L5=f5(8), lower ledger c4(-2), upper ledger a5(10)
    assert ng.pitch_to_staff_pos("e", 4, "G", 2) == 0.0
    assert ng.pitch_to_staff_pos("g", 4, "G", 2) == 2.0
    assert ng.pitch_to_staff_pos("f", 5, "G", 2) == 8.0
    assert ng.pitch_to_staff_pos("c", 4, "G", 2) == -2.0
    assert ng.staff_pos_to_pitch_label(2, "G", 2) == "g4"

    # F4: L1=g2(0), S2=c3(3), L4=f3(6), L5=a3(8)
    assert ng.pitch_to_staff_pos("g", 2, "F", 4) == 0.0
    assert ng.pitch_to_staff_pos("c", 3, "F", 4) == 3.0
    assert ng.pitch_to_staff_pos("a", 3, "F", 4) == 8.0
    assert ng.staff_pos_to_pitch_label(3, "F", 4) == "c3"

    # C1, C3, C4
    assert ng.pitch_to_staff_pos("c", 4, "C", 1) == 0.0
    assert ng.pitch_to_staff_pos("c", 4, "C", 3) == 4.0
    assert ng.pitch_to_staff_pos("d", 4, "C", 3) == 5.0
    assert ng.pitch_to_staff_pos("c", 4, "C", 4) == 6.0
    assert ng.staff_pos_to_pitch_label(4, "C", 3) == "c4"


def test_vertical_run_lengths_exact():
    bw = np.array(
        [
            [1, 0, 1, 1],
            [1, 1, 0, 1],
            [1, 1, 0, 1],
            [0, 0, 1, 1],
        ],
        dtype=bool,
    )
    vrl = ng.vertical_run_lengths(bw)
    expected = np.array(
        [
            [3, 0, 1, 4],
            [3, 2, 0, 4],
            [3, 2, 0, 4],
            [0, 0, 1, 4],
        ],
        dtype=np.int16,
    )
    assert np.array_equal(vrl, expected)


def test_synthetic_warped_page_scoring_planted_shifts_and_judge_edit(tmp_path):
    ng.clear_page_cache()
    scan_path, zone_systems, mei_path, tpl = _make_synthetic_page(tmp_path, tilt_px=4.0)
    page = ng.load_page(scan_path, zone_systems, templates=tpl)
    # Verify cache hit returns identical object
    page_cached = ng.load_page(scan_path, zone_systems, templates=tpl)
    assert page_cached is page
    assert len(page.systems) == 1
    assert len(page.systems[0].staves) == 2

    # Clean score should pass all ordinary notes + ledger whole + breve
    scored = ng.score_notes(mei_path, page)
    assert scored.flagged_measures == []
    assert scored.by_measure_id["m1"].min_score >= 0.75
    assert scored.by_measure_id["m2"].breve_flagged is False
    assert scored.by_measure_id["m2"].ordinary_flagged is False

    # Plant a 2-step pitch error on m1 (g4 -> e4): score_notes flags it and judge_edit holds the bad edit
    orig_root = ET.parse(mei_path).getroot()
    bad_root = copy.deepcopy(orig_root)
    for n in bad_root.iter(f"{MEI}note"):
        if n.get(XML_ID) == "n1":
            n.set("pname", "e")
    bad_scored = ng.score_notes(bad_root, page, measure_ids={"m1"})
    assert bad_scored.by_measure_id["m1"].flagged is True

    j_bad = ng.judge_edit(orig_root, bad_root, page)
    assert j_bad.decision == "hold"

    # Correcting the shifted note back to g4 is accepted
    j_fix = ng.judge_edit(bad_root, orig_root, page)
    assert j_fix.decision == "accept"
    assert j_fix.reason == "improved_and_supported"

    # No-pitch change (adding an attribute like stem.dir) is accepted immediately
    nopitch_root = copy.deepcopy(orig_root)
    for n in nopitch_root.iter(f"{MEI}note"):
        if n.get(XML_ID) == "n1":
            n.set("stem.dir", "up")
    j_noop = ng.judge_edit(orig_root, nopitch_root, page)
    assert j_noop.decision == "accept"
    assert j_noop.reason == "no_pitch_change"

    # Fixing 1 note in a bar that still has another wrong note (n2 shifted b4 -> g4) MUST be held
    two_wrong = copy.deepcopy(bad_root)
    one_wrong = copy.deepcopy(orig_root)
    for root_x in (two_wrong, one_wrong):
        for n in root_x.iter(f"{MEI}note"):
            if n.get(XML_ID) == "n2":
                n.set("pname", "g")
    j_partial = ng.judge_edit(two_wrong, one_wrong, page)
    assert j_partial.decision == "hold"

    # Plant a breve shift on m2 (d3 -> f3): flagged & held!
    bad_breve = copy.deepcopy(orig_root)
    for n in bad_breve.iter(f"{MEI}note"):
        if n.get(XML_ID) == "n7":
            n.set("pname", "f")
    br_scored = ng.score_notes(bad_breve, page, measure_ids={"m2"})
    assert br_scored.by_measure_id["m2"].breve_flagged is True
    assert ng.judge_edit(orig_root, bad_breve, page).decision == "hold"
    assert ng.judge_edit(bad_breve, orig_root, page).decision == "accept"


def test_unison_collapse_held_and_pure_note_add_delete_and_cross_layer_unison(tmp_path):
    """Verify 1-to-1 same-layer head conservation, genuine cross-layer unisons, and add/delete edits."""
    scan_path, zone_systems, mei_path, tpl = _make_synthetic_page(tmp_path, tilt_px=1.0)
    page = ng.load_page(scan_path, zone_systems, templates=tpl)
    orig_root = ET.parse(mei_path).getroot()

    # 1. Unison collapse in same layer (chord [g4, c5] -> [g4, g4] when only g4 is printed) MUST be held
    chord_before = copy.deepcopy(orig_root)
    chord_after = copy.deepcopy(orig_root)
    for root_x, second_pitch in ((chord_before, ("c", "5")), (chord_after, ("g", "4"))):
        st1 = root_x.find(f".//{MEI}measure[@{XML_ID}='m1']/{MEI}staff[@n='1']/{MEI}layer[@n='1']")
        n1 = st1.find(f"{MEI}note[@{XML_ID}='n1']")
        idx = list(st1).index(n1)
        st1.remove(n1)
        ch = ET.Element(f"{MEI}chord", {XML_ID: "ch1", "dur": "4"})
        ch.append(ET.Element(f"{MEI}note", {XML_ID: "n1a", "pname": "g", "oct": "4"}))
        ch.append(ET.Element(f"{MEI}note", {XML_ID: "n1b", "pname": second_pitch[0], "oct": second_pitch[1]}))
        st1.insert(idx, ch)
    j_unison_collapse = ng.judge_edit(chord_before, chord_after, page)
    assert j_unison_collapse.decision == "hold"

    # 2. Genuine cross-layer unison (layer 1 g4 + layer 2 g4 sharing one printed head) IS supported
    cross_layer = copy.deepcopy(orig_root)
    st1_parent = cross_layer.find(f".//{MEI}measure[@{XML_ID}='m1']/{MEI}staff[@n='1']")
    l2 = ET.SubElement(st1_parent, f"{MEI}layer", {"n": "2"})
    ET.SubElement(l2, f"{MEI}note", {XML_ID: "n1_l2", "pname": "g", "oct": "4", "dur": "4"})
    res_cl = ng.score_notes(cross_layer, page, measure_ids={"m1"})
    assert res_cl.by_measure_id["m1"].flagged is False

    # 3. Pure note addition (restoring missing printed n2 from a rest) MUST be accepted
    missing_n2 = copy.deepcopy(orig_root)
    l1 = missing_n2.find(f".//{MEI}measure[@{XML_ID}='m1']/{MEI}staff[@n='1']/{MEI}layer[@n='1']")
    n2 = l1.find(f"{MEI}note[@{XML_ID}='n2']")
    idx2 = list(l1).index(n2)
    l1.remove(n2)
    l1.insert(idx2, ET.Element(f"{MEI}rest", {XML_ID: "r2", "dur": "4"}))
    j_add = ng.judge_edit(missing_n2, orig_root, page)
    assert j_add.decision == "accept"
    # Deleting a genuinely printed note MUST be held
    j_del_real = ng.judge_edit(orig_root, missing_n2, page)
    assert j_del_real.decision == "hold"

    # 4. Pure deletion of an invented note (chord_before had nonexistent c5 -> deleting c5 back to orig_root) MUST be accepted
    j_del_bogus = ng.judge_edit(chord_before, orig_root, page)
    assert j_del_bogus.decision == "accept"


def test_advisory_stage2_check_failure_is_nonfatal_and_decisions_do_not_leak_across_units(tmp_path):
    # 1. Non-fatal advisory failure on missing/broken subprocess
    img_dir = tmp_path / "01_scheidt_tabulatura_nova_bsb00023110" / "img"
    img_dir.mkdir(parents=True)
    (img_dir / "bsb00023110_00025.jpg").write_bytes(b"not-a-jpeg")
    s0 = tmp_path / "stage0"
    s0.mkdir()
    (s0 / "stage0_manifest.json").write_text("{}", encoding="utf-8")
    out = s2c.run_post_stage2_position_check(
        root=tmp_path,
        python_bin=sys.executable,
        stage0_dir=s0,
        out_dir=tmp_path / "stage2",
        bsb_stem="bsb00023110_00025",
        unit_stem="bsb00023110_00025",
        mei_path=tmp_path / "missing.mei",
    )
    assert out is not None
    assert "error" in out
    assert out["flagged_measure_count"] == 0

    # 2. Unit-scoped decision for unit_A must NOT resolve the same measure_id in unit_B
    s2_dir = tmp_path / "s2_units"
    s3_dir = tmp_path / "s3_units"
    s2_dir.mkdir()
    s3_dir.mkdir()
    for uid in ("unit_A", "unit_B"):
        (s2_dir / f"{uid}_position_flags.json").write_text(
            json.dumps({"measures": [{"measure_id": "m1", "measure_n": "1", "system": 1, "flagged": True, "min_score": 0.2, "flagged_note_count": 1}]}),
            encoding="utf-8",
        )
    dec_path = s3_dir / "position_decisions.json"
    dec_path.write_text(
        json.dumps({"decisions": [{"unit_id": "unit_A", "measure_id": "m1", "decision": "verified_print"}]}),
        encoding="utf-8",
    )
    chk = ng.check_unresolved_position_flags(stage2_dir=s2_dir, stage3_dir=s3_dir, decisions_path=dec_path)
    assert chk["passed"] is False
    assert chk["resolved_count"] == 1
    assert chk["unresolved_flag_count"] == 1
    assert chk["unresolved_flags"][0]["unit_id"] == "unit_B"


def test_apply_review_exports_position_gate_cli_exit_code_on_hold(tmp_path):
    """--skip-gate --position-gate must exit nonzero and leave output uncommitted on a held pitch edit."""
    import apply_review_exports

    scan_path, _, mei_path, _ = _make_synthetic_page(tmp_path, tilt_px=1.0)
    out_mei = tmp_path / "out.mei"
    holds_path = tmp_path / "position_holds.json"
    # Propose a wrong pitch edit via Workbench measure_mei_edits (g4 -> e4)
    bad_m1 = (
        '<measure xmlns="http://www.music-encoding.org/ns/mei" xml:id="m1" n="1" facs="#z1">'
        '<staff n="1"><layer n="1">'
        '<note xml:id="n1" pname="e" oct="4" dur="4"/>'
        '<note xml:id="n2" pname="b" oct="4" dur="4"/>'
        '<note xml:id="n3" pname="d" oct="5" dur="2"/>'
        '</layer></staff>'
        '<staff n="2"><layer n="1">'
        '<note xml:id="n4" pname="c" oct="3" dur="2"/>'
        '<note xml:id="n5" pname="e" oct="3" dur="2"/>'
        '</layer></staff></measure>'
    )
    rev_json = tmp_path / "review.json"
    rev_json.write_text(
        json.dumps({"meta": {"surface_id": "surf1"}, "measure_mei_edits": {"m1": bad_m1}}),
        encoding="utf-8",
    )
    rc = apply_review_exports.main([
        "--review-json", str(rev_json),
        "--mei", str(mei_path),
        "--out", str(out_mei),
        "--skip-gate",
        "--skip-accid-ges",
        "--position-gate",
        "--scan", str(scan_path),
        "--holds-out", str(holds_path),
    ])
    assert rc == 1
    assert not out_mei.exists()
    assert holds_path.is_file()


def test_patch_ops_position_gate_partial_hold_writes_position_holds_json(tmp_path):
    scan_path, zone_systems, mei_path, tpl = _make_synthetic_page(tmp_path, tilt_px=2.0)
    page = ng.load_page(scan_path, zone_systems, templates=tpl)

    # Start with m2 breve wrong (f3 instead of d3), m1 clean (g4).
    # Propose 2 ops: (1) WRONG pitch edit on m1 (g4 -> e4), (2) GOOD pitch fix on m2 (f3 -> d3).
    root = ET.parse(mei_path).getroot()
    for n in root.iter(f"{MEI}note"):
        if n.get(XML_ID) == "n7":
            n.set("pname", "f")
    before_path = tmp_path / "before.mei"
    before_path.write_text(patch_ops.serialize_mei_with_pis(root), encoding="utf-8")

    out_path = tmp_path / "stage3" / "after.mei"
    holds_path = tmp_path / "stage3" / "position_holds.json"
    ops = [
        {"op": "set_pitch", "note_id": "n1", "pname": "e", "oct": 4},  # BAD: m1
        {"op": "set_pitch", "note_id": "n7", "pname": "d", "oct": 3},  # GOOD: m2
    ]
    report = patch_ops.apply_patch_file(
        before_path,
        ops,
        mei_out=out_path,
        strip_ppq=False,
        regen_accid_ges=False,
        position_gate=True,
        position_page=page,
        position_holds_path=holds_path,
        position_source="stage3",
    )
    assert report["position_gate"]["decision"] == "partial_hold"
    assert report["position_gate"]["held_measure_ids"] == ["m1"]
    assert report["ops_applied"] == 1
    assert holds_path.is_file()

    holds = json.loads(holds_path.read_text(encoding="utf-8"))
    assert holds["hold_count"] == 1
    assert holds["holds"][0]["measure_id"] == "m1"
    assert holds["holds"][0]["source"] == "stage3"
    assert len(holds["holds"][0]["ops"]) == 1

    # Verify out_path kept m1 untouched (g4) and applied m2 fix (d3)
    out_root = ET.parse(out_path).getroot()
    pitches = {n.get(XML_ID): n.get("pname") for n in out_root.iter(f"{MEI}note")}
    assert pitches["n1"] == "g"
    assert pitches["n7"] == "d"


def test_post_stage2_position_flags_are_advisory_never_retry(tmp_path):
    from test_pipeline_optimizations import write_stage2_round

    unit = "bsb00023110_00025"
    stage0 = tmp_path / "input.mei"
    stage0.write_bytes(b"<mei/>")
    mei, last_summary = write_stage2_round(tmp_path, tmp_path, unit, stage0, stage0.read_bytes())
    flags = tmp_path / "p01_position_flags.json"
    flags.write_text("{}", encoding="utf-8")
    pos_chk = {
        "flags_json": str(flags),
        "threshold": 0.70,
        "breve_threshold": 0.50,
        "total_measures": 20,
        "flagged_measure_count": 2,
        "flagged_measure_ids": ["m3", "m9"],
    }
    rep = s2c.finalize_page_stage2(
        tmp_path,
        bsb_stem=unit,
        unit_stem=unit,
        stage0_mei=stage0,
        model="test",
        root=tmp_path,
        page_num=25,
        current_mei=mei,
        history=[last_summary],
        last_summary=last_summary,
        active_systems=[],
        noop_stopped_systems=set(),
        position_check=pos_chk,
    )
    assert rep["converged"] is True
    assert rep["stopped_reason"] == "clean"
    assert rep["position_check"]["flagged_measure_count"] == 2
    compact = s2c.compact_page_outcome(rep)
    assert compact["position_flagged_count"] == 2
    assert compact["position_flagged_ids"] == ["m3", "m9"]
    assert compact["remaining_retry_systems"] == []


def test_publish_work_unresolved_position_flags_and_decisions(tmp_path):
    s2_dir = tmp_path / "stage2"
    s3_dir = tmp_path / "stage3"
    s2_dir.mkdir()
    s3_dir.mkdir()

    (s2_dir / "bsb00023110_00025_position_flags.json").write_text(
        json.dumps({
            "measures": [
                {"measure_id": "m1", "measure_n": "1", "system": 1, "flagged": True, "min_score": 0.31, "flagged_note_count": 1},
                {"measure_id": "m2", "measure_n": "2", "system": 1, "flagged": False, "min_score": 0.92, "flagged_note_count": 0},
            ]
        }),
        encoding="utf-8",
    )
    ng.append_position_holds(
        s3_dir / "position_holds.json",
        [{"source": "stage3", "mei_in": "bsb00023110_00025_stage2.mei", "measure_id": "m3", "measure_n": "3", "reason": "bad pitch"}],
    )

    # Unresolved -> fails closed
    chk1 = ng.check_unresolved_position_flags(stage2_dir=s2_dir, stage3_dir=s3_dir)
    assert chk1["passed"] is False
    assert chk1["unresolved_flag_count"] == 1
    assert chk1["unresolved_hold_count"] == 1

    # Resolve m1 and m3 via position_decisions.json -> passes!
    dec_path = s3_dir / "position_decisions.json"
    dec_path.write_text(
        json.dumps({
            "decisions": [
                {"unit_id": "bsb00023110_00025", "measure_id": "m1", "decision": "verified_print", "reviewer": "editor"},
                {"unit_id": "bsb00023110_00025", "measure_id": "m3", "decision": "keep", "reviewer": "editor"},
            ]
        }),
        encoding="utf-8",
    )
    chk2 = ng.check_unresolved_position_flags(stage2_dir=s2_dir, stage3_dir=s3_dir, decisions_path=dec_path)
    assert chk2["passed"] is True
    assert chk2["resolved_count"] == 2

    # Verify publish_work blocks when unresolved flags exist (without touching manifests)
    import publish_work
    (s3_dir / "bsb00023110_00025_stage3.mei").write_text("<mei/>", encoding="utf-8")
    dec_path.unlink()
    spec = {
        "work_key": "part1_99_test",
        "work_id": "part1_99",
        "label": "Test",
        "title": "Test",
        "catalogue": "SSWV 999",
        "pages": [25],
        "stage3_dir": str(s3_dir),
    }
    with pytest.raises(RuntimeError, match="Position gate FAILED"):
        publish_work.publish_work(
            spec,
            root=tmp_path,
            skip_page_rest_fix=True,
            skip_assemble=False,
            skip_work_rest_fix=True,
            skip_gate=True,
            skip_manifests=True,
            skip_reports=True,
            skip_site=True,
        )


def test_review_workbench_html_embeds_position_data_and_staff_ruler(tmp_path):
    scan_path, zone_systems, mei_path, tpl = _make_synthetic_page(tmp_path, tilt_px=1.0)
    page = ng.load_page(scan_path, zone_systems, templates=tpl)
    # Shift n1 so m1 is flagged
    bad_root = ET.parse(mei_path).getroot()
    for n in bad_root.iter(f"{MEI}note"):
        if n.get(XML_ID) == "n1":
            n.set("pname", "e")
    bad_mei = tmp_path / "bad.mei"
    bad_mei.write_text(patch_ops.serialize_mei_with_pis(bad_root), encoding="utf-8")
    pos_res = ng.score_notes(bad_mei, page)
    pos_data = ng.build_workbench_position_data(bad_mei, page, pos_res)
    assert pos_data["flagged_measure_count"] == 1
    assert "1" in pos_data["rulers_by_system"]

    # Build minimal bundle & facs_crops
    from ai_editorial_loop.render import crop_facsimile_systems_and_measures
    facs_crops = crop_facsimile_systems_and_measures(scan_path, zone_systems, tmp_path / "crops")
    bundles = [{
        "system": 1,
        "measure_count": 2,
        "findings_count": 0,
        "incoming_state": {"meter": {"count": "4", "unit": "4"}, "clefs": {"1": "G2", "2": "F4"}, "key_sig": "0"},
        "crops": {"facs_system_png": facs_crops["systems"][0]["png"]},
        "measures": [
            {
                "measure_id": "m1", "measure_n": "1", "system_measure_index": 1,
                "crops": {"facs_measure_png": facs_crops["measure_pngs"]["m1"]},
                "findings": [], "dsl": {}, "layer_fills": {},
            },
            {
                "measure_id": "m2", "measure_n": "2", "system_measure_index": 2,
                "crops": {"facs_measure_png": facs_crops["measure_pngs"]["m2"]},
                "findings": [], "dsl": {}, "layer_fills": {},
            },
        ],
    }]
    out_html = tmp_path / "review.html"
    review_3pane.build_3pane_review_html(
        title="Test Ruler",
        bsb_stem="synth_page",
        printed_page=1,
        bundles=bundles,
        raw_crops=None,
        edited_crops=None,
        raw_dsl_by_measure={},
        gate_report={"passed": True, "blocking_error_count": 0, "warning_count": 0},
        out_html=out_html,
        edited_mei_path=bad_mei,
        facs_crops=facs_crops,
        position_data=pos_data,
    )
    html_txt = out_html.read_text(encoding="utf-8")
    assert 'id="review-position-data"' in html_txt
    assert 'id="toggle-sort-btn"' in html_txt
    assert 'id="toggle-ruler-btn"' in html_txt
    assert '<option value="position">Position-flagged</option>' in html_txt
    assert 'class="facs-ruler-svg"' in html_txt
    assert 'data-pos-flagged="1"' in html_txt
    assert 'data-ruler="on"' in html_txt
    assert 'data-sort="flagged"' in html_txt
    assert "badge-pos-flag" in html_txt


# ---------------------------------------------------------------------------
# Band 1 real-scan regression tests (30 Stage 3 ordinary pitch edits + breves)
@pytest.mark.parametrize("scale", [1.0, 1.45])
def test_optical_pitch_edits_at_two_scan_scales(tmp_path, scale):
    scan, zones, mei, templates = _make_synthetic_page(tmp_path, tilt_px=4)
    if scale != 1.0:
        with Image.open(scan) as src:
            # Put the scaled system on a Band 2 width canvas.
            original = src.resize((round(src.width * scale), round(src.height * scale)))
        large = Image.new("L", (4134, original.height), 245)
        large.paste(original, (0, 0))
        large.save(scan)
        for system in zones:
            for zone in system:
                for coord in ("ulx", "uly", "lrx", "lry"):
                    zone[coord] = round(zone[coord] * scale)
    page = ng.load_page(scan, zones, templates=templates)
    assert [len(system.staves) for system in page.systems] == [2]
    clean = ET.parse(mei).getroot()
    shifted = copy.deepcopy(clean)
    shifted.find(f".//{MEI}note[@{XML_ID}='n1']").set("pname", "e")
    assert ng.judge_edit(clean, shifted, page, measure_ids={"m1"}).decision == "hold"
    assert ng.judge_edit(shifted, clean, page, measure_ids={"m1"}).decision == "accept"


def test_breve_double_bar_checks_and_workbench_render(tmp_path):
    import render_3pane_review

    scan, zones, mei, templates = _make_synthetic_page(tmp_path)
    root = ET.parse(mei).getroot()
    page = ng.load_page(scan, zones, templates=templates)
    correct = ng.score_notes(root, page, measure_ids={"m2"})
    assert not correct.by_measure_id["m2"].breve_flagged
    wrong = copy.deepcopy(root)
    next(n for n in wrong.iter(f"{MEI}note") if n.get(XML_ID) == "n7").set("pname", "f")
    wrong = ET.ElementTree(wrong)
    bad = tmp_path / "breve_shift.mei"
    wrong.write(bad, encoding="utf-8")
    assert ng.score_notes(bad, page, measure_ids={"m2"}).by_measure_id["m2"].breve_flagged
    html = tmp_path / "review.html"
    assert render_3pane_review.main(["--work-mei", str(bad), "--work-page", "1",
                                    "--facs-image", str(scan), "--out", str(html), "--position-check"]) == 0
    text = html.read_text()
    assert 'data-sort="flagged"' in text and 'data-ruler="on"' in text
    assert 'class="facs-ruler-svg"' in text


@pytest.mark.parametrize("tilt", [-4.0, 0.0, 4.0])
def test_clean_warped_fixture_has_no_false_positives(tmp_path, tilt):
    scan, zones, mei, templates = _make_synthetic_page(tmp_path, tilt_px=tilt)
    result = ng.score_notes(mei, ng.load_page(scan, zones, templates=templates))
    assert len(result.measures) == 2
    assert not result.flagged_measures


def _band2_zone(n, x0, x1, bottom):
    return {"measure_id": f"m{n}", "measure_n": str(n), "zone_id": f"z{n}",
            "ulx": x0, "lrx": x1, "uly": 105, "lry": bottom}


def _horizontal_staves(bw, tops, d, thickness):
    for top in tops:
        for i in range(5):
            y = round(top + d * i) - thickness // 2
            bw[y:y + thickness, :] = True


@pytest.mark.parametrize("tilt", [-20, 20])
@pytest.mark.parametrize("expected", [None, 4])
def test_wide_tilted_staves_ignore_neighboring_systems(tilt, expected):
    w, h = 4134, 1250
    d = 25.7
    bw = np.zeros((h, w), dtype=bool)
    zone = _band2_zone(1, 0, w, 1010)
    zone["uly"] = 170
    tops = [200, 425, 650, 875]
    # The neighboring staffs enter the crop margin but lie outside the zone.
    xs = np.arange(w)
    for top in [91, *tops, 984]:
        for i in range(5):
            ys = np.rint(top + i * d + tilt * (xs / w - 0.5)).astype(int)
            for dy in (-1, 0, 1):
                bw[ys + dy, xs] = True
    page = ng.load_page(np.where(bw, 0, 255), [[zone]], expected_staves=expected, detect_noteheads=False)
    system, _ = page.system_for_measure("m1")
    assert len(system.staves) == 4
    assert system.erase_run_limit == 7
    for staff, top in zip(system.staves, tops, strict=True):
        assert staff.median_spacing() == pytest.approx(d, abs=0.5)
        for x in (100, w // 2, w - 100):
            assert staff.line_y(0, x) + system.crop_uly == pytest.approx(
                top + tilt * (x / w - 0.5), abs=2
            )


def test_wide_scan_with_close_staff_spacing_uses_band1_erasure():
    bw = np.zeros((410, 4134), dtype=bool)
    _horizontal_staves(bw, [150, 280], 16, 5)
    page = ng.load_page(np.where(bw, 0, 255), [[_band2_zone(1, 0, 4134, 370)]],
                        detect_noteheads=False, expected_staves=2)
    system = page.systems[0]
    assert [s.median_spacing() for s in system.staves] == pytest.approx([16, 16], abs=0.5)
    assert system.erase_run_limit == 5
    assert system.scale_up == 1


def test_template_resolution_and_expected_staff_inference(tmp_path, monkeypatch):
    from edition_pipeline.edition_config import EditionConfig

    scan, zones, mei, band1 = _make_synthetic_page(tmp_path)
    assert ng.get_default_templates(None).fingerprint() == band1.fingerprint()
    assert ng.get_default_templates(EditionConfig()).fingerprint() == band1.fingerprint()
    assert ng.load_page(scan, zones, detect_noteheads=False).templates_fingerprint == band1.fingerprint()
    assert ng.load_page_for_mei(mei, scan_path=scan, zones=zones).templates_fingerprint == band1.fingerprint()

    root = tmp_path / "edition"
    root.mkdir()
    (root / "edition.toml").write_text('schema_version = 1\n[edition]\nid = "DdT_1_vol_2"\n')
    linked_scan = root / "scans" / scan.name
    linked_scan.parent.mkdir()
    linked_scan.symlink_to(scan)
    band2 = ng.NoteheadTemplates.load(ng.DEFAULT_BAND2_TEMPLATES_PATH)
    assert ng.load_page(linked_scan, zones, detect_noteheads=False).templates_fingerprint == band2.fingerprint()
    assert ng.load_page_for_mei(mei, scan_path=scan, corpus_root=root,
                                zones=zones).templates_fingerprint == band2.fingerprint()

    missing_template = root / "missing.npz"
    with monkeypatch.context() as patch:
        patch.setattr(ng, "DEFAULT_BAND2_TEMPLATES_PATH", missing_template)
        assert ng.load_page(linked_scan, zones, detect_noteheads=False).templates_fingerprint == band1.fingerprint()

    calls = []
    original = ng.load_page

    def track_load(*args, expected_staves=None, **kwargs):
        calls.append(expected_staves)
        return original(*args, expected_staves=expected_staves, **kwargs)

    monkeypatch.setattr(ng, "load_page", track_load)
    ng.load_page_for_mei(mei, scan_path=scan, zones=zones)
    ng.load_page_for_mei(mei, scan_path=scan, zones=zones, expected_staves=1)
    root_mei = ET.parse(mei).getroot()
    section = root_mei.find(f".//{MEI}section")
    alternate = ET.SubElement(section, f"{MEI}scoreDef")
    ET.SubElement(alternate, f"{MEI}staffDef", n="1")
    ng.load_page_for_mei(root_mei, scan_path=scan, zones=zones)

    zones_json = tmp_path / "zones.json"
    zones_json.write_text(json.dumps(zones))
    assert ng.main(["--scan", str(scan), "--zones", str(zones_json), "--mei", str(mei),
                    "--json-out", str(tmp_path / "scores.json")]) == 0
    assert calls == [2, 1, None, 2]


@pytest.mark.parametrize("pos, rim, dur", [(0, 12, "breve"), (2, 13, "long"), (4, 14, "breve"), (6, 15, "long")])
def test_band2_breves_and_longas_with_thick_staff_lines(pos, rim, dur):
    d = 26
    top = 160
    bw = np.zeros((365, 500), dtype=bool)
    _horizontal_staves(bw, [top], d, 6)
    cy = round(top + (8 - pos) * d / 2)
    for ry in (cy - 12, cy + 12):
        y0 = ry - rim // 2
        bw[y0:y0 + rim, 202:264] = True
    bw[cy - 19:cy + 19, 202:208] = True
    bw[cy - 19:cy + 19, 258:264] = True
    # Longa extends one vertical stroke down.
    if dur == "long":
        bw[cy:cy + 53, 258:264] = True

    zone = _band2_zone(1, 0, bw.shape[1], 300)
    # Pad the scan width to exercise thick-line tracking as on the original scans.
    scan = np.pad(np.where(bw, 0, 255), ((0, 0), (0, 4134 - bw.shape[1])), constant_values=255)
    page = ng.load_page(scan, [[zone]], expected_staves=1)
    assert page.systems[0].erase_run_limit == 7
    root = _punctus_score_root(end_dur=dur)
    prior = root.find(f".//{MEI}measure[@{XML_ID}='m1']")
    layer = prior.find(f".//{MEI}layer")
    layer.clear()
    note = ET.SubElement(layer, f"{MEI}note", {XML_ID: "breve", "dur": dur})
    for shift in (0, -2, -1, 1, 2):
        pitch = ng.staff_pos_to_pitch_label(pos + shift, "G", 2)
        note.set("pname", pitch[0])
        note.set("oct", pitch[1:])
        measure = ng.score_notes(root, page).by_measure_id["m1"]
        assert measure.breve_flagged is bool(shift)
        if shift == 0:
            assert measure.breve_min_score >= ng.DEFAULT_BREVE_THRESHOLD


def _punctus_score_root(*, start_dur="2", end_dur="4", pitch="a", second_staff=False):
    staves = '<staffDef n="2" clef.shape="G" clef.line="2"/>' if second_staff else ""
    second = """
      <staff n="2"><layer>
        <note xml:id="head" pname="b" oct="4" dur="2"/>
        <note xml:id="next2" pname="b" oct="4" dur="4"/>
      </layer></staff>""" if second_staff else ""
    return ET.fromstring(f"""
      <mei xmlns="http://www.music-encoding.org/ns/mei">
        <score><scoreDef><staffGrp>
          <staffDef n="1" clef.shape="G" clef.line="2"/>{staves}
        </staffGrp></scoreDef><section>
          <measure xml:id="m1" n="1"><staff n="1"><layer>
            <note xml:id="start" pname="{pitch}" oct="4" dur="{start_dur}"/>
          </layer></staff></measure>
          <measure xml:id="m2" n="2">
            <staff n="1"><layer>
              <note xml:id="end" pname="{pitch}" oct="4" dur="{end_dur}"/>
              <note xml:id="next" pname="{pitch}" oct="4" dur="4"/>
            </layer></staff>{second}
            <tie startid="#start" endid="#end"/>
          </measure>
        </section></score>
      </mei>""")


@pytest.mark.parametrize("start_dur,end_dur", [("breve", "1"), ("1", "2"), ("2", "4"), ("4", "8")])
def test_punctus_tie_index_uses_previous_measure_and_visual_staff(start_dur, end_dur):
    root = _punctus_score_root(start_dur=start_dur, end_dur=end_dur)
    start = root.find(f".//{MEI}note[@{XML_ID}='start']")
    end = root.find(f".//{MEI}note[@{XML_ID}='end']")
    start.set("staff", "2")
    end.set("staff", "2")

    def candidate():
        subset = ng._extract_measure_notes(root, target_measure_ids={"m2"})
        assert subset["m2"] == ng._extract_measure_notes(root)["m2"]
        return subset["m2"][0].is_cross_bar_punctus_candidate

    assert candidate()
    for element, attr, value in [(start, "dots", "1"), (end, "staff", "1"), (end, "pname", "b"),
                                 (end, "oct", "5"), (start, "dur", end_dur)]:
        previous = element.get(attr)
        element.set(attr, value)
        assert not candidate()
        if previous is None:
            del element.attrib[attr]
        else:
            element.set(attr, previous)
    section = root.find(f".//{MEI}section")
    section.insert(1, ET.Element(f"{MEI}measure", {XML_ID: "inserted"}))
    assert not candidate()
    section.remove(section[1])
    layer = root.find(f".//{MEI}note[@{XML_ID}='end']/..")
    layer.insert(0, ET.Element(f"{MEI}rest", {"dur": "4"}))
    assert not candidate()


def _punctus_scan(pitch, ink, *, system_initial=False, second_staff=False):
    d = 26
    templates = ng.make_synthetic_templates(d)
    top = 150
    x0 = 240
    bw = np.zeros((530, 580), dtype=bool)
    tops = [top, 350] if second_staff else [top]
    _horizontal_staves(bw, tops, d, 6)
    pos = ng.pitch_to_staff_pos(pitch, 4, "G", 2)

    def note_y(pos, staff_top=top):
        return round(staff_top + (8 - pos) * d / 2)

    def dot(pos, r=4, dx=65):
        y, x = np.ogrid[-r:r + 1, -r:r + 1]
        cy = note_y(pos)
        cx = x0 + dx
        bw[cy - r:cy + r + 1, cx - r:cx + r + 1] |= x*x + y*y <= r*r

    dot_pos = pos if int(pos) % 2 else pos + 1
    dot_dx = 133 if (system_initial and ink == "real_head") else (120 if system_initial else 65)
    if ink in ("dot", "dot_only", "real_head"):
        dot(dot_pos, dx=dot_dx)
    elif ink == "wrong_pos":
        dot(dot_pos + 4, dx=dot_dx)
    elif ink == "dust":
        dot(dot_pos, r=2, dx=dot_dx)
    elif ink == "barline":
        bw[top:top + 4 * d + 1, x0 + 60:x0 + 66] = True
    elif ink == "keysig_flat":
        # Tall key-signature flat (2.0 * d tall) without any punctus dot.
        fy = note_y(pos)
        bw[fy - 34:fy + 18, x0 + 82:x0 + 86] = True
        bw[fy - 6:fy + 14, x0 + 86:x0 + 96] = True
    if ink == "real_head":
        _stamp_template(bw, templates.filled, x0 + (100 if system_initial else 32), note_y(pos))
    if ink in ("dot", "real_head", "following_only"):
        _stamp_template(bw, templates.filled, 425, note_y(pos))
    if second_staff:
        _stamp_template(bw, templates.half, x0 + 65, note_y(4, tops[1]))
        _stamp_template(bw, templates.filled, 425, note_y(4, tops[1]))

    scan = np.pad(np.where(bw, 0, 255), ((0, 0), (0, 4134 - bw.shape[1])), constant_values=255)
    zones = [_band2_zone(2, x0, 560, tops[-1] + 130)]
    if not system_initial:
        zones.insert(0, _band2_zone(1, 0, x0 - 1, tops[-1] + 130))
    return ng.load_page(scan, [zones], templates=templates, expected_staves=len(tops))


@pytest.mark.parametrize("pitch,second_staff,system_initial", [
    ("a", False, False), ("b", True, False), ("a", False, True),
])
def test_verified_punctus_does_not_consume_later_onset(pitch, second_staff, system_initial):
    root = _punctus_score_root(pitch=pitch, second_staff=second_staff)
    page = _punctus_scan(pitch, "dot", second_staff=second_staff, system_initial=system_initial)
    measure = ng.score_notes(root, page).by_measure_id["m2"]
    assert measure == ng.score_notes(root, page, measure_ids={"m2"}).by_measure_id["m2"]
    assert not measure.flagged
    scores = {note.note_id: note for note in measure.notes}
    assert scores["end"].matched_head_type == "punctus"
    assert scores["end"].matched_x == pytest.approx(120 if system_initial else 305, abs=1)
    assert scores["next"].matched_x == pytest.approx(185 if system_initial else 425, abs=2)
    if second_staff:
        assert scores["head"].matched_head_type == "half"

    after = copy.deepcopy(root)
    next_note = after.find(f".//{MEI}note[@{XML_ID}='next']")
    next_note.set("pname", "b" if pitch == "a" else "c")
    if pitch == "b":
        next_note.set("oct", "5")
    shifted = ng.score_notes(after, page, measure_ids={"m2"}).by_measure_id["m2"]
    assert next(note for note in shifted.notes if note.note_id == "next").flagged
    assert ng.judge_edit(root, after, page, measure_ids={"m2"}).decision == "hold"


@pytest.mark.parametrize("ink,system_initial,break_tie", [
    ("blank", False, False), ("blank", True, False), ("wrong_pos", False, False),
    ("wrong_pos", True, False), ("dust", False, False), ("dust", True, False),
    ("barline", False, False), ("keysig_flat", True, False),
    ("dot", False, True), ("dot", True, True),
    ("real_head", False, False), ("real_head", True, False),
])
def test_punctus_requires_its_own_compact_ink(ink, system_initial, break_tie):
    root = _punctus_score_root()
    if break_tie:
        root.find(f".//{MEI}note[@{XML_ID}='start']").set("pname", "g")
    if ink != "real_head":
        # Remove the later onset and its head so a missing dot has no real head
        # at the same pitch anywhere in the bar.
        following = root.find(f".//{MEI}note[@{XML_ID}='next']")
        root.find(f".//{MEI}note[@{XML_ID}='next']/..").remove(following)
    page = _punctus_scan("a", "dot_only" if ink == "dot" else ink, system_initial=system_initial)
    measure = ng.score_notes(root, page, measure_ids={"m2"}).by_measure_id["m2"]
    assert all(n.matched_head_type != "punctus" for n in measure.notes)
    assert measure.flagged is (ink != "real_head")


def test_missing_punctus_cannot_borrow_the_following_head():
    root = _punctus_score_root()
    page = _punctus_scan("a", "following_only")
    measure = ng.score_notes(root, page, measure_ids={"m2"}).by_measure_id["m2"]
    scores = {note.note_id: note for note in measure.notes}
    assert scores["end"].flagged
    assert not scores["next"].flagged


@pytest.mark.parametrize("d,height,widths", [
    (18.55, {"filled": 19, "half": 21, "whole": 21}, {"filled": 21, "half": 23, "whole": 29}),
    (25.7, {"filled": 35, "half": 35, "whole": 35}, {"filled": 35, "half": 37, "whole": 45}),
])
def test_learn_templates_uses_measured_spacing_and_records_input_stems(tmp_path, d, height, widths):
    bootstrap = ng.make_synthetic_templates(d)
    top = 150
    bw = np.zeros((350, 2970), dtype=bool)
    _horizontal_staves(bw, [top], d, 3 if d < 21 else 5)
    root = _punctus_score_root()
    section = root.find(f".//{MEI}section")
    section.clear()
    zones = []
    for i, (head_type, dur) in enumerate([("filled", "4"), ("half", "2"), ("whole", "1")] * 12, 1):
        x0 = (i - 1) * 80 + 20
        zones.append(_band2_zone(i, x0, x0 + 80, 295))
        y = round(top + 2.5 * d)
        _stamp_template(bw, getattr(bootstrap, head_type), x0 + 40, y)
        measure = ET.SubElement(section, f"{MEI}measure", {XML_ID: f"m{i}", "n": str(i)})
        staff = ET.SubElement(measure, f"{MEI}staff", n="1")
        layer = ET.SubElement(staff, f"{MEI}layer")
        ET.SubElement(layer, f"{MEI}note", {XML_ID: f"note{i}", "pname": "a", "oct": "4", "dur": dur})

    scan = tmp_path / "synthetic_calibration.png"
    Image.fromarray(np.where(bw, 0, 255).astype(np.uint8)).save(scan)
    samples = [(scan, [zones], root)]
    learned = ng.learn_templates(samples, bootstrap_templates=bootstrap, refinement_passes=1)
    assert learned.staff_space_px == pytest.approx(d, abs=0.25)
    assert {ht: arr.shape for ht, arr in learned.by_type().items()} == {
        ht: (height[ht], widths[ht]) for ht in height
    }
    assert learned.metadata["training_stems"] == [scan.stem]
    assert all(n >= 10 for n in learned.metadata["patch_counts"].values())

    if d > 21:
        explicit = {ht: (33, w) for ht, w in widths.items()}
        custom = ng.learn_templates(samples, bootstrap_templates=bootstrap, target_shapes=explicit, refinement_passes=1)
        assert {ht: arr.shape for ht, arr in custom.by_type().items()} == explicit
