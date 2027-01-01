"""Stage 3 parallel adversarial half-page visual audit workflow for the configured edition.

Run via Antigravity `run_workflow` with Args:
  {
    "stage3_dir": "validation/runs/part1_10_ach_du_feiner_reiter/stage3",
    "pages": [79, 80, 81, 82, 83, 84],
    "work_context": "Work title and catalogue identifier",
    "mode": "blind",
    "out_filename": "stage3_blind_readings.json",
    "model": "inherit"
  }

Optional `slices` arg overrides automatic balanced half-page splitting:
  [{"page": 79, "systems": [1, 2, 3]}, {"page": 79, "systems": [4, 5, 6, 7]}, ...]

Default ``mode="blind"`` asks the auditor to transcribe every bar independently from
the BSB facsimile. ``mode="anchored"`` preserves the legacy Stage-2-aware findings audit.
"""
import asyncio
import inspect
import json
import math
import re
import sys
import time
from pathlib import Path

ROOT = Path(WORKSPACES[0])
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from ai_editorial_loop.process_work_common import (
    parse_bool_arg,
    resolve_model_revision,
    AgentTimeoutError,
    merge_blind_slice_results,
    merge_child_telemetry_records,
    run_with_agent_timeout,
    split_blind_slice_markdown,
)
from build_stage3_audit_packet import validate_blind_audit_packet
from edition_pipeline.checkpoints import (
    assert_unique_checkpoint_keys,
    checkpoint_path_for,
    load_valid_stage_checkpoint,
    slice_checkpoint_key,
    write_stage_checkpoint,
)
from edition_pipeline.edition_config import load_edition_config
from edition_pipeline.fingerprints import normalize_repo_path, sha256_file, sha256_json, sha256_text
from edition_pipeline.receipts import atomic_write_json, build_stage3a_receipt, write_receipt
from edition_pipeline.telemetry import (
    aggregate_telemetry_records,
    build_child_call_record,
    compact_telemetry_summary,
    count_prompt_images,
    extract_markdown_png_paths,
    extract_packet_image_map,
    read_agent_tokens,
    resumed_call_wrapper,
    utc_now,
)

EDITION_CONFIG = load_edition_config(ROOT)

STAGE3_DIR = ROOT / args["stage3_dir"]
PAGES = [int(p) for p in args.get("pages", [])]
UNITS = list(args.get("units", []))
WORK_CONTEXT = str(args.get("work_context", EDITION_CONFIG.edition.display_name))
MODE = str(args.get("mode", "blind"))
if MODE not in ("blind", "anchored"):
    raise RuntimeError(f"Unsupported Stage 3a mode: {MODE!r}")
_DEFAULT_OUT = "stage3_blind_readings.json" if MODE == "blind" else "stage3_audit_findings.json"
OUT_FILENAME = str(args.get("out_filename", _DEFAULT_OUT))
MODEL = str(args.get("model", "inherit"))
MODEL_REVISION = resolve_model_revision(
    MODEL, args.get("model_revision"), parent_conversation_id=globals().get("CONVERSATION_ID"),
)
EXPLICIT_SLICES = args.get("slices")
STAGE2_DIR = (ROOT / args["stage2_dir"]) if args.get("stage2_dir") else None
RESUME = parse_bool_arg(args, "resume", True)
MAX_PARALLEL_SLICES = int(args.get("max_parallel_slices", 0))
_DEFAULT_MAX_SYSTEMS_PER_SLICE = 1 if (MODE == "blind" and EDITION_CONFIG.vocal) else 0
MAX_SYSTEMS_PER_SLICE = int(args.get("max_systems_per_slice", _DEFAULT_MAX_SYSTEMS_PER_SLICE))
AGENT_TIMEOUT_SECONDS = int(args.get("agent_timeout_seconds", 600))
AUTO_SPLIT_ON_TIMEOUT = parse_bool_arg(args, "auto_split_on_timeout", MODE == "blind")
MIN_SPLIT_BARS = max(1, int(args.get("min_split_bars", 2)))
MAX_BARS_PER_SLICE = int(args.get("max_bars_per_slice", 4 if MODE == "blind" and EDITION_CONFIG.vocal else 0))
MAX_CALL_TOKENS = max(0, int(args.get("max_call_tokens", 0)))
ESCALATE_TERMINAL_TIMEOUT = parse_bool_arg(args, "escalate_terminal_timeout", False)
TERMINAL_TIMEOUT_RETRIES = max(0, int(args.get("terminal_timeout_retries", 1)))
TELEMETRY_FILENAME = str(args.get("telemetry_filename", "stage3a_telemetry.json"))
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

AUDIT_SCHEMA = {
    "type": "object",
    "properties": {
        "bsb_stem": {"type": "string"},
        "page": {"type": "integer"},
        "systems_audited": {"type": "array", "items": {"type": "integer"}},
        "bars_checked": {"type": "integer"},
        "page_edge_ties": {
            "type": "object",
            "properties": {
                "m1_incoming": {"type": "array", "items": {"type": "string"}},
                "last_bar_outgoing": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["m1_incoming", "last_bar_outgoing"],
        },
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "system": {"type": "integer"},
                    "measure_n": {"type": "string"},
                    "measure_id": {"type": "string"},
                    "staff": {"type": "string"},
                    "layer": {"type": "string"},
                    "severity": {"type": "string", "enum": ["critical", "major", "minor"]},
                    "category": {
                        "type": "string",
                        "enum": [
                            "pitch",
                            "octave",
                            "accidental",
                            "rhythm",
                            "tuplet",
                            "rest",
                            "tie",
                            "slur",
                            "beam",
                            "voice_layer",
                            "clef",
                            "barline",
                            "cross_staff",
                            "heading_or_dir",
                            "fingering",
                            "other",
                        ],
                    },
                    "description": {"type": "string"},
                    "suggested_dsl_or_fix": {"type": "string"},
                },
                "required": [
                    "system",
                    "measure_n",
                    "measure_id",
                    "staff",
                    "layer",
                    "severity",
                    "category",
                    "description",
                    "suggested_dsl_or_fix",
                ],
            },
        },
        "summary": {"type": "string"},
    },
    "required": [
        "bsb_stem",
        "page",
        "systems_audited",
        "bars_checked",
        "page_edge_ties",
        "findings",
        "summary",
    ],
}

