"""FastMCP server (streamable-http) plus the small HTTP surface on the same listener.

HTTP routes on the same listener as ``/mcp``:

* ``GET /healthz`` — liveness, plain JSON
* ``GET /stats``   — frame count, bytes, oldest/newest, retention cap, uptime
* ``GET /``        — viewer gallery (newest first, thumbnails, delete button)
* ``GET /frames/{id}.jpg`` — the JPEG itself
* ``GET /theme.css`` — the house design-language theme (``@nb/theme``)
* ``GET /apple-touch-icon.png``, ``GET /icon.png`` — the app icon (iOS + favicon)
* ``POST /api/frames/{id}/delete`` — delete row + file (used by the gallery)
* ``POST /api/capture`` — capture a new frame now (the gallery's Capture button)
* ``GET /api/preview.jpg`` — live view: one fresh frame, never stored
* ``GET /api/live.mjpg`` — live view (overhead): MJPEG stream from the live helper
* ``GET /api/live/kiyo.mjpg`` — live view (Kiyo): MJPEG stream from the Kiyo helper
"""

from __future__ import annotations

import asyncio
import html
import json
import time
from typing import Any

from mcp.server.fastmcp import FastMCP, Image
from mcp.types import CallToolResult, ImageContent, TextContent
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Route

from .capture import CaptureError
from .icon import render_png
from .service import DeskCameraService
from .theme import THEME_CSS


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
            "picture; capture_kiyo_image takes a picture from the Razer Kiyo Pro "
            "Ultra face/eye-level camera (may be absent or busy); latest_image gets "
            "the newest; list_images / find_images search metadata; get_image "
            "returns the pixels; delete_image removes one frame."
        ),
        host=cfg.host,
        port=cfg.port,
    )

    @mcp.tool()
    def capture_image(label: str | None = None, note: str | None = None) -> CallToolResult:
        """Capture a new frame from the desk camera (overhead). Returns the image and metadata."""
        frame = service.capture_image(label=label, note=note)
        return _image_result(frame, service.read_image_bytes(frame))

    @mcp.tool()
    def capture_kiyo_image(
        label: str | None = None, note: str | None = None
    ) -> CallToolResult:
        """Capture a frame from the Razer Kiyo Pro Ultra (face/eye-level camera), <=1080p.

        Separate tool so it can be allowlisted independently. On-demand still
        only. Returns a clear error if the camera is absent, busy (in use by
        another app such as Teams/Meet), or its privacy shutter is closed.
        """
        try:
            frame = service.capture_kiyo_image(label=label, note=note)
        except CaptureError as exc:
            return CallToolResult(
                content=[TextContent(type="text", text=f"kiyo capture failed: {exc}")],
                isError=True,
            )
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


_STATUS_PILL = {"available": "ok", "busy": "warn", "absent": "bad"}


_EXPAND_ICONS = (
    '<svg class="icon-expand" viewBox="0 0 24 24" width="18" height="18" aria-hidden="true">'
    '<path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5" fill="none" stroke="currentColor" '
    'stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>'
    '<svg class="icon-collapse" viewBox="0 0 24 24" width="18" height="18" aria-hidden="true">'
    '<path d="M9 4v5H4M15 4v5h5M9 20v-5H4M15 20v-5h5" fill="none" stroke="currentColor" '
    'stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>'
)


