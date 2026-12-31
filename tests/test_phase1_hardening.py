"""Regression tests for the Phase 1 audit contracts. All writes use isolated fixtures."""
import ast
import asyncio
import http.client
import io
import json
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import benchmark_external_vendor as vendor
import build_stage3_audit_packet as packets
import review_server
from ai_editorial_loop import pass2_lyrics_common as lyrics
from ai_editorial_loop import process_work_common as process
from ai_editorial_loop import stage3_adjudication_common as adjudicate
from edition_pipeline.fingerprints import sha256_file, sha256_json
from edition_pipeline.ledger import append_ledger_entry
from edition_pipeline.receipts import (
    build_pass2_receipt, build_stage3a_receipt, build_stage3b_receipt,
    verify_stage3a_receipt, verify_stage3b_receipt, write_receipt,
)
from edition_pipeline.site_catalog import upsert_site_work
from edition_pipeline.telemetry import enrich_telemetry_model_revisions

WORKFLOWS = ROOT / "scripts" / "workflows"
FROZEN_MOTET = ROOT / "validation" / "runs" / "no01_beati_omnes"
PAGES = [{"bsb_image_number": 41, "bsb_stem": "u1"}, {"bsb_image_number": 42, "bsb_stem": "u2"}]
TIE = {"from_page": 41, "to_page": 42, "startid": "n1", "endid": "n2", "staff": "1"}
PITCH = {"op": "set_pitch", "note_id": "n1", "pname": "d", "oct": "4"}


