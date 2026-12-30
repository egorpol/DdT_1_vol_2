"""Antigravity run_workflow entry point for Latin underlay after Stage 3b.

Required args are work_key, stage0_dir and stage3_dir. Optional args include out_dir, pages, units,
work_context, cross_page_ties (JSON path or records), max_rounds, model,
audit_model, skip_audit, commit_ledger, commit_partial, author, model_revision,
max_parallel_pages, max_audit_systems, resume.
"""
import inspect
import json
import os
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from copy import deepcopy
from pathlib import Path

ROOT = Path(WORKSPACES[0])
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from ai_editorial_loop.lyric_lint import MEI, XML_ID
from ai_editorial_loop.op_registry import validate_ops
from ai_editorial_loop.process_work_common import parse_bool_arg, resolve_model_revision, run_with_agent_timeout
from ai_editorial_loop.pass2_lyrics_common import (
    PASS2_AUDIT_SCHEMA, PASS2_SYSTEM_SCHEMA, PASS2_WORKFLOW_VERSION,
    build_pass2_audit_prompt, build_pass2_retry_prompt, build_pass2_round1_prompt,
    bundle_note_measures, normalize_lyric_op, note_underlay, pass2_audit_standing_instructions,
    pass2_standing_instructions, system_lyrics_ops,
)
from edition_pipeline.edition_config import load_edition_config
from edition_pipeline.exceptions import ReceiptVerificationError
from edition_pipeline.fingerprints import normalize_repo_path, sha256_file, sha256_json
from edition_pipeline.ledger import LEDGER_FILENAME, verify_ledger_chain
from edition_pipeline.receipts import COMPLETED, atomic_write_bytes, atomic_write_json, build_pass2_receipt, verify_pass2_receipt
from edition_pipeline.telemetry import (
    aggregate_telemetry_records, build_child_call_record, count_prompt_images, load_telemetry_file,
    overlay_enriched_revisions, read_agent_tokens, resumed_call_wrapper, subtract_token_usage, utc_now,
)

WORK_KEY = args["work_key"]
STAGE0 = ROOT / args["stage0_dir"]
STAGE3 = ROOT / args["stage3_dir"]
OUT = ROOT / args.get("out_dir", f"validation/runs/{WORK_KEY}/pass2")
MAX_ROUNDS = int(args.get("max_rounds", 2))
MAX_PARALLEL = int(args.get("max_parallel_pages", 3))
MAX_AUDIT_SYSTEMS = int(args.get("max_audit_systems", 2))
AGENT_TIMEOUT_SECONDS = int(args.get("agent_timeout_seconds", 600))
RESUME = parse_bool_arg(args, "resume", True)
COMMIT = parse_bool_arg(args, "commit_ledger", True)
COMMIT_PARTIAL = parse_bool_arg(args, "commit_partial", False)
SKIP_AUDIT = parse_bool_arg(args, "skip_audit", False)
MODEL = args.get("model", "inherit")
AUDIT_MODEL = args.get("audit_model", "inherit")
AUTHOR = args.get("author", "pass2_work_lyrics")
MODEL_REVISION = resolve_model_revision(
    MODEL, args.get("model_revision"), parent_conversation_id=globals().get("CONVERSATION_ID"),
)
CONTEXT = args.get("work_context")
CONFIG = load_edition_config(ROOT)
_VENV_PYTHON = ROOT / ".venv" / "bin" / "python"
PYTHON = str(_VENV_PYTHON) if _VENV_PYTHON.is_file() and os.access(_VENV_PYTHON, os.X_OK) else sys.executable
CLI = ROOT / "scripts/pass2_apply_and_gate.py"
MANIFEST_PATH = OUT / "pass2_manifest.json"
RECEIPT_PATH = OUT / "pass2_lyrics_receipt.json"
TELEMETRY_PATH = OUT / "pass2_telemetry.json"
LEDGER_PATH = STAGE3 / LEDGER_FILENAME
try:
    TOKENS_USED_FN = tokens_used
except NameError:
    TOKENS_USED_FN = None
try:
    WITH_BUDGET_FN = with_budget
except NameError:
    WITH_BUDGET_FN = None
try:
    PARENT_CONVERSATION_ID = CONVERSATION_ID
except NameError:
    PARENT_CONVERSATION_ID = None
try:
    PARENT_STEP_INDEX = STEP_INDEX
