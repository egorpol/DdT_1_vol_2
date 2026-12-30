#!/usr/bin/env python3
"""Generate Stage 3 adversarial visual audit markdown packets from Stage 2 reports."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from edition_pipeline.edition_config import EditionConfig, edition_root_for, load_edition_config
from edition_pipeline.telemetry import extract_markdown_png_paths

_INCOMING_ALLOWLIST = ("key_sig", "meter")
_BLIND_FORBIDDEN = (
    "Verovio",
    "stage2_edit_mode",
    "Gate findings",
    "active_cross_bar_ties",
    "- Kritische Bemerkungen:",
)
_STAFF_DSL_RE = re.compile(r"^- Staff \d+ DSL:", re.M)
_INCOMING_STATE_RE = re.compile(r"^- Incoming State:[ \t]*(?:`([^`]+)`|([^\n]+))", re.M | re.I)


def is_pitch_ruler(path: str) -> bool:
    crop = Path(path.lower())
    return "facs_ruler" in crop.parts or ("_ruler_" in crop.name and "_line_ruler_" not in crop.name)


def validate_blind_audit_packet(text: str) -> None:
    """Reject Stage 3 packets that are not safe to feed a blind auditor."""
    if not isinstance(text, str) or "Mode: blind" not in text:
        raise ValueError("Blind audit packet is missing 'Mode: blind'")
    for token in _BLIND_FORBIDDEN:
        if token in text:
            raise ValueError(f"Blind audit packet contains forbidden Stage-2 anchor {token!r}")
    if _STAFF_DSL_RE.search(text):
        raise ValueError("Blind audit packet contains forbidden Stage-2 Staff DSL anchors")
    states = _INCOMING_STATE_RE.findall(text)
    if any(re.search(r'["\']clefs["\']\s*:', quoted or unquoted, re.I) for quoted, unquoted in states):
        raise ValueError("Blind audit packet contains clefs in Incoming State")
    if any(is_pitch_ruler(path) for path in extract_markdown_png_paths(text)):
        raise ValueError("Blind audit packet contains a pitch-ruler image path")


def _staff_sort_key(staff_n: str) -> tuple[int, int] | tuple[int, str]:
    return (0, int(staff_n)) if str(staff_n).isdigit() else (1, str(staff_n))


def _blind_incoming_state(incoming: dict | None) -> dict:
    src = incoming or {}
    return {key: src[key] for key in _INCOMING_ALLOWLIST if key in src}


def _stage0_record(stage0_dir: Path, stem: str) -> dict:
    manifest_path = stage0_dir / "stage0_manifest.json"
    if not manifest_path.is_file():
        return {}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    return next(
        (r for r in manifest.get("pages") or [] if (r.get("unit_id") or r.get("bsb_stem")) == stem),
        {},
    )


def _ensure_line_ruler_crops(
    *, stem: str, rec: dict, stage3_dir: Path, cfg: EditionConfig,
) -> dict[str, str]:
    """Lazily render clef-blind L1..L5 staff-line ruler crops for an existing Stage 0 run."""
    facs = rec.get("facs_crops") or {}
    existing = facs.get("line_ruler_measure_pngs") or {}
    if existing and all(Path(p).is_file() for p in existing.values()):
        return {str(k): str(v) for k, v in existing.items()}
    img_path = Path(facs.get("source_image") or "")
    mei_path = Path(rec.get("stage0_mei") or "")
    systems_raw = facs.get("systems") or []
    if not (img_path.is_file() and mei_path.is_file() and systems_raw):
        return {}
    zone_systems: list[list[dict[str, object]]] = []
    for sys_rec in systems_raw:
        cur: list[dict[str, object]] = []
        for m in sys_rec.get("measures") or []:
            bbox = m.get("bbox")
            if not bbox or len(bbox) != 4:
                continue
            cur.append({
                "measure_id": m.get("measure_id"),
                "zone_id": m.get("zone_id"),
                "ulx": int(bbox[0]),
                "uly": int(bbox[1]),
                "lrx": int(bbox[2]),
                "lry": int(bbox[3]),
            })
        if cur:
            zone_systems.append(cur)
    if not zone_systems:
        return {}
    from ai_editorial_loop.notehead_geometry import render_page_staff_ruler_crops

    out_dir = stage3_dir / "line_rulers" / stem
    rendered = render_page_staff_ruler_crops(
        img_path,
        mei_path,
        zone_systems,
        out_dir,
        prefix=f"{stem}_line_ruler",
        scale=cfg.stage0.staff_ruler_scale,
        pad_x=cfg.stage0.staff_ruler_pad_x,
        pad_y=cfg.stage0.staff_ruler_pad_y,
        label_mode="line_number",
    )
    return {str(k): str(v) for k, v in (rendered.get("measure_pngs") or {}).items()}


def build_audit_packet(
    page: int | None,
    stage2_dir: Path,
    stage3_dir: Path,
    *,
    unit: str | None = None,
    bundles_override: Path | None = None,
    mode: str = "blind",
    use_ruler_crops: bool = False,
    ruler_mode: str | None = None,
    stage0_dir: Path | None = None,
    edition_config: EditionConfig | None = None,
) -> Path:
    if mode not in ("blind", "anchored"):
        raise ValueError(f"Unsupported audit packet mode: {mode!r}")
    resolved_ruler_mode = ruler_mode if ruler_mode is not None else ("pitch" if use_ruler_crops else "none")
    if resolved_ruler_mode not in ("none", "line_numbers", "pitch"):
        raise ValueError(f"Unsupported ruler_mode: {resolved_ruler_mode!r}")
    if mode == "blind" and resolved_ruler_mode == "pitch":
        raise ValueError("Blind audit packets cannot use pitch rulers")
    cfg = edition_config or load_edition_config(edition_root_for(stage2_dir))
    stem = unit or cfg.page_stem(int(page))
    rep_path = stage2_dir / f"{stem}_stage2_report.json"
    rep = json.loads(rep_path.read_text(encoding="utf-8"))
    page_num = int(page if page is not None else rep["page"])
    final_sum = rep["final_summary"]
    bundles = json.loads((bundles_override or Path(final_sum["bundles_json"])).read_text(encoding="utf-8"))
    stage0_rec = _stage0_record(stage0_dir or stage2_dir.parent / "stage0", stem) if mode == "blind" else {}
    unruled = (stage0_rec.get("facs_crops") or {}).get("unruled_measure_pngs") or {}
    lazy_line_rulers: dict[str, str] = {}
    if mode == "blind" and resolved_ruler_mode == "line_numbers":
        has_all = all(
            bool((m.get("crops") or {}).get("facs_measure_line_ruler_png"))
            and Path(m["crops"]["facs_measure_line_ruler_png"]).is_file()
            for b in bundles
            for m in b.get("measures") or []
        )
        if not has_all:
            lazy_line_rulers = _ensure_line_ruler_crops(
                stem=stem,
                rec=stage0_rec,
                stage3_dir=stage3_dir,
                cfg=cfg,
            )

    edit_modes: dict[str, str] = {}
    if mode == "anchored":
        for r in range(1, int(rep["rounds_executed"]) + 1):
            ef = stage2_dir / f"{stem}_iter{r}_edits.json"
            if ef.is_file():
                ed = json.loads(ef.read_text(encoding="utf-8"))
                for sys_val in ed.values():
                    for m in (sys_val or {}).get("measures", []):
                        edit_modes[m["measure_id"]] = m.get("edit_mode", "?")

    n_bars = sum(b["measure_count"] for b in bundles)
    title = (
        "Blind Stage 3 Visual Audit Packet"
        if mode == "blind"
        else "Stage 3 Adversarial Visual Audit Packet"
    )
    lines = [
        f"# {title} — {stem} (p. {cfg.printed_page(page_num)}, {len(bundles)} systems, {n_bars} measures)",
        "",
    ]
    if mode == "blind":
        lines.append("Mode: blind")
        lines.append("")
    for b in bundles:
        lines.append(f"## System {b['system']} ({b['measure_count']} measures)")
        lines.append(f"- BSB Facsimile System PNG: `{b['crops'].get('facs_system_png')}`")
        if mode == "anchored":
            lines.append(f"- Stage-2 Verovio System PNG: `{b['crops'].get('verovio_system_png')}`")
            lines.append(f"- Incoming State: `{json.dumps(b['incoming_state'], ensure_ascii=False)}`")
        else:
            lines.append(
                f"- Incoming State: `{json.dumps(_blind_incoming_state(b.get('incoming_state')), ensure_ascii=False)}`"
            )
        if mode == "anchored" and b.get("kritische_bemerkungen"):
            lines.append(f"- Kritische Bemerkungen: `{json.dumps(b['kritische_bemerkungen'], ensure_ascii=False)}`")
        lines.append("")
        for m in b["measures"]:
            mid = m["measure_id"]
            if mode == "anchored":
                em = edit_modes.get(mid, "?")
                rb = f", right={m['right_barline']}" if m.get("right_barline") else ""
                lines.append(f"### m.{m['measure_n']} (`{mid}`, stage2_edit_mode=`{em}`{rb})")
            else:
                lines.append(f"### m.{m['measure_n']} (`{mid}`)")
            crops = m["crops"]
            zoom_path = crops.get("facs_measure_png")
            if mode == "blind":
                candidates = []
                if resolved_ruler_mode == "line_numbers":
                    candidates.extend(
                        path for path in (crops.get("facs_measure_line_ruler_png"), lazy_line_rulers.get(mid))
                        if path and Path(path).is_file()
                    )
                candidates.extend((crops.get("facs_measure_unruled_png"), unruled.get(mid), zoom_path))
                zoom_path = next((path for path in candidates if path and not is_pitch_ruler(path)), None)
                if zoom_path is None and any(candidates):
                    raise ValueError(f"{stem} {mid}: blind audit requires a line ruler or unruled facsimile")
            lines.append(f"- Zoomed BSB PNG: `{zoom_path}`")
            if mode == "anchored":
                lines.append(f"- Zoomed Stage-2 Verovio PNG: `{m['crops'].get('verovio_measure_png')}`")
                for st_n in sorted(m.get("dsl", {}), key=_staff_sort_key):
                    lines.append(f"- Staff {st_n} DSL: `{' // '.join(m['dsl'][st_n])}`")
                if m.get("findings"):
                    lines.append(f"- Gate findings: `{json.dumps(m['findings'], ensure_ascii=False)}`")
            lines.append("")

    packet = "\n".join(lines)
    if mode == "blind":
        validate_blind_audit_packet(packet)
    stage3_dir.mkdir(parents=True, exist_ok=True)
    out_name = f"stage3_audit_packet_{unit}.md" if unit else f"stage3_audit_packet_{page_num:0{cfg.source.page_digits}d}.md"
    out = stage3_dir / out_name
    out.write_text(packet, encoding="utf-8")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--pages", nargs="+", type=int, default=[])
    ap.add_argument("--units", nargs="+", default=[])
    ap.add_argument("--stage2-dir", type=Path, default=Path("validation/runs/pilot_a/stage2"))
    ap.add_argument("--stage3-dir", type=Path, default=Path("validation/runs/pilot_a/stage3"))
    ap.add_argument("--mode", choices=("blind", "anchored"), default="blind")
    ap.add_argument("--use-ruler-crops", action="store_true")
    ap.add_argument("--ruler-mode", choices=("none", "line_numbers", "pitch"), default=None)
    ap.add_argument("--stage0-dir", type=Path, default=None)
    ap.add_argument("--edition-config", type=Path)
    args = ap.parse_args()
    cfg = load_edition_config(config_path=args.edition_config) if args.edition_config else None
    for p in args.pages:
        out = build_audit_packet(
            p, args.stage2_dir, args.stage3_dir, mode=args.mode,
            use_ruler_crops=args.use_ruler_crops, ruler_mode=args.ruler_mode,
            stage0_dir=args.stage0_dir, edition_config=cfg,
        )
        print(f"Wrote {out}")
    for u in args.units:
        out = build_audit_packet(
            None, args.stage2_dir, args.stage3_dir, unit=u, mode=args.mode,
            use_ruler_crops=args.use_ruler_crops, ruler_mode=args.ruler_mode,
            stage0_dir=args.stage0_dir, edition_config=cfg,
        )
        print(f"Wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
