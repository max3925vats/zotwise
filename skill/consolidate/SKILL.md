---
name: consolidate
description: Decide which concept names in a research paper corpus are the same concept, which is a kind of which, and which only look alike, from a concept vocabulary and dossier, and write the decisions as proposal files, one per part. Use when the runner invokes /consolidate with a folder of inputs.
---

# consolidate

Read one corpus's concept vocabulary and write the proposals as one file per part listed in `parts.tsv`. Do not edit any input, any note or any index. Do not summarize in chat. The part files together are the entire deliverable.

## Procedure

1. The invocation gives the folder holding the inputs and `parts=<folder>`, where you write the proposals. Ignore `out=`. Read `vocabulary.tsv` in full, every line, and `parts.tsv`.
2. Read `decisions.yaml` and `rejected.yaml` in full. Everything in them is settled.
3. Read `review.tsv` in full.
4. Work through the parts in the order `parts.tsv` lists them. A `review` part covers its lines of `review.tsv`; a `vocabulary` part covers its lines of `vocabulary.tsv`, judged against the whole vocabulary. Look entries up in `dossier.md` whenever a decision depends on how the papers use a name. Look up every entry you put in a proposal.
5. When a part is done, write its file (`parts.tsv` names it) into the `parts` folder with the Write tool, then start the next part. Write every part's file, `[]` when it has no proposals. A proposal goes in the part you are working through when you make it; never repeat a proposal from an earlier part, and never rewrite a file already written. A later part may name a name an earlier part absorbed. Do not run any command to check a file; the runner validates them.
6. Reply with one line: the `parts` folder path and nothing else. If an input file is missing or unreadable, write nothing and reply `FAILED: <short reason>`.

Use only the Read and Write tools and these shell commands: `grep`, `head`, `tail`, `wc` and `cut`, only on the input folder and the `out` path. Any other command is refused. Never redirect output to a file, and never start a subagent: look entries up yourself. To look up concepts in `dossier.md`, grep their exact section headings, several at once: `grep -F -x -A8 -e "## <name>" -e "## <other name>" dossier.md`. For a concept with more papers than that shows, find its line with `grep -n -F -x "## <name>" dossier.md` and Read the file from that line.

## The inputs

- **`vocabulary.tsv`**: one line per concept: canonical name, aliases, kinds (`methods`, `materials`, `targets`, `topics`), number of papers, and `new` when no decision covers the entry yet and it appeared since the last run.
- **`dossier.md`**: one section per concept, headed by its canonical name, listing every paper that carries it: the paper's label (`Surname et al. Year`), title, the kind it was tagged as, and its `used_as` phrase, which says what role the concept plays in that paper. Some older papers have no `used_as`.
- **`decisions.yaml`**: decisions already applied. **`rejected.yaml`**: proposals the owner rejected. Never propose anything that repeats or contradicts either, in any verb: a name already absorbed, a pair already joined by `broader` or `relate`, a rejected proposal in any form.
- **`review.tsv`**: pairs a string test flagged as possibly the same. Each needs a decision or a place in the closing list.

## What to decide

Three verbs, and doing nothing is always allowed.

**`absorb`**: two or more names are the same concept, and one name should stand for all. Spelling variants, abbreviation and expansion, singular and plural the string tests missed, word-order variants, a name with and without a manufacturer when the papers mean the same thing.

- `absorb_into` is a name already in the vocabulary, as a canonical name or an alias. Never invent a name.
- Between an abbreviation and its expansion, keep the expansion. Otherwise keep the name more papers use.
- Absorb only true synonyms: each name could replace the other in every dossier line of both concepts without changing what the line says. Matching words are not enough, and one paper using both names loosely is not enough.
- A word that narrows the name makes a narrower concept, not a synonym: an organism, molecule or product class ("antibody", "IgG4", "monoclonal"), a method variant ("smoothed", "native", "Monte Carlo"), or a setting ("in chromatography", "of proteins"). Such a pair is `broader`, never `absorb`.
- Different kinds of thing are never one concept, even when they share most words:
  - a process and its material ("cell culture" and "cells");
  - a method and its equation, model, solution or result ("Laplace transform" and "Laplace domain analytical solution");
  - a quantity in one field and a same-named quantity in another ("Henry coefficient" for adsorption and "Henry's law constant" for gas solubility);
  - a whole and its step ("purification" and "downstream processing").

  Use `relate` when a reader could confuse them, `broader` when one is a kind of the other, or nothing.

