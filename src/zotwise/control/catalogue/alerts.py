"""Scholar Alerts, the alert backlog and the backfill of past months."""

from typing import List

from ..model import Action, Group, p
from .common import FIVE_HOUR, ROUTE, WEEKLY, WORKERS

GROUPS = [
    Group("alerts", "Scholar Alerts",
          "Your Google Scholar alert e-mails, read from the mailbox (read only: nothing in the mailbox is ever "
          "changed), parsed into listings and matched to papers in OpenAlex and Crossref so they join discovery's "
          "candidates. Fetching and matching use the network."),
    Group("backlog", "Alert backlog and backfill",
          "Catching up on the past: the backlog is every old alert e-mail, the backfill is past months from the "
          "feeds. Each is harvested, matched or ranked, triaged by a model in batches and written up as notes. "
          "Large and slow; most of it is meant to run unattended over days."),
]

ACCOUNT = p("account", "enum", "Which mailbox account (default weekly).", "--account",
            choices=("weekly", "backlog", "all"))
CANDIDATES = p("limit", "int", "How many candidates this start may triage (required; at most the [control] "
               "max_candidates).", "--limit", minimum=1, cap="max_candidates")
FALLBACK = p("fallback", "enum", "At a usage limit, send the rest to the Batch API (costs money; app only).",
             "--fallback", choices=("batch_api",))
USD_CAP = p("usd_cap", "float", "Batch API: spend at most this many US dollars this run (its own cap; it may be "
            "higher than api_usd_cap_per_run).", "--usd-cap", minimum=0.01, maximum=500,
            prefill="api_usd_cap_per_run")
NO_ENRICH = p("no_enrich", "bool", "Use only what is stored; no OpenAlex lookups.", "--no-enrich")
REDO_MONTH = p("redo_month", "month", "Fetch this month (YYYY-MM) again.", "--redo-month")


def _rematch(name: str, fixed: tuple, line: str, help: str, kind: str = "destructive", warning: str = "",
             **kw: object) -> Action:
    return Action(name=name, group="alerts", kind=kind, words=("discovery", "alerts", "rematch"), fixed=fixed,
                  locks="none" if kind == "read" else "discovery", line=line, help=help, warning=warning,
                  **kw)  # type: ignore[arg-type]


_REMATCH_WARNING = ("This rewrites the cached match results that discovery's candidates come from. Run Rematch "
                    "status first and read the rematch report. There is no undo; a new rematch pass rebuilds "
                    "the cache from the network, which takes days.")

