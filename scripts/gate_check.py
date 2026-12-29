#!/usr/bin/env python3
"""Run the deterministic editorial gate on an MEI page or work file."""
from __future__ import annotations

import argparse
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from ai_editorial_loop.gate import run_deterministic_gate
from ai_editorial_loop.lyric_lint import bsb_page, cross_page_endpoints, mei_page


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mei", type=Path, help="MEI file to validate")
    parser.add_argument("--work-mode", action="store_true", help="Treat as complete work (enable final-barline check)")
    parser.add_argument("--require-lyrics", action="store_true", help="Require syllable underlay")
    parser.add_argument("--cross-page-ties", type=Path, help="JSON file of cross-page tie records")
    parser.add_argument("--page", type=int, help="Override the inferred BSB image number for cross-page ties")
    parser.add_argument("--fix-accid-ges", action="store_true", help="Regenerate @accid.ges in place before checking")
    parser.add_argument("--expected-pages", type=int, default=None, help="Assert exact Verovio page count")
    parser.add_argument("--expected-systems", type=int, default=None, help="Assert exact Verovio system count")
    parser.add_argument("--measure-id", action="append", default=None, help="Filter system report to measure xml:id(s)")
    parser.add_argument("--render-dir", type=Path, default=None, help="Optional directory to emit Verovio PNG renders/crops")
    parser.add_argument("--render-prefix", default="edited", help="Filename prefix for rendered PNGs")
    parser.add_argument("--json-out", type=Path, default=None, help="Write full JSON gate report to this path")
    parser.add_argument("--staff-roles", default=None, help="Optional JSON dict of staff_n -> role (e.g. '{\"1\":\"cantus\"}')")
    args = parser.parse_args(argv)

    staff_roles = json.loads(args.staff_roles) if args.staff_roles else None
    endids = None
    if args.cross_page_ties:
        page = None if args.work_mode else args.page
        if not args.work_mode and page is None:
            try:
                page = mei_page(ET.parse(args.mei).getroot(), args.mei)
            except ET.ParseError:
                page = bsb_page(args.mei)
            else:
                if page is None:
                    parser.error("Cannot infer the BSB image number for --cross-page-ties. Supply --page.")
        if args.work_mode or page is not None:
            endids = cross_page_endpoints(json.loads(args.cross_page_ties.read_bytes()), page)
    result = run_deterministic_gate(
        args.mei,
        staff_roles=staff_roles,
        page_mode=not args.work_mode,
        fix_accid_ges=args.fix_accid_ges,
        measure_ids=args.measure_id,
        expected_pages=args.expected_pages,
        expected_systems=args.expected_systems,
        render_dir=args.render_dir,
        render_prefix=args.render_prefix,
        require_lyrics=args.require_lyrics,
        extra_tie_endids=endids,
    )
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    summary = {
        "file": result["file"],
        "passed": result["passed"],
        "blocking_error_count": len(result["blocking_errors"]),
        "warning_count": len(result["warnings"]),
        "stages": result["stages"],
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
