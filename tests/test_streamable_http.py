"""End-to-end over real streamable-http: tools/list and an image block."""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from pathlib import Path

import pytest

from desk_camera_mcp.config import Config
from desk_camera_mcp.server import create_http_app
from desk_camera_mcp.service import DeskCameraService


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def live_server(config: Config, fake_imagesnap):
    import uvicorn

    cfg = Config(
        data_dir=config.data_dir,
        imagesnap=str(fake_imagesnap.path),
        capture_timeout=5.0,
        host="127.0.0.1",
        port=0,
    )
    port = _free_port()
    cfg = Config(
        data_dir=config.data_dir,
        imagesnap=str(fake_imagesnap.path),
        capture_timeout=5.0,
        host="127.0.0.1",
        port=port,
        jpegtran=config.jpegtran,
    )
    service = DeskCameraService(cfg)
    app = create_http_app(service)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    else:  # pragma: no cover
        raise RuntimeError("uvicorn did not start")
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=5)


def test_streamable_http_roundtrip(live_server: str, tmp_path: Path):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async def run() -> None:
        async with streamable_http_client(f"{live_server}/mcp") as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                names = {t.name for t in tools.tools}
                assert names == {
                    "capture_image",
                    "capture_kiyo_image",
                    "latest_image",
                    "list_images",
                    "get_image",
                    "find_images",
                    "delete_image",
                }
                result = await session.call_tool("capture_image", {"label": "e2e"})
                assert any(c.type == "image" for c in result.content)
                image = next(c for c in result.content if c.type == "image")
                assert image.mimeType == "image/jpeg"

    asyncio.run(run())
