#!/usr/bin/env python3
"""Prepare Pass 2 bundles, stage or record lyric ops, and check stitched underlay."""
from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from ai_editorial_loop.gate import DEFAULT_SCHEMATRON_CACHE, run_deterministic_gate
from ai_editorial_loop.lyric_lint import cross_page_endpoints, lint_stitched_work_lyrics
from ai_editorial_loop.op_registry import validate_ops
from ai_editorial_loop.pass2_lyrics_common import (
    PASS2_WORKFLOW_VERSION, build_pass2_system_bundles, system_lyrics_ops,
)
from ai_editorial_loop.patch_ops import apply_patch_file
from ai_editorial_loop.render import render_mei_page_and_crops
from ai_editorial_loop.stage2_workflow_common import select_manifest_units
from edition_pipeline.edition_config import load_edition_config, opening_staff_clefs
from edition_pipeline.fingerprints import sha256_bytes, sha256_file
from edition_pipeline.ledger import LEDGER_FILENAME
from edition_pipeline.receipts import REPO_ROOT, atomic_write_bytes, atomic_write_json
from edition_pipeline.replay import apply_and_record_ledger_ops


def _read(path):
    return json.loads(Path(path).read_bytes())


def _check_unit(unit):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", unit):
        raise ValueError(f"Invalid unit ID {unit!r}")
    return unit


def _ties_file(path, stage3_dir):
    if path:
        return path.absolute()
    path = stage3_dir / "cross_page_ties.json"
    return path if path.is_file() else None


def _rebase_crop(path, stage0_dir):
    # Stage 0 manifests may be copied from another checkout with their crop trees.
    path = Path(path)
    if "crops" in path.parts:
        index = len(path.parts) - 1 - path.parts[::-1].index("crops")
        return str(stage0_dir.joinpath(*path.parts[index:]))
    return str(path if path.is_absolute() else stage0_dir / path)


def _rebase_crops(rec, stage0_dir):
    crops = rec["facs_crops"]
    for field in ("unruled_measure_pngs", "measure_pngs"):
        if field in crops:
            crops[field] = {mid: _rebase_crop(path, stage0_dir) for mid, path in crops[field].items()}
    for system in crops["systems"]:
        system["png"] = _rebase_crop(system["png"], stage0_dir)
        for measure in system.get("measures", []):
            measure["png"] = _rebase_crop(measure["png"], stage0_dir)


def prepare(args) -> dict:
    stage0_dir, stage3_dir, out = (p.absolute() for p in (args.stage0_dir, args.stage3_dir, args.out_dir))
    stage0_manifest = stage0_dir / "stage0_manifest.json"
    ties_path = _ties_file(args.cross_page_ties, stage3_dir)
    ties = _read(ties_path) if ties_path else []
    selected = select_manifest_units(_read(stage0_manifest), pages=args.pages, units=args.units, manifest_path=stage0_manifest)
    units = []
    cfg = load_edition_config(REPO_ROOT)
    for rec in sorted(selected, key=lambda row: (int(row["bsb_image_number"]), row.get("unit_id") or row["bsb_stem"])):
        unit = _check_unit(rec.get("unit_id") or rec["bsb_stem"])
        mei = stage3_dir / f"{unit}_stage3.mei"
        input_digest = sha256_file(mei)
        _rebase_crops(rec, stage0_dir)
        vrv = render_mei_page_and_crops(mei, out / "renders_stage3" / unit, prefix="stage3", render_measures=False)
        bundles = build_pass2_system_bundles(
            mei, stage0_page_rec=rec, cross_page_ties=ties, verovio_crops=vrv, edition_config=cfg,
        )
        if sha256_file(mei) != input_digest:
            raise RuntimeError(f"{unit}: Stage 3 input changed during preparation")
        for b in bundles:
            for path in [b["facs_system_png"], *(m["facs_measure_png"] for m in b["measures"])]:
                if not Path(path).is_file():
                    raise FileNotFoundError(path)
        bundle_path = out / "bundles" / f"{unit}_pass2_bundles.json"
        atomic_write_json(bundle_path, bundles)
        units.append({
            "unit_id": unit, "bsb_stem": rec["bsb_stem"], "bsb_image_number": rec["bsb_image_number"],
            "printed_page": rec.get("printed_page"), "mei": str(mei), "input_sha256": input_digest,
            "bundles": str(bundle_path), "system_count": len(bundles), "rendered_pages": vrv["page_count"],
        })

    result = {
        "workflow_version": PASS2_WORKFLOW_VERSION, "stage0_manifest": str(stage0_manifest),
        "stage3_dir": str(stage3_dir), "cross_page_ties_file": str(ties_path) if ties_path else None,
        "cross_page_ties": ties, "units": units,
    }
    atomic_write_json(out / "pass2_manifest.json", result)
    return result


