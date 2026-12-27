"""Entry point for ``python -m desk_camera_mcp`` and the ``desk-camera-mcp`` shim."""

from __future__ import annotations

import argparse
import sys

from . import __version__


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="desk-camera-mcp",
        description=(
            "MCP server for the clamped desk webcam (streamable-http, "
            "tailnet-only) with a small HTTP /healthz, /stats and gallery surface."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"desk-camera-mcp {__version__}",
    )
    return parser


def serve() -> int:
    import uvicorn

    from .config import Config
    from .server import create_http_app
    from .service import DeskCameraService

    config = Config.from_env()
    service = DeskCameraService(config)
    # Nobody is watching yet: keep the live helper paused until a viewer
    # connects (see service.live_viewer_joined / live_viewer_left).
    service.live_idle()
    service.start_live_reaper()
    app = create_http_app(service)
    print(
        f"desk-camera-mcp {__version__} listening on http://{config.host}:{config.port} "
        f"(data dir {config.data_dir})",
        flush=True,
    )
    uvicorn.run(app, host=config.host, port=config.port, log_level="info")
    return 0


def main(argv: list[str] | None = None) -> int:
    build_parser().parse_args(argv)
    return serve()


if __name__ == "__main__":
    sys.exit(main())
