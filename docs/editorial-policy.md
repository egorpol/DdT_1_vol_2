# Editorial Policy — DdT 1, Vol. 2 (Hassler, *Cantiones sacrae*)

- **Base text (`src.ddt1894`):** Faithful encoding of Hermann Gehrmann's 1894 *Denkmäler deutscher Tonkunst* vol. 2 edition (`bsb00023111`), *Hans Leo Hasslers Werke, Erster Band: Cantiones sacrae für 4 bis 12 Stimmen* (Leipzig: Breitkopf & Härtel, 1894), based on the Augsburg/Nuremberg prints of 1591, 1597, and 1607.
- **Critical remarks (*Kritischer Commentar*):** Gehrmann's critical remarks (`bsb00023111_00015`–`00020`, printed pp. XI–XVI, transcribed in `validation/kritische_bemerkungen.json`) are attached as `<annot type="editorial" label="source-reading" source="#src.ddt1894" ...>` notes documenting variants across 1591/1597/1607 and *Florilegium Portense* without silently altering the printed 1894 score unless explicitly documented as a `source-supported-emendation`.
- **Two-pass Latin lyrics policy:** Raw OMR pages contain `0` `<syl>`/`<verse>` tags.
  - **Pass 1 (Music notation & `H5` validation):** Correct pitches, rhythms, clefs (`G2`, `C1`, `C2`, `C3`, `C4`, `F3`, `F4`), key signatures, time signatures, ties, and written/editorial accidentals, preserving any existing `<verse>`/`<syl>` tags.
  - **Pass 2 (Latin text underlay):** Encode Latin `<verse>`/`<syl>` underlay faithfully against Gehrmann's 1894 edition (following his Zarlino rules summarized in *Vorwort* pp. IX–X) in a dedicated pass.
- **Notation conventions (*Vorwort* pp. VII–X):**
  - Cut time (`¢` with breve measures / *Abschnitte*) uses `<meterSig count="4" unit="2" sym="cut"/>` (never `form="sym"`).
  - Triple proportion (`¢3` or `3`) encodes the printed bar capacity (`3/1` or `6/1` / `6/2` per print, documented with an `encoding-note` where needed).
  - Editorial *musica ficta* accidentals printed in small type above the staff apply for the entire bar (*Abschnitt*, *Vorwort* p. IX). Use Voice DSL `@edit` (e.g. `f#5:2@edit`) to encode `<accid accid="..." func="edit" place="above"/>`. Bare accidentals in Voice DSL represent glyphs printed inline before the notehead.
  - Gehrmann's *Vorwort* p. IX describes ♭ (*b rotundum*) cancelling a prior sharp (F♯ → F♮, C♯ → C♮, G♯ → G♮), including cautionary cancellation across bars or voices. The ♯ (*b cancellatum*) cancels a prior flat (B♭ → B♮, E♭ → E♮), including B♭ from a `1f` key signature. Encode these cancellations as `<accid accid="n"/>` inline or `<accid accid="n" func="edit" place="above"/>` above the staff.
  - `@accid.ges` is strictly derived from written notation by `scripts/regenerate_accid_ges.py`. Supply accidental semantics in the written encoding.
  - Merged final bars (*Schlussabschnitte*, *Vorwort* p. VIII) where a final longa is combined with preceding notes or barlines cease after the first voice reaches its final note carry `metcon="false"` and an `encoding-note` where duration differs from the governing meter.
  - Full-measure silent voices use `<mRest/>`.
  - Original vocal clefs (`G2`, `C1`, `C2`, `C3`, `C4`, `F3`, `F4`) are preserved without modern transposition (*Vorwort* p. XV explicitly notes *chiavette* in polychoral motets do not imply downward transposition).
- **Responsibility:** AI-assisted OMR repair and human verification are tracked separately in `<respStmt>` and `<revisionDesc>`.