EDGE_TIE_ITEM = {
    "anyOf": [
        {"type": "string"},
        {"type": "object", "properties": {
            "staff": {"type": "string"},
            "state": {"type": "string", "enum": ["tied", "not_tied", "unclear"]},
            "note": {"type": "string"},
        }, "required": ["staff", "state", "note"]},
    ],
}

BLIND_AUDIT_SCHEMA = {
    "type": "object",
    "properties": {
        "bsb_stem": {"type": "string"},
        "page": {"type": "integer"},
        "systems_audited": {"type": "array", "items": {"type": "integer"}},
        "bars_checked": {"type": "integer"},
        "page_edge_ties": {
            "type": "object",
            "properties": {
                "m1_incoming": {"type": "array", "items": EDGE_TIE_ITEM},
                "last_bar_outgoing": {"type": "array", "items": EDGE_TIE_ITEM},
            },
            "required": ["m1_incoming", "last_bar_outgoing"],
        },
        "measures": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "system": {"type": "integer"},
                    "measure_n": {"type": "string"},
                    "measure_id": {"type": "string"},
                    "staff_dsl": {"type": "object"},
                    "right_barline": {"type": ["string", "null"]},
                    "left_barline": {"type": ["string", "null"]},
                    "metcon": {"type": ["string", "null"]},
                    "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                    "doubts": {"type": "array", "items": {"type": "string"}},
                    "non_dsl_notes": {"type": "array", "items": {"type": "string"}},
                },
                "required": [
                    "system",
                    "measure_n",
                    "measure_id",
                    "staff_dsl",
                    "right_barline",
                    "left_barline",
                    "metcon",
                    "confidence",
                    "doubts",
                    "non_dsl_notes",
                ],
            },
        },
        "summary": {"type": "string"},
    },
    "required": [
        "bsb_stem",
        "page",
        "systems_audited",
        "bars_checked",
        "page_edge_ties",
        "measures",
        "summary",
    ],
}

AUDITOR_PROTOCOL = """You are an independent, adversarial Stage 3 musicological visual auditor for a scholarly MEI 5.1 edition of {composer}'s {edition_title} ({source_label}).

WORK CONTEXT:
{work_context}

STRICT AUDIT PROTOCOL:
1. You are READ-ONLY. Never modify files or run shell commands. Use `read_file` to inspect PNG crops, then return strict JSON via `finish`.
2. Inspect EVERY system in your assigned slice:
   - Read BOTH the BSB Facsimile System PNG AND the Stage-2 Verovio System PNG side by side.
   - Read EVERY individual Zoomed BSB PNG in your slice at full native resolution (and the Zoomed Stage-2 Verovio PNG whenever comparing dense passages, accidentals, ledger lines, chords, or polyphony).
3. Audit EVERY SINGLE MEASURE, even when `stage2_edit_mode="none"`. Do NOT trust Stage 2!
4. Check systematically:
   - **Pitch & Octave**: Verify every notehead against the active clef (`G2`, `F3`, `F4`, `C1`, `C2`, `C3`, `C4`), especially ledger lines, chords, voice crossings, mid-bar clef changes, and cross-staff notes (`@s1` / `@s2`).
   - **Clef landmarks**: `C2` lines `a3 c4 e4 g4 b4`, spaces `b3 d4 f4 a4`. `F3` lines `b2 d3 f3 a3 c4`, spaces `c3 e3 g3 b3`. Read each list from bottom to top.
   - **Accidentals**: Verify every printed accidental and its placement in the DSL. Use bare accidentals for inline glyphs and `@edit` for above-staff editorial ficta per the edition guidance. Check for unprinted accidentals.
   - **Rhythm, Dots & Tuplets**: Verify every duration, augmentation dot, beam/flag count (8th vs 16th vs 32nd), and tuplet subdivision.
   - **Rests & Voices**: Verify active voice count matches the print (no dropped voices, no phantom voices, `<mRest/>` for full-bar silence, stacked `["mRest", "mRest"]` when two whole-bar rests are printed on one silent staff, no unprinted visible rests vs diplomatic `<space/>`).
   - **Ties & Slurs**: Verify intra-bar, cross-bar, cross-system, and page-edge ties. If your slice includes `m.1` of the page, record any incoming tie from the previous page in `page_edge_ties.m1_incoming`; if it includes the last bar of the page, record any outgoing tie to the next page in `page_edge_ties.last_bar_outgoing` (otherwise `[]`).
   - **Beams, Stems, Cross-Staff, Fermatas & Barlines**: Verify printed beam groupings, fermatas, double barlines (`dbl`), repeat barlines (`rptend`, `rptstart`, `rptboth`), final barline (`end`), and invisible split-bar barlines (`right="invis"`).
   - **Ignore**: Purely cosmetic Verovio vertical/horizontal rest placement overlaps (fixed deterministically after Stage 3 by `scripts/fix_rest_placements.py`), cautionary meter signatures before mid-page `<scoreDef>`, and top-of-variation headings that `assemble_work_mei.py` injects (though DO report missing slurs, fermatas, repeat barlines, mid-bar clefs, or genuine non-heading directions like `Applicatio:` / `etc.` as `minor` notes if absent).
5. For every REAL discrepancy, verify against the zoomed BSB PNG first (no false positives!), cite exact beat/staff/layer/pitch, and provide an exact verified replacement DSL or surgical fix in `suggested_dsl_or_fix` (confirming layer duration sums match the active meter). If the slice matches the configured BSB print faithfully, return `findings: []`.
"""