def write_json(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def page_mei(mid="m1", nid="n1"):
    return (
        '<mei xmlns="http://www.music-encoding.org/ns/mei"><music><body><mdiv><score><section>'
        f'<measure n="1" xml:id="{mid}"><staff n="1"><layer n="1">'
        f'<note xml:id="{nid}" pname="c" oct="4" dur="1"/>'
        '</layer></staff></measure></section></score></mdiv></body></music></mei>'
    )


def write_readings(stage3, outgoing, incoming):
    write_json(stage3 / "stage3_blind_readings.json", [
        {"bsb_stem": "u1", "page_edge_ties": {"last_bar_outgoing": outgoing}},
        {"bsb_stem": "u2", "page_edge_ties": {"m1_incoming": incoming}},
    ])


@pytest.mark.parametrize(("outgoing", "incoming", "reason"), [
    (["staff 1: tied"], [{"staff": "1", "state": "tied", "note": ""}], None),
    (["staff 1: no tie visible", "none", "not tied", "no incoming tie"], [], None),
    (["staff 1: tied"], [], "unilateral"),
    (["staff 1: no outgoing tie"], ["staff 1: tied"], "unilateral"),
    ([{"staff": "1", "state": "unclear", "note": ""}], ["staff 1: tied"], "unclear"),
    ([{"staff": "1", "state": "not_tied", "note": ""}], [], None),
])
def test_bilateral_structured_and_legacy_edge_reports(tmp_path, outgoing, incoming, reason):
    for i in (1, 2):
        (tmp_path / f"u{i}_stage3.mei").write_text(page_mei(f"m{i}", f"n{i}"))
    write_readings(tmp_path, outgoing, incoming)
    result = process.resolve_cross_page_ties(unit_records=PAGES, stage3_dir=tmp_path)
    if reason:
        assert reason in result["ambiguous"][0]["reason"]
        assert result["ties"] == []
    elif incoming:
        assert len(result["ties"]) == 1
        assert {k: result["ties"][0][k] for k in TIE} == TIE
    else:
        assert result["ties"] == result["ambiguous"] == []
    assert (tmp_path / "cross_page_ties.json").exists() == bool(result["ties"])


def test_merge_filters_interior_edges_and_preserves_structured_entries():
    first = {"staff": "1", "state": "tied", "note": "edge"}
    last = {"staff": "1", "state": "unclear", "note": "edge"}
    parts = [
        {"measures": [{"measure_id": f"m{i}"}], "page_edge_ties": {
            "m1_incoming": [first if i == 1 else "staff 2"],
            "last_bar_outgoing": [last if i == 3 else "staff 3"],
        }}
        for i in (3, 1, 2)
    ]
    merged = process.merge_blind_slice_results(
        parts, expected_measure_ids=["m1", "m2", "m3"], expected_systems=[1], expected_stem="u1", expected_page=21,
    )
    assert merged["page_edge_ties"] == {"m1_incoming": [first], "last_bar_outgoing": [last]}


@pytest.mark.parametrize("decision", [[], {"ties": [], "reviewed": True}, [TIE], {"ties": [TIE], "reviewed": True}])
def test_editor_ties_are_authoritative_and_never_touched(tmp_path, decision):
    path = write_json(tmp_path / "tie_decisions.json", decision)
    existing = write_json(tmp_path / "cross_page_ties.json", [dict(TIE, note="previously settled")])
    before = path.read_bytes(), existing.read_bytes()
    adjudicate.aggregate_adjudications([], batches=[], total_input_findings=0, stage3_dir=tmp_path,
                                     root=tmp_path, audited_stems=["bsb00023111_00041"])
    result = process.resolve_cross_page_ties(unit_records=PAGES, stage3_dir=tmp_path)
    assert result["source"] == "tie_decisions"
    assert result["ties"] == (decision["ties"] if isinstance(decision, dict) else decision)
    assert result["ambiguous"] == []
    assert (path.read_bytes(), existing.read_bytes()) == before


def test_preserve_existing_ties_and_supersede_only_identical_endpoints(tmp_path):
    other = dict(TIE, startid="other1", endid="other2", staff="2")
    path = write_json(tmp_path / "cross_page_ties.json", [TIE, other])
    op = {"op": "add_cross_page_tie", **TIE, "note": "accepted replacement"}
    result = aggregate(tmp_path, {"ops": [op]}, work_pages=[41, 42])
    assert result["cross_page_ties"] == [{k: v for k, v in op.items() if k != "op"}, other]
    assert json.loads(path.read_bytes()) == result["cross_page_ties"]
    write_json(path, [])
    adjudicate.aggregate_adjudications([], batches=[], total_input_findings=0, stage3_dir=tmp_path, root=tmp_path)
    assert json.loads(path.read_bytes()) == []


def aggregate(tmp_path, decision, meta=None, **options):
    item = {"measure_id": "m1", "measure_n": "1", "system": 1, **(meta or {})}
    batch = {"stem": "u1", "measures": [item]}
    record = {"measure_id": "m1", "measure_n": "1", "system": 1, "verdict": "confirmed",
              "confidence": "high", "evidence": "Confirmed at the crop", **decision}
    return adjudicate.aggregate_adjudications(
        [{"stem": "u1", "decisions": [record]}], batches=[batch], total_input_findings=1,
        stage3_dir=tmp_path, root=tmp_path, **options,
    )


@pytest.mark.parametrize("hash_field", ["plan_sha256", "readings_sha256", "evidence_sha256"])
@pytest.mark.parametrize("disposition", ["keep_stage2", "waived", "apply_proposed", "custom_ops"])
def test_decisions_bind_content_and_apply_only_valid_resolutions(tmp_path, hash_field, disposition):
    meta = {"stage2_reading": {"pitch": "c4"}, "stage3a_reading": {"pitch": "d4"}}
    aggregate(tmp_path, {"confidence": "low", "ops": [PITCH]}, meta)
    path = tmp_path / "stage3_patch_plan.json"
    plan = json.loads(path.read_bytes())
    item, = plan["review_items"]
    decision = {"stem": "u1", "measure_id": "m1", hash_field: item[hash_field], "disposition": disposition}
    custom = dict(PITCH, pname="e")
    if disposition == "custom_ops":
        decision["ops"] = [custom]
    write_json(tmp_path / "decisions.json", {"decisions": [decision]})
    assert process.stage3_has_pending_review(plan, stage3_dir=tmp_path) == (False, [])
    effective = process.apply_stage3_editor_decisions(plan, stage3_dir=tmp_path)
    expected = {"apply_proposed": [PITCH], "custom_ops": [custom]}.get(disposition, [])
    assert effective["ops_by_unit"].get("u1", []) == expected
    assert json.loads(path.read_bytes()) == plan
    aggregate(tmp_path, {"confidence": "low", "ops": [PITCH]}, {**meta, "stage2_reading": {"pitch": "e4"}})
    changed = json.loads(path.read_bytes())
    pending, reasons = process.stage3_has_pending_review(changed, stage3_dir=tmp_path)
    assert pending and "Stale" in reasons[0]
    assert process.apply_stage3_editor_decisions(changed, stage3_dir=tmp_path)["ops_by_unit"] == {}


def test_editor_can_accept_proposed_cross_page_tie(tmp_path):
    aggregate(tmp_path, {"confidence": "low", "ops": [{"op": "add_cross_page_tie", **TIE}]}, work_pages=[41, 42])
    plan = json.loads((tmp_path / "stage3_patch_plan.json").read_bytes())
    write_json(tmp_path / "decisions.json", [{
        "stem": "u1", "measure_id": "m1", "plan_sha256": sha256_json(plan), "disposition": "apply_proposed",
    }])
    assert process.stage3_has_pending_review(plan, stage3_dir=tmp_path) == (False, [])
    effective = process.apply_stage3_editor_decisions(plan, stage3_dir=tmp_path)
    output = process.resolve_cross_page_ties(unit_records=PAGES, stage3_dir=tmp_path,
                                            editor_ties=effective["editor_cross_page_ties"])
    assert output["ties"] == [TIE]
    assert not (tmp_path / "cross_page_ties.json").exists()


def test_refuse_divergent_stage3_mei_and_stale_ops_before_applying(tmp_path, monkeypatch):
    stage2, stage3 = tmp_path / "stage2", tmp_path / "stage3"
    stage2.mkdir()
    stage3.mkdir()
    base = stage2 / "u1_stage2.mei"
    base.write_text(page_mei())
    target = stage3 / "u1_stage3.mei"
    target.write_text("manual edit")
    settings = dict(root=tmp_path, python_bin="python", work_key="work", unit_ids=["u1"],
                    stage2_dir=stage2, stage3_dir=stage3)
    with pytest.raises(RuntimeError, match="divergent unledgered"):
        process.initialize_and_apply_stage3_units(**settings, patch_plan={})
    assert target.read_text() == "manual edit"
    process.initialize_and_apply_stage3_units(**settings, patch_plan={}, allow_overwrite_divergent=True)
    assert target.read_bytes() == base.read_bytes()
    ops_path = write_json(stage3 / "stage3_ops_u1.json", {"stem": "u1", "ops": [dict(PITCH, oct=4)]})
    calls = []
    monkeypatch.setattr(process.subprocess, "run", lambda *a, **k: calls.append(a) or SimpleNamespace(returncode=0))
    plan = {"ops_by_unit": {"u1": [PITCH]}}
    with pytest.raises(RuntimeError, match="differs from the Stage 3 patch plan"):
        process.initialize_and_apply_stage3_units(**settings, patch_plan=plan)
    assert not calls
    write_json(ops_path, {"ops": [dict(reversed(list(PITCH.items())))], "stem": "u1"})
    assert process.initialize_and_apply_stage3_units(**settings, patch_plan=plan)["total_ops_applied"] == 1
    assert len(calls) == 1


def test_explicit_stage3b_findings_still_verify_receipt_and_mtime(tmp_path):
    readings = write_json(tmp_path / "stage3_blind_readings.json", [])
    comparison = write_json(tmp_path / "stage3_comparison_findings.json", [])
    receipt_path = tmp_path / "stage3a_audit_receipt.json"

    def select():
        return adjudicate.select_stage3_findings_json(
            tmp_path, root=tmp_path, findings_json=comparison.name,
        )

    assert select() == comparison.name
    write_json(receipt_path, {})
    with pytest.raises(ValueError, match="receipt failed verification"):
        select()
    write_receipt(receipt_path, build_stage3a_receipt(
        root=tmp_path, artifacts={"readings": readings, "findings": comparison}, context={"mode": "blind"},
    ))
    os.utime(comparison, ns=(1, 1))
    with pytest.raises(ValueError, match="older than"):
        select()
    os.utime(comparison, ns=(readings.stat().st_mtime_ns,) * 2)
    assert select() == comparison.name


def test_parse_bool_and_resolve_model_revision():
    for value in (True, "true", "1", " YES "):
        assert process.parse_bool_arg({"flag": value}, "flag", False) is True
    for value in (False, "false", "0", "no"):
        assert process.parse_bool_arg({"flag": value}, "flag", True) is False
    assert process.parse_bool_arg({}, "flag", True) is True
    for value in (1, 0, None, "true-ish", [], ""):
        with pytest.raises(ValueError, match="flag"):
            process.parse_bool_arg({"flag": value}, "flag", False)
    lookups = []

    def cost(conversation):
        lookups.append(conversation)
        return {"models": ["gemini-4-neon-xhigh"]}

    assert process.resolve_model_revision("inherit", " revision ", cost_runner=cost) == "revision"
    assert process.resolve_model_revision("inherit", cost_runner=cost) is None
    assert process.resolve_model_revision("pro", parent_conversation_id="cid") is None
    assert process.resolve_model_revision("inherit", parent_conversation_id="cid", cost_runner=cost) == "gemini-4-neon-xhigh"
    assert lookups == ["cid"]

    def missing(_):
        raise OSError("unavailable")

    assert process.resolve_model_revision("inherit", parent_conversation_id="cid", cost_runner=missing) is None


def test_only_leaf_budget_boundary_becomes_timeout():
    class BudgetExceeded(Exception):
        pass

    inner = BudgetExceeded("outer token budget")
    boundary = BudgetExceeded("leaf timer")

    async def run():
        raise inner

    async def budget(fn, *, max_seconds, max_tokens):
        assert (max_seconds, max_tokens) == (30, 2000)
        return await fn()

    with pytest.raises(BudgetExceeded) as error:
        asyncio.run(process.run_with_agent_timeout(run, timeout_seconds=30, budget_exceeded_cls=BudgetExceeded,
                                                   with_budget_fn=budget, max_call_tokens=2000))
    assert error.value is inner

    async def timeout(fn, *, max_seconds):
        raise boundary

    with pytest.raises(process.AgentTimeoutError) as error:
        asyncio.run(process.run_with_agent_timeout(run, timeout_seconds=30, budget_exceeded_cls=BudgetExceeded,
                                                   with_budget_fn=timeout, max_call_tokens=2000))
    assert error.value.__cause__ is boundary
    assert str(error.value) == "Agent exceeded wall-clock timeout (30s): leaf timer"


def workspace(path):
    path.mkdir(exist_ok=True)
    (path / "edition.toml").symlink_to(ROOT / "edition.toml")
    return path


async def parallel(items, worker):
    return await asyncio.gather(*(worker(item) for item in items))


def runtime(root, agent, **others):
    return dict(WORKSPACES=[str(root)], agent=agent, parallel=parallel,
                phase=lambda _: None, log=lambda _: None, **others)


def pass2_env(root, agent, **settings):
    env = runtime(root, agent)
    env["args"] = {"work_key": "test", "stage0_dir": "s0", "stage3_dir": "s3", "out_dir": "p2", **settings}
    tree = ast.parse((WORKFLOWS / "pass2_work_lyrics.py").read_text())
    tree.body.pop()
    exec(compile(tree, "pass2_work_lyrics.py", "exec"), env)
    return env


def run_agent(env, image, validate):
    return asyncio.run(env["agent_call"](
        "u1", "1", "audit", f"Inspect {image}", "Stand alone", {}, "inherit", "pass2_audit", [str(image)], validate,
    ))


def test_pass2_awaitable_dispatch_failure_diagnostics_and_portable_revision_key(tmp_path):
    root = workspace(tmp_path / "first")
    images = root / "images"
    images.mkdir()
    image = images / "crop.png"
    image.write_bytes(b"fixture")
    dispatched = []

    async def once(prompt, **options):
        dispatched.append((prompt, options["model"]))
        return {"result": "example"}

    env = pass2_env(root, once)

    def fail(_):
        raise ValueError("invalid answer")

    assert run_agent(env, image, fail)[1] == "invalid answer"
    attempt = json.loads((root / "p2" / "attempts" / "u1_1_audit_1.json").read_bytes())
    assert attempt["raw_result"] == {"result": "example"}
    assert attempt["error_class"] == attempt["telemetry"]["error_class"] == "ValueError"
    assert attempt["error_message"] == env["calls"][-1]["error_message"] == "invalid answer"
    assert len(dispatched) == 1 and dispatched[0][0].startswith("Stand alone\n\nInspect ")

    def scheduled(prompt, **options):
        return asyncio.create_task(once(prompt, **options))

    env["agent"] = scheduled
    assert run_agent(env, image, lambda _: None)[1] is None
    assert len(dispatched) == 2

    moved = tmp_path / "moved"
    root.rename(moved)
    moved_image = moved / image.relative_to(root)
    moved_env = pass2_env(moved, once)
    assert run_agent(moved_env, moved_image, lambda _: None)[1] is None
    assert len(dispatched) == 2
    assert moved_env["calls"][0]["status"] == "resumed"

    for revision in ("gemini-4-neon-xhigh", "another-revision"):
        changed_env = pass2_env(moved, once, model_revision=revision)
        assert run_agent(changed_env, moved_image, lambda _: None)[1] is None
        assert changed_env["calls"][0]["model_revision"] == revision
        assert dispatched[-1][1] == "inherit"
    assert len(dispatched) == 4


def lyric_bundle(unit="u1", system=1):
    return {
        "unit_id": unit, "system": system, "facs_system_png": "system.png", "verovio_system_png": "before.png",
        "measures": [{"measure_id": "m1", "measure_n": "1", "facs_measure_png": "measure.png",
                      "staves": [{"staff_n": "1", "role": "Cantus", "layers": [{"layer_n": "1", "notes": [{
                          "note_id": "n1", "pitch": "c4", "dur": "1", "dots": 0, "onset": "0",
                          "tie_in": True, "tie_out": False, "after_rest": True,
                          "existing_syl": [{"verse_n": "1", "text": "a", "wordpos": "s", "con": None}],
                      }]}]}]}],
    }


def test_pass2_prompts_keep_anchors_and_images_in_compact_tables():
    bundle = lyric_bundle()
    prompt = lyrics.build_pass2_round1_prompt(bundle, work_context="UNIQUE CONTEXT")
    assert '"facs_measure_png":"measure.png"' in prompt
    assert '"verovio_system_png":"before.png"' in prompt
    assert '"facs_system_png":"system.png"' in prompt
    assert 'n1\tc4\t1\t0\t0\ttie_in,after_rest\t[{"verse_n":"1","text":"a","wordpos":"s","con":null}]' in prompt
    assert '"note_id":' not in prompt
    retry = lyrics.build_pass2_retry_prompt(dict(bundle, work_context="UNIQUE CONTEXT"), [], 2)
    assert retry.count("UNIQUE CONTEXT") == 1
    assert '"work_context":' not in retry
    ops = lyrics.flatten_system_lyrics_to_ops({"measures": [{"syllables": [
        {"note_id": "n1", "text": "a", "wordpos": "i", "con": None, "fontstyle": "normal"},
        {"note_id": "n2", "text": "b", "wordpos": "t", "con": "d", "fontstyle": ""},
    ]}]})
    assert [op["con"] for op in ops] == ["d", None]
    assert all("fontstyle" not in op for op in ops)


@pytest.mark.parametrize("eventual_success", [True, False])
def test_pass2_audit_images_inconsistent_retry_and_normalized_checkpoint(tmp_path, eventual_success):
    root = workspace(tmp_path)
    for name in ("system.png", "after.png"):
        (root / name).write_bytes(b"img")
    mei = root / "u1.mei"
    mei.write_text(page_mei())
    prompts = []
    lyric_op = {"op": "set_syl", "note_id": "n1", "text": "a", "wordpos": "i", "con": None, "fontstyle": ""}
    raw_ops = [lyric_op]

    async def agent(prompt, **_):
        prompts.append(prompt)
        return {"unit_id": "u1", "systems_audited": [1], "findings": [{"note_id": "n1"}],
                "verified_clean": len(prompts) == 1 or not eventual_success, "ops": raw_ops, "summary": ""}

    env = pass2_env(root, agent, commit_ledger=True)
    bundles = {"u1": [lyric_bundle()]}
    reports = {"u1": {"mei": str(mei), "output_sha256": "digest",
                      "gate": {"warnings": [], "verovio": {"systems": [{"system": 1, "png": "after.png"}]}}}}
    stitched = {"warnings": [], "reconstructed_text": {}, "blocking_errors": []}
    applied = []
    committed = []
    env.update(
        apply=lambda unit, ops, **_: applied.extend(ops) or {"gate": {"passed": True}},
        stitch=lambda **_: stitched,
        commit_pages=lambda reports, ops, units, stage: committed.extend(ops["u1"]),
    )
    _, review, failed = asyncio.run(env["audit"](bundles, reports, stitched, ["u1"]))
    assert len(prompts) == 2 and "verified_clean is inconsistent" in prompts[1]
    assert all("before.png" not in prompt and "measure.png" not in prompt for prompt in prompts)
    assert all('"facs_system_png":"system.png"' in prompt and '"verovio_with_lyrics":"after.png"' in prompt
               for prompt in prompts)
    assert "verovio_system_png" in bundles["u1"][0]
    assert env["calls"][0]["status"] == "error"
    if eventual_success:
        assert not review and not failed
        assert applied == committed == [{**{k: v for k, v in lyric_op.items() if k != "fontstyle"}, "con": "d"}]
        cached, = list((root / "p2" / "checkpoints").glob("*.json"))
        assert json.loads(cached.read_bytes())["result"]["ops"] == applied
    else:
        assert review and failed[0]["systems"] == [1]
        assert not applied and not committed
        assert len(list((root / "p2" / "attempts").glob("*.json"))) == 2


def test_pass2_missing_lyrics_retries_only_the_failing_systems():
    error = {"check": "lyrics_missing"}
    bundles = {"u1": [lyric_bundle(system=1), lyric_bundle(system=2)]}
    reports = {"u1": {"gate": {"blocking_errors": [error]}}}
    stitched = {"blocking_errors": [dict(error, unit_id="u1")]}
    env = pass2_env(ROOT, lambda *_: None)
    find = env["retry_findings"]
    assert set(find(reports, stitched, bundles, {("u1", 2): "timeout"})) == {("u1", 2)}
    assert set(find(reports, stitched, bundles, {})) == {("u1", 1), ("u1", 2)}


def test_pass2_resume_checks_verified_ledger_ancestry_and_page_units(tmp_path):
    env = pass2_env(workspace(tmp_path), lambda *_: None)
    ledger = tmp_path / "ledger.jsonl"

    def append(unit):
        return append_ledger_entry(ledger, work_key="work", unit_id=unit, target_scope="page",
                                   stage="stage3b_adjudication", classification="confirmed", author="test",
                                   expected_input_sha256="a" * 64, output_sha256="b" * 64, ops=[PITCH])

    head = append("u1")["entry_sha256"]
    receipt = {"units": ["u1"], "ledger_head_sha256": head}
    append("u2")
    assert env["ledger_allows_resume"](ledger, receipt)
    assert not env["ledger_allows_resume"](ledger, dict(receipt, ledger_head_sha256="c" * 64))
    append("u1")
    assert not env["ledger_allows_resume"](ledger, receipt)
    ledger.write_text(ledger.read_text().replace("\"author\": \"test\"", "\"author\": \"tampered\""))
    with pytest.raises(RuntimeError, match="hash mismatch"):
        env["ledger_allows_resume"](ledger, receipt)


def test_blind_packets_strip_stage2_state_and_fall_back_to_unruled(tmp_path):
    bundle = {"system": 1, "measure_count": 1, "incoming_state": {"clefs": {"1": "C1"}, "meter": "4/4"},
              "kritische_bemerkungen": ["edition remark"], "crops": {"facs_system_png": "sys.png"},
              "measures": [{"measure_id": "m1", "measure_n": "1", "crops": {
                  "facs_measure_png": "facs_ruler/page_ruler_001.png", "facs_measure_unruled_png": "unruled.png",
                  "facs_measure_line_ruler_png": str(tmp_path / "missing_line_ruler_001.png"),
              }}]}
    bundles = write_json(tmp_path / "bundles.json", [bundle])
    write_json(tmp_path / "u1_stage2_report.json", {"page": 41, "final_summary": {"bundles_json": str(bundles)}})
    with pytest.raises(ValueError, match="pitch rulers"):
        packets.build_audit_packet(None, tmp_path, tmp_path, unit="u1", ruler_mode="pitch")
    output = packets.build_audit_packet(None, tmp_path, tmp_path, unit="u1", ruler_mode="line_numbers")
    text = output.read_text()
    assert "unruled.png" in text and '"meter": "4/4"' in text
    assert all(x not in text for x in ("clefs", "Kritische Bemerkungen", "facs_ruler", "missing_line_ruler"))
    for forbidden in ('- Incoming State: `{"clefs":{}}`', '- Incoming State: `{\n"clefs":{}\n}`',
                      "- Kritische Bemerkungen: `x`",
                      "- Zoomed BSB PNG: `facs_ruler/x.png`", "- Zoomed BSB PNG: `x_ruler_001.png`"):
        with pytest.raises(ValueError):
            packets.validate_blind_audit_packet("Mode: blind\n" + forbidden)
    packets.validate_blind_audit_packet("Mode: blind\n- Zoomed BSB PNG: `x_line_ruler_001.png`")
    bundle["measures"][0]["crops"].pop("facs_measure_unruled_png")
    write_json(bundles, [bundle])
    with pytest.raises(ValueError, match="unruled facsimile"):
        packets.build_audit_packet(None, tmp_path, tmp_path, unit="u1")


def test_line_ruler_skips_a_system_with_wrong_detected_staff_count(tmp_path, monkeypatch):
    from PIL import Image
    from ai_editorial_loop import notehead_geometry as geometry

    image = tmp_path / "page.png"
    Image.new("RGB", (10, 10)).save(image)
    zones = [[{"measure_id": "m1", "ulx": 0, "lrx": 5, "uly": 0, "lry": 5}]]
    system = SimpleNamespace(staves=[object()])
    monkeypatch.setattr(geometry, "plan_page_ruler_clefs", lambda _: {"m1": ({1: ("C", 1), 2: ("F", 3)}, [])})

    def load_page(*_, expected_staves, **kwargs):
        assert expected_staves == 2
        return SimpleNamespace(systems=[system], system_for_measure=lambda _: (system, None))

    monkeypatch.setattr(geometry, "load_page", load_page)
    monkeypatch.setattr(geometry, "render_staff_ruler_overlay", lambda *_, **kw: pytest.fail("staff count mismatch"))
    report = geometry.render_page_staff_ruler_crops(image, tmp_path / "source.mei", zones, tmp_path / "rulers",
                                                   label_mode="line_number")
    assert report["expected_staves"] == 2
    assert report["staff_count_mismatches"] == [report["measure_errors"]["m1"]]
    assert report["fallback_measure_ids"] == ["m1"]
    assert report["measure_pngs"] == {}


def test_stage3b_blind_crops_and_batch_specific_clef_landmarks(tmp_path):
    line = tmp_path / "line_rulers" / "u1" / "u1_line_ruler_001.png"
    line.parent.mkdir(parents=True)
    line.touch()
    meta = {"measure_id": "m1", "measure_n": "1", "system": 1, "clefs_entering": {"1": "G2", "2": "C4", "3": "F4"},
            "facs_measure_png": "pitch.png", "facs_measure_unruled_png": "plain.png"}
    bundle = {"u1": {"by_mid": {"m1": meta}, "ordered": [meta]}}
    audit = [{"bsb_stem": "u1", "findings": [{"measure_id": "m1", "category": "pitch"}]}]

    def prompt():
        batches, _ = adjudicate.build_adjudication_batches(audit, bundle, mode="blind_comparison", stage3_dir=tmp_path)
        return adjudicate.build_adjudication_prompt(batches[0], "context")

    value = prompt()
    assert str(line) in value
    assert all(f"{clef} lines" in value for clef in ("G2", "C4", "F4"))
    assert all(f"{clef} lines" not in value for clef in ("C1", "C2", "C3", "F3"))
    assert set(adjudicate.CLEF_LANDMARKS) == {"G2", "C1", "C2", "C3", "C4", "F3", "F4"}
    meta["facs_measure_line_ruler_png"] = "bundle-line.png"
    assert "bundle-line.png" in prompt()
    meta.pop("facs_measure_line_ruler_png")
    line.unlink()
    assert "plain.png" in prompt()


@pytest.mark.parametrize(("proposed", "confidence", "tier", "reason"), [
    ("d4:1", "high", "accepted", None),
    ("d4:1", "medium", "proposed", "medium_confidence_custom_reading"),
    ("d4:2 d4:2", "high", "proposed", "replace_measure_dsl_would_drop_non_dsl_controls"),
    ("d#4:1", "high", "proposed", "replace_measure_dsl_would_drop_non_dsl_controls"),
    ("d4:1@fermata", "high", "proposed", "replace_measure_dsl_would_drop_non_dsl_controls"),
])
def test_stage3b_surgical_pitch_retains_non_dsl_controls(tmp_path, proposed, confidence, tier, reason):
    mei = tmp_path / "u1_stage2.mei"
    mei.write_text(page_mei().replace("</staff></measure>", '</staff><slur startid="#n1" endid="#n1"/></measure>'))
    meta = {"stage2_has_non_dsl_controls": True, "stage2_non_dsl_controls": [{"tag": "slur"}],
            "stage2_mei": str(mei)}
    result = aggregate(tmp_path, {
        "chosen_reading": "custom", "custom_staff_dsl": {"1": [proposed]}, "confidence": confidence,
    }, meta, mode="blind_comparison")
    assert result["counts_by_tier"][tier] == 1
    if reason:
        assert result["escalations"][0]["escalation_reason"] == reason
    if tier == "accepted":
        assert result["ops_by_unit"] == {"u1": [PITCH]}
        from ai_editorial_loop.patch_ops import apply_patch_ops

        patched, _ = apply_patch_ops(ET.parse(mei).getroot(), result["ops_by_unit"]["u1"])
        assert patched.find(".//{*}note").get("pname") == "d"
        assert patched.find(".//{*}slur").attrib == {"startid": "#n1", "endid": "#n1"}


def write_audit_packet(root, count):
    stage3 = root / "s3"
    stage3.mkdir()
    (stage3 / "stage3_audit_packet_00041.md").write_text(
        f"# Packet\nMode: blind\n\n## System 1 ({count} measures)\n\n"
        + "\n".join(f"### m.{i} (`m{i}`)" for i in range(1, count + 1)),
    )
    return stage3


def audit_payload(prompt):
    ids = re.findall(r"^### m\.\d+ \(`([^`]+)`\)", prompt, re.M)
    return {
        "bsb_stem": "bsb00023111_00041", "page": 21, "systems_audited": [1], "bars_checked": len(ids),
        "measures": [{"measure_id": mid} for mid in ids], "summary": "",
        "page_edge_ties": {"m1_incoming": [], "last_bar_outgoing": []},
    }


def run_stage3a(root, agent, settings=None, **extra_runtime):
    return asyncio.run(process.run_subworkflow_script(
        WORKFLOWS / "stage3_visual_audit.py", sub_args={"stage3_dir": "s3", "pages": [41], **(settings or {})},
        runtime_globals=runtime(root, agent, **extra_runtime),
    ))[0]


@pytest.mark.parametrize(("field", "replacement", "message"), [
    ("measures", [{"measure_id": "m2"}, {"measure_id": "m1"}], "measure_ids"),
    ("measures", [{"measure_id": "m1"}, {"measure_id": "m1"}], "measure_ids"),
    ("measures", [{"measure_id": "m1"}, {"measure_id": "m2"}, {"measure_id": "m3"}], "measure_ids"),
    ("bars_checked", 3, "bars_checked"),
    ("page", 22, "printed page"),
])
def test_stage3a_rejects_invalid_slice_coverage(tmp_path, field, replacement, message):
    root = workspace(tmp_path)
    stage3 = write_audit_packet(root, 2)

    async def invalid(prompt, **_):
        return {**audit_payload(prompt), field: replacement}

    with pytest.raises(RuntimeError, match=message):
        run_stage3a(root, invalid)
    attempts = json.loads((stage3 / "stage3a_attempts.json").read_bytes())
    assert message in attempts["calls"][0]["error_message"]
    assert not (stage3 / "stage3a_audit_receipt.json").exists()


def test_stage3a_reuses_subslice_after_failed_sibling_and_invalidates_on_model_or_slice_change(tmp_path):
    root = workspace(tmp_path)
    stage3 = write_audit_packet(root, 6)
    calls = []
    fail = True

    async def agent(prompt, **options):
        assert options["model"] == "inherit"
        result = audit_payload(prompt)
        first = result["measures"][0]["measure_id"]
        calls.append(first)
        if first == "m4" and fail:
            raise ValueError("second slice failed")
        return result

    with pytest.raises(ValueError, match="second slice failed"):
        run_stage3a(root, agent)
    assert calls == ["m1", "m4"]
    checkpoints = stage3 / "checkpoints" / "stage3a"
    sub, = list((checkpoints / "subslices").glob("*.json"))
    fingerprint = json.loads(sub.read_bytes())["fingerprint"]["parent"]
    assert fingerprint["model_revision"] is None
    assert (fingerprint["max_bars_per_slice"], fingerprint["min_split_bars"]) == (4, 2)
    attempts = json.loads((stage3 / "stage3a_attempts.json").read_bytes())
    assert [r["status"] for r in attempts["calls"]] == ["ok", "error"]
    fail = False
    calls.clear()
    assert run_stage3a(root, agent)["total_bars_checked"] == 6
    assert calls == ["m4"]
    calls.clear()
    assert run_stage3a(root, agent)["slices_resumed"] == 1
    assert calls == []
    run_stage3a(root, agent, {"model_revision": "new revision"})
    assert calls == ["m1", "m4"]
    calls.clear()
    run_stage3a(root, agent, {"model_revision": "new revision", "min_split_bars": 3})
    assert calls == ["m1", "m4"]


def test_stage3a_terminal_timeout_retries_and_writes_open_items(tmp_path):
    root = workspace(tmp_path)
    stage3 = write_audit_packet(root, 2)
    budgets = []

    class BudgetExceeded(Exception):
        pass

    async def budget(_, *, max_seconds, max_tokens):
        budgets.append((max_seconds, max_tokens))
        raise BudgetExceeded("leaf timeout")

    def no_dispatch(*_, **_options):
        pytest.fail("the timeout boundary owns this error")

    result = run_stage3a(root, no_dispatch, {"escalate_terminal_timeout": "yes", "max_call_tokens": 1500},
                         with_budget=budget, BudgetExceeded=BudgetExceeded)
    assert budgets == [(600, 1500), (600, 1500)]
    item, = result["open_items"]
    assert item["measure_ids"] == ["m1", "m2"] and item["attempts"] == 2
    assert json.loads((stage3 / "stage3a_open_items.json").read_bytes()) == [item]
    assert not (stage3 / "stage3_blind_readings.json").exists()
    assert not (stage3 / "stage3a_audit_receipt.json").exists()


def test_process_work_passes_mode_and_reviewed_empty_ties_and_pauses_for_open_items(tmp_path, monkeypatch):
    root = workspace(tmp_path)
    for name in ("s0", "s2", "s3"):
        (root / name).mkdir()
    pages = [{"bsb_image_number": 41, "bsb_stem": "bsb00023111_00041", "stage2_ready": True,
              "stage0_mei": "stage0.mei", "bundles_json": "bundles.json"}]
    write_json(root / "s0" / "stage0_manifest.json", {"pages": pages})
    (root / "s2" / "bsb00023111_00041_stage2.mei").write_text(page_mei())
    write_json(root / "s3" / "cross_page_ties.json", [TIE])
    write_json(root / "s3" / "stage3_patch_plan.json", {})
    reached = []
    timed_out = False
    run_workflow = process.run_subworkflow_script

    async def child(path, *, sub_args, runtime_globals):
        reached.append(path.stem)
        assert sub_args["model_revision"] == "concrete"
        assert sub_args["model"] == "inherit"
        if path.stem == "stage2_work_repair":
            assert sub_args["stage3a_mode"] == "anchored"
            return {"all_completed": True}, ""
        if path.stem == "stage3_visual_audit":
            assert sub_args["mode"] == "anchored"
            assert sub_args["escalate_terminal_timeout"] is True
            return {"open_items": [{"reason": "timeout"}]} if timed_out else {}, ""
        if path.stem == "stage3_adjudicate_findings":
            assert sub_args["max_bars_per_slice"] == 0
        if path.stem == "pass2_work_lyrics":
            assert sub_args["cross_page_ties"] == []
            return {"status": "verified"}, ""
        return {}, ""

    monkeypatch.setattr(process, "run_subworkflow_script", child)
    settings = {"work_key": "test", "run_dir": ".", "stage0_dir": "s0", "stage2_dir": "s2", "stage3_dir": "s3",
                "stage3a_mode": "anchored", "cross_page_ties": [], "model_revision": "concrete"}

    def process_work():
        return asyncio.run(run_workflow(WORKFLOWS / "process_work.py", sub_args=settings,
                                        runtime_globals=runtime(root, lambda *_: None)))[0]

    assert process_work()["stages"]["stage3_bridge"]["cross_page_ties"]["source"] == "arg"
    assert reached[-1] == "pass2_work_lyrics"
    reached.clear()
    timed_out = True
    result = process_work()
    assert result["status"] == "needs_stage3_review" and result["stopped_before"] == "stage3b"
    assert reached == ["stage2_work_repair", "stage3_visual_audit"]


def test_site_catalog_upsert_handles_missing_format_version(tmp_path):
    path = write_json(tmp_path / "works.json", {"works": []})
    assert upsert_site_work(path, work_key="example", work_id="example", label="Example",
                            composer="Composer", title="Title", catalogue="1", printed_from="1", printed_to="2",
                            staff_roles={"1": "Cantus"}) == "insert"
    updated = json.loads(path.read_bytes())
    assert updated["format_version"] == 1 and updated["works"][0]["key"] == "example"


def test_review_server_rejects_non_loopback_and_wrong_port_host(tmp_path):
    (tmp_path / "index.html").write_text("loopback review")
    store = review_server.ReviewStateStore(tmp_path / "state.json")

    class Transport:
        def __init__(self, request):
            self.request = request
            self.response = io.BytesIO()

        def makefile(self, *_):
            return io.BytesIO(self.request)

        def sendall(self, data):
            self.response.write(data)

    def request(method, host):
        message = f"{method} /index.html HTTP/1.1\r\nHost: {host}\r\n\r\n"
        transport = Transport(message.encode("ascii"))
        review_server.ReviewRequestHandler(transport, ("127.0.0.1", 0), SimpleNamespace(server_port=8000),
                                           root=tmp_path, store=store)
        response = http.client.HTTPResponse(Transport(transport.response.getvalue()), method=method)
        response.begin()
        return response.status, response.read()

    for method in ("GET", "HEAD", "POST", "DELETE"):
        assert request(method, "attacker.invalid")[0] == 403
    assert request("GET", "localhost:1")[0] == 403
    for host in ("localhost", "127.0.0.1", "[::1]", "[::1]:8000"):
        assert request("GET", host) == (200, b"loopback review")


def test_vendor_binds_only_auth_from_codex_home_and_rejects_repo_workdir(tmp_path):
    home = tmp_path / "codex-home"
    home.mkdir()
    (home / "auth.json").touch()
    work = tmp_path / "isolated"
    work.mkdir()

    def command(workdir):
        return vendor.build_bwrap_codex_command(
            workdir=workdir, images=[], schema_path=work / "schema.json", out_path=work / "out.json",
            model=None, codex_bin="/usr/bin/codex", codex_home=home,
        )

    cmd = command(work)
    assert "--clearenv" in cmd and "--unshare-pid" in cmd
    assert [item for item in cmd if str(home) in item] == [str(home / "auth.json")]
    offset = cmd.index("/codex_home/auth.json")
    assert cmd[offset - 2:offset] == ["--ro-bind-try", str(home / "auth.json")]
    assert any(cmd[i:i + 2] == ["--tmpfs", "/codex_home"] for i in range(len(cmd)))
    assert any(cmd[i:i + 3] == ["--setenv", "HOME", "/work"] for i in range(len(cmd)))
    assert any(cmd[i:i + 3] == ["--setenv", "CODEX_HOME", "/codex_home"] for i in range(len(cmd)))
    with pytest.raises(SystemExit, match="Refusing to bind"):
        command(ROOT)


@pytest.mark.parametrize("timeout", [True, False])
def test_vendor_retains_partial_telemetry_on_subprocess_failure(tmp_path, monkeypatch, timeout):
    output = tmp_path / "result.json"
    data = b'{"type":"thread.started","thread_id":"partial"}\n{"usage":{"input_tokens":11,"output_tokens":3}}\n'
    monkeypatch.setattr(vendor.shutil, "which", lambda binary: f"/usr/bin/{binary}")

    def execute(command, **settings):
        assert command[0] == "bwrap" and settings["timeout"] == 42
        if timeout:
            raise subprocess.TimeoutExpired(command, 42, output=data)
        return SimpleNamespace(returncode=2, stdout=data.decode(), stderr="failed")

    monkeypatch.setattr(vendor.subprocess, "run", execute)
    parser = vendor.build_parser()
    assert parser.parse_args([]).timeout == 600
    args = parser.parse_args(["--prompt-text", "Inspect the crop", "--timeout", "42", "--out", str(output)])
    with pytest.raises(SystemExit, match="timed out" if timeout else "rc=2"):
        vendor.run_adapter(args)
    result = json.loads(output.read_bytes())
    assert result["ok"] is False
    assert result["telemetry"]["tokens"]["total_tokens"] == 14
    assert result["telemetry"]["conversation_id"] == "partial"
    assert not Path(result["workdir"]).exists()


def test_vendor_nested_schema_and_corrupt_second_image_cleanup(tmp_path, monkeypatch):
    from PIL import Image

    schema = {"type": "object", "required": ["rows"], "properties": {"rows": {"type": "array", "items": {
        "type": "object", "required": ["count"], "properties": {"count": {"type": ["integer", "null"]}},
    }}}}
    vendor._validate_result({"rows": [{"count": 1}, {"count": None}]}, schema)
    with pytest.raises(SystemExit, match=r"rows\[0\].count"):
        vendor._validate_result({"rows": [{"count": True}]}, schema)
    with pytest.raises(SystemExit, match="missing required keys"):
        vendor._validate_result({"rows": [{}]}, schema)

    good, corrupt = tmp_path / "good.png", tmp_path / "corrupt.png"
    Image.new("RGB", (4, 4)).save(good)
    corrupt.write_bytes(b"bad")
    monkeypatch.setattr(vendor.tempfile, "tempdir", None)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    with pytest.raises(SystemExit, match="corrupt.png"):
        vendor.stage_isolated_workdir(prompt="Inspect the crops", images=[good, corrupt], schema=schema)
    assert list(tmp_path.glob("vendor_blind_*")) == []


def test_stage3b_checkpoint_invalidates_when_inherited_revision_changes(tmp_path):
    root = workspace(tmp_path)
    stage3 = root / "s3"
    stage3.mkdir()
    write_json(stage3 / "stage3_audit_findings.json", [
        {"bsb_stem": "u1", "page": 21, "findings": [{"measure_id": "m1", "measure_n": "1", "system": 1}]},
    ])
    calls = []

    async def agent(prompt, **options):
        calls.append(options["model"])
        return {"batch_id": "u1", "stem": "u1", "batch_notes": "", "decisions": [
            {"measure_id": "m1", "measure_n": "1", "system": 1, "verdict": "false_positive", "ops": []},
        ]}

    def run(**settings):
        return asyncio.run(process.run_subworkflow_script(
            WORKFLOWS / "stage3_adjudicate_findings.py",
            sub_args={"stage3_dir": "s3", "mode": "anchored", "strict_bundles": "false", **settings},
            runtime_globals=runtime(root, agent),
        ))[0]

    assert run()["batches_resumed"] == 0
    checkpoint, = (stage3 / "checkpoints" / "stage3b").glob("*.json")
    assert json.loads(checkpoint.read_bytes())["fingerprint"]["model_revision"] is None
    assert run()["batches_resumed"] == 1
    assert run(model_revision="gemini-4-neon-xhigh")["batches_resumed"] == 0
    assert run(model_revision="gemini-4-neon-xhigh")["batches_resumed"] == 1
    assert run(model_revision="other-revision")["batches_resumed"] == 0
    assert run(model_revision="other-revision", max_bars_per_slice=4)["batches_resumed"] == 0
    assert json.loads(checkpoint.read_bytes())["fingerprint"]["max_bars_per_slice"] == 4
    assert run(model_revision="other-revision", max_bars_per_slice=4)["batches_resumed"] == 1
    assert calls == ["inherit"] * 4


def _assert_stage3a_preflight_preserves_receipt(root: Path, stage3: Path, receipt: Path, frozen: dict, *, page: int):
    original_bytes = receipt.read_bytes()
    assert verify_stage3a_receipt(receipt, root=root) == frozen
    before = receipt.stat()

    def unexpected_agent(*args, **kwargs):
        pytest.fail("Legacy packet was sent to an auditor")

    with pytest.raises(ValueError, match="clefs in Incoming State"):
        run_stage3a(root, unexpected_agent, {"stage3_dir": str(stage3), "pages": [page]})
    assert receipt.read_bytes() == original_bytes
    after = receipt.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert not (stage3 / "checkpoints").exists()
    assert verify_stage3a_receipt(receipt, root=root) == frozen


def test_stage3a_preflight_preserves_a_frozen_motet_receipt(tmp_path):
    # Always verify with a self-contained synthetic frozen-motet receipt (runs in clean CI checkouts).
    syn_root = workspace(tmp_path / "synthetic")
    syn_stage3 = syn_root / "validation" / "runs" / "no01_beati_omnes" / "stage3"
    syn_stage3.mkdir(parents=True)
    syn_packet = syn_stage3 / "stage3_audit_packet_00027.md"
    syn_packet.write_text(
        "# Blind Stage 3 Visual Audit Packet — bsb00023111_00027 (p. 7, 1 systems, 1 measures)\n\n"
        "Mode: blind\n\n"
        "## System 1 (1 measures)\n"
        '- Incoming State: `{"clefs": {"1": "G2"}, "meter": "4/2"}`\n\n'
        "### m.1 (`m1`)\n",
        encoding="utf-8",
    )
    syn_readings = write_json(syn_stage3 / "stage3_blind_readings.json", [])
    syn_receipt = syn_stage3 / "stage3a_audit_receipt.json"
    syn_frozen = build_stage3a_receipt(
        root=syn_root,
        artifacts={"readings": syn_readings, "stage3_audit_packet_00027": syn_packet},
        context={"mode": "blind"},
    )
    write_receipt(syn_receipt, syn_frozen)
    _assert_stage3a_preflight_preserves_receipt(syn_root, syn_stage3, syn_receipt, syn_frozen, page=27)

    # Additionally verify against the local frozen Motet I receipt when present.
    original = FROZEN_MOTET / "stage3" / "stage3a_audit_receipt.json"
    if original.is_file():
        root = workspace(tmp_path / "live")
        frozen = verify_stage3a_receipt(original, root=ROOT)
        for artifact in frozen["artifacts"].values():
            relative = Path(artifact["path"])
            assert relative.is_relative_to(FROZEN_MOTET.relative_to(ROOT))
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / relative, target)
        stage3 = root / original.parent.relative_to(ROOT)
        receipt = stage3 / original.name
        shutil.copyfile(original, receipt)
        _assert_stage3a_preflight_preserves_receipt(root, stage3, receipt, frozen, page=27)


