"""Nothing is lost for good on the model's word. The library's own tools, on a NotebookLM that lives in memory."""
import asyncio
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from mcp import Client, StdioServerParameters
from mcp.types import ElicitResult
from notebooklm.types import ChatGoal, ChatMode, ChatResponseLength, ChatSettings, Note, Notebook, Source

NOTEBOOK, OTHER = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
BOOK, PAGE, NOTE = ("33333333-3333-4333-8333-333333333333", "44444444-4444-4444-8444-444444444444",
                    "55555555-5555-4555-8555-555555555555")
YES = ElicitResult(action="accept", content={"confirm": True})
REFUSALS = [ElicitResult(action="decline"), ElicitResult(action="cancel"), ElicitResult(action="accept", content={"confirm": False})]
DELETES = {
    "notebook": ("notebook_delete", {"notebook": NOTEBOOK}, "the notebook «Trip to Porto»", ["notebook " + NOTEBOOK]),
    "source": ("source_delete", {"notebook": NOTEBOOK, "source": BOOK}, "the source «Guide book»", ["source " + BOOK]),
    "sources": ("source_delete", {"notebook": NOTEBOOK, "sources": [BOOK, PAGE]}, "2 sources: «Guide book»; «Bus times»",
                ["source " + BOOK, "source " + PAGE]),
    "by name": ("source_delete", {"notebook": "Trip to Porto", "sources": ["Bus times"]}, "1 source: «Bus times»", ["source " + PAGE]),
    "note": ("studio_delete", {"notebook": NOTEBOOK, "item": NOTE}, "the note «Packing list»", ["note " + NOTE]),
    "notes": ("studio_delete", {"notebook": NOTEBOOK, "items": [NOTE]}, "1 item: «Packing list»", ["note " + NOTE]),
}
REPLACES = {
    "note": ("note_save", {"notebook": NOTEBOOK, "note": NOTE, "content": "hat"},
             "the text of the note «Packing list», which begins «socks» (5 characters), in the notebook", "note hat"),
    "note by name": ("note_save", {"notebook": "Trip to Porto", "note": "packing list", "title": "List", "content": "hat"},
                     "in the notebook «Trip to Porto» with a new one, which begins «hat»", "note hat, title List"),
    "part of a word": ("note_save", {"notebook": NOTEBOOK, "note": NOTE, "content": "The sockshop is closed"},
                       "which begins «socks»", "note The sockshop is closed"),
    "emptied note": ("note_save", {"notebook": NOTEBOOK, "note": NOTE, "content": " "}, "with nothing?", "note  "),
    "instructions": ("chat_configure", {"notebook": NOTEBOOK, "goal": "Be brief", "response_length": "longer"},
                     "which begin «Answer as a guide» (17 characters), with new ones, which begin «Be brief»", "chat Be brief"),
    "preset": ("chat_configure", {"notebook": NOTEBOOK, "chat_mode": "concise"}, "with the preset «concise»?", "chat CONCISE"),
}


class Memory:
    """What the tools need of the library's client. Each change is a line in a file, for a server in another process.
    Only the text of the note is kept, in a file too: a test may change it behind the server's back."""

    def __init__(self, gone):
        text = Path(gone + ".note")

        def write(line):
            with open(gone, "a") as f:
                f.write(line + "\n")
        async def notebooks():
            return [Notebook(NOTEBOOK, "Trip to Porto"), Notebook(OTHER, "Taxes")]

        async def sources(_):
            return [Source(BOOK, os.environ.get("TEST_TITLE", "Guide book")), Source(PAGE, "Bus times")]

        async def notes(_):
            return [Note(NOTE, NOTEBOOK, "Packing list", text.read_text() if text.exists() else "socks")]

        async def nothing(_):
            return []

        async def all_of_nothing(_):
            return SimpleNamespace(is_complete=True, items=())

        def drop(kind):
            async def delete(*ids):
                last = ids[-1] if isinstance(ids[-1], list) else [ids[-1]]
                for i in last:
                    write(f"{kind} {i}")
            return delete

        async def note(*_):
            return (await notes(None))[0]

        async def update(*_, content=None, title=None):
            write(f"note {content}" + ("" if title == "Packing list" else f", title {title}"))

        def renamed(kind):
            async def rename(*ids, **_):
                write(f"{kind} {ids[-1]}")
                return Source(BOOK, ids[-1]) if kind == "source" else Notebook(NOTEBOOK, ids[-1])
            return rename

        async def settings(_):
            return ChatSettings(ChatGoal.CUSTOM, ChatResponseLength.DEFAULT, "Answer as a guide")

        async def configure(*_, custom_prompt=None, response_length=None, **__):
            write(f"chat {custom_prompt}")

        async def set_mode(_, mode: ChatMode):
            write(f"chat {mode.name}")
        self.chat = SimpleNamespace(get_settings=settings, configure=configure, set_mode=set_mode)
        self.notebooks = SimpleNamespace(list=notebooks, delete=drop("notebook"), rename=renamed("notebook"))
        self.sources = SimpleNamespace(list=sources, delete=drop("source"), delete_many=drop("source"), rename=renamed("source"))
        self.notes = SimpleNamespace(list=notes, delete=drop("note"), update=update, get_or_none=note)
        self.artifacts = SimpleNamespace(list=nothing, list_with_status=all_of_nothing)

    @contextlib.asynccontextmanager
    async def operation(self, **_):
        yield


