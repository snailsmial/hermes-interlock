import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import observer
import pytest


@pytest.fixture
def stalled_board(make_board):
    return make_board(
        [
            {
                "id": "t_1",
                "title": "stuck",
                "status": "running",
                "created_at": 900,
                "started_at": 1000,
                "last_heartbeat_at": 1000,
                "current_run_id": 7,
            },
            {"id": "t_2", "title": "waiting", "status": "todo", "created_at": 950},
        ]
    )


def test_stall_reported_once_per_transition(stalled_board, tmp_path):
    state = tmp_path / "observed.json"
    first = observer.observe(stalled_board, state, now=2000, stall_seconds=900)
    assert [o.task_id for o in first.emitted] == ["t_1"]
    assert first.suppressed == ()
    second = observer.observe(stalled_board, state, now=2100, stall_seconds=900)
    assert second.emitted == ()
    assert second.suppressed == ("t_1",)


def test_polling_does_not_grow_the_state_file(stalled_board, tmp_path):
    state = tmp_path / "observed.json"
    observer.observe(stalled_board, state, now=2000, stall_seconds=900)
    before = state.read_bytes()
    for poll in range(3):
        run = observer.observe(stalled_board, state, now=2100 + poll, stall_seconds=900)
        assert run.emitted == ()
    assert state.read_bytes() == before


def test_new_run_transition_emits_again(stalled_board, tmp_path, open_board):
    state = tmp_path / "observed.json"
    observer.observe(stalled_board, state, now=2000, stall_seconds=900)
    conn = open_board(stalled_board)
    conn.execute("UPDATE tasks SET current_run_id = 8, started_at = 2050, last_heartbeat_at = 2050 WHERE id = 't_1'")
    conn.commit()
    again = observer.observe(stalled_board, state, now=3100, stall_seconds=900)
    assert [o.task_id for o in again.emitted] == ["t_1"]


def test_fresh_heartbeat_is_not_a_stall(make_board, tmp_path):
    board = make_board(
        [
            {
                "id": "t_1",
                "title": "busy",
                "status": "running",
                "created_at": 1000,
                "started_at": 1000,
                "last_heartbeat_at": 1990,
                "current_run_id": 3,
            }
        ]
    )
    run = observer.observe(board, tmp_path / "observed.json", now=2000, stall_seconds=900)
    assert run.emitted == ()


def test_finished_card_drops_state_so_a_later_stall_is_new(stalled_board, tmp_path, open_board):
    state = tmp_path / "observed.json"
    observer.observe(stalled_board, state, now=2000, stall_seconds=900)
    assert "t_1" in observer.load_state(state, stalled_board)

    conn = open_board(stalled_board)
    conn.execute("UPDATE tasks SET status = 'done', completed_at = 2200, last_heartbeat_at = 2200 WHERE id = 't_1'")
    conn.commit()
    observer.observe(stalled_board, state, now=2300, stall_seconds=900)
    assert observer.load_state(state, stalled_board) == {}

    conn.execute(
        "UPDATE tasks SET status = 'running', completed_at = NULL, started_at = 2400, "
        "last_heartbeat_at = 2400, current_run_id = 9 WHERE id = 't_1'"
    )
    conn.commit()
    again = observer.observe(stalled_board, state, now=4000, stall_seconds=900)
    assert [o.task_id for o in again.emitted] == ["t_1"]


def test_observer_leaves_the_board_untouched(stalled_board, tmp_path):
    state = tmp_path / "observed.json"
    before_bytes = stalled_board.read_bytes()
    before_mtime = stalled_board.stat().st_mtime_ns
    observer.observe(stalled_board, state, now=2000, stall_seconds=900)
    observer.observe(stalled_board, state, now=2100, stall_seconds=900)
    assert stalled_board.read_bytes() == before_bytes
    assert stalled_board.stat().st_mtime_ns == before_mtime


def test_missing_board_is_reported_not_raised(tmp_path):
    run = observer.observe(tmp_path / "absent.db", tmp_path / "observed.json", now=2000)
    assert run.board_present is False
    assert run.emitted == ()
    assert "no board" in observer.render(run).lower()


