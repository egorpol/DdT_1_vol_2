"""Chained end-to-end work processing workflow: Stage 2 -> Stage 3a -> Stage 3b -> Pass 2.

Eliminates intermediate workflow launches and coordinator wakeups by executing all four
stages sequentially in one `run_workflow` call while preserving every per-stage receipt,
checkpoint, telemetry file, and ledger replay invariant.

Run via Antigravity `run_workflow` with Args:
  {
    "work_key": "no08_tu_es_petrus",
    "stage0_dir": "validation/runs/no08_tu_es_petrus/stage0",
    "pages": [41, 42],                          # optional; omit to process all stage2_ready manifest entries
    "units": [],                                # optional; explicit unit_ids for shared-page slices
    "work_context": "Hans Leo Hassler, Cantiones sacrae (1591), No. VIII: Tu es Petrus (DdT II No. 8, pp. 21-22)",
    "model": "inherit",
    "audit_model": "inherit",
    "max_parallel_pages": 3,
    "max_rounds": 3,
    "max_systems_per_slice": 1,                 # 1 system per Stage 3a blind agent (avoids 262k token-cap crashes)
    "max_audit_systems": 2,                     # cap Pass 2 audit slice size
    "stage3a_mode": "blind",
    "batch_size": 8,
    "skip_pass2": false,
    "stop_on_escalations": true,
    "stop_on_ambiguous_ties": true,
    "resume": true
  }
"""
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(WORKSPACES[0])
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from ai_editorial_loop.process_work_common import (
    apply_stage3_editor_decisions,
    parse_bool_arg,
    resolve_model_revision,
    initialize_and_apply_stage3_units,
    resolve_cross_page_ties,
    run_subworkflow_script,
    scan_stage3_hygiene,
    stage3_has_pending_review,
)
from ai_editorial_loop.stage2_workflow_common import select_manifest_units
from edition_pipeline.edition_config import load_edition_config
from edition_pipeline.receipts import atomic_write_json

_VENV_PYTHON = ROOT / ".venv" / "bin" / "python"
PYTHON = str(_VENV_PYTHON) if _VENV_PYTHON.is_file() and os.access(_VENV_PYTHON, os.X_OK) else sys.executable

WORK_KEY = str(args["work_key"])
RUN_DIR = ROOT / args.get("run_dir", f"validation/runs/{WORK_KEY}")
STAGE0_DIR = ROOT / args.get("stage0_dir", str(RUN_DIR.relative_to(ROOT) / "stage0"))
STAGE2_DIR = ROOT / args.get("stage2_dir", str(RUN_DIR.relative_to(ROOT) / "stage2"))
STAGE3_DIR = ROOT / args.get("stage3_dir", str(RUN_DIR.relative_to(ROOT) / "stage3"))
PASS2_DIR = ROOT / args.get("pass2_dir", str(RUN_DIR.relative_to(ROOT) / "pass2"))

