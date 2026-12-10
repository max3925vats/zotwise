"""The shared refusal fallback rounds (refusal_fallback.py)."""

from zotwise.refusal_fallback import Round, Tally, header_line, models_for, next_model, run_rounds

OPUS5 = ("claude-opus-5", "high")
SONNET = ("claude-sonnet-5-5", "medium")


def test_header_line_and_no_fallback():
    assert header_line(()) == "refusal fallback: off"
    assert header_line((OPUS5, SONNET)) == "refusal fallback: claude-opus-5:high, claude-sonnet-5-5:medium"
    assert models_for((OPUS5,), no_fallback=True) == ()
    assert models_for((OPUS5,)) == (OPUS5,)


def test_next_model_walks_the_list_and_passes_over_skipped_models():
    models = (OPUS5, SONNET)
    assert next_model(models) == OPUS5
    assert next_model(models, OPUS5) == SONNET
    assert next_model(models, SONNET) is None
    assert next_model(models, skip=lambda m: m == OPUS5) == SONNET
    assert next_model((), None) is None


def test_rounds_send_only_the_still_refused_items_on_and_count_per_model():
    seen = []

    def runner(model, items):
        seen.append((model, list(items)))
        if model == OPUS5:
            return Round(ok=["a"], refused=["b", "c"])
        return Round(ok=["b"], refused=["c"])

    tally = Tally()
    result = run_rounds(["a", "b", "c"], (OPUS5, SONNET), runner, tally)
    assert seen == [(OPUS5, ["a", "b", "c"]), (SONNET, ["b", "c"])]
    assert result.still == ["c"] and result.stopped is None
    assert tally.lines("stored") == ["Refusal fallback: sent 3 to claude-opus-5:high, 1 stored, 2 still refused",
                                     "Refusal fallback: sent 2 to claude-sonnet-5-5:medium, 1 stored, 1 still refused"]
    assert tally.as_log()[0] == {"model": "claude-opus-5:high", "sent": 3, "ok": 1, "refused": 2}


def test_a_stop_ends_the_rounds_at_once():
    calls = []

    def runner(model, items):
        calls.append(model)
        return Round(refused=["a"], stopped="usage or rate limit at x")

    result = run_rounds(["a"], (OPUS5, SONNET), runner, Tally())
    assert calls == [OPUS5] and result.stopped == "usage or rate limit at x" and result.still == []


def test_an_item_held_on_a_model_is_not_sent_there_and_goes_on():
    seen = []

    def runner(model, items):
        seen.append((model, list(items)))
        return Round(ok=list(items))

    run_rounds(["a", "b"], (OPUS5, SONNET), runner, Tally(), skip=lambda i, m: i == "b" and m == OPUS5)
    assert seen == [(OPUS5, ["a"]), (SONNET, ["b"])]


def test_failed_or_not_run_items_leave_the_rounds():
    seen = []

    def runner(model, items):
        seen.append(list(items))
        return Round(failed=["a"])          # "b" not run (the cap): left as it is

    result = run_rounds(["a", "b"], (OPUS5, SONNET), runner, Tally())
    assert seen == [["a", "b"]] and result.still == []
