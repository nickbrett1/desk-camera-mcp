# desk-camera-mcp

A **Mac Studio MCP server** for a webcam clamped to the desk and pointed down at
the work surface. Agents call it to capture an image now and to find or cite
past images.

- **Runs on**: the Mac Studio (tailnet `100.77.144.14`) as a native LaunchAgent
  (`com.nick.desk-camera-mcp`) — **not** in a container (macOS has no
  `/dev/video0`; camera access is a per-process TCC grant).
- **Transport**: FastMCP **streamable-http** on `http://100.77.144.14:8012/mcp`,
  bound to the tailnet IP only. No bearer token: tailnet membership is the
  control.
- **Registered in MCPHub** (on ryzen, `ryzen:8781`) as **`desk-camera`** in the
  **`dev`** group.
- **Capture**: shells out to the capture helper (`imagesnap`-compatible;
  on the Mac Studio the 4K `deskcam-capture` built from
  `swift/deskcam_capture.swift`), `-d "UVC Camera" -w 1`, 90 s timeout, one
  in-process capture lock, then rotates 180° losslessly with `jpegtran`.
- **Store**: SQLite + JPEG files under `~/.local/share/desk-camera/`, newest
  2000 frames kept (count-only retention).

## MCP tools

| Tool | Arguments | Returns |
|------|-----------|---------|
| `capture_image` | `label?`, `note?` | image content block + metadata text (id, path, dimensions, bytes) |
| `capture_kiyo_image` | `label?`, `note?` | same, from the optional Razer Kiyo Pro Ultra (face/eye-level) camera — separate tool so it can be allowlisted independently; fails clearly if absent/busy/shutter-closed |
| `latest_image` | — | newest frame as image + metadata |
| `list_images` | `limit?`, `since?`, `until?` | metadata only, newest first |
| `get_image` | `id` | image + metadata |
| `find_images` | `label?`, `query?`, `since?`, `until?`, `limit?` | metadata only, newest first |
| `delete_image` | `id` | deletes row + JPEG (the only destructive tool) |

- Timestamps are UTC ISO-8601.
- `since` / `until` accept `2026-12-17`, an ISO datetime, or a relative
  expression like `-2h` (`s`/`m`/`h`/`d`/`w`).
- `query` searches label + note (case-insensitive `LIKE`).
- `label` / `note` are free strings (length-limited: 200 / 4000 chars).
- There is deliberately no `describe_image`.

## HTTP surface (same listener)