ALERTS: List[Action] = [
    Action(name="alerts.fetch", group="alerts", kind="write", words=("discovery", "alerts", "fetch"),
           locks="discovery", long=True, network=True,
           params=(ACCOUNT, p("since", "date", "First day, YYYY-MM-DD.", "--since"),
                   p("until", "date", "Last day, YYYY-MM-DD.", "--until")),
           line="Fetch new alert e-mails from the mailbox",
           help="Reads new Scholar Alert e-mails from the mailbox over IMAP (read only; the mailbox is never "
                "changed) into the local cache. Takes a minute or two; e-mails already fetched are skipped."),
    Action(name="alerts.parse", group="alerts", kind="write", words=("discovery", "alerts", "parse"),
           locks="discovery", params=(p("reparse", "bool", "Parse every cached e-mail again.", "--reparse"),),
           line="Parse the fetched e-mails into listings",
           help="Turns the cached alert e-mails into one listing per paper they name. No network; takes seconds, "
                "or a few minutes with reparse."),
    Action(name="alerts.match", group="alerts", kind="write", words=("discovery", "alerts", "match"),
           locks="discovery", long=True, network=True,
           params=(p("limit", "int", "At most this many listings.", "--limit", minimum=1, maximum=100000),),
           line="Match the listings to papers",
           help="Looks each unmatched listing up in OpenAlex, Crossref and the preprint servers and stores the "
                "paper it names, so it joins the candidates. Uses the network at a polite rate."),
    Action(name="alerts.match_sample", group="alerts", kind="write", words=("discovery", "alerts", "match-sample"),
           params=(p("n", "int", "Listings in the sample.", "--n", minimum=1, maximum=1000),),
           line="A sample of matches to check by hand",
           help="Writes a random sample of matched listings to a sheet so you can check the matches by eye. No "
                "network; writes only the sample file."),
    Action(name="alerts.sample_score", group="alerts", kind="write", words=("discovery", "alerts", "sample-score"),
           params=(p("files", "path", "The labelled sample files.", required=True, many=True),),
           line="Score a labelled match sample",
           help="Reads sample sheets you labelled and reports how often the matches were right. No network; "
                "writes only its report."),
    Action(name="alerts.review_sheet", group="alerts", kind="write", words=("discovery", "alerts", "review-sheet"),
           params=(p("sample", "int", "Rows in the sheet.", "--sample", minimum=1, maximum=5000),),
           line="A review sheet of uncertain matches",
           help="Writes a spreadsheet of the matches the resolver was least sure of, for review. No network; "
                "writes only the sheet."),
    _rematch("alerts.rematch", (), "Run the rematch pass (part of it)",
             "Resolves the listings again into the rematch cache through Crossref, OpenAlex and the preprint "
             "servers. Uses the network; the full pass takes days and is meant for the rematch script, so this "
             "runs a limited part of it.", kind="write", long=True, network=True,
             params=(p("limit", "int", "At most this many listings.", "--limit", minimum=1, maximum=100000,
                       required=True),)),
    _rematch("alerts.rematch.status", ("--status",), "How far the rematch pass is",
             "Counts the listings resolved into the rematch cache and those left. Reads only.", kind="read"),
    _rematch("alerts.rematch.apply", ("--apply",), "Apply the finished rematch to the matches",
             "Replaces the stored matches with the rematch cache's results once the pass is complete. Takes "
             "seconds.", warning=_REMATCH_WARNING,
             params=(p("partial", "bool", "Apply even though the pass is not complete.", "--partial"),)),
    _rematch("alerts.rematch.redo", (), "Resolve one kind of listing again",
             "Clears the rematch cache's results for arXiv listings or for the errors so the next pass resolves "
             "them again. Takes seconds.", warning=_REMATCH_WARNING,
             params=(p("redo", "enum", "Which listings.", "--redo", required=True, choices=("arxiv", "errors")),)),
    _rematch("alerts.rematch.override", (), "Correct matches from a file",
             "Writes your corrections from a file over the rematch cache's results for the listings it names. Takes seconds.",
             warning=_REMATCH_WARNING,
             params=(p("override", "path", "The corrections file.", "--override", required=True),)),
    Action(name="alerts.status", group="alerts", kind="read", words=("discovery", "alerts", "status"),
           line="Alert e-mails, listings and matches",
           help="Counts the fetched e-mails, the listings and how many are matched. Reads only."),
    Action(name="alerts.mailboxes", group="alerts", kind="read", words=("discovery", "alerts", "mailboxes"),
           network=True, params=(ACCOUNT,), line="The account's mailbox folders",
           help="Lists the folders of the alerts account over IMAP, to check where alerts land. Read only on "
                "the mailbox."),
    Action(name="alerts.fixture", group="alerts", kind="write", words=("discovery", "alerts", "fixture"),
           params=(p("msg_uid", "uid", "The e-mail's uid.", "--msg-uid", required=True),),
           line="Save one e-mail as a scrubbed test fixture",
           help="Copies one cached e-mail, with addresses removed, into the private fixtures folder for tests. "
                "Writes only that file."),
    Action(name="alerts.fixture.refresh", group="alerts", kind="write", words=("discovery", "alerts", "fixture"),
           fixed=("--refresh",), cli=("discovery", "alerts", "fixture"), line="Refresh the saved fixtures",
           help="Rebuilds the saved private fixtures from the cache. Writes only the fixtures folder."),
    Action(name="alerts.confidence.dry_run", group="alerts", kind="read", words=("discovery", "alerts", "confidence"),
           fixed=("--dry-run",), line="Which matches the confidence flag would mark",
           help="Counts the matches the confidence flag would mark suspect. It writes nothing."),
    Action(name="alerts.confidence.fill", group="alerts", kind="write", words=("discovery", "alerts", "confidence"),
           fixed=("--fill",), locks="discovery", cli=("discovery", "alerts", "confidence"),
           line="Write the confidence flag on every match",
           help="Marks every stored match with its confidence, so suspect matches are left unmatched. Takes a "
                "minute; running it again recomputes the flags."),
]

