"""The question to the human before something is deleted: `confirm=true` is an argument, so it is only the model's word."""
import hashlib
import json
import os

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from .guard import Refused

UNASKED_ENV = "NOTEBOOKLM_CHROME_DELETE_UNASKED"
DELETES = {"notebook_delete", "source_delete", "studio_delete"}
SHOWN = 20


class Confirm(BaseModel):
    confirm: bool = Field(description="Yes, delete")


def wanted(tool, arguments):
    """Is this a call that deletes, and is the human to be asked about it."""
    if tool not in DELETES or os.environ.get(UNASKED_ENV) == "1":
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


async def agreed(context, preview, notebook):
    """True for a yes, or the question itself where the protocol sends it as the result of the call (2026-07-28)."""
    from fastmcp.tools.base import InputRequiredToolResult
    from mcp_types import ElicitRequest, ElicitRequestFormParams, ElicitResult, InputRequiredResult
    from mcp_types.version import MODERN_PROTOCOL_VERSIONS

    text = question(preview, notebook)
    request = context.request_context if context else None
    capabilities = context.session.client_capabilities if request else None
    dialogs = capabilities.elicitation if capabilities else None
    if dialogs is None or (dialogs.form is None and dialogs.url is not None):
        raise Refused("this client cannot show the user a dialog, and nothing is deleted on the model's word. The user can "
                      f"delete it in the NotebookLM interface, or start the server with {UNASKED_ENV}=1")
    if request.protocol_version not in MODERN_PROTOCOL_VERSIONS:
        answer = await context.elicit(text, Confirm)
        yes = answer.action == "accept" and answer.data.confirm
    else:
        key = "delete-" + hashlib.sha256(json.dumps([text, preview], sort_keys=True).encode()).hexdigest()[:16]
        answer = (context.input_responses or {}).get(key)
        if answer is None:
            form = ElicitRequestFormParams(message=text, requested_schema=Confirm.model_json_schema())
            return InputRequiredToolResult(InputRequiredResult(input_requests={key: ElicitRequest(params=form)}))
        yes = isinstance(answer, ElicitResult) and answer.action == "accept" and (answer.content or {}).get("confirm") is True
    if not yes:
        raise Refused("the user declined in the confirmation dialog: nothing was deleted")
    return True