except NameError:
    PARENT_STEP_INDEX = None
try:
    BudgetExceeded
except NameError:
    class BudgetExceeded(Exception):
        pass
try:
    phase
except NameError:
    def phase(_):
        pass
START = time.monotonic()
calls = []
phases = []
artifacts = {}


def read(path):
    return json.loads(Path(path).read_bytes())


def run_cli(command, *options, out=OUT, accepted=(0,)):
    start = time.monotonic()
    proc = subprocess.run(
        [PYTHON, str(CLI), command, "--out-dir", str(out), *map(str, options)],
        cwd=ROOT, env=dict(os.environ, LC_NUMERIC="C"), capture_output=True, text=True,
    )
    phases.append({"name": command, "wall_seconds": time.monotonic() - start})
    if proc.returncode not in accepted or not proc.stdout.strip():
        raise RuntimeError(f"Pass 2 {command} exited {proc.returncode}\n{proc.stdout}\n{proc.stderr}")
    return json.loads(proc.stdout)


def prompt_images(bundles, audit=False):
    for bundle in bundles:
        yield {
            "facs_system": bundle["facs_system_png"],
            "verovio_system": bundle["verovio_with_lyrics"] if audit else bundle["verovio_system_png"],
            "facs_measure": [] if audit else [m["facs_measure_png"] for m in bundle["measures"]],
        }


async def agent_call(unit, scope, round_label, prompt, instructions, schema, model, stage, images, validate, *, normalize=None):
    image_usage = count_prompt_images(list(images))
    image_hashes = {}
    cache_prompt = prompt
    for raw_path in sorted(image_usage["images"], key=len, reverse=True):
        image_path = Path(raw_path)
        relative = normalize_repo_path(image_path, ROOT)
        image_hashes[relative] = sha256_file(ROOT / image_path)
        cache_prompt = cache_prompt.replace(raw_path, relative)
    cache_key = sha256_json({
        "workflow_version": PASS2_WORKFLOW_VERSION, "unit": unit, "scope": scope, "stage": stage,
        "round": round_label, "model": model, "model_revision": MODEL_REVISION,
        "instructions": instructions, "prompt": cache_prompt, "schema": schema,
        "images": image_hashes,
    })
    path = OUT / "checkpoints" / f"{cache_key}.json"
    if RESUME and path.is_file():
        try:
            cached = read(path)
            if cached["result_sha256"] == sha256_json(cached["result"]):
                validate(cached["result"])
                calls.append(resumed_call_wrapper(
                    cached["telemetry"], parent_conversation_id=PARENT_CONVERSATION_ID,
                    parent_step_index=PARENT_STEP_INDEX,
                ))
                artifacts[f"response:{cache_key}"] = path
                return cached["result"], None
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            pass
    start, utc_start = time.monotonic(), utc_now()
    result = raw_result = error = failure = None
    role = f"{stage} {unit} ({scope})"
    call_state = {"handle": None, "before": None}

    async def _invoke():
        if inspect.iscoroutinefunction(agent):
            return await agent(f"{instructions}\n\n{prompt}", schema=schema, role=role, model=model)
        h = agent(instructions, schema=schema, role=role, model=model)
        call_state["handle"] = h
        if callable(h):
            call_state["before"] = read_agent_tokens(h, tokens_used_fn=TOKENS_USED_FN)
            return await h(prompt)
        if inspect.isawaitable(h):
            if not inspect.iscoroutine(h):
                return await h
            h.close()
            h2 = agent(f"{instructions}\n\n{prompt}", schema=schema, role=role, model=model)
            call_state["handle"] = h2
            return await h2
        raise TypeError("Pass 2 agent must return a callable handle or awaitable")

    try:
        raw_result = await run_with_agent_timeout(
            _invoke,
            timeout_seconds=AGENT_TIMEOUT_SECONDS,
            with_budget_fn=WITH_BUDGET_FN,
            budget_exceeded_cls=BudgetExceeded,
        )
        result = normalize(raw_result) if normalize is not None else raw_result
        validate(result)
    except (Exception, BudgetExceeded) as exc:
        failure = exc
        error = str(exc) or type(exc).__name__
        log(f"{role}: {error}")
    handle = call_state["handle"]
    before = call_state["before"]
    after = read_agent_tokens(handle, tokens_used_fn=TOKENS_USED_FN)
    record = build_child_call_record(
        stage=stage, unit_id=unit, scope_id=scope, round_label=round_label, role=role, model=model,
        model_revision=MODEL_REVISION, agent_handle=handle,
        parent_conversation_id=PARENT_CONVERSATION_ID, parent_step_index=PARENT_STEP_INDEX,
        tokens=subtract_token_usage(after, before) if after is not None else None,
        image_count=image_usage["image_count"], image_breakdown=image_usage["image_breakdown"],
        wall_seconds=time.monotonic() - start, started_utc=utc_start,
        finished_utc=utc_now(), status="error" if error else "ok",
    )
    if failure is None:
        atomic_write_json(path, {"result": result, "result_sha256": sha256_json(result), "telemetry": record})
        artifacts[f"response:{cache_key}"] = path
    else:
        record.update(error_class=type(failure).__name__, error_message=error)
        attempt = 1
        attempt_path = OUT / "attempts" / f"{unit}_{scope}_{round_label}_{attempt}.json"
        while attempt_path.exists():
            attempt += 1
            attempt_path = OUT / "attempts" / f"{unit}_{scope}_{round_label}_{attempt}.json"
        try:
            sha256_json(raw_result)
        except (ValueError, TypeError):
            raw_result = repr(raw_result)
        atomic_write_json(attempt_path, {
            "unit": unit, "scope": scope, "round_label": round_label,
            "error_class": type(failure).__name__, "error_message": error,
            "raw_result": raw_result, "telemetry": record,
        })
    calls.append(record)
    if isinstance(failure, BudgetExceeded):
        raise failure
    return result, error


