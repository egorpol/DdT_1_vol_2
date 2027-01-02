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
from copy import deepcopy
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
from edition_pipeline.fingerprints import sha256_file, sha256_json
from edition_pipeline.ledger import LEDGER_FILENAME, verify_ledger_chain
from edition_pipeline.receipts import atomic_write_bytes, atomic_write_json
from edition_pipeline.telemetry import TOKEN_KEYS, add_token_breakdowns, build_child_call_record, zero_token_breakdown
from edition_pipeline.work_spec import validate_cross_page_ties

_STAFF_MENTION_RE = re.compile(r"(?:\bstaff\s*|\bs)(\d+)\b", re.I)
_NEGATED_TIE_RE = re.compile(
    r"\b(?:none|untied|no\s+(?:(?:incoming|outgoing|visible|cross.page)\s+)*ties?\b"
    r"|not\s+(?:visibly\s+)?tied\b|ties?\s+(?:not\s+visible|absent))\b", re.I,
)
_STRAY_CONTROL_TAGS = (
    "dir", "dynam", "fermata", "artic", "hairpin",
    "harm", "tempo", "trill", "mordent", "turn", "ornam",
    "arpeg", "pedal", "fing", "octave", "repeatMark",
)
_SYSTEM_HEADING_RE = re.compile(r"^## System (\d+)\b([^\n]*)$", re.M)
_MEASURE_HEADING_RE = re.compile(r"^### m\.([^\s(]+)\s*\(`([^`]+)`[^\n]*$", re.M)
_VALID_POSITION_DECISION_STATUSES = frozenset({
    "keep",
    "corrected",
    "verified_print",
    "editorial_exception",
    "dismissed_false_alarm",
})


class AgentTimeoutError(RuntimeError):
    """Raised when a single child agent exceeds its per-call wall-clock timeout."""


