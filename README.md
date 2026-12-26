# notebooklm-chrome-mcp

An MCP server that lets Claude (or any MCP client) work with Google NotebookLM: list and create notebooks, add sources,
ask questions with citations, generate audio, video, reports and quizzes, run deep research.

The NotebookLM tools themselves come from [teng-lin/notebooklm-py](https://github.com/teng-lin/notebooklm-py). This
project changes how they reach Google and what they are allowed to do:

- **Your cookies stay in Chrome.** Other setups copy the Google login into a file. Here every request is made by a
  Chrome you started and signed in to yourself, from a hidden blank page. The server never asks for a cookie and stores
  none.
- **Keys do not leave by accident.** Uploads come from one folder and are documents, images, audio or video. Hidden
  files, `secrets` folders and notes named like a password, a key or a token are refused even there. Downloads are
  always new files, never in a hidden folder.
- **No sharing.** The tools that open a notebook to other people are removed.
- **What cannot be undone takes a human.** Before a notebook, a source or a note is deleted, and before the text of a note or your
  own chat instructions are replaced, the server asks you in a dialog and names what will be gone. If your MCP client has no
  dialogs, it refuses.
- **Google only.** A request or a redirect to any other host is refused, and so is a Chrome on another machine.
- **Light on the browser.** The hidden page loads nothing of NotebookLM and closes after a minute of silence.

**Unofficial.** Not affiliated with Google. NotebookLM has no public API, so this relies on the internal requests of its
web page: it can stop working at any time, and Google's terms may not allow automated access. Use it at your own risk.

## Install

Python 3.10 or newer and Google Chrome. Tested on Linux with Python 3.10, 3.11, 3.13 and 3.14 and Chrome 158 and 159.
On macOS the offline tests pass (Python 3.13), a signed-in Chrome was not tried. Windows is not supported.

```bash
python3 -m venv ~/.venvs/notebooklm-chrome-mcp
~/.venvs/notebooklm-chrome-mcp/bin/pip install git+https://github.com/swwway/notebooklm-chrome-mcp
```

1. Start Chrome with a debugging port and a profile of its own, and sign in to Google in it by hand:

```bash
google-chrome --remote-debugging-port=9222 --user-data-dir="$HOME/.chrome-notebooklm"
```

On macOS the program is `"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"`.

**Any program on your computer that can reach port 9222 controls that browser and the account in it.** Do not use your
everyday profile, never expose the port to the network, and close this Chrome when you are done.

2. Check it:

```bash
~/.venvs/notebooklm-chrome-mcp/bin/notebooklm-chrome-mcp check
```

3. Add the server to Claude Code:

```bash
claude mcp add notebooklm -- ~/.venvs/notebooklm-chrome-mcp/bin/notebooklm-chrome-mcp serve
```

Other MCP clients: command `notebooklm-chrome-mcp`, argument `serve`, transport stdio.

**As a bundle.** A client that opens MCP bundles (`.mcpb`, for example Claude Desktop) can install the file from
[Releases](https://github.com/swwway/notebooklm-chrome-mcp/releases) instead of steps 2 and 3; it asks for the folder and needs
no Python set up by you.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `NOTEBOOKLM_CHROME_URL` | `http://127.0.0.1:9222` | Chrome's debugging address. Loopback only |
| `NOTEBOOKLM_MCP_ALLOWED_ROOTS` | the folder the client was started in | Folders for uploads and downloads, separated by `:`. If the client starts in your home folder, above it, or in a hidden, `secrets` or `credentials` folder, the default is `files` in the settings folder |
| `NOTEBOOKLM_CHROME_DONT_ASK` | off | `1` lets the model delete and replace without asking you. For automation, and for clients without dialogs if you approve each tool call there |
| `NOTEBOOKLM_CHROME_HOME` | `~/.config/notebooklm-chrome-mcp` | Settings folder. Holds a login file with placeholders, because the library asks for one |
| `NOTEBOOKLM_CHROME_IDLE` | `60` | Seconds of silence before the hidden page is closed |
| `NOTEBOOKLM_CHROME_TRACE` | off | `1` prints one line per request to stderr: host and path, no query and no content |

`notebooklm-chrome-mcp tools` lists the tools without touching the network.

## How it works

`chrome_http.py` replaces the network layer of `httpx`, which the library uses. A request becomes a `fetch()` in a blank
page on the same Google origin, driven over the Chrome DevTools Protocol, and the answer goes back to the library. Large
files travel in pieces of 3 MB. A long chat answer, which Google streams as hundreds of growing copies, is thinned to
the last one on the way.

The MCP server is the library's own, with a guard in front of every tool call (`guard.py`).

## Tests

```bash
git clone https://github.com/swwway/notebooklm-chrome-mcp && cd notebooklm-chrome-mcp
python3 -m venv .venv && .venv/bin/pip install -e .
.venv/bin/python -m unittest discover -s tests
```

They run offline: against a fake Chrome, and against a real headless one with an empty profile and no way out to the
network. The real one needs Chrome and `openssl`, the page's own JavaScript needs Node.js 18 or newer; what is missing
is skipped.

## License

[MIT](LICENSE). notebooklm-py is MIT, by Teng Lin.

Made by [Aspthea](https://aspthea.com), a web design studio.
