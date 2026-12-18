"""FastMCP server (streamable-http) plus the small HTTP surface on the same listener.

HTTP routes on the same listener as ``/mcp``:

* ``GET /healthz`` — liveness, plain JSON
* ``GET /stats``   — frame count, bytes, oldest/newest, retention cap, uptime
* ``GET /``        — viewer gallery (newest first, thumbnails, delete button)
* ``GET /frames/{id}.jpg`` — the JPEG itself
* ``GET /apple-touch-icon.png``, ``GET /icon.png`` — the app icon (iOS + favicon)
* ``POST /api/frames/{id}/delete`` — delete row + file (used by the gallery)
* ``POST /api/capture`` — capture a new frame now (the gallery's Capture button)
"""

from __future__ import annotations

import html
import json
from typing import Any

from mcp.server.fastmcp import FastMCP, Image
from mcp.types import CallToolResult, ImageContent, TextContent
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from .capture import CaptureError
from .icon import render_png
from .service import DeskCameraService


def _frame_text(frame: dict[str, Any]) -> str:
    return json.dumps(frame, indent=2)


def _image_result(frame: dict[str, Any], data: bytes) -> CallToolResult:
    image = Image(data=data, format="jpeg").to_image_content()
    return CallToolResult(
        content=[
            image,
            TextContent(type="text", text=_frame_text(frame)),
        ]
    )


def _metadata_result(frames: list[dict[str, Any]]) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(frames, indent=2))]
    )


def build_mcp(service: DeskCameraService) -> FastMCP:
    cfg = service.config
    mcp = FastMCP(
        "desk-camera",
        instructions=(
            "Camera clamped to the desk, pointing down. capture_image takes a new "
            "picture; latest_image gets the newest; list_images / find_images search "
            "metadata; get_image returns the pixels; delete_image removes one frame."
        ),
        host=cfg.host,
        port=cfg.port,
    )

    @mcp.tool()
    def capture_image(label: str | None = None, note: str | None = None) -> CallToolResult:
        """Capture a new frame from the desk camera. Returns the image and metadata."""
        frame = service.capture_image(label=label, note=note)
        return _image_result(frame, service.read_image_bytes(frame))

    @mcp.tool()
    def latest_image() -> CallToolResult:
        """Return the newest captured frame (image + metadata)."""
        frame = service.latest_image()
        if frame is None:
            return CallToolResult(
                content=[TextContent(type="text", text="no frames captured yet")]
            )
        return _image_result(frame, service.read_image_bytes(frame))

    @mcp.tool()
    def list_images(
        limit: int | None = None,
        since: str | None = None,
        until: str | None = None,
    ) -> CallToolResult:
        """List frame metadata, newest first. since/until take a date, ISO datetime, or -2h."""
        frames = service.list_images(limit=limit, since=since, until=until)
        return _metadata_result(frames)

    @mcp.tool()
    def get_image(id: str) -> CallToolResult:
        """Return one frame by id: the image plus its metadata."""
        frame = service.get_image(id)
        if frame is None:
            return CallToolResult(
                content=[TextContent(type="text", text=f"no frame with id {id!r}")]
            )
        return _image_result(frame, service.read_image_bytes(frame))

    @mcp.tool()
    def find_images(
        label: str | None = None,
        query: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int | None = None,
    ) -> CallToolResult:
        """Find frames by label, free-text query over label+note, and time range. Metadata only."""
        frames = service.find_images(
            label=label, query=query, since=since, until=until, limit=limit
        )
        return _metadata_result(frames)

    @mcp.tool()
    def delete_image(id: str) -> CallToolResult:
        """Delete a frame (row and JPEG). This is the only destructive tool."""
        deleted = service.delete_image(id)
        if deleted:
            text = f"deleted {id}"
        else:
            text = f"no frame with id {id!r}"
        return CallToolResult(content=[TextContent(type="text", text=text)])

    return mcp


def _gallery_html(service: DeskCameraService) -> str:
    frames = service.list_images(limit=200)
    cards: list[str] = []
    for frame in frames:
        fid = html.escape(frame["id"], quote=True)
        label = html.escape(frame["label"] or "")
        note = html.escape(frame["note"] or "")
        captured = html.escape(frame["captured_at"] or "")
        size = frame["bytes"] or 0
        dims = f"{frame['width']}×{frame['height']}"
        cards.append(
            f"""
      <div class="card">
        <a href="/frames/{fid}.jpg" target="_blank">
          <img src="/frames/{fid}.jpg" alt="{label or fid}" loading="lazy">
        </a>
        <div class="meta">
          <div class="id">{fid}</div>
          <div class="when">{captured}</div>
          <div class="label">{label}</div>
          <div class="note">{note}</div>
          <div class="size">{dims} · {size} bytes</div>
          <button onclick="del('{fid}')">delete</button>
        </div>
      </div>"""
        )
    body = "\n".join(cards) if cards else "<p>No frames captured yet.</p>"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#2b2f6b">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Desk Camera">