BLIND_AUDITOR_PROTOCOL = """You are an independent, blind Stage 3a musicological visual auditor for a scholarly MEI 5.1 edition of {composer}'s {edition_title} ({source_label}).

WORK CONTEXT:
{work_context}

STRICT BLIND AUDIT PROTOCOL:
1. You are READ-ONLY. Never modify files or run shell commands. Use `read_file` to inspect PNG crops, then return strict JSON via `finish`.
2. You are given ONLY BSB facsimile crops. Do NOT expect Stage-2 Verovio renders or Stage-2 DSL.
3. For EVERY system, first read printed system-initial clefs directly from `facs_system_png`. Treat `incoming_state` only as a fallback for meter or key signature when those are not reprinted at the system start.
4. Transcribe EVERY measure independently in Voice DSL from its zoomed BSB crop (`facs_measure_png`). Read pitches against the active clef, including mid-bar clef changes.
5. Record non-DSL printed elements (slurs, directions, fermatas, headings, fingerings) in `non_dsl_notes`. Record uncertainties (smudges, ambiguous accidentals/ties/clefs) in `doubts`.
6. If your slice includes the first measure of the page, record incoming ties from the previous page in `page_edge_ties.m1_incoming`; if it includes the last bar, record outgoing ties in `page_edge_ties.last_bar_outgoing` (otherwise `[]`). For each reported staff, give its number as a string, a state of tied/not_tied/unclear, and a short note.
7. Return one `measures[]` entry per bar in the slice, with `staff_dsl` mapping staff numbers to layer DSL lists, plus barlines, metcon, confidence, doubts, and non_dsl_notes.
8. **Neutral staff-line overlay & single-pass discipline (CRITICAL)**:
   - Zoomed BSB crops may display a clef-blind blue/teal staff-line overlay labeled `L1` (bottom line) through `L5` (top line) on both margins, with NO pitch letters. Read each notehead directly against `L1`–`L5` and translate to pitch using the system's printed clef from `facs_system_png`.
   - Transcribe ONLY the measures explicitly listed in your slice. Use `facs_system_png` ONLY for system-initial clefs, key signature, and system-edge ties — NEVER transcribe, reconstruct, or cross-check bars outside your assigned slice.
   - Work briskly in ONE pass per bar: read each notehead's line/space once, verify the bar's duration sum once, and move on. NEVER loop recounting lines or testing hypothetical counterpoint re-readings; if a notehead sits tight between a line and a space after one check, commit your direct visual reading and note the alternative in `doubts`.

VOICE DSL & ENCODING CONVENTIONS (follow strictly so your reading compiles and compares cleanly):
- Note token: `[~]<a-g>[#|b|n|##|bb]<0-8>:<dur>[.|..][~][@edit][@s1|@s2][@fermata]`
- Valid `<dur>` tokens ONLY: `long`, `breve`, `1`, `2`, `4`, `8`, `16`, `32`, `64` (NEVER abbreviate `breve` as `br`!).
- Rests: `r:<dur>[.|..][@s1|@s2][@fermata]`. Full-measure silence MUST be `mRest` (NEVER `r:breve` or `r:br`!).
- Beams, chords, tuplets, mid-bar clefs: `[c4:8 d4:8]`, `(d4 f#4):2`, `tuplet(3:2)[a4:8 bb4:8 c5:8]`, `clef(C3)`.
- Written accidentals: use bare `#`, `b`, or `n` for inline accidentals printed before the notehead. Use `@edit` for above-staff editorial ficta per the edition guidance, including on individual chord pitches as in `(d4 f#4@edit):2`. Leave carried or key-signature accidentals implicit on notes without a printed glyph.
- Ties: intra-bar `g4:2~ g4:8`; outgoing cross-bar tie across right barline = trailing `~` (`d4:2~`); incoming cross-bar tie across left barline = leading `~` (`~d4:2`).
- Barlines & metcon: emit `right_barline: null` for ordinary single barlines (use `"dbl"`, `"end"`, `"rptend"`, `"rptboth"`, or `"invis"` only when non-default); `left_barline: null` unless `"rptstart"`; `metcon: null` for normal metrical bars (`"false"` only for incomplete/split/`long` bars).
- Clef landmarks (bottom to top):
  - `G2` lines `e4 g4 b4 d5 f5`. `F4` lines `g2 b2 d3 f3 a3`.
  - `C1` lines `c4 e4 g4 b4 d5`. `C4` lines `d3 f3 a3 c4 e4`.
  - `C3` lines `f3 a3 c4 e4 g4`, spaces `g3 b3 d4 f4`.
  - `C2` lines `a3 c4 e4 g4 b4`, spaces `b3 d4 f4 a4`.
  - `F3` lines `b2 d3 f3 a3 c4`, spaces `c3 e3 g3 b3`.
"""


def parse_system_numbers(packet_text: str) -> list[int]:
    return [int(m.group(1)) for m in re.finditer(r"^## System (\d+)\b", packet_text, flags=re.M)]


def extract_systems_from_packet(packet_text: str, systems: list[int]) -> str:
    parts = re.split(r"(?=^## System \d+\b)", packet_text, flags=re.M)
    header = parts[0].strip()
    wanted = set(systems)
    selected = [header]
    found: set[int] = set()
    for part in parts[1:]:
        m = re.match(r"^## System (\d+)\b", part)
        if m:
            sys_no = int(m.group(1))
            if sys_no in wanted:
                selected.append(part.strip())
                found.add(sys_no)
    missing = sorted(wanted - found)
    if missing:
        raise RuntimeError(f"Requested system(s) {missing} not found in audit packet")
    return "\n\n".join(selected)


