"""Pure-stdlib helpers for chaining Stage 2 -> Stage 3a -> Stage 3b -> Pass 2 in one workflow.

Kept strictly standard-library-only so Antigravity `run_workflow` scripts (system python3)
and `.venv/bin/python` pytest suites can both import this module directly.
"""
from __future__ import annotations

import ast
import asyncio
import inspect
import json
import math
import os
import re
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from edition_pipeline.cross_page_ties import (
    MEI,
    XML_ID,
    _flatten_layer_events,
    _local,
    _match_note_pairs,
    _parent_map,
)
from edition_pipeline.edition_config import EditionConfig, load_edition_config
from edition_pipeline.fingerprints import sha256_file
from edition_pipeline.ledger import LEDGER_FILENAME, verify_ledger_chain
from edition_pipeline.receipts import atomic_write_bytes, atomic_write_json
from edition_pipeline.telemetry import TOKEN_KEYS, add_token_breakdowns, build_child_call_record, zero_token_breakdown
from edition_pipeline.work_spec import validate_cross_page_ties

_STAFF_MENTION_RE = re.compile(r"(?:\bstaff\s*|\bs)(\d+)\b", re.I)
_STRAY_CONTROL_TAGS = ("dir", "dynam", "fermata", "artic", "hairpin")
_SYSTEM_HEADING_RE = re.compile(r"^## System (\d+)\b([^\n]*)$", re.M)
_MEASURE_HEADING_RE = re.compile(r"^### m\.([^\s(]+)\s*\(`([^`]+)`[^\n]*$", re.M)


class AgentTimeoutError(RuntimeError):
    """Raised when a single child agent exceeds its per-call wall-clock timeout."""


async def run_with_agent_timeout(
    run_fn: Any,
    *,
    timeout_seconds: float,
    with_budget_fn: Any = None,
    budget_exceeded_cls: type[BaseException] | None = None,
) -> Any:
    """Run an async zero-arg child-agent factory under an optional wall-clock timeout.

    Uses Antigravity's ``with_budget(..., max_seconds=...)`` when available (binding any
    agent created inside ``run_fn`` to that scope), falling back to ``asyncio.wait_for``.
    Never swallows ``asyncio.CancelledError`` or outer ``BudgetExceeded`` exceptions.
    """
    limit = float(timeout_seconds or 0)
    if limit <= 0:
        return await run_fn()
    if with_budget_fn is not None:
        exc_types = (budget_exceeded_cls,) if budget_exceeded_cls is not None else ()
        try:
            return await with_budget_fn(run_fn, max_seconds=limit)
        except exc_types as exc:
            raise AgentTimeoutError(f"Agent exceeded wall-clock timeout ({limit:g}s): {exc}") from exc
    try:
        return await asyncio.wait_for(run_fn(), timeout=limit)
    except asyncio.TimeoutError as exc:
        raise AgentTimeoutError(f"Agent exceeded wall-clock timeout ({limit:g}s)") from exc


def _parse_system_block(system_md: str) -> tuple[int, str, list[tuple[str, str, str]]]:
    """Return (system_no, system_preamble_without_measures, [(measure_n, measure_id, block_text)])."""
    m_sys = _SYSTEM_HEADING_RE.search(system_md)
    if not m_sys:
        raise ValueError("Slice markdown missing '## System N' heading")
    sys_no = int(m_sys.group(1))
    matches = list(_MEASURE_HEADING_RE.finditer(system_md))
    if not matches:
        return sys_no, system_md.strip(), []
    preamble = system_md[:matches[0].start()].strip()
    blocks: list[tuple[str, str, str]] = []
    for idx, match in enumerate(matches):
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(system_md)
        blocks.append((match.group(1).strip(), match.group(2).strip(), system_md[match.start():end].strip()))
    return sys_no, preamble, blocks


def _rewrite_system_count(preamble: str, count: int) -> str:
    return re.sub(r"^(## System \d+)\s*\(\d+\s+measures?\)", rf"\1 ({count} measures)", preamble, count=1, flags=re.M)


