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
    initialize_and_apply_stage3_units,
    parse_printed_json,
    resolve_cross_page_ties,
    run_subworkflow_script,
    scan_stage3_hygiene,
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
    """Validate deterministic cross-page tie resolver against all 7 finalized Hassler motets."""
    runs_dir = ROOT / "validation" / "runs"
    checked = 0
    for work_dir in sorted(runs_dir.glob("no0*")):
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
        assert out["ambiguous"] == [], f"{work_dir.name}: unexpected ambiguous ties {out['ambiguous']}"
        got_keys = [(t["from_page"], t["to_page"], t["staff"], t["startid"], t["endid"]) for t in out["ties"]]
        exp_keys = [(t["from_page"], t["to_page"], t["staff"], t["startid"], t["endid"]) for t in expected]
        assert got_keys == exp_keys, f"{work_dir.name}: got {got_keys} != expected {exp_keys}"
        checked += 1
    assert checked >= 7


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

    py = str(ROOT / ".venv" / "bin" / "python")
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