def _live_panel(
    key: str,
    spec: dict[str, Any],
    *,
    title: str,
    suffix: str,
    button_id: str,
    button_label: str,
) -> str:
    """One camera's live-view card: stream, status pill, Pause, Capture.

    No still snapshot here: every still lives in the camera-grouped day
    folders below the live panels. The live stream itself is requested by
    the page's script (see makeLive), so nothing is streamed until JS runs.
    """
    status = str(spec.get("status") or "unknown")
    cls = _STATUS_PILL.get(status, "")
    pill_class = f"pill {cls}".strip()
    device = html.escape(str(spec.get("device") or ""))
    cam = html.escape(key, quote=True)
    return f"""
  <div class="card live" id="live-panel-{cam}" data-camera="{cam}">
    <div class="live-head">
      <span class="live-dot" id="live-dot{suffix}"></span>
      <span class="micro">{html.escape(title)}</span>
      <span class="{pill_class}" id="status-{cam}">{html.escape(status)}</span>
    </div>
    <div class="live-stage">
      <img id="live{suffix}" alt="Live view: {html.escape(title)}">
      <button id="live-expand{suffix}" class="live-expand" type="button" aria-label="Full screen" title="Full screen">{_EXPAND_ICONS}</button>
    </div>
    <div class="live-foot">
      <span id="live-status{suffix}" class="live-status hint">starting…</span>
      <button id="live-toggle{suffix}" class="btn" type="button">Pause</button>
      <button id="{button_id}" class="btn primary" type="button">{button_label}</button>
    </div>
    <div class="live-device hint num">{device}</div>
  </div>"""


_CAMERA_TITLES = {"overhead": "Overhead", "kiyo": "Kiyo Pro Ultra"}


def _frame_card(frame: dict[str, Any]) -> str:
    fid = html.escape(frame["id"], quote=True)
    label = html.escape(frame["label"] or "")
    note = html.escape(frame["note"] or "")
    captured = html.escape(frame["captured_at"] or "")
    camera = html.escape(frame.get("camera") or "overhead")
    size = frame["bytes"] or 0
    dims = f"{frame['width']}×{frame['height']}"
    return f"""
      <div class="card frame" data-captured-at="{captured}" data-camera="{camera}">
        <a href="/frames/{fid}.jpg" onclick="return openViewer(event, '{fid}')">
          <img src="/frames/{fid}.jpg" alt="{label or fid}" loading="lazy">
        </a>
        <div class="meta">
          <div class="id num">{fid}</div>
          <time class="when" datetime="{captured}">{captured}</time>
          <div class="label">{label}</div>
          <div class="note">{note}</div>
          <div class="size hint">{camera} · {dims} · {size} bytes</div>
          <button class="btn" onclick="del('{fid}')">Delete</button>
        </div>
      </div>"""


def _gallery_html(service: DeskCameraService) -> str:
    frames = service.list_images(limit=200)
    # Group the frames by source camera; within each camera the client-side
    # groupDays() folds them into collapsible local-day folders. Frames come
    # newest-first, so the camera with the newest shot gets the first section.
    by_camera: dict[str, list[dict[str, Any]]] = {}
    for frame in frames:
        by_camera.setdefault(str(frame.get("camera") or "overhead"), []).append(frame)
    sections: list[str] = []
    for key, cam_frames in by_camera.items():
        cam_attr = html.escape(key, quote=True)
        title = html.escape(_CAMERA_TITLES.get(key, key))
        cards = "\n".join(_frame_card(f) for f in cam_frames)
        sections.append(
            f"""
<details class="cam-group" open data-camera="{cam_attr}">
  <summary class="cam-group-head">
    <h2 class="section-title">{title}</h2>
    <span class="pill">{len(cam_frames)}</span>
  </summary>
  <div class="days" data-camera="{cam_attr}">{cards}
  </div>
</details>"""
        )
    body = (
        "\n".join(sections)
        if sections
        else '<p class="hint">No frames captured yet.</p>'
    )
    cameras = service.cameras()
    live_panels = "".join(
        [
            _live_panel(
                "overhead",
                cameras["overhead"],
                title="Overhead live view",
                suffix="",
                button_id="capture",
                button_label="Capture overhead",
            ),
            _live_panel(
                "kiyo",
                cameras["kiyo"],
                title="Kiyo live view",
                suffix="-kiyo",
                button_id="capture-kiyo",
                button_label="Capture Kiyo",
            ),
        ]
    )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0b1220">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Desk Camera">