async def run_waves(jobs, units, worker):
    results = []
    width = MAX_PARALLEL if MAX_PARALLEL > 0 else len(units)
    for position in range(0, len(units), width):
        wave = set(units[position:position + width])
        selected = [job for job in jobs if job[0] in wave]
        if selected:
            results.extend(await parallel(selected, worker))
    return results


def transcription_ops(result, bundle):
    """Treat the reading as a full verse-1 transcription of this system."""
    desired = {}
    for op in system_lyrics_ops(result, bundle):
        if op["verse_n"] != "1":
            raise ValueError("Pass 2 transcriptions must use verse 1")
        desired[op["note_id"]] = op
    ops = []
    for measure in bundle["measures"]:
        for staff in measure["staves"]:
            for layer in staff["layers"]:
                for note in layer["notes"]:
                    nid = note["note_id"]
                    old = next((syl for syl in note["existing_syl"] if syl["verse_n"] == "1"), None)
                    op = desired.get(nid)
                    if old is not None and op is None:
                        ops.append({"op": "clear_syl", "note_id": nid, "verse_n": "1"})
                    elif op is not None and (old is None or any(
                        old[field] != op.get(field) for field in ("text", "wordpos", "con", "fontstyle")
                    )):
                        ops.append(op)
    return ops


def apply(unit, ops, *, stage, out, digest, source=None, commit=False):
    ops_path = out / "ops" / f"{unit}.json"
    atomic_write_json(ops_path, ops)
    options = [
        "--manifest", MANIFEST_PATH, "--unit", unit, "--ops", ops_path,
        "--stage", stage, "--expected-input-sha256", digest,
        "--schematron-cache", OUT / ".schematron_cache",
    ]
    if source is not None:
        options.extend(["--mei", source])
    if commit:
        options.extend(["--commit-ledger", "--work-key", WORK_KEY, "--author", AUTHOR])
        if MODEL_REVISION is not None:
            options.extend(["--model-revision", MODEL_REVISION])
    summary = run_cli("apply-unit", *options, out=out, accepted=(0, 1))
    artifacts[f"report:{out.name}:{unit}"] = Path(summary["report"])
    artifacts[f"ops:{out.name}:{unit}"] = ops_path
    return read(summary["report"])


def stitch(*, out=OUT, stage3=False):
    opts = ["--manifest", MANIFEST_PATH]
    if stage3:
        opts.append("--stage3")
    run_cli("stitch-check", *opts, out=out, accepted=(0, 1))
    return read(out / "stitched_lyric_report.json")


