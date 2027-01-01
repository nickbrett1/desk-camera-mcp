"""SQLite index + JPEG files for captured frames."""

from __future__ import annotations

import os
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS frames (
  id          TEXT PRIMARY KEY,
  captured_at TEXT NOT NULL,
  label       TEXT,
  note        TEXT,
  width       INTEGER,
  height      INTEGER,
  bytes       INTEGER,
  sha256      TEXT,
  path        TEXT,
  camera      TEXT NOT NULL DEFAULT 'overhead'
);
"""

_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_frames_captured_at ON frames (captured_at DESC);
CREATE INDEX IF NOT EXISTS idx_frames_camera_captured_at
  ON frames (camera, captured_at DESC);
"""

_COLUMNS = (
    "id, captured_at, label, note, width, height, bytes, sha256, path, camera"
)

DEFAULT_CAMERA = "overhead"


def new_id(now: datetime | None = None) -> str:
    """Sortable id: ``YYYYMMDDTHHMMSS`` in UTC plus a 4-hex random suffix."""
    now = now or datetime.now(UTC)
    return f"{now.astimezone(UTC).strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(2)}"


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


class Store:
    def __init__(
        self,
        data_dir: Path,
        *,
        max_frames: int = 2000,
        max_age_days: float | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.frames_dir = self.data_dir / "frames"
        self.db_path = self.data_dir / "desk-camera.db"
        self.max_frames = max_frames
        self.max_age_days = max_age_days
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.frames_dir.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            self._migrate_camera_column(conn)
            conn.executescript(_INDEXES)
        self.migrate_layout()

    def _migrate_camera_column(self, conn: sqlite3.Connection) -> None:
        """Add the ``camera`` column to stores created before the Kiyo camera.

        Existing rows predate the second camera and belong to the overhead
        camera, which is the column default.
        """
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(frames)")}
        if "camera" not in cols:
            conn.execute(
                "ALTER TABLE frames ADD COLUMN camera TEXT NOT NULL DEFAULT 'overhead'"
            )

    # -- layout ---------------------------------------------------------

    @staticmethod
    def day_key(frame_id: str, captured_at: str | None = None) -> str:
        """UTC day (``YYYYMMDD``) a frame belongs to, from its id or timestamp."""
        if len(frame_id) >= 8 and frame_id[:8].isdigit():
            return frame_id[:8]
        if captured_at:
            try:
                return datetime.fromisoformat(captured_at).astimezone(UTC).strftime(
                    "%Y%m%d"
                )
            except ValueError:
                pass
        return "unknown"

    def frame_path(self, frame_id: str, captured_at: str | None = None) -> Path:
        """Absolute JPEG path for a frame: ``frames/<YYYYMMDD>/<id>.jpg``.

        Creates the day folder on demand.
        """
        day_dir = self.frames_dir / self.day_key(frame_id, captured_at)
        day_dir.mkdir(parents=True, exist_ok=True)
        return day_dir / f"{frame_id}.jpg"

    def migrate_layout(self) -> list[str]:
        """Move legacy flat ``frames/<id>.jpg`` files into their day folders.

        Rows already store an absolute path, so anything under a day folder is
        left alone. Returns the ids that were moved.
        """
        moved: list[str] = []
        with self._connect() as conn:
            rows = conn.execute("SELECT id, captured_at, path FROM frames").fetchall()
            for row in rows:
                old = Path(row["path"])
                if old.parent != self.frames_dir:
                    continue
                new = self.frame_path(row["id"], row["captured_at"])
                if new == old:
                    continue
                if old.is_file():
                    os.replace(old, new)
                elif new.is_file():
                    pass
                else:
                    continue
                conn.execute(
                    "UPDATE frames SET path = ? WHERE id = ?", (str(new), row["id"])
                )
                moved.append(row["id"])
        return moved

    def _remove_empty_day_dirs(self) -> None:
        for child in self.frames_dir.iterdir():
            if child.is_dir() and len(child.name) == 8 and child.name.isdigit():
                try:
                    child.rmdir()
                except OSError:
                    pass

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # -- writes ---------------------------------------------------------

    def insert_frame(
        self,
        *,
        frame_id: str,
        captured_at: str,
        label: str | None,
        note: str | None,
        width: int,
        height: int,
        size_bytes: int,
        sha256: str,
        path: Path,
        camera: str = DEFAULT_CAMERA,
    ) -> dict[str, Any]:
        with self._connect() as conn:
            conn.execute(
                f"INSERT INTO frames ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    frame_id,
                    captured_at,
                    label,
                    note,
                    width,
                    height,
                    size_bytes,
                    sha256,
                    str(path),
                    camera,
                ),
            )
        frame = self.get(frame_id)
        assert frame is not None
        return frame

    def delete(self, frame_id: str) -> bool:
        """Delete the row and its JPEG. Returns False if the id is unknown."""
        frame = self.get(frame_id)
        if frame is None:
            return False
        with self._connect() as conn:
            conn.execute("DELETE FROM frames WHERE id = ?", (frame_id,))
        path = Path(frame["path"])
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        self._remove_empty_day_dirs()
        return True

    def prune(self, now: datetime | None = None) -> list[str]:
        """Apply retention: newest ``max_frames``, plus optional max age.

        Count-only by default (``max_age_days`` is None). Returns deleted ids.
        """
        now = now or datetime.now(UTC)
        deleted: list[str] = []
        with self._connect() as conn:
            if self.max_age_days is not None and self.max_age_days > 0:
                cutoff = (now - timedelta(days=self.max_age_days)).astimezone(
                    UTC
                ).isoformat(timespec="microseconds")
                rows = conn.execute(
                    "SELECT id FROM frames WHERE captured_at < ? ORDER BY captured_at DESC",
                    (cutoff,),
                ).fetchall()
                deleted.extend(row["id"] for row in rows)
            if self.max_frames >= 0:
                rows = conn.execute(
                    "SELECT id FROM frames ORDER BY captured_at DESC, id DESC LIMIT -1 OFFSET ?",
                    (self.max_frames,),
                ).fetchall()
                deleted.extend(row["id"] for row in rows)
            deleted = list(dict.fromkeys(deleted))
            if deleted:
                placeholders = ",".join("?" for _ in deleted)
                paths = [
                    row["path"]
                    for row in conn.execute(
                        f"SELECT path FROM frames WHERE id IN ({placeholders})",
                        deleted,
                    ).fetchall()
                ]
                conn.execute(
                    f"DELETE FROM frames WHERE id IN ({placeholders})", deleted
                )
            else:
                paths = []
        for path in paths:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                pass
        if paths:
            self._remove_empty_day_dirs()
        return deleted

    # -- reads ----------------------------------------------------------

    def get(self, frame_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {_COLUMNS} FROM frames WHERE id = ?", (frame_id,)
            ).fetchone()
        return _row_to_dict(row) if row else None

    def latest(self, camera: str | None = None) -> dict[str, Any] | None:
        with self._connect() as conn:
            if camera is None:
                row = conn.execute(
                    f"SELECT {_COLUMNS} FROM frames ORDER BY captured_at DESC, id DESC LIMIT 1"
                ).fetchone()
            else:
                row = conn.execute(
                    f"SELECT {_COLUMNS} FROM frames WHERE camera = ? "
                    "ORDER BY captured_at DESC, id DESC LIMIT 1",
                    (camera,),
                ).fetchone()
        return _row_to_dict(row) if row else None

    def list_images(
        self,
        *,
        limit: int = 20,
        since: str | None = None,
        until: str | None = None,
        camera: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if camera is not None:
            clauses.append("camera = ?")
            params.append(camera)
        if since is not None:
            clauses.append("captured_at >= ?")
            params.append(since)
        if until is not None:
            clauses.append("captured_at <= ?")
            params.append(until)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(0, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM frames {where} "
                "ORDER BY captured_at DESC, id DESC LIMIT ?",
                params,
            ).fetchall()
        return [_row_to_dict(row) for row in rows]

    def find_images(
        self,
        *,
        label: str | None = None,
        query: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 20,
        camera: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if camera is not None:
            clauses.append("camera = ?")
            params.append(camera)
        if label is not None:
            clauses.append("label = ?")
            params.append(label)
        if query is not None:
            like = f"%{query}%"
            clauses.append("(label LIKE ? OR note LIKE ?)")
            params.extend([like, like])
        if since is not None:
            clauses.append("captured_at >= ?")
            params.append(since)
        if until is not None:
            clauses.append("captured_at <= ?")
            params.append(until)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(0, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM frames {where} "
                "ORDER BY captured_at DESC, id DESC LIMIT ?",
                params,
            ).fetchall()
        return [_row_to_dict(row) for row in rows]

    def stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS count, COALESCE(SUM(bytes), 0) AS total_bytes, "
                "MIN(captured_at) AS oldest, MAX(captured_at) AS newest FROM frames"
            ).fetchone()
        return {
            "frame_count": row["count"],
            "total_bytes": row["total_bytes"],
            "oldest_captured_at": row["oldest"],
            "newest_captured_at": row["newest"],
        }