def test_rebuild_blind_packet_from_frozen_motet_bundles(tmp_path):
    # Always verify with a self-contained synthetic frozen-motet bundle (runs in clean CI checkouts).
    syn_run = tmp_path / "synthetic_run"
    syn_stage0 = syn_run / "stage0"
    syn_stage2 = syn_run / "stage2"
    syn_stage3 = syn_run / "stage3"
    syn_out = tmp_path / "synthetic_out"
    for directory in (syn_stage0, syn_stage2, syn_stage3):
        directory.mkdir(parents=True)
    sys_png = syn_stage0 / "bsb00023111_00027_facs_sys01.png"
    unruled_png = syn_stage0 / "bsb00023111_00027_facs_m001.png"
    sys_png.write_bytes(b"PNG")
    unruled_png.write_bytes(b"PNG")
    stem = "bsb00023111_00027"
    write_json(syn_stage0 / "stage0_manifest.json", {
        "pages": [{
            "bsb_stem": stem,
            "facs_crops": {"unruled_measure_pngs": {"m1": str(unruled_png)}},
        }],
    })
    bundles_path = write_json(syn_stage2 / f"{stem}_iter1_bundles.json", [{
        "system": 1,
        "measure_count": 1,
        "incoming_state": {"clefs": {"1": "G2"}, "meter": "4/2"},
        "kritische_bemerkungen": ["legacy remark"],
        "crops": {"facs_system_png": str(sys_png)},
        "measures": [{
            "measure_id": "m1",
            "measure_n": "1",
            "crops": {"facs_measure_png": f"facs_ruler/{stem}_ruler_001.png"},
        }],
    }])
    write_json(syn_stage2 / f"{stem}_stage2_report.json", {
        "page": 27,
        "final_summary": {"bundles_json": str(bundles_path)},
    })
    syn_original_packet = syn_stage3 / "stage3_audit_packet_00027.md"
    syn_original_packet.write_text("# Legacy packet\n", encoding="utf-8")
    syn_original_digest = sha256_file(syn_original_packet)
    syn_packet = packets.build_audit_packet(
        27, syn_stage2, syn_out, stage0_dir=syn_stage0, mode="blind", ruler_mode="line_numbers",
    )
    syn_text = syn_packet.read_text(encoding="utf-8")
    packets.validate_blind_audit_packet(syn_text)
    assert syn_packet.parent == syn_out
    assert "## System 1" in syn_text and "Zoomed BSB PNG:" in syn_text
    assert all(Path(path).is_file() for path in packets.extract_markdown_png_paths(syn_text))
    assert sha256_file(syn_original_packet) == syn_original_digest

    # Additionally verify against the local frozen Motet I bundles when present.
    original_stage3 = FROZEN_MOTET / "stage3"
    original_packet = original_stage3 / "stage3_audit_packet_00027.md"
    if original_packet.is_file() and (FROZEN_MOTET / "stage2").is_dir():
        live_out = tmp_path / "live_out"
        original_digest = sha256_file(original_packet)
        packet = packets.build_audit_packet(
            27, FROZEN_MOTET / "stage2", live_out, stage0_dir=FROZEN_MOTET / "stage0",
            mode="blind", ruler_mode="line_numbers",
        )
        text = packet.read_text(encoding="utf-8")
        packets.validate_blind_audit_packet(text)
        assert packet.parent == live_out
        assert "## System 1" in text and "Zoomed BSB PNG:" in text
        assert all(Path(path).is_file() for path in packets.extract_markdown_png_paths(text))
        assert sha256_file(original_packet) == original_digest