<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png">
<link rel="icon" type="image/png" sizes="180x180" href="/icon.png">
<link rel="stylesheet" href="/theme.css">
<title>desk-camera</title>
<style>
  /* Layout only — colours, type, radii and primitives come from /theme.css (the house theme). */
  body {{ padding: calc(14px + var(--safe-top)) calc(14px + var(--safe-right)) calc(28px + var(--safe-bottom)) calc(14px + var(--safe-left)); }}
  .top {{ display: flex; align-items: center; flex-wrap: wrap; gap: 8px; margin-bottom: 12px; }}
  .top h1 {{ margin: 0; }}
  /* Two live panels side by side (overhead + Kiyo); they wrap on narrow screens. */
  .lives {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 12px; margin-bottom: 14px; }}
  .live {{ padding: 10px; display: flex; flex-direction: column; gap: 6px; min-width: 0; }}
  .live-head {{ display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }}
  .live-head .micro {{ flex: 1; }}
  .live-dot {{ width: 7px; height: 7px; border-radius: 50%; background: var(--bad); }}
  .live-dot.paused {{ background: var(--neutral); }}
  .live-foot {{ display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }}
  .live-status {{ flex: 1; min-width: 0; }}
  .live-device {{ overflow-wrap: anywhere; }}
  .live-stage {{ background: var(--bg-sunken); border: 1px solid var(--line); border-radius: var(--radius-sm); overflow: hidden; aspect-ratio: 16 / 9; display: flex; align-items: center; justify-content: center; }}
  /* Expanded (CSS fallback when the Fullscreen API is unavailable, e.g. iOS Safari) */
  .live.expanded {{ position: fixed; inset: 0; z-index: 1000; max-width: none; margin: 0; border-radius: 0; border: 0; background: var(--bg); display: flex; flex-direction: column; padding: calc(10px + var(--safe-top)) calc(10px + var(--safe-right)) calc(10px + var(--safe-bottom)) calc(10px + var(--safe-left)); }}
  .live.expanded .live-stage {{ flex: 1; aspect-ratio: auto; min-height: 0; }}
  /* Native fullscreen */
  .live:fullscreen {{ max-width: none; width: 100%; height: 100%; margin: 0; border-radius: 0; border: 0; background: var(--bg); display: flex; flex-direction: column; padding: calc(10px + var(--safe-top)) calc(10px + var(--safe-right)) calc(10px + var(--safe-bottom)) calc(10px + var(--safe-left)); }}
  .live:fullscreen .live-stage {{ flex: 1; aspect-ratio: auto; min-height: 0; }}
  .live::backdrop {{ background: var(--bg); }}
  .live-stage img {{ width: 100%; height: 100%; object-fit: contain; display: block; }}
  .live-stage {{ position: relative; }}
  /* YouTube-style control overlaid on the frame: bottom-right corner. */
  .live-expand {{ position: absolute; right: 8px; bottom: 8px; display: inline-flex; align-items: center; justify-content: center; width: 34px; height: 34px; padding: 0; background: rgba(2, 6, 16, 0.62); color: var(--ink); border: 1px solid var(--line); border-radius: var(--radius-sm); cursor: pointer; opacity: 0.75; transition: opacity 0.15s ease, background 0.15s ease; }}
  .live-stage:hover .live-expand, .live-expand:focus-visible {{ opacity: 1; background: rgba(2, 6, 16, 0.85); }}
  @media (hover: none) {{ .live-expand {{ opacity: 1; }} }}
  .live-expand .icon-collapse {{ display: none; }}
  .live.expanded .live-expand .icon-expand, .live:fullscreen .live-expand .icon-expand {{ display: none; }}
  .live.expanded .live-expand .icon-collapse, .live:fullscreen .live-expand .icon-collapse {{ display: block; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); gap: 12px; }}
  .day {{ margin-bottom: 14px; }}
  .day > summary, .cam-group > summary {{ list-style: none; cursor: pointer; display: flex; align-items: center; gap: 8px; margin: 14px 0 8px; padding: 4px 0; user-select: none; }}
  .day > summary::-webkit-details-marker, .cam-group > summary::-webkit-details-marker {{ display: none; }}
  .day > summary::before, .cam-group > summary::before {{ content: ''; width: 0; height: 0; border-left: 5px solid var(--ink-muted); border-top: 4px solid transparent; border-bottom: 4px solid transparent; transition: transform 0.12s ease; }}
  .day[open] > summary::before, .cam-group[open] > summary::before {{ transform: rotate(90deg); }}
  .day > summary:hover .section-title, .cam-group > summary:hover .section-title {{ color: var(--ink); }}
  .day > summary .section-title, .cam-group > summary .section-title {{ margin: 0; }}
  .day > summary .pill, .cam-group > summary .pill {{ margin-left: auto; }}
  .cam-group {{ margin-bottom: 18px; }}
  .cam-group > summary {{ margin-top: 18px; }}
  .cam-group > summary .section-title {{ font-size: 1.05rem; }}
  #frames > p {{ margin: 0; }}
  .frame {{ overflow: hidden; }}
  .frame > a {{ display: block; cursor: zoom-in; }}
  .frame img {{ width: 100%; height: 180px; object-fit: cover; display: block; background: var(--bg-sunken); }}
  /* In-page frame viewer: the standalone web app has no browser back button,
     so tapping a frame opens an overlay with an explicit Close button (Esc,
     backdrop tap and browser back also close it). */
  .viewer {{ position: fixed; inset: 0; z-index: 2000; background: rgba(2, 6, 16, 0.94); display: flex; flex-direction: column; gap: 10px; padding: calc(10px + var(--safe-top)) calc(10px + var(--safe-right)) calc(10px + var(--safe-bottom)) calc(10px + var(--safe-left)); }}
  .viewer[hidden] {{ display: none; }}
  .viewer-bar {{ display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }}
  .viewer-meta {{ flex: 1; min-width: 0; color: var(--ink-dim); overflow-wrap: anywhere; }}
  .viewer-stage {{ flex: 1; min-height: 0; display: flex; align-items: center; justify-content: center; }}
  .viewer-stage img {{ max-width: 100%; max-height: 100%; object-fit: contain; display: block; background: var(--bg-sunken); border-radius: var(--radius-sm); }}
  .meta {{ padding: 10px; display: flex; flex-direction: column; gap: 3px; }}
  .id {{ color: var(--ink-muted); font-size: 11px; }}
  .when {{ color: var(--ink-faint); font-size: 11px; font-family: var(--mono); font-variant-numeric: tabular-nums; }}
  .label {{ font-weight: 600; color: var(--ink-strong); }}
  .label:empty, .note:empty {{ display: none; }}
  .note {{ color: var(--ink-dim); }}
  .size {{ margin-bottom: 4px; }}
  .meta .btn {{ align-self: flex-start; }}
