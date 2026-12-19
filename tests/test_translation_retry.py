"""Transient-error retry on the translation cascade. Sleep/clock injected."""
import json
from types import SimpleNamespace

import pytest

from src import classifier


class Err(Exception):
    def __init__(self, msg, status=None, headers=None):
        super().__init__(msg)
        self.status_code = status
        if headers is not None:
            self.response = SimpleNamespace(headers=headers, status_code=status)


OK = SimpleNamespace(model="m", usage=None, choices=[SimpleNamespace(
    message=SimpleNamespace(content=json.dumps(
        [{"title_zh": "譯", "summary_zh": "摘"}])))])


class Client:
    """Replays a script of outcomes (exception instance or response)."""
    def __init__(self, script):
        self.script = list(script)
        self.calls = 0
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.calls += 1
        out = self.script.pop(0) if self.script else OK
        if isinstance(out, Exception):
            raise out
        return out


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s

    def __call__(self):
        return self.now


@pytest.fixture
def run(monkeypatch):
    monkeypatch.setattr(classifier, "_send_phase3_alarm", lambda m: None)

    def go(slots, n_articles=1, **kw):
        clock = Clock()
        monkeypatch.setattr(classifier, "_build_cascade", lambda: slots)
        arts = [{"uid": f"u{i}", "title": f"T{i}"} for i in range(n_articles)]
        kw.setdefault("delay", 0)
        out = classifier.classify_llm_batch(
            arts, batch_size=1, sleep=clock.sleep, clock=clock, **kw)
        return out, clock
    return go


def test_parse_429_wait_from_message():
    e = Err("Rate limit ... Please try again in 17.085s. Need more", 429)
    assert classifier._transient_wait(e) == pytest.approx(17.085, abs=0.01)


def test_parse_429_wait_from_retry_after_header():
    e = Err("rate limited", 429, headers={"retry-after": "12"})
    assert classifier._transient_wait(e) == 12


def test_429_wait_is_capped_and_long_waits_are_not_retried():
    assert classifier._transient_wait(Err("try again in 20m3s", 429)) is None
    assert classifier._transient_wait(Err("try again in 2.5m", 429)) is None
    assert classifier._transient_wait(Err("rate", 429)) == classifier._DEFAULT_429_WAIT


def test_503_backoff_in_5_to_10s():
    w = classifier._transient_wait(Err("UNAVAILABLE high demand", 503))
    assert 5 <= w <= 10


@pytest.mark.parametrize("status", [403, 404, 400, 401])
def test_permanent_errors_not_transient(status):
    assert classifier._transient_wait(Err("nope", status)) is None
    assert classifier._transient_wait(Err("model_not_found")) is None


def test_429_retries_same_slot_after_waiting(run):
    a = Client([Err("try again in 17.085s", 429)])
    b = Client([])
    out, clock = run([("groq/a", a, "a"), ("gemini/b", b, "b")])
    assert a.calls == 2 and b.calls == 0
    assert clock.sleeps == [pytest.approx(17.085, abs=0.01)]
    assert len(out) == 1


def test_503_retries_same_slot(run):
    a = Client([Err("503 UNAVAILABLE", 503)])
    out, clock = run([("g/a", a, "a")])
    assert a.calls == 2 and 5 <= clock.sleeps[0] <= 10


def test_gives_up_slot_after_two_retries(run):
    a = Client([Err("try again in 1s", 429)] * 5)
    b = Client([])
    run([("g/a", a, "a"), ("g/b", b, "b")])
    assert a.calls == 3 and b.calls == 1


@pytest.mark.parametrize("status", [403, 404])
def test_permanent_error_rotates_immediately(run, status):
    a = Client([Err("boom", status)])
    b = Client([])
    _, clock = run([("g/a", a, "a"), ("g/b", b, "b")])
    assert a.calls == 1 and b.calls == 1 and clock.sleeps == []


def test_unusable_output_rotates_immediately(run):
    bad = SimpleNamespace(model="m", usage=None, choices=[
        SimpleNamespace(message=SimpleNamespace(content="not json"))])
    a = Client([bad])
    b = Client([])
    _, clock = run([("g/a", a, "a"), ("g/b", b, "b")])
    assert a.calls == 1 and b.calls == 1 and clock.sleeps == []


def test_transient_slot_recovers_on_later_batch_after_cooldown(run):
    # a exhausts retries on batch 1 (3x429) -> b serves; a is healthy again
    # by batch 3 once cooldown expires and is tried first again.
    a = Client([Err("try again in 1s", 429)] * 3)
    b = Client([])
    # 40s between batches: cooldown (60s) expires before batch 3.
    run([("g/a", a, "a"), ("g/b", b, "b")], n_articles=3, delay=40)
    assert a.calls == 4  # 3 failures, then served batch 3 after recovery
    assert b.calls == 2


def test_permanent_dead_slot_not_retried_on_later_batches(run):
    a = Client([Err("gone", 404)])
    b = Client([])
    run([("g/a", a, "a"), ("g/b", b, "b")], n_articles=3)
    assert a.calls == 1 and b.calls == 3


def test_total_wait_budget_stops_retrying(run):
    a = Client([Err("try again in 20s", 429)] * 50)
    b = Client([])
    _, clock = run([("g/a", a, "a"), ("g/b", b, "b")], n_articles=10,
                   max_total_wait=60)
    assert sum(clock.sleeps) <= 60 + classifier._COOLDOWN_429