@pytest.mark.parametrize("failure", ["missing findings", "invalid findings", "missing bundles", "duplicate batches"])
def test_stage3b_receipt_survives_rejected_preflight(tmp_path, monkeypatch, failure):
    root = workspace(tmp_path)
    stage3 = root / "s3"
    stage3.mkdir()
    receipt_path = stage3 / "stage3b_adjudication_receipt.json"
    receipt = build_stage3b_receipt(root=root, artifacts={
        "adjudications": write_json(stage3 / "previous_adjudications.json", []),
        "patch_plan": write_json(stage3 / "previous_patch_plan.json", {}),
    }, context={})
    write_receipt(receipt_path, receipt)
    original = receipt_path.read_bytes()
    findings = stage3 / "stage3_audit_findings.json"
    if failure == "invalid findings":
        findings.write_text("{", encoding="utf-8")
    elif failure != "missing findings":
        write_json(findings, [{"bsb_stem": "u1", "findings": [{"measure_id": "m1"}]}])
    if failure == "duplicate batches":
        duplicate = {"batch_id": "u1", "stem": "u1", "measures": [], "mode": "anchored"}
        monkeypatch.setattr(adjudicate, "build_adjudication_batches", lambda *a, **k: ([duplicate, duplicate], 2))

    def unexpected_agent(*args, **kwargs):
        pytest.fail("Invalid findings reached an adjudicator")

    errors = {
        "missing findings": (FileNotFoundError, "stage3_audit_findings"),
        "invalid findings": (json.JSONDecodeError, "property name"),
        "missing bundles": (KeyError, "u1"),
        "duplicate batches": (ValueError, "[Cc]ollision"),
    }
    error, message = errors[failure]
    with pytest.raises(error, match=message):
        asyncio.run(process.run_subworkflow_script(
            WORKFLOWS / "stage3_adjudicate_findings.py",
            sub_args={"stage3_dir": "s3", "mode": "anchored"},
            runtime_globals=runtime(root, unexpected_agent),
        ))
    assert receipt_path.read_bytes() == original
    assert not (stage3 / "checkpoints").exists()
    assert verify_stage3b_receipt(receipt_path, root=root) == receipt