| Route | Purpose |
|-------|---------|
| `GET /healthz` | `{"status":"ok"}` |
| `GET /stats` | frame count, total bytes, oldest/newest `captured_at`, retention cap, uptime, `live` and `live_kiyo` (`fresh`, `age_seconds`, `paused`, `stalled` — each live-helper's health) — drives a Homepage `customapi` widget |
| `GET /` | viewer gallery: a live-view panel for **both** cameras side by side (overhead + Kiyo: MJPEG stream, Expand button, Pause/Resume, Capture button, available/busy/absent status), and **all** stills below grouped by **source camera** into collapsible sections, each with its own collapsible local-day folders, plus an in-page frame viewer with a Close button (so it works in the standalone web app with no browser back button) |
| `GET /frames/<id>.jpg` | the JPEG |
| `GET /theme.css` | the house design-language theme (`@nb/theme`, lifted verbatim from `ui-registry`) |
| `POST /api/frames/<id>/delete` | delete row + file |
| `POST /api/capture` | capture a frame now from the overhead camera (same path as `capture_image`); frame is stored |
| `POST /api/capture/kiyo` | capture a frame now from the Kiyo camera (same path as `capture_kiyo_image`); returns 502 with a clear `error` if absent/busy/shutter-closed |
| `GET /api/cameras` | per-camera status (`available`/`busy`/`absent`/`unknown`) and latest frame metadata |
| `GET /api/preview.jpg` | live-view frame: latest frame from the live helper if fresh, else a one-shot capture; never stored; `no-store`, `X-Captured-At` |
| `GET /api/live.mjpg` | overhead live-view stream: multipart MJPEG fed by the overhead live helper (~15 fps) |
| `GET /api/live/kiyo.mjpg` | Kiyo live-view stream: multipart MJPEG fed by the Kiyo live helper (~15 fps) |
| `GET /apple-touch-icon.png`, `/icon.png` | generated app icon |
| `/mcp` | MCP streamable-http endpoint |

## Configuration

| Variable | Default | Notes |
|----------|---------|-------|
| `DESK_CAMERA_DEVICE` | `UVC Camera` | camera name passed to `imagesnap -d` |
| `DESK_CAMERA_MAX_FRAMES` | `2000` | retention count |
| `DESK_CAMERA_MAX_AGE_DAYS` | unset (off) | optional age prune |
| `DESK_CAMERA_HOST` | `100.77.144.14` | bind address (tailnet IP only) |
| `DESK_CAMERA_PORT` | `8012` | |
| `DESK_CAMERA_DATA_DIR` | `~/.local/share/desk-camera` | sqlite + frames |
| `DESK_CAMERA_IMAGESNAP` | `/opt/homebrew/bin/imagesnap` | absolute path (the Mac uses the 4K `deskcam-capture` helper) |
| `DESK_CAMERA_JPEGTRAN` | `/opt/homebrew/bin/jpegtran` | lossless 180° rotation of each capture (`jpeg-turbo`) |
| `DESK_CAMERA_CAPTURE_TIMEOUT` | `90` | seconds (a cold-wake capture takes 36–45 s) |
| `DESK_CAMERA_CAPTURE_LAUNCHER` | `auto` | `auto` → `launchctl` on macOS, `direct` elsewhere (see below) |
| `DESK_CAMERA_KIYO_DEVICE` | `Razer Kiyo Pro Ultra` | AVFoundation name (or uniqueID) of the second camera; never an index |
| `DESK_CAMERA_KIYO_HELPER_LABEL` | `com.nick.desk-camera-capture-kiyo` | LaunchAgent label for the Kiyo capture helper |
| `DESK_CAMERA_KIYO_CAPTURE_TIMEOUT` | `30` | seconds; bounded so a busy/blocked camera errors rather than hangs |
| `DESK_CAMERA_KIYO_MAX_SIZE` | `1920x1080` | resolution cap passed as `-s` on the direct path (the plist pins `-s 1920x1080`) |
| `DESK_CAMERA_KIYO_ROTATE_180` | `1` | rotate Kiyo frames 180° before saving (the Kiyo hangs inverted on its magic arm); set `false` to disable |
| `DESK_CAMERA_KIYO_CAPTURE_REQUEST` | `<data_dir>/.capture-request-kiyo` | request file for the Kiyo helper job |
| `DESK_CAMERA_KIYO_LIVE_FILE` | `<data_dir>/kiyo-live.jpg` | Kiyo live helper's JPEG output (pause/ack flags are `.kiyo-live-pause` / `.kiyo-live-paused`) |
| `DESK_CAMERA_KIYO_BLACK_MAX_LUMA` | `16` | max-luminance threshold (0–255) for the privacy-shutter black-frame check; 0 disables |
| `DESK_CAMERA_DEVICES_HELPER` | `~/.local/share/desk-camera/bin/deskcam-devices` | status helper (enumerates AVFoundation devices, no TCC needed) |

### Capture on macOS: launchd must own the imagesnap process

macOS TCC attributes camera access to the process **launchd started**. The
LaunchAgent's own process is python, so an `imagesnap` spawned as a python
child is denied and *hangs* (no prompt can be shown) — measured on the Mac
Studio 2026-12-18. An `imagesnap` started directly by launchd, or submitted
with `launchctl submit -l <label> -- imagesnap …`, inherits the grant and
works, as does a shell wrapper that `exec`s it.

So on macOS the capture layer runs each capture as a short-lived launchd job
(`launchctl submit`), waits for its `LastExitStatus`, and validates the JPEG.
The `auto` default selects this on `darwin` and a plain subprocess elsewhere
(Linux / unit tests). The grant is not tied to the python/binary path, so it
survives both the LaunchAgent's `kill -9` respawn and a fetch-launch payload
swap.

### Live view (MJPEG, separate LaunchAgent)

The gallery's two Live views are **not** a poll of the still-capture path (one
still takes ~4.4 s, which is why it looked like 0.2 fps). Instead two
LaunchAgents run `deskcam-capture live`, a persistent `AVCaptureVideoDataOutput`
session per camera:

- `deploy/com.nick.desk-camera-live.plist` (`com.nick.desk-camera-live`):
  overhead `UVC Camera`, 1280x720 JPEG frames to `~/.local/share/desk-camera/live.jpg`
  ~15 times a second (oriented 180°), streamed on `/api/live.mjpg`.
- `deploy/com.nick.desk-camera-live-kiyo.plist` (`com.nick.desk-camera-live-kiyo`):
  Razer Kiyo Pro Ultra, 1920x1080 JPEG frames to
  `~/.local/share/desk-camera/kiyo-live.jpg` ~15 times a second (oriented 180°,
  matching the still-capture default), streamed on `/api/live/kiyo.mjpg`.

Both run the same TCC-granted `deskcam-capture` binary (no new Camera grant
needed). The server serves each file as `multipart/x-mixed-replace`, which is
what the gallery `<img>` renders — one connection per camera, same approach as
ustreamer on the Brio. Each camera has its **own** pause flag/ack pair
(`.live-pause`/`.live-paused` and `.kiyo-live-pause`/`.kiyo-live-paused`) and
its own viewer leases, so pausing or leaving one panel never pauses the other.

