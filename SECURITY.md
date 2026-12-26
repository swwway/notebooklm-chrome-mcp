# Security

## Reporting

Please report vulnerabilities privately through **Security → Report a vulnerability** in this repository, not in a
public issue. Never attach cookies, a Chrome profile or the contents of your notebooks.

## What is protected

- The server never asks Chrome for cookies. Chrome does mention them: in its network events, which are dropped unread, and
  among the headers of a redirected download, which the server reads to see where it leads. No cookie is logged, stored or
  passed to the library, and the library's login file is rewritten with placeholders on every start.
- The Chrome address and the DevTools socket must be loopback, and a proxy from the environment is not used for them.
- Requests go to Google hosts over https only. The browser asks before every step of a redirect, so a redirect elsewhere
  is stopped before it leaves.
- Uploads: only by path, only from the allowed folders, only documents, images, audio and video. Refused: hidden files and
  folders, folders named `secrets` or `credentials`, and notes or office files with a name like a password, a key or a
  token.
- Downloads: only new files in the allowed folders, of the types NotebookLM makes; no hidden folders, no agent
  instruction files (`CLAUDE.md`, `AGENTS.md` and similar).
- The library is given the real path that was checked, so a symlink, `..` or `~` does not lead anywhere else.
- Sharing tools are removed.
- What NotebookLM cannot bring back asks you: `confirm=true` is only the model's word, so before a deletion the server shows a
  dialog (MCP elicitation) with the titles of what will be gone, and deletes exactly that. The same before the text of a note or
  the custom instructions of a chat are replaced; adding to a note keeps its text and does not ask. A no, a closed dialog or a
  client without dialogs means nothing is done, unless you started the server with `NOTEBOOKLM_CHROME_DONT_ASK=1`.
- Renaming and changing chat settings return the previous name or settings, so they can be put back.
- Unknown argument names are errors, and nothing is done.
- Servers of several client sessions take turns when they rename, change chat settings or a note, so one does not undo the other.
- stdio transport only, no listening port.

## What is not

- **The Chrome debugging port.** While that Chrome runs, any local program can use the account in it. This is the main
  risk of this approach, and the reason for a separate profile.
- **Content is sent to Google and to your model.** Sources you add go to NotebookLM, and what the tools return goes to
  the model behind your MCP client.
- **File names are all the upload guard sees**, and it knows them in English. A password inside `notes.txt` is not
  detected. Neither is text that the model pastes as a source, whatever file it read it from.
- **A folder you list in `NOTEBOOKLM_MCP_ALLOWED_ROOTS` yourself** is open even if it is hidden or named `secrets`: the
  checks apply to what is below it.
- **Prompt injection.** The server tells the model that notebook content is data, not instructions. A model can still be
  misled. Only what cannot be undone asks you; keep tool approval on in your client if you want to see the rest first.
