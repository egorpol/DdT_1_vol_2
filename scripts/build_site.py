#!/usr/bin/env python3
"""Assemble the static web viewer for GitHub Pages.

Copies site/ (viewer and MIDI player) and the assembled MEI files
listed in validation/editorial-works.json into OUT, and writes OUT/works.json.
Facsimile pages stay on the BSB IIIF server. OUT is emptied first.

Standard library only.

Usage: python scripts/build_site.py [OUT]    (default: _site)
Preview: python -m http.server -d _site, then open http://localhost:8000/
"""
from __future__ import annotations

import json
import re
import shutil
import sys
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

ROOT = Path(__file__).resolve().parent.parent
MEI = "{http://www.music-encoding.org/ns/mei}"
SITE_FILES = [
    "index.html",
    "viewer.css",
    "viewer.js",
    "player.js",
    "sound-choice.js",
    "tempo-map.js",
]
PINNED_GM_PROGRAMS = {0, 6, 19, 52, 53}
try:
    from edition_pipeline.edition_config import EditionConfig, edition_root_for, load_edition_config
    from edition_pipeline.site_catalog import expand_site_parts, load_site_works, staff_role_label
except ModuleNotFoundError as exc:
    if exc.name != "edition_pipeline":
        raise
    # An exported copy of this script can build a site without the pipeline package.
    load_site_works = None

_CONFIG = load_edition_config(ROOT) if load_site_works is not None else None
WORK_LIST = _CONFIG.paths.editorial_works if _CONFIG else "validation/editorial-works.json"
SITE_CATALOG = _CONFIG.paths.site_works if _CONFIG else "validation/site-works.json"


def extract_work_parts(mei_path: Path, staff_roles: dict[str, str] | None = None, *, edition_config: EditionConfig | None = None) -> list[dict]:
    """Derive viewer MIDI parts directly from opening <scoreDef> <instrDef> elements.

    Guarantees works.json channel/program declarations match Verovio's renderToMIDI()
    so site/player.js never rejects a work with 'MIDI program differs on channel N'.
    """
    root = ET.parse(mei_path).getroot()
    opening = root.find(f".//{MEI}music//{MEI}scoreDef")
    roles = staff_roles or _edition_defaults(edition_root_for(mei_path) if load_site_works else ROOT, edition_config)[1]
    if opening is None:
        return _default_parts(roles)
    parents = {child: parent for parent in opening.iter() for child in parent}

    parts_by_channel: dict[int, dict] = {}
    for sdef in opening.iter(f"{MEI}staffDef"):
        sn = sdef.get("n") or ""
        instr = sdef.find(f"{MEI}instrDef")
        if instr is None:
            parent = parents.get(sdef)
            if parent is not None:
                instr = parent.find(f"{MEI}instrDef")
        channel = int(instr.get("midi.channel", "0")) if instr is not None else 0
        program = int(instr.get("midi.instrnum", "0")) if instr is not None else 0
        if program not in PINNED_GM_PROGRAMS:
            raise SystemExit(
                f"{mei_path.name}, staff {sn}: midi.instrnum={program} is not in pinned viewer samples {sorted(PINNED_GM_PROGRAMS)}"
            )
        role = roles.get(sn, f"staff_{sn}")
        label_el = sdef.find(f"{MEI}label")
        label_text = " ".join("".join(label_el.itertext()).split()).removesuffix(".") if label_el is not None else ""
        if channel not in parts_by_channel:
            parts_by_channel[channel] = {
                "role": role,
                "label": label_text or (_role_label(role, f"Staff {sn}")),
                "channel": channel,
                "program": program,
            }
        else:
            if parts_by_channel[channel]["program"] != program:
                raise SystemExit(
                    f"{mei_path.name}, staff {sn}: conflicting midi.instrnum={program} on channel {channel}"
                )
            # Multiple staves share one MIDI channel (e.g., default channel 0 without per-staff <instrDef>).
            parts_by_channel[channel]["label"] = ("Choir" if program in {52, 53} else "Organ / Keyboard")
    return [parts_by_channel[ch] for ch in sorted(parts_by_channel)] or _default_parts(roles)

