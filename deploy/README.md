# Deploying on the Mac Studio

Phase 2 and Phase 3 are host-side steps (owner, not the devcontainer).

## 1. venv + install (Phase 1/2)

```bash
python3 -m venv ~/.local/share/desk-camera/venv
~/.local/share/desk-camera/venv/bin/pip install --upgrade pip
~/.local/share/desk-camera/venv/bin/pip install -e ".[dev]"   # or the release payload
mkdir -p ~/.local/share/desk-camera
```

## 2. LaunchAgent (Phase 2)

```bash
cp deploy/com.nick.desk-camera-mcp.plist ~/Library/LaunchAgents/
plutil -lint ~/Library/LaunchAgents/com.nick.desk-camera-mcp.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.nick.desk-camera-mcp.plist
```

Gate checks (over the tailnet):

```bash
curl -sS http://100.77.144.14:8012/healthz
curl -sS http://100.77.144.14:8012/stats
lsof -nP -iTCP:8012 -sTCP:LISTEN        # one socket, on 100.77.144.14 only
kill -9 $(pgrep -f 'desk_camera_mcp')   # KeepAlive respawns it
```

## 3. Auto-update (Phase 4)

Once a GitHub Release exists, the LaunchAgent can run the fetch-launch
launcher instead of the venv python: set `ProgramArguments` to
`/Users/nick/.local/share/desk-camera-mcp/fetch-launch.sh` (cold-start snippet
in `LAUNCHING.md`). The launcher fetches the newest release, verifies the
sha256, unpacks it under `$DEPLOY_DIR`, flips `current`, and execs
`current/bin/desk-camera-mcp`. Re-confirm a capture still works after the swap
(the TCC grant is inherited by the launchd child and is not tied to the binary
path).

## 4. MCPHub (Phase 3, on ryzen)

See `AGENTS.md` §Phase 3: register `desk-camera` as streamable-http at
`http://100.77.144.14:8012/mcp` (tailnet IP, never `mac-studio`), add it to the
`dev` group only, never `core`, and back up the groups table first.