def parse_bool_arg(args: dict, key: str, default: bool) -> bool:
    value = args.get(key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        value = value.strip().lower()
        if value in {"true", "1", "yes"}:
            return True
        if value in {"false", "0", "no"}:
            return False
    raise ValueError(f"{key} must be a boolean or true/false, 1/0, yes/no")


def resolve_model_revision(
    model: str, explicit_revision: str | None = None, *,
    parent_conversation_id: str | None = None, cost_runner: Any = None,
) -> str | None:
    if isinstance(explicit_revision, str) and explicit_revision.strip():
        return explicit_revision.strip()
    if not parent_conversation_id or (model != "inherit" and cost_runner is None):
        return None
    from edition_pipeline.telemetry import _default_cost_runner, _revision_from_cost
    try:
        payload = (cost_runner or _default_cost_runner)(parent_conversation_id)
        revision = payload if isinstance(payload, str) else _revision_from_cost(payload)
        revision = revision.strip() if revision else ""
        if revision and "," not in revision and revision not in {"inherit", "pro", "flash", "flash_lite"}:
            return revision
    except (OSError, LookupError, ValueError, TypeError, RuntimeError, subprocess.SubprocessError):
        pass
    return None


async def run_with_agent_timeout(
    run_fn: Any,
    *,
    timeout_seconds: float,
    with_budget_fn: Any = None,
    budget_exceeded_cls: type[BaseException] | None = None,
    max_call_tokens: int = 0,
) -> Any:
    """Run an async zero-arg child-agent factory under an optional wall-clock timeout.

    Uses Antigravity's ``with_budget(..., max_seconds=...)`` when available (binding any
    agent created inside ``run_fn`` to that scope), falling back to ``asyncio.wait_for``.
    Never swallows ``asyncio.CancelledError`` or outer ``BudgetExceeded`` exceptions.
    """
    limit = float(timeout_seconds or 0)
    exc_types = (budget_exceeded_cls,) if budget_exceeded_cls is not None else ()
    if with_budget_fn is not None:
        options = {"max_seconds": limit} if limit > 0 else {}
        if max_call_tokens > 0:
            try:
                inspect.signature(with_budget_fn).bind(run_fn, **options, max_tokens=max_call_tokens)
            except (TypeError, ValueError):
                pass
            else:
                options["max_tokens"] = max_call_tokens
        if options:
            inner_exc = None

            async def invoke():
                nonlocal inner_exc
                try:
                    return await run_fn()
                except exc_types as exc:
                    inner_exc = exc
                    raise

            try:
                return await with_budget_fn(invoke, **options)
            except exc_types as exc:
                if exc is inner_exc:
                    raise
                if "max_tokens" in options:
                    timeout = f"timeout={limit:g}s, " if limit > 0 else ""
                    raise AgentTimeoutError(f"Agent exceeded per-call budget ({timeout}max_tokens={max_call_tokens}): {exc}") from exc
                raise AgentTimeoutError(f"Agent exceeded wall-clock timeout ({limit:g}s): {exc}") from exc
    if limit <= 0:
        return await run_fn()
    try:
        return await asyncio.wait_for(run_fn(), timeout=limit)
    except exc_types:
        raise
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

    m1_in: list[Any] = []
    last_out: list[Any] = []
    summaries: list[str] = []
    for part in parts:
        edge = part.get("page_edge_ties") or {}
        ids = {m.get("measure_id") for m in part.get("measures") or [] if isinstance(m, dict)}
        if expected_measure_ids:
            for mid, key, target in (
                (expected_measure_ids[0], "m1_incoming", m1_in),
                (expected_measure_ids[-1], "last_bar_outgoing", last_out),
            ):
                if mid in ids:
                    for item in edge.get(key) or []:
                        item = item.strip() if isinstance(item, str) else item
                        if item and item not in target:
                            target.append(item)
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


def _stage3_review_items(plan: dict[str, Any]) -> list[dict[str, Any]]:
    if "review_items" in plan:
        return plan["review_items"]
    # Older plans only identify the measure on escalation records and some ops.
    items = {}
    for entry in plan.get("escalations") or []:
        items[entry.get("stem"), entry.get("measure_id")] = {**entry, "proposed_ops": []}
    for stem, ops in (plan.get("proposed_ops_by_unit") or {}).items():
        for op in ops:
            mid = op.get("measure_id")
            item = items.setdefault((stem, mid), {"stem": stem, "measure_id": mid, "proposed_ops": []})
            item["proposed_ops"].append(op)
    for tie in plan.get("proposed_cross_page_ties") or []:
        stem, mid = tie.get("stem"), tie.get("measure_id")
        item = items.setdefault((stem, mid), {"stem": stem, "measure_id": mid, "proposed_ops": []})
        item["proposed_ops"].append({
            "op": "add_cross_page_tie",
            **{k: v for k, v in tie.items() if k not in {"stem", "measure_id"}},
        })
    return list(items.values())


def _stage3_editor_resolutions(plan: dict[str, Any], stage3_dir: Path):
    from ai_editorial_loop.op_registry import validate_ops

    items = _stage3_review_items(plan)
    path = stage3_dir / "decisions.json"
    if not path.is_file():
        return [], [f"Stage 3b review required for {item.get('stem')} / {item.get('measure_id')}" for item in items]
    data = json.loads(path.read_bytes())
    decisions = data.get("decisions") if isinstance(data, dict) else data
    if not isinstance(decisions, list):
        raise ValueError(f"{path} must contain a list of editor decisions")
    by_measure = {}
    for decision in decisions:
        if not isinstance(decision, dict):
            raise ValueError(f"{path}: each editor decision must be an object")
        key = (decision.get("stem"), decision.get("measure_id"))
        if not all(isinstance(part, str) and part for part in key) or key in by_measure:
            raise ValueError(f"{path}: expected unique decisions keyed by stem and measure_id")
        by_measure[key] = decision

    resolved, reasons = [], []
    plan_hash = sha256_json(plan)
    for item in items:
        key = item.get("stem"), item.get("measure_id")
        label = f"{key[0]} / {key[1]}"
        decision = by_measure.get(key)
        if decision is None:
            reasons.append(f"Stage 3b review required for {label}")
            continue
        hashes = {
            "plan_sha256": {plan_hash, sha256_json({k: v for k, v in item.items() if k != "plan_sha256"})},
            "readings_sha256": {item.get("readings_sha256")},
            "evidence_sha256": {item.get("evidence_sha256")},
        }
        supplied = {field: decision[field] for field in hashes if field in decision}
        if not supplied or any(
            not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value)
            or value not in hashes[field] for field, value in supplied.items()
        ):
            reasons.append(f"Stale Stage 3b editor decision for {label}: review hash differs or is missing")
            continue
        disposition = decision.get("disposition")
        if disposition in ("keep_stage2", "waived"):
            resolved.append((key, []))
            continue
        ops = item.get("proposed_ops") if disposition == "apply_proposed" else decision.get("ops")
        try:
            if disposition not in ("apply_proposed", "custom_ops") or not ops:
                raise ValueError("expected a valid disposition with executable ops")
            for op in ops:
                scope = "cross_page" if op.get("op") == "add_cross_page_tie" else "page"
                validate_ops([op], stage="stage3b", scope=scope)
                if op.get("measure_id", key[1]) != key[1]:
                    raise ValueError("op targets a different measure")
        except (ValueError, TypeError, AttributeError) as exc:
            reasons.append(f"Invalid Stage 3b editor decision for {label}: {exc}")
            continue
        resolved.append((key, ops))
    review_keys = {(item.get("stem"), item.get("measure_id")) for item in items}
    for escalation in plan.get("escalations") or []:
        key = escalation.get("stem"), escalation.get("measure_id")
        if key not in review_keys:
            label = " / ".join(str(part) for part in key if part is not None) or "whole work"
            detail = escalation.get("evidence") or escalation.get("escalation_reason") or "unresolved escalation"
            reasons.append(f"Stage 3b escalation requires review for {label}: {detail}")
    return resolved, reasons