</style>
</head>
<body>
<div class="top">
<h1 class="lede">desk-camera</h1>
<span class="pill info" id="count">{len(frames)} frames</span>
</div>
<div class="lives">{live_panels}
</div>
<div id="frames">{body}
</div>
<div class="viewer" id="viewer" hidden role="dialog" aria-modal="true" aria-label="Frame viewer">
  <div class="viewer-bar">
    <button class="btn primary" id="viewer-close" type="button" onclick="closeViewer()">Close</button>
    <div class="viewer-meta" id="viewer-meta"></div>
  </div>
  <div class="viewer-stage">
    <img id="viewer-img" alt="">
  </div>
</div>
<script>
function fmtLocal(iso) {{
  const d = new Date(iso);
  if (isNaN(d)) return iso || '';
  return d.toLocaleString(undefined, {{
    weekday: 'short', day: 'numeric', month: 'short', year: 'numeric',
    hour: '2-digit', minute: '2-digit', second: '2-digit'
  }});
}}
function rel(iso) {{
  const d = new Date(iso);
  if (isNaN(d)) return '';
  const s = Math.round((Date.now() - d.getTime()) / 1000);
  if (s < 45) return 'just now';
  if (s < 3600) return Math.round(s / 60) + ' min ago';
  if (s < 86400) return Math.round(s / 3600) + ' h ago';
  if (s < 7 * 86400) return Math.round(s / 86400) + ' d ago';
  return '';
}}
const times = document.querySelectorAll('time.when');
function renderTimes() {{
  times.forEach(t => {{
    const iso = t.getAttribute('datetime');
    const r = rel(iso);
    t.textContent = fmtLocal(iso) + (r ? ' · ' + r : '');
    t.title = iso + ' (UTC)';
  }});
}}
function localDayKey(iso) {{
  const d = new Date(iso);
  if (isNaN(d)) return 'unknown';
  return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');
}}
function fmtDay(iso) {{
  const d = new Date(iso);
  if (isNaN(d)) return iso || '';
  const today = new Date();
  const yesterday = new Date(today.getFullYear(), today.getMonth(), today.getDate() - 1);
  if (d.toDateString() === today.toDateString()) return 'Today';
  if (d.toDateString() === yesterday.toDateString()) return 'Yesterday';
  return d.toLocaleDateString(undefined, {{
    weekday: 'long', day: 'numeric', month: 'long', year: 'numeric'
  }});
}}
function groupDaysIn(wrap) {{
  // Group the cards inside one container (one per source camera) into
  // collapsible local-day folders.
  if (!wrap) return;
  const cards = Array.from(wrap.querySelectorAll('.card.frame'));
  if (!cards.length) return;
  const sections = [];
  let currentKey = null;
  let currentGrid = null;
  cards.forEach(card => {{
    const iso = card.getAttribute('data-captured-at') || '';
    const key = localDayKey(iso);
    if (key !== currentKey) {{
      currentKey = key;
      const section = document.createElement('details');
      section.className = 'day';
      // Folders are clickable; the newest day starts open, older days folded.
      section.open = sections.length === 0;
      const head = document.createElement('summary');
      head.className = 'day-head';
      const title = document.createElement('h2');
      title.className = 'section-title';
      title.textContent = fmtDay(iso);
      title.title = key;
      const count = document.createElement('span');
      count.className = 'pill';
      head.appendChild(title);
      head.appendChild(count);
      currentGrid = document.createElement('div');
      currentGrid.className = 'grid';
      section.appendChild(head);
      section.appendChild(currentGrid);
      sections.push({{section, count, cards: []}});
    }}
    sections[sections.length - 1].cards.push(card);
    currentGrid.appendChild(card);
  }});
  sections.forEach(s => {{
    s.count.textContent = String(s.cards.length);
    wrap.appendChild(s.section);
  }});
}}
function groupDays() {{
  // One day-folder tree per source camera section, so photos stay organised
  // by the camera that took them.
  const containers = document.querySelectorAll('#frames .days');
  if (containers.length) {{
    containers.forEach(groupDaysIn);
    return;
  }}
  groupDaysIn(document.getElementById('frames'));
}}
groupDays();
renderTimes();
setInterval(renderTimes, 30000);