BACKLOG: List[Action] = []
for _src, _what in (("backlog", "the old alert e-mails"), ("backfill", "the past months from the feeds")):
    _words = ("discovery", _src)
    _from_kind = "month_or_date" if _src == "backlog" else "month"
    BACKLOG += [
        Action(name=f"{_src}.triage", group="backlog", kind="write", words=(*_words, "triage"), locks="discovery",
               model_task="triage", long=True, paid="route",
               params=(CANDIDATES, ROUTE, FALLBACK, USD_CAP,
                       p("date_from", _from_kind, "The first date.", "--from"),
                       p("date_to", _from_kind, "The last date.", "--to"),
                       p("batch", "int", "Candidates per ranked batch.", "--batch", minimum=1, maximum=500),
                       WORKERS, FIVE_HOUR, WEEKLY),
               line=f"Triage one batch of {_what}",
               help=f"Judges the best-ranked candidates from {_what} in model sessions, one batch per start. "
                    f"Verdicts are added to the store. Unattended runs of many batches go through the batched run "
                    f"script instead."),
        Action(name=f"{_src}.notes", group="backlog", kind="write", words=(*_words, "notes"), locks="discovery",
               line=f"Write the notes for {_what}",
               help=f"Writes the vault notes listing the triaged papers from {_what}. No network or model; "
                    f"rewrites only those notes, and their index."),
        Action(name=f"{_src}.notes.add_boxes", group="backlog", kind="write", words=(*_words, "notes"),
               fixed=("--add-boxes",), locks="discovery",
               line=f"Give the papers already in the {_src} notes a tick box",
               help=f"A one-time pass over the {_src} notes: each listed paper's line gets a tick box, as new lines "
                    f"have. Your own words in a line stay, and so do lines whose bullet or hidden tag you took off. "
                    f"The notes are copied to data/discovery/note-backups first. No network or model; takes seconds, "
                    f"and a second pass changes nothing."),
        Action(name=f"{_src}.notes.add_boxes.dry_run", group="backlog", kind="read", words=(*_words, "notes"),
               fixed=("--add-boxes", "--dry-run"),
               line=f"Give the papers already in the {_src} notes a tick box (dry run)",
               help=f"Counts, note by note, the lines of the {_src} notes that would get a tick box. Writes nothing."),
        Action(name=f"{_src}.status", group="backlog", kind="read", words=(*_words, "status"),
               line=f"How far {_what} are", help=f"Counts what is harvested, ranked and triaged in {_what}. "
                                                 f"Reads only."),
        Action(name=f"{_src}.rank", group="backlog", kind="write", words=(*_words, "rank"), locks="both",
               long=True, network=True, line=f"Rank {_what} through OpenAlex",
               help=f"Looks the candidates from {_what} up in OpenAlex and ranks them against your library. Uses "
                    f"the network for a while; ranks already made are kept."),
        Action(name=f"{_src}.rank.local", group="backlog", kind="write", words=(*_words, "rank"),
               fixed=("--no-enrich",), locks="both", long=True, cli=(*_words, "rank"),
               line=f"Rank {_what} from stored fields",
               help=f"Ranks the candidates from {_what} against your library with only what is stored. No "
                    f"network; ranks already made are kept."),
    ]
BACKLOG += [
    Action(name="backlog.harvest", group="backlog", kind="write", words=("discovery", "backlog", "harvest"),
           locks="discovery", long=True, network=True,
           params=(p("max_mb", "int", "Stop after this many MB.", "--max-mb", minimum=1, maximum=20000),
                   REDO_MONTH),
           line="Harvest old alert e-mails into the raw cache",
           help="Reads every alerts account's old e-mails over IMAP (read only) into the raw cache, newest month "
                "first. Takes a long time for years of mail; it continues where it stopped."),
    Action(name="backlog.match", group="backlog", kind="write", words=("discovery", "backlog", "match"),
           locks="discovery", long=True, network=True,
           params=(p("limit", "int", "At most this many listings.", "--limit", minimum=1, maximum=100000),),
           line="Match the backlog's listings to papers",
           help="Looks the backlog's listings up in OpenAlex and Crossref, as alert matching does. Uses the "
                "network at a polite rate; continues where it stopped."),
    Action(name="backlog.link", group="backlog", kind="write", words=("discovery", "backlog", "link"),
           locks="discovery", line="Link the backlog's matches to candidates",
           help="Joins the backlog's matched papers to the stored candidates. No network; takes a minute."),
    Action(name="backlog.calibrate", group="backlog", kind="write", words=("discovery", "backlog", "calibrate"),
           line="Calibrate the backlog's ranking",
           help="Compares the backlog's ranking with your saved papers and writes a calibration report. No "
                "network; writes only the report."),
    Action(name="backfill.harvest", group="backlog", kind="write",
           words=("discovery", "backfill", "harvest"), locks="discovery", long=True, network=True,
           params=(p("date_from", "month", "The first month, YYYY-MM.", "--from", required=True),
                   p("date_to", "month", "The last month, YYYY-MM.", "--to", required=True),
                   p("feeds", "text", "Only these feeds, comma separated.", "--feeds"), REDO_MONTH),
           line="Harvest past months from the feeds",
           help="Fetches the chosen past months from the discovery feeds into the store. Uses the network; a "
                "month takes a few minutes, and months already harvested are skipped."),
]
