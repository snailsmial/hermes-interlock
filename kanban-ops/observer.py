"""Read-only stall observer: one report per transition, and no repair path at all."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

try:
    from .board_stats import has_tasks_table, open_readonly
    from .paths import board_db_path, named_board_missing, observer_state_path
except ImportError:  # pragma: no cover
    from board_stats import has_tasks_table, open_readonly
    from paths import board_db_path, named_board_missing, observer_state_path

STALL_STATUSES = ("running",)
DEFAULT_STALL_SECONDS = 900
KIND_STALL = "stall"
STATE_VERSION = 2
NO_BOARD = "no board"


@dataclass(frozen=True)
class Observation:
    kind: str
    task_id: str
    status: str
    idle_seconds: int
    signature: str


@dataclass(frozen=True)
class ObserverRun:
    board: Path
    state_path: Path
    board_present: bool
    emitted: tuple[Observation, ...] = ()
    suppressed: tuple[str, ...] = ()
    cleared: tuple[str, ...] = ()
    state_written: bool = False
    error: str = ""


def signature(status: str, started_at: int | None, run_id: int | None) -> str:
    """Identity of one stall *transition*: a new run or restart makes a new signature."""
    start = "" if started_at is None else str(started_at)
    run = "" if run_id is None else str(run_id)
    return f"{status}|{start}|{run}"


def _state_key(board: Path | str) -> str:
    return str(Path(board).expanduser().resolve())


def _empty_document() -> dict:
    return {"version": STATE_VERSION, "boards": {}}


def _read_document(path: Path | str) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty_document()
    if not isinstance(data, dict) or data.get("version") != STATE_VERSION:
        return _empty_document()
    boards = data.get("boards")
    if not isinstance(boards, dict):
        return _empty_document()
    clean: dict[str, dict] = {}
    for board_key, entry in boards.items():
        if not isinstance(entry, dict):
            continue
        stalls = entry.get("stalls")
        if not isinstance(stalls, dict):
            continue
        clean[str(board_key)] = {
            "stalls": {str(task): value for task, value in stalls.items() if isinstance(value, str)}
        }
    return {"version": STATE_VERSION, "boards": clean}


def load_state(path: Path | str, board: Path | str) -> dict[str, str]:
    """Stall records for one resolved board path; damaged files read as empty."""
    entry = _read_document(path)["boards"].get(_state_key(board))
    if not entry:
        return {}
    return dict(entry["stalls"])


def save_state(path: Path | str, board: Path | str, stalls: dict[str, str]) -> bool:
    """Persist one board's stalls atomically, keeping other boards' records."""
    target = Path(path)
    data = _read_document(target)
    key = _state_key(board)
    if stalls:
        data["boards"][key] = {"stalls": dict(sorted(stalls.items()))}
    else:
        data["boards"].pop(key, None)
    boards = {board_key: entry for board_key, entry in sorted(data["boards"].items())}
    payload = json.dumps({"version": STATE_VERSION, "boards": boards}, indent=2) + "\n"
    try:
        if target.is_file() and target.read_text(encoding="utf-8") == payload:
            return False
    except (OSError, ValueError):
        pass
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=target.parent,
        delete=False,
    ) as handle:
        tmp_path = Path(handle.name)
        try:
            handle.write(payload)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
    try:
        tmp_path.replace(target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return True


def _to_epoch(value: object) -> int | None:
    """Convert a host time column (epoch number, epoch string or ISO-8601) to int seconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return int(value)
        except (ValueError, OverflowError):
            return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(float(text))
    except (ValueError, OverflowError):
        pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    try:
        return int(parsed.timestamp())
    except (OverflowError, OSError, ValueError):
        return None


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone()
    return row is not None