def stage3_has_pending_review(
    patch_plan: dict[str, Any], *, stage3_dir: Path | None = None,
) -> tuple[bool, list[str]]:
    """Return (needs_review, reasons) for a Stage 3b patch plan."""
    if stage3_dir is not None and (stage3_dir / "decisions.json").is_file():
        _, reasons = _stage3_editor_resolutions(patch_plan, stage3_dir)
        return bool(reasons), reasons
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


def apply_stage3_editor_decisions(patch_plan: dict[str, Any], *, stage3_dir: Path) -> dict[str, Any]:
    """Return the executable plan, keeping the adjudicator's receipt artifacts intact."""
    if not (stage3_dir / "decisions.json").is_file():
        return patch_plan
    resolved, _ = _stage3_editor_resolutions(patch_plan, stage3_dir)
    effective = deepcopy(patch_plan)
    ops_by_unit = effective.setdefault("ops_by_unit", {})
    ops_files = effective.setdefault("per_unit_ops_files", {})
    editor_ties = effective.setdefault("editor_cross_page_ties", [])
    for (stem, _), ops in sorted(resolved):
        for op in ops:
            if op["op"] == "add_cross_page_tie":
                editor_ties.append({k: v for k, v in op.items() if k != "op" and v is not None})
            elif op not in ops_by_unit.setdefault(stem, []):
                ops_by_unit[stem].append(op)
                digest = sha256_json(ops_by_unit[stem])
                ops_files[stem] = str(stage3_dir / "editor_ops" / f"{stem}_{digest}.json")
    return effective


def _unit_id_from_hold_record(rec: dict[str, Any]) -> str:
    explicit = str(rec.get("unit_id") or "").strip()
    if explicit:
        return explicit
    stem = Path(str(rec.get("mei_in") or "")).stem
    return stem.removesuffix("_stage2").removesuffix("_stage3")


