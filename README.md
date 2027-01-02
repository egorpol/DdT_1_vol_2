# DdT 1, Vol. 2 — Hans Leo Hassler, *Cantiones sacrae*

This repository contains a work-in-progress scholarly MEI 5.1 edition of *Hans Leo Hasslers Werke, Erster Band: Cantiones sacrae für 4 bis 12 Stimmen* (originally Augsburg, 1591; expanded editions Nuremberg, 1597 and 1607), edited by Hermann Gehrmann and published in 1894 as volume 2 of the first series of *Denkmäler deutscher Tonkunst* (DdT).

The edition is organized as complete work-level MEI files. It begins with page-level optical music recognition (OMR) data from [musiconn.scoresearch](https://www.musiconn.de/services/musiconnscoresearch) (`bsb00023111`, 176 music pages), refined against the [Bayerische Staatsbibliothek digital facsimile](https://www.digitale-sammlungen.de/en/view/bsb00023111) through an AI-assisted closed-loop editorial pipeline (deterministic Stage 0 pre-pass with neutral staff-ruler crops and shared-page slicing, multimodal vision editing, deterministic RELAX NG + Schematron + CAMAT + Verovio + optical notehead-position gates, blind independent visual audit, Verovio-guided rest-placement pass, hash-bound provenance tracking, and human 3-pane HTML review). Editorial work follows a two-pass workflow: Pass 1 verifies musical notation (pitches, rhythms, clefs, key/time signatures, ties, and written/editorial accidentals); Pass 2 adds Latin text underlay (`<verse>`/`<syl>`).

View it in the browser (with synchronized BSB facsimile and choral/keyboard MIDI playback): https://egorpol.github.io/DdT_1_vol_2/

## Edition at a glance

|                     |                                                                                                                                                                                             |
| ------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Contents            | 48 numbered Latin motets (*Cantiones sacrae*) for 4 to 12 voices                                                                                                                            |
| Encoding            | MEI 5.1, Common Music Notation customization (`5.1+CMN`)                                                                                                                                    |
| Editorial unit      | One MEI file per complete motet (or *pars*)                                                                                                                                                 |
| Facsimile alignment | IIIF-linked surfaces with measure-level zones                                                                                                                                               |
| Current state       | 20 of 48 numbered motets assembled (`no01_beati_omnes`, `no02_ecce_sic_benedicetur`, `no03_beatus_vir`, `no04_et_erit_tanquam_lignum`, `no05_beata_es_virgo_maria`, `no06_angelus_ad_pastores_ait`, `no07_dixit_maria_ad_angelum`, `no08_tu_es_petrus`, `no09_domine_deus_meus`, `no10_diligam_te_domine`, `no11_ego_sum_resurrectio`, `no12_inter_natos_mulierum`, `no13_quia_vidisti_me_thoma`, `no14_magnificat_5_toni`, `no15_magnificat_8_toni`, `no16_ecce_quam_bonum`, `no17_nisi_dominus_aedificaverit`, `no18_cum_dederit_dilectis_suis`, `no19_domine_dominus_noster`, and `no20_quid_est_homo`, `46` printed pages / `49` page units, `1,230` measures, `12,092` Latin syllables; Pass 1 music notation and Pass 2 Latin text underlay AI-audited, pending human review); 28 motets pending. |

## Source edition

| Field                 | Description                                                                                      |
| --------------------- | ------------------------------------------------------------------------------------------------ |
| Title                 | *Hans Leo Hasslers Werke, Erster Band: Cantiones sacrae für 4 bis 12 Stimmen*                    |
| Series                | *Denkmäler deutscher Tonkunst*, first series, vol. 2                                             |
| Composer              | Hans Leo Hassler ([GND 118917447](https://d-nb.info/gnd/118917447))                              |
| Editor                | Hermann Gehrmann ([GND 116494115](https://d-nb.info/gnd/116494115))                              |
| Publication           | Leipzig: Breitkopf & Härtel, 1894                                                                |
| Extent                | 1 score (XVI, 183 pages)                                                                         |
| Holding institution   | Bayerische Staatsbibliothek, München                                                             |
| Shelfmark             | `2 Mus.pr. 3951-2`                                                                               |
| Persistent identifier | [urn:nbn:de:bvb:12-bsb00023111-5](https://mdz-nbn-resolving.de/urn:nbn:de:bvb:12-bsb00023111-5)  |
| Digital facsimile     | [Bayerische Staatsbibliothek](https://www.digitale-sammlungen.de/en/view/bsb00023111)            |
| IIIF manifest         | [bsb00023111](https://api.digitale-sammlungen.de/iiif/presentation/v2/bsb00023111/manifest)      |
| Facsimile license     | [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)                            |

Printed page = BSB image number − 20 (image `00027` is printed p. 7; front matter — including Hassler's 1593 portrait, Gehrmann's *Vorwort* pp. V–X, *Kritischer Commentar* pp. XI–XVI, and the 1591 title page, dedication, and *Index Sacrarum Cantionum* pp. 1–6 — occupies images `00001–00026`, and the alphabetical *Index* occupies printed p. 183, image `00203`).

## Corpus contents

Complete overview of all 48 numbered motets in DdT Band 2 (*Cantiones sacrae für 4 bis 12 Stimmen*, transcribed from Hermann Gehrmann's 1894 *Index* on BSB image `00203` and recorded in [`validation/work_catalog.json`](validation/work_catalog.json)). The status describes the complete work-level file, not the presence or edit history of its individual source pages. Printed page ranges for pending works reflect the 1894 *Index* and raw OMR system boundaries (nine printed pages — pp. 10, 42, 45, 55, 59, 68, 71, 91, and 97 — are shared between adjacent motets) and are confirmed against the facsimile upon assembly.

| Work       | Title                                                            | Voices | Printed pages | BSB images    | Measures | MEI stem                         | Status                            |
| ---------- | ---------------------------------------------------------------- | -----: | ------------: | ------------: | -------: | -------------------------------- | --------------------------------- |
| No. I      | *Beati omnes qui timent Dominum* (Prima pars)                    |      4 |           7–8 | `00027–00028` |       58 | `no01_beati_omnes`               | `ai-audited-pending-human-review` |
| No. II     | *Ecce sic benedicetur* (Secunda pars)                            |      4 |          9–10 | `00029–00030` |       45 | `no02_ecce_sic_benedicetur`      | `ai-audited-pending-human-review` |
| No. III    | *Beatus vir qui non abiit* (Prima pars)                          |      4 |         10–12 | `00030–00032` |       80 | `no03_beatus_vir`                | `ai-audited-pending-human-review` |
| No. IV     | *Et erit tanquam lignum* (Secunda pars)                          |      4 |         13–14 | `00033–00034` |       56 | `no04_et_erit_tanquam_lignum`    | `ai-audited-pending-human-review` |
| No. V      | *Beata es, virgo Maria*                                          |      4 |         15–16 | `00035–00036` |       69 | `no05_beata_es_virgo_maria`      | `ai-audited-pending-human-review` |
| No. VI     | *Angelus ad pastores ait*                                        |      4 |         17–18 | `00037–00038` |       68 | `no06_angelus_ad_pastores_ait`   | `ai-audited-pending-human-review` |
| No. VII    | *Dixit Maria ad Angelum*                                         |      4 |         19–20 | `00039–00040` |       67 | `no07_dixit_maria_ad_angelum`    | `ai-audited-pending-human-review` |
| No. VIII   | *Tu es Petrus*                                                   |      4 |         21–22 | `00041–00042` |       62 | `no08_tu_es_petrus`              | `ai-audited-pending-human-review` |
| No. IX     | *Domine Deus meus*                                               |      4 |         23–24 | `00043–00044` |       50 | `no09_domine_deus_meus`          | `ai-audited-pending-human-review` |
| No. X      | *Diligam te, Domine*                                             |      4 |         25–26 | `00045–00046` |       63 | `no10_diligam_te_domine`         | `ai-audited-pending-human-review` |
| No. XI     | *Ego sum resurrectio et vita*                                    |      4 |         27–28 | `00047–00048` |       57 | `no11_ego_sum_resurrectio`       | `ai-audited-pending-human-review` |
| No. XII    | *Inter natos mulierum*                                           |      4 |         29–30 | `00049–00050` |       57 | `no12_inter_natos_mulierum`      | `ai-audited-pending-human-review` |
| No. XIII   | *Quia vidisti me, Thoma*                                         |      4 |         31–32 | `00051–00052` |       61 | `no13_quia_vidisti_me_thoma`     | `ai-audited-pending-human-review` |
| No. XIV    | *Magnificat, V toni*                                             |      4 |         33–35 | `00053–00055` |       76 | `no14_magnificat_5_toni`         | `ai-audited-pending-human-review` |
| No. XV     | *Magnificat, VIII toni*                                          |      4 |         36–39 | `00056–00059` |       94 | `no15_magnificat_8_toni`         | `ai-audited-pending-human-review` |
| No. XVI    | *Ecce quam bonum*                                                |      5 |         40–42 | `00060–00062` |       41 | `no16_ecce_quam_bonum`           | `ai-audited-pending-human-review` |
| No. XVII   | *Nisi Dominus aedificaverit* (Prima pars)                        |      5 |         42–45 | `00062–00065` |       73 | `no17_nisi_dominus_aedificaverit` | `ai-audited-pending-human-review` |
| No. XVIII  | *Cum dederit dilectis suis* (Secunda pars)                       |      5 |         45–47 | `00065–00067` |       77 | `no18_cum_dederit_dilectis_suis` | `ai-audited-pending-human-review` |
| No. XIX    | *Domine, Dominus noster* (Prima pars)                            |      5 |         48–49 | `00068–00069` |       33 | `no19_domine_dominus_noster`     | `ai-audited-pending-human-review` |
| No. XX     | *Quid est homo?* (Secunda pars)                                  |      5 |         50–52 | `00070–00072` |       43 | `no20_quid_est_homo`             | `ai-audited-pending-human-review` |
| No. XXI    | *Expurgate vetus fermentum*                                      |      6 |         53–55 | `00073–00075` |        — | `no21_expurgate_vetus_fermentum` | `pending`                         |
| No. XXII   | *Levavi oculos meos* (Prima pars)                                |      5 |         55–57 | `00075–00077` |        — | `no22_levavi_oculos_meos`        | `pending`                         |
| No. XXIII  | *Ecce non dormitabit* (Secunda pars)                             |  5 (3) |         58–59 | `00078–00079` |        — | `no23_ecce_non_dormitabit`       | `pending`                         |
| No. XXIV   | *Dominus custodit te* (Tertia pars)                              |      5 |         59–60 | `00079–00080` |        — | `no24_dominus_custodit_te`       | `pending`                         |
| No. XXV    | *Nunc dimittis servum tuum*                                      |      5 |         61–64 | `00081–00084` |        — | `no25_nunc_dimittis`             | `pending`                         |
| No. XXVI   | *Ascendo ad Patrem meum*                                         |      5 |         65–68 | `00085–00088` |        — | `no26_ascendo_ad_patrem_meum`    | `pending`                         |
| No. XXVII  | *Cantate Domino canticum novum*                                  |      5 |         68–71 | `00088–00091` |        — | `no27_cantate_domino`            | `pending`                         |
| No. XXVIII | *Quem in coelo et in terra* (Prima pars)                         |      5 |         71–73 | `00091–00093` |        — | `no28_quem_in_coelo`             | `pending`                         |
| No. XXIX   | *Ecce enim qui a te deficiunt* (Secunda pars)                    |      5 |         74–76 | `00094–00096` |        — | `no29_ecce_enim`                 | `pending`                         |
| No. XXX    | *Verbum caro factum est*                                         |      6 |         77–79 | `00097–00099` |        — | `no30_verbum_caro_factum_est`    | `pending`                         |
| No. XXXI   | *Deus, Deus meus*                                                |      6 |         80–83 | `00100–00103` |        — | `no31_deus_deus_meus`            | `pending`                         |
| No. XXXII  | *Tribus miraculis ornatum diem*                                  |      6 |         84–87 | `00104–00107` |        — | `no32_tribus_miraculis`          | `pending`                         |
| No. XXXIII | *In convertendo Dominus captivitatem Zion* (Prima pars)          |      6 |         88–91 | `00108–00111` |        — | `no33_in_convertendo_dominus`    | `pending`                         |
| No. XXXIV  | *Converte, Domine, captivitatem nostram* (Secunda pars)          |      6 |         91–93 | `00111–00113` |        — | `no34_converte_domine`           | `pending`                         |
| No. XXXV   | *Deus noster refugium* (Prima pars)                              |      6 |         94–97 | `00114–00117` |        — | `no35_deus_noster_refugium`      | `pending`                         |
| No. XXXVI  | *Deus in medio ejus* (Secunda pars)                              |      6 |         97–99 | `00117–00119` |        — | `no36_deus_in_medio_ejus`        | `pending`                         |
| No. XXXVII | *O Altitudo divitiarum*                                          |      7 |       100–104 | `00120–00124` |        — | `no37_o_altitudo_divitiarum`     | `pending`                         |
| No. XXXVIII | *Pater noster qui es*                                           |      8 |       105–110 | `00125–00130` |        — | `no38_pater_noster`              | `pending`                         |
| No. XXXIX  | *Jubilate Deo* (Prima pars)                                      |      8 |       111–114 | `00131–00134` |        — | `no39_jubilate_deo`              | `pending`                         |
| No. XL     | *Nos autem populus ejus* (Secunda pars)                          |      8 |       115–120 | `00135–00140` |        — | `no40_nos_autem_populus_ejus`    | `pending`                         |
| No. XLI    | *Angelus Domini descendit*                                       |      8 |       121–126 | `00141–00146` |        — | `no41_angelus_domini_descendit`  | `pending`                         |
| No. XLII   | *Dum complerentur dies Pentecostes*                              |      8 |       127–131 | `00147–00151` |        — | `no42_dum_complerentur`          | `pending`                         |
| No. XLIII  | *Laudate, pueri, Dominum*                                        |      8 |       132–140 | `00152–00160` |        — | `no43_laudate_pueri_dominum`     | `pending`                         |
| No. XLIV   | *Laudate Dominum*                                                |      8 |       141–146 | `00161–00166` |        — | `no44_laudate_dominum`           | `pending`                         |
| No. XLV    | *Hodie Christus natus est*                                       |     10 |       147–152 | `00167–00172` |        — | `no45_hodie_christus_natus_est`  | `pending`                         |
| No. XLVI   | *Miserere mei, Deus*                                             |     11 |       153–164 | `00173–00184` |        — | `no46_miserere_mei_deus`         | `pending`                         |
| No. XLVII  | *Duo Seraphim clamabant*                                         |     12 |       165–172 | `00185–00192` |        — | `no47_duo_seraphim`              | `pending`                         |
| No. XLVIII | *Nuptiae factae sunt*                                            |     12 |       173–182 | `00193–00202` |        — | `no48_nuptiae_factae_sunt`       | `pending`                         |

Status terms are used as follows:

- `pending`: no complete work-level MEI has been assembled.
- `ai-audited-pending-human-review`: assembled work-level MEI verified through Pass 1 (Stage 2 vision editing, Stage 3 independent visual audit, deterministic MEI/CAMAT/Verovio gates, rest-placement optimization) and Pass 2 (Latin `<verse>`/`<syl>` text underlay transcription, independent visual/text audit, and deterministic lyric-lint gate); human score/MIDI proofreading remains pending.
- `corrected`: musical text, Latin text underlay, facsimile references, human score/MIDI proofreading against DdT 1894, and consistency checks are complete.
- `finalized`: metadata, editorial review, validation, and publication naming are complete.

The work lists in [`validation/`](validation/README.md) record the same terms in `editorial_status`, while [`validation/review_status.json`](validation/review_status.json) tracks hash-bound review tiers (currently `20` `ai-audited`). The offline-verifiable editorial provenance archive lives under [`validation/provenance/`](validation/provenance/).

## Repository contents

- [`02_hassler_cantiones_sacrae_final/`](02_hassler_cantiones_sacrae_final/) contains the combined work-level MEI editions (`*_corr.mei` while in editorial review) alongside their tracked `_consistency_report.csv` files.
- [`02_hassler_werke_erster_band_cantiones_sacrae_bsb00023111/`](02_hassler_werke_erster_band_cantiones_sacrae_bsb00023111/) preserves the page-level raw OMR `*_facs_zones.mei` files (`176` music pages, `3,307` measures, `3,336` zones; local `img/*.jpg` scans remain excluded from Git).
- [`edition.toml`](edition.toml) holds the volume configuration (edition metadata, BSB IIIF/scan prefixes, `page_offset = 20`, corpus paths, default vocal staff roles, and Stage 0 cleanup/ruler parameters).
- [`docs/mei-encoding-profile.md`](docs/mei-encoding-profile.md) documents the MEI 5.1 CMN profile, open-score vocal polyphony (4–12 staves) and MIDI setup, facsimile topology, accidental normalization, and rest-placement conventions.
- [`docs/editorial-workflow.md`](docs/editorial-workflow.md) records the Stage 0–3 closed-loop AI editorial pipeline, shared-page slicing, two-pass lyrics workflow, assembly, and review workflow.
- [`docs/editorial-policy.md`](docs/editorial-policy.md) defines source relationships (`src.ddt1894`), *Kritischer Commentar* annotations, and Gehrmann's 1894 notation conventions (*Vorwort* pp. VII–X).
- [`docs/templates/mei-header-template.xml`](docs/templates/mei-header-template.xml) is the reusable publication header skeleton.
- [`validation/`](validation/README.md) holds the DdT 1 vol. 2 validation profile (`profile.json` `0.2.0`, `rules.py`), manifests (`works.json`, `editorial-works.json`, `site-works.json`, `editorial-reports.json`, `review_status.json`), the 48-motet catalog (`work_catalog.json`), work assembly specifications (`work_specs/`), tracked sparse overrides (`zone_overrides.json`, `alignment_overrides.json`), the complete transcription of Hermann Gehrmann's 68 *Kritischer Commentar* entries (`kritische_bemerkungen.json`), the pre-registered `H5` optical-verification protocol (`benchmark_protocol.json`), and the tracked editorial provenance archive (`provenance/`).
- [`schemas/mei-CMN-5.1.rng`](schemas/mei-CMN-5.1.rng) is the pinned MEI 5.1 CMN schema for offline validation.
- [`scripts/`](scripts/) contains corpus validation and provenance tooling (`validate_corpus.py`, `refresh_editorial_reports.py`, `regenerate_accid_ges.py`, `musical_lint.py`, `export_provenance.py`, `build_review_status.py`), closed-loop AI editorial and finalization tools (`stage0_prepass.py`, `stage2_apply_and_gate.py`, `pass2_apply_and_gate.py`, `assemble_work_mei.py`, `finalize_work.py`, `publish_work.py`, `edition_cli.py`, `fix_rest_placements.py`, `gate_check.py`, `render_3pane_review.py`, `review_server.py`, `benchmark_h1_h5.py`, `ai_editorial_loop/`, `edition_pipeline/`, `workflows/`), and viewer build/check tooling (`build_site.py`, `check_site.py`, `update_verovio.py`).
- [`site/`](site/) is the web viewer (ported from `DdT_1_vol_1` and `DdT_1_vol_11`): each assembled score rendered with Verovio 6.4.1 page by page beside its BSB facsimile page, with bidirectional measure-zone links, editorial notes, and choral/keyboard MIDI playback. `python scripts/build_site.py` assembles it in `_site/` (preview with `python -m http.server -d _site`); GitHub Pages publishes it from `main` at https://egorpol.github.io/DdT_1_vol_2/ (for example [No. I, measure 1](https://egorpol.github.io/DdT_1_vol_2/#no01_beati_omnes/1), [No. II, measure 1](https://egorpol.github.io/DdT_1_vol_2/#no02_ecce_sic_benedicetur/1), [No. III, measure 1](https://egorpol.github.io/DdT_1_vol_2/#no03_beatus_vir/1), [No. IV, measure 1](https://egorpol.github.io/DdT_1_vol_2/#no04_et_erit_tanquam_lignum/1), [No. V, measure 1](https://egorpol.github.io/DdT_1_vol_2/#no05_beata_es_virgo_maria/1), [No. VI, measure 1](https://egorpol.github.io/DdT_1_vol_2/#no06_angelus_ad_pastores_ait/1), [No. VII, measure 1](https://egorpol.github.io/DdT_1_vol_2/#no07_dixit_maria_ad_angelum/1), [No. VIII, measure 1](https://egorpol.github.io/DdT_1_vol_2/#no08_tu_es_petrus/1), [No. IX, measure 1](https://egorpol.github.io/DdT_1_vol_2/#no09_domine_deus_meus/1), [No. X, measure 1](https://egorpol.github.io/DdT_1_vol_2/#no10_diligam_te_domine/1), [No. XI, measure 1](https://egorpol.github.io/DdT_1_vol_2/#no11_ego_sum_resurrectio/1), [No. XII, measure 1](https://egorpol.github.io/DdT_1_vol_2/#no12_inter_natos_mulierum/1), [No. XIII, measure 1](https://egorpol.github.io/DdT_1_vol_2/#no13_quia_vidisti_me_thoma/1), [No. XIV, measure 1](https://egorpol.github.io/DdT_1_vol_2/#no14_magnificat_5_toni/1), [No. XV, measure 1](https://egorpol.github.io/DdT_1_vol_2/#no15_magnificat_8_toni/1), [No. XVI, measure 1](https://egorpol.github.io/DdT_1_vol_2/#no16_ecce_quam_bonum/1), [No. XVII, measure 1](https://egorpol.github.io/DdT_1_vol_2/#no17_nisi_dominus_aedificaverit/1), [No. XVIII, measure 1](https://egorpol.github.io/DdT_1_vol_2/#no18_cum_dederit_dilectis_suis/1), [No. XIX, measure 1](https://egorpol.github.io/DdT_1_vol_2/#no19_domine_dominus_noster/1), or [No. XX, measure 1](https://egorpol.github.io/DdT_1_vol_2/#no20_quid_est_homo/1)). `python scripts/check_site.py _site <shot-dir>` verifies every page of every work and the MIDI player in headless Chromium (requires Playwright with Chromium, omitted from `requirements.txt` and CI; set `SITE_URL` to check the live deployed site).
- The viewer can play each work: tick **Playback** under Settings (off by default). Play starts at the pinned measure, else at the page on show; sounding notes are highlighted in the score and their measure on the facsimile, and both turn with the music. **Parts** provides mute switches, volume sliders, and sound selection per vocal staff (e.g., **Cantus**, **Mezzosopran**, **Altus**, **Tenor**, **Bariton**, **Bassus**, and polychoral choir parts) plus **All parts**, offering the encoded sound (**Choir Aahs**, GM 52), **Voice Oohs** (GM 53), **Church organ** (GM 19), **Harpsichord** (GM 6), and **Piano** (GM 0); sound choice is a remembered viewer preference only and leaves the MEI unchanged. **Tempo** scales playback from 25 % to 200 % (Space plays/pauses while Playback is enabled). Nothing loads until the first Play; player libraries (Tone.js, `@tonejs/midi`, `smplr`) and General MIDI samples (`FluidR3_GM`) load from jsDelivr on demand (Choir Aahs 2.8 MB on Play; Voice Oohs 2.8 MB, Church organ 1.7 MB, Harpsichord 1.4 MB, and Piano 1.7 MB ask before downloading). Notes are scheduled 0.3 s ahead for smooth page turns.
- [`tests/`](tests/) contains the Python `pytest` suite and Node.js player contract tests (`tests/js/*.test.mjs`).
- [`CHANGELOG.md`](CHANGELOG.md) records notable changes; [`CITATION.cff`](CITATION.cff) holds citation metadata.

Shared `_consistency_report.csv` files beside all assembled scores are tracked in Git. Refresh them together with `LC_NUMERIC=C python scripts/refresh_editorial_reports.py`; [`validation/editorial-reports.json`](validation/editorial-reports.json) records the tested input/report SHA-256 hashes, CAMAT revision, and executed checks.

## Check and inspect locally

Use Python 3.12 or newer (install libxml2's `xmllint` and `librsvg2-bin` separately, plus Node.js 20+ for JS player tests). On hosts with comma-decimal locales (e.g. `de_DE.UTF-8`), run validation and rendering with `LC_NUMERIC=C` to prevent `saxonche` from mutating C-level numeric formatting before Verovio renders:

```sh
python -m pip install -r requirements.txt
LC_NUMERIC=C python -m pytest -q tests
node --test tests/js/*.test.mjs
python3 -S scripts/edition_cli.py status
python scripts/export_provenance.py --verify-offline
LC_NUMERIC=C python scripts/validate_corpus.py --mode review --manifest validation/editorial-works.json
LC_NUMERIC=C python scripts/refresh_editorial_reports.py
LC_NUMERIC=C python scripts/build_site.py
python -m http.server -d _site
```

Additional musical, rest-placement, and local proofreading tools:

- `LC_NUMERIC=C python scripts/musical_lint.py` lists notation suspects across assembled works.
- `LC_NUMERIC=C python scripts/regenerate_accid_ges.py --check` verifies gestural accidentals against CAMAT's resolution.
- `LC_NUMERIC=C python scripts/fix_rest_placements.py 02_hassler_cantiones_sacrae_final/*.mei` checks/optimizes vertical (`@loc`) and half-bar horizontal (`@ho`) rest placement.
- `python3 -S scripts/review_server.py` serves local Review Workbench v3 pages over `localhost` with autosave and decision persistence.

## Editorial approach

This is a faithful digital edition based on DdT 1894 (`src.ddt1894`), preserving Gehrmann's 4- to 12-staff open-score vocal polyphony and original vocal clefs (`G2`, `C1`, `C2`, `C3`, `C4`, `F3`, `F4`, untransposed including *chiavette*). All 68 entries of Hermann Gehrmann's *Kritischer Commentar* (DdT pp. XI–XVI, BSB images `00015–00020`) are transcribed in [`validation/kritische_bemerkungen.json`](validation/kritische_bemerkungen.json) and attached as `<annot type="editorial" label="source-reading" source="#src.ddt1894">` notes on the corresponding passages. Because the raw OMR pages carry no text underlay, editorial work runs in two passes: Pass 1 repairs and verifies musical notation (and evaluates the pre-registered `H5` optical pitch-verification protocol on the first 20 music pages, BSB `00027–00046`), and Pass 2 adds and audits Latin `<verse>`/`<syl>` text underlay in a dedicated pass. New works are finalized and committed only after both passes are complete; finalization and CI structurally enforce non-empty underlay across every active vocal staff and zero blocking lyric errors via `validation/profile.json` (while Pass 2 visual/text audit and human review verify full textual completeness).

Following Gehrmann's *Vorwort* (pp. VII–X), cut time (`¢`) is encoded as `<meterSig count="4" unit="2" sym="cut"/>`, triple proportion (`¢3`/`3`) as `6/1` (encoding undotted 3-semibreve perfect breves and rests with `dots="1"` and an `encoding-note`), above-staff editorial *musica ficta* as `<accid accid="..." func="edit" place="above"/>`, historical *b rotundum* / *b cancellatum* cancellations as `<accid accid="n"/>`, merged final bars (*Schlussabschnitte*) with `metcon="false"` and an `encoding-note`, and full-measure silent voices as `<mRest/>`. Each measure is linked via `@facs` to a unique zone on its corresponding BSB IIIF facsimile surface. Detailed implementation rules are recorded in [`docs/editorial-policy.md`](docs/editorial-policy.md) and [`docs/mei-encoding-profile.md`](docs/mei-encoding-profile.md).

## Contributors

Each MEI header records responsibilities in `titleStmt/respStmt`. MEI encoding and validation pipeline: CAMAT; automated vision-assisted OMR repair: CAMAT AI Editorial Loop.

| Contributor   | Role                                                                 |
| ------------- | -------------------------------------------------------------------- |
| Egor Polyakov | Editorial supervision, pipeline design, assembly, metadata, and review |

## Funding

Work on this corpus is funded by the German Research Foundation (DFG), programme Library and Information Services — E-Research Technologies (LIS), grant PF 669/18-1.

## Citation

Cite this repository as a work in progress, and cite the underlying 1894 source edition separately. The same metadata are in [`CITATION.cff`](CITATION.cff); the [changelog](CHANGELOG.md) lists notable changes.

> Polyakov, Egor. *DdT 1, Vol. 2 — Hans Leo Hassler, Cantiones sacrae*. Work in progress. CAMAT Corpus Editions. https://github.com/egorpol/DdT_1_vol_2.

> Hans Leo Hassler. *Hans Leo Hasslers Werke, Erster Band: Cantiones sacrae für 4 bis 12 Stimmen*. Edited by Hermann Gehrmann. *Denkmäler deutscher Tonkunst*, first series, vol. 2. Leipzig: Breitkopf & Härtel, 1894. Digitized by the Bayerische Staatsbibliothek as `bsb00023111`.

## License

Encodings, data, and documentation are licensed under [CC BY 4.0](LICENSES/CC-BY-4.0.txt); scripts, the viewer, and the validation rules under the [MIT License](LICENSES/MIT.txt). [`LICENSE.md`](LICENSE.md) lists which applies where and records third-party terms. The unchanged official MEI schema retains its upstream Educational Community License 2.0 notice. To cite the edition, use [`CITATION.cff`](CITATION.cff).

The viewer's player loads third-party code and sounds from jsDelivr when Play is first pressed; this repository copies none of them. The viewer renders scores with [Verovio](https://github.com/rism-digital/verovio) (LGPL-3.0); the player uses [Tone.js](https://github.com/Tonejs/Tone.js), [@tonejs/midi](https://github.com/Tonejs/Midi) and [smplr](https://github.com/danigb/smplr) (MIT), and FluidR3_GM sounds by Frank Wen ([MIT](https://github.com/musescore/MuseScore/blob/main/share/sound/FluidR3Mono_License.md)), rendered as [midi-js-soundfonts](https://github.com/gleitz/midi-js-soundfonts) by Benjamin Gleitzman ([CC BY 3.0](https://creativecommons.org/licenses/by/3.0/us/)).

Third-party facsimile images are separate from the edition's licenses. The [BSB source record](https://www.digitale-sammlungen.de/en/view/bsb00023111) offers its digitization of the 1894 print under [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/), as each MEI header records. The MEI files and web viewer link to these images on the BSB IIIF server; this repository does not copy them.
