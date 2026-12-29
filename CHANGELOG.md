# Changelog

All notable changes to this digital edition are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and versioned releases follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Bootstrapped sibling CAMAT edition repository structure for DdT 1, Vol. 2
  (Hans Leo Hassler, *Cantiones sacrae für 4 bis 12 Stimmen*, ed. Hermann
  Gehrmann, Leipzig: Breitkopf & Härtel, 1894; BSB `bsb00023111`,
  `src.ddt1894`, `page_offset = 20`).
- Added `edition.toml`, pinned MEI 5.1 CMN schema (`schemas/mei-CMN-5.1.rng`),
  strict `validation/profile.json` (`0.2.0`), `validation/work_catalog.json`
  (all 48 motets `I–XLVIII`), and `validation/kritische_bemerkungen.json`
  (transcribed from Gehrmann's *Kritischer Commentar*, pp. XI–XVI).
- Ported and generalized the Band 1 Track A1–D1 closed-loop AI editorial
  pipeline, Review Workbench v3, provenance ledger, and test suite for 3–12
  staff vocal polyphony and direct `*_facs_zones.mei` facsimile zone loading.
- Added Band 2 Voice DSL `@edit` support (`<accid accid="..." func="edit" place="above"/>`),
  historical *b rotundum* / *b cancellatum* natural-cancellation policy (*Vorwort* p. IX)
  with active `vocal_out_of_gamut_accidental` lint, and scaled legible `R3` pitch labels.
- Assembled and verified **Motet No. I (`no01_beati_omnes`, *Beati omnes qui timent Dominum*, Prima pars, DdT II No. 1, pp. 7–8, BSB `00027–00028`)** Pass 1 (`58` bars, `4vv` `G2/C2/C3/C4`, `15` editorial *musica ficta*, `1` cross-page tie, `metcon="false"` final *Schlussabschnitt* `encoding-note`, `0` blocking errors, `0` `musical_lint` suspects, `0` rest collisions, full replayable provenance).
- Added `camat_v2`-compatible shared-page slicing (`--page-slice` in `scripts/stage0_prepass.py`, `page_slices` validation in `scripts/edition_pipeline/work_spec.py`, slice unit resolution in `scripts/edition_pipeline/finalize.py`, and hyphen-safe unit keys in `scripts/edition_pipeline/audit_trail.py`) plus Gehrmann's *Vorwort* p. VIII `¢3 = 6/1` triple-proportion perfect-breve guidance (`dots="1"` for 3-semibreve perfect breves/rests).
- Assembled and verified **Motet No. II (`no02_ecce_sic_benedicetur`, *Ecce sic benedicetur*, Secunda pars, DdT II No. 2, pp. 9–10, BSB `00029` + `00030` Systems 1–2)** Pass 1 (`45` bars, `4vv` `G2/C2/C3/C4`, alternating `4/2` cut time and `¢3 = 6/1` triple proportion, `6` editorial *musica ficta*, `7` slurs, `4` fermatas, `kb_01` *Kritischer Commentar* `source-reading` annotation on p. 10 m. 8 Tenor `c3`, `3` `encoding-note`s, `10/10` position-gate items verified, `0` blocking errors, `0` `musical_lint` suspects, `0` rest collisions, full replayable provenance).
- Added slice-specific structural override resolution (`_resolve_alignment_override` in `scripts/stage0_prepass.py`) so mid-page shared-page slices (such as `bsb00023111_00030_s3-4`) can declare slice-only `opening_clefs` without altering sibling slices on the same physical page.
- Assembled and verified **Motet No. III (`no03_beatus_vir`, *Beatus vir qui non abiit*, Prima pars, DdT II No. 3, pp. 10–12, BSB `00030` Systems 3–4 + `00031` + `00032`)** Pass 1 (`80` bars, `4vv` `C1/C3/C4/F4`, cut time `¢ = 4/2`, `11` editorial *musica ficta*, `58` ties including `1` cross-page Bassus `a2` tie across p. 11 m. 33 → p. 12 m. 1, `1` printed Bassus slur in p. 12 m. 22, `metcon="false"` final *Schlussabschnitt* `encoding-note`, `22/22` position-gate items verified, `0` blocking errors, `0` `musical_lint` suspects, `0` rest collisions, full replayable provenance).
- Built and verified the **Pass 2 Latin text-underlay pipeline** (`set_syl`/`clear_syl` ops in `scripts/ai_editorial_loop/op_registry.py` and `patch_ops.py` with per-op lyric conservation on non-lyric ops; pure-stdlib `scripts/ai_editorial_loop/lyric_lint.py` integrated into `gate.py`/`gate_check.py`; `<g class="verse">`/`<g class="syl">` collision exclusion in `scripts/fix_rest_placements.py`; atomic `expected_input_sha256` ledger checks and `pass2_lyrics_receipt` provenance verification in `scripts/edition_pipeline/`; and the end-to-end `scripts/pass2_apply_and_gate.py` + `scripts/workflows/pass2_work_lyrics.py` transcription and independent audit workflow).
- Completed and re-finalized **Pass 2 Latin text underlay for Motets I–III** (`1,501` syllables across `183` measures / `7` page units / `27` systems; `0` `lyric_lint` blocking errors or warnings, `0` rest collisions, `verified_replayable` provenance with verified `pass2_lyrics_receipt` artifacts):
  - **Motet No. I (`no01_beati_omnes`):** `453` Latin syllables (Psalm 127, *Beati omnes*), `pass2` status `verified`.
  - **Motet No. II (`no02_ecce_sic_benedicetur`):** `412` Latin syllables (Psalm 127, *Ecce sic benedicetur*), `pass2` status `completed_with_review`, plus a `source-reading` editorial annotation documenting Gehrmann's 1894 print omission of initial `bo-` in Tenor m. 24 (`v1a1jban_s4_l1_n1`, leaving `na Je-`).
  - **Motet No. III (`no03_beatus_vir`):** `636` Latin syllables (Psalm 1, *Beatus vir*), `pass2` status `verified`.
- Assembled and verified **Motet No. IV (`no04_et_erit_tanquam_lignum`, *Et erit tanquam lignum*, Secunda pars, DdT II No. 4, pp. 13–14, BSB `00033–00034`)** end-to-end across Pass 1 music notation and Pass 2 Latin text underlay (`56` bars, `554` Latin syllables — Vulg. Psalm 1 v. 3, `4vv` `C1/C3/C4/F4`, cut time `¢ = 4/2`, `11` editorial *musica ficta*, `19` ties including `1` cross-page Altus `f4` barline-dot tie across p. 13 m. 24 → p. 14 m. 1, `metcon="false"` final *Schlussabschnitt* `encoding-note`, `11/11` position-gate items verified, `0` blocking errors, `0` `musical_lint` suspects, `0` `lyric_lint` errors/warnings, `0` rest collisions, full replayable provenance with verified `pass2_lyrics_receipt`).
- Assembled and verified **Motet No. V (`no05_beata_es_virgo_maria`, *Beata es, virgo Maria*, DdT II No. 5, pp. 15–16, BSB `00035–00036`)** end-to-end across Pass 1 music notation and Pass 2 Latin text underlay (`69` bars, `587` Latin syllables — Vulg. Lucas 1:45 + Alleluja, `4vv` `G2/C2/C3/F3` with 1-flat `Bb` key signature, cut time `¢ = 4/2`, `15` editorial *musica ficta*, `39` ties including `1` cross-page Altus `g4` barline-dot tie across p. 15 m. 31 → p. 16 m. 1, `1` printed Tenor ligature slur in p. 16 m. 10, `kb_02` *Kritischer Commentar* `source-reading` annotation on p. 16 m. 8 Altus `a4:4` semiminima + `2` `encoding-note`s for p. 15 m. 5 Cantus blank-beat rest completion and the `metcon="false"` final *Schlussabschnitt*, `3` OMR-hallucinated stray controls removed via `work_level_ops`, `23/23` position-gate items verified, `0` blocking errors, `0` `musical_lint` suspects, `0` `lyric_lint` errors/warnings, `0` rest collisions, full replayable provenance with verified `pass2_lyrics_receipt`).