@pytest.mark.parametrize("audit", ["stage3a", "stage3b"])
def test_stage3_receipt_is_invalidated_after_execution_begins(tmp_path, audit):
    root = workspace(tmp_path)
    stage3 = write_audit_packet(root, 1)
    if audit == "stage3a":
        receipt_path = stage3 / "stage3a_audit_receipt.json"
        receipt = build_stage3a_receipt(root=root, artifacts={
            "readings": write_json(stage3 / "previous_readings.json", []),
            "stage3_audit_packet_00041": stage3 / "stage3_audit_packet_00041.md",
        }, context={"mode": "blind"})
    else:
        receipt_path = stage3 / "stage3b_adjudication_receipt.json"
        receipt = build_stage3b_receipt(root=root, artifacts={
            "adjudications": write_json(stage3 / "previous_adjudications.json", []),
            "patch_plan": write_json(stage3 / "previous_patch_plan.json", {}),
        }, context={})
        write_json(stage3 / "stage3_audit_findings.json", [
            {"bsb_stem": "u1", "page": 21, "findings": [{"measure_id": "m1", "measure_n": "1", "system": 1}]},
        ])
    write_receipt(receipt_path, receipt)

    async def agent(*args, **kwargs):
        assert not receipt_path.exists()
        raise RuntimeError("agent failed after dispatch")

    with pytest.raises(RuntimeError, match="agent failed after dispatch"):
        if audit == "stage3a":
            run_stage3a(root, agent)
        else:
            asyncio.run(process.run_subworkflow_script(
                WORKFLOWS / "stage3_adjudicate_findings.py",
                sub_args={"stage3_dir": "s3", "mode": "anchored", "strict_bundles": False},
                runtime_globals=runtime(root, agent),
            ))
    assert not receipt_path.exists()
    assert (stage3 / f"{audit}_attempts.json").is_file()


