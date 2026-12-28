from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from corpus_fixtures import KEY, FINAL, score_repo

ROOT = Path(__file__).resolve().parents[1]


def module():
    spec = importlib.util.spec_from_file_location('ddt_build_site', ROOT / 'scripts/build_site.py')
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


def test_site_index_builds_with_keyboard_player_assets(tmp_path):
    out = tmp_path / '_site'
    index = module().build(out)
    works = index['works']
    editorial = json.loads((ROOT / 'validation/editorial-works.json').read_text(encoding='utf-8'))['works']
    assert [w['key'] for w in works] == [w['key'] for w in editorial]
    for w in works:
        assert w['mei'].startswith('mei/') and (out / w['mei']).is_file()
        assert all(p['program'] == 52 for p in w['parts'])
    landing = (out / 'index.html').read_text()
    assert 'Hans Leo Hassler' in landing and 'bsb00023111' in landing
    assert 'Scheidt' not in landing and 'SSWV' not in landing
    assert json.loads((out / 'works.json').read_text(encoding='utf-8')) == index
    for name in ('index.html', 'viewer.css', 'viewer.js', 'player.js', 'sound-choice.js', 'tempo-map.js'):
        assert (out / name).read_bytes() == (ROOT / 'site' / name).read_bytes()


def test_build_refuses_to_empty_the_repository_or_its_folders(monkeypatch):
    m = module()

    def refuse(path):
        raise AssertionError(f'would delete {path}')

    monkeypatch.setattr(m.shutil, 'rmtree', refuse)
    for out in (ROOT, ROOT.parent, ROOT / 'site', ROOT / FINAL):
        monkeypatch.setattr('sys.argv', ['build_site.py', str(out)])
        assert m.main() == 1


def test_build_rejects_unknown_listed_work_or_page_mismatch(tmp_path, monkeypatch):
    m = module()
    fake_list = tmp_path / 'editorial-works.json'
    fake_list.write_text(json.dumps({
        'works': [{'key': 'unknown_work', 'file': 'x.mei', 'printed_page_range': {'from': '1', 'to': '2'}, 'editorial_status': 'combined'}],
    }), encoding='utf-8')
    monkeypatch.setattr(m, 'WORK_LIST', str(fake_list))
    with pytest.raises(SystemExit, match='unknown_work'):
        m.build(tmp_path / 'a')


def test_extract_work_parts_matches_verovio_midi_channels_and_programs(tmp_path):
    """Verify build_site derives exact MIDI channels/programs matching Verovio renderToMIDI()."""
    import base64
    import io
    import mido
    import verovio

    m = module()
    fixture = ROOT / 'tests/fixtures/publication_profile.mei'
    parts = m.extract_work_parts(fixture)
    assert [part['role'] for part in parts] == ['cantus', 'altus', 'tenor', 'bassus']
    assert [part['program'] for part in parts] == [52] * 4
    assert [part['channel'] for part in parts] == list(range(4))

    # Confirm Verovio renderToMIDI emits exact matching channels & GM programs for site/player.js!
    tk = verovio.toolkit()
    assert tk.loadFile(str(fixture))
    mid = mido.MidiFile(file=io.BytesIO(base64.b64decode(tk.renderToMIDI())))
    emitted = {}
    for tr in mid.tracks:
        progs = [msg.program for msg in tr if msg.type == 'program_change']
        chans = {msg.channel for msg in tr if msg.type == 'note_on' and msg.velocity > 0}
        for ch in chans:
            emitted[ch] = progs[-1] if progs else 0
    assert emitted == {p['channel']: p['program'] for p in parts}

    # Without <instrDef>, Verovio defaults both staves to channel 0 program 0; extract_work_parts matches!
    no_instr = tmp_path / 'no_instr.mei'
    no_instr.write_text(
        '\n'.join(l for l in fixture.read_text(encoding='utf-8').splitlines() if '<instrDef' not in l),
        encoding='utf-8',
    )
    fallback_parts = m.extract_work_parts(no_instr)
    assert fallback_parts == [{'role': 'cantus', 'label': 'Organ / Keyboard', 'channel': 0, 'program': 0}]


def test_site_works_json_parity_and_doc_field_stripping(tmp_path):
    repo = tmp_path / 'repo'
    work = score_repo(repo, include_site=True)
    m = module()
    (entry,) = m.load_works(repo)
    assert entry['key'] == KEY and entry['composer'] == 'Hans Leo Hassler'
    assert [p['program'] for p in entry['parts']] == [52] * 4
    (published,) = m.build(tmp_path / '_site', root=repo)['works']
    assert published['source'] == work['file']
    assert published['parts'] == entry['parts']
    assert not {'readme_note', 'readme_title', 'part_key', 'staff_roles'} & published.keys()


