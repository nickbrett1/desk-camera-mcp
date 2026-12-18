"""Smoke test: the src-layout package installs and imports cleanly."""


def test_package_imports():
    import desk_camera_mcp

    assert desk_camera_mcp.__version__