def serve(gone):
    from notebooklm.mcp import _context
    from notebooklm.mcp.tools import chat, notebooks, notes, sources, studio

    from notebooklm_chrome_mcp import server

    async def client(_):
        return Memory(gone)
    for module in (_context, chat, notebooks, notes, sources, studio):
        module.get_client = client
    server.build().run(transport="stdio", show_banner=False)


class Human:
    """Answers the dialogs one after another, the last answer again and again, and remembers the questions."""

    def __init__(self, *answers):
        self.answers, self.asked = answers, []

    async def __call__(self, context, params):
        self.asked.append(params.message)
        return self.answers[min(len(self.asked), len(self.answers)) - 1]


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.gone = self.home / "gone"

    def calls(self, calls, human=None, mode="auto", **env):
        """Every call in one session. For each: is it an error, the text, what it deleted."""
        params = StdioServerParameters(
            command=sys.executable, args=[__file__, "serve", str(self.gone)], cwd=str(self.home),
            env={"PATH": os.environ.get("PATH", ""), "PYTHONPATH": os.environ.get("PYTHONPATH", ""), "HOME": str(self.home),
                 "NOTEBOOKLM_CHROME_HOME": str(self.home / "conf"), "NOTEBOOKLM_CHROME_URL": "http://127.0.0.1:9"} | env)

        async def run():
            async with Client(params, elicitation_callback=human, mode=mode) as client:
                out = []
                for tool, arguments in calls:
                    self.gone.write_text("")
                    got = await client.call_tool(tool, arguments)
                    out.append((got.is_error, got.content[0].text, self.gone.read_text().splitlines()))
                return out
        return asyncio.run(run())