def build_slices() -> list[dict]:
    if EXPLICIT_SLICES:
        out = []
        for sl in EXPLICIT_SLICES:
            p = int(sl["page"])
            printed = EDITION_CONFIG.printed_page(p)
            sys_list = [int(s) for s in sl["systems"]]
            u = sl.get("unit")
            out.append({
                "page": p,
                "unit": u,
                "printed_page": printed,
                "systems": sys_list,
                "label": f"{u or f'p.{printed}'} Sys {sys_list[0]}-{sys_list[-1]}",
            })
        return out

    max_per_slice = int(globals().get("MAX_SYSTEMS_PER_SLICE") or 0)

    if UNITS:
        out = []
        for u_spec in UNITS:
            u = u_spec["unit"] if isinstance(u_spec, dict) else str(u_spec)
            p = int(u_spec["page"]) if isinstance(u_spec, dict) else 0
            pkt_path = STAGE3_DIR / f"stage3_audit_packet_{u}.md"
            if not pkt_path.is_file():
                parsed_p = p or EDITION_CONFIG.parse_page_number(u) or 0
                if parsed_p and u == EDITION_CONFIG.page_stem(parsed_p):
                    page_pkt = STAGE3_DIR / f"stage3_audit_packet_{parsed_p:0{EDITION_CONFIG.source.page_digits}d}.md"
                    if page_pkt.is_file():
                        pkt_path = page_pkt
            if not pkt_path.is_file():
                raise FileNotFoundError(f"Missing Stage 3 audit packet: {pkt_path}")
            pkt_text = pkt_path.read_text(encoding="utf-8")
            if p == 0:
                m_p = re.search(r"\(p\.\s*(-?\d+),", pkt_text)
                p = EDITION_CONFIG.image_number_from_printed(int(m_p.group(1))) if m_p else 0
            sys_nums = parse_system_numbers(pkt_text)
            if not sys_nums:
                raise RuntimeError(f"No systems found in {pkt_path}")
            if max_per_slice > 0:
                groups = [sys_nums[i:i + max_per_slice] for i in range(0, len(sys_nums), max_per_slice)]
            elif len(sys_nums) <= 4:
                groups = [sys_nums]
            else:
                mid = math.ceil(len(sys_nums) / 2)
                groups = [sys_nums[:mid], sys_nums[mid:]]
            for grp in groups:
                out.append({
                    "page": p,
                    "unit": u,
                    "printed_page": EDITION_CONFIG.printed_page(p),
                    "systems": grp,
                    "label": f"{u} Sys {grp[0]}-{grp[-1]}",
                })
        return out

    if not PAGES:
        raise RuntimeError("Either `pages`, `units`, or `slices` must be provided in args")

    out = []
    for p in PAGES:
        pkt_path = STAGE3_DIR / f"stage3_audit_packet_{p:0{EDITION_CONFIG.source.page_digits}d}.md"
        if not pkt_path.is_file():
            raise FileNotFoundError(f"Missing Stage 3 audit packet: {pkt_path}")
        sys_nums = parse_system_numbers(pkt_path.read_text(encoding="utf-8"))
        if not sys_nums:
            raise RuntimeError(f"No systems found in {pkt_path}")
        if max_per_slice > 0:
            groups = [sys_nums[i:i + max_per_slice] for i in range(0, len(sys_nums), max_per_slice)]
        elif len(sys_nums) <= 4:
            groups = [sys_nums]
        else:
            mid = math.ceil(len(sys_nums) / 2)
            groups = [sys_nums[:mid], sys_nums[mid:]]
        printed = EDITION_CONFIG.printed_page(p)
        for grp in groups:
            out.append({
                "page": p,
                "printed_page": printed,
                "systems": grp,
                "label": f"p.{printed} Sys {grp[0]}-{grp[-1]}",
            })
    return out


SLICES = build_slices()
ACTIVE_SCHEMA = BLIND_AUDIT_SCHEMA if MODE == "blind" else AUDIT_SCHEMA
PROTOCOL = BLIND_AUDITOR_PROTOCOL if MODE == "blind" else AUDITOR_PROTOCOL
SYSTEM_INSTRUCTIONS = PROTOCOL.format(
    work_context=WORK_CONTEXT, composer=EDITION_CONFIG.edition.composer,
    edition_title=EDITION_CONFIG.edition.title, source_label=EDITION_CONFIG.edition.source_label,
) + "\n" + EDITION_CONFIG.vocal_reading_guidance()

phase(f"Stage 3 Parallel Visual Audit ({MODE}, {len(SLICES)} slice(s))")
log("Slices: " + ", ".join(sl["label"] for sl in SLICES))


def packet_for(sl: dict) -> Path:
    unit = sl.get("unit")
    page = int(sl["page"])
    if unit:
        unit_path = STAGE3_DIR / f"stage3_audit_packet_{unit}.md"
        if unit_path.is_file():
            return unit_path
        parsed_page = page or EDITION_CONFIG.parse_page_number(unit) or 0
        if parsed_page and unit == EDITION_CONFIG.page_stem(parsed_page):
            page_path = STAGE3_DIR / f"stage3_audit_packet_{parsed_page:0{EDITION_CONFIG.source.page_digits}d}.md"
            if page_path.is_file():
                return page_path
        return unit_path
    return STAGE3_DIR / f"stage3_audit_packet_{page:0{EDITION_CONFIG.source.page_digits}d}.md"


def audit_prompt(sl: dict) -> str:
    page = sl["page"]
    unit = sl.get("unit")
    stem = unit or EDITION_CONFIG.page_stem(page)
    packet_path = packet_for(sl)
    slice_md = extract_systems_from_packet(packet_path.read_text(encoding="utf-8"), sl["systems"])
    return _format_slice_prompt(sl, slice_md)


def _format_slice_prompt(
    sl: dict,
    slice_md: str,
    *,
    sub_systems: list[int] | None = None,
    sub_measure_ns: list[str] | None = None,
) -> str:
    page = sl["page"]
    unit = sl.get("unit")
    stem = unit or EDITION_CONFIG.page_stem(page)
    systems = sub_systems or sl["systems"]
    if MODE == "blind":
        scope_note = ""
        if sub_measure_ns:
            scope_note = (
                f" Transcribe ONLY the {len(sub_measure_ns)} measure(s) listed below "
                f"(m.{sub_measure_ns[0]}–m.{sub_measure_ns[-1]}), setting `bars_checked` to "
                f"{len(sub_measure_ns)} and `systems_audited` to {systems}.\n\n"
            )
        task = (
            f"Perform a thorough BLIND Stage 3a visual transcription of {stem} "
            f"(printed p. {sl['printed_page']}, Systems {systems[0]}–{systems[-1]}).\n\n"
            f"Inspect EVERY BSB facsimile system PNG and EVERY zoomed measure BSB PNG listed below via `read_file`, "
            f"transcribe every bar independently in Voice DSL, and return strict JSON via `finish`.\n\n"
            f"{scope_note}"
        )
    else:
        task = (
            f"Perform a thorough adversarial Stage 3 visual audit of {stem} "
            f"(printed p. {sl['printed_page']}, Systems {systems[0]}–{systems[-1]}).\n\n"
            f"Inspect EVERY system PNG pair and EVERY zoomed measure BSB PNG listed below via `read_file`, "
            f"compare against the Stage-2 Verovio renders and DSL, and return strict JSON via `finish`.\n\n"
        )
    return f"{SYSTEM_INSTRUCTIONS}\n\n{task}{slice_md}"