def _system_ops(systems, bundles):
    by_system = {b["system"]: b for b in bundles}
    ops = []
    seen = set()
    for system in systems:
        if not isinstance(system, dict):
            raise ValueError("Every system output must be an object")
        number = system.get("system")
        if type(number) is not int or number in seen or number not in by_system:
            raise ValueError(f"Unexpected or repeated system {number}")
        seen.add(number)
        ops.extend(system_lyrics_ops(system, by_system[number]))
    return ops


def _load_ops(raw, bundles):
    if isinstance(raw, dict):
        if not raw:
            raise ValueError("Pass 2 ops input must not be an empty object")
        if "ops" in raw:
            return validate_ops(raw["ops"], scope="page", stage="pass2")
        systems = raw.get("systems", [raw] if "system" in raw else raw)
        if not isinstance(systems, (dict, list)):
            raise ValueError("System outputs must be an array or object")
        raw = _system_ops(systems.values() if isinstance(systems, dict) else systems, bundles)
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise ValueError("Pass 2 ops input must be an array of objects")
    ops = _system_ops(raw, bundles) if raw and "system" in raw[0] else raw
    return validate_ops(ops, scope="page", stage="pass2")


def _manifest(args):
    return _read(args.manifest or args.out_dir / "pass2_manifest.json")


def apply_unit(args) -> dict:
    out = args.out_dir.absolute()
    manifest = _manifest(args)
    unit = _check_unit(args.unit)
    rec = next((rec for rec in manifest["units"] if rec["unit_id"] == unit), None)
    if rec is None:
        raise ValueError(f"Unit {unit!r} is absent from the Pass 2 manifest")
    mei = Path(args.mei or rec["mei"]).absolute()
    stage3_source = Path(rec["mei"]).absolute()
    if args.commit_ledger and mei != stage3_source:
        raise ValueError("A ledger commit must use the live Stage 3 unit as input")
    if args.commit_ledger and not args.work_key:
        raise ValueError("--work-key is required with --commit-ledger")

    bundles = _read(rec["bundles"])
    ops_source = args.ops.read_bytes()
    ops = _load_ops(json.loads(ops_source), bundles)
    ties = _read(args.cross_page_ties) if args.cross_page_ties else manifest["cross_page_ties"]
    endids = cross_page_endpoints(ties, rec["bsb_image_number"])
    input_digest = sha256_file(mei)
    if args.expected_input_sha256 and input_digest != args.expected_input_sha256:
        raise RuntimeError(f"{unit}: unexpected input hash before applying lyrics")

    out.mkdir(parents=True, exist_ok=True)
    target = out / "mei" / f"{unit}_pass2.mei"
    if target.resolve() == mei.resolve():
        raise ValueError("Pass 2 staging output must be separate from its input")
    render_dir = out / "renders_with_lyrics" / unit
    report_path = out / "reports" / f"{unit}_pass2_report.json"
    with tempfile.TemporaryDirectory(prefix=".pass2-", dir=out) as tmp:
        snapshot = Path(tmp) / mei.name
        snapshot.write_bytes(mei.read_bytes())
        if sha256_file(snapshot) != input_digest:
            raise RuntimeError(f"{unit}: input changed during staging")
        candidate = Path(tmp) / target.name
        if ops:
            apply_patch_file(snapshot, ops, mei_out=candidate, strip_ppq=False, regen_accid_ges=False)
        else:
            candidate.write_bytes(snapshot.read_bytes())
        result = run_deterministic_gate(
            candidate, page_mode=True, require_lyrics=True, extra_tie_endids=endids,
            render_dir=render_dir, render_prefix="verovio_with_lyrics", render_measures=False,
            expected_pages=rec["rendered_pages"], expected_systems=rec["system_count"],
            schematron_cache_dir=args.schematron_cache,
        )
        atomic_write_bytes(target, candidate.read_bytes())
        result["file"] = str(target)
        entry = None
        if args.commit_ledger and result["passed"] and ops:
            recorded = apply_and_record_ledger_ops(
                mei, ops, mei_out=mei, ledger_path=Path(manifest["stage3_dir"]) / LEDGER_FILENAME,
                work_key=args.work_key, unit_id=unit, target_scope="page", stage=args.stage,
                classification="accepted", author=args.author, model_revision=args.model_revision,
                strip_ppq=False, regen_accid_ges=False, evidence={"ops_sha256": sha256_bytes(ops_source)},
                expected_input_sha256=input_digest,
                validation_result={"passed": True, "lyric_lint": result["stages"]["lyric_lint"]},
            )
            entry = recorded["ledger_entry"]
            if entry["expected_input_sha256"] != input_digest or entry["output_sha256"] != sha256_file(target):
                raise RuntimeError(f"{unit}: ledger entry differs from the gated edit")
        report = {
            "unit_id": unit, "mei": str(target), "input_sha256": input_digest, "output_sha256": sha256_file(target),
            "gate": result, "accepted_ops": ops if result["passed"] else [], "ledger_entry": entry,
            "report": str(report_path),
        }
        atomic_write_json(report_path, report)
    return report


