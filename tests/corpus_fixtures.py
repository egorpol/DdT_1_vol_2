"""Portable score and manifest inputs for tests that need assembled works."""
import json
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/publication_profile.mei"
CORPUS = ROOT / "02_hassler_werke_erster_band_cantiones_sacrae_bsb00023111"
FINAL = "02_hassler_cantiones_sacrae_final"
KEY = "no01_beati_omnes"
STEM = "bsb00023111_00027"
CANVAS = "https://api.digitale-sammlungen.de/iiif/presentation/v2/bsb00023111/canvas/"
MEI = "{http://www.music-encoding.org/ns/mei}"
ID = "{http://www.w3.org/XML/1998/namespace}id"


def work_entry():
    return {
        "key": KEY, "id": KEY, "file": f"{FINAL}/{KEY}_corr.mei",
        "catalogue": "DdT II No. 1", "title": "Beati omnes", "label": "No. 1 · Beati omnes",
        "printed_page_range": {"from": "7", "to": "8"},
        "primary_canvas_prefix": CANVAS,
        "staff_roles": {"1": "cantus", "2": "altus", "3": "tenor", "4": "bassus"},
        "editorial_status": "needs-review", "review": None,
    }


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def score_repo(repo, *, include_site=False):
    """Populate a miniature Band 2 checkout without linking to a published corpus."""
    repo.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ROOT / "edition.toml", repo / "edition.toml")
    work = work_entry()
    dest = repo / work["file"]
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(FIXTURE, dest)
    for name in ("works", "editorial-works"):
        manifest = json.loads((ROOT / "validation" / f"{name}.json").read_bytes())
        write_json(repo / f"validation/{name}.json", {**manifest, "works": [work], "scope": "1 numbered motet"})
    write_json(repo / "validation/site-works.json", {"format_version": 1, "works": [{
        "key": KEY, "id": KEY, "label": work["label"], "title": work["title"], "catalogue": work["catalogue"],
        "pages": work["printed_page_range"], "readme_note": "Fixture note", "part_key": "motets",
    }]})
    if include_site:
        shutil.copytree(ROOT / "site", repo / "site", dirs_exist_ok=True)
    return work


def stage0_pages(out, pages=(27,), **options):
    from stage0_prepass import run_stage0_on_pages

    return run_stage0_on_pages(
        list(pages), out_dir=out, root=ROOT,
        **{"render_crops": False, "run_gate": False, **options},
    )["pages"]


def draw_scan(path, mei=FIXTURE, *, surface_index=0):
    """Draw synthetic five-line staves within the fixture's measure zones."""
    from PIL import Image, ImageDraw

    root = ET.parse(mei).getroot()
    surface = root.findall(f".//{MEI}surface")[surface_index]
    graphic = surface.find(f"{MEI}graphic")
    image = Image.new("RGB", (int(graphic.get("width")), int(graphic.get("height"))), "white")
    draw = ImageDraw.Draw(image)
    zones = surface.findall(f"{MEI}zone")
    left = min(int(zone.get("ulx")) for zone in zones)
    right = max(int(zone.get("lrx")) for zone in zones)
    top = min(int(zone.get("uly")) for zone in zones)
    for staff in range(4):
        for line in range(5):
            y = top + 8 + staff * 88 + line * 16
            draw.line((left, y, right, y), fill="black", width=2)
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path)
    return path


def local_or_synthetic_scan(tmp_path, page):
    """Use the linked scan when installed and draw matching zone geometry in CI."""
    from PIL import Image, ImageDraw
    from stage0_prepass import cluster_zones_into_systems, load_annotation_zones
    from edition_pipeline.edition_config import load_edition_config

    config = load_edition_config(ROOT)
    stem = config.page_stem(page)
    if (CORPUS / "img" / f"{stem}.jpg").is_file():
        return CORPUS
    corpus = tmp_path / "raw"
    (corpus / "img").mkdir(parents=True, exist_ok=True)
    name = f"{stem}_facs_zones.mei"
    path = corpus / name
    shutil.copyfile(CORPUS / name, path)
    root = ET.parse(path).getroot()
    graphic = root.find(f".//{MEI}graphic")
    image = Image.new("RGB", (int(graphic.get("width")), int(graphic.get("height"))), "white")
    draw = ImageDraw.Draw(image)
    zones, _ = load_annotation_zones(path, stem, zone_overrides={})
    systems, _ = cluster_zones_into_systems(zones, stage0=config.stage0)
    for system in systems:
        x0 = min(zone["ulx"] for zone in system)
        x1 = max(zone["lrx"] for zone in system)
        y0 = min(zone["uly"] for zone in system)
        height = max(zone["lry"] for zone in system) - y0
        for staff in range(4):
            for line in range(5):
                y = y0 + height * (staff + 0.5) / 4 + (line - 2) * 18
                draw.line((x0, round(y), x1, round(y)), fill="black", width=3)
    image.save(corpus / "img" / f"{stem}.jpg")
    return corpus
