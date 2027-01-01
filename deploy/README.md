# Deploying on the Mac Studio

The host-side steps (done by the owner, not the devcontainer).

## Deployed shape (current)

The LaunchAgent runs `~/.local/share/desk-camera-mcp/fetch-launch.sh`, which
on every start fetches the newest GitHub Release, verifies its sha256, unpacks
it into `releases/<version>/`, flips `current`, and execs
`current/bin/desk-camera-mcp`. Data lives in `~/.local/share/desk-camera/`
(`desk-camera.db`, `frames/`, `stdout.log`, `stderr.log`, and the optional
`venv/`).

### First install (cold start)

```bash
dir="$HOME/.local/share/desk-camera-mcp"; mkdir -p "$dir"
curl -fsSL https://github.com/nickbrett1/desk-camera-mcp/releases/latest/download/fetch-launch.sh \
  -o "$dir/fetch-launch.sh" && chmod +x "$dir/fetch-launch.sh"
cp deploy/com.nick.desk-camera-mcp.plist deploy/com.nick.desk-camera-capture.plist \
   deploy/com.nick.desk-camera-capture-kiyo.plist \
   deploy/com.nick.desk-camera-live.plist \
   deploy/com.nick.desk-camera-live-kiyo.plist ~/Library/LaunchAgents/
plutil -lint ~/Library/LaunchAgents/com.nick.desk-camera-mcp.plist \
  ~/Library/LaunchAgents/com.nick.desk-camera-capture.plist \
  ~/Library/LaunchAgents/com.nick.desk-camera-capture-kiyo.plist \
  ~/Library/LaunchAgents/com.nick.desk-camera-live.plist \
  ~/Library/LaunchAgents/com.nick.desk-camera-live-kiyo.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.nick.desk-camera-live.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.nick.desk-camera-live-kiyo.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.nick.desk-camera-capture.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.nick.desk-camera-capture-kiyo.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.nick.desk-camera-mcp.plist
```

Then build the capture helpers (see "Capture and TCC" below):

```bash
mkdir -p ~/.local/share/desk-camera/bin
swiftc -O -o ~/.local/share/desk-camera/bin/deskcam-capture swift/deskcam_capture.swift
swiftc -O -o ~/.local/share/desk-camera/bin/deskcam-devices swift/deskcam_devices.swift
```

`deskcam-devices` only enumerates AVFoundation devices for status (available /
busy / absent); it opens no capture session and needs no TCC grant. Rebuild it
freely — the TCC grant applies to `deskcam-capture`, which should NOT be rebuilt
unless you are prepared to re-apply its Camera permission (see TCC below).

The Kiyo helper (`com.nick.desk-camera-capture-kiyo`) runs the same
`deskcam-capture` binary with `-d "Razer Kiyo Pro Ultra" -w 1 -s 1920x1080` and
its own request file (`.capture-request-kiyo`), so it inherits the existing TCC
grant and the overhead camera is untouched. The Kiyo hangs inverted from its
magic arm, so the server rotates its captures 180° with `jpegtran` before
saving (same as the overhead camera; `DESK_CAMERA_KIYO_ROTATE_180=false`
disables it).

Before the first release exists, point `ProgramArguments` at the venv python
instead (`/Users/nick/.local/share/desk-camera/venv/bin/python -m desk_camera_mcp`)
with the venv built from a clone of the repo.

### Gate checks

```bash
curl -sS http://100.77.144.14:8012/healthz
curl -sS http://100.77.144.14:8012/stats
curl -sS http://100.77.144.14:8012/            # viewer gallery
lsof -nP -iTCP:8012 -sTCP:LISTEN              # one socket, 100.77.144.14 only
launchctl kickstart -k gui/$(id -u)/com.nick.desk-camera-mcp   # or kill -9 → respawn
```

### Capture and TCC

TCC attributes camera access to the process **launchd started**. The server's
main process is python, so a plain capture subprocess of python is denied and
hangs. On macOS the capture layer therefore submits each capture to the
`com.nick.desk-camera-capture` helper LaunchAgent
(`DESK_CAMERA_CAPTURE_LAUNCHER=auto` → `launchctl kickstart -k`), whose job is
`sh -c 'exec "$DESK_CAMERA_IMAGESNAP" -d "$DESK_CAMERA_DEVICE" -w 1 <request>'`.
The shell `exec` replaces itself, so the capture binary is the job's process and
inherits the grant. The grant is not tied to the payload path, so it survives a
fetch-launch version swap.

