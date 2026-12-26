"""The question to the human before something is lost for good: an argument such as `confirm=true` is only the model's word."""
import hashlib
import json
import os
import re
from dataclasses import dataclass, field

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from .guard import Refused

UNASKED_ENV = "NOTEBOOKLM_CHROME_DONT_ASK"
DELETES = {"notebook_delete", "source_delete", "studio_delete"}
RENAMES = {"notebook_rename", "source_rename", "studio_rename"}
SHOWN = 20


class Confirm(BaseModel):
    confirm: bool = Field(description="Yes, do it")


def off():
    return os.environ.get(UNASKED_ENV) == "1"


def wanted(tool, arguments):
    """Is this a call that deletes, and is the human to be asked about it."""
    if tool not in DELETES or off():
        return False
    if tool == "source_delete" and arguments.get("source") is None and arguments.get("sources") is None:
        return False  # names nothing: the tool refuses it, there is nothing to ask about
    try:
        return TypeAdapter(bool).validate_python(arguments.get("confirm", False))
    except ValidationError:
        return False  # the tool refuses such a value itself


def line(text):
    """Titles are written by other people: one short line, so that they cannot pass for a part of the question."""
    text = "".join(c if c.isprintable() else " " for c in str(text))
    return f"«{text[:100]}…»" if len(text) > 100 else f"«{text}»"


def question(preview, notebook):
    """What will be gone, in words. `preview`: the answer of the library to the same call without `confirm`."""
    many = preview.get("sources", preview.get("items"))
    if many is None:
        what = {"delete_notebook": "notebook", "delete_source": "source"}.get(preview["action"], preview.get("type") or "item")
        known = preview.get("title") or preview.get("source_id") or preview.get("item_id") or preview["notebook_id"]
        text = f"Delete the {what} {line(known)}"
    else:
        named = "; ".join(line(x.get("title") or x.get("source_id") or x.get("item_id")) for x in many[:SHOWN])
        more = f" and {len(many) - SHOWN} more" if len(many) > SHOWN else ""
        kind = ("source" if "sources" in preview else "item") + ("" if len(many) == 1 else "s")
        text = f"Delete {len(many)} {kind}: {named}{more}"
    if preview["action"] != "delete_notebook":
        text += f" from the notebook {line(notebook)}"
    return f"{text}? This cannot be undone."


def exact(arguments, preview):
    """The same call on the very things that were shown: a name could lead to another one a minute later."""
    out = {**arguments, "notebook": preview["notebook_id"]}
    for one, one_id, many in (("source", "source_id", "sources"), ("item", "item_id", "items")):
        if arguments.get(one) is not None:
            out[one] = preview[one_id]
        if arguments.get(many) is not None:
            out[many] = [x[one_id] for x in preview[many]]
    return out


@dataclass
class Edit:
    """What an edit is about to replace. `question` is empty when nothing is lost: `before` in the answer is enough.
    `kept`: what the call leaves out and must stay, sent along as it is, so that a missing field is not read as an empty one."""
    arguments: dict
    before: dict
    old: str = ""
    question: str = ""
    kept: dict = field(default_factory=dict)


def holds(new, old):
    """Is the whole old text still there, as text of its own and not as a part of other words."""
    return re.search(rf"(?<!\w){re.escape(old.strip())}(?!\w)", new) is not None