def _unique_json_pairs(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key {key!r}")
        obj[key] = value
    return obj


def _edition_defaults(root, edition_config=None):
    if load_site_works is not None:
        cfg = edition_config or load_edition_config(root)
        return cfg.edition.composer, cfg.defaults.staff_roles
    path = root / "edition.toml"
    config = tomllib.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    return (
        config.get("edition", {}).get("composer", "Samuel Scheidt"),
        config.get("defaults", {}).get("staff_roles", {"1": "organ_upper", "2": "organ_lower"}),
    )


def _role_label(role, fallback):
    if load_site_works is not None:
        return staff_role_label(role, fallback)
    return {
        "organ_upper": "Upper staff (R.H.)", "organ_lower": "Lower staff (L.H.)",
        "keyboard_upper": "Upper staff (R.H.)", "keyboard_lower": "Lower staff (L.H.)",
        "organ_pedal": "Pedal",
    }.get(role, fallback)


def _default_parts(roles, parts=None, *, root=ROOT, edition_config=None):
    if load_site_works is not None:
        cfg = edition_config or load_edition_config(root)
        return expand_site_parts(roles, parts, edition_config=cfg)
    if parts:
        return [dict(part) for part in parts]
    _, default_roles = _edition_defaults(root, edition_config=edition_config)
    vocal_pat = r"(?:chor\d+_)?(cantus|mezzosopran|altus|tenor|bariton|bassus|quintus|sextus|septimus|octavus)(?:_\d+)?"
    edition_is_vocal = any(re.fullmatch(vocal_pat, r) for r in default_roles.values())
    ordered = sorted(roles, key=lambda staff: (0, int(staff)) if str(staff).isdigit() else (1, str(staff)))
    channels = [ch for ch in range(16) if ch != 9]
    if len(ordered) > len(channels):
        raise ValueError(f"{len(ordered)} staves exceed the 15 melodic MIDI channels")
    result = []
    for channel, staff in zip(channels, ordered):
        role = roles[staff]
        vocal = re.fullmatch(vocal_pat, role)
        result.append({"role": role, "label": _role_label(role, role.replace("_", " ").capitalize() if vocal else role),
                       "channel": channel, "program": 52 if (edition_is_vocal and vocal) else 19})
    return result


def _fallback_load_site_works(catalog_path: Path, root: Path) -> list[dict]:
    data = json.loads(Path(catalog_path).read_text(encoding="utf-8"), object_pairs_hook=_unique_json_pairs)
    if not isinstance(data, dict) or data.get("format_version") != 1 or not isinstance(data.get("works"), list):
        raise SystemExit(f"{catalog_path}: invalid site catalog")
    out = []
    seen_keys, seen_ids = set(), set()
    composer, roles = _edition_defaults(root)
    for raw in data["works"]:
        if not isinstance(raw, dict):
            raise SystemExit(f"{catalog_path}: work entry must be an object")
        key = str(raw.get("key") or "").strip()
        work_id = str(raw.get("id") or "").strip()
        pages = raw.get("pages")
        if not key or not work_id or not isinstance(pages, dict) or "from" not in pages or "to" not in pages:
            raise SystemExit(f"{catalog_path}: invalid work entry {key!r}")
        if key in seen_keys or work_id in seen_ids:
            raise SystemExit(f"{catalog_path}: duplicate key or id")
        seen_keys.add(key)
        seen_ids.add(work_id)
        out.append({
            "key": key,
            "id": work_id,
            "label": str(raw.get("label") or ""),
            "composer": str(raw.get("composer") or composer),
            "title": str(raw.get("title") or ""),
            "catalogue": str(raw.get("catalogue") or ""),
            "pages": {"from": str(pages["from"]), "to": str(pages["to"])},
            "parts": _default_parts(raw.get("staff_roles") or roles, raw.get("parts"), root=root),
        })
    return out


def load_works(root=ROOT, catalog_path=None) -> list[dict]:
    """Load viewer WORKS from validation/site-works.json (or an explicit catalog path)."""
    root = Path(root)
    path = Path(catalog_path) if catalog_path is not None else (root / SITE_CATALOG)
    if not path.is_file():
        return []
    if load_site_works is None:
        return _fallback_load_site_works(path, root)
    return load_site_works(path, edition_config=load_edition_config(root))


WORKS = load_works() if (ROOT / SITE_CATALOG).is_file() else []
_LOADED_WORKS = WORKS


def copy(source: Path, out: Path, target: str, *, root: Path | None = None) -> None:
    destination = out / target
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    base = Path(root) if root is not None else ROOT
    try:
        rel = source.relative_to(base)
    except ValueError:
        rel = source
    print(f"{rel} -> {target}")


def build(out: Path, *, root=None, catalog_path=None, work_list=None) -> dict:
    global WORKS, _LOADED_WORKS
    root_path = Path(root) if root is not None else ROOT
    cfg = load_edition_config(root_path) if load_site_works is not None else None
    catalog = (cfg.paths.site_works if root is not None and cfg else SITE_CATALOG) if catalog_path is None else catalog_path
    list_rel = (cfg.paths.editorial_works if root is not None and cfg else WORK_LIST) if work_list is None else work_list
    catalog_file = Path(catalog) if Path(str(catalog)).is_absolute() else (root_path / catalog)
    listed_path = Path(list_rel) if Path(str(list_rel)).is_absolute() else (root_path / list_rel)
    work_list_label = str(list_rel)

    honor_monkeypatch = WORKS is not _LOADED_WORKS and root is None and catalog_path is None
    if honor_monkeypatch:
        current_works = WORKS
    elif catalog_file.is_file():
        current_works = load_works(root=root_path, catalog_path=catalog_file)
        if root is None and catalog_path is None:
            WORKS = current_works
            _LOADED_WORKS = WORKS
    else:
        current_works = WORKS if honor_monkeypatch or WORKS is not _LOADED_WORKS else []

    listed = {
        w["key"]: w
        for w in json.loads(listed_path.read_text(encoding="utf-8"))["works"]
    }

    for name in SITE_FILES:
        copy(root_path / "site" / name, out, name, root=root_path)

    unknown = set(listed) - {w["key"] for w in current_works}
    if unknown:
        raise SystemExit(f"{work_list_label}: {', '.join(sorted(unknown))} not in build_site.WORKS")
    works = []
    for entry in current_works:
        work = {**entry, "status": "pending"}
        if entry["key"] in listed:
            item = listed[entry["key"]]
            if item["printed_page_range"] != entry["pages"]:
                raise SystemExit(
                    f"{work_list_label}: {entry['key']} pages {item['printed_page_range']}, not {entry['pages']}"
                )
            source = root_path / item["file"]
            target = f"mei/{source.name}"
            copy(source, out, target, root=root_path)
            work.update({
                "catalogue": item.get("catalogue", entry.get("catalogue")),
                "status": item["editorial_status"],
                "mei": target,
                "source": item["file"],
                "report": item["file"].removesuffix(".mei") + "_consistency_report.csv",
                "parts": extract_work_parts(source, item.get("staff_roles") or _edition_defaults(root_path, cfg)[1], edition_config=cfg),
            })
        works.append(work)

    index = {"works": works}
    (out / "works.json").write_text(json.dumps(index, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"works.json: {len(works)} works, {sum('mei' in w for w in works)} with MEI")
    return index


def main() -> int:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / "_site").resolve()
    # OUT is emptied: inside the repository only _site may be used.
    if ROOT.is_relative_to(out) or (out.is_relative_to(ROOT) and not out.is_relative_to(ROOT / "_site")):
        print(f"refusing to empty {out}", file=sys.stderr)
        return 1
    if out.exists():
        shutil.rmtree(out)
    build(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