def collect_stalls(conn: sqlite3.Connection, now: int, stall_seconds: int) -> tuple[Observation, ...]:
    marks = ", ".join("?" for _ in STALL_STATUSES)
    has_runs = _table_exists(conn, "task_runs")
    if has_runs:
        query = (
            "SELECT t.id, t.status, t.started_at, t.current_run_id, t.last_heartbeat_at, t.created_at, "
            "r.id, r.started_at, r.last_heartbeat_at "
            "FROM tasks AS t LEFT JOIN task_runs AS r "
            "ON r.id = t.current_run_id AND r.task_id = t.id "
            f"WHERE t.status IN ({marks}) ORDER BY t.id"
        )
    else:
        query = (
            "SELECT id, status, started_at, current_run_id, last_heartbeat_at, created_at, "
            "NULL, NULL, NULL "
            f"FROM tasks WHERE status IN ({marks}) ORDER BY id"
        )
    rows = conn.execute(query, STALL_STATUSES)
    found = []
    for (
        task_id,
        status,
        task_started,
        run_id,
        task_heartbeat,
        task_created,
        run_row_id,
        run_started,
        run_heartbeat,
    ) in rows:
        task_start_epoch = _to_epoch(task_started)
        if run_row_id is not None:
            run_start_epoch = _to_epoch(run_started)
            run_heartbeat_epoch = _to_epoch(run_heartbeat)
            run_candidates = [value for value in (run_start_epoch, run_heartbeat_epoch) if value is not None]
            last_seen = max(run_candidates) if run_candidates else None
            effective_start = run_start_epoch if run_start_epoch is not None else task_start_epoch
        else:
            last_seen = None
            effective_start = task_start_epoch
        if last_seen is None:
            task_candidates = [
                value
                for value in (
                    _to_epoch(task_heartbeat),
                    task_start_epoch,
                    _to_epoch(task_created),
                )
                if value is not None
            ]
            last_seen = max(task_candidates) if task_candidates else 0
        idle = max(0, int(now) - last_seen)
        if idle < stall_seconds:
            continue
        found.append(
            Observation(
                kind=KIND_STALL,
                task_id=str(task_id),
                status=str(status),
                idle_seconds=idle,
                signature=signature(str(status), effective_start, run_id),
            )
        )
    return tuple(found)


def observe(
    board: Path | str,
    state: Path | str,
    *,
    now: int | None = None,
    stall_seconds: int = DEFAULT_STALL_SECONDS,
) -> ObserverRun:
    board_path = Path(board).expanduser()
    state_path = Path(state).expanduser()
    clock = int(time.time() if now is None else now)
    previous = load_state(state_path, board_path)
    if not board_path.is_file():
        return ObserverRun(
            board=board_path, state_path=state_path, board_present=False, suppressed=tuple(sorted(previous))
        )
    has_tasks = False
    try:
        conn = open_readonly(board_path)
        try:
            if not has_tasks_table(conn):
                return ObserverRun(
                    board=board_path,
                    state_path=state_path,
                    board_present=False,
                    suppressed=tuple(sorted(previous)),
                )
            has_tasks = True
            observations = collect_stalls(conn, clock, stall_seconds)
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        kind = "schema mismatch" if has_tasks else "unreadable board"
        return ObserverRun(
            board=board_path,
            state_path=state_path,
            board_present=False,
            suppressed=tuple(sorted(previous)),
            error=f"{kind}: {board_path} ({exc})",
        )

    current = {observation.task_id: observation.signature for observation in observations}
    emitted = tuple(item for item in observations if previous.get(item.task_id) != item.signature)
    suppressed = tuple(sorted(item.task_id for item in observations if previous.get(item.task_id) == item.signature))
    cleared = tuple(sorted(set(previous) - set(current)))
    written = save_state(state_path, board_path, current) if current != previous else False
    return ObserverRun(
        board=board_path,
        state_path=state_path,
        board_present=True,
        emitted=emitted,
        suppressed=suppressed,
        cleared=cleared,
        state_written=written,
    )


def render(run: ObserverRun) -> str:
    if run.error:
        return run.error
    if not run.board_present:
        return f"{NO_BOARD}: {run.board} (nothing to observe)"
    lines = [
        f"board: {run.board}",
        f"stalls: {len(run.emitted)} new, {len(run.suppressed)} already reported",
    ]
    lines.extend(
        f"  {item.kind}: {item.task_id} status={item.status} idle={item.idle_seconds}s run={item.signature}"
        for item in run.emitted
    )
    if run.suppressed:
        lines.append(f"  (unchanged: {' '.join(run.suppressed)})")
    lines.append(f"cleared: {' '.join(run.cleared) if run.cleared else '(none)'}")
    return "\n".join(lines)


def report(
    db: str | None = None,
    state: str | None = None,
    *,
    now: int | None = None,
    stall_seconds: int = DEFAULT_STALL_SECONDS,
) -> tuple[str, int]:
    """A missing default board returns 0; a named missing board or bad schema returns 1."""
    try:
        path = board_db_path(db)
    except ValueError as exc:
        return f"error: {exc}", 1
    if named_board_missing(db):
        return f"error: board database missing: {path}", 1
    run = observe(path, observer_state_path(state), now=now, stall_seconds=stall_seconds)
    return render(run), (1 if run.error else 0)
