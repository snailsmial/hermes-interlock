import os
import sqlite3

import board_stats
import pytest


def test_missing_board_renders_no_board_line(tmp_path):
    path = tmp_path / "absent.db"
    snapshot = board_stats.collect(path)
    assert snapshot.present is False
    text = board_stats.render(snapshot)
    assert "no board" in text.lower()


def test_report_on_missing_board_is_text_and_zero(tmp_path):
    path = tmp_path / "absent.db"
    text, code = board_stats.report(str(path))
    assert code == 0
    assert text == board_stats.render(board_stats.collect(path))
    assert "no board" in text.lower()


def test_open_readonly_uses_mode_ro_uri(make_board, monkeypatch):
    path = make_board([])
    seen = {}
    real_connect = sqlite3.connect

    def spy(database, *args, **kwargs):
        seen["database"] = database
        seen["uri"] = kwargs.get("uri")
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(board_stats.sqlite3, "connect", spy)
    board_stats.open_readonly(path)
    assert seen["database"] == f"{path.resolve().as_uri()}?mode=ro"
    assert seen["uri"] is True


def test_open_readonly_handles_uri_special_characters_without_creating_files(tmp_path):
    # platform: '?' is illegal in Windows filenames; keep it in the POSIX case only.
    name = "a#b c%d" if os.name == "nt" else "a#b?c%d"
    odd = tmp_path / name
    odd.mkdir()
    db = odd / "kanban.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE tasks(id TEXT PRIMARY KEY, status TEXT NOT NULL, assignee TEXT)")
    conn.execute("INSERT INTO tasks VALUES ('t_1', 'running', 'builder')")
    conn.commit()
    conn.close()

    text, code = board_stats.report(str(db))
    assert code == 0
    assert "tasks: 1 total, 1 open" in text
    assert [p.name for p in tmp_path.iterdir()] == [name]


def test_open_readonly_sets_query_only_and_refuses_writes(make_board):
    path = make_board([{"id": "t_1", "title": "one"}])
    conn = board_stats.open_readonly(path)
    assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("UPDATE tasks SET title = 'changed' WHERE id = 't_1'")
    conn.close()


def test_collect_counts_by_status_and_assignee(make_board):
    path = make_board(
        [
            {"id": "t_1", "title": "a", "assignee": "builder", "status": "running", "created_at": 10},
            {"id": "t_2", "title": "b", "assignee": "builder", "status": "done", "created_at": 20, "completed_at": 30},
            {"id": "t_3", "title": "c", "assignee": "reviewer", "status": "ready", "created_at": 40},
            {"id": "t_4", "title": "d", "assignee": None, "status": "blocked", "created_at": 50},
        ]
    )
    snapshot = board_stats.collect(path)
    assert snapshot.present is True
    assert snapshot.total == 4
    assert snapshot.counts_by_status == (("blocked", 1), ("done", 1), ("ready", 1), ("running", 1))
    assert snapshot.counts_by_assignee == (("-", 1), ("builder", 2), ("reviewer", 1))
    assert snapshot.open_tasks == 3


def test_collect_tolerates_board_without_tasks_table(tmp_path):
    path = tmp_path / "empty.db"
    sqlite3.connect(path).close()
    snapshot = board_stats.collect(path)
    assert snapshot.present is False
    assert "no board" in board_stats.render(snapshot).lower()


def test_schema_mismatch_fails_closed(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT NOT NULL)")
    conn.execute("INSERT INTO tasks (id, status) VALUES ('t_1', 'running')")
    conn.commit()
    conn.close()
    snapshot = board_stats.collect(path)
    assert snapshot.present is False
    assert "schema mismatch" in snapshot.error.lower()
    text, code = board_stats.report(str(path))
    assert code == 1
    assert "schema mismatch" in text.lower()


def test_corrupt_board_is_reported_not_raised(tmp_path):
    bad = tmp_path / "kanban.db"
    bad.write_text("not a database", encoding="utf-8")
    text, code = board_stats.report(str(bad))
    assert code == 1
    assert "unreadable board" in text.lower()


def test_locked_board_is_reported_not_raised(make_board):
    path = make_board([{"id": "t_1", "title": "one"}])
    locker = sqlite3.connect(path, isolation_level=None)
    try:
        locker.execute("BEGIN EXCLUSIVE")
        text, code = board_stats.report(str(path))
    finally:
        locker.execute("ROLLBACK")
        locker.close()
    assert code == 1
    assert "unreadable board" in text.lower()


def _block(text: str, header: str) -> list[str]:
    lines = text.splitlines()
    start = lines.index(header) + 1
    block = []
    for line in lines[start:]:
        if not line.startswith("  "):
            break
        block.append(line.strip())
    return block


def test_render_is_sorted_and_deterministic(make_board):
    path = make_board(
        [
            {"id": "t_2", "title": "b", "assignee": "reviewer", "status": "ready", "created_at": 20},
            {"id": "t_1", "title": "a", "assignee": "builder", "status": "running", "created_at": 10},
            {"id": "t_3", "title": "c", "assignee": "builder", "status": "done", "created_at": 5},
        ]
    )
    first = board_stats.render(board_stats.collect(path))
    second = board_stats.render(board_stats.collect(path))
    assert first == second
    status_block = _block(first, "by status:")
    assignee_block = _block(first, "by assignee:")
    assert status_block == sorted(status_block) and status_block
    assert assignee_block == sorted(assignee_block) and assignee_block


def test_report_returns_exit_zero_and_text(make_board):
    path = make_board([{"id": "t_1", "title": "a", "assignee": "builder", "status": "running"}])
    text, code = board_stats.report(path)
    assert code == 0
    assert "builder 1" in text or "builder" in text
