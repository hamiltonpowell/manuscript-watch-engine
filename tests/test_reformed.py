from engine.classify import decide, reformed_interest

BASE = {"handwriting": "confirmed_author_hand", "handwriting_quotes": ["autograph letter"],
        "protestant_christian_author": "yes", "writer_is_clergy": "yes", "availability": "open"}
DESC = "Autograph letter signed by the Rev. John Doe, minister at Leeds."


def test_unknown_person_rejected_unless_on_list():
    out = {**BASE, "reformed_writers_discuss": "little_or_none", "reformed_writers_examples": []}
    assert decide(out, DESC, known_author=False).verdict == "no"
    assert decide(out, DESC, known_author=True).verdict == "yes"


def test_some_needs_an_example():
    assert not reformed_interest({"reformed_writers_discuss": "some", "reformed_writers_examples": []})
    assert reformed_interest({"reformed_writers_discuss": "some", "reformed_writers_examples": ["Iain Murray"]})


def test_old_answers_not_judged():
    assert reformed_interest({})


def test_per_minute_limit_is_not_daily():
    from engine.classify import _is_daily, _retry_delay
    minute = '{"error":{"code":429,"message":"You exceeded your current quota","details":[{"quotaId":"GenerateRequestsPerMinutePerProjectPerModel-FreeTier"},{"retryDelay":"34s"}]}}'
    day = '{"error":{"code":429,"details":[{"quotaId":"GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}}'
    assert not _is_daily(minute) and _is_daily(day)
    assert _retry_delay(minute) == 34