def test_build_site_reloads_catalog_and_honors_monkeypatched_works(tmp_path, monkeypatch):
    import shutil

    m = module()
    repo = tmp_path / 'repo'
    score_repo(repo, include_site=True)
    monkeypatch.setattr(m, 'ROOT', repo)
    monkeypatch.setattr(m, 'SITE_CATALOG', 'validation/site-works.json')
    monkeypatch.setattr(m, 'WORK_LIST', 'validation/editorial-works.json')
    first = m.build(tmp_path / 'out_before', root=repo)
    catalog = repo / 'validation/site-works.json'
    data = json.loads(catalog.read_text(encoding='utf-8'))
    original_title = first['works'][0]['title']
    data['works'][0]['title'] = 'Reloaded Title'
    catalog.write_text(json.dumps(data), encoding='utf-8')
    reloaded = m.build(tmp_path / 'out_after', root=repo)
    assert reloaded['works'][0]['title'] == 'Reloaded Title'
    assert reloaded['works'][0]['title'] != original_title

    monkeypatched = [{'key': 'only', 'id': 'only', 'label': 'X', 'composer': 'C', 'title': 'T',
                      'catalogue': 'SSWV 1', 'pages': {'from': '1', 'to': '1'}, 'parts': []}]
    monkeypatch.setattr(m, 'WORKS', monkeypatched)
    fake_list = tmp_path / 'editorial-works.json'
    fake_list.write_text(json.dumps({'works': []}), encoding='utf-8')
    monkeypatch.setattr(m, 'WORK_LIST', str(fake_list))
    index = m.build(tmp_path / 'out_monkey')
    assert index['works'][0]['key'] == 'only'


def test_standalone_build_site_copy_loads_catalog_via_fallback(tmp_path):
    import shutil
    import subprocess
    import sys
    repo = tmp_path / 'repo'
    (repo / 'scripts').mkdir(parents=True)
    score_repo(repo, include_site=True)
    shutil.copyfile(ROOT / 'scripts/build_site.py', repo / 'scripts/build_site.py')
    proc = subprocess.run(
        [sys.executable, str(repo / 'scripts/build_site.py'), str(tmp_path / '_site')],
        cwd=str(repo), capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    works = json.loads((tmp_path / '_site' / 'works.json').read_text(encoding='utf-8'))['works']
    assert len(works) == 1
    assert works[0]['composer'] == 'Hans Leo Hassler'
    assert all('readme_note' not in w for w in works)


def test_site_catalog_rejects_duplicate_ids_and_json_keys(tmp_path):
    import sys
    sys.path.insert(0, str(ROOT / 'scripts'))
    from edition_pipeline.site_catalog import load_site_works, upsert_site_work

    score_repo(tmp_path)
    catalog = tmp_path / 'validation/site-works.json'
    with pytest.raises(ValueError, match='already used'):
        upsert_site_work(
            catalog, work_key='other', work_id=KEY, label='X', composer='C', title='T',
            catalogue='SSWV 1', printed_from='1', printed_to='1',
            staff_roles={'1': 'organ_upper', '2': 'organ_lower'},
        )
    upsert_site_work(
        catalog, work_key='second_work', work_id='second_work', label='Second', composer='C', title='T',
        catalogue='DdT II No. 2', printed_from='9', printed_to='9', staff_roles={'1': 'cantus'},
    )
    upsert_site_work(
        catalog, work_key=KEY, work_id=KEY, label='Part I, No. 1',
        composer='Samuel Scheidt', title='Updated', catalogue='SSWV 102', printed_from='5', printed_to='10',
        staff_roles={'1': 'organ_upper', '2': 'organ_lower'},
    )
    with pytest.raises(ValueError, match='already used'):
        upsert_site_work(
            catalog, work_key=KEY, work_id='second_work', label='Part I, No. 1',
            composer='Samuel Scheidt', title='Updated', catalogue='SSWV 102', printed_from='5', printed_to='10',
            staff_roles={'1': 'organ_upper', '2': 'organ_lower'},
        )
    catalog.write_text('{"format_version": 1, "works": [], "works": []}', encoding='utf-8')
    with pytest.raises(ValueError, match='Duplicate JSON key'):
        load_site_works(catalog)