async def replaced(context, tool, arguments):
    """Read what the call would replace, or None when the call is not such an edit. NotebookLM keeps no versions."""
    from notebooklm.exceptions import NotFoundError, NoteNotFoundError
    from notebooklm.mcp._context import get_client
    from notebooklm.mcp._errors import mcp_errors
    from notebooklm.mcp._resolve import resolve_note, resolve_notebook, resolve_source
    from notebooklm.mcp.tools._studio_items import resolve_studio_item

    def text(name):
        return arguments.get(name) if isinstance(arguments.get(name), str) else ""

    names = {"note_save": ["note"], "source_rename": ["source"], "studio_rename": ["item"]}.get(tool, [])
    if tool not in RENAMES | {"note_save", "chat_configure"} or not all(text(n) for n in ["notebook", *names]):
        return None
    if tool == "note_save" and arguments.get("title") is None and arguments.get("content") is None:
        return None  # nothing to change: the tool says so itself
    with mcp_errors():
        client = await get_client(context)
        notebook = await resolve_notebook(client, arguments["notebook"], strict=True)
        pinned = {**arguments, "notebook": notebook}
        if tool == "chat_configure":
            now = await client.chat.get_settings(notebook)
            old = now.custom_prompt or ""
            before = {"previous_settings": {"goal": now.goal.name.lower(), "response_length": now.response_length.name.lower(),
                                            "custom_prompt": now.custom_prompt}}
            new = text("goal").strip()
            if (new or text("chat_mode")) and old.strip() and not holds(new, old):
                into = f"new ones, which begin {line(new)}" if new else f"the preset {line(text('chat_mode'))}"
                return Edit(pinned, before, old, f"Replace the chat instructions of the notebook {line(arguments['notebook'])}, which begin "
                            f"{line(old)} ({len(old)} characters), with {into}? The old ones are not kept: this cannot be undone.")
            return Edit(pinned, before)
        if tool == "note_save":
            note_id = await resolve_note(client, notebook, arguments["note"], strict=True)
            note = next((n for n in await client.notes.list(notebook) if n.id == note_id), None)
            if note is None:
                raise NoteNotFoundError(note_id)
            pinned["note"], before, old, new = note_id, {"previous_title": note.title}, note.content or "", arguments.get("content")
            kept = {k: v for k, v in (("title", note.title), ("content", old)) if arguments.get(k) is None}
            if new is None or not old.strip() or holds(str(new), old):
                return Edit(pinned, before, old, kept=kept)
            into = f"a new one, which begins {line(new)}" if str(new).strip() else "nothing"
            return Edit(pinned, before, old, f"Replace the text of the note {line(note.title)}, which begins {line(old)} ({len(old)} characters), "
                        f"in the notebook {line(arguments['notebook'])} with {into}? The old text is not kept: this cannot be undone.", kept)
        if tool == "studio_rename":
            try:
                item = await resolve_studio_item(client, notebook, arguments["item"].strip(), mutating=True)
            except NotFoundError:
                return Edit(pinned, {"previous_title": None})  # the tool looks further: some mind maps are not in the list
            return Edit({**pinned, "item": item.item_id}, {"previous_title": item.title})
        one, listed = notebook, client.notebooks.list
        if tool == "source_rename":
            one = pinned["source"] = await resolve_source(client, notebook, arguments["source"], strict=True)

            async def listed():
                return await client.sources.list(notebook)
        return Edit(pinned, {"previous_title": next((x.title for x in await listed() if x.id == one), None)})


async def agreed(context, text, about):
    """True for a yes, or the question itself where the protocol sends it as the result of the call (2026-07-28).
    `about`: what the yes is for; when it changes, the question is put again."""
    from fastmcp.tools.base import InputRequiredToolResult
    from mcp_types import ElicitRequest, ElicitRequestFormParams, ElicitResult, InputRequiredResult
    from mcp_types.version import MODERN_PROTOCOL_VERSIONS

    request = context.request_context if context else None
    capabilities = context.session.client_capabilities if request else None
    dialogs = capabilities.elicitation if capabilities else None
    if dialogs is None or (dialogs.form is None and dialogs.url is not None):
        raise Refused("this client cannot show the user a dialog, and the model's word is not a yes: nothing was done. The user "
                      f"can do it in the NotebookLM interface, or start the server with {UNASKED_ENV}=1")
    if request.protocol_version not in MODERN_PROTOCOL_VERSIONS:
        answer = await context.elicit(text, Confirm)
        yes = answer.action == "accept" and answer.data.confirm
    else:
        key = "yes-" + hashlib.sha256(json.dumps([text, about], sort_keys=True).encode()).hexdigest()[:16]
        answer = (context.input_responses or {}).get(key)
        if answer is None:
            form = ElicitRequestFormParams(message=text, requested_schema=Confirm.model_json_schema())
            return InputRequiredToolResult(InputRequiredResult(input_requests={key: ElicitRequest(params=form)}))
        yes = isinstance(answer, ElicitResult) and answer.action == "accept" and (answer.content or {}).get("confirm") is True
    if not yes:
        raise Refused("the user declined in the confirmation dialog: nothing was done")
    return True