def test_schema_mismatch_fails_closed_and_keeps_state(tmp_path):
    board = tmp_path / "old.db"
    conn = sqlite3.connect(board)
    conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT NOT NULL, started_at INTEGER)")
    conn.execute("INSERT INTO tasks (id, status, started_at) VALUES ('t_1', 'running', 0)")
    conn.commit()
    conn.close()

    state = tmp_path / "observed.json"
    assert observer.save_state(state, board, {"t_prev": "running|1|1"}) is True

    run = observer.observe(board, state, now=2000, stall_seconds=900)
    assert run.board_present is False
    assert run.emitted == ()
    assert "schema mismatch" in run.error.lower()

    text, code = observer.report(str(board), str(state), now=2000, stall_seconds=900)
    assert code == 1
    assert "schema mismatch" in text.lower()
    assert "no board" not in text.lower()
    assert observer.load_state(state, board) == {"t_prev": "running|1|1"}


def test_corrupt_board_is_reported_not_raised(tmp_path):
    bad = tmp_path / "kanban.db"
    bad.write_text("not a database", encoding="utf-8")
    text, code = observer.report(str(bad), str(tmp_path / "observed.json"), now=2000, stall_seconds=900)
    assert code == 1
    assert "unreadable board" in text.lower()


def test_observe_handles_hash_in_board_path(tmp_path):
    odd = tmp_path / "a#b"
    odd.mkdir()
    board = odd / "kanban.db"
    conn = sqlite3.connect(board)
    conn.execute(
        "CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT NOT NULL, started_at INTEGER, "
        "last_heartbeat_at INTEGER, created_at INTEGER, current_run_id INTEGER)"
    )
    conn.execute("INSERT INTO tasks VALUES ('t_1', 'running', 100, 100, 100, 1)")
    conn.commit()
    conn.close()

    text, code = observer.report(str(board), str(tmp_path / "observed.json"), now=2000, stall_seconds=900)
    assert code == 0
    assert "t_1" in text
    assert not (tmp_path / "a").exists()


def test_save_state_is_atomic_and_cleans_up_temp_files(tmp_path, monkeypatch):
    state = tmp_path / "observed.json"
    board = tmp_path / "b.db"
    assert observer.save_state(state, board, {"t_1": "running|1|1"}) is True
    original = state.read_bytes()
    assert [p.name for p in tmp_path.iterdir()] == ["observed.json"]

    def fail_replace(self, target):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(OSError):
        observer.save_state(state, board, {"t_2": "running|2|2"})

    assert state.read_bytes() == original
    assert [p.name for p in tmp_path.iterdir()] == ["observed.json"]


def test_corrupt_state_file_is_ignored(stalled_board, tmp_path):
    state = tmp_path / "observed.json"
    state.write_text("{not json", encoding="utf-8")
    run = observer.observe(stalled_board, state, now=2000, stall_seconds=900)
    assert [o.task_id for o in run.emitted] == ["t_1"]
    assert json.loads(state.read_text(encoding="utf-8"))["version"] == 2


def test_render_names_each_new_observation(stalled_board, tmp_path):
    run = observer.observe(stalled_board, tmp_path / "observed.json", now=2000, stall_seconds=900)
    text = observer.render(run)
    assert "t_1" in text
    assert "stall" in text.lower()


def test_observe_state_dir_is_created_only_when_needed(stalled_board, tmp_path):
    nested = tmp_path / "state" / "deep" / "observed.json"
    observer.observe(stalled_board, nested, now=2000, stall_seconds=900)
    assert nested.is_file()


def test_records_survive_a_reload(stalled_board, tmp_path):
    state = tmp_path / "observed.json"
    observer.observe(stalled_board, state, now=2000, stall_seconds=900)
    assert observer.load_state(state, stalled_board) == {"t_1": "running|1000|7"}
    key = str(stalled_board.resolve())
    assert json.loads(state.read_text(encoding="utf-8")) == {
        "version": 2,
        "boards": {key: {"stalls": {"t_1": "running|1000|7"}}},
    }


def test_alternating_boards_report_each_stall_once(make_board, tmp_path):
    board_a = make_board(
        [
            {
                "id": "t_a",
                "status": "running",
                "created_at": 1000,
                "started_at": 1000,
                "last_heartbeat_at": 1000,
                "current_run_id": 1,
            }
        ],
        name="a.db",
    )
    board_b = make_board(
        [
            {
                "id": "t_b",
                "status": "running",
                "created_at": 1000,
                "started_at": 1000,
                "last_heartbeat_at": 1000,
                "current_run_id": 2,
            }
        ],
        name="b.db",
    )
    state = tmp_path / "observed.json"

    first = observer.observe(board_a, state, now=2000, stall_seconds=900)
    assert [o.task_id for o in first.emitted] == ["t_a"]
    second = observer.observe(board_b, state, now=2000, stall_seconds=900)
    assert [o.task_id for o in second.emitted] == ["t_b"]
    assert second.cleared == ()

    again_a = observer.observe(board_a, state, now=2100, stall_seconds=900)
    assert again_a.emitted == ()
    assert again_a.suppressed == ("t_a",)
    assert again_a.cleared == ()
    again_b = observer.observe(board_b, state, now=2100, stall_seconds=900)
    assert again_b.emitted == ()
    assert again_b.suppressed == ("t_b",)
    assert again_b.cleared == ()