<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png">
<link rel="icon" type="image/png" sizes="180x180" href="/icon.png">
<title>desk-camera</title>
<style>
  body {{ font-family: system-ui, sans-serif; margin: 1.5rem; background: #111; color: #eee; }}
  .top {{ display: flex; align-items: center; gap: 1rem; margin-bottom: 1rem; }}
  h1 {{ margin: 0; font-size: 1.3rem; }}
  .capture {{ background: #1f7a6f; color: #fff; border: 0; padding: 0.5rem 1rem; border-radius: 6px; font-size: 0.9rem; cursor: pointer; }}
  .capture[disabled] {{ opacity: 0.6; cursor: wait; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); gap: 1rem; }}
  .card {{ background: #1c1c1c; border-radius: 8px; overflow: hidden; }}
  .card img {{ width: 100%; height: 180px; object-fit: cover; display: block; background: #000; }}
  .meta {{ padding: 0.6rem; font-size: 0.8rem; line-height: 1.35; }}
  .id {{ font-family: monospace; color: #9ad; }}
  .when {{ color: #999; }}
  .label {{ font-weight: 600; }}
  .note {{ color: #ccc; }}
  .size {{ color: #888; margin-bottom: 0.4rem; }}
  button {{ background: #633; color: #fff; border: 0; padding: 0.3rem 0.7rem; border-radius: 4px; cursor: pointer; }}
</style>
</head>
<body>
<div class="top">
<h1>desk-camera <span id="count">{len(frames)}</span> frames</h1>
<button id="capture" class="capture" onclick="shoot()">Capture now</button>
</div>
<div class="grid">{body}
</div>
<script>
async function shoot() {{
  const b = document.getElementById('capture');
  b.disabled = true; b.textContent = 'Capturing…';
  try {{
    const r = await fetch('/api/capture', {{method: 'POST'}});
    if (r.ok) {{ location.reload(); return; }}
    alert('capture failed: ' + r.status);
  }} catch (e) {{ alert('capture failed: ' + e); }}
  b.disabled = false; b.textContent = 'Capture now';
}}
async function del(id) {{
  if (!confirm('Delete ' + id + '?')) return;
  const r = await fetch('/api/frames/' + encodeURIComponent(id) + '/delete', {{method: 'POST'}});
  if (r.ok) location.reload(); else alert('delete failed: ' + r.status);
}}
</script>
</body>
</html>"""


def create_http_app(service: DeskCameraService) -> Starlette:
    """The MCP streamable-http app with /healthz, /stats and the gallery added."""
    mcp = build_mcp(service)
    app = mcp.streamable_http_app()

    async def healthz(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def stats(_request: Request) -> JSONResponse:
        return JSONResponse(service.stats())

    async def gallery(_request: Request) -> HTMLResponse:
        return HTMLResponse(_gallery_html(service))

    async def frame_file(_request: Request) -> Response:
        frame_id = _request.path_params["frame_id"]
        frame = service.get_image(frame_id)
        if frame is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        try:
            data = service.read_image_bytes(frame)
        except FileNotFoundError:
            return JSONResponse({"error": "file missing"}, status_code=404)
        return Response(content=data, media_type="image/jpeg")

    async def capture_now(_request: Request) -> Response:
        try:
            frame = await run_in_threadpool(service.capture_image)
        except CaptureError as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)
        if _wants_html(_request):
            return RedirectResponse("/", status_code=303)
        return JSONResponse(frame)

    async def apple_touch_icon(_request: Request) -> Response:
        return Response(content=render_png(180), media_type="image/png")

    async def delete_frame(_request: Request) -> Response:
        frame_id = _request.path_params["frame_id"]
        deleted = service.delete_image(frame_id)
        if not deleted:
            return JSONResponse({"deleted": False}, status_code=404)
        if _wants_html(_request):
            return RedirectResponse("/", status_code=303)
        return JSONResponse({"deleted": True})

    app.router.routes.extend(
        [
            Route("/", gallery, methods=["GET"]),
            Route("/healthz", healthz, methods=["GET"]),
            Route("/stats", stats, methods=["GET"]),
            Route("/frames/{frame_id}.jpg", frame_file, methods=["GET"]),
            Route("/apple-touch-icon.png", apple_touch_icon, methods=["GET"]),
            Route("/icon.png", apple_touch_icon, methods=["GET"]),
            Route("/api/frames/{frame_id}/delete", delete_frame, methods=["POST"]),
            Route("/api/capture", capture_now, methods=["POST"]),
        ]
    )
    return app


def _wants_html(request: Request) -> bool:
    accept = request.headers.get("accept", "")
    return "text/html" in accept and "application/json" not in accept


__all__ = ["build_mcp", "create_http_app", "ImageContent"]