// One controller per camera's live panel. The persistent live-capture
// helpers (com.nick.desk-camera-live for overhead, ...-live-kiyo for the
// Kiyo) write JPEG frames continuously; the server fans each out as its own
// MJPEG stream, so the browser holds one connection per camera instead of
// polling a new still each time. Each panel pauses/expands independently.
function makeLive(opts) {{
  const img = document.getElementById(opts.img);
  const status = document.getElementById(opts.status);
  const dot = document.getElementById(opts.dot);
  const toggle = document.getElementById(opts.toggle);
  const expand = document.getElementById(opts.expand);
  const panel = document.getElementById(opts.panel);
  const ctrl = {{camera: opts.camera, stream: opts.stream, img, status, dot, toggle, expand, panel, on: true}};
  ctrl.start = () => {{
    status.textContent = 'streaming…';
    img.src = opts.stream + '?t=' + Date.now();
  }};
  ctrl.stop = () => {{
    img.removeAttribute('src');
    status.textContent = 'paused';
  }};
  ctrl.togglePaused = () => {{
    ctrl.on = !ctrl.on;
    toggle.textContent = ctrl.on ? 'Pause' : 'Resume';
    dot.classList.toggle('paused', !ctrl.on);
    if (ctrl.on) ctrl.start(); else ctrl.stop();
  }};
  ctrl.pauseForCapture = () => {{
    ctrl.on = false;
    img.removeAttribute('src');
    status.textContent = 'paused for capture…';
    toggle.textContent = 'Resume';
    dot.classList.add('paused');
  }};
  ctrl.resume = () => {{
    ctrl.on = true;
    toggle.textContent = 'Pause';
    dot.classList.remove('paused');
    ctrl.start();
  }};
  toggle.addEventListener('click', ctrl.togglePaused);
  img.onerror = () => {{
    if (!ctrl.on) return;
    status.textContent = 'stream unavailable — retrying…';
    img.removeAttribute('src');
    setTimeout(() => {{ if (ctrl.on) ctrl.start(); }}, 2000);
  }};
  // Expand this panel to fill the screen: the Fullscreen API where available
  // (desktop, Android Chrome) and a fixed-inset CSS fallback elsewhere (iOS
  // Safari does not fullscreen arbitrary elements).
  ctrl.isExpanded = () => document.fullscreenElement === panel || panel.classList.contains('expanded');
  ctrl.syncExpandLabel = () => {{
    const label = ctrl.isExpanded() ? 'Exit full screen' : 'Full screen';
    expand.setAttribute('aria-label', label);
    expand.title = label;
  }};
  ctrl.toggleExpand = async () => {{
    if (document.fullscreenElement) {{ await document.exitFullscreen(); return; }}
    if (panel.classList.contains('expanded')) {{ panel.classList.remove('expanded'); ctrl.syncExpandLabel(); return; }}
    if (panel.requestFullscreen) {{
      try {{ await panel.requestFullscreen(); ctrl.syncExpandLabel(); return; }} catch (e) {{}}
    }}
    panel.classList.add('expanded');
    ctrl.syncExpandLabel();
  }};
  expand.addEventListener('click', ctrl.toggleExpand);
  return ctrl;
}}
const liveCtrls = {{
  overhead: makeLive({{camera: 'overhead', stream: '/api/live.mjpg', panel: 'live-panel-overhead', img: 'live', status: 'live-status', dot: 'live-dot', toggle: 'live-toggle', expand: 'live-expand'}}),
  kiyo: makeLive({{camera: 'kiyo', stream: '/api/live/kiyo.mjpg', panel: 'live-panel-kiyo', img: 'live-kiyo', status: 'live-status-kiyo', dot: 'live-dot-kiyo', toggle: 'live-toggle-kiyo', expand: 'live-expand-kiyo'}})
}};
document.addEventListener('fullscreenchange', () => {{ Object.values(liveCtrls).forEach(c => c.syncExpandLabel()); }});
document.addEventListener('keydown', e => {{
  if (e.key === 'Escape') Object.values(liveCtrls).forEach(c => {{
    if (c.panel.classList.contains('expanded')) {{ c.panel.classList.remove('expanded'); c.syncExpandLabel(); }}
  }});
}});
document.addEventListener('visibilitychange', () => {{
  Object.values(liveCtrls).forEach(c => {{
    if (document.hidden) {{ if (c.on) c.img.removeAttribute('src'); }}
    else if (c.on) c.start();
  }});
}});
liveCtrls.overhead.start();
liveCtrls.kiyo.start();

