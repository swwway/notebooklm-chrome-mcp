# notebooklm-chrome-mcp

MCP server (stdio, Python) for Google NotebookLM through a signed-in Chrome. Public repository, MIT.

## Layout

- `src/notebooklm_chrome_mcp/chrome_http.py` — httpx transport over the Chrome DevTools Protocol
- `guard.py` — what is refused: files, sharing, page fetching outside Google
- `ask.py` — the question to the human before a deletion or a replaced text, on both MCP protocols
- `server.py` — builds the server of `notebooklm-py` with the transport and the guard; `cli.py` — `serve`, `check`, `tools`
- `tests/` — offline, on a fake Chrome (`tests/fakes.py`) and on a real headless one (`tests/test_real_chrome.py`)

- `packaging/` — the MCP bundle and the registry card; `build.py` puts them together with the version of `pyproject.toml`

## Release

Raise `version` in `pyproject.toml`, run `uv lock`, merge, push the tag `vX.Y.Z`. `.github/workflows/release.yml` runs the
tests, makes the GitHub release with the `.mcpb` and publishes the card to the MCP registry.

## Check

`python -m unittest discover -s tests` in an environment with `pip install -e .`

## Rules

- Never read, log or store cookies. Tracing prints host and path only.
- A request that was sent and got no answer is a timeout or a read error, never `ConnectError`: the library repeats that
  one by itself, and a source would be added twice.
- Chrome itself sends a request once more, a POST too, when a reused connection breaks before the first byte of the
  answer. That second request is not ours.
- `notebooklm-py` is pinned to an exact version, because `server.py` touches its private names. Raise the pin only with
  the tests green and a live `check`.
- A tool that deletes is listed in `ask.DELETES`; one that writes over what is there, in `server.EDITS` and in `ask.replaced()`:
  it asks when the user's text would be lost, and otherwise returns what was there before.
- Every new tool argument that is a file path goes through `guard.py`, and the tool gets the path the guard returned.
- No notebook titles, account data or cookies in the repository, tests included.