@pytest.mark.parametrize("enrichment", ["match", "mismatch", "mixed", "missing", "stale"])
def test_pass2_legacy_receipt_resume_requires_matching_enrichment(tmp_path, enrichment):
    root = workspace(tmp_path)
    revision = "gemini-4-neon-xhigh"
    env = pass2_env(root, lambda *_: pytest.fail("Agent reached during receipt validation"), model_revision=revision)
    stage0, stage3, out = (env[key] for key in ("STAGE0", "STAGE3", "OUT"))
    for directory in (stage0, stage3, out):
        directory.mkdir()
    manifest = write_json(stage0 / "stage0_manifest.json", {"pages": []})
    mei = stage3 / "u1_stage3.mei"
    mei.write_text(page_mei(), encoding="utf-8")
    archived = out / "archived"
    archived.mkdir()
    telemetry = write_json(archived / "pass2_telemetry.json", {
        "calls": [{"conversation_id": "first"}, {"conversation_id": "second"}],
        "model_revisions": [revision] if enrichment == "missing" else [],
    })
    legacy_context = {
        "args": env["args"],
        "workflow_version": lyrics.PASS2_WORKFLOW_VERSION,
        "stage0_manifest_sha256": sha256_file(manifest),
        "cross_page_ties_sha256": None,
        "system_schema": lyrics.PASS2_SYSTEM_SCHEMA,
        "audit_schema": lyrics.PASS2_AUDIT_SCHEMA,
        "instructions": [
            lyrics.pass2_standing_instructions(env["CONFIG"]), lyrics.pass2_audit_standing_instructions(env["CONFIG"]),
        ],
    }
    receipt_path = env["RECEIPT_PATH"]
    write_receipt(receipt_path, build_pass2_receipt(
        root=root, work_key=env["WORK_KEY"], context_sha256=sha256_json(legacy_context),
        units=["u1"], stage3_output_sha256={"u1": sha256_file(mei)}, ledger_head_sha256=None,
        artifacts={
            "manifest": write_json(env["MANIFEST_PATH"], {"units": [{"unit_id": "u1", "mei": str(mei)}]}),
            "stitched_report": write_json(out / "stitched_lyric_report.json", {}),
            "telemetry": telemetry,
        },
    ))
    if enrichment != "missing":
        def resolve(cid):
            agrees = enrichment in {"match", "stale"} or (enrichment == "mixed" and cid == "first")
            return {"model_revision": revision if agrees else "other-revision"}

        enriched_path = telemetry.with_suffix(".enriched.json")
        enrich_telemetry_model_revisions(telemetry, cost_runner=resolve)
        if enrichment == "stale":
            enriched = json.loads(enriched_path.read_bytes())
            assert enriched["model_revisions"] == [revision]
            write_json(enriched_path, {**enriched, "source_telemetry_sha256": "0" * 64})

    class PrepareStarted(Exception):
        pass

    def prepare(command, *_):
        assert command == "prepare"
        raise PrepareStarted

    env["run_cli"] = prepare
    if enrichment == "match":
        assert asyncio.run(env["run"]()) == {"status": "verified", "resumed": True, "receipt": str(receipt_path)}
    else:
        with pytest.raises(PrepareStarted):
            asyncio.run(env["run"]())


