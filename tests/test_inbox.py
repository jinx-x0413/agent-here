from agent_here_sdk.inbox import ack, ingest, list_events


def test_inbox_dedupe_list_ack(tmp_path):
    events = [{"event_id": "m1:confirmed:1", "phase": "confirmed",
               "salience": 1.0, "summary": "negotiation confirmed"}]
    assert ingest(events, home=tmp_path)["added"] == 1
    assert ingest(events, home=tmp_path)["added"] == 0  # dedupe
    listed = list_events(home=tmp_path, state="unread")
    assert listed["count"] == 1
    assert ack("m1:confirmed:1", home=tmp_path)["found"] is True
    assert list_events(home=tmp_path, state="unread")["count"] == 0
    assert list_events(home=tmp_path, state="delivered")["count"] == 1
    assert ack("m1:confirmed:1", home=tmp_path, delete=True)["found"]
    assert list_events(home=tmp_path)["count"] == 0


import json
import math
import time

from agent_here_sdk.inbox import (
    MAX_EVENTS, inbox_path, mark_read)


def _write_raw(home, text):
    path = inbox_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_corrupt_inbox_backed_up_not_overwritten(tmp_path):
    path = _write_raw(tmp_path, "{not json!!")
    result = ingest(
        [{"event_id": "e1", "salience": 1.0}], home=tmp_path)
    assert result["added"] == 1
    backups = list(path.parent.glob("inbox.json.corrupt-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "{not json!!"
    # Fresh inbox holds only the new event; original bytes preserved.
    assert [e["event_id"] for e in
            json.loads(path.read_text(encoding="utf-8"))] == ["e1"]


def test_wrong_shape_inbox_backed_up(tmp_path):
    for raw in ('{"event_id": "x"}', '[1, 2]', '[{"no_id": true}]'):
        home = tmp_path / str(abs(hash(raw)) % 99999)
        path = _write_raw(home, raw)
        assert list_events(home=home)["count"] == 0
        backups = list(path.parent.glob("inbox.json.corrupt-*"))
        assert len(backups) == 1
        assert backups[0].read_text(encoding="utf-8") == raw


def test_malformed_salience_never_crashes(tmp_path):
    _write_raw(tmp_path, json.dumps([
        {"event_id": "a", "state": "unread", "salience": "high"},
        {"event_id": "b", "state": "unread", "salience": {"x": 1}},
        {"event_id": "c", "state": "unread", "salience": 2.5},
        {"event_id": "d", "state": "unread", "salience": None},
    ]))
    listed = list_events(home=tmp_path)
    assert listed["events"][0]["event_id"] == "c"
    assert listed["count"] == 4
    # Ingest normalizes malformed salience to a finite float.
    ingest([{"event_id": "e", "salience": float("nan")},
            {"event_id": "f", "salience": "lots"}], home=tmp_path)
    by_id = {e["event_id"]: e for e in list_events(home=tmp_path)["events"]}
    assert by_id["e"]["salience"] == 0.0
    assert by_id["f"]["salience"] == 0.0
    assert all(math.isfinite(e["salience"])
               for e in by_id.values()
               if isinstance(e["salience"], float))


def test_mark_read_transition_no_regress(tmp_path):
    ingest([{"event_id": "e1", "salience": 1.0}], home=tmp_path)
    assert mark_read("e1", home=tmp_path) == {
        "event_id": "e1", "found": True, "state": "read"}
    assert list_events(home=tmp_path, state="read")["count"] == 1
    assert list_events(home=tmp_path, state="unread")["count"] == 0
    # Idempotent; delivered never regresses to read.
    assert mark_read("e1", home=tmp_path)["state"] == "read"
    ack("e1", home=tmp_path)
    assert mark_read("e1", home=tmp_path)["state"] == "delivered"
    assert mark_read("missing", home=tmp_path)["found"] is False


def test_inbox_cap_prunes_delivered_then_read_then_low_unread(tmp_path):
    now = time.time()
    stored = (
        [{"event_id": f"delivered-{i}", "state": "delivered",
          "salience": 9.0, "received_at": now - 100 + i,
          "delivered_at": now - 100 + i} for i in range(5)]
        + [{"event_id": f"read-{i}", "state": "read", "salience": 9.0,
            "received_at": now - 50 + i} for i in range(5)]
        + [{"event_id": f"unread-{i}", "state": "unread",
            "salience": float(i), "received_at": now - 10 + i}
           for i in range(MAX_EVENTS)]
    )
    _write_raw(tmp_path, json.dumps(stored))
    result = ingest([{"event_id": "new", "salience": 5.0}], home=tmp_path)
    assert result["total"] == MAX_EVENTS
    ids = {e["event_id"] for e in list_events(home=tmp_path)["events"]}
    assert "new" in ids
    assert not any(i.startswith("delivered-") for i in ids)
    assert not any(i.startswith("read-") for i in ids)
    # Remaining excess came from the lowest-salience unread.
    assert "unread-0" not in ids
    assert f"unread-{MAX_EVENTS - 1}" in ids


def test_stale_delivered_pruned_on_ingest(tmp_path):
    old = time.time() - 31 * 24 * 60 * 60
    _write_raw(tmp_path, json.dumps([
        {"event_id": "old", "state": "delivered", "salience": 1.0,
         "received_at": old, "delivered_at": old},
        {"event_id": "kept", "state": "unread", "salience": 1.0,
         "received_at": old},
    ]))
    ingest([{"event_id": "new", "salience": 1.0}], home=tmp_path)
    ids = {e["event_id"] for e in list_events(home=tmp_path)["events"]}
    assert ids == {"kept", "new"}


def test_cli_inbox_read(tmp_path, capsys):
    from agent_here_sdk.cli import main as cli_main
    ingest([{"event_id": "e1", "salience": 1.0}], home=tmp_path)
    assert cli_main(["inbox", "read", "e1"], home=tmp_path, env={}) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"event_id": "e1", "found": True, "state": "read"}
