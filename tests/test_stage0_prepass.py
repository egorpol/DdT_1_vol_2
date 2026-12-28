"""Tests for Stage 0 deterministic pre-pass (layout, layers, meters, 00071 filter, Verovio)."""
from __future__ import annotations

import sys
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import stage0_prepass as s0
from ai_editorial_loop.dsl import MEI, XML_ID
from ai_editorial_loop.render import render_mei_to_svg_pages

from corpus_fixtures import CORPUS, CANVAS, stage0_pages


def test_parse_page_spec_and_meter_spec():
    assert s0.parse_page_spec("25-30") == [25, 26, 27, 28, 29, 30]
    assert s0.parse_page_spec("30, 25-26, 25") == [25, 26, 30]
    with pytest.raises(ValueError):
        s0.parse_page_spec("30-25")
    assert s0.parse_meter_spec("4/2:cut") == {"count": "4", "unit": "2", "sym": "cut"}
    assert s0.parse_meter_spec("4/4:common") == {"count": "4", "unit": "4", "sym": "common"}
    assert s0.parse_meter_spec(None) is None


def test_separate_zone_annotation_priority_and_header_filter(tmp_path):
    stem = "bsb00023111_00027"
    embedded = tmp_path / f"{stem}_facs_zones.mei"
    shutil.copyfile(CORPUS / embedded.name, embedded)
    assert s0.page_zone_source(tmp_path, stem) == embedded
    zones, filtered = s0.load_annotation_zones(embedded, stem)
    assert len(zones) == 27 and not filtered
    separate = tmp_path / f"{stem}_measure_annotations.xml"
    separate.write_text(f'<facsimile xmlns="{s0.MEI_NS}"><surface>'
                        '<zone xml:id="header" ulx="20" uly="20" lrx="100" lry="70"/>'
                        '<zone xml:id="bar" ulx="50" uly="500" lrx="650" lry="700"/>'
                        '</surface></facsimile>')
    assert s0.page_zone_source(tmp_path, stem) == separate
    zones, filtered = s0.load_annotation_zones(separate, stem)
    assert not filtered
    systems, filtered = s0.cluster_zones_into_systems(zones, filter_geometric_header=True)
    assert [[z["zone_id"] for z in sys] for sys in systems] == [["bar"]]
    assert filtered[0]["reason"] == "geometric_spurious_header_box"


def test_stage0_band2_embedded_zones_and_receipts(tmp_path):
    pages = stage0_pages(tmp_path / "stage0", (27, 28), run_gate=True)
    again = stage0_pages(tmp_path / "repeat", (27, 28))
    for page, repeated, n, bars in zip(pages, again, (27, 28), ([7, 7, 6, 7], [6, 6, 6, 6, 7])):
        assert page["annotations_xml"] == page["raw_mei"]
        assert page["alignment_status"] == "aligned_exact"
        assert not page["zone_mismatch"]
        assert page["bars_per_system"] == bars
        assert page["measure_count"] == sum(bars)
        assert page["stripped_generic_labels"] > 0
        path = Path(page["stage0_mei"])
        assert path.read_bytes() == Path(repeated["stage0_mei"]).read_bytes()
        root = ET.parse(path).getroot()
        assert root.find(f".//{MEI}surface").get("corresp") == CANVAS + str(n)
        assert len(root.findall(f".//{MEI}staffDef")) >= 4
        assert not root.findall(f".//{MEI}staffDef/{MEI}label")
        assert not root.findall(f".//{MEI}staffDef/{MEI}labelAbbr")
        assert all("ppq" not in el.attrib and "dur.ppq" not in el.attrib for el in root.iter())
        assert len(root.findall(f".//{MEI}pb")) == 1
        assert len(root.findall(f".//{MEI}sb")) == len(bars) - 1
        svgs, _, _ = render_mei_to_svg_pages(path)
        assert len(svgs) == 1 and svgs[0].count('class="system"') == len(bars)
        import json
        report = json.loads((tmp_path / "stage0" / "gates" / f"{page['bsb_stem']}_stage0_gate.json").read_bytes())
        assert report["blocking_error_count"] == 0
        assert (tmp_path / "stage0" / "receipts" / f"{page['bsb_stem']}_stage0_receipt.json").is_file()


