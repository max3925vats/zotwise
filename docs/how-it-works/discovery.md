# Discovery

Once a week (Sunday morning by default) zotwise looks for papers published since its last run, scores them
against your library, asks a model to judge the promising ones, and writes one note into your vault. You tick the
papers you want (or save them to Zotero as usual); the next run adds the ticked ones, notices the saves and learns
from them.

```mermaid
flowchart TD
    subgraph Feeds
        J[Journals<br/>Crossref]
        AU[Followed authors<br/>OpenAlex]
        TO[Library topics<br/>OpenAlex]
        EP[Queries<br/>Europe PMC]
        PP[Preprints<br/>ChemRxiv, bioRxiv]
        SA[Scholar Alerts<br/>IMAP, read only]
        RE[Recommendations<br/>Semantic Scholar]
        CI[Citing recent additions<br/>OpenAlex]
        SI[Similar to recent additions<br/>Semantic Scholar, PubMed]
        KW[Keyword search<br/>arXiv, Semantic Scholar]
    end
    Feeds --> ST[(Candidates,<br/>merged by DOI<br/>or title + author)]
    ST --> EN[Enrich through OpenAlex:<br/>abstract, topic, language]
    EN --> SC[Score against<br/>the library]
    SC -->|above the bar| TR[Triage session:<br/>read or not]
    TR --> NO[Discovery note]
    NO -->|you save some to Zotero| LB[Labels]
    LB --> SC
```

## Feeds

