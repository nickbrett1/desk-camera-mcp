# Testing Guidelines

## Run Focused Tests on Changed Files Only

When running tests, always scope them to the files that have actually changed rather than running the full test suite. This keeps feedback fast and avoids noise from unrelated tests.

### How to identify changed files

Use `git` to find what has changed relative to the working directory:

```bash
# Unstaged + staged changes (everything modified vs HEAD)
git diff --name-only HEAD
```

Then map each changed source file to its corresponding test file:

| Source file                        | Test file                  |
| ---------------------------------- | -------------------------- |
| `src/desk_camera_mcp/store.py`     | `tests/test_store.py`      |
| `src/desk_camera_mcp/capture.py`   | `tests/test_capture.py`    |
| `src/desk_camera_mcp/server.py`    | `tests/test_server.py`     |

### Running focused tests with pytest

Pass the test file(s) directly to pytest to limit the run:

```bash
# Single test file
pytest tests/test_store.py

# Multiple test files
pytest tests/test_store.py tests/test_server.py
```

### Full suite

Only run the full suite (`pytest -q`) when:

- You have changed shared utilities used by many tests, or
- You are doing a final pre-commit validation of a large change set.

### No camera in CI

The test suite runs in a Linux container with no camera. Tests that need
`imagesnap` must skip when it is not on PATH, and everything else must run
against a faked/monkeypatched capture layer.
