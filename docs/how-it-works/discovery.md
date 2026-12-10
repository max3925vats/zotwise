# Discovery

Once a week (Sunday morning by default) zotwise looks for papers published since its last run, scores them
against your library, asks a model to judge the promising ones, and writes one note into your vault. You save what you want to Zotero as usual;
the next run notices and learns from it.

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
    SC -->|above the bar| TR[Triage session:<br/>close, adjacent, not]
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
| citation | OpenAlex | New works citing papers you added in the last 90 days |
| s2_similar | Semantic Scholar and PubMed, through [findpapers](https://github.com/jonatasgrosman/findpapers) | The same recent additions |
| keyword | arXiv and Semantic Scholar, through findpapers | Your query strings |

A feed that fails keeps what it fetched and the others carry on. Each run covers the days since the last good run,
with a seven-day overlap.

## Scoring

Each candidate's title and abstract is embedded with the same model as the library. The starting ("cold") score is
the mean of its five highest similarities to library papers. The bar is set from the library itself: the 5th
percentile of each library paper's score against the rest of the library, so about 95% of the papers you already
keep would clear it.

Once you have saved enough papers, a **learned score** takes over: a logistic regression (scikit-learn) on the
similarity to the library, to your extraction profiles, to papers you saved and passed over, the number of library
papers each candidate cites, and which feeds found it. Its bar keeps at least 95% of your saves above it in
cross-validation. It switches in only after two qualifying fits in a row (at least 100 positive and 100 negative
labels by weight), and `discovery_learned = "off"` keeps the cold score.

**Labels** come from what you do, not from forms: a candidate you later save to Zotero is a positive; one shown as
close or adjacent and not saved four weeks later is a weak negative. A one-time calibration note of 100 candidates
with tick boxes adds strong labels in both directions.

Optional **cuts** remove whole classes before scoring: work types discovery does not keep, sources you no longer
follow, off-list primary topics, non-English papers, notices and journal paratext (corrections, retraction notes,
covers, tables of contents), and retracted or withdrawn papers. Each is off until you turn it on, and
`zotwise discovery cuts` shows what it would remove first.

**Preprints from every feed** are looked up for a published version after enrichment, the found version merged in,
and rechecked monthly for three years; `zotwise discovery preprints published` catches up the ones stored before.

## Triage

Candidates above the bar go to the pinned `paper-triage` skill, 25 per session, with the concept pages each one
might bear on and eight of the nearest papers you saved, passed over or already have. Each gets a verdict (close,
adjacent or not), a reason of at most 25 words, and the concept pages it relates to. When torn, the skill leans
toward close. Conference abstracts, editorials, teaching material and vendor material are always "not".

Triage runs on the subscription by default; at a usage limit the rest can go to the Batch API
(`triage_fallback`), within a dollar cap per run.

## The discovery note

`Literature/Discovery/YYYY-MM-DD Discovery.md` has sections for close, adjacent, preprints (not peer reviewed),
items only your Scholar Alerts found, and anything that could not be triaged. Each item shows its title, venue, year,
first author and a DOI link, then "Why:", "Hubs:" with links to concept pages, and "Found by:". Large sections are
grouped by concept. A footer counts items per feed, how many were scored, above the bar, triaged and shown, and which
score was in use. The note has no tick boxes: to keep a paper, open its DOI link and save it with the Zotero
Connector. The next run moves saved items into an "Added to library" section.

## Catching up on the past

**backfill** fills in history at your own pace: past months of the journal, author, topic, Europe PMC and
preprint feeds, oldest first and resumable, triaged until the share of close and adjacent papers in recent batches
falls below 1%. Its results go to notes grouped by concept.

There is also `zotwise discovery backlog`, a one-time catch-up tool for old Scholar Alert emails. It is still in
development.

```bash
zotwise discovery status          # library vectors, candidates, the score in use
zotwise discovery run --plan      # the requests a run would make; sends none
zotwise discovery cuts            # what each cut removes
zotwise discovery labels sync     # labels from your saves and ticks
zotwise discovery feeds           # yield per feed, and pruning proposals
```
