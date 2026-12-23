# Explore

The weekly discovery run looks forward: papers new since the last run. Explore looks back, around part of your
library: the papers that cited a collection's papers over the last two years, and papers like them. It runs only
when you start it, apart from the weekly run, and every run is named, recorded and written up in its own note.

## Starting a run

```bash
zotwise discovery explore --collection "Multimodal" --estimate   # count first (asks OpenAlex, stores seed IDs); pulls nothing
zotwise discovery explore --collection "Multimodal"              # pull, score, write the note
zotwise discovery explore --recent 30                            # seeds: the last 30 days' additions
```

The seeds are the collection's papers, its sub-collections included, or the papers added to Zotero in the last
`--recent` days. Each must pass the same rule as the weekly citation and similar-paper feeds: a journal article,
still in Zotero, with a DOI, and not a Reference paper. Naming a Reference collection on purpose lifts that last
part; the run's record says so.

For each seed the run pulls:

- **citers**: works citing it in OpenAlex, published in the last `explore_years` (2; `--years N` for one run);
- **similar papers**: Semantic Scholar's and PubMed's similar papers over the same years, through findpapers.

The papers get the same cuts, enrichment and score as weekly candidates. They are stored once, with the seed and
source that brought them, and never appear in a weekly note or the weekly triage queue.

`--name` names the run (by default the collection or the days, and the date). Starting a run with the same name
continues it: a pull stopped halfway (the OpenAlex budget, a failed request) goes on from the seed it reached, and
a later run over the same seed asks only for papers newer than the last one asked. A name already taken by another
target is refused.

## Classics

A seed cited more than `explore_classics_line` (1,000) times in the window is a classic: a statistics method, a
widely used tool. Its citers would swamp the run, so they are not pulled; its similar papers still are.
`--all-citers` pulls them anyway. Classics are listed in the estimate, the run's record and the note.

## The estimate

Every run starts with an estimate: one small OpenAlex count request per seed, and up to 500 similar papers per seed
as an upper bound. It prints:

- the totals by source and in all, and how many of those would likely go to triage (the share of earlier citation
  and similar papers above the bar);
- the top 10 seeds by citers, and the totals by collection;
- the classics, and the items that could not seed, with the reason;
- ways to make it smaller: without the classics' citers, `--years 1`, `--no-citers` (similar papers only), or
  without the top seeds.

`--estimate` prints it and stops; it still stores the seeds' OpenAlex IDs and the explore tables, so only `-n`
writes nothing. Above `explore_max_papers` (3,000) a run stops after the estimate unless you pass
`--yes`.

## Triage

```bash
zotwise discovery explore triage "Multimodal 2026-12-13" --limit 200
```

Triage judges the run's papers above the bar, highest score first, with the same `paper-triage` skill as the weekly
run, in chunks of 100 papers (sessions of 25 papers each), on your subscription and under the [usage caps](automation.md). It stops at a cap (exit 3,
spending nothing), while a weekly run is in progress (at its start and before each chunk; exit 0, and it says so), or
when a scheduled run is waiting for the discovery lock; start it again to go on. A paper is never triaged twice,
whichever run or note it came from. `--route batch_api` sends it to the Batch API instead (costs money; off unless
you choose it). The subscription route is not always free: with `triage_fallback = "batch_api"` (off by default), a
real usage-limit rejection sends the rest to the Batch API, within `api_usd_cap_per_run` (or the run's `--usd-cap`)
for the whole triage run, and the start line names that cap. When that cap is spent before the run's papers are
done, the run stops (exit 3, as at a usage cap) and the rest wait for the next start.

## The note

Each run has one note, `Literature/Discovery/Explore/<name>.md`: a header with the target and options, the numbers
(seeds, papers by source, above the bar, triaged, read, still to triage, which is what `explore triage` would take now: not in the library, not cut, not in a batch still out, not failed twice), the classics, then the papers triage
would read, grouped by the seed that brought them. Every paper line has a tick box, and a ticked paper is added to
Zotero exactly as from a [weekly note](discovery.md#ticking-papers-into-zotero). The note is rewritten as triage
goes on; everything between its two marker comments is replaced, and anything you write outside them is kept, as
are the boxes you ticked. To write it again by hand from what the store holds (no network, no model), run
`zotwise discovery explore note "Multimodal 2026-12-13"` (`-n` counts the papers it would list and writes
nothing), or press Write note... beside the run in the app.

Explore teaches discovery nothing of its own. A paper you add from an explore note becomes an ordinary library
paper, and counts for learning the way every library paper does, never as a save from a note. Papers left unticked
in an explore note never count as "not wanted": only the weekly notes do that.

## Seeing the runs

```bash
zotwise discovery explore list                              # every run, with its counts
zotwise discovery explore show "Multimodal 2026-12-13"      # seed by seed
```

`zotwise discovery status` names the runs with papers still to triage, counted as the note counts them (what `explore triage` would take now); `explore list` and `show` count them the same way. The app lists the runs on its Discovery page,
with a button to open each note and one to start its triage.

## The look-back of November and December 2026

For a few weeks the weekly run's citation and similar-paper feeds reached two years back, and the papers they
brought were held out of weekly triage. `zotwise discovery explore migrate` turns them into the explore run
"Look-back, Nov to Dec 2026", rebuilding its seeds from what each paper was found through and applying, in order:
Reference seeds ignored, seeds no longer in Zotero ignored, seeds that are not journal articles ignored, classics'
citers dropped. It asks OpenAlex for one count per seed. Dropped papers stay in the store, marked with the rule.
`--dry-run` counts every seed from the store, sends nothing and writes nothing.
