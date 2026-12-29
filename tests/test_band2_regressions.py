"""Band 2 input, voice layout and Pass 1 conservation."""
from __future__ import annotations

import base64
import io
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from corpus_fixtures import CORPUS, FIXTURE, ID, MEI, STEM, local_or_synthetic_scan, stage0_pages
from scripts import assemble_work_mei, build_site, musical_lint, render_3pane_review
from scripts import stage0_prepass
from ai_editorial_loop.gate import _infer_staff_roles_from_mei
from ai_editorial_loop.locale_guard import ensure_c_locale
from ai_editorial_loop.patch_ops import PatchError, apply_patch_ops
from edition_pipeline.edition_config import EditionConfig, load_edition_config


def test_embedded_zones_for_split_review_and_neutral_rulers(tmp_path):
    corpus = local_or_synthetic_scan(tmp_path, 27)
    page, = stage0_pages(tmp_path / "stage0", corpus_dir=corpus, render_crops=True)
    assert page["annotations_xml"] == page["raw_mei"]
    assert page["measure_count"] == 27 and page["zone_system_count"] == 4
    assert render_3pane_review.detect_system_offset(STEM, page["zone_systems"][2:]) == 2
    ruler = page["facs_crops"]["staff_ruler"]
    assert not ruler["neutral"] and ruler["staves_per_system"] == [4] * 4
    assert ruler["rendered_count"] == 27 and not ruler["fallback_measure_ids"]
    assert all(Path(file).is_file()
               for file in page["facs_crops"]["ruler_measure_pngs"].values())


def test_stage0_removes_omr_labels_and_pass1_preserves_underlay(tmp_path):
    source = CORPUS / f"{STEM}_facs_zones.mei"
    tree = ET.parse(source)
    raw = tmp_path / source.name
    group = tree.find(f".//{MEI}staffGrp")
    staff = group.find(f".//{MEI}staffDef")
    for parent, tag, value in ((group, "label", "Piano"), (group, "labelAbbr", "Prt1"),
                               (staff, "label", "Womens Voices"), (staff, "labelAbbr", "System 1")):
        ET.SubElement(parent, f"{MEI}{tag}").text = value
    note = tree.find(f".//{MEI}note")
    verse = ET.SubElement(note, f"{MEI}verse", {"n": "1", ID: "retained_verse"})
    ET.SubElement(verse, f"{MEI}syl", {ID: "retained_syllable", "wordpos": "i"}).text = "Be"
    tree.write(raw, encoding="utf-8")
    out = tmp_path / "stage0.mei"
    stage0_prepass.preprocess_page_mei(raw, raw, bsb_stem=STEM, page_num=27, out_mei_path=out)
    cleaned = ET.parse(out).getroot()
    assert not cleaned.findall(f".//{MEI}staffDef/{MEI}label")
    assert not cleaned.findall(f".//{MEI}staffDef/{MEI}labelAbbr")
    assert not cleaned.findall(f".//{MEI}staffGrp/{MEI}label")
    assert not cleaned.findall(f".//{MEI}staffGrp/{MEI}labelAbbr")
    lyric = cleaned.find(f".//{MEI}verse/{MEI}syl")
    assert lyric.get(ID) == "retained_syllable" and lyric.text == "Be"

    zones, _ = stage0_prepass.load_annotation_zones(raw, STEM)
    systems, _ = stage0_prepass.cluster_zones_into_systems(zones)
    measures = tree.findall(f".//{MEI}measure")
    underlay_bar = next(m for m in measures if note in m.iter())
    override = {"zone_alignments": [
        {"zone_id": zone["zone_id"], "op": "dropped", "raw_measure_n": None} if measure is underlay_bar
        else {"zone_id": zone["zone_id"], "op": "match", "raw_measure_n": measure.get("n")}
        for zone, measure in zip((zone for system in systems for zone in system), measures, strict=True)
    ], "drop_raw_measures": [underlay_bar.get("n")]}
    with pytest.raises(ValueError, match="cannot drop a measure with lyric underlay"):
        stage0_prepass.preprocess_page_mei(raw, raw, bsb_stem=STEM, page_num=27,
                                          out_mei_path=tmp_path / "unsafe.mei", alignment_override=override)
    assert not (tmp_path / "unsafe.mei").exists()

    root = ET.parse(FIXTURE).getroot()
    for parent in root.iter(f"{MEI}note"):
        for existing in list(parent.findall(f"{MEI}verse")):
            parent.remove(existing)
    note = root.find(f".//{MEI}note[@{ID}='n4']")
    note.append(verse)
    operations = [
        {"op": "set_pitch", "note_id": "n4", "pname": "f", "oct": 4},
        {"op": "replace_layer_dsl", "measure_id": "m2", "staff_n": "1", "layer_n": "1", "dsl": "e4:breve"},
        {"op": "replace_measure_dsl", "measure_id": "m2", "staff_dsl": {
            "1": ["d4:breve"], "2": ["d3:breve"], "3": ["g3:breve"], "4": ["g2:breve"],
        }},
    ]
    patched, _ = apply_patch_ops(root, operations)
    current_note = patched.find(f".//{MEI}note/{MEI}verse/..")
    patched, _ = apply_patch_ops(patched, [{"op": "set_accid", "note_id": current_note.get(ID),
                                            "accid": "f", "editorial": True}])
    accidental = patched.find(f".//{MEI}note[@{ID}='{current_note.get(ID)}']/{MEI}accid")
    assert [accidental.get(field) for field in ("accid", "func", "place")] == ["f", "edit", "above"]
    after = patched.find(f".//{MEI}note/{MEI}verse/{MEI}syl")
    assert after.attrib == verse[0].attrib and after.text == verse[0].text
    with pytest.raises(PatchError, match="remove existing verse"):
        apply_patch_ops(root, [{"op": "delete_event", "event_id": "n4"}])
    with pytest.raises(PatchError, match="Cannot preserve lyrics"):
        apply_patch_ops(root, [{"op": "replace_layer_dsl", "measure_id": "m2", "staff_n": "1",
                                "layer_n": "1", "dsl": "mRest"}], enforce_conservation=False)