// In-page image viewer. The standalone web app has no browser chrome/back
// button, so a frame opens in this overlay with its own Close button; Esc,
// tapping the backdrop, and browser back (history entry) also close it.
const viewer = document.getElementById('viewer');
const viewerImg = document.getElementById('viewer-img');
const viewerMeta = document.getElementById('viewer-meta');
function openViewer(ev, fid) {{
  // Let middle-click / cmd-click open the raw JPEG in a new tab as before.
  if (ev && (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey || ev.button === 1)) return true;
  if (ev) ev.preventDefault();
  const link = ev && ev.currentTarget ? ev.currentTarget : null;
  const card = link ? link.closest('.card.frame') : null;
  viewerImg.src = '/frames/' + encodeURIComponent(fid) + '.jpg';
  let alt = fid;
  let meta = [];
  if (card) {{
    const label = card.querySelector('.label');
    const note = card.querySelector('.note');
    const time = card.querySelector('time.when');
    if (label && label.textContent) {{ alt = label.textContent; meta.push(label.textContent); }}
    if (note && note.textContent) meta.push(note.textContent);
    if (time) meta.push(fmtLocal(time.getAttribute('datetime')));
  }}
  viewerImg.alt = alt;
  viewerMeta.textContent = meta.join(' · ');
  viewer.hidden = false;
  if (history.state && history.state.viewer === fid) return false;
  history.pushState({{viewer: fid}}, '', '#frame=' + encodeURIComponent(fid));
  return false;
}}
function closeViewer(fromPop) {{
  if (viewer.hidden) return;
  viewer.hidden = true;
  viewerImg.removeAttribute('src');
  if (!fromPop && history.state && history.state.viewer) {{
    history.back();
  }} else if (!fromPop && location.hash.indexOf('#frame=') === 0) {{
    history.replaceState(null, '', location.pathname + location.search);
  }}
}}
viewer.addEventListener('click', ev => {{
  if (ev.target === viewer || ev.target.classList.contains('viewer-stage')) closeViewer();
}});
window.addEventListener('popstate', () => {{
  if (!viewer.hidden && !(history.state && history.state.viewer)) closeViewer(true);
}});
document.addEventListener('keydown', e => {{
  if (e.key === 'Escape' && !viewer.hidden) closeViewer();
}});