def retry_findings(reports, stitched, bundles, agent_errors):
    retry = defaultdict(list)
    failing_systems = defaultdict(set)
    for key, error in agent_errors.items():
        retry[key].append({"check": "invalid_system_reading", "message": error})
        failing_systems[key[0]].add(key[1])
    by_measure = {unit: {m["measure_id"]: b["system"] for b in unit_bundles for m in b["measures"]}
                  for unit, unit_bundles in bundles.items()}
    for unit, report in reports.items():
        for finding in report["gate"]["blocking_errors"]:
            systems = {by_measure[unit].get(finding.get("measure_id"))}
            if previous := finding.get("previous"):
                systems.add(by_measure[unit].get(previous.get("measure_id")))
            if finding["check"] == "lyrics_missing" and failing_systems[unit]:
                systems = failing_systems[unit]
            elif finding["check"] == "lyrics_missing" or systems == {None}:
                systems = {b["system"] for b in bundles[unit]}
            for system in systems - {None}:
                retry[unit, system].append(finding)
    for finding in stitched["blocking_errors"]:
        for location in (finding, finding.get("previous", {})):
            unit = location.get("unit_id")
            if unit in by_measure:
                if finding["check"] == "lyrics_missing":
                    systems = failing_systems[unit] or {b["system"] for b in bundles[unit]}
                    for system in systems:
                        retry[unit, system].append(finding)
                    continue
                system = by_measure[unit].get(location.get("measure_id"), location.get("system"))
                retry[unit, system].append(finding)
    return retry


def commit_pages(reports, ops_by_unit, units, stage):
    for unit in units:
        if not ops_by_unit[unit]:
            continue
        staged = reports[unit]
        recorded = apply(unit, ops_by_unit[unit], stage=stage, out=OUT / f"commit_{stage}",
                         digest=staged["input_sha256"], commit=True)
        if not recorded["ledger_entry"] or recorded["output_sha256"] != staged["output_sha256"]:
            raise RuntimeError(f"{unit}: the ledger commit failed to reproduce the gated candidate")


def slice_warnings(unit, selected, report, stitched):
    systems = {b["system"] for b in selected}
    measures = {m["measure_id"]: b["system"] for b in selected for m in b["measures"]}
    warnings = {}
    fields = ("measure_id", "staff_n", "layer_n", "xml_id", "check", "message")
    for finding in (*report["gate"]["warnings"], *stitched["warnings"]):
        if finding.get("stage") != "lyric_lint" or finding.get("unit_id", unit) != unit:
            continue
        if finding.get("system", measures.get(finding.get("measure_id"))) in systems:
            warnings.setdefault(tuple(finding.get(field) for field in fields), finding)
    return list(warnings.values())