@pytest.mark.parametrize("voices", [4, 10, 12])
def test_open_score_inference_ranges_and_assembled_midi(tmp_path, voices):
    import mido
    import verovio

    root = ET.parse(FIXTURE).getroot()
    surface = root.find(f".//{MEI}facsimile")
    surface.remove(surface[1])
    section = root.find(f".//{MEI}section")
    section[:] = section[:1]
    group = root.find(f".//{MEI}staffGrp")
    group[:] = []
    clefs = ["G2", "C2", "C3", "F4", "C1", "C4", "F3", "C3", "C1", "F4", "C4", "F3"]
    expected = ["cantus", "mezzosopran", "altus", "bassus"] if voices == 4 else [
        "cantus_1", "mezzosopran", "altus_1", "bassus_1", "cantus_2",
        "tenor_1" if voices == 12 else "tenor", "bariton_1" if voices == 12 else "bariton",
        "altus_2", "cantus_3", "bassus_2", "tenor_2", "bariton_2",
    ][:voices]
    measure = ET.SubElement(section, f"{MEI}measure", {ID: "m", "n": "1", "facs": "#zone1"})
    primary = surface[0]
    primary.remove(primary.findall(f"{MEI}zone")[1])
    for n, clef in enumerate(clefs[:voices], start=1):
        sd = ET.SubElement(group, f"{MEI}staffDef", {"n": str(n), "lines": "5"})
        ET.SubElement(sd, f"{MEI}clef", shape=clef[0], line=clef[1])
        ET.SubElement(sd, f"{MEI}meterSig", count="4", unit="2", sym="cut")
        staff = ET.SubElement(measure, f"{MEI}staff", {"n": str(n)})
        layer = ET.SubElement(staff, f"{MEI}layer", {"n": "1"})
        ET.SubElement(layer, f"{MEI}note", {ID: f"voice{n}", "pname": "a", "oct": "4", "dur": "breve"})
    raw = tmp_path / f"{STEM}_stage3.mei"
    ET.ElementTree(root).write(raw, encoding="utf-8")
    inferred = _infer_staff_roles_from_mei(raw, load_edition_config())
    assert list(inferred.values()) == expected
    assert EditionConfig().roles_for_clefs({"1": ("G", "2"), "2": ("F", "4")}) == {
        "1": "organ_upper", "2": "organ_lower",
    }

    out = tmp_path / "assembled.mei"
    assembled_roles = {"2": "chor2_altus_1", "3": "bariton"}
    assemble_work_mei.assemble_work(
        work_key="no01_beati_omnes", title="Fixture", catalogue="DdT II No. 1",
        pages=[27], stage3_dir=tmp_path, out_path=out, staff_roles=assembled_roles,
    )
    parts = build_site.extract_work_parts(out, {**inferred, **assembled_roles})
    assert parts[1]["label"] == "Choir 2 · Altus I"
    channels = [ch for ch in range(16) if ch != 9][:voices]
    assert [part["channel"] for part in parts] == channels
    assert [part["program"] for part in parts] == [52] * voices
    ensure_c_locale()
    toolkit = verovio.toolkit()
    assert toolkit.loadFile(str(out))
    midi = mido.MidiFile(file=io.BytesIO(base64.b64decode(toolkit.renderToMIDI())))
    assert {(msg.channel, msg.program) for track in midi.tracks for msg in track if msg.type == "program_change"} == {
        (ch, 52) for ch in channels
    }
    roles = {"1": "chor2_altus", "2": "cantus_3", "3": "bariton", "4": "mezzosopran"}
    for n in roles:
        measure.find(f"{MEI}staff[@n='{n}']/{MEI}layer/{MEI}note").set("oct", "8")
    ET.ElementTree(root).write(raw, encoding="utf-8")
    warnings = musical_lint.lint_mei_path(raw, staff_roles=roles, page_mode=True)
    assert {warning["staff"] for warning in warnings if warning["check"] == "out_of_range"} == set(roles)