PAGES = [int(p) for p in args.get("pages", [])] if args.get("pages") else None
UNITS = [str(u) for u in args.get("units", [])] if args.get("units") else None
EDITION_CONFIG = load_edition_config(ROOT)
WORK_CONTEXT = str(args.get("work_context", EDITION_CONFIG.edition.display_name))
MODEL = str(args.get("model", "inherit"))
AUDIT_MODEL = str(args.get("audit_model", MODEL))
MODEL_REVISION = resolve_model_revision(
    MODEL, args.get("model_revision"), parent_conversation_id=globals().get("CONVERSATION_ID"),
)
MAX_ROUNDS = int(args.get("max_rounds", 3))
PASS2_MAX_ROUNDS = int(args.get("pass2_max_rounds", 2))
MAX_PARALLEL_PAGES = int(args.get("max_parallel_pages", 3))
STAGE3A_MODE = str(args.get("stage3a_mode", "blind"))
BLIND_VOCAL = STAGE3A_MODE == "blind" and EDITION_CONFIG.vocal
MAX_SYSTEMS_PER_SLICE = int(args.get("max_systems_per_slice", 1 if BLIND_VOCAL else 0))
MAX_BARS_PER_SLICE = int(args.get("max_bars_per_slice", 4 if BLIND_VOCAL else 0))
MAX_AUDIT_SYSTEMS = int(args.get("max_audit_systems", 2))
AGENT_TIMEOUT_SECONDS = int(args.get("agent_timeout_seconds", 600))
AUTO_SPLIT_ON_TIMEOUT = parse_bool_arg(args, "auto_split_on_timeout", True)
STAGE3_RULER_MODE = str(args.get("stage3_ruler_mode", "line_numbers" if EDITION_CONFIG.vocal else "none"))
BATCH_SIZE = int(args.get("batch_size", 8))
INCLUDE_MINOR = parse_bool_arg(args, "include_minor", True)
SKIP_PASS2 = parse_bool_arg(args, "skip_pass2", False)
SKIP_PASS2_AUDIT = parse_bool_arg(args, "skip_pass2_audit", False)
COMMIT_PASS2_LEDGER = parse_bool_arg(args, "commit_ledger", True)
STOP_ON_ESCALATIONS = parse_bool_arg(args, "stop_on_escalations", True)
STOP_ON_AMBIGUOUS_TIES = parse_bool_arg(args, "stop_on_ambiguous_ties", True)
POSITION_GATE = parse_bool_arg(args, "position_gate", True)
STOP_ON_POSITION_HOLDS = parse_bool_arg(args, "stop_on_position_holds", True)
RESUME = parse_bool_arg(args, "resume", True)
CROSS_PAGE_TIES_ARG = args.get("cross_page_ties")

WORKFLOW_T0 = time.monotonic()

_RUNTIME_GLOBALS = {
    "WORKSPACES": WORKSPACES,
    "agent": agent,
    "parallel": parallel,
    "pipeline": globals().get("pipeline"),
    "phase": phase,
    "log": log,
    "tokens_used": globals().get("tokens_used"),
    "with_budget": globals().get("with_budget"),
    "CONVERSATION_ID": globals().get("CONVERSATION_ID"),
    "STEP_INDEX": globals().get("STEP_INDEX"),
    "BudgetExceeded": globals().get("BudgetExceeded"),
}


def _rel(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(ROOT.resolve()))
    except ValueError:
        return str(path)