def stitch_check(args) -> dict:
    out = args.out_dir.absolute()
    manifest = _manifest(args)
    ties = _read(args.cross_page_ties) if args.cross_page_ties else manifest["cross_page_ties"]
    units = manifest["units"]
    pages = []
    for rec in units:
        staged = out / "mei" / f"{rec['unit_id']}_pass2.mei"
        source = rec["mei"] if args.stage3 or not staged.is_file() else staged
        pages.append(dict(rec, mei=str(source)))
    cfg = load_edition_config(REPO_ROOT)
    roles = cfg.roles_for_clefs(opening_staff_clefs(ET.parse(pages[0]["mei"]).getroot())) if pages else {}
    result = lint_stitched_work_lyrics(pages, cross_page_ties=ties, staff_roles=roles)
    failures = set()
    for finding in result["blocking_errors"]:
        for location in (finding, finding.get("previous", {})):
            if location.get("unit_id") is not None:
                failures.add((location["unit_id"], location["system"]))
    result["failing_systems"] = sorted(failures)
    result["units"] = [{**rec, "sha256": sha256_file(rec["mei"])} for rec in pages]
    atomic_write_json(out / "stitched_lyric_report.json", result)
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    prep = sub.add_parser("prepare")
    prep.add_argument("--stage0-dir", type=Path, required=True)
    prep.add_argument("--stage3-dir", type=Path, required=True)
    prep.add_argument("--pages", nargs="+", type=int)
    prep.add_argument("--units", nargs="+")
    apply = sub.add_parser("apply-unit")
    apply.add_argument("--unit", required=True)
    apply.add_argument("--ops", "--system-outputs", dest="ops", required=True, type=Path)
    apply.add_argument("--mei", type=Path, help="Override the input MEI for staging")
    apply.add_argument("--commit-ledger", action="store_true")
    apply.add_argument("--work-key")
    apply.add_argument("--stage", choices=("pass2_lyrics", "pass2_audit"), default="pass2_lyrics")
    apply.add_argument("--author", default="pass2_work_lyrics")
    apply.add_argument("--model-revision")
    apply.add_argument("--expected-input-sha256")
    apply.add_argument("--schematron-cache", default=DEFAULT_SCHEMATRON_CACHE, type=Path)
    stitch = sub.add_parser("stitch-check")
    stitch.add_argument("--stage3", action="store_true", help="Check the live Stage 3 inputs instead of staging outputs")
    for mode in (prep, apply, stitch):
        mode.add_argument("--cross-page-ties", type=Path)
        mode.add_argument("--out-dir", required=True, type=Path)
    for mode in (apply, stitch):
        mode.add_argument("--manifest", type=Path)

    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            result = prepare(args)
            summary = {"units": [rec["unit_id"] for rec in result["units"]],
                       "manifest": str(args.out_dir / "pass2_manifest.json")}
        elif args.command == "apply-unit":
            result = apply_unit(args)
            summary = {"passed": result["gate"]["passed"], "report": result["report"], "mei": result["mei"],
                       "ledger_entry_id": (result["ledger_entry"] or {}).get("entry_id")}
        else:
            result = stitch_check(args)
            summary = {
                "passed": not result["blocking_errors"], "status": result["status"],
                "error_count": len(result["blocking_errors"]), "warning_count": len(result["warnings"]),
                "failing_systems": result["failing_systems"],
                "reconstructed_text": {key: v["text"] for key, v in result["reconstructed_text"].items()},
            }
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        print(f"Pass 2 {args.command}: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if summary.get("passed", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
