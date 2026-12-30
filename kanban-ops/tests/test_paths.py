import sys
from pathlib import Path

import paths
import pytest


def test_hermes_root_strips_only_trailing_profiles_segment():
    assert paths.hermes_root({"HERMES_HOME": "/srv/.hermes/profiles/builder"}) == Path("/srv/.hermes")
    assert paths.hermes_root({"HERMES_HOME": "/srv/.hermes/profiles/builder/"}) == Path("/srv/.hermes")
    assert paths.hermes_root({"HERMES_HOME": "/srv/profiles/alice/.hermes"}) == Path("/srv/profiles/alice/.hermes")
    assert paths.hermes_root({"HERMES_HOME": "/srv/.hermes/profiles"}) == Path("/srv/.hermes/profiles")


def test_board_and_state_paths_respect_ancestor_profiles_dir():
    env = {"HERMES_HOME": "/srv/profiles/alice/.hermes"}
    assert paths.board_db_path(env=env) == Path("/srv/profiles/alice/.hermes/kanban.db")
    assert paths.agents_dir(env=env) == Path("/srv/profiles/alice/.hermes/.agents")
    assert paths.state_dir(env=env) == Path("/srv/profiles/alice/.hermes/kanban-ops")
    assert paths.observer_state_path(env=env) == Path("/srv/profiles/alice/.hermes/kanban-ops/observed.json")


def test_board_db_path_prefers_board_scoped_db_and_keeps_explicit_overrides():
    env = {"HERMES_HOME": "/srv/.hermes", "HERMES_KANBAN_BOARD": "demo"}
    assert paths.board_db_path(env=env) == Path("/srv/.hermes/kanban/boards/demo/kanban.db")
    env_db = {**env, "HERMES_KANBAN_DB": "/tmp/kanban.db"}
    assert paths.board_db_path(env=env_db) == Path("/tmp/kanban.db")
    assert paths.board_db_path("/tmp/explicit.db", env=env_db) == Path("/tmp/explicit.db")
    assert paths.named_board_missing(env=env) is True
    assert paths.named_board_missing(env=env_db) is False


def _make_board(root: Path, slug: str) -> None:
    board = root / "kanban" / "boards" / slug
    board.mkdir(parents=True, exist_ok=True)
    (board / "board.json").write_text("{}\n", encoding="utf-8")


def test_current_board_file_selects_the_same_file_as_the_host(tmp_path):
    root = tmp_path / "hermes"
    _make_board(root, "proj")
    current = root / "kanban" / "current"
    current.parent.mkdir(parents=True, exist_ok=True)
    current.write_text("proj\n", encoding="utf-8")
    env = {"HERMES_HOME": str(root)}
    assert paths.board_db_path(env=env) == root / "kanban" / "boards" / "proj" / "kanban.db"
    assert paths.named_board_missing(env=env) is False


def test_current_board_file_is_ignored_when_missing_or_invalid(tmp_path):
    root = tmp_path / "hermes"
    current = root / "kanban" / "current"
    current.parent.mkdir(parents=True, exist_ok=True)
    current.write_text("ghost\n", encoding="utf-8")
    assert paths.board_db_path(env={"HERMES_HOME": str(root)}) == root / "kanban.db"
    current.write_bytes(b"\xff\xfeinvalid")
    assert paths.board_db_path(env={"HERMES_HOME": str(root)}) == root / "kanban.db"


def test_board_env_rows_match_the_host_and_keep_loud_missing_boards(tmp_path):
    root = tmp_path / "hermes"
    _make_board(root, "proj")
    _make_board(root, "my_board")
    base = {"HERMES_HOME": str(root)}
    default_env = {**base, "HERMES_KANBAN_BOARD": "default"}
    assert paths.board_db_path(env=default_env) == root / "kanban.db"
    assert paths.named_board_missing(env=default_env) is False
    assert (
        paths.board_db_path(env={**base, "HERMES_KANBAN_BOARD": "my_board"})
        == root / "kanban" / "boards" / "my_board" / "kanban.db"
    )
    assert (
        paths.board_db_path(env={**base, "HERMES_KANBAN_BOARD": "PROJ"})
        == root / "kanban" / "boards" / "proj" / "kanban.db"
    )
    missing_env = {**base, "HERMES_KANBAN_BOARD": "ghost"}
    assert paths.board_db_path(env=missing_env) == root / "kanban" / "boards" / "ghost" / "kanban.db"
    assert paths.named_board_missing(env=missing_env) is True
    with pytest.raises(ValueError):
        paths.board_db_path(env={**base, "HERMES_KANBAN_BOARD": "bad board"})


def test_kanban_home_overrides_hermes_home_for_board_resolution():
    env = {
        "HERMES_HOME": "/srv/.hermes",
        "HERMES_KANBAN_HOME": "/srv/kanban-home",
    }
    assert paths.board_db_path(env=env) == Path("/srv/kanban-home/kanban.db")
    assert paths.board_db_path(env={**env, "HERMES_KANBAN_BOARD": "proj"}) == Path(
        "/srv/kanban-home/kanban/boards/proj/kanban.db"
    )
    # State and skill paths keep using HERMES_HOME.
    assert paths.state_dir(env=env) == Path("/srv/.hermes/kanban-ops")


def test_hermes_root_windows_fallback_uses_localappdata(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(Path, "home", lambda: Path("/home/alice"))
    assert paths.hermes_root({"LOCALAPPDATA": "/srv/LocalAppData"}) == Path("/srv/LocalAppData/hermes")
    assert paths.hermes_root({}) == Path("/home/alice/AppData/Local/hermes")