The helper streams **only while someone is watching**. The pause flag
(`.live-pause` / `.kiyo-live-pause`) is each helper's off switch:
`DeskCameraService` holds it set when there are no live viewers for that
camera (server start — `live_idle()` — and after the last stream connection
closes) or while a still capture for that camera is in flight, and clears it
the moment a viewer connects. While paused the helper stops its
`AVCaptureSession` (camera released, ~0 CPU); connecting resumes it within
~2 s, and MCP `capture_image` / `capture_kiyo_image` still work unchanged
because the device is already free.

A viewer holds a **lease** rather than trusting the stream's `finally`: every
served frame calls `live_viewer_touch`, and the server's reaper thread
(`start_live_reaper`, 2 s tick) drops leases untouched for
`LIVE_VIEWER_LEASE_SECONDS` (10 s) and re-applies the pause flag. That is what
stops the helper when a client vanishes without the generator closing —
Starlette/uvicorn does not guarantee `finally` runs on a dead client, so a
counter alone leaked and the helper stayed streaming.

The helper also has a **watchdog** for a wedged capture session: if it is
running and unpaused yet writes no frame for `--stall-seconds` (default 10 s),
it logs `no frame for Ns — exiting so launchd restarts the helper` and exits
so `KeepAlive` respawns a fresh process (restarting the session in-process
fails to reacquire the device with `-11814 Cannot Record`; a fresh process
works). Without it a stalled session stayed dark indefinitely while still
logging `resumed` on every viewer. `/stats` exposes the same signal as `live` / `live_kiyo`:
`{fresh, age_seconds, paused, stalled}` — `stalled` is true when that helper
is unpaused but its JPEG is missing or older than 3 s.

Still captures need the camera exclusively, so `DeskCameraService` writes
that camera's pause flag, waits for the helper's ack (the helper stops its
session and releases the device), runs the capture, then removes the flag and
the helper resumes — unless no one is watching that camera, in which case the
pause stays set. If the helper is not running (Linux/tests, or the LaunchAgent is
not installed), `/api/preview.jpg` falls back to the old one-shot capture and
the pause step is a no-op.

### Second camera: Razer Kiyo Pro Ultra (optional)