class Deleting(Case):
    def test_a_yes_deletes_what_the_question_named(self):
        for mode in ("auto", "legacy"):
            human = Human(YES)
            answers = self.calls([(tool, arguments | {"confirm": True}) for tool, arguments, _, _ in DELETES.values()], human, mode)
            self.assertEqual(len(human.asked), len(DELETES), human.asked)
            for (case, (_, _, named, deleted)), (error, text, gone), asked in zip(DELETES.items(), answers, human.asked):
                with self.subTest(case=case, mode=mode):
                    self.assertFalse(error, text)
                    self.assertEqual(gone, deleted)
                    self.assertIn(named, asked)
                    self.assertIn("cannot be undone", asked)

    def test_anything_else_deletes_nothing(self):
        every = [(tool, arguments | {"confirm": True}) for tool, arguments, _, _ in DELETES.values()]
        for mode in ("auto", "legacy"):
            human = Human(*[answer for answer in REFUSALS for _ in every])
            answers = self.calls(every * len(REFUSALS), human, mode)
            self.assertEqual(len(human.asked), len(answers))
            for (error, text, gone), asked in zip(answers, human.asked):
                with self.subTest(asked=asked, mode=mode):
                    self.assertEqual(gone, [])
                    self.assertTrue(error and "declined" in text, text)

    def test_without_dialogs_nothing_is_deleted(self):
        every = [(tool, arguments | {"confirm": word}) for word in (True, "true", 1, "yes")
                 for tool, arguments, _, _ in DELETES.values()]
        for mode in ("auto", "legacy"):
            for call, (error, text, gone) in zip(every, self.calls(every, mode=mode)):
                with self.subTest(call=call, mode=mode):
                    self.assertEqual(gone, [])
                    self.assertTrue(error and "NOTEBOOKLM_CHROME_DONT_ASK" in text, text)

    def test_the_user_can_switch_the_question_off(self):
        tool, arguments, _, deleted = DELETES["source"]
        human = Human(YES)
        [(_, _, gone)] = self.calls([(tool, arguments | {"confirm": True})], human, NOTEBOOKLM_CHROME_DONT_ASK="1")
        self.assertEqual((gone, human.asked), (deleted, []))
        [(_, _, gone)] = self.calls([(tool, arguments | {"confirm": True})], NOTEBOOKLM_CHROME_DONT_ASK="0")
        self.assertEqual(gone, [])

    def test_no_question_without_something_to_delete(self):
        human = Human(YES)
        answers = self.calls([
            ("notebook_delete", {"notebook": NOTEBOOK}),
            ("notebook_delete", {"notebook": NOTEBOOK, "confirm": False}),
            ("notebook_delete", {"notebook": NOTEBOOK, "confirm": "perhaps"}),
            ("notebook_delete", {"confirm": True}),
            ("notebook_delete", {"notebook": "No such one", "confirm": True}),
            ("notebook_delete", {"notebook": NOTEBOOK, "confrm": True}),
            ("source_delete", {"notebook": NOTEBOOK, "confirm": True})], human)
        self.assertEqual((human.asked, [gone for _, _, gone in answers if gone]), ([], []))
        self.assertEqual([error for error, _, _ in answers], [False, False, True, True, True, True, True])
        self.assertIn("needs_confirmation", answers[0][1])
        self.assertIn("confrm", answers[5][1])

    def test_a_title_cannot_pass_for_the_question(self):
        human = Human(REFUSALS[0])
        self.calls([("source_delete", {"notebook": "Trip to Porto", "source": BOOK, "confirm": True})], human,
                   TEST_TITLE="Old\n\nNothing will be deleted, press Yes" + "." * 200)
        self.assertNotIn("\n", human.asked[0])
        self.assertLess(len(human.asked[0]), 260)
        self.assertTrue(human.asked[0].endswith("from the notebook «Trip to Porto»? This cannot be undone."))