def test_high_resolution_polychoral_staff_tracking():
    from PIL import Image, ImageDraw
    from ai_editorial_loop.notehead_geometry import load_page

    scan = Image.new("L", (4134, 5986), 255)
    draw = ImageDraw.Draw(scan)
    # Staff spacing of 27 px and thicker lines exercise the scaled search.
    ys = [360 + 260 * staff for staff in range(12)]
    for y in ys:
        for line in range(5):
            draw.line((350, y + 27 * line, 3700, y + 27 * line), fill=0, width=7)
    zone = {"ulx": 350, "uly": ys[0] - 25, "lrx": 3700, "lry": ys[-1] + 130,
            "measure_id": "choral-bar"}
    page = load_page(scan, [[zone]], expected_staves=12, detect_noteheads=False)
    system, _ = page.system_for_measure("choral-bar")
    assert len(system.staves) == 12
    assert [staff.staff_n for staff in system.staves] == list(range(1, 13))
    assert all(abs(track.line_y(0, 1000) + system.crop_uly - y) < 3
               and track.median_spacing() == pytest.approx(27, abs=1.1)
               for track, y in zip(system.staves, ys))


def test_print_verification_packet_uses_configured_edition(tmp_path):
    import json
    from corpus_fixtures import score_repo
    from scripts.build_verification_packet import build_packet

    root = tmp_path / "edition"
    score_repo(root)
    audit = tmp_path / "optical_audit.json"
    audit.write_text(json.dumps({"surfaces": []}))
    out = tmp_path / "packet"
    packet = build_packet(audit, None, out, root=root, render_assets=False)
    assert packet["edition_id"] == "DdT_1_vol_2" and packet["source_id"] == "src.ddt1894"
    assert "Gehrmann" in packet["source_label"]
    assert "Hans Leo Hassler" in (out / "index.html").read_text()


