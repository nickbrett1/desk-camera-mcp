from datetime import UTC, datetime, timedelta
from pathlib import Path

from desk_camera_mcp.store import Store, new_id
from desk_camera_mcp.timeparse import format_utc


def _insert(store: Store, n: int, *, when: datetime, label: str | None = None, note: str | None = None):
    """Insert a synthetic frame row + file (no camera)."""
    frame_id = when.astimezone(UTC).strftime("%Y%m%dT%H%M%S") + f"-{n:04x}"
    path = store.frame_path(frame_id, format_utc(when))
    path.write_bytes(b"\xff\xd8\xff" + str(n).encode())
    store.insert_frame(
        frame_id=frame_id,
        captured_at=format_utc(when),
        label=label,
        note=note,
        width=64,
        height=48,
        size_bytes=path.stat().st_size,
        sha256="0" * 64,
        path=path,
    )
    return frame_id


def test_id_is_sortable():
    earlier = datetime(2026, 12, 17, 10, 0, 0, tzinfo=UTC)
    later = earlier + timedelta(seconds=1)
    ids = [new_id(earlier), new_id(later)]
    assert all(len(i) == 20 for i in ids)
    assert ids[0].endswith(ids[0][-4:])
    assert ids[0][:15] == "20261217T100000"
    assert ids[1][:15] == "20261217T100001"
    assert sorted(ids) == ids


def test_store_creates_dirs(tmp_path: Path):
    store = Store(tmp_path / "d")
    assert store.db_path.exists()
    assert store.frames_dir.is_dir()


def test_insert_and_get(tmp_path: Path):
    store = Store(tmp_path / "d")
    when = datetime(2026, 12, 17, 10, 0, 0, tzinfo=UTC)
    fid = _insert(store, 1, when=when, label="solder", note="board rev2")
    frame = store.get(fid)
    assert frame["label"] == "solder"
    assert frame["note"] == "board rev2"
    assert store.get("nope") is None


def test_latest_and_ordering(tmp_path: Path):
    store = Store(tmp_path / "d")
    base = datetime(2026, 12, 17, 10, 0, 0, tzinfo=UTC)
    ids = [_insert(store, i, when=base + timedelta(seconds=i), label=f"l{i}") for i in range(3)]
    assert store.latest()["id"] == ids[-1]
    rows = store.list_images(limit=10)
    assert [r["id"] for r in rows] == list(reversed(ids))


def test_list_since_until(tmp_path: Path):
    store = Store(tmp_path / "d")
    base = datetime(2026, 12, 17, 10, 0, 0, tzinfo=UTC)
    for i in range(5):
        _insert(store, i, when=base + timedelta(hours=i))
    since = format_utc(base + timedelta(hours=1))
    until = format_utc(base + timedelta(hours=3))
    rows = store.list_images(limit=10, since=since, until=until)
    assert len(rows) == 3


def test_find_by_label_and_query(tmp_path: Path):
    store = Store(tmp_path / "d")
    base = datetime(2026, 12, 17, 10, 0, 0, tzinfo=UTC)
    _insert(store, 1, when=base, label="solder", note="joint A")
    _insert(store, 2, when=base + timedelta(seconds=1), label="board", note="rev2 solder mask")
    _insert(store, 3, when=base + timedelta(seconds=2), label="other", note="nothing here")
    assert len(store.find_images(label="solder")) == 1
    assert len(store.find_images(query="solder")) == 2
    assert len(store.find_images(label="other", query="nothing")) == 1


def test_prune_count_only(tmp_path: Path):
    store = Store(tmp_path / "d", max_frames=3)
    base = datetime(2026, 12, 17, 10, 0, 0, tzinfo=UTC)
    ids = [_insert(store, i, when=base + timedelta(seconds=i)) for i in range(5)]
    deleted = store.prune()
    assert set(deleted) == set(ids[:2])
    remaining = [r["id"] for r in store.list_images(limit=10)]
    assert remaining == list(reversed(ids[2:]))
    day = store.frames_dir / "20261217"
    for old in ids[:2]:
        assert not (day / f"{old}.jpg").exists()
    for kept in ids[2:]:
        assert (day / f"{kept}.jpg").exists()


def test_prune_max_age(tmp_path: Path):
    store = Store(tmp_path / "d", max_frames=100, max_age_days=1)
    now = datetime(2026, 12, 17, 10, 0, 0, tzinfo=UTC)
    old = _insert(store, 1, when=now - timedelta(days=2))
    fresh = _insert(store, 2, when=now - timedelta(hours=1))
    deleted = store.prune(now)
    assert deleted == [old]
    assert store.get(old) is None
    assert store.get(fresh) is not None