def test_editor_decisions_cannot_waive_unrepresented_tie_conflicts(tmp_path):
    items = [{"measure_id": mid, "measure_n": str(index), "system": 1}
             for index, mid in enumerate(["m1", "m2"], start=1)]
    results = [{"stem": "u1", "decisions": [
        {**item, "verdict": "confirmed", "confidence": "low", "evidence": "seam",
         "ops": [{"op": "add_cross_page_tie", **TIE, "curvedir": direction}]}
        for item, direction in zip(items, ("above", "below"))
    ]}]
    adjudicate.aggregate_adjudications(
        results, batches=[{"stem": "u1", "measures": items}], total_input_findings=2,
        stage3_dir=tmp_path, root=tmp_path, work_pages=[41, 42],
    )
    plan = json.loads((tmp_path / "stage3_patch_plan.json").read_bytes())
    assert len(plan["review_items"]) == 2
    assert any(item["stem"] is None and item["measure_id"] is None for item in plan["escalations"])
    write_json(tmp_path / "decisions.json", [
        {"stem": item["stem"], "measure_id": item["measure_id"], "plan_sha256": item["plan_sha256"],
         "disposition": "waived"} for item in plan["review_items"]
    ])
    needs_review, reasons = process.stage3_has_pending_review(plan, stage3_dir=tmp_path)
    assert needs_review
    assert reasons and all("conflicting proposed add_cross_page_tie" in reason for reason in reasons)


