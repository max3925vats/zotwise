"""A run stopped by a signal raises once and then finishes its cleanup: the scripts forward SIGTERM to their
child, so a zotwise child can get it twice (once through its process group, once forwarded), and the second must
not cut the cleanup short. No files."""

import os
import signal

import pytest

from zotwise.lock import Interrupted, signals_raise


@pytest.mark.parametrize("second", [signal.SIGTERM, signal.SIGHUP])
def test_a_second_signal_during_cleanup_does_not_interrupt_it(second: int) -> None:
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
    # The handlers in force before are back: a later run raises again.
    assert signal.getsignal(signal.SIGTERM) is not None
    with pytest.raises(Interrupted):
        with signals_raise():
            os.kill(os.getpid(), signal.SIGTERM)
            for _ in range(1000):
                pass