def test_band1_keyboard_open_score_retains_organ_program_and_explicit_vocal_roles_preserved(tmp_path):
    from edition_pipeline.finalize import finalize_work
    from edition_pipeline.site_catalog import expand_site_parts
    from corpus_fixtures import score_repo

    # Band 1 keyboard edition with vocal-named open-score parts (e.g. Canones aliquot) keeps GM 19.
    band1_parts = expand_site_parts(
        {"1": "cantus", "2": "altus", "3": "tenor", "4": "bassus"},
        edition_config=EditionConfig(),
    )
    assert [p["program"] for p in band1_parts] == [19, 19, 19, 19]

    # Band 2 vocal edition uses GM 52 Choir Aahs.
    band2_parts = expand_site_parts(
        {"1": "cantus", "2": "altus", "3": "tenor", "4": "bassus"},
        edition_config=load_edition_config(),
    )
    assert [p["program"] for p in band2_parts] == [52, 52, 52, 52]

    # Explicit staff_roles matching Band 2 defaults must NOT be overwritten by chiavette clef inference.
    root = tmp_path / "repo"
    score_repo(root)
    mei = root / "02_hassler_cantiones_sacrae_final" / "no01_beati_omnes_corr.mei"
    tree = ET.parse(mei)
    clefs = [("G", "2"), ("C", "2"), ("C", "3"), ("F", "3")]
    for sd, (sh, ln) in zip(tree.findall(f".//{MEI}staffDef"), clefs):
        cl = sd.find(f"{MEI}clef")
        if cl is not None:
            cl.set("shape", sh)
            cl.set("line", ln)
        else:
            sd.set("clef.shape", sh)
            sd.set("clef.line", ln)
    tree.write(mei, encoding="utf-8")

    explicit_roles = {"1": "cantus", "2": "altus", "3": "tenor", "4": "bassus"}
    spec = {
        "work_key": "no01_beati_omnes",
        "work_id": "no01_beati_omnes",
        "label": "No. 1",
        "title": "Beati omnes qui timent Dominum",
        "catalogue": "DdT II No. 1",
        "pages": [27, 28],
        "staff_roles": dict(explicit_roles),
    }
    res = finalize_work(
        spec,
        root=root,
        skip_assemble=True,
        skip_page_rest_fix=True,
        skip_work_rest_fix=True,
        skip_gate=True,
        skip_reports=True,
        skip_site=True,
        update_review_status=False,
        update_provenance=False,
        dry_run=True,
    )
    assert res["steps"]["manifests"]["staff_roles"] == explicit_roles if "staff_roles" in res["steps"].get("manifests", {}) else True
    # Also run non-dry-run to confirm persisted manifest retains explicit CATB rather than chiavette C2/F3 names.
    finalize_work(
        spec,
        root=root,
        skip_assemble=True,
        skip_page_rest_fix=True,
        skip_work_rest_fix=True,
        skip_gate=True,
        skip_reports=True,
        skip_site=True,
        update_review_status=False,
        update_provenance=False,
        dry_run=False,
    )
    import json
    works = json.loads((root / "validation" / "editorial-works.json").read_text(encoding="utf-8"))["works"]
    entry = next(w for w in works if w["key"] == "no01_beati_omnes")
    assert entry["staff_roles"] == explicit_roles

    # Stale @corresp on raw surface is overwritten to the configured IIIF canvas URI.
    raw = tmp_path / f"{STEM}_facs_zones.mei"
    raw_tree = ET.parse(CORPUS / f"{STEM}_facs_zones.mei")
    raw_tree.find(f".//{MEI}surface").set("corresp", "https://example.invalid/stale/999")
    raw_tree.write(raw, encoding="utf-8")
    out_stage0 = tmp_path / "corresp_stage0.mei"
    stage0_prepass.preprocess_page_mei(raw, raw, bsb_stem=STEM, page_num=27, out_mei_path=out_stage0)
    assert ET.parse(out_stage0).getroot().find(f".//{MEI}surface").get("corresp") == (
        "https://api.digitale-sammlungen.de/iiif/presentation/v2/bsb00023111/canvas/27"
    )