| Feed | Source | What seeds it |
|---|---|---|
| journal | Crossref works by registration date | A hand-edited list of journals |
| author | OpenAlex | Authors you follow (confirmed by hand) |
| topic | OpenAlex | Topics where your library is dense: at least 5 library papers, and at least 2 per 1,000 of the topic's works last year |
| europepmc | Europe PMC | Your own query strings |
| preprint | Crossref posted content | ChemRxiv and bioRxiv |
| scholar_alert | Your Google Scholar Alert emails | Read over IMAP with read-only commands only: nothing is marked read, moved or deleted. Each listing's paper is found from its link first (a DOI or an identifier such as a PubMed ID), then by title; patents, talks, theses and retracted papers are skipped, a preprint becomes its published version when there is one, and a match whose title and first author both disagree is left unmatched as doubtful |
| s2_recs | Semantic Scholar recommendations | Your 100 most recent saves as positives, recent "not" ticks as negatives |
| citation | OpenAlex | New works citing papers you added in the last 90 days (journal articles with a DOI, not Reference papers) |
| s2_similar | Semantic Scholar and PubMed, through [findpapers](https://github.com/jonatasgrosman/findpapers) | The same recent additions |
| keyword | arXiv and Semantic Scholar, through findpapers | Your query strings |

A feed that fails keeps what it fetched and the others carry on. Each run covers the days since the last good run
(one where every feed finished, or a partial one where only some failed), with a seven-day overlap, and asks only
for papers new in that window. Each dated feed (journals, authors, Scholar alerts, Europe PMC, preprints, topics,
keywords) also keeps the day it was collected through and is asked from that day less the overlap, so a feed that
failed keeps its older day and the next run asks it again for what it missed, while the window moves on for the
rest: the citation and similar-paper feeds start
at the window's first day rather than reaching back years. To go back in time around part of your library, start
an [explore run](explore.md) instead. While the run works, each feed prints one line as it finishes (items, new, requests, time), and the
preprint lookup and the enrichment print a line every 100 papers or 5 minutes with their requests per service and
the time left.

### Reference collections

Papers you keep only to learn from (a bulk import of a textbook's references, a teaching set) would pull discovery
toward them. Name their Zotero collections in `discovery_reference_collections`: they stay in the vault and in ask,
and still count as in the library, but discovery never uses them as seeds, library vectors, triage examples or save
labels. When a day brings more than `discovery_bulk_import_warn` (50) new items outside those collections, the
weekly note's footer says so, naming the collection most of them went to, so you can move them if they are for
learning only.

## Scoring

Each candidate's title and abstract is embedded with the same model as the library. The starting ("cold") score is
the mean of its five highest similarities to library papers. The bar is set from the library itself: the 5th
percentile of each library paper's score against the rest of the library, so about 95% of the papers you already
keep would clear it.

Once you have saved enough papers, a **learned score** takes over: a logistic regression (scikit-learn) on the
similarity to the library, to your extraction profiles, to papers you saved and passed over, the number of library
papers each candidate cites, and which feeds found it. Its bar keeps at least 95% of your saves above it in
cross-validation. It switches in only after two qualifying fits in a row (at least 100 positive and 100 negative
labels by weight), and `discovery_learned = "off"` keeps the cold score. A refit on the same day gets its own id,
so it never replaces the fit in use. `zotwise discovery fit` previews a fit by hand: with `--no-enrich`, or below
100 and 100, it only reports and writes nothing.

**Labels** come from what you do, not from forms: a candidate you later save to Zotero is a positive; one shown as
read and not saved four weeks later is a weak negative. A paper saved only into a Reference collection is
neutral: no positive, and an earlier weak negative is dropped; once it moves into another collection (out of
Pending Imports, say) it counts as a save. A one-time calibration note of 100 candidates
with tick boxes adds strong labels in both directions.

Optional **cuts** remove whole classes before scoring: work types discovery does not keep, sources you no longer
follow, off-list primary topics, non-English papers, notices and journal paratext (corrections, retraction notes,
covers, tables of contents), and retracted or withdrawn papers. Each is off until you turn it on, and
`zotwise discovery cuts` shows what it would remove first. One of them, `no_identifier`, removes candidates with no
DOI, arXiv ID, PubMed or PMC ID, or ISBN (and no alert link that gives one); `discovery cuts -v` shows how many each
feed would lose and the top 20.

**Preprints from every feed** are looked up for a published version after enrichment, the found version merged in,
and rechecked monthly for three years; `zotwise discovery preprints published` catches up the ones stored before.
A preprint held for an explore run passes its hold to the published version, unless the weekly feeds found the
published version themselves: then it is a new paper to the weekly run and due in its triage.

## Store upkeep

The store keeps every paper it has seen, so a feed that returns one never brings it back as new. It does not keep
everything about each one. `zotwise discovery tidy` runs at the end of every real discovery run, after the note. It
never runs in a collect-only night or a dry run, and a tidy that fails is one line in the run's report, never a
failed run. It does four things, in order:

1. **Retired scores.** It deletes score rows under versions nothing reads any more. Kept: the cold score in use, the
   learned score in use, the newest learned fit, and any version an explore, backlog or backfill run still reads.
2. **One copy of each match record.** The rematch cache's copy is cleared where it equals the listing's own record,
   and every reader then uses the listing's copy.
3. **Parsed raw alerts.** A cached alert email parsed at the current parser version is deleted `alerts_raw_keep_days`
   (30) after it was fetched. The originals stay in your mailboxes, and `zotwise discovery alerts fetch --again
   --since D --until D` brings back a range for a re-parse.
4. **Seen records.** A paper first seen more than `discovery_slim_after_days` (183) ago becomes a seen record when
   all of these hold: it is below the bar, it is not in your library, it was never triaged, labelled, shown in a
   note or ticked, and it is not in a pending batch. It keeps its identifiers, title, dates, sightings and one score.
   It loses its abstract, authors, venue and its vector.

A seen record stays out of the way. A feed that returns it only records the sighting: it is never enriched, scored,
looked up for a published version, counted in the centering means, or queued for weekly, backlog, backfill or
explore triage. The one exception is a new weekly Scholar Alert. Its paper gets its full record back from OpenAlex,
is scored again and is due like any alert paper.

The space freed stays inside the files until `zotwise discovery compact`, which rewrites them (SQLite `VACUUM`). Run
compact by hand when no run is due for an hour, with free disk at least the size of the larger file. The tidy's
summary suggests compact when more than 200 MB is free, and the app has a Compact task. In December 2026 the
first tidy and compact took the store from 1.52 to 1.19 GB. Once papers start to age into seen records (from late
May 2027), the store, the embedding cache and the raw alerts together should fall from about 3.0 GB to about 1.2 GB.

## Triage

Candidates above the bar go to the pinned `paper-triage` skill, 25 per session, with the concept pages each one
might bear on and eight of the nearest papers you saved, passed over or already have. Each gets a verdict (read or
not), a reason of at most 25 words, and the concept pages it relates to. When torn, the skill leans toward read.
Conference abstracts, editorials, teaching material and vendor material are always "not". Verdicts from the older
three-way skill stand: close counts as read, adjacent as not.

Triage runs on the subscription by default and never touches the Batch API unless you turn `triage_fallback` on
(`"batch_api"`; off by default). Turned on, after a real usage-limit rejection (not a usage cap) the rest goes to the
Batch API within `api_usd_cap_per_run`, in a hand run and in the scheduled discovery run alike. A usage cap never
falls back: the scheduled run waits at the 5-hour cap and skips triage at the weekly one, and a run by hand,
`discovery triage` included, stops with exit 3 and spends nothing (then run `discovery triage` and `discovery note`
later). A Batch API run checks its batch every `api_batch_poll_minutes`
(5; `--poll-minutes N` for one run).

## The discovery note

`Literature/Discovery/YYYY-MM-DD Discovery.md` has sections for Read, preprints (not peer reviewed), items only your
Scholar Alerts found, and anything that could not be triaged. Each item shows its title, venue, year, first author
and a DOI link, then "Why:", "Hubs:" with links to concept pages, and "Found by:". Read is ordered by how many
concept pages a paper bears on, then by how many library papers it cites, then by score; large sections are grouped
by concept. After them comes a collapsed list of the highest-scored papers triage passed over since the last note
(`discovery_note_top_not`, 20), in case it missed one. A footer counts items per feed, how many were scored, above
the bar, triaged and shown, which score was in use, and any bulk import. The next run moves papers you saved into
an "Added to library" section.

`zotwise discovery note` writes the same note by hand, from the verdicts already stored. Its papers may have been
collected and triaged after the last discovery run, so its footer, headed "These papers" rather than "This run",
counts the papers it lists (per feed, scored, above the bar, triaged and shown), the days they were first found and
the score version they are shown under. It is recorded as the last discovery run's note, so `discovery status`, the control status and the app name it.

### Ticking papers into Zotero

Every paper line starts with a tick box. Tick the ones you want, and the next discovery or weekly run (or `zotwise
discovery add-ticked`, or the app's "Add ticked papers" button) adds each to the `discovery_add_collection`
collection in Zotero ("zotwise discovery", created when missing), with its title, authors, journal, date, abstract
and DOI, plus volume, issue, pages and ISSN from Crossref when it answers. A paper already in Zotero (by DOI, by
title and first author, or as its preprint or published twin) is not added twice. The line then reads "added to
Zotero, YYYY-MM-DD" or "already in Zotero", and the box stays ticked. A tick on a preprint adds its published version
once zotwise knows of one, also when the note was written before. The new items have no PDF yet: the next note
lists them with a reminder to select the collection in Zotero, right-click and choose "Find Available PDFs".
[Explore notes](explore.md#the-note) and the [backlog and backfill notes](#backlog-and-backfill-notes) work the same
way, and `zotwise discovery add-ticked --list NAME` adds the
ticked papers of an imported reading list (it says how many and asks first).

You can type your own words on a paper's line: only zotwise's exact text, right after the line's hidden tag or at its
end, counts as handled. The run and its dry run (`-n`) name the ticked lines they leave alone, by note and title: a
paper that cannot be found (its tag and DOI link match no one stored paper), a line whose hidden tag is gone, and a
mark typed by hand on a paper that is not in Zotero. To have such a paper added, save it from its DOI link, or take the
typed mark off. The terminal shows the first few and the run log all of them; the weekly run's note and the app give the
count.

This is the one place zotwise writes to Zotero, and only through Zotero's local API: it creates items and that one
collection, never changes or deletes anything, and never uses the web API. It needs a Zotero that takes local writes
and a key: run `zotwise zotero authorize` once and choose Always Allow in the dialog Zotero shows; the key goes into
the macOS Keychain. `zotwise doctor` checks both, notes when the collection sits inside a Reference collection, and
warns when it is outside `scope_collections`. Such a collection (Pending Imports, say) is an inbox: once a paper's
PDF arrives, move the paper out of it into a collection of your own. Copying it is not enough: a paper in any
Reference collection stays a Reference paper whatever else it is in, so discovery would never learn from it. If Zotero is closed, the command opens it and waits; if it does not answer, the ticks
wait for the next run. Empty `discovery_add_collection` turns this off.

### Backlog and backfill notes

Papers that backlog or backfill triage called read are listed by concept page, one note per concept in
`Literature/Discovery/Backlog/` and `Literature/Discovery/Backfill/`, newest year first. Every paper line starts with a
tick box that works as in a weekly note; saving a paper from its DOI link with the Zotero Connector works too. The
calibration notes and the note of published versions of library preprints stand in the same folder and are never read
for ticks.

`Literature/Discovery/Backlog.md` (and `Backfill.md`) is the index: under each area of the concept map, the concepts
with papers left, the most unticked first, each with how many are unticked and how many are ticked and waiting to be
added. Notes with nothing left are one closing count. zotwise refreshes it whenever it writes these notes or reads
their ticks, so a box you tick shows there after the next run or `add-ticked`; the time it was last counted anew stands
at its top. Write what you like above or below its marker comments: it stays.

Notes from before the boxes get them once with `zotwise discovery backlog notes --add-boxes` (`backfill notes
--add-boxes` for the others). `-n` gives the counts per note and writes nothing. Only the start of each listed paper's
line changes, your own words stay, and the notes are copied to `data/discovery/note-backups/` first. A line whose
bullet or hidden tag you took off gets no box; the output counts those.

A paper you leave unticked in these notes never counts as one you did not want: thousands can be listed in one
evening. Only a weekly note's listing does, 28 days after that note. A paper you save from them counts like any other.

## Reading a run and `discovery status`

A run's outcome comes in three parts, because they finish hours apart: the feeds, the triage and the note. The run
prints it as its last line, and `discovery status`, the control status, the app and the notification show the same
words, for example `feeds ok · triage stopped at 72 of 310 (5-hour cap) · no note`. "feeds ok" alone never means the
whole run finished. The next run's window moves once the feeds finish, whatever happens to triage and the note: the
fetched papers are stored, and what triage did not reach stays due. A run where some feeds fail and the others
finish is partial, a good run: its feeds part reads `feeds partial (europepmc failed)`, the window moves, triage and
the note go on, and it exits 0. The failed feed keeps its own collected-through day, so the next run asks it from
there and nothing it missed is lost. Only a run where every feed it asked failed reads `feeds failed (...)`, leaves
the window where it was and exits 1. A feed that fails two runs in a row (nightly or weekly) sends one
notification naming it and the day it is collected through. A run that stops before its note says what to run next
(`zotwise discovery triage`, then `zotwise discovery note`) and whether the window moved: after every feed failed it
did not, and the next run fetches that time again. A scheduled run that waited for the 5-hour window
and then cannot take its locks back (another run kept one past the lock wait, up to 2 hours per lock, so up to 4
hours for the two) stops the same way, with exit 5, its triage so far recorded and no note; when its feeds finished,
the notification says "Discovery run stopped: could not take the locks back" and what to run next (after a failed feed
it reports the run as failed, naming the feed and the stop). While it waits for those locks the screens show it running, not stopped. The notification names the note
the run itself wrote (or says "no note") and counts its sections: read, preprints, Scholar Alerts when there are
any, could not triage, and the papers added to the library.

A run writes its record as it starts, so while it is still fetching its feeds `discovery status`, the control
status and the app name it: `feeds running · triage not started · no note`, not the run before.
A run that dies before its feeds finish (a crash, a stop, a restart) then reads
`stopped before the feeds finished · triage not started · no note` on every screen; its window did not move, so the
next run fetches that time again. The status also gives the labels by kind
(for example `Labels: neg unsaved 210, pos tick 12, pos zotero_save 48`), and under the cuts that are on, the papers
they remove as "no longer scored or triaged" (scores and verdicts given before a cut was turned on stay stored).
`discovery backfill status` counts per feed the months done, those that failed and, apart, those `--redo-month`
cleared that wait to be fetched again.

`discovery status` counts the weekly queue on one line, "Due for weekly triage", with the same query triage uses, so
every screen agrees. Papers outside that queue each have a line of their own and are never in it:

- **Held out of weekly triage**: the papers the weekly run's old two-year look-back pulled in. `explore migrate`
  made them one explore run, which the line names; they stay held so they never come back into weekly triage.
- **Explore only**: papers outside the library that only explore runs found, less those a cut that is on removes.
  Each explore run triages its own. The control status and the app count both of these the same way.
- **Backlog and backfill candidates**: papers outside the library that only the Scholar Alert backlog or the
  backfill found, less those a cut that is on removes, scored under the bar in use; the backfill line counts its
  own papers the same way.

Every "above the bar" on the screen means the bar in use (the learned score once it is on), as triage uses it. The
model heading says which: "Cold model ... (in use)" with its two bars, or "Learned model ... (in use, on the cold
model ...)" with its bar, and the counts under it use that same bar. When the stored cold bar was computed for an
earlier set of library vectors, a line says so and that the next run or `discovery score` computes it for the current
set. When the weekly queue cannot be told because the `paper-triage` skill is not pinned, the due line reads "unknown
(no pinned paper-triage skill: ...)". In the preprint pass line, a merge held back by a Batch API request still out
counts as "merges deferred", not as merged into a stored candidate. The Scholar Alert rematch report counts the
candidates in a Batch API request still out as kept, not as losing all their sightings. The run check
(`discovery run -n`) also probes arXiv and PubMed when the keyword or s2_similar feed is on; a failure there is a
warning, never a stop. The first line dates the Zotero snapshot the library counts read; the feed counts are sightings across every run, so a
paper found by two feeds counts in both; and the unscored count says how many of those papers the weekly run never
scores (backlog, backfill or explore only) and how many it will.

## Catching up on the past

**Explore** goes back around a collection or your recent additions: their citers over the last two years and papers
like them, each run with an estimate first, its own note and its own triage. See [Explore](explore.md).

**backfill** fills in history at your own pace: past months of the journal, author, topic, Europe PMC and
preprint feeds, oldest first and resumable, triaged until the share of read papers in recent batches
falls below 1%. Its results go to notes grouped by concept. It keeps the cold score: a window is triaged under the
score version it was ranked under (the version that scores the most of its papers still in play, that is not in your
library and not cut), so a refit of the cold score never stalls it, and `backfill rank` run again moves it to the
newest version, however many of its papers you have saved since. A paper in a window with no score under its version
(one fetched after the last rank) waits for the next `backfill rank` (`backlog rank` for the alerts backlog): triage,
`backfill status` and `backlog status` say how many wait, on every window, and the window is not done while any do,
not even when its recall check passes (the check waits too, and once the rank has run, any waiting paper it puts above
the stop point is triaged before the window ends). The stop point is kept as a place in the window's ranking, the
share of its papers ranked above it, not as a score: scores from two versions are not on one scale, so after a
re-rank the papers still to triage are compared by their rank under the new version. A paper an enriching rank tried and could not score (it
has no title to embed) is not waited for (a rank with `--no-enrich` only counts such papers, as "not scored"; the
next rank with enrichment marks them): it is never triaged, the window finishes without it, and triage's result,
`backfill status`, `backlog status`, the notes line after triage and a "Could not be scored" line at the top of the
`Other` note count it as "could not be scored". If such a paper later gains a title or abstract, it waits for the
next rank again. The spend of a resumed Batch API batch whose model has no price in zotwise's price table is counted
at the dearest known price, so a cap may stop a little early but is never passed.

There is also `zotwise discovery backlog`, a one-time catch-up tool for old Scholar Alert emails. It is still in
development.

```bash
zotwise discovery status          # the queue, the last run in parts, the score in use
zotwise discovery run --plan      # the requests a run would make; sends none
zotwise discovery cuts            # what each cut removes
zotwise discovery labels sync     # labels from your saves and ticks
zotwise discovery feeds           # yield per feed, and pruning proposals
```