async def audit(bundles, reports, stitched, unit_ids):
    jobs = []
    texted = {}
    for unit, unit_bundles in bundles.items():
        root = ET.parse(reports[unit]["mei"]).getroot()
        by_note = {n.get(XML_ID): note_underlay(n) for n in root.iter(f"{MEI}note")}
        texted[unit] = {nid for nid, syllables in by_note.items() if any(s["verse_n"] == "1" for s in syllables)}
        renders = {item["system"]: item["png"] for item in reports[unit]["gate"]["verovio"]["systems"]}
        enriched = deepcopy(unit_bundles)
        for bundle in enriched:
            bundle.pop("verovio_system_png", None)
            bundle["verovio_with_lyrics"] = renders[bundle["system"]]
            for measure in bundle["measures"]:
                measure.pop("facs_measure_png", None)
                for staff in measure["staves"]:
                    for layer in staff["layers"]:
                        for note in layer["notes"]:
                            note["existing_syl"] = by_note[note["note_id"]]
        size = (len(enriched) + 1) // 2
        if MAX_AUDIT_SYSTEMS > 0:
            size = min(size, MAX_AUDIT_SYSTEMS)
        size = max(1, size)
        jobs.extend((unit, enriched[start:start + size]) for start in range(0, len(enriched), size))

    async def verify(job, prior_error=None):
        unit, selected = job
        systems = [b["system"] for b in selected]
        anchors = {nid for b in selected for nid in bundle_note_measures(b)}

        def validate(result):
            if result["unit_id"] != unit or result["systems_audited"] != systems:
                raise ValueError("Audit unit or systems do not match the assigned slice")
            if result["verified_clean"] is True and (result["findings"] or result["ops"]):
                raise ValueError("Audit verified_clean is inconsistent with findings or ops")
            edited = set()
            for op in validate_ops(result["ops"], stage="pass2", scope="page"):
                nid = op["note_id"].strip().removeprefix("#")
                if nid not in anchors or op.get("verse_n", "1") != "1":
                    raise ValueError("Audit op is outside the assigned notes or verse 1")
                if nid in edited or op["op"] == "clear_syl" and nid not in texted[unit]:
                    raise ValueError(f"Audit op repeats an anchor or clears missing underlay on {nid}")
                edited.add(nid)

        prompt = build_pass2_audit_prompt(
            selected, reconstructed_text=stitched["reconstructed_text"], work_context=CONTEXT,
            warnings=slice_warnings(unit, selected, reports[unit], stitched),
        )
        if prior_error is not None:
            prompt += f"\nPrior audit response was rejected. Correct this error before returning JSON:\n{prior_error}"
        result, error = await agent_call(
            unit, ",".join(map(str, systems)), "audit" if prior_error is None else "audit_retry",
            prompt, pass2_audit_standing_instructions(CONFIG),
            PASS2_AUDIT_SCHEMA, AUDIT_MODEL, "pass2_audit", prompt_images(selected, audit=True), validate,
            normalize=lambda result: {**result, "ops": [normalize_lyric_op(op) for op in result["ops"]]},
        )
        return job, result, error

    ops = {unit: [] for unit in unit_ids}
    review = False
    outputs = await run_waves(jobs, unit_ids, verify)
    retries = [(job[0], job, error) for job, _, error in outputs if error is not None]

    async def retry(item):
        return await verify(item[1], item[2])

    outputs = [item for item in outputs if item[2] is None] + await run_waves(retries, unit_ids, retry)
    # Keep page ops in system order regardless of which slices needed a retry.
    outputs.sort(key=lambda item: (item[0][0], item[0][1][0]["system"]))
    failed_slices = []
    for (unit, selected), result, error in outputs:
        if error is not None:
            review = True
            failed_slices.append({"unit": unit, "systems": [b["system"] for b in selected], "error": error})
            continue
        ops[unit].extend(result["ops"])
        fixed = {op["note_id"].strip().removeprefix("#") for op in result["ops"]}
        if not result["verified_clean"] and (
            not result["findings"] or any(f["note_id"].strip().removeprefix("#") not in fixed for f in result["findings"])
        ):
            review = True
    if not any(ops.values()):
        return stitched, review, failed_slices

    audit_dir = OUT / "audit"
    candidates = {}
    for unit in unit_ids:
        source = reports[unit]
        candidates[unit] = apply(unit, ops[unit], stage="pass2_audit", out=audit_dir,
                                 source=source["mei"], digest=source["output_sha256"])
    checked = stitch(out=audit_dir)
    artifacts["audit_stitch_check"] = audit_dir / "stitched_lyric_report.json"
    if checked["blocking_errors"] or any(not report["gate"]["passed"] for report in candidates.values()):
        return stitched, True, failed_slices
    if COMMIT:
        commit_pages(candidates, ops, unit_ids, "pass2_audit")
    else:
        for unit in unit_ids:
            atomic_write_bytes(Path(reports[unit]["mei"]), Path(candidates[unit]["mei"]).read_bytes())
        checked = stitch()
    return checked, review, failed_slices


def ledger_allows_resume(path, receipt):
    entries = verify_ledger_chain(path) if path.is_file() else []
    expected_head = receipt.get("ledger_head_sha256")
    if expected_head is None:
        return not entries
    index = next((i for i, entry in enumerate(entries) if entry["entry_sha256"] == expected_head), None)
    if index is None:
        return False
    units = set(receipt["units"])
    return not any(entry.get("target_scope") == "page" and entry.get("unit_id") in units
                   for entry in entries[index + 1:])