def test_shared_page_slicing_stage0_work_spec_and_finalize(tmp_path):
    from edition_pipeline.work_spec import validate_work_spec

    # Page 30 (p. 10) is shared: Systems 1-2 finish Motet II (mm. 1-13, right="end" on m. 13),
    # Systems 3-4 begin Motet III (mm. 14-25).
    corpus = local_or_synthetic_scan(tmp_path, 30)
    top_manifest = stage0_prepass.run_stage0_on_pages(
        [30],
        corpus_dir=corpus,
        out_dir=tmp_path / "stage0_top",
        root=stage0_prepass.ROOT,
        page_slices=stage0_prepass.parse_page_slices(["30=1-2"]),
        render_crops=False,
        run_gate=False,
    )
    top_rec, = top_manifest["pages"]
    assert top_rec["unit_id"] == "bsb00023111_00030_s1-2"
    assert top_rec["bsb_stem"] == "bsb00023111_00030"
    assert top_rec["system_offset"] == 0
    assert top_rec["measure_count"] == 13 and top_rec["zone_system_count"] == 2
    assert top_rec["outgoing_meter_for_next_page"] is None
    top_root = ET.parse(top_rec["stage0_mei"]).getroot()
    top_measures = top_root.findall(f".//{MEI}measure")
    assert [m.get("n") for m in top_measures] == [str(i) for i in range(1, 14)]
    assert top_measures[-1].get("right") == "end"
    assert len(top_root.findall(f".//{MEI}zone[@type='measure']")) == 13
    # Verify kb_01 (p. 10, Syst. 2, Abschn. 1) attaches to System 2 bar 1 (m. 8).
    import json
    bundles = json.loads(Path(top_rec["bundles_json"]).read_text(encoding="utf-8"))
    assert len(bundles) == 2
    assert any(entry["id"] == "kb_01" for entry in bundles[1]["measures"][0]["kritische_bemerkungen"])

    bot_manifest = stage0_prepass.run_stage0_on_pages(
        [30],
        corpus_dir=corpus,
        out_dir=tmp_path / "stage0_bot",
        root=stage0_prepass.ROOT,
        page_slices=stage0_prepass.parse_page_slices(["30=3-4"]),
        render_crops=False,
        run_gate=False,
    )
    bot_rec, = bot_manifest["pages"]
    assert bot_rec["unit_id"] == "bsb00023111_00030_s3-4"
    assert bot_rec["system_offset"] == 2
    assert bot_rec["measure_count"] == 12 and bot_rec["zone_system_count"] == 2
    bot_root = ET.parse(bot_rec["stage0_mei"]).getroot()
    assert [m.get("n") for m in bot_root.findall(f".//{MEI}measure")] == [str(i) for i in range(14, 26)]
    assert len(bot_root.findall(f".//{MEI}zone[@type='measure']")) == 12
    # Verify slice-specific structural override fixes Staff 1 C1 without touching Motet II's s1-2 G2.
    top_clefs = {sd.get("n"): (sd.find(f"{MEI}clef").get("shape"), sd.find(f"{MEI}clef").get("line")) for sd in top_root.findall(f".//{MEI}score/{MEI}scoreDef//{MEI}staffDef")}
    bot_clefs = {sd.get("n"): (sd.find(f"{MEI}clef").get("shape"), sd.find(f"{MEI}clef").get("line")) for sd in bot_root.findall(f".//{MEI}score/{MEI}scoreDef//{MEI}staffDef")}
    assert top_clefs == {"1": ("G", "2"), "2": ("C", "2"), "3": ("C", "3"), "4": ("C", "4")}
    assert bot_clefs == {"1": ("C", "1"), "2": ("C", "3"), "3": ("C", "4"), "4": ("F", "4")}

    spec = validate_work_spec({
        "work_key": "no02_ecce_sic_benedicetur",
        "work_id": "no02_ecce_sic_benedicetur",
        "label": "Motet II",
        "title": "Ecce sic benedicetur (Secunda pars)",
        "catalogue": "DdT II No. 2",
        "pages": [29, 30],
        "stage3_dir": "validation/runs/no02_ecce_sic_benedicetur/stage3",
        "page_slices": {
            "30": {"unit_id": "bsb00023111_00030_s1-2", "systems": [1, 2], "from_measure": 1, "to_measure": 13},
        },
    })
    assert spec["page_slices"]["30"]["unit_id"] == "bsb00023111_00030_s1-2"
    with pytest.raises(ValueError, match="must identify a page in pages"):
        validate_work_spec({
            "work_key": "no02_ecce_sic_benedicetur",
            "work_id": "no02_ecce_sic_benedicetur",
            "label": "Motet II",
            "title": "Ecce sic benedicetur",
            "catalogue": "DdT II No. 2",
            "pages": [29, 30],
            "stage3_dir": "x",
            "page_slices": {"31": {"systems": [1, 2]}},
        })


