"""`api_run` builds the Batch API run from config.toml, so every route that goes through it waits and spends as
configured; the arms that build an ApiRun by hand do not cover this."""

import dataclasses
from pathlib import Path

from zotwise.batch_api import api_run, with_total

from ingest_fakes import config


def test_api_run_reads_the_wait_the_poll_and_the_cap_from_config(tmp_path: Path) -> None:
    cfg = dataclasses.replace(config(tmp_path), api_batch_max_wait_hours=3.5, api_batch_poll_minutes=7,
                              api_usd_cap_per_run=12.0)
    run = api_run(cfg, None)
    assert (run.max_wait_hours, run.poll_minutes, run.cap) == (3.5, 7, 12.0)
    # A lower --usd-total wins; a higher one never raises the cap config sets.
    assert api_run(cfg, 5.0).cap == 5.0 and api_run(cfg, 50.0).cap == 12.0
    assert with_total(run, 4.0).cap == 4.0 and with_total(run, 40.0).cap == 12.0