`capture_kiyo_image` captures a still from the face/eye-level Razer Kiyo Pro
Ultra (on the Mac Studio's Dell monitor hub, eventually on a magic arm). It
has its own live view (`com.nick.desk-camera-live-kiyo`, `/api/live/kiyo.mjpg`)
and is deliberately a **separate tool** so an agent allowlist can include one
camera without the other.

- Selected by AVFoundation name (`Razer Kiyo Pro Ultra`, or a uniqueID set in
  `DESK_CAMERA_KIYO_DEVICE`), never by device index (indices shift as USB
  devices come and go).
- Captured at **≤1920x1080** (`-s 1920x1080`) — the Kiyo is 4K-capable but
  1080p is plenty. The Kiyo hangs inverted from its magic arm, so its frames
  are rotated 180° before saving (same lossless `jpegtran` step as the overhead
  camera; set `DESK_CAMERA_KIYO_ROTATE_180=false` to disable).
- Runs through its own LaunchAgent (`com.nick.desk-camera-capture-kiyo`) that
  invokes the same TCC-granted `deskcam-capture` binary, so no second camera
  permission is needed and a Kiyo capture does not block behind the overhead
  camera's live stream.
- **Graceful failures** (clear error, bounded wait): camera absent/unplugged/KVM
  switched to laptop is rejected before capture (`kiyo camera absent…`); a busy
  camera (`isInUseByAnotherApplication`, e.g. Teams/Meet) is rejected with
  `kiyo camera busy…`; a capture that still times out is bounded by the 30 s
  timeout (the helper job is stopped so it releases the device); a shutter-closed
  frame (all-black JPEG, max luminance ≤ `DESK_CAMERA_KIYO_BLACK_MAX_LUMA`) is
  detected and rejected with a privacy-shutter error instead of storing black.
- Device status comes from `deskcam-devices --json` (`swift/deskcam_devices.swift`),
  which enumerates AVFoundation devices without opening a capture session and so
  needs no TCC grant. Status is `available`, `busy`, `absent`, or `unknown`
  (helper unavailable, e.g. in the Linux CI container).
- Frames carry a `camera` column (`overhead` / `kiyo`) in the store; existing
  rows migrate to `overhead`. `latest_image` (newest overall) and the six
  original tools are unchanged.

### Rotation and resolution

Both cameras are mounted upside down (the overhead clamp and the Kiyo on its
magic arm), so every capture — overhead and Kiyo — is rotated 180° in place
with `jpegtran -rotate 180 -copy all` (lossless DCT rotation; `DESK_CAMERA_JPEGTRAN`).
The `deskcam-capture` helper (`swift/deskcam_capture.swift`) replaces stock
`imagesnap` on the Mac to select the camera's 3840x2160 format; imagesnap 0.3.1
has no resolution option and always grabs 1920x1080. See `deploy/README.md` for
the build and the TCC caveat (the grant is keyed on the binary's path + adhoc
cdhash).

### Storage layout: one folder per day

JPEGs live in `frames/<YYYYMMDD>/<id>.jpg` (UTC day, from the frame id), so the
directory is browsable by day. The DB row still stores the absolute `path`, and
the gallery/MCP routes resolve through the row, so nothing depends on the
layout. On startup the store migrates any legacy flat `frames/<id>.jpg` files
into their day folder and updates the row. Empty day folders are removed when
their last frame is deleted or pruned.

### Two directories, on purpose

- `DESK_CAMERA_DATA_DIR` = `~/.local/share/desk-camera` — the server's data
  (sqlite DB, `frames/`, `stdout.log`, `stderr.log`, and the Phase 2 `venv/`).
- `DEPLOY_DIR` = `~/.local/share/desk-camera-mcp` — the `fetch-launch.sh`
  install tree (`releases/<version>/`, `current` symlink) for the Phase 4
  auto-update payload. Secrets/config for that launcher live in
  `~/.config/desk-camera-mcp/env` (`ENV_FILE`), which can point
  `DESK_CAMERA_DATA_DIR` as needed.

The two are intentionally separate: the data directory is the camera's own
store, the deploy dir is the launcher's.

## Running locally

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
ruff check src tests
pytest -q
```

`python -m desk_camera_mcp` starts the server; `--version` / `--help` answer
and exit. On a host without a camera (the Linux CI container), tests fake the
capture layer and the real-image snap test skips when `imagesnap` is absent.

## Deploying

See [`deploy/README.md`](deploy/README.md) for the LaunchAgent plists and the
MCPHub steps. There are two: `deploy/com.nick.desk-camera-mcp.plist` (the
server, via fetch-launch) and `deploy/com.nick.desk-camera-capture.plist` (the
on-demand capture helper that launchd starts so TCC sees imagesnap as the job's
process).

## Release payload

The Buildkite pipeline builds a wheel, then `scripts/build-payload.sh` assembles
the payload root the smoke gate runs and the release tarball packs:

```
payload/
  bin/desk-camera-mcp   shim: picks a python3 that can load app/, execs python -m desk_camera_mcp
  app/                  wheel + dependencies installed for aarch64-apple-darwin
```

The app is a directory rather than a `zipapp` because the MCP SDK depends on
`pydantic-core`, a compiled extension, and Python cannot import a `.so` from a
zip archive. The shim probes installed `python3` interpreters so the payload
works with the Homebrew 3.13 or 3.14 on the Mac.

## Capabilities

This project was generated with genproj and includes:

- **Doppler Secrets Management** — shared `common` project, config `dev`
- **AI Coding Agents** — goose + Antigravity CLI in the devcontainer
- **Container Agent** — a2a-goose agent `desk-camera-mcp-dev`
- **Secret Scanning (gitleaks)** — pre-commit hook and full-history CI scan
- **Python DevContainer**
- **Buildkite Integration** — self-hosted CI
- **GitHub Releases** — release tarball on tag cut from `main`
- **Fetch and Launch** — `scripts/fetch-launch.sh` auto-update launcher
- **Ruff (Python code quality)**
- **Dependabot**

## Secret scanning

Every commit is scanned for credentials by `gitleaks`, and CI scans the full
history. The local hook is convenience; CI is the gate you cannot skip with
`git commit --no-verify`.

```bash
scripts/setup-git-hooks.sh   # installs gitleaks and sets core.hooksPath
```

If a commit is blocked, **rotate the credential first**. Only for a verified
false positive, add its fingerprint to `.gitleaksignore`.

## Doppler

This project uses Doppler for secrets from the shared `common` project
(config `dev`) — no per-repo Doppler project.

```bash
doppler setup --project common --config dev
```

If your shell exports `DOPPLER_PROJECT` / `DOPPLER_CONFIG` /
`DOPPLER_ENVIRONMENT`, unset them so `doppler.yaml` is honoured.

## The container's agent

This devcontainer brings up its own `a2a-goose` agent, registered in the hub as
`desk-camera-mcp-dev`.

```bash
scripts/agent-dev.sh start    # write secrets + config, fetch the launcher, run it
scripts/agent-dev.sh status   # running or not, the card URL, the log tail
scripts/agent-dev.sh stop     # SIGTERM, wait for a clean deregister, confirm gone
```

Secrets come from Doppler into `~/.config/a2a-goose/env` (mode 0600) and never
into the image or `containerEnv`.

## Generated by genproj

This project was generated using the genproj tool.
