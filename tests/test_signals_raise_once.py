"""A run stopped by a signal raises once and then finishes its cleanup: the scripts forward SIGTERM to their
child, so a zotwise child can get it twice (once through its process group, once forwarded), and the second must
not cut the cleanup short. No files."""

import os
import signal

import pytest

from zotwise.lock import Interrupted, signals_raise


@pytest.mark.parametrize("second", [signal.SIGTERM, signal.SIGHUP])
def test_a_second_signal_during_cleanup_does_not_interrupt_it(second: int) -> None:
    before = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)}
    logged = []
    with pytest.raises(Interrupted):
        with signals_raise():
            try:
                os.kill(os.getpid(), signal.SIGTERM)
                # The handler runs between bytecodes, so give it some to run between.
                for _ in range(1000):
                    pass
            except Interrupted:
                # The cleanup, as a run's: the second signal arrives in the middle of it.
                os.kill(os.getpid(), second)
                for _ in range(1000):
                    pass
                logged.append("end: stopped (SIGTERM)")
                raise
    assert logged == ["end: stopped (SIGTERM)"]
    # The handlers in force before are back, both of them: a later run raises again.
    assert {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)} == before
    with pytest.raises(Interrupted):
        with signals_raise():
            os.kill(os.getpid(), signal.SIGTERM)
            for _ in range(1000):
                pass


def test_an_inner_block_leaves_the_outer_handler_in_place() -> None:
    # Ingest and `experiment run` keep a block of their own under the one cli.main installs: the inner one must
    # not install a second handler, which would raise again during the outer cleanup.
    with pytest.raises(Interrupted):
        with signals_raise():
            outer = signal.getsignal(signal.SIGTERM)
            with signals_raise():
                assert signal.getsignal(signal.SIGTERM) is outer
            assert signal.getsignal(signal.SIGTERM) is outer
            os.kill(os.getpid(), signal.SIGTERM)
            for _ in range(1000):
                pass


def test_a_signal_the_parent_ignores_stays_ignored() -> None:
    previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        with signals_raise():
            assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
            assert signal.getsignal(signal.SIGTERM) not in (signal.SIG_DFL, signal.SIG_IGN)
        assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, previous)


def test_the_tool_servers_keep_the_default_ending(monkeypatch) -> None:
    # `zotwise mcp` is long-lived and ended by the Claude app with a signal: no handler of ours.
    from zotwise import cli
    seen = []
    monkeypatch.setattr(cli, "_dispatch", lambda argv: seen.append(signal.getsignal(signal.SIGTERM)) or 0)
    assert cli.main(["mcp"]) == 0
    assert seen == [signal.SIG_DFL]


def test_a_second_signal_is_logged_after_the_cleanup_not_from_inside_the_handler(caplog) -> None:
    # Logging from a signal handler can re-enter a stream write the signal interrupted (Python then raises
    # "reentrant call" into the cleanup); the handler only notes the signal, and the block logs it as it ends.
    import logging
    seen_during_cleanup = []
    with caplog.at_level(logging.INFO, logger="zotwise.lock"):
        with pytest.raises(Interrupted):
            with signals_raise():
                try:
                    os.kill(os.getpid(), signal.SIGTERM)
                    for _ in range(1000):
                        pass
                except Interrupted:
                    os.kill(os.getpid(), signal.SIGHUP)
                    for _ in range(1000):
                        pass
                    seen_during_cleanup.extend(r.getMessage() for r in caplog.records)
                    raise
    assert seen_during_cleanup == []
    assert [r.getMessage() for r in caplog.records] == [
        f"signal {int(signal.SIGHUP)} again while stopping; the stop went on"]