`DESK_CAMERA_IMAGESNAP` points at the 4K helper, not `imagesnap`:

- `deskcam-capture` is built from `swift/deskcam_capture.swift`:
  `swiftc -O -o ~/.local/share/desk-camera/bin/deskcam-capture swift/deskcam_capture.swift`.
- It is CLI-compatible with the subset of imagesnap we call (`-d`, `-w`, dest)
  and selects the camera's largest format up to 3840x2160 (the stock imagesnap
  0.3.1 has no resolution option and always grabs 1920x1080).
- TCC keys on the **binary path + code requirement** (the binary is adhoc-signed,
  so the requirement is its cdhash). Rebuilding it in place changes the cdhash:
  after a rebuild, toggle **deskcam-capture** off/on in System Settings →
  Privacy & Security → Camera (or remove and re-add it) before capturing again.
  Signing with a stable Developer ID / Apple Development identity would avoid
  this, but the login keychain is locked over ssh.
- The 180° rotation is applied afterwards by the server with
  `jpegtran -rotate 180 -copy all` (lossless; rebuilds don't affect TCC).

The pre-4K setup (plain `/opt/homebrew/bin/imagesnap`) still works at 1080p if
you point `DESK_CAMERA_IMAGESNAP` back at it and re-bootstrap the helper.

### Live view (`com.nick.desk-camera-live` + `com.nick.desk-camera-live-kiyo`)

`deskcam-capture live` is the same binary in long-running mode: it keeps an
`AVCaptureVideoDataOutput` session open, writing JPEG frames ~15×/s (rotated
180°). Two LaunchAgents run it, one per camera:

- `com.nick.desk-camera-live`: overhead `UVC Camera`, 1280x720 →
  `~/.local/share/desk-camera/live.jpg`, streamed as `/api/live.mjpg`.
- `com.nick.desk-camera-live-kiyo`: `Razer Kiyo Pro Ultra`, 1920x1080 →
  `~/.local/share/desk-camera/kiyo-live.jpg`, streamed as `/api/live/kiyo.mjpg`.

Both use the same TCC-granted binary path, so adding the Kiyo live job needs no
Camera permission approval. Each coordinates with its own still captures via
its own pause/ack files (`.live-pause`/`.live-paused` for overhead,
`.kiyo-live-pause`/`.kiyo-live-paused` for the Kiyo: helper stops its session,
server captures, helper resumes), so a camera is never opened by two processes
at once and pausing one never pauses the other.
Check `launchctl print gui/$(id -u)/com.nick.desk-camera-live`,
`stat -f %m ~/.local/share/desk-camera/live.jpg` (should change many times a
second), and `curl -s http://100.77.144.14:8012/stats` (`live.stalled` should
be false when someone is watching) if the live view ever goes dark.

The helper has a watchdog: an unpaused session that writes no frame for 10 s
(`--stall-seconds`, 0 disables) logs
`no frame for Ns — exiting so launchd restarts the helper` and exits, letting
`KeepAlive` respawn a fresh process (a fresh process reacquires the camera
where an in-process session restart cannot). If it still goes dark, check the
tail of `live-stderr.log` — repeated `Cannot Record` errors mean the camera
itself is wedged; `launchctl kickstart -k gui/$(id -u)/com.nick.desk-camera-live`
clears it, and a still capture that hangs (`timed out waiting for the photo`)
means the same thing. Rebuilding the binary changes its cdhash, so the Camera
toggle in System Settings must be re-done after any rebuild (see TCC above).

## MCPHub (on ryzen)

`desk-camera` is registered as streamable-http at
`http://100.77.144.14:8012/mcp` (tailnet IP, never `mac-studio`) and added to
the **`dev`** group only. `core` is never touched. Back up the groups table
before editing (`docker exec mcphub-postgres pg_dump -U mcphub -d mcphub -t groups`).

## Homepage

The Homepage tile "Desk Camera" (Home group) links to the gallery and uses a
`customapi` widget against `http://100.77.144.14:8012/stats`.