def test_reclaimed_card_is_not_stalled_until_the_new_run_exceeds_the_threshold(make_board, tmp_path, open_board):
    board = make_board(
        [
            {
                "id": "t_1",
                "status": "running",
                "created_at": 100,
                "started_at": 1000,
                "last_heartbeat_at": 1000,
                "current_run_id": 7,
            }
        ]
    )
    conn = open_board(board)
    conn.execute("INSERT INTO task_runs (id, task_id, started_at, last_heartbeat_at) VALUES (7, 't_1', 1000, 1000)")
    conn.execute("UPDATE tasks SET current_run_id = 8 WHERE id = 't_1'")
    conn.execute("INSERT INTO task_runs (id, task_id, started_at, last_heartbeat_at) VALUES (8, 't_1', 8100, NULL)")
    conn.commit()
    state = tmp_path / "observed.json"

    assert observer.observe(board, state, now=8300, stall_seconds=900).emitted == ()
    conn.execute("UPDATE task_runs SET last_heartbeat_at = 8450 WHERE id = 8")
    conn.commit()
    assert observer.observe(board, state, now=9000, stall_seconds=900).emitted == ()

    run = observer.observe(board, state, now=9400, stall_seconds=900)
    assert [o.task_id for o in run.emitted] == ["t_1"]
    assert run.emitted[0].idle_seconds == 950


def test_unreadable_utf8_state_file_is_overwritten(stalled_board, tmp_path):
    state = tmp_path / "observed.json"
    state.write_bytes(b"\xff\xfe\x00not utf8")
    run = observer.observe(stalled_board, state, now=2000, stall_seconds=900)
    assert [o.task_id for o in run.emitted] == ["t_1"]
    data = json.loads(state.read_text(encoding="utf-8"))
    assert data["version"] == 2
    assert observer.load_state(state, stalled_board) == {"t_1": "running|1000|7"}


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="tzset is not available on this platform")
def test_offsetless_iso_times_use_local_timezone_like_the_host(make_board, tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "UTC-7")
    time.tzset()
    try:
        start = int(datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone(timedelta(hours=7))).timestamp())
        board = make_board(
            [
                {
                    "id": "t_local",
                    "status": "running",
                    "created_at": "2026-01-01T12:00:00",
                    "started_at": "2026-01-01T12:00:00",
                    "last_heartbeat_at": None,
                    "current_run_id": None,
                }
            ]
        )
        run = observer.observe(board, tmp_path / "observed.json", now=start + 1000, stall_seconds=900)
        assert [(o.task_id, o.idle_seconds) for o in run.emitted] == [("t_local", 1000)]
    finally:
        monkeypatch.undo()
        time.tzset()


def test_iso_timestamps_are_converted_and_bad_times_do_not_stop_the_report(make_board, tmp_path):
    board = make_board(
        [
            {
                "id": "t_iso",
                "status": "running",
                "created_at": "1970-01-01T00:16:30+00:00",
                "started_at": "1970-01-01T00:16:40+00:00",
                "last_heartbeat_at": None,
                "current_run_id": None,
            },
            {
                "id": "t_bad",
                "status": "running",
                "created_at": 1000,
                "started_at": "not-a-time",
                "last_heartbeat_at": None,
                "current_run_id": None,
            },
            {
                "id": "t_inf",
                "status": "running",
                "created_at": 1000,
                "started_at": "inf",
                "last_heartbeat_at": None,
                "current_run_id": None,
            },
        ]
    )
    run = observer.observe(board, tmp_path / "observed.json", now=2000, stall_seconds=900)
    assert {(o.task_id, o.idle_seconds) for o in run.emitted} == {
        ("t_bad", 1000),
        ("t_inf", 1000),
        ("t_iso", 1000),
    }
