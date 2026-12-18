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
cp deploy/com.nick.desk-camera-mcp.plist deploy/com.nick.desk-camera-capture.plist ~/Library/LaunchAgents/
plutil -lint ~/Library/LaunchAgents/com.nick.desk-camera-mcp.plist ~/Library/LaunchAgents/com.nick.desk-camera-capture.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.nick.desk-camera-capture.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.nick.desk-camera-mcp.plist
```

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
main process is python, so a plain `imagesnap` subprocess of python is denied
and hangs. On macOS the capture layer therefore submits each capture as a
launchd job (`DESK_CAMERA_CAPTURE_LAUNCHER=auto` → `launchctl submit`) — an
`imagesnap` launchd starts directly inherits the grant and works. The grant is
not tied to the payload path, so it survives a fetch-launch version swap.

## MCPHub (on ryzen)

`desk-camera` is registered as streamable-http at
`http://100.77.144.14:8012/mcp` (tailnet IP, never `mac-studio`) and added to
the **`dev`** group only. `core` is never touched. Back up the groups table
before editing (`docker exec mcphub-postgres pg_dump -U mcphub -d mcphub -t groups`).

## Homepage

The Homepage tile "Desk Camera" (Home group) links to the gallery and uses a
`customapi` widget against `http://100.77.144.14:8012/stats`.