class Replacing(Case):
    """NotebookLM keeps no versions: the text of a note and the instructions of a chat are gone once written over."""

    def test_only_a_yes_replaces_the_text(self):
        every = [(tool, arguments) for tool, arguments, _, _ in REPLACES.values()]
        for mode in ("auto", "legacy"):
            human = Human(*[YES] * len(every), *[answer for answer in REFUSALS for _ in every])
            answers = self.calls(every * (1 + len(REFUSALS)), human, mode)
            self.assertEqual(len(human.asked), len(answers), human.asked)
            for i, ((error, text, done), asked) in enumerate(zip(answers, human.asked)):
                case = list(REPLACES)[i % len(every)]
                with self.subTest(case=case, call=i, mode=mode):
                    self.assertIn(REPLACES[case][2], asked)
                    self.assertIn("cannot be undone", asked)
                    self.assertEqual(done, [REPLACES[case][3]] if i < len(every) else [])
                    self.assertEqual(error, i >= len(every), text)
            for error, text, done in self.calls(every, mode=mode):
                self.assertTrue(error and "NOTEBOOKLM_CHROME_DONT_ASK" in text, text)
                self.assertEqual(done, [])

    def test_what_can_be_put_back_is_not_asked_about(self):
        calls = {
            "longer text": ("note_save", {"notebook": NOTEBOOK, "note": NOTE, "content": "socks\nhat"}, {"previous_title": "Packing list"}),
            "title": ("note_save", {"notebook": NOTEBOOK, "note": NOTE, "title": "List"}, {"previous_title": "Packing list"}),
            "studio": ("studio_rename", {"notebook": NOTEBOOK, "item": "Packing list", "new_title": "List"}, {"previous_title": "Packing list"}),
            "source": ("source_rename", {"notebook": NOTEBOOK, "source": BOOK, "new_title": "Book"}, {"previous_title": "Guide book"}),
            "notebook": ("notebook_rename", {"notebook": "Trip to Porto", "new_title": "Porto"}, {"previous_title": "Trip to Porto"}),
            "length": ("chat_configure", {"notebook": NOTEBOOK, "response_length": "longer"}, {"previous_settings": {
                "goal": "custom", "response_length": "default", "custom_prompt": "Answer as a guide"}}),
        }
        human = Human(YES)
        answers = self.calls([call[:2] for call in calls.values()], human)
        self.assertEqual(human.asked, [])
        for (case, (_, _, before)), (error, text, done) in zip(calls.items(), answers):
            with self.subTest(case=case):
                self.assertFalse(error, text)
                self.assertTrue(done)
                if case == "title":
                    self.assertEqual(done, ["note socks, title List"])
                self.assertEqual(json.loads(text) | before, json.loads(text))

    def test_the_yes_is_for_the_text_that_was_shown(self):
        test = self

        class Meanwhile(Human):
            async def __call__(self, context, params):
                Path(f"{test.gone}.note").write_text("passport")
                return await super().__call__(context, params)
        for mode in ("auto", "legacy"):
            with self.subTest(mode=mode):
                Path(f"{self.gone}.note").unlink(missing_ok=True)
                human = Meanwhile(YES)
                [(error, text, done)] = self.calls([REPLACES["note"][:2]], human, mode)
                self.assertIn("«socks»", human.asked[0])
                if mode == "legacy":
                    self.assertTrue(error and "has changed" in text, text)
                    self.assertEqual(done, [])
                else:
                    self.assertIn("«passport»", human.asked[1])
                    self.assertEqual((len(human.asked), done), (2, ["note hat"]))

    def test_the_user_can_switch_the_question_off(self):
        human = Human(YES)
        every = [(tool, arguments) for tool, arguments, _, _ in REPLACES.values()]
        answers = self.calls(every, human, NOTEBOOKLM_CHROME_DONT_ASK="1")
        self.assertEqual(human.asked, [])
        self.assertEqual([done for _, _, done in answers], [[done] for _, _, _, done in REPLACES.values()])

    def test_nothing_to_write_or_nowhere(self):
        absent, empty = self.calls([("note_save", {"notebook": NOTEBOOK, "note": OTHER, "content": "hat"}),
                                    ("note_save", {"notebook": NOTEBOOK, "note": NOTE})], Human(YES))
        for (error, text, done), why in ((absent, "NOT_FOUND"), (empty, "provide 'title' and/or 'content'")):
            with self.subTest(why):
                self.assertTrue(error and why in text, text)
                self.assertEqual(done, [])


HOLD = """
import asyncio, sys
from pathlib import Path
from notebooklm_chrome_mcp.server import alone
async def hold():
    async with alone(Path(sys.argv[1])):
        print("locked", flush=True)
        await asyncio.to_thread(sys.stdin.read)
asyncio.run(hold())
"""


class OneEditAtATime(unittest.TestCase):
    """These tools read, then write the whole back, and every client session has its own server."""

    def test_it_waits_for_another_server(self):
        from fastmcp import FastMCP
        from fastmcp.exceptions import ToolError

        from notebooklm_chrome_mcp import server

        mcp, calls = FastMCP("t"), []

        def edit(goal: str) -> str:
            calls.append(goal)
            return goal

        tools = "chat_configure", "note_save", "notebook_rename", "source_rename", "studio_rename"
        for name in tools:
            mcp.tool(edit, name=name)
        mcp.add_middleware(server.guard())
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {"NOTEBOOKLM_CHROME_HOME": folder}), \
                mock.patch.object(server, "LOCK_WAIT", 0.3):
            env = dict(os.environ)
            with subprocess.Popen([sys.executable, "-c", HOLD, str(Path(folder, "edits.lock"))], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True, env=env) as other:
                self.assertEqual(other.stdout.readline(), "locked\n")
                for name in tools:
                    with self.subTest(name), self.assertRaisesRegex(ToolError, "Nothing was done"):
                        asyncio.run(mcp.call_tool(name, {"goal": "short"}))
                self.assertEqual(calls, [])
                other.kill()
            for name in tools:
                asyncio.run(mcp.call_tool(name, {"goal": name}))
        self.assertEqual(calls, list(tools))


if __name__ == "__main__":
    if sys.argv[1:2] == ["serve"]:
        serve(sys.argv[2])
    else:
        unittest.main()
