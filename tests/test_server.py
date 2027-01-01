"""MCP tool surface and the HTTP endpoints (gallery, /stats, /healthz)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from desk_camera_mcp.config import Config
from desk_camera_mcp.server import build_mcp, create_http_app
from desk_camera_mcp.service import DeskCameraService

EXPECTED_TOOLS = {
    "capture_image",
    "capture_kiyo_image",
    "latest_image",
    "list_images",
    "get_image",
    "find_images",
    "delete_image",
}


@pytest.fixture
def app_service(config: Config, fake_imagesnap, tmp_path: Path):
    cfg = Config(
        data_dir=config.data_dir,
        imagesnap=str(fake_imagesnap.path),
        capture_timeout=5.0,
        host="127.0.0.1",
        port=0,
        jpegtran=config.jpegtran,
    )
    return DeskCameraService(cfg)


def test_tool_list_is_exactly_the_expected_tools(app_service):
    mcp = build_mcp(app_service)
    tools = asyncio.run(mcp.list_tools())
    assert {t.name for t in tools} == EXPECTED_TOOLS
    assert "describe_image" not in {t.name for t in tools}


def test_capture_image_returns_image_block(app_service):
    mcp = build_mcp(app_service)
    result = asyncio.run(mcp.call_tool("capture_image", {"label": "solder"}))
    content = getattr(result, "content", result)
    types = [getattr(c, "type", None) for c in content]
    assert "image" in types
    image = next(c for c in content if c.type == "image")
    assert image.mimeType == "image/jpeg"
    assert image.data  # base64 payload
    text = next(c for c in content if c.type == "text")
    meta = json.loads(text.text)
    assert meta["label"] == "solder"
    assert meta["width"] == 64


def test_latest_and_get_image(app_service):
    mcp = build_mcp(app_service)
    empty = asyncio.run(mcp.call_tool("latest_image", {}))
    content = getattr(empty, "content", empty)
    assert "no frames" in content[0].text

    asyncio.run(mcp.call_tool("capture_image", {"label": "one"}))
    latest = asyncio.run(mcp.call_tool("latest_image", {}))
    content = getattr(latest, "content", latest)
    assert any(c.type == "image" for c in content)
    frame = app_service.latest_image()

    got = asyncio.run(mcp.call_tool("get_image", {"id": frame["id"]}))
    content = getattr(got, "content", got)
    assert any(c.type == "image" for c in content)

    missing = asyncio.run(mcp.call_tool("get_image", {"id": "nope"}))
    content = getattr(missing, "content", missing)
    assert "no frame" in content[0].text


def test_list_find_delete_tools(app_service):
    mcp = build_mcp(app_service)
    first = app_service.capture_image(label="solder", note="joint A")
    app_service.capture_image(label="board", note="rev2")

    listed = asyncio.run(mcp.call_tool("list_images", {"limit": 1}))
    content = getattr(listed, "content", listed)
    rows = json.loads(content[0].text)
    assert len(rows) == 1

    found = asyncio.run(mcp.call_tool("find_images", {"query": "joint"}))
    content = getattr(found, "content", found)
    rows = json.loads(content[0].text)
    assert [r["id"] for r in rows] == [first["id"]]

    deleted = asyncio.run(mcp.call_tool("delete_image", {"id": first["id"]}))
    content = getattr(deleted, "content", deleted)
    assert "deleted" in content[0].text
    assert app_service.get_image(first["id"]) is None


def test_http_healthz_and_stats(app_service):
    app = create_http_app(app_service)
    app_service.capture_image(label="x")
    with TestClient(app) as client:
        r = client.get("/healthz")
        assert r.status_code == 200
        assert r.json() == {"status": "ok"}

        r = client.get("/stats")
        assert r.status_code == 200
        stats = r.json()
        assert stats["frame_count"] == 1
        assert stats["retention_cap"] == 2000
        assert stats["uptime_seconds"] >= 0
        assert "total_bytes" in stats
        assert "oldest_captured_at" in stats
        assert "newest_captured_at" in stats
        assert set(stats["live"]) == {"fresh", "age_seconds", "paused", "stalled"}


def test_gallery_page_and_delete(app_service):
    frame = app_service.capture_image(label="solder <b>", note="note")
    app = create_http_app(app_service)
    with TestClient(app) as client:
        r = client.get("/")
        assert r.status_code == 200
        assert frame["id"] in r.text
        # label is escaped
        assert "solder &lt;b&gt;" in r.text

        img = client.get(f"/frames/{frame['id']}.jpg")
        assert img.status_code == 200
        assert img.headers["content-type"] == "image/jpeg"
        assert img.content.startswith(b"\xff\xd8\xff")

        r = client.post(f"/api/frames/{frame['id']}/delete")
        assert r.status_code == 200
        assert r.json() == {"deleted": True}
        assert app_service.get_image(frame["id"]) is None
        assert not Path(frame["path"]).exists()

        assert client.post(f"/api/frames/{frame['id']}/delete").status_code == 404
        assert client.get(f"/frames/{frame['id']}.jpg").status_code == 404


def test_gallery_capture_button_and_api_capture(app_service):
    app = create_http_app(app_service)
    with TestClient(app) as client:
        assert "id=\"capture\"" in client.get("/").text
        assert "/api/capture" in client.get("/").text

        r = client.post("/api/capture")
        assert r.status_code == 200
        frame = r.json()
        assert frame["width"] > 0 and Path(frame["path"]).exists()
        assert app_service.get_image(frame["id"]) is not None
        assert frame["id"] in client.get("/").text

        # HTML clients get redirected back to the gallery.
        r = client.post("/api/capture", headers={"accept": "text/html"}, follow_redirects=False)
        assert r.status_code == 303
        assert len(app_service.list_images()) == 2


def test_live_preview_endpoint_does_not_store(app_service):
    app = create_http_app(app_service)
    app_service.capture_image(label="one")
    with TestClient(app) as client:
        page = client.get("/").text
        assert 'id="live"' in page
        assert 'class="when" datetime=' in page
        assert 'data-captured-at="' in page
        assert "function groupDays()" in page
        assert "document.createElement('details')" in page
        assert 'id="frames"' in page

        r = client.get("/api/preview.jpg")
        assert r.status_code == 200
        assert r.headers["content-type"] == "image/jpeg"
        assert r.content.startswith(b"\xff\xd8\xff")
        assert r.headers["x-captured-at"].endswith("+00:00")
        # A preview is never recorded as a frame.
        assert len(app_service.list_images()) == 1
        assert len(list((app_service.config.data_dir / "frames").rglob("*.jpg"))) == 1


def test_preview_prefers_live_frame(app_service):
    live = app_service.config.live_file
    live.write_bytes(b"\xff\xd8\xffLIVE")
    app = create_http_app(app_service)
    with TestClient(app) as client:
        page = client.get("/").text
        assert "/api/live.mjpg" in page
        assert 'id="live-expand"' in page
        assert 'class="live-expand"' in page
        assert "requestFullscreen" in page
        r = client.get("/api/preview.jpg")
        assert r.status_code == 200
        assert r.headers["content-type"] == "image/jpeg"
        assert r.content == b"\xff\xd8\xffLIVE"
        assert r.headers["x-captured-at"].endswith("+00:00")
        assert app_service.list_images() == []


def test_stale_live_frame_falls_back_to_capture(app_service):
    import os
    import time

    live = app_service.config.live_file
    live.write_bytes(b"\xff\xd8\xffOLD")
    old = time.time() - 60
    os.utime(live, (old, old))
    app = create_http_app(app_service)
    with TestClient(app) as client:
        r = client.get("/api/preview.jpg")
        assert r.status_code == 200
        assert r.content.startswith(b"\xff\xd8\xff")
        assert r.content.endswith(b"ROT180")
        assert app_service.list_images() == []


def test_apple_touch_icon_and_favicon(app_service):
    app = create_http_app(app_service)
    with TestClient(app) as client:
        for path in ("/apple-touch-icon.png", "/icon.png"):
            r = client.get(path)
            assert r.status_code == 200
            assert r.headers["content-type"] == "image/png"
            assert r.content.startswith(b"\x89PNG\r\n\x1a\n")
            # IHDR width/height both 180
            assert r.content[16:24] == (180).to_bytes(4, "big") * 2
        assert 'rel="apple-touch-icon"' in client.get("/").text
        page = client.get("/").text
        assert 'href="/theme.css"' in page
        css = client.get("/theme.css")
        assert css.status_code == 200
        assert css.headers["content-type"].startswith("text/css")
        assert "--bg: #0b1220" in css.text
        assert ".card" in css.text


def test_mcp_endpoint_available_over_http(app_service):
    """The /mcp streamable-http endpoint is mounted on the same app."""
    app = create_http_app(app_service)
    paths = [getattr(r, "path", "") for r in app.routes]
    assert "/mcp" in paths


def test_capture_kiyo_tool_and_error(app_service, monkeypatch):
    mcp = build_mcp(app_service)
    result = asyncio.run(mcp.call_tool("capture_kiyo_image", {"label": "face"}))
    content = getattr(result, "content", result)
    assert any(c.type == "image" for c in content)
    text = next(c for c in content if c.type == "text")
    assert json.loads(text.text)["camera"] == "kiyo"

    monkeypatch.setattr(app_service, "_probe_devices", lambda: [])
    err = asyncio.run(mcp.call_tool("capture_kiyo_image", {}))
    assert getattr(err, "isError", False) is True
    text = getattr(err, "content", err)[0].text
    assert "absent" in text


def test_gallery_groups_frames_by_source_camera(app_service):
    app_service.capture_image(label="under the clamp")
    app_service.capture_kiyo_image(label="at the monitor")
    app = create_http_app(app_service)
    with TestClient(app) as client:
        page = client.get("/").text
        frame = app_service.latest_image(camera="kiyo")
        kiyo_jpeg = client.get(f"/frames/{frame['id']}.jpg")
    frames_html = page.split('<div id="frames">', 1)[1]
    # One section per camera, newest camera first.
    assert 'class="cam-group" open data-camera="kiyo"' in frames_html
    assert 'class="cam-group" open data-camera="overhead"' in frames_html
    assert frames_html.index('data-camera="kiyo"') < frames_html.index('data-camera="overhead"')
    # Each section has its own day-folder container and title.
    assert 'class="days" data-camera="kiyo"' in frames_html
    assert 'class="days" data-camera="overhead"' in frames_html
    assert "Kiyo Pro Ultra" in frames_html
    assert "under the clamp" in frames_html and "at the monitor" in frames_html
    # The day-foldering runs per camera section, not across the whole list.
    assert "function groupDays()" in page
    assert "groupDaysIn" in page
    # Gallery thumbnails are served from the stored (already rotated) files.
    assert kiyo_jpeg.status_code == 200
    assert kiyo_jpeg.content.endswith(b"ROT180")


def test_gallery_opens_frames_in_an_in_page_viewer_with_a_close_button(app_service):
    frame = app_service.capture_image(label="open me")
    app = create_http_app(app_service)
    with TestClient(app) as client:
        page = client.get("/").text
    # The card opens the overlay instead of navigating to the raw JPEG (a
    # standalone web app has no back button to return from it).
    assert f"openViewer(event, '{frame['id']}')" in page
    assert 'target="_blank"' not in page.split('class="card frame"', 1)[1].split("</div>", 1)[0]
    # The overlay exists, is hidden until opened, and has an explicit Close button.
    assert 'id="viewer"' in page
    assert 'id="viewer-close"' in page
    assert ">Close</button>" in page
    assert "function openViewer" in page
    assert "function closeViewer" in page
    # The raw frame URL still works (progressive enhancement).
    assert f"/frames/{frame['id']}.jpg" in page


def test_cameras_endpoint_and_gallery_shows_both_cameras(app_service, monkeypatch):
    app_service.capture_image(label="desk shot")
    app_service.capture_kiyo_image(label="face shot")
    monkeypatch.setattr(
        app_service,
        "_probe_devices",
        lambda: [
            {"name": "UVC Camera", "uniqueID": "u1", "inUse": False},
            {"name": "Razer Kiyo Pro Ultra", "uniqueID": "k1", "inUse": True},
        ],
    )
    app_service.camera_status(force=True)
    app = create_http_app(app_service)
    with TestClient(app) as client:
        page = client.get("/").text
        assert 'id="capture"' in page
        assert 'id="capture-kiyo"' in page
        assert 'id="status-overhead"' in page
        assert 'id="status-kiyo"' in page
        assert "available" in page and "busy" in page
        assert "/api/capture/kiyo" in page
        assert "desk shot" in page and "face shot" in page

        r = client.get("/api/cameras")
        assert r.status_code == 200
        data = r.json()
        assert data["overhead"]["status"] == "available"
        assert data["kiyo"]["status"] == "busy"
        assert data["kiyo"]["latest"]["label"] == "face shot"

        # Busy Kiyo returns a clear error over HTTP, not a hang/500.
        r = client.post("/api/capture/kiyo")
        assert r.status_code == 502
        assert "busy" in r.json()["error"]

        # Once free again, the route captures and stores a kiyo frame.
        monkeypatch.setattr(
            app_service,
            "_probe_devices",
            lambda: [
                {"name": "UVC Camera", "uniqueID": "u1", "inUse": False},
                {"name": "Razer Kiyo Pro Ultra", "uniqueID": "k1", "inUse": False},
            ],
        )
        app_service.camera_status(force=True)
        r = client.post("/api/capture/kiyo")
        assert r.status_code == 200
        assert r.json()["camera"] == "kiyo"


def test_gallery_shows_a_live_panel_for_each_camera_with_stills_only_below(
    app_service: DeskCameraService,
):
    frame = app_service.capture_image(label="desk shot")
    kiyo = app_service.capture_kiyo_image(label="face shot")
    app = create_http_app(app_service)
    with TestClient(app) as client:
        page = client.get("/").text
    live_html = page.split('<div class="lives">', 1)[1].split('<div id="frames">', 1)[0]
    frames_html = page.split('<div id="frames">', 1)[1]
    # Both cameras get their own live panel with stream, pause, expand, status
    # pill and capture button.
    for cam, suffix in (("overhead", ""), ("kiyo", "-kiyo")):
        assert f'id="live-panel-{cam}"' in live_html
        assert f'id="live{suffix}"' in live_html
        assert f'id="live-status{suffix}"' in live_html
        assert f'id="live-dot{suffix}"' in live_html
        assert f'id="live-toggle{suffix}"' in live_html
        assert f'id="live-expand{suffix}"' in live_html
        assert f'id="status-{cam}"' in live_html
    assert 'id="capture"' in live_html and 'id="capture-kiyo"' in live_html
    assert "/api/live.mjpg" in page
    assert "/api/live/kiyo.mjpg" in page
    # He wants all stills in the camera-grouped folders below, not as
    # snapshot thumbnails up in the live panels.
    assert "/frames/" not in live_html
    assert frame["id"] not in live_html
    assert kiyo["id"] not in live_html
    assert frame["id"] in frames_html
    assert kiyo["id"] in frames_html


def test_live_endpoints_for_both_cameras_are_routed(app_service):
    app = create_http_app(app_service)
    paths = {getattr(r, "path", "") for r in app.routes}
    assert "/api/live.mjpg" in paths
    assert "/api/live/kiyo.mjpg" in paths

    app_service.config.kiyo_live_file.write_bytes(b"\xff\xd8\xffKIYO")
    with TestClient(app) as client:
        r = client.get("/stats")
        assert r.status_code == 200
        stats = r.json()
        assert "live_kiyo" in stats
        assert set(stats["live_kiyo"]) == {"fresh", "age_seconds", "paused", "stalled"}
        # A kiyo viewer lease powers the kiyo pause flag only.
        app_service.live_idle()
        assert app_service.config.kiyo_live_pause.exists()
        assert app_service.config.live_pause.exists()