receipt_path = STAGE3_DIR / "stage3a_audit_receipt.json"
CHECKPOINT_DIR = STAGE3_DIR / str(args.get("checkpoint_dir") or "checkpoints/stage3a")
packet_paths = sorted({packet_for(sl) for sl in SLICES})
if MODE == "blind":
    for path in packet_paths:
        validate_blind_audit_packet(path.read_text(encoding="utf-8"))
packet_hashes = {path: sha256_file(path) for path in packet_paths}
prompts = [audit_prompt(sl) for sl in SLICES]
workflow_t0 = time.monotonic()

SLICE_KEYS = []
for sl in SLICES:
    stem = sl.get("unit") or EDITION_CONFIG.page_stem(int(sl["page"]))
    SLICE_KEYS.append(slice_checkpoint_key(stem, sl["systems"]))
assert_unique_checkpoint_keys(SLICE_KEYS)

REQUIRED_RESULT_KEYS = set(ACTIVE_SCHEMA["required"])
_MEASURE_ID_RE = re.compile(r"^### m\.[^\n]*\(`([^`]+)`", re.M)


def slice_stem(sl: dict) -> str:
    return sl.get("unit") or EDITION_CONFIG.page_stem(int(sl["page"]))


def slice_markdown(sl: dict) -> str:
    return extract_systems_from_packet(packet_for(sl).read_text(encoding="utf-8"), sl["systems"])


def slice_image_paths(sl: dict) -> list[str]:
    image_map = extract_packet_image_map(slice_markdown(sl))
    paths = []
    for values in image_map.values():
        paths.extend(values)
    if not paths:
        paths = extract_markdown_png_paths(slice_markdown(sl))
    return paths


def image_hashes_for(paths: list[str]) -> dict:
    out = {}
    for raw in paths:
        path = Path(raw)
        if not path.is_absolute():
            path = (ROOT / raw)
        norm = normalize_repo_path(path, ROOT)
        if path.is_file():
            out[norm] = sha256_file(path)
        else:
            out[norm] = {"missing": norm}
    return out


def expected_slice_measure_ids(sl: dict) -> list[str]:
    return _MEASURE_ID_RE.findall(slice_markdown(sl))


def validate_stage3a_result(
    result: dict,
    sl: dict,
    *,
    expected_systems: list[int] | None = None,
    expected_measure_ids: list[str] | None = None,
) -> None:
    if not isinstance(result, dict):
        raise RuntimeError("Stage 3a child result is not an object")
    expected_stem = slice_stem(sl)
    if result.get("bsb_stem") != expected_stem:
        raise RuntimeError(f"Stage 3a result bsb_stem {result.get('bsb_stem')!r} != {expected_stem!r}")
    want_systems = expected_systems if expected_systems is not None else sl["systems"]
    if sorted(int(s) for s in (result.get("systems_audited") or [])) != sorted(int(s) for s in want_systems):
        raise RuntimeError("Stage 3a result systems_audited does not match the slice")
    if MODE == "blind":
        expected = expected_measure_ids if expected_measure_ids is not None else expected_slice_measure_ids(sl)
        measures = result.get("measures")
        if not isinstance(measures, list) or not all(isinstance(m, dict) for m in measures):
            raise RuntimeError("Stage 3a blind result measures must be an array of objects")
        got = [m.get("measure_id") for m in measures]
        if got != expected or len(set(got)) != len(got):
            raise RuntimeError(f"Stage 3a blind result measure_ids must match the slice in order: {expected} != {got}")
        if int(result["bars_checked"]) != len(expected):
            raise RuntimeError("Stage 3a blind result bars_checked does not match the slice")
        if int(result["page"]) != int(sl["printed_page"]):
            raise RuntimeError("Stage 3a blind result page does not match the printed page")


async def invoke_child(handle, prompt: str):
    if inspect.isawaitable(handle):
        return await handle
    if callable(handle):
        inner = handle(prompt)
        if inspect.isawaitable(inner):
            return await inner
        return inner
    raise TypeError("child agent handle is neither awaitable nor callable")


fingerprints = []
slice_image_hash_maps = []
for i, sl in enumerate(SLICES):
    packet_path = packet_for(sl)
    hashes = image_hashes_for(slice_image_paths(sl))
    slice_image_hash_maps.append(hashes)
    fp = {
        "mode": MODE,
        "model": MODEL,
        "model_revision": MODEL_REVISION,
        "max_bars_per_slice": MAX_BARS_PER_SLICE,
        "min_split_bars": MIN_SPLIT_BARS,
        "max_call_tokens": MAX_CALL_TOKENS,
        "auto_split_on_timeout": AUTO_SPLIT_ON_TIMEOUT,
        "work_context": WORK_CONTEXT,
        "slice": {
            "page": sl["page"],
            "unit": sl.get("unit"),
            "printed_page": sl["printed_page"],
            "systems": sl["systems"],
            "label": sl["label"],
        },
        "prompt_sha256": sha256_text(prompts[i]),
        "schema_sha256": sha256_json(ACTIVE_SCHEMA),
        "packet_path": normalize_repo_path(packet_path, ROOT),
        "packet_sha256": packet_hashes[packet_path],
        "image_hashes": hashes,
    }
    fingerprints.append(fp)

