"""Recovery-only source-health runs must not raise a warn event."""
import json

from src import source_health


def _run(monkeypatch, tmp_path, prev, report):
    state = tmp_path / "state.json"
    state.write_text(json.dumps(prev), encoding="utf-8")
    monkeypatch.setattr(source_health, "STATE_PATH", state)
    monkeypatch.setattr(source_health, "check_source_health", lambda: report)
    monkeypatch.setattr("sys.argv", ["source_health"])
    sent = []
    monkeypatch.setattr(source_health, "send_event",
                        lambda title, body, sev="warn": sent.append((title, body, sev)) or True)
    source_health.main()
    return sent


def _info(status):
    return {"last": "2026-12-18", "threshold": 3, "overdue_days": 0, "status": status}


def test_recovery_only_sends_no_warn(monkeypatch, tmp_path):
    sent = _run(monkeypatch, tmp_path, {"a": {"status": "overdue"}}, {"a": _info("ok")})
    assert all(s[2] != "warn" for s in sent)


def test_new_death_still_warns(monkeypatch, tmp_path):
    sent = _run(monkeypatch, tmp_path, {"a": {"status": "ok"}}, {"a": _info("overdue")})
    assert [s[2] for s in sent] == ["warn"]


def test_death_plus_recovery_warns_with_both(monkeypatch, tmp_path):
    sent = _run(monkeypatch, tmp_path,
                {"a": {"status": "ok"}, "b": {"status": "overdue"}},
                {"a": _info("overdue"), "b": _info("ok")})
    assert len(sent) == 1 and sent[0][2] == "warn"
    assert "已復活" in sent[0][1]