def split_blind_slice_markdown(slice_md: str, *, max_bars: int = 0) -> list[dict[str, Any]]:
    """Split a Stage 3a slice markdown into balanced chunks by system or by measure.

    - ``max_bars <= 0`` (bisect mode for split-on-timeout): splits into 2 balanced halves
      (by systems if >=2 systems, otherwise by measures within the single system).
    - ``max_bars > 0`` (chunk mode): splits any system with > max_bars measures into
      balanced chunks of at most ``max_bars`` measures each.
    """
    parts = re.split(r"(?=^## System \d+\b)", slice_md, flags=re.M)
    header = parts[0].strip()
    sys_sections = [p.strip() for p in parts[1:] if p.strip()]
    if not sys_sections:
        raise ValueError("No system sections found in slice markdown")

    parsed = [_parse_system_block(sec) for sec in sys_sections]

    def _chunk_from_systems(items: list[tuple[int, str, list[tuple[str, str, str]]]]) -> dict[str, Any]:
        md_parts = [header] if header else []
        mids: list[str] = []
        mns: list[str] = []
        sys_nums: list[int] = []
        for sys_no, preamble, blocks in items:
            sys_nums.append(sys_no)
            sec_lines = [_rewrite_system_count(preamble, len(blocks))]
            for mn, mid, blk in blocks:
                mns.append(mn)
                mids.append(mid)
                sec_lines.append(blk)
            md_parts.append("\n\n".join(sec_lines))
        label = (
            f"Sys {sys_nums[0]}-{sys_nums[-1]}"
            if len(sys_nums) > 1 or not mns
            else f"Sys {sys_nums[0]} m.{mns[0]}-{mns[-1]}"
        )
        return {
            "markdown": "\n\n".join(md_parts),
            "measure_ids": mids,
            "measure_ns": mns,
            "systems": sys_nums,
            "part_label": label,
        }

    if max_bars <= 0:
        if len(parsed) >= 2:
            mid = math.ceil(len(parsed) / 2)
            return [_chunk_from_systems(parsed[:mid]), _chunk_from_systems(parsed[mid:])]
        sys_no, preamble, blocks = parsed[0]
        if len(blocks) < 2:
            return [_chunk_from_systems(parsed)]
        mid = math.ceil(len(blocks) / 2)
        return [
            _chunk_from_systems([(sys_no, preamble, blocks[:mid])]),
            _chunk_from_systems([(sys_no, preamble, blocks[mid:])]),
        ]

    chunks: list[dict[str, Any]] = []
    for sys_no, preamble, blocks in parsed:
        n = len(blocks)
        if n <= max_bars:
            chunks.append(_chunk_from_systems([(sys_no, preamble, blocks)]))
            continue
        k = math.ceil(n / max_bars)
        base, rem = divmod(n, k)
        pos = 0
        for idx in range(k):
            size = base + (1 if idx < rem else 0)
            chunks.append(_chunk_from_systems([(sys_no, preamble, blocks[pos:pos + size])]))
            pos += size
    return chunks


def merge_blind_slice_results(
    parts: list[dict[str, Any]],
    *,
    expected_measure_ids: list[str],
    expected_systems: list[int],
    expected_stem: str,
    expected_page: int,
) -> dict[str, Any]:
    """Merge validated blind Stage 3a sub-slice results into one unified slice payload."""
    by_id: dict[str, dict[str, Any]] = {}
    for part in parts:
        for meas in part.get("measures") or []:
            if not isinstance(meas, dict):
                continue
            mid = str(meas.get("measure_id") or "")
            if not mid:
                continue
            if mid in by_id:
                raise RuntimeError(f"Duplicate measure_id {mid!r} when merging Stage 3a sub-slices")
            by_id[mid] = meas
    missing = [mid for mid in expected_measure_ids if mid not in by_id]
    if missing:
        raise RuntimeError(f"Merged Stage 3a sub-slices missing measure_id(s): {missing}")
    ordered_measures = [by_id[mid] for mid in expected_measure_ids]
    extra = [mid for mid in by_id if mid not in set(expected_measure_ids)]
    if extra:
        raise RuntimeError(f"Merged Stage 3a sub-slices had unexpected measure_id(s): {extra}")

    m1_in: list[str] = []
    last_out: list[str] = []
    summaries: list[str] = []
    for part in parts:
        edge = part.get("page_edge_ties") or {}
        for item in edge.get("m1_incoming") or []:
            text = str(item).strip()
            if text and text not in m1_in:
                m1_in.append(text)
        for item in edge.get("last_bar_outgoing") or []:
            text = str(item).strip()
            if text and text not in last_out:
                last_out.append(text)
        summ = str(part.get("summary") or "").strip()
        if summ:
            summaries.append(summ)

    return {
        "bsb_stem": expected_stem,
        "page": int(expected_page),
        "systems_audited": sorted(int(s) for s in expected_systems),
        "bars_checked": len(ordered_measures),
        "page_edge_ties": {
            "m1_incoming": m1_in,
            "last_bar_outgoing": last_out,
        },
        "measures": ordered_measures,
        "summary": " | ".join(summaries),
    }


