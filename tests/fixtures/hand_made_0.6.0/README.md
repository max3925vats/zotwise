# Hand-made skill 0.6.0 record (not a real extraction)

`TEST0103.json` is an invented paper written by hand, because no real 0.6.0 output existed yet.
It is the invented 0.4.4 fixture (`../Quillfeather_et_al-2003.json`) converted to the 0.6.0
schema in `skill/paper-extract/SKILL.md`:

- concept items turned into `{name, used_as}` objects; the `used_as` phrases are invented;
- `quality.legibility` and `quality.null_count` dropped;
- `source` rewritten with the 0.6.0 keys: `skill_version` 0.6.0, `model`, a dummy `pdf_sha256`,
  `item_key` TEST0103, `extracted_at`;
- `key_parameters` converted from 0.4.4 strings to the 0.5.1 object shape;
- three invented `exhibits` added.

Every other field is the 0.4.4 fixture's content. That fixture borrows only the shape of a published
theory paper (a slow field and a fast field solved together, with a crossover in size); its subject, title,
authors, DOI, concepts, numbers, equations and references are invented and describe no real paper.