@pytest.mark.parametrize(("layout", "header", "single_file"), [
    ("external", b"#!/usr/bin/env sh\n", False),
    ("external", b"\x7fELF", True),
    ("under_home", b"#!/usr/bin/env sh\n", True),
    ("home_ancestor", b"#!/usr/bin/env sh\n", True),
])
def test_vendor_mounts_wrapper_dependencies_without_exposing_codex_home(tmp_path, layout, header, single_file):
    work, home = tmp_path / "work", tmp_path / "install" / "codex-home"
    work.mkdir()
    home.mkdir(parents=True)
    (home / "auth.json").touch()
    wrapper_dirs = {
        "external": tmp_path / "external-bin",
        "under_home": home / "packages" / "bin",
        "home_ancestor": home.parent,
    }
    parent = wrapper_dirs[layout]
    parent.mkdir(parents=True, exist_ok=True)
    executable = parent / "codex-wrapper"
    executable.write_bytes(header)
    command = vendor.build_bwrap_codex_command(
        workdir=work, images=[], schema_path=work / "schema.json", out_path=work / "out.json",
        model=None, codex_bin=str(executable), codex_home=home,
    )
    binds = [command[i + 1:i + 3] for i, option in enumerate(command) if option == "--ro-bind-try"]
    assert [str(home / "auth.json"), "/codex_home/auth.json"] in binds
    path_dirs = command[command.index("PATH") + 1].split(":")
    if single_file:
        assert [str(executable), "/vendor/bin/codex"] in binds
        assert [str(parent), str(parent)] not in binds
        assert path_dirs[0] == "/vendor/bin"
    else:
        assert [str(parent), str(parent)] in binds
        assert path_dirs[0] == str(parent)
        assert command[command.index("--") + 1] == str(executable)
        assert command.index("/tmp") < command.index(str(parent))
    assert [str(home), str(home)] not in binds


@pytest.mark.parametrize(("limit", "expected"), [
    (30, "timeout=30s, max_tokens=2000"),
    (0, "max_tokens=2000"),
])
def test_leaf_budget_error_mentions_the_actual_limits(limit, expected):
    class BudgetExceeded(Exception):
        pass

    failure = BudgetExceeded("token limit reached")

    async def child():
        pytest.fail("Budget wrapper should report the limit before dispatch")

    async def with_budget(fn, *, max_tokens, **options):
        assert max_tokens == 2000
        assert options == ({"max_seconds": limit} if limit else {})
        raise failure

    with pytest.raises(process.AgentTimeoutError) as error:
        asyncio.run(process.run_with_agent_timeout(
            child, timeout_seconds=limit, with_budget_fn=with_budget,
            budget_exceeded_cls=BudgetExceeded, max_call_tokens=2000,
        ))
    assert error.value.__cause__ is failure
    assert str(error.value) == f"Agent exceeded per-call budget ({expected}): token limit reached"