def merge_child_telemetry_records(
    records: list[dict[str, Any]],
    *,
    stage: str,
    unit_id: str,
    scope_id: str,
    round_label: str,
    role: str,
    model: str,
    model_revision: str | None,
    parent_conversation_id: str | None,
    parent_step_index: int | None,
    status: str = "ok",
) -> dict[str, Any]:
    """Combine sub-slice child call telemetry records into one slice-level record."""
    if len(records) == 1 and records[0].get("status") == status:
        return records[0]
    totals = zero_token_breakdown()
    any_recorded = False
    image_count = 0
    image_breakdown: dict[str, int] = {}
    wall_sum = 0.0
    started_vals: list[str] = []
    finished_vals: list[str] = []
    cids: list[str] = []
    for rec in records:
        tok = rec.get("tokens") or {}
        if tok.get("tokens_recorded"):
            any_recorded = True
        totals = add_token_breakdowns(totals, tok)
        image_count += int(rec.get("image_count") or 0)
        for k, v in (rec.get("image_breakdown") or {}).items():
            image_breakdown[k] = image_breakdown.get(k, 0) + int(v or 0)
        wall_sum += float(rec.get("wall_seconds") or 0.0)
        if rec.get("started_utc"):
            started_vals.append(str(rec["started_utc"]))
        if rec.get("finished_utc"):
            finished_vals.append(str(rec["finished_utc"]))
        if rec.get("conversation_id"):
            cids.append(str(rec["conversation_id"]))
    tokens_out = {**{k: int(totals[k]) for k in TOKEN_KEYS}, "tokens_recorded": any_recorded}
    merged = build_child_call_record(
        stage=stage,
        unit_id=unit_id,
        scope_id=scope_id,
        round_label=round_label,
        role=role,
        model=model,
        model_revision=model_revision,
        conversation_id=cids[-1] if cids else None,
        parent_conversation_id=parent_conversation_id,
        parent_step_index=parent_step_index,
        tokens=tokens_out,
        image_count=image_count,
        image_breakdown=image_breakdown,
        wall_seconds=wall_sum,
        started_utc=min(started_vals) if started_vals else None,
        finished_utc=max(finished_vals) if finished_vals else None,
        status=status,
    )
    merged["sub_calls"] = records
    merged["sub_conversation_ids"] = cids
    return merged


def parse_printed_json(lines: list[str]) -> dict[str, Any]:
    """Parse the final JSON object emitted by a sub-workflow's print() calls."""
    for raw in reversed(lines):
        text = raw.strip()
        if not text:
            continue
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            continue
    combined = "\n".join(lines).strip()
    if combined:
        parsed = json.loads(combined)
        if isinstance(parsed, dict):
            return parsed
    raise RuntimeError("Sub-workflow did not print a JSON object summary")


async def run_subworkflow_script(
    script_path: Path,
    *,
    sub_args: dict[str, Any],
    runtime_globals: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    """Execute an Antigravity run_workflow Python script in-process with shared primitives."""
    script_path = Path(script_path)
    source = script_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(script_path))
    code = compile(tree, str(script_path), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)

    captured: list[str] = []

    def _capture_print(*values: Any, sep: str = " ", end: str = "\n", file: Any = None, flush: bool = False) -> None:
        if file is not None:
            print(*values, sep=sep, end=end, file=file, flush=flush)
            return
        captured.append(sep.join(str(v) for v in values))

    ns: dict[str, Any] = {
        "__name__": "__main__",
        "__file__": str(script_path),
        "args": dict(sub_args),
        "print": _capture_print,
    }
    for key in (
        "WORKSPACES",
        "agent",
        "parallel",
        "pipeline",
        "phase",
        "log",
        "tokens_used",
        "with_budget",
        "CONVERSATION_ID",
        "STEP_INDEX",
        "BudgetExceeded",
        "trajectory",
        "call_tool",
    ):
        if key in runtime_globals and runtime_globals[key] is not None:
            ns[key] = runtime_globals[key]

    result = eval(code, ns)
    if inspect.isawaitable(result):
        await result
    return parse_printed_json(captured), "\n".join(captured)


