"""Tests for Stage 3a 1-system slicing, Pass 2 hygiene fixes, and chained process_work.py."""
from __future__ import annotations

import ast
import asyncio
import json
import math
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from ai_editorial_loop.pass2_lyrics_common import (
    flatten_system_lyrics_to_ops,
    pass2_audit_standing_instructions,
    pass2_standing_instructions,
)
from ai_editorial_loop.process_work_common import (
    AgentTimeoutError,
    initialize_and_apply_stage3_units,
    merge_blind_slice_results,
    parse_printed_json,
    resolve_cross_page_ties,
    run_subworkflow_script,
    run_with_agent_timeout,
    scan_stage3_hygiene,
    split_blind_slice_markdown,
    stage3_has_pending_review,
)
from edition_pipeline.edition_config import load_edition_config
from edition_pipeline.ledger import verify_ledger_chain

MEI_NS = "http://www.music-encoding.org/ns/mei"


def _minimal_page_mei(*, measure_id: str, measure_n: str, note_id: str, pname: str, octv: str, extra_ctrl: str = "") -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<mei xmlns="{MEI_NS}" meiversion="5.1">
  <meiHead><fileDesc><titleStmt><title>Test</title></titleStmt><pubStmt/></fileDesc></meiHead>
  <music>
    <body>
      <mdiv>
        <score>
          <scoreDef meter.count="4" meter.unit="2" meter.sym="cut" key.sig="0">
            <staffGrp>
              <staffDef n="1" lines="5" clef.shape="C" clef.line="1"/>
            </staffGrp>
          </scoreDef>
          <section>
            <measure xml:id="{measure_id}" n="{measure_n}">
              <staff n="1">
                <layer n="1">
                  <note xml:id="{note_id}" pname="{pname}" oct="{octv}" dur="breve"/>
                </layer>
              </staff>
              {extra_ctrl}
            </measure>
          </section>
        </score>
      </mdiv>
    </body>
  </music>