async function shoot() {{
  const b = document.getElementById('capture');
  const label = b.textContent;
  b.disabled = true; b.textContent = 'Capturing…';
  liveCtrls.overhead.pauseForCapture();
  try {{
    const r = await fetch('/api/capture', {{method: 'POST'}});
    if (r.ok) {{ location.reload(); return; }}
    let msg = 'capture failed: HTTP ' + r.status;
    try {{ const j = await r.json(); if (j.error) msg = j.error; }} catch (e) {{}}
    alert(msg);
  }} catch (e) {{ alert('capture failed: ' + e); }}
  b.disabled = false; b.textContent = label;
  liveCtrls.overhead.resume();
}}
async function shootKiyo() {{
  const b = document.getElementById('capture-kiyo');
  const label = b.textContent;
  b.disabled = true; b.textContent = 'Capturing…';
  liveCtrls.kiyo.pauseForCapture();
  try {{
    const r = await fetch('/api/capture/kiyo', {{method: 'POST'}});
    if (r.ok) {{ location.reload(); return; }}
    let msg = 'Kiyo capture failed: HTTP ' + r.status;
    try {{ const j = await r.json(); if (j.error) msg = j.error; }} catch (e) {{}}
    alert(msg);
  }} catch (e) {{ alert('Kiyo capture failed: ' + e); }}
  b.disabled = false; b.textContent = label;
  liveCtrls.kiyo.resume();
  refreshCameras();
}}
const STATUS_CLASS_BY_STATE = {{available: 'ok', busy: 'warn', absent: 'bad'}};
async function refreshCameras() {{
  try {{
    const r = await fetch('/api/cameras');
    if (!r.ok) return;
    const data = await r.json();
    for (const key of Object.keys(data)) {{
      const el = document.getElementById('status-' + key);
      if (!el) continue;
      const st = data[key].status || 'unknown';
      el.textContent = st;
      el.className = ('pill ' + (STATUS_CLASS_BY_STATE[st] || '')).trim();
    }}
  }} catch (e) {{}}
}}
setInterval(refreshCameras, 10000);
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

    async def theme_css(_request: Request) -> Response:
        return Response(
            content=THEME_CSS, media_type="text/css", headers={"Cache-Control": "no-cache"}
        )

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

    preview_lock = asyncio.Lock()
    last_preview: dict[str, Any] = {"ts": 0.0, "data": b"", "captured_at": ""}

    async def preview(_request: Request) -> Response:
        live = await run_in_threadpool(service.live_frame)
        if live is not None:
            data, captured_at = live
            return Response(
                content=data,
                media_type="image/jpeg",
                headers={"Cache-Control": "no-store", "X-Captured-At": captured_at},
            )
        # No live helper running: fall back to a one-shot still capture.
        # Coalesce: a request that waited for an in-flight capture gets its
        # result instead of starting another one.
        async with preview_lock:
            if time.monotonic() - last_preview["ts"] > 1.0:
                try:
                    data, captured_at = await run_in_threadpool(service.preview_image)
                except CaptureError as exc:
                    return JSONResponse({"error": str(exc)}, status_code=502)
                last_preview.update(
                    {"ts": time.monotonic(), "data": data, "captured_at": captured_at}
                )
            data = last_preview["data"]
            captured_at = last_preview["captured_at"]
        return Response(
            content=data,
            media_type="image/jpeg",
            headers={
                "Cache-Control": "no-store",
                "X-Captured-At": captured_at,
            },
        )

    def make_live_stream(camera: str):
        async def live_stream(request: Request) -> Response:
            path = service.live_file(camera)
            boundary = b"--frame"

            async def frames():
                last_ns = -1
                # The live helper streams only while someone is watching: the
                # stream's lifetime is the viewer's lifetime. Each served frame
                # renews the viewer's lease; if the client vanishes without the
                # generator closing, the lease expires and the reaper pauses the
                # helper (a disconnected stream's finally is not guaranteed).
                token = await run_in_threadpool(service.live_viewer_joined, camera)
                try:
                    while True:
                        if await request.is_disconnected():
                            break
                        try:
                            st = await run_in_threadpool(path.stat)
                        except OSError:
                            await asyncio.sleep(0.25)
                            continue
                        if st.st_mtime_ns == last_ns or time.time() - st.st_mtime > 3.0:
                            await asyncio.sleep(0.02)
                            continue
                        try:
                            data = await run_in_threadpool(path.read_bytes)
                        except OSError:
                            await asyncio.sleep(0.1)
                            continue
                        if not data.startswith(b"\xff\xd8\xff"):
                            await asyncio.sleep(0.1)
                            continue
                        last_ns = st.st_mtime_ns
                        service.live_viewer_touch(token, camera)
                        yield (
                            boundary
                            + b"\r\nContent-Type: image/jpeg\r\nContent-Length: "
                            + str(len(data)).encode()
                            + b"\r\n\r\n"
                            + data
                            + b"\r\n"
                        )
                finally:
                    await run_in_threadpool(service.live_viewer_left, token, camera)

            return StreamingResponse(
                frames(),
                media_type="multipart/x-mixed-replace; boundary=frame",
                headers={"Cache-Control": "no-store"},
            )

        return live_stream

    async def capture_now(_request: Request) -> Response:
        try:
            frame = await run_in_threadpool(service.capture_image)
        except CaptureError as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)
        if _wants_html(_request):
            return RedirectResponse("/", status_code=303)
        return JSONResponse(frame)

    async def capture_kiyo_now(_request: Request) -> Response:
        try:
            frame = await run_in_threadpool(service.capture_kiyo_image)
        except CaptureError as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)
        if _wants_html(_request):
            return RedirectResponse("/", status_code=303)
        return JSONResponse(frame)

    async def cameras(_request: Request) -> JSONResponse:
        return JSONResponse(await run_in_threadpool(service.cameras))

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
            Route("/theme.css", theme_css, methods=["GET"]),
            Route("/healthz", healthz, methods=["GET"]),
            Route("/stats", stats, methods=["GET"]),
            Route("/frames/{frame_id}.jpg", frame_file, methods=["GET"]),
            Route("/apple-touch-icon.png", apple_touch_icon, methods=["GET"]),
            Route("/icon.png", apple_touch_icon, methods=["GET"]),
            Route("/api/frames/{frame_id}/delete", delete_frame, methods=["POST"]),
            Route("/api/capture", capture_now, methods=["POST"]),
            Route("/api/capture/kiyo", capture_kiyo_now, methods=["POST"]),
            Route("/api/cameras", cameras, methods=["GET"]),
            Route("/api/preview.jpg", preview, methods=["GET"]),
            Route("/api/live.mjpg", make_live_stream("overhead"), methods=["GET"]),
            Route("/api/live/kiyo.mjpg", make_live_stream("kiyo"), methods=["GET"]),
        ]
    )
    return app


def _wants_html(request: Request) -> bool:
    accept = request.headers.get("accept", "")
    return "text/html" in accept and "application/json" not in accept


__all__ = ["build_mcp", "create_http_app", "ImageContent"]