def test_delete_removes_row_and_file(tmp_path: Path):
    store = Store(tmp_path / "d")
    fid = _insert(store, 1, when=datetime(2026, 12, 17, 10, 0, 0, tzinfo=UTC))
    day = store.frames_dir / "20261217"
    assert (day / f"{fid}.jpg").exists()
    assert store.delete(fid) is True
    assert store.get(fid) is None
    assert not (day / f"{fid}.jpg").exists()
    assert not day.exists()  # empty day folder is cleaned up
    assert store.delete(fid) is False


def test_stats(tmp_path: Path):
    store = Store(tmp_path / "d", max_frames=50)
    base = datetime(2026, 12, 17, 10, 0, 0, tzinfo=UTC)
    _insert(store, 1, when=base)
    _insert(store, 2, when=base + timedelta(seconds=1))
    s = store.stats()
    assert s["frame_count"] == 2
    assert s["oldest_captured_at"] == format_utc(base)
    assert s["newest_captured_at"] == format_utc(base + timedelta(seconds=1))
    assert s["total_bytes"] > 0


def test_frame_path_groups_by_utc_day(tmp_path: Path):
    store = Store(tmp_path / "d")
    when = datetime(2026, 12, 17, 23, 59, 59, tzinfo=UTC)
    fid = new_id(when)
    path = store.frame_path(fid, format_utc(when))
    assert path == store.frames_dir / "20261217" / f"{fid}.jpg"
    assert path.parent.is_dir()
    # falls back to captured_at when the id has no date prefix
    assert store.frame_path("odd-id", "2026-12-18T01:02:03+00:00") == (
        store.frames_dir / "20261218" / "odd-id.jpg"
    )


def test_migrate_layout_moves_legacy_flat_files(tmp_path: Path):
    data_dir = tmp_path / "d"
    store = Store(data_dir)
    when = datetime(2026, 12, 17, 10, 0, 0, tzinfo=UTC)
    fid = when.strftime("%Y%m%dT%H%M%S") + "-abcd"
    legacy = store.frames_dir / f"{fid}.jpg"
    legacy.write_bytes(b"\xff\xd8\xfflegacy")
    store.insert_frame(
        frame_id=fid,
        captured_at=format_utc(when),
        label=None,
        note=None,
        width=64,
        height=48,
        size_bytes=legacy.stat().st_size,
        sha256="0" * 64,
        path=legacy,
    )
    reopened = Store(data_dir)
    expected = store.frames_dir / "20261217" / f"{fid}.jpg"
    assert expected.is_file()
    assert not legacy.exists()
    assert reopened.get(fid)["path"] == str(expected)
    # already-migrated rows are left alone
    assert Store(data_dir).migrate_layout() == []


def test_camera_column_migration_and_filtering(tmp_path: Path):
    import sqlite3

    d = tmp_path / "legacy"
    d.mkdir()
    conn = sqlite3.connect(d / "desk-camera.db")
    conn.executescript(
        """
        CREATE TABLE frames (
          id TEXT PRIMARY KEY, captured_at TEXT NOT NULL, label TEXT, note TEXT,
          width INTEGER, height INTEGER, bytes INTEGER, sha256 TEXT, path TEXT
        );
        INSERT INTO frames VALUES
          ('20261217T100000-aaaa','2026-12-17T10:00:00+00:00','old',NULL,64,48,3,'x','/p.jpg');
        """
    )
    conn.commit()
    conn.close()

    store = Store(d)
    legacy = store.get("20261217T100000-aaaa")
    assert legacy["camera"] == "overhead"
    assert store.latest(camera="kiyo") is None
    assert store.latest(camera="overhead")["id"] == legacy["id"]

    when = datetime(2026, 12, 17, 11, 0, 0, tzinfo=UTC)
    _insert(store, 2, when=when)
    store.insert_frame(
        frame_id="20261217T110001-bbbb",
        captured_at=format_utc(when),
        label="k",
        note=None,
        width=64,
        height=48,
        size_bytes=1,
        sha256="0" * 64,
        path=store.frame_path("20261217T110001-bbbb", format_utc(when)),
        camera="kiyo",
    )
    assert store.latest(camera="kiyo")["id"] == "20261217T110001-bbbb"
    assert [r["id"] for r in store.list_images(camera="kiyo")] == [
        "20261217T110001-bbbb"
    ]
    assert len(store.list_images(camera="overhead")) == 2
