# DdT 1, Vol. 2 — Hans Leo Hassler, *Cantiones sacrae*

An AI-assisted scholarly **MEI 5.1+CMN** digital edition of **Denkmäler deutscher Tonkunst, Erste Folge, Band 2**: *Hans Leo Hasslers Werke, Erster Band: Cantiones sacrae für 4 bis 12 Stimmen*, edited by **Hermann Gehrmann** (Leipzig: Breitkopf & Härtel, 1894), grounded in the Bayerische Staatsbibliothek digital facsimile ([`bsb00023111`](https://www.digitale-sammlungen.de/en/view/bsb00023111), URN [`urn:nbn:de:bvb:12-bsb00023111-5`](https://mdz-nbn-resolving.de/urn:nbn:de:bvb:12-bsb00023111-5)).

- **Volume config:** [`edition.toml`](edition.toml) (`page_offset = 20`: printed page = BSB image number minus 20; music spans BSB `00027`–`00202`, printed pp. 7–182).
- **Raw OMR baseline:** `02_hassler_werke_erster_band_cantiones_sacrae_bsb00023111/` (`176` contiguous `*_facs_zones.mei` pages; `3,307` measures, `3,336` zones; `3–12` vocal staves/page; `59%` C-clefs; `0` OMR `<syl>`/`<verse>` tags).
- **Assembled editions:** `02_hassler_cantiones_sacrae_final/` (`2 / 48` numbered motets assembled so far — Motets I–II *Beati omnes* / *Ecce sic benedicetur* Pass 1 verified).
- **Critical apparatus:** [`validation/kritische_bemerkungen.json`](validation/kritische_bemerkungen.json) (`68` entries transcribed from Gehrmann's *Kritischer Commentar*, pp. XI–XVI, `bsb00023111_00015`–`00020`).
- **Editorial policy & profile:** [`docs/editorial-policy.md`](docs/editorial-policy.md), [`docs/mei-encoding-profile.md`](docs/mei-encoding-profile.md), [`docs/editorial-workflow.md`](docs/editorial-workflow.md), [`validation/README.md`](validation/README.md).
- **Lyrics workflow (two-pass):** Pass 1 repairs pitches, rhythms, clefs, and accidentals (and evaluates pre-registered `H5` optical pitch verification on the first 20 music pages `00027`–`00046`); Pass 2 adds Latin `<verse>`/`<syl>` text underlay in a dedicated pass.

## Repository Layout

- `edition.toml` — single source of truth for Band 2 metadata, IIIF prefixes, paths, vocal staff-role defaults, and Stage 0 cleanup/ruler parameters.
- `02_hassler_werke_erster_band_cantiones_sacrae_bsb00023111/` — raw page-level `*_facs_zones.mei` OMR files (local BSB JPEG scans in `img/` are gitignored).
- `02_hassler_cantiones_sacrae_final/` — assembled work-level MEI files and `_consistency_report.csv`.
- `schemas/mei-CMN-5.1.rng` — pinned official MEI 5.1 CMN RELAX NG + Schematron schema.
- `validation/` — publication profile (`profile.json` v0.2.0), edition rules (`rules.py`), 48-motet catalog (`work_catalog.json`), Gehrmann's *Kritischer Commentar* (`kritische_bemerkungen.json`), sparse zone/alignment overrides, manifests, and review status.
- `scripts/` — closed-loop Stage 0–3 pipeline (`stage0_prepass.py`, `edition_pipeline/`, `ai_editorial_loop/`, `workflows/`, `edition_cli.py`, `finalize_work.py`, `review_server.py`, `validate_corpus.py`, `build_site.py`).
- `site/` — static Verovio 6.4.1 + BSB IIIF facsimile web viewer with choral/keyboard MIDI playback.
- `tests/` — Python (`pytest`) and Node (`tests/js/`) regression suites.

## Quick Checks

```bash
# 1. Pure-stdlib import check
python3 -S -c "import sys; sys.path.insert(0, 'scripts'); import edition_pipeline, edition_pipeline.edition_config, edition_cli, review_server, build_site; assert 'edition_pipeline.replay' not in sys.modules and 'edition_pipeline.finalize' not in sys.modules; print('STDLIB_OK')"

# 2. Full test suite
LC_NUMERIC=C MPLCONFIGDIR=.venv/.mplconfig .venv/bin/python -m pytest -p no:cacheprovider -q tests

# 3. Corpus validation (review mode)
LC_NUMERIC=C .venv/bin/python scripts/validate_corpus.py --manifest validation/editorial-works.json --mode review --output-dir /tmp/ddt2_review_gate
```

## Work Progress (48 Numbered Motets, I–XLVIII)

| No. | Title | Voices | Printed pp. | BSB Scans | Status |
|---|---|---:|---|---|---|
| I | *Beati omnes qui timent Dominum* (Prima pars) | 4 | 7–8 | `00027–00028` | assembled (Pass 1) |
| II | *Ecce sic benedicetur* (Secunda pars) | 4 | 9–10 | `00029–00030` | assembled (Pass 1) |
| III | *Beatus vir qui non abiit* (Prima pars) | 4 | 10–12 | `00030–00032` | queued |
| IV | *Et erit tanquam lignum* (Secunda pars) | 4 | 13–14 | `00033–00034` | queued |
| V | *Beata es, virgo Maria* | 4 | 15–16 | `00035–00036` | queued |
| VI | *Angelus ad pastores ait* | 4 | 17–18 | `00037–00038` | queued |
| VII | *Dixit Maria ad Angelum* | 4 | 19–20 | `00039–00040` | queued |
| VIII | *Tu es Petrus* | 4 | 21–22 | `00041–00042` | queued |
| IX | *Domine Deus meus* | 4 | 23–24 | `00043–00044` | queued |
| X | *Diligam te, Domine* | 4 | 25–26 | `00045–00046` | queued |
| XI | *Ego sum resurrectio et vita* | 4 | 27–28 | `00047–00048` | queued |
| XII | *Inter natos mulierum* | 4 | 29–30 | `00049–00050` | queued |
| XIII | *Quia vidisti me, Thoma* | 4 | 31–32 | `00051–00052` | queued |
| XIV | *Magnificat, V toni* | 4 | 33–35 | `00053–00055` | queued |
| XV | *Magnificat, VIII toni* | 4 | 36–39 | `00056–00059` | queued |
| XVI | *Ecce quam bonum* | 5 | 40–41 | `00060–00061` | queued |
| XVII | *Nisi Dominus aedificaverit* (Prima pars) | 5 | 42–44 | `00062–00064` | queued |
| XVIII | *Cum dederit dilectis suis* (Secunda pars) | 5 | 45–47 | `00065–00067` | queued |
| XIX | *Domine, Dominus noster* (Prima pars) | 5 | 48–49 | `00068–00069` | queued |
| XX | *Quid est homo?* (Secunda pars) | 5 | 50–52 | `00070–00072` | queued |
| XXI | *Expurgate vetus fermentum* | 6 | 53–54 | `00073–00074` | queued |
| XXII | *Levavi oculos meos* (Prima pars) | 5 | 55–57 | `00075–00077` | queued |
| XXIII | *Ecce non dormitabit* (Secunda pars) | 5 (3) | 58 | `00078` | queued |
| XXIV | *Dominus custodit te* (Tertia pars) | 5 | 59–60 | `00079–00080` | queued |
| XXV | *Nunc dimittis servum tuum* | 5 | 61–64 | `00081–00084` | queued |
| XXVI | *Ascendo ad Patrem meum* | 5 | 65–67 | `00085–00087` | queued |
| XXVII | *Cantate Domino canticum novum* | 5 | 68–70 | `00088–00090` | queued |
| XXVIII | *Quem in coelo et in terra* (Prima pars) | 5 | 71–73 | `00091–00093` | queued |
| XXIX | *Ecce enim qui a te deficiunt* (Secunda pars) | 5 | 74–76 | `00094–00096` | queued |
| XXX | *Verbum caro factum est* | 6 | 77–79 | `00097–00099` | queued |
| XXXI | *Deus, Deus meus* | 6 | 80–83 | `00100–00103` | queued |
| XXXII | *Tribus miraculis ornatum diem* | 6 | 84–87 | `00104–00107` | queued |
| XXXIII | *In convertendo Dominus captivitatem Zion* (Prima pars) | 6 | 88–90 | `00108–00110` | queued |
| XXXIV | *Converte, Domine, captivitatem nostram* (Secunda pars) | 6 | 91–93 | `00111–00113` | queued |
| XXXV | *Deus noster refugium* (Prima pars) | 6 | 94–96 | `00114–00116` | queued |
| XXXVI | *Deus in medio ejus* (Secunda pars) | 6 | 97–99 | `00117–00119` | queued |
| XXXVII | *O Altitudo divitiarum* | 7 | 100–104 | `00120–00124` | queued |
| XXXVIII | *Pater noster qui es* | 8 | 105–110 | `00125–00130` | queued |
| XXXIX | *Jubilate Deo* (Prima pars) | 8 | 111–114 | `00131–00134` | queued |
| XL | *Nos autem populus ejus* (Secunda pars) | 8 | 115–120 | `00135–00140` | queued |
| XLI | *Angelus Domini descendit* | 8 | 121–126 | `00141–00146` | queued |
| XLII | *Dum complerentur dies Pentecostes* | 8 | 127–131 | `00147–00151` | queued |
| XLIII | *Laudate, pueri, Dominum* | 8 | 132–140 | `00152–00160` | queued |
| XLIV | *Laudate Dominum* | 8 | 141–146 | `00161–00166` | queued |
| XLV | *Hodie Christus natus est* | 10 | 147–152 | `00167–00172` | queued |
| XLVI | *Miserere mei, Deus* | 11 | 153–164 | `00173–00184` | queued |
| XLVII | *Duo Seraphim clamabant* | 12 | 165–172 | `00185–00192` | queued |
| XLVIII | *Nuptiae factae sunt* | 12 | 173–182 | `00193–00202` | queued |

## Licenses & Citation

See [`LICENSE.md`](LICENSE.md) (CC BY 4.0 for MEI data and documentation; MIT for code and web viewer; BSB digital facsimile CC BY-NC-SA 4.0) and [`CITATION.cff`](CITATION.cff).