results_by_index: dict[int, dict] = {}
telemetry_by_index: dict[int, dict] = {}
pending_indices: list[int] = []
slices_resumed = 0
if RESUME:
    for i, key in enumerate(SLICE_KEYS):
        ckpt, reason = load_valid_stage_checkpoint(
            checkpoint_path_for(CHECKPOINT_DIR, key),
            stage="stage3a",
            key=key,
            expected_fingerprint=fingerprints[i],
            required_result_keys=REQUIRED_RESULT_KEYS,
        )
        if ckpt is not None:
            try:
                validate_stage3a_result(ckpt["result"], SLICES[i])
            except Exception as exc:
                log(f"Invalidated checkpoint {SLICE_KEYS[i]}: {exc}")
                pending_indices.append(i)
                continue
            results_by_index[i] = ckpt["result"]
            original = ckpt["telemetry"]
            telemetry_by_index[i] = build_child_call_record(
                stage="stage3a",
                unit_id=SLICE_KEYS[i],
                scope_id=SLICE_KEYS[i],
                round_label="slice",
                role=original.get("role") or f"Stage 3 Auditor ({SLICES[i]['label']})",
                model=original.get("model") or MODEL,
                model_revision=original.get("model_revision"),
                conversation_id=original.get("conversation_id"),
                parent_conversation_id=original.get("parent_conversation_id") or PARENT_CONVERSATION_ID,
                parent_step_index=original.get("parent_step_index") if original.get("parent_step_index") is not None else PARENT_STEP_INDEX,
                tokens={"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0, "total_tokens": 0, "tokens_recorded": False},
                image_count=0,
                image_breakdown={},
                wall_seconds=0.0,
                started_utc=original.get("started_utc"),
                finished_utc=original.get("finished_utc"),
                status="resumed",
                resumed_from_checkpoint=True,
                original_telemetry=original,
            )
            slices_resumed += 1
            log(f"Resumed slice {SLICE_KEYS[i]} from checkpoint")
        else:
            if reason and reason != "checkpoint file missing":
                log(f"Invalidated checkpoint {SLICE_KEYS[i]}: {reason}")
            pending_indices.append(i)
else:
    pending_indices = list(range(len(SLICES)))
    log("resume=False; re-running every slice")

slices_executed = 0


def _delta_tokens(after, before) -> dict:
    if after is None:
        return {"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0, "total_tokens": 0, "tokens_recorded": False}
    if before is None:
        return after
    return {
        "input_tokens": max(0, int(after.get("input_tokens") or 0) - int(before.get("input_tokens") or 0)),
        "cache_read_tokens": max(0, int(after.get("cache_read_tokens") or 0) - int(before.get("cache_read_tokens") or 0)),
        "output_tokens": max(0, int(after.get("output_tokens") or 0) - int(before.get("output_tokens") or 0)),
        "total_tokens": max(0, int(after.get("total_tokens") or 0) - int(before.get("total_tokens") or 0)),
        "tokens_recorded": bool(after.get("tokens_recorded")),
    }


open_items = []
partial_telemetry = {i: [] for i in pending_indices}
failed_attempts = []


def write_attempts():
    atomic_write_json(STAGE3_DIR / "stage3a_attempts.json", {
        "schema_version": 1,
        "stage": "stage3a",
        "failures": failed_attempts,
        "open_items": open_items,
        "calls": [rec for records in partial_telemetry.values() for rec in records],
    })


async def audit_slice(index: int) -> dict | None:
    sl = SLICES[index]
    full_md = slice_markdown(sl)
    full_ids = expected_slice_measure_ids(sl)
    stem = slice_stem(sl)
    slice_role = f"Stage 3 Auditor ({sl['label']})"
    records = partial_telemetry[index]

    async def run_chunks(chunks, expected_ids, expected_systems, depth):
        async def run_chunk(chunk):
            try:
                return await run_subslice(
                    chunk["markdown"], f"p.{sl['printed_page']} {chunk['part_label']}",
                    chunk["measure_ids"], chunk["systems"], chunk["measure_ns"], depth,
                )
            except BudgetExceeded:
                raise
            except Exception as exc:
                # Let siblings finish and persist before propagating a failed leaf.
                return exc

        outputs = await parallel(chunks, run_chunk)
        for output in outputs:
            if isinstance(output, Exception):
                raise output
        if any(output is None for output in outputs):
            return None
        return merge_blind_slice_results(
            outputs, expected_measure_ids=expected_ids, expected_systems=expected_systems,
            expected_stem=stem, expected_page=int(sl["printed_page"]),
        )

    async def run_subslice(sub_md, label, expected_ids, expected_systems, measure_ns=None, depth=0):
        prompt = prompts[index] if measure_ns is None else _format_slice_prompt(
            sl, sub_md, sub_systems=expected_systems, sub_measure_ns=measure_ns,
        )
        role = f"Stage 3 Auditor ({label})"
        fingerprint = {
            "parent": fingerprints[index], "measure_ids": expected_ids, "systems": expected_systems,
            "prompt_sha256": sha256_text(prompt), "depth": depth,
        }
        key = sha256_json(fingerprint)
        path = CHECKPOINT_DIR / "subslices" / f"{key}.json"
        chunks = (
            split_blind_slice_markdown(sub_md, max_bars=0)
            if MODE == "blind" and AUTO_SPLIT_ON_TIMEOUT and len(expected_ids) > MIN_SPLIT_BARS and depth < 3
            else []
        )

        def validate(result):
            if not isinstance(result, dict) or not REQUIRED_RESULT_KEYS <= result.keys():
                raise RuntimeError("Stage 3a result omitted required fields")
            validate_stage3a_result(result, sl, expected_systems=expected_systems, expected_measure_ids=expected_ids)

        if RESUME:
            cached, _ = load_valid_stage_checkpoint(
                path, stage="stage3a", key=key, expected_fingerprint=fingerprint, required_result_keys=set(),
            )
            if cached is not None:
                if cached["result"] == {"split": True} and len(chunks) > 1:
                    return await run_chunks(chunks, expected_ids, expected_systems, depth + 1)
                try:
                    validate(cached["result"])
                except (RuntimeError, ValueError, TypeError, KeyError) as exc:
                    log(f"Invalidated sub-slice {label}: {exc}")
                else:
                    records.append(resumed_call_wrapper(
                        cached["telemetry"], parent_conversation_id=PARENT_CONVERSATION_ID,
                        parent_step_index=PARENT_STEP_INDEX,
                    ))
                    return cached["result"]

        images = count_prompt_images(extract_packet_image_map(sub_md))
        retries = TERMINAL_TIMEOUT_RETRIES if len(chunks) < 2 else 0
        for attempt in range(retries + 1):
            started = utc_now()
            t0 = time.monotonic()
            handle = before = error = None

            async def invoke():
                nonlocal handle, before
                handle = agent(prompt, schema=ACTIVE_SCHEMA, role=role, model=MODEL)
                before = read_agent_tokens(handle, tokens_used_fn=TOKENS_USED_FN)
                return await invoke_child(handle, prompt)

            try:
                result = await run_with_agent_timeout(
                    invoke, timeout_seconds=AGENT_TIMEOUT_SECONDS, with_budget_fn=WITH_BUDGET_FN,
                    budget_exceeded_cls=BudgetExceeded, max_call_tokens=MAX_CALL_TOKENS,
                )
                validate(result)
            except (Exception, BudgetExceeded) as exc:
                error = exc
            after = read_agent_tokens(handle, tokens_used_fn=TOKENS_USED_FN)
            record = build_child_call_record(
                stage="stage3a", unit_id=SLICE_KEYS[index], scope_id=f"{SLICE_KEYS[index]}:{label}",
                round_label="slice", role=role, model=MODEL, model_revision=MODEL_REVISION,
                parent_conversation_id=PARENT_CONVERSATION_ID, parent_step_index=PARENT_STEP_INDEX,
                tokens=_delta_tokens(after, before), image_count=images["image_count"],
                image_breakdown=images["image_breakdown"], wall_seconds=time.monotonic() - t0,
                started_utc=started, finished_utc=utc_now(), agent_handle=handle,
                status="error" if error is not None else "ok",
            )
            if error is not None:
                record.update(error_class=type(error).__name__, error_message=str(error))
            records.append(record)
            if error is None:
                write_stage_checkpoint(path, stage="stage3a", key=key, fingerprint=fingerprint,
                                       result=result, telemetry=record)
                return result
            if not isinstance(error, AgentTimeoutError):
                raise error
            if len(chunks) > 1:
                log(f"Stage 3a timeout on {label}. Splitting {len(expected_ids)} bars into {len(chunks)} parts")
                write_stage_checkpoint(path, stage="stage3a", key=key, fingerprint=fingerprint,
                                       result={"split": True}, telemetry=record)
                return await run_chunks(chunks, expected_ids, expected_systems, depth + 1)
            if attempt < retries:
                log(f"Stage 3a timeout on {label}. Retrying the terminal slice")
                continue
            if not ESCALATE_TERMINAL_TIMEOUT:
                raise error
            open_items.append({
                "key": SLICE_KEYS[index], "unit": stem, "page": sl["printed_page"], "label": label,
                "measure_ids": expected_ids, "systems": expected_systems, "attempts": attempt + 1,
                "reason": str(error),
            })
            return None

    try:
        chunks = (
            split_blind_slice_markdown(full_md, max_bars=MAX_BARS_PER_SLICE)
            if MODE == "blind" and MAX_BARS_PER_SLICE > 0 and len(full_ids) > MAX_BARS_PER_SLICE
            else []
        )
        if len(chunks) > 1:
            result = await run_chunks(chunks, full_ids, sl["systems"], 0)
        else:
            result = await run_subslice(full_md, sl["label"], full_ids, sl["systems"])
        if result is None:
            return None

        validate_stage3a_result(result, sl)
        if MODE == "blind":
            # Other top-level slices of the same packet may cover the actual page edges.
            packet_ids = _MEASURE_ID_RE.findall(packet_for(sl).read_text(encoding="utf-8"))
            if packet_ids and full_ids:
                edge = dict(result["page_edge_ties"])
                if full_ids[0] != packet_ids[0]:
                    edge["m1_incoming"] = []
                if full_ids[-1] != packet_ids[-1]:
                    edge["last_bar_outgoing"] = []
                result = {**result, "page_edge_ties": edge}
        record = merge_child_telemetry_records(
            records, stage="stage3a", unit_id=SLICE_KEYS[index], scope_id=SLICE_KEYS[index],
            round_label="slice", role=slice_role, model=MODEL, model_revision=MODEL_REVISION,
            parent_conversation_id=PARENT_CONVERSATION_ID, parent_step_index=PARENT_STEP_INDEX, status="ok",
        )
        write_stage_checkpoint(
            checkpoint_path_for(CHECKPOINT_DIR, SLICE_KEYS[index]), stage="stage3a", key=SLICE_KEYS[index],
            fingerprint=fingerprints[index], result=result, telemetry=record,
        )
        telemetry_by_index[index] = record
        return result
    except BudgetExceeded:
        raise
    except Exception as exc:
        return {"_wave_error": str(exc), "_exc": exc}



def finish_audit():
    results = [results_by_index[i] for i in range(len(SLICES))]

    out_path = STAGE3_DIR / OUT_FILENAME
    atomic_write_json(out_path, results)
    if any(sha256_file(path) != digest for path, digest in packet_hashes.items()):
        raise RuntimeError("Stage 3a audit packets changed during review")
    for i, sl in enumerate(SLICES):
        live_hashes = image_hashes_for(slice_image_paths(sl))
        if live_hashes != slice_image_hash_maps[i]:
            raise RuntimeError(f"Stage 3a image hashes changed during review for {SLICE_KEYS[i]}")

    artifacts = {path.stem: path for path in packet_paths}
    findings_path = None
    local_phases = []
    if MODE == "blind":
        artifacts = {"readings": out_path, **artifacts}
        if STAGE2_DIR is not None:
            from compare_readings import compare_readings_files
            findings_path = STAGE3_DIR / "stage3_comparison_findings.json"
            cmp_t0 = time.monotonic()
            compare_readings_files(
                stage2_dir=STAGE2_DIR,
                stage3_dir=STAGE3_DIR,
                readings_path=out_path,
                out_path=findings_path,
            )
            local_phases.append({"name": "compare_readings_files", "wall_seconds": time.monotonic() - cmp_t0})
            artifacts["findings"] = findings_path
    else:
        artifacts = {"findings": out_path, **artifacts}

    telemetry_doc = aggregate_telemetry_records(
        [telemetry_by_index[i] for i in range(len(SLICES))],
        local_phases=local_phases,
        workflow_wall_seconds=time.monotonic() - workflow_t0,
        stage="stage3a",
        metadata={"mode": MODE, "model": MODEL, "model_revision": MODEL_REVISION},
    )
    telemetry_path = STAGE3_DIR / TELEMETRY_FILENAME
    atomic_write_json(telemetry_path, telemetry_doc)
    artifacts["telemetry"] = telemetry_path

    if any(sha256_file(path) != digest for path, digest in packet_hashes.items()):
        raise RuntimeError("Stage 3a audit packets changed during review")
    for i, sl in enumerate(SLICES):
        live_hashes = image_hashes_for(slice_image_paths(sl))
        if live_hashes != slice_image_hash_maps[i]:
            raise RuntimeError(f"Stage 3a image hashes changed during review for {SLICE_KEYS[i]}")

    receipt = build_stage3a_receipt(
        root=ROOT,
        artifacts=artifacts,
        context={
            "mode": MODE,
            "model": MODEL,
            "schema_sha256": sha256_json(ACTIVE_SCHEMA),
            "prompt_sha256": sha256_json([sha256_text(prompt) for prompt in prompts]),
        },
    )
    for path, digest in packet_hashes.items():
        art = (receipt.get("artifacts") or {}).get(path.stem) or {}
        if art.get("sha256") != digest:
            raise RuntimeError(f"Stage 3a receipt packet hash mismatch for {path.name}")
    write_receipt(receipt_path, receipt)

    total_bars = 0
    summary_rows = []
    if MODE == "blind":
        total_measures = 0
        for r in results:
            total_bars += int(r["bars_checked"])
            total_measures += len(r.get("measures") or [])
            summary_rows.append({
                "bsb_stem": r["bsb_stem"],
                "printed_page": r["page"],
                "systems": r["systems_audited"],
                "bars": r["bars_checked"],
                "measures": len(r.get("measures") or []),
                "page_edge_ties": r["page_edge_ties"],
            })
            log(
                f"{r['bsb_stem']} (p.{r['page']}) Sys {r['systems_audited']}: "
                f"{r['bars_checked']} bars, {len(r.get('measures') or [])} readings, "
                f"edge_ties={r['page_edge_ties']}"
            )
        print(json.dumps({
            "out_path": str(out_path),
            "mode": MODE,
            "slices_completed": len(results),
            "total_bars_checked": total_bars,
            "total_measures_read": total_measures,
            "comparison_findings": str(findings_path) if findings_path else None,
            "slices_resumed": slices_resumed,
            "slices_executed": slices_executed,
            "telemetry_json": str(telemetry_path),
            "telemetry": compact_telemetry_summary(telemetry_doc),
            "slices": summary_rows,
        }, indent=2))
    else:
        total_findings = 0
        by_sev = {"critical": 0, "major": 0, "minor": 0}
        for r in results:
            f_list = r["findings"]
            total_bars += int(r["bars_checked"])
            total_findings += len(f_list)
            counts = {"critical": 0, "major": 0, "minor": 0}
            for f in f_list:
                sev = f["severity"]
                counts[sev] = counts.get(sev, 0) + 1
                by_sev[sev] = by_sev.get(sev, 0) + 1
            summary_rows.append({
                "bsb_stem": r["bsb_stem"],
                "printed_page": r["page"],
                "systems": r["systems_audited"],
                "bars": r["bars_checked"],
                "findings": len(f_list),
                "by_severity": counts,
                "page_edge_ties": r["page_edge_ties"],
            })
            log(
                f"{r['bsb_stem']} (p.{r['page']}) Sys {r['systems_audited']}: "
                f"{r['bars_checked']} bars, {len(f_list)} findings ({counts}), "
                f"edge_ties={r['page_edge_ties']}"
            )
        print(json.dumps({
            "out_path": str(out_path),
            "mode": MODE,
            "slices_completed": len(results),
            "total_bars_checked": total_bars,
            "total_findings": total_findings,
            "by_severity": by_sev,
            "slices_resumed": slices_resumed,
            "slices_executed": slices_executed,
            "telemetry_json": str(telemetry_path),
            "telemetry": compact_telemetry_summary(telemetry_doc),
            "slices": summary_rows,
        }, indent=2))

wave_size = len(pending_indices) if MAX_PARALLEL_SLICES <= 0 else max(1, MAX_PARALLEL_SLICES)
waves = [pending_indices[i:i + wave_size] for i in range(0, len(pending_indices), wave_size)] if pending_indices else []
open_items_path = STAGE3_DIR / "stage3a_open_items.json"
CHECKPOINT_DIR.mkdir(parents=True, exist_ok=True)
receipt_path.unlink(missing_ok=True)
for wave in waves:
    try:
        wave_results = await parallel(wave, audit_slice)
    except BaseException:
        write_attempts()
        raise
    first_wave_error = None
    for index, result in zip(wave, wave_results):
        if result is None:
            continue
        if "_wave_error" in result:
            failed_attempts.append({
                "index": index, "key": SLICE_KEYS[index], "error": result["_wave_error"],
                "telemetry": partial_telemetry[index],
            })
            if first_wave_error is None:
                first_wave_error = result["_exc"]
        else:
            results_by_index[index] = result
            slices_executed += 1
    if first_wave_error is not None:
        write_attempts()
        if open_items:
            atomic_write_json(open_items_path, open_items)
        raise first_wave_error

if open_items:
    open_items.sort(key=lambda item: (item["key"], item["measure_ids"]))
    atomic_write_json(open_items_path, open_items)
    write_attempts()
    print(json.dumps({
        "mode": MODE, "slices_completed": len(results_by_index), "slices_executed": slices_executed,
        "slices_resumed": slices_resumed, "open_items": open_items, "open_items_json": str(open_items_path),
    }, indent=2))
else:
    open_items_path.unlink(missing_ok=True)
    finish_audit()