def stage3_has_pending_review(patch_plan: dict[str, Any]) -> tuple[bool, list[str]]:
    """Return (needs_review, reasons) for a Stage 3b patch plan."""
    reasons: list[str] = []
    escalations = list(patch_plan.get("escalations") or [])
    if escalations:
        reasons.append(f"{len(escalations)} Stage 3b escalation(s)")
    proposed_ops = {
        unit: ops for unit, ops in (patch_plan.get("proposed_ops_by_unit") or {}).items() if ops
    }
    if proposed_ops:
        total = sum(len(ops) for ops in proposed_ops.values())
        reasons.append(f"{total} proposed (non-accepted) Stage 3b op(s) across {sorted(proposed_ops)}")
    proposed_ties = list(patch_plan.get("proposed_cross_page_ties") or [])
    if proposed_ties:
        reasons.append(f"{len(proposed_ties)} proposed (non-accepted) cross-page tie(s)")
    return bool(reasons), reasons


def initialize_and_apply_stage3_units(
    *,
    root: Path,
    python_bin: str,
    work_key: str,
    unit_ids: list[str],
    stage2_dir: Path,
    stage3_dir: Path,
    patch_plan: dict[str, Any],
    author: str = "stage3b_adjudicate_findings",
    model_revision: str | None = None,
) -> dict[str, Any]:
    """Idempotently initialize Stage 3 MEIs from Stage 2 and apply accepted Stage 3b ops via ledger."""
    root = Path(root)
    stage2_dir = Path(stage2_dir)
    stage3_dir = Path(stage3_dir)
    stage3_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = stage3_dir / LEDGER_FILENAME

    existing_by_unit: dict[str, list[dict[str, Any]]] = {uid: [] for uid in unit_ids}
    if ledger_path.is_file():
        for entry in verify_ledger_chain(ledger_path):
            if entry.get("work_key") == work_key and entry.get("target_scope") == "page":
                uid = str(entry.get("unit_id") or "")
                if uid in existing_by_unit:
                    existing_by_unit[uid].append(entry)

    ops_by_unit = patch_plan.get("ops_by_unit") or {}
    per_unit_ops_files = patch_plan.get("per_unit_ops_files") or {}
    unit_outcomes: dict[str, dict[str, Any]] = {}

    for uid in unit_ids:
        stage2_mei = stage2_dir / f"{uid}_stage2.mei"
        if not stage2_mei.is_file():
            raise FileNotFoundError(f"Missing Stage 2 MEI for {uid}: {stage2_mei}")
        stage3_mei = stage3_dir / f"{uid}_stage3.mei"
        stage2_sha = sha256_file(stage2_mei)
        ops_list = list(ops_by_unit.get(uid) or [])
        prior = existing_by_unit[uid]

        if prior:
            if not stage3_mei.is_file():
                raise RuntimeError(f"Ledger has entries for {uid}, but {stage3_mei} is missing")
            live_sha = sha256_file(stage3_mei)
            if live_sha != prior[-1]["output_sha256"]:
                raise RuntimeError(
                    f"{uid}: live Stage 3 MEI hash {live_sha[:12]} disagrees with ledger head "
                    f"{prior[-1]['output_sha256'][:12]}"
                )
            if ops_list:
                already_recorded = any(
                    e.get("stage") == "stage3b_adjudication" and e.get("ops") == ops_list
                    for e in prior
                )
                if not already_recorded:
                    raise RuntimeError(
                        f"{uid}: ledger already has {len(prior)} entry(ies) without matching "
                        f"stage3b_adjudication ops; refusing to double-apply"
                    )
            unit_outcomes[uid] = {
                "status": "resumed",
                "ops_applied": 0,
                "ledger_entries": len(prior),
                "stage3_mei": str(stage3_mei),
                "sha256": live_sha,
            }
            continue

        if not stage3_mei.is_file() or sha256_file(stage3_mei) != stage2_sha:
            atomic_write_bytes(stage3_mei, stage2_mei.read_bytes())

        if not ops_list:
            unit_outcomes[uid] = {
                "status": "copied_clean",
                "ops_applied": 0,
                "ledger_entries": 0,
                "stage3_mei": str(stage3_mei),
                "sha256": stage2_sha,
            }
            continue

        ops_path = Path(per_unit_ops_files[uid]) if per_unit_ops_files.get(uid) else (stage3_dir / f"stage3_ops_{uid}.json")
        if not ops_path.is_file():
            atomic_write_json(ops_path, ops_list)

        cmd = [
            str(python_bin),
            str(root / "scripts" / "apply_system_edits.py"),
            str(stage3_mei),
            str(ops_path),
            "--ledger", str(ledger_path),
            "--work-key", work_key,
            "--unit-id", uid,
            "--target-scope", "page",
            "--stage", "stage3b_adjudication",
            "--classification", "confirmed",
            "--author", author,
        ]
        if model_revision is not None:
            cmd.extend(["--model-revision", str(model_revision)])
        env = dict(os.environ)
        env["LC_NUMERIC"] = "C"
        env.setdefault("MPLCONFIGDIR", str(root / ".venv" / ".mplconfig"))
        proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, env=env)
        if proc.returncode != 0:
            raise RuntimeError(
                f"apply_system_edits.py failed for {uid} (rc={proc.returncode}):\n"
                f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
        unit_outcomes[uid] = {
            "status": "applied",
            "ops_applied": len(ops_list),
            "ledger_entries": 1,
            "stage3_mei": str(stage3_mei),
            "sha256": sha256_file(stage3_mei),
        }

    return {
        "ledger_path": str(ledger_path) if ledger_path.is_file() else None,
        "units": unit_outcomes,
        "total_ops_applied": sum(u["ops_applied"] for u in unit_outcomes.values()),
    }


def _extract_staff_mentions(entries: list[str]) -> tuple[list[str], list[str]]:
    """Return (unique_staff_numbers, unparseable_entries) from page_edge_ties strings."""
    staves: list[str] = []
    seen: set[str] = set()
    unparsed: list[str] = []
    for raw in entries:
        text = str(raw or "").strip()
        if not text:
            continue
        found = [m.group(1) or m.group(2) for m in _STAFF_MENTION_RE.finditer(text)]
        if not found:
            unparsed.append(text)
            continue
        for staff in found:
            if staff not in seen:
                seen.add(staff)
                staves.append(staff)
    return staves, unparsed


def _edge_event_for_staff(
    mei_path: Path, *, staff_n: str, edge: str
) -> tuple[ET.Element | None, ET.Element | None, ET.Element | None, str | None]:
    """Return (root, measure, edge_event, error_reason) for the first/last measure on staff_n."""
    root = ET.parse(mei_path).getroot()
    measures = list(root.iter(f"{MEI}measure"))
    if not measures:
        return root, None, None, f"no <measure> elements in {mei_path.name}"
    measure = measures[-1] if edge == "last" else measures[0]
    staff = next((s for s in measure.findall(f"{MEI}staff") if str(s.get("n") or "") == str(staff_n)), None)
    if staff is None:
        return root, measure, None, f"staff {staff_n} absent in {mei_path.name} m.{measure.get('n')}"
    layers = staff.findall(f"{MEI}layer")
    if len(layers) != 1:
        return root, measure, None, (
            f"staff {staff_n} in {mei_path.name} m.{measure.get('n')} has {len(layers)} layers (manual check required)"
        )
    events = _flatten_layer_events(layers[0])
    if not events:
        return root, measure, None, f"staff {staff_n} in {mei_path.name} m.{measure.get('n')} has no timed events"
    ev = events[-1] if edge == "last" else events[0]
    if _local(ev.tag) not in {"note", "chord"}:
        return root, measure, None, (
            f"staff {staff_n} {edge} event in {mei_path.name} m.{measure.get('n')} is <{_local(ev.tag)}>, not note/chord"
        )
    return root, measure, ev, None


def resolve_cross_page_ties(
    *,
    unit_records: list[dict[str, Any]],
    stage3_dir: Path,
    blind_readings_path: Path | None = None,
    edition_config: EditionConfig | None = None,
    write_file: bool = True,
) -> dict[str, Any]:
    """Resolve cross-page tie candidates deterministically from Stage 3a page_edge_ties + Stage 3 MEIs."""
    stage3_dir = Path(stage3_dir)
    ties_path = stage3_dir / "cross_page_ties.json"
    ordered_pages = [int(rec["bsb_image_number"]) for rec in unit_records]

    if ties_path.is_file():
        existing = json.loads(ties_path.read_text(encoding="utf-8"))
        if isinstance(existing, list) and existing:
            validate_cross_page_ties(existing, pages=ordered_pages)
            return {
                "source": "existing",
                "ties": existing,
                "ambiguous": [],
                "path": str(ties_path),
            }

    if len(unit_records) < 2:
        return {"source": "none", "ties": [], "ambiguous": [], "path": None}

    readings_path = blind_readings_path or (stage3_dir / "stage3_blind_readings.json")
    if not readings_path.is_file():
        anchored_path = stage3_dir / "stage3_audit_findings.json"
        readings_path = anchored_path if anchored_path.is_file() else readings_path
    if not readings_path.is_file():
        return {"source": "none", "ties": [], "ambiguous": [], "path": None}

    slices = json.loads(readings_path.read_text(encoding="utf-8"))
    if not isinstance(slices, list):
        return {"source": "none", "ties": [], "ambiguous": [], "path": None}

    incoming_by_unit: dict[str, list[str]] = {}
    outgoing_by_unit: dict[str, list[str]] = {}
    for sl in slices:
        if not isinstance(sl, dict):
            continue
        stem = str(sl.get("bsb_stem") or "")
        edge = sl.get("page_edge_ties") or {}
        if not isinstance(edge, dict):
            continue
        for item in edge.get("m1_incoming") or []:
            incoming_by_unit.setdefault(stem, []).append(str(item))
        for item in edge.get("last_bar_outgoing") or []:
            outgoing_by_unit.setdefault(stem, []).append(str(item))

    resolved: list[dict[str, Any]] = []
    ambiguous: list[dict[str, Any]] = []

    for prev_rec, next_rec in zip(unit_records, unit_records[1:]):
        prev_unit = str(prev_rec.get("unit_id") or prev_rec["bsb_stem"])
        next_unit = str(next_rec.get("unit_id") or next_rec["bsb_stem"])
        from_page = int(prev_rec["bsb_image_number"])
        to_page = int(next_rec["bsb_image_number"])
        if from_page == to_page:
            continue

        out_mentions = outgoing_by_unit.get(prev_unit, [])
        in_mentions = incoming_by_unit.get(next_unit, [])
        out_staves, out_unparsed = _extract_staff_mentions(out_mentions)
        in_staves, in_unparsed = _extract_staff_mentions(in_mentions)
        for raw in out_unparsed:
            ambiguous.append({"seam": f"{prev_unit}->{next_unit}", "side": "outgoing", "reason": "unparseable staff", "raw": raw})
        for raw in in_unparsed:
            ambiguous.append({"seam": f"{prev_unit}->{next_unit}", "side": "incoming", "reason": "unparseable staff", "raw": raw})

        candidate_staves = list(dict.fromkeys([*out_staves, *in_staves]))
        if not candidate_staves:
            continue

        prev_mei = stage3_dir / f"{prev_unit}_stage3.mei"
        next_mei = stage3_dir / f"{next_unit}_stage3.mei"
        if not prev_mei.is_file() or not next_mei.is_file():
            ambiguous.append({
                "seam": f"{prev_unit}->{next_unit}",
                "reason": "missing Stage 3 MEI for seam verification",
                "staves": candidate_staves,
            })
            continue

        for staff_n in candidate_staves:
            prev_root, prev_m, prev_ev, prev_err = _edge_event_for_staff(prev_mei, staff_n=staff_n, edge="last")
            next_root, next_m, next_ev, next_err = _edge_event_for_staff(next_mei, staff_n=staff_n, edge="first")
            if prev_err or next_err or prev_ev is None or next_ev is None or prev_m is None or next_m is None:
                ambiguous.append({
                    "seam": f"{prev_unit}->{next_unit}",
                    "staff": staff_n,
                    "reason": prev_err or next_err or "missing edge event",
                    "outgoing": out_mentions,
                    "incoming": in_mentions,
                })
                continue
            parents = {**_parent_map(prev_root), **_parent_map(next_root)}
            try:
                pairs = _match_note_pairs(prev_ev, next_ev, parents, len(resolved))
            except ValueError as exc:
                ambiguous.append({
                    "seam": f"{prev_unit}->{next_unit}",
                    "staff": staff_n,
                    "reason": str(exc),
                    "outgoing": out_mentions,
                    "incoming": in_mentions,
                })
                continue
            if len(pairs) != 1:
                ambiguous.append({
                    "seam": f"{prev_unit}->{next_unit}",
                    "staff": staff_n,
                    "reason": f"expected 1 matched note pair, got {len(pairs)}",
                    "outgoing": out_mentions,
                    "incoming": in_mentions,
                })
                continue
            start_note, end_note = pairs[0]
            start_id = start_note.get(XML_ID)
            end_id = end_note.get(XML_ID)
            if not start_id or not end_id:
                ambiguous.append({
                    "seam": f"{prev_unit}->{next_unit}",
                    "staff": staff_n,
                    "reason": "matched edge notes missing xml:id",
                })
                continue
            pitch = f"{start_note.get('pname', '')}{start_note.get('oct', '')}"
            rec: dict[str, Any] = {
                "from_page": from_page,
                "to_page": to_page,
                "startid": start_id,
                "endid": end_id,
                "staff": str(staff_n),
                "from_measure_local": str(prev_m.get("n") or ""),
                "to_measure_local": str(next_m.get("n") or ""),
                "note": (
                    f"Auto-resolved cross-page tie on Staff {staff_n} ({pitch}) across "
                    f"{prev_unit} m.{prev_m.get('n')} -> {next_unit} m.{next_m.get('n')} "
                    f"from Stage 3a page_edge_ties; matched edge notes verified."
                ),
            }
            if str(staff_n) == "1":
                rec["curvedir"] = "above"
            resolved.append(rec)

    if resolved:
        validate_cross_page_ties(resolved, pages=ordered_pages)
        if write_file and not ambiguous:
            atomic_write_json(ties_path, resolved)

    return {
        "source": "resolved" if resolved else "none",
        "ties": resolved,
        "ambiguous": ambiguous,
        "path": str(ties_path) if (resolved and write_file and not ambiguous) else None,
    }


def scan_stage3_hygiene(
    *,
    unit_ids: list[str],
    stage2_dir: Path,
    stage3_dir: Path,
) -> dict[str, Any]:
    """Scan Stage 3 MEIs for stray OMR controls, printed slurs, and advisory position flags."""
    stage2_dir = Path(stage2_dir)
    stage3_dir = Path(stage3_dir)
    stray_controls: dict[str, list[dict[str, Any]]] = {}
    slur_counts: dict[str, int] = {}
    position_flags: dict[str, dict[str, Any]] = {}

    for uid in unit_ids:
        mei_path = stage3_dir / f"{uid}_stage3.mei"
        if mei_path.is_file():
            root = ET.parse(mei_path).getroot()
            found: list[dict[str, Any]] = []
            slurs = 0
            for measure in root.iter(f"{MEI}measure"):
                mn = str(measure.get("n") or "")
                mid = str(measure.get(XML_ID) or "")
                for el in measure.iter():
                    tag = _local(el.tag)
                    if tag == "slur":
                        slurs += 1
                    elif tag in _STRAY_CONTROL_TAGS:
                        found.append({
                            "measure_n": mn,
                            "measure_id": mid,
                            "tag": tag,
                            "xml_id": el.get(XML_ID),
                            "text": "".join(el.itertext()).strip(),
                        })
            stray_controls[uid] = found
            slur_counts[uid] = slurs
        flags_path = stage2_dir / f"{uid}_position_flags.json"
        if flags_path.is_file():
            data = json.loads(flags_path.read_text(encoding="utf-8"))
            position_flags[uid] = {
                "flagged_measure_count": int(data.get("flagged_measure_count", 0)),
                "total_measures": int(data.get("total_measures", 0)),
                "flagged_measure_ids": list(data.get("flagged_measure_ids") or []),
            }

    return {
        "stray_controls_total": sum(len(v) for v in stray_controls.values()),
        "stray_controls_by_unit": stray_controls,
        "slur_counts_by_unit": slur_counts,
        "position_flags_total": sum(v["flagged_measure_count"] for v in position_flags.values()),
        "position_flags_by_unit": position_flags,
    }