async def run():
    if MAX_ROUNDS < 1:
        raise ValueError("max_rounds must be at least one")
    options = ["--stage0-dir", STAGE0, "--stage3-dir", STAGE3]
    for key in ("pages", "units"):
        if args.get(key):
            options.extend([f"--{key}", *args[key]])
    ties = args.get("cross_page_ties")
    if isinstance(ties, (dict, list)):
        ties_path = OUT / "cross_page_ties_input.json"
        atomic_write_json(ties_path, ties)
        options.extend(["--cross-page-ties", ties_path])
    elif ties:
        ties_path = ROOT / ties
        options.extend(["--cross-page-ties", ties_path])
    else:
        ties_path = STAGE3 / "cross_page_ties.json"
    context = {
        "args": {key: value for key, value in args.items()
                 if key not in {"resume", "agent_timeout_seconds"}
                 and not (key == "cross_page_ties" and value in (None, ""))},
        "workflow_version": PASS2_WORKFLOW_VERSION,
        "stage0_manifest_sha256": sha256_file(STAGE0 / "stage0_manifest.json"),
        "cross_page_ties_sha256": sha256_file(ties_path) if ties_path.is_file() else None,
        "system_schema": PASS2_SYSTEM_SCHEMA, "audit_schema": PASS2_AUDIT_SCHEMA,
        "instructions": [pass2_standing_instructions(CONFIG), pass2_audit_standing_instructions(CONFIG)],
    }
    fingerprint = sha256_json({**context, "model_revision": MODEL_REVISION})
    if RESUME and RECEIPT_PATH.is_file():
        try:
            receipt = verify_pass2_receipt(RECEIPT_PATH, root=ROOT)
            receipt_context = receipt.get("context_sha256")
            compatible = receipt_context == fingerprint
            if not compatible and receipt_context == sha256_json(context):
                compatible = MODEL_REVISION is None
                if MODEL_REVISION is not None:
                    telemetry_path = ROOT / receipt["artifacts"]["telemetry"]["path"]
                    telemetry = load_telemetry_file(telemetry_path)
                    if telemetry is not None:
                        enriched = overlay_enriched_revisions(telemetry_path, telemetry)
                        compatible = enriched is not telemetry and enriched.get("model_revisions") == [MODEL_REVISION]
            if receipt["status"] in COMPLETED and compatible:
                live_outputs = {rec["unit_id"]: sha256_file(Path(rec["mei"])) for rec in read(MANIFEST_PATH)["units"]}
                if live_outputs != receipt.get("stage3_output_sha256"):
                    raise ReceiptVerificationError("The live Stage 3 pages differ from the Pass 2 receipt")
                if COMMIT and not ledger_allows_resume(LEDGER_PATH, receipt):
                    raise ReceiptVerificationError("The live page ledger differs from the Pass 2 receipt")
                log(f"Pass 2: resumed {receipt['status']} receipt {RECEIPT_PATH}")
                return {"status": receipt["status"], "resumed": True, "receipt": str(RECEIPT_PATH)}
        except (OSError, RuntimeError):
            pass

    phase("Pass 2 preparation")
    log("Pass 2: preparing Stage 3 systems and unruled facsimile crops")
    run_cli("prepare", *options)
    manifest = read(MANIFEST_PATH)
    units = {rec["unit_id"]: rec for rec in manifest["units"]}
    unit_ids = list(units)
    bundles = {unit: read(rec["bundles"]) for unit, rec in units.items()}
    artifacts["manifest"] = MANIFEST_PATH
    artifacts.update({f"bundle:{unit}": Path(rec["bundles"]) for unit, rec in units.items()})
    by_system = {(unit, b["system"]): b for unit, unit_bundles in bundles.items() for b in unit_bundles}
    if not by_system:
        raise RuntimeError("Pass 2 prepare returned no systems")
    readings, per_system_ops, reports = {}, {}, {}
    pending = dict.fromkeys(by_system, [])
    for round_num in range(1, MAX_ROUNDS + 1):
        active = sorted(pending)
        phase(f"Pass 2 transcription round {round_num}")
        log(f"Pass 2: transcription round {round_num}, {len(active)} systems")

        async def transcribe(key):
            unit, system = key
            bundle = by_system[key]
            if round_num == 1:
                prompt = build_pass2_round1_prompt(bundle, work_context=CONTEXT)
            else:
                prompt = build_pass2_retry_prompt(
                    dict(bundle, work_context=CONTEXT, previous_reading=readings.get(key)), pending[key], round_num,
                )
            result, error = await agent_call(
                unit, str(system), f"round{round_num}", prompt, pass2_standing_instructions(CONFIG),
                PASS2_SYSTEM_SCHEMA, MODEL, "pass2_lyrics", prompt_images([bundle]),
                lambda result: transcription_ops(result, bundle),
            )
            return key, result, error

        failed = {}
        for key, result, error in await run_waves(active, unit_ids, transcribe):
            if error is None:
                readings[key] = result
                per_system_ops[key] = transcription_ops(result, by_system[key])
            else:
                failed[key] = error
        ops = {unit: [op for b in bundles[unit] for op in per_system_ops.get((unit, b["system"]), [])]
               for unit in unit_ids}
        for unit in dict.fromkeys(key[0] for key in active):
            reports[unit] = apply(unit, ops[unit], stage="pass2_lyrics", out=OUT,
                                  digest=units[unit]["input_sha256"])
        stitched = stitch()
        pending = retry_findings(reports, stitched, bundles, failed)
        if not pending and not stitched["blocking_errors"]:
            break

    clean = not pending and not stitched["blocking_errors"]
    if COMMIT and (clean or COMMIT_PARTIAL):
        held = {unit for unit, _ in pending}
        accepted = [unit for unit in unit_ids if unit not in held and reports[unit]["gate"]["passed"]]
        commit_pages(reports, ops, accepted, "pass2_lyrics")
    review = any(m.get("doubts") for result in readings.values() for m in result["measures"])
    failed_audit_slices = []
    if clean and not SKIP_AUDIT:
        phase("Pass 2 independent audit")
        log("Pass 2: independently auditing half-page slices")
        stitched, audit_review, failed_audit_slices = await audit(bundles, reports, stitched, unit_ids)
        review |= audit_review
    staged_outputs = {rec["unit_id"]: rec for rec in stitched["units"]}
    artifacts.update({f"output:{unit}": Path(rec["mei"]) for unit, rec in staged_outputs.items()})
    if any(not path.resolve().is_relative_to(OUT.resolve()) for path in artifacts.values()):
        raise RuntimeError("Pass 2 receipt artifacts must be inside the Pass 2 output directory")
    stage3_outputs = {unit: sha256_file(Path(rec["mei"])) for unit, rec in units.items()}
    if clean and COMMIT:
        stitched = stitch(stage3=True)
        stage3_outputs = {rec["unit_id"]: rec["sha256"] for rec in stitched["units"]}
        if stage3_outputs != {unit: rec["sha256"] for unit, rec in staged_outputs.items()}:
            raise RuntimeError("Stage 3 changed after the Pass 2 commits")
        clean = not stitched["blocking_errors"]

    ledger_head = None
    if COMMIT and LEDGER_PATH.is_file():
        checkpoint = OUT / "pass2_ledger_checkpoint.jsonl"
        atomic_write_bytes(checkpoint, LEDGER_PATH.read_bytes())
        entries = verify_ledger_chain(checkpoint)
        ledger_head = entries[-1]["entry_sha256"] if entries else None
        artifacts["ledger_checkpoint"] = checkpoint
    artifacts["stitched_report"] = OUT / "stitched_lyric_report.json"
    atomic_write_json(artifacts["stitched_report"], stitched)
    status = "incomplete" if not clean else "completed_with_review" if review else "verified"
    atomic_write_json(TELEMETRY_PATH, aggregate_telemetry_records(
        calls, local_phases=phases, workflow_wall_seconds=time.monotonic() - START, stage="pass2_lyrics",
        metadata={"work_key": WORK_KEY, "status": status, "failing_systems": sorted(pending),
                  "failed_audit_slices": failed_audit_slices, "model_revision": MODEL_REVISION},
    ))
    artifacts["telemetry"] = TELEMETRY_PATH
    atomic_write_json(RECEIPT_PATH, build_pass2_receipt(
        work_key=WORK_KEY, root=ROOT, artifacts=artifacts, status=status, units=unit_ids,
        context_sha256=fingerprint, workflow_version=PASS2_WORKFLOW_VERSION, ledger_head_sha256=ledger_head,
        stage3_input_sha256={unit: rec["input_sha256"] for unit, rec in units.items()},
        stage3_output_sha256=stage3_outputs,
        committed=COMMIT and (clean or COMMIT_PARTIAL), audit_skipped=SKIP_AUDIT, failing_systems=sorted(pending),
    ))
    return {"status": status, "receipt": str(RECEIPT_PATH), "telemetry": str(TELEMETRY_PATH),
            "failing_systems": sorted(pending), "failed_audit_slices": failed_audit_slices}


print(json.dumps(await run(), ensure_ascii=False))