def _load_position_decisions_stdlib(decisions_path: Path | None) -> dict[tuple[str, str], dict[str, Any]]:
    if decisions_path is None or not Path(decisions_path).is_file():
        return {}
    raw = json.loads(Path(decisions_path).read_text(encoding="utf-8"))
    items = raw.get("decisions", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        status = str(item.get("decision") or item.get("status") or "").strip().lower()
        mid = str(item.get("measure_id") or "").strip()
        if not mid or status not in _VALID_POSITION_DECISION_STATUSES:
            continue
        unit = str(item.get("unit_id") or item.get("stem") or "*").strip() or "*"
        out[(unit, mid)] = item
    return out


def unresolved_position_holds(
    stage3_dir: Path,
    *,
    unit_ids: list[str] | set[str] | None = None,
    decisions_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Return position_holds.json entries lacking a valid resolution in position_decisions.json."""
    stage3_dir = Path(stage3_dir)
    holds_file = stage3_dir / "position_holds.json"
    if not holds_file.is_file():
        return []
    dec_path = decisions_path if decisions_path is not None else (stage3_dir / "position_decisions.json")
    decisions = _load_position_decisions_stdlib(dec_path if dec_path.is_file() else None)
    allowed = set(unit_ids) if unit_ids is not None else None
    raw = json.loads(holds_file.read_text(encoding="utf-8"))
    holds = raw.get("holds", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    unresolved: list[dict[str, Any]] = []
    for rec in holds:
        if not isinstance(rec, dict):
            continue
        mid = str(rec.get("measure_id") or "").strip()
        if not mid:
            continue
        unit = _unit_id_from_hold_record(rec)
        if allowed is not None and unit and unit not in allowed:
            continue
        if (unit, mid) in decisions or ("*", mid) in decisions:
            continue
        unresolved.append({
            "unit_id": unit,
            "measure_id": mid,
            "measure_n": str(rec.get("measure_n") or ""),
            "source": rec.get("source"),
            "reason": rec.get("reason"),
            "source_file": str(holds_file),
        })
    return unresolved


def _resolve_position_gate_inputs(
    *,
    root: Path,
    uid: str,
    stage0_dir: Path | None,
    stage2_dir: Path,
) -> tuple[Path | None, Path | None, str | None]:
    """Resolve (scan_path, stage0_manifest_path, error_reason) for Stage 3b optical gating."""
    manifest_path = (
        (Path(stage0_dir) / "stage0_manifest.json")
        if stage0_dir is not None
        else (Path(stage2_dir).parent / "stage0" / "stage0_manifest.json")
    )
    if not manifest_path.is_file():
        return None, None, f"missing stage0_manifest.json at {manifest_path}"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, manifest_path, f"cannot parse {manifest_path}: {exc}"
    pages = manifest.get("pages") if isinstance(manifest, dict) else None
    if not isinstance(pages, list):
        return None, manifest_path, f"malformed stage0_manifest.json at {manifest_path}"
    rec = next((p for p in pages if isinstance(p, dict) and p.get("unit_id") == uid), None)
    if rec is None:
        rec = next((p for p in pages if isinstance(p, dict) and p.get("bsb_stem") == uid), None)
    if rec is None:
        return None, manifest_path, f"unit {uid!r} not found in {manifest_path}"
    bsb_stem = str(rec.get("bsb_stem") or uid)
    scan_path = load_edition_config(root).img_path(root, bsb_stem)
    if not scan_path.is_file():
        return None, manifest_path, f"missing scan image {scan_path} for {uid}"
    return scan_path, manifest_path, None


def _ledger_entry_matches_stage3b_plan(
    entry: dict[str, Any],
    ops_list: list[dict[str, Any]],
) -> bool:
    if entry.get("stage") != "stage3b_adjudication":
        return False
    ev = entry.get("evidence") if isinstance(entry.get("evidence"), dict) else {}
    val = entry.get("validation_result") if isinstance(entry.get("validation_result"), dict) else {}
    if "planned_ops_sha256" in ev:
        return ev.get("planned_ops_sha256") == sha256_json(ops_list)
    # Legacy entries written before planned_ops_sha256: require exact op list and no hold ambiguity.
    return list(entry.get("ops") or []) == ops_list and val.get("position_decision") not in {"hold", "partial_hold"}


def _all_sidecar_hold_measure_ids(stage3_dir: Path, *, uid: str) -> set[str]:
    holds_file = Path(stage3_dir) / "position_holds.json"
    if not holds_file.is_file():
        return set()
    raw = json.loads(holds_file.read_text(encoding="utf-8"))
    holds = raw.get("holds", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    out: set[str] = set()
    for rec in holds:
        if isinstance(rec, dict) and _unit_id_from_hold_record(rec) == uid:
            mid = str(rec.get("measure_id") or "").strip()
            if mid:
                out.add(mid)
    return out


def _unresolved_ledger_holds_for_unit(
    entries: list[dict[str, Any]],
    *,
    uid: str,
    stage3_dir: Path,
    ledger_path: Path,
    existing_sidecar_holds: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Recover unresolved holds from committed ledger entries even if position_holds.json is missing."""
    dec_path = Path(stage3_dir) / "position_decisions.json"
    decisions = _load_position_decisions_stdlib(dec_path if dec_path.is_file() else None)
    seen_mids = {str(h.get("measure_id") or "") for h in existing_sidecar_holds}
    all_sidecar_mids = _all_sidecar_hold_measure_ids(stage3_dir, uid=uid)
    extra: list[dict[str, Any]] = []
    for entry in entries:
        val = entry.get("validation_result")
        if not isinstance(val, dict):
            continue
        pos_decision = val.get("position_decision")
        if pos_decision not in {"hold", "partial_hold"}:
            continue
        ledger_held = val.get("held_measure_ids")
        if isinstance(ledger_held, list) and ledger_held:
            for raw_mid in ledger_held:
                mid = str(raw_mid or "").strip()
                if not mid or mid in seen_mids:
                    continue
                if (uid, mid) in decisions or ("*", mid) in decisions:
                    continue
                seen_mids.add(mid)
                extra.append({
                    "unit_id": uid,
                    "measure_id": mid,
                    "measure_n": "",
                    "source": str(entry.get("stage") or "stage3b_adjudication"),
                    "reason": "committed_ledger_hold_missing_sidecar",
                    "source_file": str(ledger_path),
                })
        elif not all_sidecar_mids:
            raise RuntimeError(
                f"{uid}: prior held ledger entry ({entry.get('entry_id')}) lacks held_measure_ids "
                f"and position_holds.json sidecar is missing; refusing to resume"
            )
    return extra


def _entry_is_optically_gated(entry: dict[str, Any]) -> bool:
    val = entry.get("validation_result") if isinstance(entry.get("validation_result"), dict) else {}
    ev = entry.get("evidence") if isinstance(entry.get("evidence"), dict) else {}
    return val.get("position_decision") in {"accept", "hold", "partial_hold"} and ev.get("position_gate_enabled") is not False


def initialize_and_apply_stage3_units(
    *,
    root: Path,
    python_bin: str,
    work_key: str,
    unit_ids: list[str],
    stage2_dir: Path,
    stage3_dir: Path,
    patch_plan: dict[str, Any],
    stage0_dir: Path | None = None,
    position_gate: bool | None = None,
    author: str = "stage3b_adjudicate_findings",
    model_revision: str | None = None,
    allow_overwrite_divergent: bool = False,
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
    extra_unresolved_holds: list[dict[str, Any]] = []

    for uid in unit_ids:
        stage2_mei = stage2_dir / f"{uid}_stage2.mei"
        if not stage2_mei.is_file():
            raise FileNotFoundError(f"Missing Stage 2 MEI for {uid}: {stage2_mei}")
        stage3_mei = stage3_dir / f"{uid}_stage3.mei"
        stage2_sha = sha256_file(stage2_mei)
        ops_list = list(ops_by_unit.get(uid) or [])
        prior = existing_by_unit[uid]
        ops_path = root / per_unit_ops_files[uid] if per_unit_ops_files.get(uid) else (stage3_dir / f"stage3_ops_{uid}.json")
        if ops_path.is_file():
            try:
                stored = json.loads(ops_path.read_bytes())
                if isinstance(stored, dict) and stored.get("stem") == uid:
                    stored = stored.get("ops")
                if sha256_json(stored) != sha256_json(ops_list):
                    raise ValueError("canonical JSON differs")
            except (OSError, ValueError, TypeError) as exc:
                raise RuntimeError(f"{uid}: ops file {ops_path} differs from the Stage 3 patch plan") from exc

        use_position_gate = False
        scan_path: Path | None = None
        manifest_path: Path | None = None
        if ops_list and position_gate is not False:
            scan_path, manifest_path, gate_err = _resolve_position_gate_inputs(
                root=root, uid=uid, stage0_dir=stage0_dir, stage2_dir=stage2_dir,
            )
            if gate_err is not None:
                if position_gate is True:
                    raise RuntimeError(
                        f"{uid}: --position-gate required for stage3b_adjudication, but {gate_err}"
                    )
            else:
                use_position_gate = True

        if prior:
            if not stage3_mei.is_file():
                raise RuntimeError(f"Ledger has entries for {uid}, but {stage3_mei} is missing")
            live_sha = sha256_file(stage3_mei)
            if live_sha != prior[-1]["output_sha256"]:
                raise RuntimeError(
                    f"{uid}: live Stage 3 MEI hash {live_sha[:12]} disagrees with ledger head "
                    f"{prior[-1]['output_sha256'][:12]}"
                )
            if prior[0].get("expected_input_sha256") != stage2_sha:
                raise RuntimeError(
                    f"{uid}: ledger base input hash differs from current Stage 2 MEI "
                    f"({stage2_sha[:12]}); refusing to resume"
                )
            stage3b_entries = [e for e in prior if e.get("stage") == "stage3b_adjudication"]
            if ops_list:
                matched = next((e for e in stage3b_entries if _ledger_entry_matches_stage3b_plan(e, ops_list)), None)
                if matched is None:
                    raise RuntimeError(
                        f"{uid}: ledger already has {len(prior)} entry(ies) without matching "
                        f"stage3b_adjudication ops; refusing to double-apply"
                    )
                if position_gate is True and not _entry_is_optically_gated(matched):
                    raise RuntimeError(
                        f"{uid}: prior stage3b_adjudication ledger entry was not optically gated; "
                        "refusing to resume with position_gate=True"
                    )
            elif stage3b_entries:
                if any(not _ledger_entry_matches_stage3b_plan(e, []) for e in stage3b_entries):
                    raise RuntimeError(
                        f"{uid}: ledger already has stage3b_adjudication entry(ies) that do not match "
                        "the empty Stage 3b plan; refusing to resume"
                    )
            unit_holds = unresolved_position_holds(stage3_dir, unit_ids=[uid])
            ledger_only_holds = _unresolved_ledger_holds_for_unit(
                prior,
                uid=uid,
                stage3_dir=stage3_dir,
                ledger_path=ledger_path,
                existing_sidecar_holds=unit_holds,
            )
            if ledger_only_holds:
                unit_holds = [*unit_holds, *ledger_only_holds]
                extra_unresolved_holds.extend(ledger_only_holds)
            unit_outcomes[uid] = {
                "status": "resumed",
                "ops_applied": 0,
                "ops_held": len(unit_holds),
                "held_measure_ids": [h["measure_id"] for h in unit_holds],
                "ledger_entries": len(prior),
                "stage3_mei": str(stage3_mei),
                "sha256": live_sha,
            }
            continue

        divergent = stage3_mei.is_file() and sha256_file(stage3_mei) != stage2_sha
        if divergent and not allow_overwrite_divergent:
            raise RuntimeError(f"{uid}: refusing to overwrite divergent unledgered Stage 3 MEI {stage3_mei}")
        if not stage3_mei.is_file() or divergent:
            atomic_write_bytes(stage3_mei, stage2_mei.read_bytes())

        if not ops_list:
            unit_outcomes[uid] = {
                "status": "copied_clean",
                "ops_applied": 0,
                "ops_held": 0,
                "held_measure_ids": [],
                "ledger_entries": 0,
                "stage3_mei": str(stage3_mei),
                "sha256": stage2_sha,
            }
            continue

        if not ops_path.is_file():
            atomic_write_json(ops_path, ops_list)

        evidence_path = stage3_dir / f".stage3b_evidence_{uid}_{os.getpid()}.json"
        atomic_write_json(evidence_path, {
            "planned_ops_sha256": sha256_json(ops_list),
            "planned_ops_count": len(ops_list),
            "position_gate_enabled": use_position_gate,
        })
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
            "--evidence-json", str(evidence_path),
        ]
        if use_position_gate and scan_path is not None and manifest_path is not None:
            cmd.extend([
                "--position-gate",
                "--scan", str(scan_path),
                "--zones", str(manifest_path),
                "--unit", uid,
                "--holds-out", str(stage3_dir / "position_holds.json"),
                "--position-source", "stage3b_adjudication",
            ])
        if model_revision is not None:
            cmd.extend(["--model-revision", str(model_revision)])
        env = dict(os.environ)
        env["LC_NUMERIC"] = "C"
        env.setdefault("MPLCONFIGDIR", str(root / ".venv" / ".mplconfig"))
        try:
            proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, env=env)
        finally:
            if evidence_path.is_file():
                evidence_path.unlink()
        stdout = getattr(proc, "stdout", None) or ""
        stderr = getattr(proc, "stderr", None) or ""
        if proc.returncode != 0:
            raise RuntimeError(
                f"apply_system_edits.py failed for {uid} (rc={proc.returncode}):\n"
                f"STDOUT:\n{stdout}\nSTDERR:\n{stderr}"
            )
        report: dict[str, Any] = {}
        if stdout.strip():
            try:
                parsed = json.loads(stdout)
                if isinstance(parsed, dict):
                    report = parsed
            except ValueError:
                report = {}
        applied_count = int(report.get("ops_applied", len(ops_list)))
        pos_gate = report.get("position_gate") if isinstance(report.get("position_gate"), dict) else None
        held_count = int(pos_gate.get("held_ops_count") or 0) if pos_gate else 0
        held_mids = list(pos_gate.get("held_measure_ids") or []) if pos_gate else []
        pos_decision = pos_gate.get("decision") if pos_gate else None
        status = (
            "held" if (held_count > 0 and applied_count == 0)
            else "partial_hold" if held_count > 0
            else "applied"
        )
        unit_outcomes[uid] = {
            "status": status,
            "ops_planned": len(ops_list),
            "ops_applied": applied_count,
            "ops_held": held_count,
            "held_measure_ids": held_mids,
            "position_gate_enabled": use_position_gate,
            "position_decision": pos_decision,
            "ledger_entries": 1,
            "stage3_mei": str(stage3_mei),
            "sha256": sha256_file(stage3_mei),
        }

    unresolved_holds = unresolved_position_holds(stage3_dir, unit_ids=unit_ids)
    if extra_unresolved_holds:
        seen_keys = {(h["unit_id"], h["measure_id"]) for h in unresolved_holds}
        for hold in extra_unresolved_holds:
            key = (hold["unit_id"], hold["measure_id"])
            if key not in seen_keys:
                seen_keys.add(key)
                unresolved_holds.append(hold)
    return {
        "ledger_path": str(ledger_path) if ledger_path.is_file() else None,
        "holds_path": str(stage3_dir / "position_holds.json") if (stage3_dir / "position_holds.json").is_file() else None,
        "units": unit_outcomes,
        "total_ops_applied": sum(u["ops_applied"] for u in unit_outcomes.values()),
        "total_ops_held": sum(int(u.get("ops_held") or 0) for u in unit_outcomes.values()),
        "unresolved_position_holds": unresolved_holds,
    }


def _extract_staff_mentions(entries: list[Any]) -> tuple[dict[str, set[str]], list[Any]]:
    """Collect all reported tie states per staff, including contradictory reports."""
    staves: dict[str, set[str]] = {}
    unparsed: list[Any] = []
    for raw in entries:
        if isinstance(raw, dict):
            staff, state = raw.get("staff"), raw.get("state")
            if isinstance(staff, str) and re.fullmatch(r"[1-9]\d*", staff) and state in ("tied", "not_tied", "unclear"):
                staves.setdefault(staff, set()).add(state)
            else:
                unparsed.append(raw)
            continue
        text = str(raw or "").strip()
        if not text:
            continue
        found = _STAFF_MENTION_RE.findall(text)
        negated = bool(_NEGATED_TIE_RE.search(text))
        if not found:
            if not negated:
                unparsed.append(text)
            continue
        state = "not_tied" if negated else "unclear" if re.search(r"\bunclear\b", text, re.I) else "tied"
        for staff in found:
            staves.setdefault(staff, set()).add(state)
    return staves, unparsed


def read_tie_decisions(stage3_dir: Path, *, pages: list[int]) -> list[dict[str, Any]] | None:
    path = stage3_dir / "tie_decisions.json"
    if not path.is_file():
        return None
    data = json.loads(path.read_bytes())
    if isinstance(data, dict):
        if data.get("reviewed") is not True:
            raise ValueError(f"{path}: reviewed must be true")
        data = data.get("ties")
    return validate_cross_page_ties(data, pages=pages)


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
    editor_ties: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve cross-page tie candidates deterministically from Stage 3a page_edge_ties + Stage 3 MEIs."""
    stage3_dir = Path(stage3_dir)
    ties_path = stage3_dir / "cross_page_ties.json"
    ordered_pages = [int(rec["bsb_image_number"]) for rec in unit_records]

    decisions = read_tie_decisions(stage3_dir, pages=ordered_pages)
    if decisions is not None:
        return {"source": "tie_decisions", "ties": decisions, "ambiguous": [],
                "path": str(stage3_dir / "tie_decisions.json")}

    existing = json.loads(ties_path.read_bytes()) if ties_path.is_file() else []
    approved = validate_cross_page_ties(editor_ties or [], pages=ordered_pages)

    def finish(ties, ambiguous):
        if approved:
            by_seam = {(rec["from_page"], rec["to_page"], rec["startid"], rec["endid"]): rec
                       for rec in validate_cross_page_ties(ties, pages=ordered_pages) + approved}
            return {"source": "decisions", "ties": validate_cross_page_ties(list(by_seam.values()), pages=ordered_pages),
                    "ambiguous": ambiguous, "path": None}
        if ties and write_file and not ambiguous:
            atomic_write_json(ties_path, ties)
        return {"source": "resolved" if ties else "none", "ties": ties, "ambiguous": ambiguous,
                "path": str(ties_path) if ties and write_file and not ambiguous else None}

    if isinstance(existing, list) and existing:
        if approved:
            return finish(existing, [])
        validate_cross_page_ties(existing, pages=ordered_pages)
        return {
            "source": "existing",
            "ties": existing,
            "ambiguous": [],
            "path": str(ties_path),
        }

    if len(unit_records) < 2:
        return finish([], [])

    readings_path = blind_readings_path or (stage3_dir / "stage3_blind_readings.json")
    if not readings_path.is_file():
        anchored_path = stage3_dir / "stage3_audit_findings.json"
        readings_path = anchored_path if anchored_path.is_file() else readings_path
    if not readings_path.is_file():
        return finish([], [])

    slices = json.loads(readings_path.read_text(encoding="utf-8"))
    if not isinstance(slices, list):
        return finish([], [])

    incoming_by_unit: dict[str, list[Any]] = {}
    outgoing_by_unit: dict[str, list[Any]] = {}
    for sl in slices:
        if not isinstance(sl, dict):
            continue
        stem = str(sl.get("bsb_stem") or "")
        edge = sl.get("page_edge_ties") or {}
        if not isinstance(edge, dict):
            continue
        for item in edge.get("m1_incoming") or []:
            incoming_by_unit.setdefault(stem, []).append(item)
        for item in edge.get("last_bar_outgoing") or []:
            outgoing_by_unit.setdefault(stem, []).append(item)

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

        candidate_staves = []
        approved_staves = {tie.get("staff") for tie in approved
                           if (tie["from_page"], tie["to_page"]) == (from_page, to_page)}
        for staff in dict.fromkeys([*out_staves, *in_staves]):
            if staff in approved_staves:
                continue
            outgoing, incoming = out_staves.get(staff, set()), in_staves.get(staff, set())
            if outgoing == incoming == {"tied"}:
                candidate_staves.append(staff)
            elif (outgoing | incoming) & {"tied", "unclear"}:
                reason = "unilateral/one-sided tie report requires confirmation in tie_decisions.json"
                if "unclear" in (outgoing | incoming) or len(outgoing) > 1 or len(incoming) > 1:
                    reason = "unclear or conflicting tie report requires confirmation in tie_decisions.json"
                ambiguous.append({"seam": f"{prev_unit}->{next_unit}", "staff": staff,
                                  "reason": reason, "outgoing": out_mentions, "incoming": in_mentions})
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
    return finish(resolved, ambiguous)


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

    unresolved_holds = unresolved_position_holds(stage3_dir, unit_ids=unit_ids)
    return {
        "stray_controls_total": sum(len(v) for v in stray_controls.values()),
        "stray_controls_by_unit": stray_controls,
        "slur_counts_by_unit": slur_counts,
        "position_flags_total": sum(v["flagged_measure_count"] for v in position_flags.values()),
        "position_flags_by_unit": position_flags,
        "position_holds_unresolved_total": len(unresolved_holds),
        "position_holds_unresolved": unresolved_holds,
    }
