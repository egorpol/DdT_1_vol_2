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