</mei>
"""


def _extract_stage3a_build_slices(ns: dict) -> list[dict]:
    src = (ROOT / "scripts" / "workflows" / "stage3_visual_audit.py").read_text(encoding="utf-8")
    tree = ast.parse(src, filename="stage3_visual_audit.py")
    fn_nodes = {
        node.name: node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in {"parse_system_numbers", "build_slices"}
    }
    fn_src = "\n\n".join(ast.get_source_segment(src, fn_nodes[name]) or "" for name in ("parse_system_numbers", "build_slices"))
    env = {"re": re, "math": math, **ns}
    exec(compile(fn_src, "stage3_visual_audit.py", "exec"), env)
    return env["build_slices"]()


def test_stage3a_max_systems_per_slice_splits_blind_vocal_pages(tmp_path: Path):
    stage3_dir = tmp_path / "stage3"
    stage3_dir.mkdir()
    pkt = "# Blind Stage 3 Visual Audit Packet — bsb00023111_00041 (p. 21, 4 systems, 27 measures)\n\n" + "\n\n".join(
        f"## System {s} (7 measures)" for s in range(1, 5)
    )
    (stage3_dir / "stage3_audit_packet_00041.md").write_text(pkt + "\n", encoding="utf-8")
    cfg = load_edition_config(ROOT)
    assert cfg.vocal is True

    # Default vocal blind mode: 1 system per slice
    one_sys = _extract_stage3a_build_slices({
        "EDITION_CONFIG": cfg,
        "STAGE3_DIR": stage3_dir,
        "EXPLICIT_SLICES": None,
        "UNITS": [],
        "PAGES": [41],
        "MAX_SYSTEMS_PER_SLICE": 1,
    })
    assert [sl["systems"] for sl in one_sys] == [[1], [2], [3], [4]]
    assert [sl["label"] for sl in one_sys] == ["p.21 Sys 1-1", "p.21 Sys 2-2", "p.21 Sys 3-3", "p.21 Sys 4-4"]

    # Explicit 2-system grouping
    two_sys = _extract_stage3a_build_slices({
        "EDITION_CONFIG": cfg,
        "STAGE3_DIR": stage3_dir,
        "EXPLICIT_SLICES": None,
        "UNITS": [],
        "PAGES": [41],
        "MAX_SYSTEMS_PER_SLICE": 2,
    })
    assert [sl["systems"] for sl in two_sys] == [[1, 2], [3, 4]]

    # Legacy behavior when MAX_SYSTEMS_PER_SLICE == 0
    legacy = _extract_stage3a_build_slices({
        "EDITION_CONFIG": cfg,
        "STAGE3_DIR": stage3_dir,
        "EXPLICIT_SLICES": None,
        "UNITS": [],
        "PAGES": [41],
        "MAX_SYSTEMS_PER_SLICE": 0,
    })
    assert [sl["systems"] for sl in legacy] == [[1, 2, 3, 4]]


def test_pass2_con_normalization_and_readonly_prompts():
    cfg = load_edition_config(ROOT)
    for text in (pass2_standing_instructions(cfg), pass2_audit_standing_instructions(cfg)):
        assert "READ-ONLY" in text
        assert "run_command" in text

    # Open wordpos ("i", "m") with omitted/null con normalizes to "d" instead of crashing Round 1.
    reading = {
        "system": 1,
        "measures": [{
            "measure_id": "m1",
            "measure_n": "1",
            "doubts": [],
            "syllables": [
                {"note_id": "n1", "text": "Vir", "wordpos": "i", "con": None, "verse_n": "1", "fontstyle": None},
                {"note_id": "n2", "text": "gi", "wordpos": "m", "con": "", "verse_n": "1", "fontstyle": None},
                {"note_id": "n3", "text": "nis", "wordpos": "t", "con": "d", "verse_n": "1", "fontstyle": None},
            ],
        }],
        "leading_open_staves": [],
        "trailing_open_staves": [],
        "system_notes": "",
    }
    ops = flatten_system_lyrics_to_ops(reading)
    assert [(o["note_id"], o["wordpos"], o["con"]) for o in ops] == [
        ("n1", "i", "d"),
        ("n2", "m", "d"),
        ("n3", "t", None),
    ]

    # Explicit invalid connector on open wordpos still fails validation.
    bad = {
        "system": 1,
        "measures": [{
            "measure_id": "m1",
            "measure_n": "1",
            "doubts": [],
            "syllables": [
                {"note_id": "n1", "text": "Vir", "wordpos": "i", "con": "s", "verse_n": "1", "fontstyle": None},
            ],
        }],
        "leading_open_staves": [],
        "trailing_open_staves": [],
        "system_notes": "",
    }
    with pytest.raises(Exception):
        flatten_system_lyrics_to_ops(bad)


def test_pass2_audit_max_audit_systems_caps_slice_size():
    # Verify the slice sizing math in pass2_work_lyrics.py caps 5-system pages to <=2 systems/slice.
    src = (ROOT / "scripts" / "workflows" / "pass2_work_lyrics.py").read_text(encoding="utf-8")
    assert "MAX_AUDIT_SYSTEMS = int(args.get(\"max_audit_systems\", 2))" in src
    enriched = [1, 2, 3, 4, 5]
    max_audit = 2
    size = max(1, min((len(enriched) + 1) // 2, max_audit))
    slices = [enriched[start:start + size] for start in range(0, len(enriched), size)]
    assert slices == [[1, 2], [3, 4], [5]]


def test_stage3_has_pending_review():
    assert stage3_has_pending_review({"escalations": [], "proposed_ops_by_unit": {}, "proposed_cross_page_ties": []}) == (False, [])
    needs, reasons = stage3_has_pending_review({
        "escalations": [{"measure_id": "m1"}],
        "proposed_ops_by_unit": {"u1": [{"op": "set_pitch"}]},
        "proposed_cross_page_ties": [{"from_page": 1, "to_page": 2}],
    })
    assert needs is True
    assert len(reasons) == 3


def test_resolve_cross_page_ties_matches_all_completed_band2_motets():
    """Validate deterministic cross-page tie resolver against all finalized Hassler motets."""
    runs_dir = ROOT / "validation" / "runs"
    specs_dir = ROOT / "validation" / "work_specs"
    work_dirs = sorted(runs_dir.glob("no[0-9][0-9]_*")) if runs_dir.is_dir() else []
    if not work_dirs:
        pytest.skip("local validation/runs artifacts absent (gitignored)")
    checked = set()
    for work_dir in work_dirs:
        stage0_manifest = work_dir / "stage0" / "stage0_manifest.json"
        stage3_dir = work_dir / "stage3"
        readings = stage3_dir / "stage3_blind_readings.json"
        if not (stage0_manifest.is_file() and readings.is_file()):
            continue
        manifest = json.loads(stage0_manifest.read_text(encoding="utf-8"))
        # Read without relying on existing cross_page_ties.json by pointing at a symlinked temp dir
        unit_records = manifest["pages"]
        expected_path = stage3_dir / "cross_page_ties.json"
        expected = json.loads(expected_path.read_text(encoding="utf-8")) if expected_path.is_file() else []
        tie_decisions_path = stage3_dir / "tie_decisions.json"
        spec_path = specs_dir / f"{work_dir.name}.json"
        cross_page_slur_staves: set[str] = set()
        if spec_path.is_file():
            spec = json.loads(spec_path.read_text(encoding="utf-8"))
            for op in spec.get("work_level_ops") or []:
                if op.get("op") == "add_slur" and op.get("staff_n"):
                    cross_page_slur_staves.add(str(op["staff_n"]))
        # Test resolver against a shadow dir that omits cross_page_ties.json so it resolves fresh!
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            shadow = Path(td)
            (shadow / "stage3_blind_readings.json").symlink_to(readings)
            for rec in unit_records:
                uid = rec.get("unit_id") or rec["bsb_stem"]
                src_mei = stage3_dir / f"{uid}_stage3.mei"
                if src_mei.is_file():
                    (shadow / f"{uid}_stage3.mei").symlink_to(src_mei)
            out = resolve_cross_page_ties(
                unit_records=unit_records,
                stage3_dir=shadow,
                edition_config=load_edition_config(ROOT),
                write_file=False,
            )
            decided_out = None
            if tie_decisions_path.is_file():
                (shadow / "tie_decisions.json").symlink_to(tie_decisions_path)
                decided_out = resolve_cross_page_ties(
                    unit_records=unit_records,
                    stage3_dir=shadow,
                    edition_config=load_edition_config(ROOT),
                    write_file=False,
                )
        unexpected_ambiguous = [
            item for item in out["ambiguous"]
            if not (
                "pitch mismatch" in str(item.get("reason") or "")
                and str(item.get("staff") or "") in cross_page_slur_staves
            )
        ]
        number = work_dir.name.split("_", 1)[0]
        exp_keys = [(t["from_page"], t["to_page"], t["staff"], t["startid"], t["endid"]) for t in expected]
        if number in {"no04", "no05", "no07"}:
            assert out["ties"] == []
            assert len(unexpected_ambiguous) == len(expected) == 1
            assert "unilateral" in unexpected_ambiguous[0]["reason"]
            assert unexpected_ambiguous[0]["staff"] == expected[0]["staff"]
            checked.add(number)
            continue
        if decided_out is not None:
            got_keys = [(t["from_page"], t["to_page"], t["staff"], t["startid"], t["endid"]) for t in out["ties"]]
            assert set(got_keys).issubset(set(exp_keys))
            ambig_staves = {str(item["staff"]) for item in unexpected_ambiguous}
            assert ambig_staves
            assert all("tie_decisions.json" in str(item.get("reason") or "") for item in unexpected_ambiguous)
            assert {k[2] for k in got_keys} | ambig_staves == {k[2] for k in exp_keys}
            assert decided_out["source"] == "tie_decisions"
            assert decided_out["ambiguous"] == []
            decided_keys = [(t["from_page"], t["to_page"], t["staff"], t["startid"], t["endid"]) for t in decided_out["ties"]]
            assert decided_keys == exp_keys, f"{work_dir.name}: decided {decided_keys} != expected {exp_keys}"
            checked.add(number)
            continue
        assert unexpected_ambiguous == [], f"{work_dir.name}: unexpected ambiguous ties {unexpected_ambiguous}"
        if number in {"no01", "no02", "no03", "no06", "no08", "no10"}:
            assert bool(expected) == (number in {"no01", "no03", "no06", "no08"})
        got_keys = [(t["from_page"], t["to_page"], t["staff"], t["startid"], t["endid"]) for t in out["ties"]]
        assert got_keys == exp_keys, f"{work_dir.name}: got {got_keys} != expected {exp_keys}"
        checked.add(number)
    assert {f"no{n:02}" for n in range(1, 10)}.issubset(checked)


def test_resolve_cross_page_ties_flags_pitch_mismatch_as_ambiguous(tmp_path: Path):
    stage3 = tmp_path / "stage3"
    stage3.mkdir()
    (stage3 / "bsb00023111_00041_stage3.mei").write_text(
        _minimal_page_mei(measure_id="m1", measure_n="1", note_id="n1", pname="c", octv="4"),
        encoding="utf-8",
    )
    (stage3 / "bsb00023111_00042_stage3.mei").write_text(
        _minimal_page_mei(measure_id="m2", measure_n="1", note_id="n2", pname="d", octv="4"),
        encoding="utf-8",
    )
    (stage3 / "stage3_blind_readings.json").write_text(json.dumps([
        {"bsb_stem": "bsb00023111_00041", "page_edge_ties": {"m1_incoming": [], "last_bar_outgoing": ["staff 1: c4~"]}},
        {"bsb_stem": "bsb00023111_00042", "page_edge_ties": {"m1_incoming": ["staff 1: ~d4"], "last_bar_outgoing": []}},
    ]), encoding="utf-8")
    out = resolve_cross_page_ties(
        unit_records=[
            {"bsb_image_number": 41, "bsb_stem": "bsb00023111_00041"},
            {"bsb_image_number": 42, "bsb_stem": "bsb00023111_00042"},
        ],
        stage3_dir=stage3,
        write_file=True,
    )
    assert out["ties"] == []
    assert len(out["ambiguous"]) == 1
    assert not (stage3 / "cross_page_ties.json").exists()


def test_initialize_apply_stage3_units_idempotent_and_hygiene_scan(tmp_path: Path):
    stage2 = tmp_path / "stage2"
    stage3 = tmp_path / "stage3"
    stage2.mkdir()
    stage3.mkdir()
    u1, u2 = "bsb00023111_00041", "bsb00023111_00042"
    (stage2 / f"{u1}_stage2.mei").write_text(
        _minimal_page_mei(measure_id="m1", measure_n="1", note_id="n1", pname="c", octv="4", extra_ctrl='<dynam xml:id="d1" staff="1" tstamp="1">p</dynam>'),
        encoding="utf-8",
    )
    (stage2 / f"{u2}_stage2.mei").write_text(
        _minimal_page_mei(measure_id="m2", measure_n="1", note_id="n2", pname="e", octv="4"),
        encoding="utf-8",
    )
    (stage2 / f"{u1}_position_flags.json").write_text(
        json.dumps({"flagged_measure_count": 1, "total_measures": 1, "flagged_measure_ids": ["m1"]}),
        encoding="utf-8",
    )
    ops_file = stage3 / f"stage3_ops_{u2}.json"
    ops_list = [{"op": "set_pitch", "note_id": "n2", "pname": "f", "oct": 4}]
    ops_file.write_text(json.dumps(ops_list), encoding="utf-8")
    patch_plan = {"ops_by_unit": {u2: ops_list}, "per_unit_ops_files": {u2: str(ops_file)}}

    py = sys.executable
    first = initialize_and_apply_stage3_units(
        root=ROOT, python_bin=py, work_key="no08_test", unit_ids=[u1, u2],
        stage2_dir=stage2, stage3_dir=stage3, patch_plan=patch_plan,
    )
    assert first["units"][u1]["status"] == "copied_clean"
    assert first["units"][u2]["status"] == "applied"
    assert first["total_ops_applied"] == 1
    chain = verify_ledger_chain(stage3 / "editorial_ledger.jsonl")
    assert len(chain) == 1 and chain[0]["unit_id"] == u2

    # Second run is completely idempotent
    second = initialize_and_apply_stage3_units(
        root=ROOT, python_bin=py, work_key="no08_test", unit_ids=[u1, u2],
        stage2_dir=stage2, stage3_dir=stage3, patch_plan=patch_plan,
    )
    assert second["units"][u1]["status"] == "copied_clean"
    assert second["units"][u2]["status"] == "resumed"
    assert second["total_ops_applied"] == 0
    assert len(verify_ledger_chain(stage3 / "editorial_ledger.jsonl")) == 1

    hygiene = scan_stage3_hygiene(unit_ids=[u1, u2], stage2_dir=stage2, stage3_dir=stage3)
    assert hygiene["stray_controls_total"] == 1
    assert hygiene["stray_controls_by_unit"][u1][0]["tag"] == "dynam"
    assert hygiene["position_flags_total"] == 1


def test_scan_stage3_hygiene_detects_harm_and_other_omr_controls(tmp_path: Path):
    stage2 = tmp_path / "stage2"
    stage3 = tmp_path / "stage3"
    stage2.mkdir()
    stage3.mkdir()
    uid = "bsb00023111_00056"
    extra_ctrls = "\n".join([
        '<harm xml:id="b86ujzz" staff="1" tstamp="2.75">E</harm>',
        '<pedal xml:id="ped1" staff="1" tstamp="1" dir="up"/>',
        '<trill xml:id="tr1" staff="1" startid="#n1"/>',
        '<mordent xml:id="mo1" staff="1" startid="#n1"/>',
        '<turn xml:id="tu1" staff="1" startid="#n1"/>',
        '<ornam xml:id="or1" staff="1" startid="#n1"/>',
        '<arpeg xml:id="ar1" plist="#n1"/>',
        '<fing xml:id="fi1" staff="1" startid="#n1">2</fing>',
        '<tempo xml:id="te1" staff="1" tstamp="1">Allegro</tempo>',
        '<octave xml:id="oc1" staff="1" tstamp="1" dis="8" dis.place="above"/>',
        '<repeatMark xml:id="rm1" staff="1" tstamp="1" func="segno"/>',
        '<slur xml:id="sl1" staff="1" startid="#n1" endid="#n1"/>',
        '<tie xml:id="ti1" staff="1" startid="#n1" endid="#n1"/>',
        '<annot xml:id="an1" plist="#m1">editorial note</annot>',
    ])
    (stage3 / f"{uid}_stage3.mei").write_text(
        _minimal_page_mei(measure_id="m1", measure_n="12", note_id="n1", pname="a", octv="4", extra_ctrl=extra_ctrls),
        encoding="utf-8",
    )
    hygiene = scan_stage3_hygiene(unit_ids=[uid], stage2_dir=stage2, stage3_dir=stage3)
    found = hygiene["stray_controls_by_unit"][uid]
    assert hygiene["stray_controls_total"] == 11
    assert hygiene["slur_counts_by_unit"][uid] == 1
    assert {item["tag"] for item in found} == {
        "harm", "pedal", "trill", "mordent", "turn", "ornam",
        "arpeg", "fing", "tempo", "octave", "repeatMark",
    }
    harm_item = next(item for item in found if item["tag"] == "harm")
    assert harm_item == {
        "measure_n": "12",
        "measure_id": "m1",
        "tag": "harm",
        "xml_id": "b86ujzz",
        "text": "E",
    }


def test_run_subworkflow_script_executes_top_level_await(tmp_path: Path):
    script = tmp_path / "mini_wf.py"
    script.write_text(
        "import json\n"
        "vals = await parallel([1, 2], lambda x: agent(x))\n"
        "log('done')\n"
        "print(json.dumps({'sum': sum(vals), 'echo': args['tag']}))\n",
        encoding="utf-8",
    )

    async def _parallel(items, fn):
        return await asyncio.gather(*(fn(x) for x in items))

    async def _agent(x):
        return x * 10

    logs = []
    parsed, raw = asyncio.run(run_subworkflow_script(
        script,
        sub_args={"tag": "ok"},
        runtime_globals={"WORKSPACES": [str(tmp_path)], "parallel": _parallel, "agent": _agent, "log": logs.append},
    ))
    assert parsed == {"sum": 30, "echo": "ok"}
    assert logs == ["done"]
    assert parse_printed_json(["noise", raw]) == parsed


def test_process_work_workflow_chains_and_pauses_on_escalations(tmp_path: Path):
    """End-to-end test of scripts/workflows/process_work.py with stubbed sub-workflows."""
    # Build minimal workspace layout mirroring ROOT/scripts/workflows/*
    scripts_dir = tmp_path / "scripts"
    wf_dir = scripts_dir / "workflows"
    wf_dir.mkdir(parents=True)
    # Symlink real pure-stdlib helper packages + edition.toml
    (scripts_dir / "ai_editorial_loop").symlink_to(ROOT / "scripts" / "ai_editorial_loop", target_is_directory=True)
    (scripts_dir / "edition_pipeline").symlink_to(ROOT / "scripts" / "edition_pipeline", target_is_directory=True)
    (scripts_dir / "edition_cli.py").symlink_to(ROOT / "scripts" / "edition_cli.py")
    (scripts_dir / "apply_system_edits.py").symlink_to(ROOT / "scripts" / "apply_system_edits.py")
    (tmp_path / "edition.toml").symlink_to(ROOT / "edition.toml")
    if (ROOT / ".venv").is_dir():
        (tmp_path / ".venv").symlink_to(ROOT / ".venv", target_is_directory=True)

    run_dir = tmp_path / "validation" / "runs" / "no08_demo"
    stage0 = run_dir / "stage0"
    stage2 = run_dir / "stage2"
    stage3 = run_dir / "stage3"
    stage0.mkdir(parents=True)
    stage2.mkdir(parents=True)
    stage3.mkdir(parents=True)
    u1, u2 = "bsb00023111_00041", "bsb00023111_00042"
    (stage0 / "stage0_manifest.json").write_text(json.dumps({
        "pages": [
            {"bsb_image_number": 41, "bsb_stem": u1, "stage2_ready": True, "stage0_mei": str(stage0 / f"{u1}.mei"), "bundles_json": str(stage0 / "b1.json")},
            {"bsb_image_number": 42, "bsb_stem": u2, "stage2_ready": True, "stage0_mei": str(stage0 / f"{u2}.mei"), "bundles_json": str(stage0 / "b2.json")},
        ]
    }), encoding="utf-8")

    # Stub the 4 sub-workflows so we test process_work.py orchestration & handoff end-to-end
    (wf_dir / "stage2_work_repair.py").write_text(
        "import json\nfrom pathlib import Path\n"
        "out = Path(WORKSPACES[0]) / args['out_dir']\n"
        "out.mkdir(parents=True, exist_ok=True)\n"
        f"(out / '{u1}_stage2.mei').write_text('''{_minimal_page_mei(measure_id='m1', measure_n='1', note_id='n1', pname='d', octv='5')}''', encoding='utf-8')\n"
        f"(out / '{u2}_stage2.mei').write_text('''{_minimal_page_mei(measure_id='m2', measure_n='1', note_id='n2', pname='d', octv='5')}''', encoding='utf-8')\n"
        "print(json.dumps({'all_completed': True, 'all_converged': True, 'units_skipped': 0, 'stage3_packets_count': 2, 'work_report': str(out / 'stage2_work_report.json')}))\n",
        encoding="utf-8",
    )
    (wf_dir / "stage3_visual_audit.py").write_text(
        "import json\nfrom pathlib import Path\n"
        "assert args['max_systems_per_slice'] == 1\n"
        "s3 = Path(WORKSPACES[0]) / args['stage3_dir']\n"
        "s3.mkdir(parents=True, exist_ok=True)\n"
        f"(s3 / 'stage3_blind_readings.json').write_text(json.dumps(["
        f"{{'bsb_stem': '{u1}', 'page_edge_ties': {{'m1_incoming': [], 'last_bar_outgoing': ['staff 1: d5~']}}}},"
        f"{{'bsb_stem': '{u2}', 'page_edge_ties': {{'m1_incoming': ['staff 1: ~d5'], 'last_bar_outgoing': []}}}}"
        "]), encoding='utf-8')\n"
        "print(json.dumps({'mode': 'blind', 'slices_completed': 2, 'slices_resumed': 0, 'total_bars_checked': 2, 'comparison_findings': str(s3 / 'stage3_comparison_findings.json'), 'out_path': str(s3 / 'stage3_blind_readings.json')}))\n",
        encoding="utf-8",
    )
    (wf_dir / "stage3_adjudicate_findings.py").write_text(
        "import json\nfrom pathlib import Path\n"
        "s3 = Path(WORKSPACES[0]) / args['stage3_dir']\n"
        "escalations = [{'measure_id': 'm1'}] if (s3 / 'FORCE_ESCALATE').is_file() else []\n"
        "plan = {'escalations': escalations, 'ops_by_unit': {}, 'per_unit_ops_files': {}, 'proposed_ops_by_unit': {}, 'proposed_cross_page_ties': []}\n"
        "(s3 / 'stage3_patch_plan.json').write_text(json.dumps(plan), encoding='utf-8')\n"
        "print(json.dumps({'measure_groups_adjudicated': 0, 'counts_by_verdict': {}, 'counts_by_tier': {}, 'escalations': escalations, 'batches_resumed': 0}))\n",
        encoding="utf-8",
    )
    (wf_dir / "pass2_work_lyrics.py").write_text(
        "import json\nfrom pathlib import Path\n"
        "assert args['max_audit_systems'] == 2\n"
        "assert args.get('cross_page_ties') and (Path(WORKSPACES[0]) / args['cross_page_ties']).is_file()\n"
        "print(json.dumps({'status': 'verified', 'receipt': 'r.json', 'telemetry': 't.json', 'failing_systems': []}))\n",
        encoding="utf-8",
    )

    phases = []
    runtime = {
        "WORKSPACES": [str(tmp_path)],
        "agent": lambda *a, **kw: None,
        "parallel": lambda items, fn: asyncio.gather(*(fn(x) for x in items)),
        "phase": phases.append,
        "log": lambda *a: None,
    }
    proc_args = {"work_key": "no08_demo", "pages": [41, 42]}

    # 1. Escalation stops cleanly before Stage 3 apply / Pass 2
    (stage3 / "FORCE_ESCALATE").write_text("1", encoding="utf-8")
    out_esc, _ = asyncio.run(run_subworkflow_script(
        ROOT / "scripts" / "workflows" / "process_work.py",
        sub_args=proc_args,
        runtime_globals=runtime,
    ))
    assert out_esc["status"] == "needs_stage3_review"
    assert out_esc["stopped_before"] == "stage3_apply"
    assert "pass2" not in out_esc["stages"]

    # 2. Clean run chains all 5 phases, resolves cross-page tie, and invokes Pass 2 with it
    (stage3 / "FORCE_ESCALATE").unlink()
    phases.clear()
    out_ok, _ = asyncio.run(run_subworkflow_script(
        ROOT / "scripts" / "workflows" / "process_work.py",
        sub_args=proc_args,
        runtime_globals=runtime,
    ))
    assert out_ok["status"] == "completed"
    assert out_ok["stages"]["stage3_bridge"]["cross_page_ties"]["count"] == 1
    assert out_ok["stages"]["pass2"]["status"] == "verified"
    assert (stage3 / "cross_page_ties.json").is_file()
    assert (run_dir / "process_work_report.json").is_file()
    assert len(phases) == 5


def test_run_with_agent_timeout_semantics():
    class _BudgetExceeded(Exception):
        pass

    async def _fake_with_budget(fn, *, max_seconds):
        assert max_seconds == 5.0
        raise _BudgetExceeded("wall clock")

    async def _noop():
        return "ok"

    # 1. with_budget breach becomes AgentTimeoutError
    with pytest.raises(AgentTimeoutError, match="wall clock"):
        asyncio.run(run_with_agent_timeout(
            _noop, timeout_seconds=5, with_budget_fn=_fake_with_budget, budget_exceeded_cls=_BudgetExceeded,
        ))

    # 2. Outer BudgetExceeded without with_budget_fn propagates untouched
    async def _outer_budget():
        raise _BudgetExceeded("outer")

    with pytest.raises(_BudgetExceeded, match="outer"):
        asyncio.run(run_with_agent_timeout(
            _outer_budget, timeout_seconds=5, with_budget_fn=None, budget_exceeded_cls=_BudgetExceeded,
        ))

    # 3. CancelledError propagates untouched
    async def _cancelled():
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run_with_agent_timeout(
            _cancelled, timeout_seconds=5, with_budget_fn=None, budget_exceeded_cls=_BudgetExceeded,
        ))

    # 4. Fallback asyncio.wait_for converts slow coroutines to AgentTimeoutError
    async def _slow():
        await asyncio.sleep(1.0)

    with pytest.raises(AgentTimeoutError):
        asyncio.run(run_with_agent_timeout(_slow, timeout_seconds=0.02))


def test_split_and_merge_blind_slice_markdown():
    md = (
        "# Blind Stage 3 Visual Audit Packet — bsb00023111_00042 (p. 22, 5 systems, 35 measures)\n\n"
        "Mode: blind\n\n"
        "## System 2 (7 measures)\n"
        "- BSB Facsimile System PNG: `/tmp/sys02.png`\n"
        "- Incoming State: `{}`\n\n"
        + "\n\n".join(
            f"### m.{n} (`id{n}`)\n- Zoomed BSB PNG: `/tmp/m{n:03d}.png`"
            for n in range(8, 15)
        )
    )
    halves = split_blind_slice_markdown(md, max_bars=0)
    assert len(halves) == 2
    assert halves[0]["measure_ids"] == ["id8", "id9", "id10", "id11"]
    assert halves[1]["measure_ids"] == ["id12", "id13", "id14"]
    assert all("Mode: blind" in h["markdown"] and "/tmp/sys02.png" in h["markdown"] for h in halves)
    assert all("## System 2 (" in h["markdown"] for h in halves)

    chunks4 = split_blind_slice_markdown(md, max_bars=4)
    assert [len(c["measure_ids"]) for c in chunks4] == [4, 3]
    chunks3 = split_blind_slice_markdown(md, max_bars=3)
    assert [len(c["measure_ids"]) for c in chunks3] == [3, 2, 2]

    merged = merge_blind_slice_results(
        [
            {
                "bsb_stem": "bsb00023111_00042",
                "page": 22,
                "systems_audited": [2],
                "bars_checked": 4,
                "page_edge_ties": {"m1_incoming": ["staff 1"], "last_bar_outgoing": []},
                "measures": [{"measure_id": mid, "measure_n": mid[2:]} for mid in halves[0]["measure_ids"]],
                "summary": "part1",
            },
            {
                "bsb_stem": "bsb00023111_00042",
                "page": 22,
                "systems_audited": [2],
                "bars_checked": 3,
                "page_edge_ties": {"m1_incoming": [], "last_bar_outgoing": ["staff 2"]},
                "measures": [{"measure_id": mid, "measure_n": mid[2:]} for mid in halves[1]["measure_ids"]],
                "summary": "part2",
            },
        ],
        expected_measure_ids=[f"id{n}" for n in range(8, 15)],
        expected_systems=[2],
        expected_stem="bsb00023111_00042",
        expected_page=22,
    )
    assert merged["bars_checked"] == 7
    assert [m["measure_id"] for m in merged["measures"]] == [f"id{n}" for n in range(8, 15)]
    assert merged["page_edge_ties"] == {"m1_incoming": ["staff 1"], "last_bar_outgoing": ["staff 2"]}


def test_stage3a_auto_split_on_timeout_and_checkpoint_resume(tmp_path: Path):
    """Verify blind Stage 3a splits a timed-out 7-bar slice into 4+3 bars and writes a standard checkpoint."""
    stage3 = tmp_path / "stage3"
    stage3.mkdir()
    (tmp_path / "edition.toml").symlink_to(ROOT / "edition.toml")
    img_dir = tmp_path / "imgs"
    img_dir.mkdir()
    for name in ["sys02.png", *(f"m{n:03d}.png" for n in range(8, 15))]:
        (img_dir / name).write_bytes(b"PNG")
    pkt = (
        "# Blind Stage 3 Visual Audit Packet — bsb00023111_00042 (p. 22, 1 systems, 7 measures)\n\n"
        "Mode: blind\n\n"
        "## System 2 (7 measures)\n"
        f"- BSB Facsimile System PNG: `{img_dir / 'sys02.png'}`\n"
        "- Incoming State: `{}`\n\n"
        + "\n\n".join(
            f"### m.{n} (`mid{n}`)\n- Zoomed BSB PNG: `{img_dir / f'm{n:03d}.png'}`"
            for n in range(8, 15)
        )
    )
    (stage3 / "stage3_audit_packet_00042.md").write_text(pkt + "\n", encoding="utf-8")

    class _BudgetExceeded(Exception):
        pass

    seen_counts: list[int] = []

    class _Handle:
        def __init__(self, prompt: str, idx: int):
            self.prompt = prompt
            self.conversation_id = f"cid-{idx}"

        def __await__(self):
            async def _coro():
                mids = re.findall(r"^### m\.(\d+)\s*\(`([^`]+)`\)", self.prompt, flags=re.M)
                seen_counts.append(len(mids))
                return {
                    "bsb_stem": "bsb00023111_00042",
                    "page": 22,
                    "systems_audited": [2],
                    "bars_checked": len(mids),
                    "page_edge_ties": {"m1_incoming": [], "last_bar_outgoing": []},
                    "measures": [
                        {
                            "system": 2, "measure_n": mn, "measure_id": mid,
                            "staff_dsl": {"1": ["a4:breve"]}, "right_barline": None,
                            "left_barline": None, "metcon": None, "confidence": "high",
                            "doubts": [], "non_dsl_notes": [],
                        }
                        for mn, mid in mids
                    ],
                    "summary": f"ok-{len(mids)}",
                }
            return _coro().__await__()

    call_idx = [0]

    def _agent(prompt, schema=None, role=None, model=None):
        call_idx[0] += 1
        return _Handle(prompt, call_idx[0])

    async def _with_budget(fn, *, max_seconds):
        if not seen_counts:
            seen_counts.append(7)
            raise _BudgetExceeded("simulated leaf timeout on 7-bar slice")
        return await fn()

    async def _parallel(items, fn):
        return await asyncio.gather(*(fn(x) for x in items))

    runtime = {
        "WORKSPACES": [str(tmp_path)],
        "agent": _agent,
        "parallel": _parallel,
        "with_budget": _with_budget,
        "BudgetExceeded": _BudgetExceeded,
        "phase": lambda *a: None,
        "log": lambda *a: None,
    }
    sub_args = {
        "stage3_dir": "stage3",
        "pages": [42],
        "mode": "blind",
        "max_systems_per_slice": 1,
        "max_bars_per_slice": 0,
        "agent_timeout_seconds": 60,
        "auto_split_on_timeout": True,
        "resume": True,
    }
    out1, _ = asyncio.run(run_subworkflow_script(
        ROOT / "scripts" / "workflows" / "stage3_visual_audit.py",
        sub_args=sub_args,
        runtime_globals=runtime,
    ))
    assert seen_counts == [7, 4, 3]
    assert out1["total_bars_checked"] == 7
    assert out1["slices_executed"] == 1
    assert out1["slices_resumed"] == 0

    # Resuming a second time hits the merged checkpoint with ZERO agent calls!
    seen_counts.clear()
    out2, _ = asyncio.run(run_subworkflow_script(
        ROOT / "scripts" / "workflows" / "stage3_visual_audit.py",
        sub_args=sub_args,
        runtime_globals=runtime,
    ))
    assert seen_counts == []
    assert out2["slices_resumed"] == 1
    assert out2["slices_executed"] == 0


def test_neutral_line_number_ruler_is_clef_independent_and_blind_protocol_guarded(tmp_path: Path):
    import numpy as np
    from PIL import Image
    from ai_editorial_loop import notehead_geometry as ng

    # Build a synthetic single-staff scan and verify label_mode='line_number' is 100% clef-independent
    h, w = 220, 420
    img = Image.new("RGB", (w, h), (255, 255, 255))
    arr = np.asarray(img).copy()
    for k in range(5):
        y = 60 + k * 20
        arr[y - 1:y + 1, 20:400] = 20
    img = Image.fromarray(arr)
    systems = [[{"measure_id": "m1", "zone_id": "z1", "ulx": 40, "uly": 30, "lrx": 380, "lry": 190}]]
    page = ng.load_page(img, systems, detect_noteheads=False, expected_staves=1)
    c1_img = np.asarray(ng.render_staff_ruler_overlay(
        img, page, "m1", clefs_by_staff={1: ("C", 1)}, label_mode="line_number", scale=1.5,
    ))
    f4_img = np.asarray(ng.render_staff_ruler_overlay(
        img, page, "m1", clefs_by_staff={1: ("F", 4)}, label_mode="line_number", scale=1.5,
    ))
    np.testing.assert_array_equal(c1_img, f4_img)
    # Distinct blue & teal channels rendered on both left and right margins
    assert (c1_img[:, :45, 2] > c1_img[:, :45, 0]).any()
    assert (c1_img[:, -45:, 2] > c1_img[:, -45:, 0]).any()

    src = (ROOT / "scripts" / "workflows" / "stage3_visual_audit.py").read_text(encoding="utf-8")
    assert "L1" in src and "L5" in src and "ONE pass per bar" in src


def test_stage3_visual_audit_resolves_mixed_full_page_and_slice_units(tmp_path: Path):
    stage3 = tmp_path / "stage3"
    stage3.mkdir()
    img = tmp_path / "zoom.png"
    img.write_bytes(b"png")

    def _pkt(stem: str, printed: int, mid: str) -> str:
        return (
            f"# Stage 3 Blind Visual Audit Packet — `{stem}` (p. {printed}, 1 system)\n"
            f"- Mode: blind\n\n"
            f"## System 1 — Measures 1–1\n"
            f"- BSB facsimile system strip: `{img}`\n\n"
            f"### m.1 (`{mid}`)\n"
            f"- Zoomed BSB PNG: `{img}`\n"
        )

    # Full page uses 5-digit packet name; shared-page slice uses full unit_id packet name.
    (stage3 / "stage3_audit_packet_00060.md").write_text(_pkt("bsb00023111_00060", 40, "m60"), encoding="utf-8")
    (stage3 / "stage3_audit_packet_bsb00023111_00062_s1-2.md").write_text(
        _pkt("bsb00023111_00062_s1-2", 42, "m62"), encoding="utf-8"
    )

    seen_stems: list[str] = []

    def fake_agent(prompt=None, schema=None, role=None, **kwargs):
        async def _run():
            stem = "bsb00023111_00060" if "bsb00023111_00060" in prompt else "bsb00023111_00062_s1-2"
            mid = "m60" if stem == "bsb00023111_00060" else "m62"
            printed = 40 if stem == "bsb00023111_00060" else 42
            seen_stems.append(stem)
            return {
                "bsb_stem": stem,
                "page": printed,
                "systems_audited": [1],
                "bars_checked": 1,
                "measures": [{
                    "system": 1,
                    "measure_n": "1",
                    "measure_id": mid,
                    "staff_dsl": {"1": ["c5:breve"]},
                    "right_barline": None,
                    "left_barline": None,
                    "metcon": None,
                    "confidence": "high",
                    "doubts": [],
                    "non_dsl_notes": [],
                }],
                "page_edge_ties": {"m1_incoming": [], "last_bar_outgoing": []},
                "summary": "ok",
            }
        return _run()

    async def fake_parallel(items, fn):
        return [await fn(x) for x in items]

    runtime = {
        "WORKSPACES": (str(ROOT),),
        "agent": fake_agent,
        "parallel": fake_parallel,
        "phase": lambda _n: None,
        "log": lambda *_a: None,
    }
    out, _ = asyncio.run(run_subworkflow_script(
        ROOT / "scripts" / "workflows" / "stage3_visual_audit.py",
        sub_args={
            "stage3_dir": str(stage3),
            "units": [
                {"unit": "bsb00023111_00060", "page": 60},
                {"unit": "bsb00023111_00062_s1-2", "page": 62},
            ],
            "mode": "blind",
            "max_systems_per_slice": 1,
            "resume": False,
        },
        runtime_globals=runtime,
    ))
    assert seen_stems == ["bsb00023111_00060", "bsb00023111_00062_s1-2"]
    assert out["slices_completed"] == 2
    assert out["total_bars_checked"] == 2

    # A genuinely missing slice packet must still raise FileNotFoundError (never silently fall back).
    with pytest.raises(FileNotFoundError, match="stage3_audit_packet_bsb00023111_00060_s1-1.md"):
        asyncio.run(run_subworkflow_script(
            ROOT / "scripts" / "workflows" / "stage3_visual_audit.py",
            sub_args={
                "stage3_dir": str(stage3),
                "units": [{"unit": "bsb00023111_00060_s1-1", "page": 60}],
                "mode": "blind",
                "resume": False,
            },
            runtime_globals=runtime,
        ))