async def run_end_to_end() -> dict:
    if parse_bool_arg(args, "dry_run", False):
        return {
            "work_key": WORK_KEY,
            "status": "dry_run_ok",
            "edition_id": EDITION_CONFIG.edition.id,
            "max_systems_per_slice": MAX_SYSTEMS_PER_SLICE,
            "max_audit_systems": MAX_AUDIT_SYSTEMS,
        }
    manifest_path = STAGE0_DIR / "stage0_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    selected_units = select_manifest_units(
        manifest,
        pages=PAGES,
        units=UNITS,
        manifest_path=manifest_path,
    )
    unit_ids = [str(rec.get("unit_id") or rec["bsb_stem"]) for rec in selected_units]
    use_explicit_units = bool(UNITS) or any(bool(rec.get("unit_id")) for rec in selected_units)
    resolved_pages = list(dict.fromkeys(int(rec["bsb_image_number"]) for rec in selected_units))

    summary: dict = {
        "work_key": WORK_KEY,
        "unit_ids": unit_ids,
        "pages": resolved_pages,
        "status": "in_progress",
        "stopped_before": None,
        "stop_reasons": [],
        "stages": {},
    }

    # --- 1. Stage 2 Vision Repair (+ Stage 3 Audit Packet generation) ---
    phase(f"[1/5] Stage 2 Vision Repair ({WORK_KEY}, {len(unit_ids)} unit(s))")
    stage2_args: dict = {
        "stage0_dir": _rel(STAGE0_DIR),
        "out_dir": _rel(STAGE2_DIR),
        "stage3_dir": _rel(STAGE3_DIR),
        "max_rounds": MAX_ROUNDS,
        "max_parallel_pages": MAX_PARALLEL_PAGES,
        "model": MODEL,
        "resume": RESUME,
        "agent_timeout_seconds": AGENT_TIMEOUT_SECONDS,
        "stage3_ruler_mode": STAGE3_RULER_MODE,
        "stage3a_mode": STAGE3A_MODE,
    }
    if MODEL_REVISION is not None:
        stage2_args["model_revision"] = MODEL_REVISION
    if use_explicit_units:
        stage2_args["units"] = unit_ids
    else:
        stage2_args["pages"] = resolved_pages

    t0 = time.monotonic()
    stage2_out, _ = await run_subworkflow_script(
        ROOT / "scripts" / "workflows" / "stage2_work_repair.py",
        sub_args=stage2_args,
        runtime_globals=_RUNTIME_GLOBALS,
    )
    summary["stages"]["stage2"] = {
        "wall_seconds": round(time.monotonic() - t0, 1),
        "all_completed": stage2_out.get("all_completed"),
        "all_converged": stage2_out.get("all_converged"),
        "units_skipped": stage2_out.get("units_skipped"),
        "stage3_packets_count": stage2_out.get("stage3_packets_count"),
        "work_report": stage2_out.get("work_report"),
    }
    if not stage2_out.get("all_completed"):
        summary["status"] = "stage2_incomplete"
        summary["stopped_before"] = "stage3a"
        summary["stop_reasons"] = ["One or more Stage 2 units did not complete cleanly"]
        return summary

    # --- 2. Stage 3a Visual Audit (1 system per blind slice on vocal editions) ---
    phase(f"[2/5] Stage 3a Visual Audit ({STAGE3A_MODE}, max_systems_per_slice={MAX_SYSTEMS_PER_SLICE})")
    stage3a_args: dict = {
        "stage3_dir": _rel(STAGE3_DIR),
        "stage2_dir": _rel(STAGE2_DIR),
        "work_context": WORK_CONTEXT,
        "mode": STAGE3A_MODE,
        "model": MODEL,
        "resume": RESUME,
        "max_systems_per_slice": MAX_SYSTEMS_PER_SLICE,
        "max_bars_per_slice": MAX_BARS_PER_SLICE,
        "agent_timeout_seconds": AGENT_TIMEOUT_SECONDS,
        "auto_split_on_timeout": AUTO_SPLIT_ON_TIMEOUT,
        "min_split_bars": int(args.get("min_split_bars", 2)),
        "max_call_tokens": int(args.get("max_call_tokens", 0)),
        "escalate_terminal_timeout": parse_bool_arg(args, "escalate_terminal_timeout", True),
        "terminal_timeout_retries": int(args.get("terminal_timeout_retries", 1)),
    }
    if MODEL_REVISION is not None:
        stage3a_args["model_revision"] = MODEL_REVISION
    if args.get("slices"):
        stage3a_args["slices"] = args["slices"]
    elif use_explicit_units:
        stage3a_args["units"] = [
            {"unit": str(rec.get("unit_id") or rec["bsb_stem"]), "page": int(rec["bsb_image_number"])}
            for rec in selected_units
        ]
    else:
        stage3a_args["pages"] = resolved_pages

    t0 = time.monotonic()
    stage3a_out, _ = await run_subworkflow_script(
        ROOT / "scripts" / "workflows" / "stage3_visual_audit.py",
        sub_args=stage3a_args,
        runtime_globals=_RUNTIME_GLOBALS,
    )
    summary["stages"]["stage3a"] = {
        "wall_seconds": round(time.monotonic() - t0, 1),
        "mode": stage3a_out.get("mode"),
        "slices_completed": stage3a_out.get("slices_completed"),
        "slices_resumed": stage3a_out.get("slices_resumed"),
        "total_bars_checked": stage3a_out.get("total_bars_checked"),
        "comparison_findings": stage3a_out.get("comparison_findings"),
        "out_path": stage3a_out.get("out_path"),
    }
    if open_items := stage3a_out.get("open_items"):
        summary["stages"]["stage3a"]["open_items"] = open_items
        summary["status"] = "needs_stage3_review"
        summary["stopped_before"] = "stage3b"
        summary["stop_reasons"] = [f"{len(open_items)} Stage 3a audit slice(s) timed out"]
        return summary

    # --- 3. Stage 3b Isolated Zoomed-PNG Adjudication ---
    phase(f"[3/5] Stage 3b Zoomed-PNG Adjudication ({WORK_KEY})")
    stage3b_args: dict = {
        "stage3_dir": _rel(STAGE3_DIR),
        "stage2_dir": _rel(STAGE2_DIR),
        "work_context": WORK_CONTEXT,
        "batch_size": BATCH_SIZE,
        "max_bars_per_slice": MAX_BARS_PER_SLICE,
        "include_minor": INCLUDE_MINOR,
        "mode": "blind_comparison" if STAGE3A_MODE == "blind" else "anchored",
        "model": MODEL,
        "resume": RESUME,
        "agent_timeout_seconds": AGENT_TIMEOUT_SECONDS,
    }
    if MODEL_REVISION is not None:
        stage3b_args["model_revision"] = MODEL_REVISION
    if STAGE3A_MODE == "blind":
        stage3b_args["findings_json"] = "stage3_comparison_findings.json"
    else:
        stage3b_args["findings_json"] = "stage3_audit_findings.json"

    t0 = time.monotonic()
    stage3b_out, _ = await run_subworkflow_script(
        ROOT / "scripts" / "workflows" / "stage3_adjudicate_findings.py",
        sub_args=stage3b_args,
        runtime_globals=_RUNTIME_GLOBALS,
    )
    summary["stages"]["stage3b"] = {
        "wall_seconds": round(time.monotonic() - t0, 1),
        "measure_groups_adjudicated": stage3b_out.get("measure_groups_adjudicated"),
        "counts_by_verdict": stage3b_out.get("counts_by_verdict"),
        "counts_by_tier": stage3b_out.get("counts_by_tier"),
        "escalations_count": len(stage3b_out.get("escalations") or []),
        "batches_resumed": stage3b_out.get("batches_resumed"),
    }

    # --- 4. Deterministic Stage 3 Bridge (ledger apply, cross-page ties, hygiene scan) ---
    phase(f"[4/5] Stage 3 Ledger Apply & Cross-Page Tie Bridge ({WORK_KEY})")
    patch_plan_path = STAGE3_DIR / "stage3_patch_plan.json"
    patch_plan = json.loads(patch_plan_path.read_text(encoding="utf-8"))
    needs_review, review_reasons = stage3_has_pending_review(patch_plan, stage3_dir=STAGE3_DIR)
    if needs_review and STOP_ON_ESCALATIONS:
        summary["status"] = "needs_stage3_review"
        summary["stopped_before"] = "stage3_apply"
        summary["stop_reasons"] = review_reasons
        summary["patch_plan"] = str(patch_plan_path)
        return summary

    t0 = time.monotonic()
    effective_plan = apply_stage3_editor_decisions(patch_plan, stage3_dir=STAGE3_DIR)
    apply_out = initialize_and_apply_stage3_units(
        root=ROOT,
        python_bin=PYTHON,
        work_key=WORK_KEY,
        unit_ids=unit_ids,
        stage2_dir=STAGE2_DIR,
        stage3_dir=STAGE3_DIR,
        patch_plan=effective_plan,
        stage0_dir=STAGE0_DIR,
        position_gate=POSITION_GATE,
        model_revision=MODEL_REVISION,
        allow_overwrite_divergent=parse_bool_arg(args, "allow_overwrite_divergent", False),
    )
    if CROSS_PAGE_TIES_ARG is not None and not (STAGE3_DIR / "tie_decisions.json").is_file():
        ties_out = {"source": "arg", "ties": CROSS_PAGE_TIES_ARG, "ambiguous": [], "path": None}
    else:
        ties_out = resolve_cross_page_ties(
            unit_records=selected_units,
            stage3_dir=STAGE3_DIR,
            edition_config=EDITION_CONFIG,
            write_file=True,
            editor_ties=effective_plan.get("editor_cross_page_ties"),
        )
    hygiene = scan_stage3_hygiene(
        unit_ids=unit_ids,
        stage2_dir=STAGE2_DIR,
        stage3_dir=STAGE3_DIR,
    )
    summary["stages"]["stage3_bridge"] = {
        "wall_seconds": round(time.monotonic() - t0, 1),
        "apply": apply_out,
        "cross_page_ties": {
            "source": ties_out["source"],
            "count": len(ties_out["ties"]) if isinstance(ties_out["ties"], list) else None,
            "path": ties_out["path"],
            "ambiguous": ties_out["ambiguous"],
        },
        "hygiene": hygiene,
    }
    log(
        f"[{WORK_KEY}] Stage 3 bridge: applied={apply_out['total_ops_applied']} op(s), "
        f"held={apply_out.get('total_ops_held', 0)}, "
        f"unresolved_holds={len(apply_out.get('unresolved_position_holds') or [])}, "
        f"cross_page_ties={len(ties_out['ties']) if isinstance(ties_out['ties'], list) else 'custom'} "
        f"(ambiguous={len(ties_out['ambiguous'])}), "
        f"stray_controls={hygiene['stray_controls_total']}, "
        f"position_flags={hygiene['position_flags_total']}"
    )

    if apply_out.get("unresolved_position_holds") and STOP_ON_POSITION_HOLDS:
        holds = apply_out["unresolved_position_holds"]
        summary["status"] = "needs_position_review"
        summary["stopped_before"] = "pass2"
        summary["stop_reasons"] = [
            f"{len(holds)} Stage 3b pitch edit(s) held by optical position gate; "
            f"review {STAGE3_DIR / 'position_holds.json'} and record decisions in position_decisions.json"
        ]
        return summary

    if ties_out["ambiguous"] and STOP_ON_AMBIGUOUS_TIES:
        summary["status"] = "needs_tie_review"
        summary["stopped_before"] = "pass2"
        summary["stop_reasons"] = [f"{len(ties_out['ambiguous'])} ambiguous cross-page tie candidate(s)"]
        return summary

    if SKIP_PASS2:
        summary["status"] = "completed_pass1_only"
        summary["stopped_before"] = "pass2"
        return summary

    # --- 5. Pass 2 Latin Text Underlay & Independent Audit ---
    phase(f"[5/5] Pass 2 Latin Text Underlay & Audit ({WORK_KEY})")
    pass2_args: dict = {
        "work_key": WORK_KEY,
        "stage0_dir": _rel(STAGE0_DIR),
        "stage3_dir": _rel(STAGE3_DIR),
        "out_dir": _rel(PASS2_DIR),
        "work_context": WORK_CONTEXT,
        "max_rounds": PASS2_MAX_ROUNDS,
        "max_parallel_pages": MAX_PARALLEL_PAGES,
        "max_audit_systems": MAX_AUDIT_SYSTEMS,
        "model": MODEL,
        "audit_model": AUDIT_MODEL,
        "commit_ledger": COMMIT_PASS2_LEDGER,
        "skip_audit": SKIP_PASS2_AUDIT,
        "resume": RESUME,
        "agent_timeout_seconds": AGENT_TIMEOUT_SECONDS,
    }
    if MODEL_REVISION is not None:
        pass2_args["model_revision"] = MODEL_REVISION
    if use_explicit_units:
        pass2_args["units"] = unit_ids
    else:
        pass2_args["pages"] = resolved_pages
    if ties_out["source"] in {"arg", "tie_decisions", "decisions"}:
        pass2_args["cross_page_ties"] = ties_out["ties"]
    elif ties_out.get("path"):
        pass2_args["cross_page_ties"] = _rel(Path(ties_out["path"]))
    elif ties_out["ties"]:
        pass2_args["cross_page_ties"] = ties_out["ties"]

    t0 = time.monotonic()
    pass2_out, _ = await run_subworkflow_script(
        ROOT / "scripts" / "workflows" / "pass2_work_lyrics.py",
        sub_args=pass2_args,
        runtime_globals=_RUNTIME_GLOBALS,
    )
    summary["stages"]["pass2"] = {
        "wall_seconds": round(time.monotonic() - t0, 1),
        **pass2_out,
    }
    summary["status"] = (
        "completed"
        if pass2_out.get("status") in {"verified", "completed_with_review"}
        else f"pass2_{pass2_out.get('status', 'unknown')}"
    )
    return summary


report = await run_end_to_end()
report["total_wall_seconds"] = round(time.monotonic() - WORKFLOW_T0, 1)
if report.get("status") != "dry_run_ok":
    report_path = RUN_DIR / "process_work_report.json"
    atomic_write_json(report_path, report)
    report["report_json"] = str(report_path)
print(json.dumps(report, indent=2, ensure_ascii=False))