def test_stage0_missing_raw_bar_aligns_and_keeps_zone_order(tmp_path):
    stem = "bsb00023111_00027"
    path = tmp_path / f"{stem}_facs_zones.mei"
    tree = ET.parse(CORPUS / path.name)
    section = tree.find(f".//{MEI}section")
    measures = section.findall(f"{MEI}measure")
    site = 14
    removed = measures.pop(site)
    section.remove(removed)
    tree.write(path, encoding="utf-8")
    zones, _ = s0.load_annotation_zones(path, stem)
    systems, _ = s0.cluster_zones_into_systems(zones)
    ids = iter([int(m.get("n")) for m in measures])
    override = {"zone_alignments": [
        {"zone_id": z["zone_id"], "op": "dropped", "raw_measure_n": None} if i == site
        else {"zone_id": z["zone_id"], "op": "match", "raw_measure_n": next(ids)}
        for i, z in enumerate(zone for system in systems for zone in system)
    ], "drop_raw_measures": []}
    report = s0.preprocess_page_mei(path, path, bsb_stem=stem, page_num=27,
                                    out_mei_path=tmp_path / "stage0.mei", alignment_override=override)
    assert report["facs_systems_aligned"] and report["zone_mismatch"]
    assert report["placeholder_count"] == 1 and report["rebuilt_sb_count"] == 3
    output = ET.parse(report["stage0_mei"]).findall(f".//{MEI}measure")
    assert [m.get("facs") for m in output] == [f"#{z['zone_id']}" for sys in systems for z in sys]
    assert output[site].get("type") == "omr-placeholder"


def test_stage0_initial_meter_override_and_mid_keysig_stripping(tmp_path):
    stem = "bsb00023111_00027"
    path = tmp_path / f"{stem}_facs_zones.mei"
    score = ET.parse(CORPUS / path.name)
    sec = score.find(f".//{MEI}section")
    definition = ET.Element(f"{MEI}scoreDef")
    ET.SubElement(definition, f"{MEI}keySig", sig="1f")
    sec.insert(2, definition)
    score.write(path, encoding="utf-8")
    report = s0.preprocess_page_mei(path, path, bsb_stem=stem, page_num=27,
                                    out_mei_path=tmp_path / "stage0.mei",
                                    incoming_meter=s0.parse_meter_spec("3/2"), force_initial_meter=True)
    assert report["opening_meter"] == s0.parse_meter_spec("3/2")
    assert report["stripped_mid_keysigs"] == 1


def test_stage0_midpage_meter_override_propagates_to_next_page(tmp_path):
    overrides = s0.parse_meter_overrides(["27:8=3/2"])
    assert overrides == {27: {"8": s0.parse_meter_spec("3/2")}}
    first, second = stage0_pages(tmp_path, (27, 28), meter_overrides=overrides)
    assert first["opening_meter"] == s0.parse_meter_spec("4/2:cut")
    assert first["ending_meter"] == s0.parse_meter_spec("3/2")
    assert second["inherited_opening_meter"]
    assert second["opening_meter"] == s0.parse_meter_spec("3/2")


def test_embedded_zone_override_merges_boxes(tmp_path):
    stem = "bsb00023111_00027"
    path = CORPUS / f"{stem}_facs_zones.mei"
    before, _ = s0.load_annotation_zones(path, stem)
    left, right = before[:2]
    kept, filtered = s0.load_annotation_zones(path, stem, zone_overrides={
        right["zone_id"]: {"action": "merge_into", "target": left["zone_id"]},
    })
    merged = next(z for z in kept if z["zone_id"] == left["zone_id"])
    assert len(kept) == 26 and len(filtered) == 1
    assert (merged["ulx"], merged["lrx"]) == (min(left["ulx"], right["ulx"]), max(left["lrx"], right["lrx"]))


def test_stage0_key_sig_override_and_hairpin_stripping(tmp_path):
    import assemble_work_mei as awm

    stem = "bsb00023111_00027"
    path = tmp_path / f"{stem}_facs_zones.mei"
    score = ET.parse(CORPUS / path.name)
    ET.SubElement(score.find(f".//{MEI}measure"), f"{MEI}hairpin", form="cres", tstamp="1")
    score.write(path, encoding="utf-8")
    report = s0.preprocess_page_mei(path, path, bsb_stem=stem, page_num=27,
                                    out_mei_path=tmp_path / "stage0.mei", key_sig="1f")
    assert report["opening_key_sig"] == "1f"
    assert report["stripped_hairpins"] >= 1
    output = ET.parse(report["stage0_mei"]).getroot()
    assert awm._extract_opening_key_sig(output) == "1f"
    assert not output.findall(f".//{MEI}hairpin")

