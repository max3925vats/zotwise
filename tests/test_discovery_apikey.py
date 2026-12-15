"""Reading the Anthropic key from the Keychain: an error on one service name still tries the next."""

import pytest

from zotwise.discovery.triage import apikey


@pytest.fixture(autouse=True)
def _not_subscription_only(monkeypatch):
    monkeypatch.delenv("ZOTWISE_SUBSCRIPTION_ONLY", raising=False)


def test_an_error_on_the_new_name_still_reads_the_old_one(monkeypatch):
    monkeypatch.setattr(apikey, "keychain_services", lambda s: [s, "old-service"])
    asked = []

    def run(cmd, **_):
        service = cmd[cmd.index("-s") + 1]
        asked.append(service)
        if service != "old-service":
            raise OSError("security could not start")

        class Done:
            returncode = 0
            stdout = "secret\n"
        return Done()
    assert apikey.keychain_key(run) == "secret"
    assert asked == [apikey.KEYCHAIN_SERVICE, "old-service"]


def test_an_error_on_every_name_is_the_missing_line(monkeypatch):
    monkeypatch.setattr(apikey, "keychain_services", lambda s: [s, "old-service"])

    def run(cmd, **_):
        raise OSError("security could not start")
    with pytest.raises(apikey.KeyFailure) as err:
        apikey.keychain_key(run)
    assert str(err.value) == apikey.MISSING