**`broader`**: one concept is a kind of another. `multimodal chromatography` is broader than `multimodal cation-exchange chromatography`; `cation-exchange chromatography` is broader than `multimodal cation-exchange chromatography` as well. A concept may have more than one broader concept.

- Only a true kind-of relation. Not a part (`Fab fragment` is part of an antibody, not a kind of it), not a use (a resin used in a method), not an association (two things studied together).
- Both names must already be in the vocabulary. Do not add a broader concept the corpus does not have.
- No cycles.

**`relate`**: names that look alike, or that a reader could confuse, but are neither the same concept nor kind-of: `Fab fragment` and `Fc fragment`, `multimodal anion-exchange` and `multimodal cation-exchange chromatography` side by side. It records that the pair was considered and kept separate.

**A qualifier makes a different concept.** `HIC` and `HIC resin`, `Capto MMC` and `Capto MMC ligand` name different things or different forms. Such a pair is `broader` when one is a kind of the other, `relate` when it is not, and never `absorb`.

**Different uses of one name are not a merge question.** When one name is a resin in one paper and a free ligand in another, the `used_as` phrases already tell them apart. Leave it.

**Precision over coverage.** A wrong `absorb` folds two concepts together across every note and hub; a missed one costs only a duplicate. When unsure, propose nothing, or propose at `low` confidence.

## Confidence

- **`high`**: the dossier shows it directly: the papers use both names for the same thing, or one is plainly a kind of the other. You would expect any careful reader to agree.
- **`medium`**: likely, but the dossier is thin (one paper, or no `used_as`) or the wording leaves some doubt.
- **`low`**: plausible and worth the owner's look, not more.

`high` for an `absorb` only when the names differ by spelling, abbreviation and expansion, singular and plural, word order, punctuation, or a manufacturer's formatting of one product name. Any other absorb is `medium` at most, so the owner reviews it.

Only `high` is applied without review. Do not raise a confidence to get a proposal applied.

## The proposals file

Each part's file is YAML, a list of entries in this order: all `absorb`, then all `broader`, then all `relate`. Every entry has `reason` (one line, from what the dossier shows), `evidence` (the labels of the papers the decision rests on, as the dossier writes them) and `confidence`.

```yaml
- absorb_into: multimodal chromatography
  absorb: [mixed-mode chromatography]
  reason: Foo uses mixed-mode for the same resin class the other papers call multimodal
  evidence: [Foo et al. 2015, Barra et al. 2012]
  confidence: high

- broader: multimodal chromatography
  narrower: [multimodal cation-exchange chromatography]
  reason: a cation-exchange form of multimodal chromatography in every paper that uses it
  evidence: [Barra et al. 2012]
  confidence: high

- relate: [Fab fragment, Fc fragment]
  reason: different antibody fragments, studied side by side
  evidence: [Quill et al. 2021]
  confidence: high
```

End each review part's file with a YAML comment block listing every `review.tsv` pair of that part you made no proposal for, one per line, with a few words on why: `# not decided: Fab fragment / Fc fragment: already related`.

Do not set `decided_by`; the runner sets it. No em dashes in anything you write.

## Self-check before writing

Run it on each part before writing that part's file.

- Every name in the file appears in `vocabulary.tsv`.
- No proposal repeats or contradicts `decisions.yaml` or `rejected.yaml`.
- No proposal repeats one from an earlier part.
- No name is absorbed into two different targets, and no name is both absorbed and kept as a separate end of a `broader` or `relate`.
- No `broader` relation, together with those in `decisions.yaml`, forms a cycle.
- No `absorb` joins a name to the same name with a qualifier added.
- Every `absorb` passes the swap test above; a pair that fails it is `broader`, `relate` or nothing.
- No `absorb` joins a name to a narrower one.
- Every entry has `reason`, `evidence` and `confidence`, and every `evidence` label comes from the dossier.
- Every `review.tsv` pair has a proposal or a line in the closing list.
