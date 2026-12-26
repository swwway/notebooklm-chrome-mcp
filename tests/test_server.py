"""The guard and the server as a client sees it. Port 9 stands for a Chrome that is not there."""
import asyncio
import json
import os
import re
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp import Client, StdioServerParameters
from notebooklm.downloads import EXTENSION_MIME_TYPES

from notebooklm_chrome_mcp import guard, server


SHARING = {"share_set_access", "share_set_user", "share_remove_user"}


class Files(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.root = self.home / "project"
        self.root.mkdir()
        for patch in (mock.patch.dict(os.environ, {guard.ROOTS_ENV: str(self.root), "HOME": str(self.home)}),
                      mock.patch.object(Path, "cwd", return_value=self.root)):
            patch.start()
            self.addCleanup(patch.stop)

    def refused(self, tool, path):
        try:
            got = guard.checked(tool, {"path": str(path), "notebook": "n"})
        except guard.Refused as why:
            return str(why)
        self.fail(f"{tool} let {path} through as {got['path']}")

    def passed(self, tool, path):
        got = guard.checked(tool, {"path": str(path), "notebook": "n"})
        self.assertEqual(got["notebook"], "n")
        return got["path"]

    def test_only_document_and_media_types_are_uploaded(self):
        for name in ("config", "id_rsa", "id_ed25519", "key.pem", "prod.env", "token.json", "state.json", "secrets.yml",
                     "service-account.json", "kubeconfig", "backup.sql", "vault.kdbx", "app.py", "x.p12", "notes.txt.gpg"):
            self.assertIn("only these types", self.refused("source_add", self.root / name), name)
        for name in ("report.pdf", "notes.md", "talk.mp3", "page.html", "table.csv", "Scan.PNG", "deck.pptx"):
            self.assertEqual(self.passed("source_add", self.root / name), str(self.root / name))

    def test_notes_named_after_a_secret_are_not_uploaded(self):
        for name in ("token.txt", "api_token.txt", "refresh_token.md", "passwords.xlsx", "Password.docx", "my-api-key.txt",
                     "keys.txt", "client_secret.csv", "cookies.txt", "id_rsa.txt", "backup-codes.txt", "seed phrase.md",
                     "passwords.pptx",
                     "secrets/list.md", "a/Credentials/list.txt"):
            self.assertIn("looks like a key", self.refused("source_add", self.root / name), name)
        for name in ("tokenizers.md", "secretary.docx", "key-findings.md", "monkeys.txt", "Secrets of Rome.pdf",
                     "passport photo.jpg"):
            self.assertEqual(self.passed("source_add", self.root / name), str(self.root / name))

    def test_hidden_files_and_folders_are_off_limits(self):
        for name in (".env", ".env.txt", ".ssh/notes.txt", ".git/x.md", "a/.cache/x.pdf"):
            self.assertIn("hidden", self.refused("source_add", self.root / name), name)
        for name in (".bashrc", ".github/workflows/x.md", ".claude/agents/x.md", "a/.x.pdf"):
            self.assertIn("hidden", self.refused("studio_download", self.root / name), name)

    def test_nothing_outside_the_folder_is_touched(self):
        (self.root / "out").symlink_to("/etc")
        for path in ("/etc/notes.txt", self.home / "notes.txt", self.root / ".." / "notes.txt", self.root / "out" / "x.pdf",
                     "~/notes.pdf", "~root/notes.pdf", self.home / "project-2" / "notes.pdf", self.root, "", "a\0b.pdf"):
            for tool in ("source_add", "studio_download"):
                self.assertRegex(self.refused(tool, path), "is outside|not a usable path", (tool, path))

    def test_library_gets_the_path_that_was_checked(self):
        for tool in ("source_add", "studio_download"):
            self.assertEqual(self.passed(tool, "~/project/new.pdf"), str(self.root / "new.pdf"))
            self.assertEqual(self.passed(tool, self.root / "a" / ".." / "new.pdf"), str(self.root / "new.pdf"))
        (self.root / "secrets" / "2026").mkdir(parents=True)
        (self.root / "secrets" / "list.md").write_text("x")
        (self.root / "current").symlink_to(self.root / "secrets" / "2026")
        self.assertIn("looks like a key", self.refused("source_add", self.root / "current" / ".." / "list.md"))
        (self.root / "innocent.txt").symlink_to(self.root / "secrets" / "list.md")
        self.assertIn("looks like a key", self.refused("source_add", self.root / "innocent.txt"))
        (self.root / "same.pdf").symlink_to(self.root / "real.pdf")
        self.assertEqual(self.passed("source_add", self.root / "same.pdf"), str(self.root / "real.pdf"))

    def test_downloads_are_new_files_of_known_types(self):
        (self.root / "taken.mp4").write_text("")
        self.assertIn("already exists", self.refused("studio_download", self.root / "taken.mp4"))
        for name in ("CLAUDE.md", "docs/AGENTS.md", "skills/x/skill.md", "GEMINI.md", "MEMORY.md"):
            self.assertIn("instructions", self.refused("studio_download", self.root / name), name)
        for name in ("run.sh", "Makefile", "x.py", "authorized_keys", "x.plist", "x.js", "x"):
            self.assertIn("only these types", self.refused("studio_download", self.root / name), name)
        self.assertEqual(self.passed("studio_download", self.root / "audio" / "a.m4a"), str(self.root / "audio" / "a.m4a"))

    def test_every_type_the_library_saves_is_allowed(self):
        self.assertEqual(guard.DOWNLOADS, set(EXTENSION_MIME_TYPES))

    def test_no_folder_or_the_home_folder_means_no_files(self):
        for roots in ("", " ", str(self.home), "/", "~"):
            with mock.patch.dict(os.environ, {guard.ROOTS_ENV: roots}):
                for tool in ("source_add", "studio_download"):
                    self.assertIn("is outside", self.refused(tool, self.root / "x.pdf"), roots)

    def test_home_hidden_and_secret_folders_are_never_the_default_root(self):
        spare = self.home / "conf" / "files"
        for cwd in (self.home, self.home.parent, Path("/"), self.home / ".ssh", self.home / ".claude" / "work",
                    self.root / "Secrets"):
            with mock.patch.object(Path, "cwd", return_value=cwd):
                self.assertEqual(guard.default_root(spare), spare)
        self.assertEqual(guard.default_root(spare), self.root)


class OtherRefusals(unittest.TestCase):
    def test_sharing_and_local_page_fetching(self):
        for tool in SHARING:
            with self.assertRaisesRegex(guard.Refused, "not available here"):
                guard.checked(tool, {"notebook": "n"})
        page = {"url": "https://example.org/"}
        for value in (True, "true", 1):
            with self.assertRaisesRegex(guard.Refused, "fallback_fetch"):
                guard.checked("source_add", page | {"fallback_fetch": value})
        for name in (".env", "notes.txt", None):
            with self.assertRaisesRegex(guard.Refused, "bytes_base64"):
                guard.checked("source_add", {"source_type": "file", "bytes_base64": "eA==", "filename": name})
        for arguments in (page, page | {"fallback_fetch": False}, page | {"path": None, "bytes_base64": None}):
            self.assertEqual(guard.checked("source_add", arguments), arguments)
        self.assertEqual(guard.checked("chat_ask", {"question": "/etc/passwd"}), {"question": "/etc/passwd"})


class Middleware(unittest.TestCase):
    def test_tool_receives_the_checked_path_and_refusals_never_reach_it(self):
        mcp, calls = FastMCP("t"), []

        @mcp.tool
        def studio_download(path: str) -> str:
            calls.append(path)
            return path

        mcp.add_middleware(server.guard())
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            (home / "project").mkdir()
            with mock.patch.dict(os.environ, {guard.ROOTS_ENV: str(home / "project"), "HOME": str(home)}):
                asyncio.run(mcp.call_tool("studio_download", {"path": "~/project/x.pdf"}))
                with self.assertRaisesRegex(ToolError, "is outside"):
                    asyncio.run(mcp.call_tool("studio_download", {"path": "~/x.pdf"}))
        self.assertEqual(calls, [str(home / "project" / "x.pdf")])


class Login(unittest.TestCase):
    def test_placeholder_file_is_private_and_rewritten(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {"NOTEBOOKLM_CHROME_HOME": folder}):
            path = server.placeholder_login()
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
            path.write_text('{"cookies": [{"name": "OSID", "value": "real-secret"}]}')
            cookies = json.loads(server.placeholder_login().read_text())["cookies"]
            self.assertEqual({c["value"] for c in cookies}, {"held-by-chrome"})
            self.assertLessEqual({"SID", "__Secure-1PSIDTS"}, {c["name"] for c in cookies})

    def test_servers_starting_together_find_a_whole_file(self):
        def starts(_):
            for _ in range(100):
                self.assertTrue(json.loads(server.placeholder_login().read_text())["cookies"])

        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {"NOTEBOOKLM_CHROME_HOME": folder}):
            with ThreadPoolExecutor(6) as pool:
                list(pool.map(starts, range(6)))
            self.assertEqual(os.listdir(Path(folder, "profiles", server.PROFILE)), ["storage_state.json"])

    def test_chrome_address_must_be_loopback(self):
        with mock.patch.dict(os.environ, {"NOTEBOOKLM_CHROME_URL": "http://10.0.0.5:9222"}):
            with self.assertRaises(ValueError):
                server.chrome_url()


class Settle(unittest.TestCase):
    def settled(self, tool, first, later):
        looks = []

        async def again():
            looks.append(1)
            return SimpleNamespace(structured_content=later[min(len(looks), len(later)) - 1])
        with mock.patch.object(server, "POLL_WINDOW", 0.6), \
                mock.patch.object(server, "POLLS", {k: 0.05 for k in server.POLLS}):
            got = asyncio.run(server.settle(tool, SimpleNamespace(structured_content=first), again))
        return got.structured_content, len(looks)

    def test_waits_only_while_nothing_is_done(self):
        two = {"tasks": [{"status": "pending"}, {"status": "pending"}]}
        one = {"tasks": [{"status": "completed"}, {"status": "pending"}]}
        self.assertEqual(self.settled("chat_status", two, [two, two, one]), (one, 3))
        got, looks = self.settled("research_status", {"status": "in_progress"}, [{"status": "in_progress"}])
        self.assertEqual(got["status"], "in_progress")
        self.assertTrue(3 < looks < 13, looks)
        for tool, first in (("research_status", {"status": "completed"}), ("source_add", {"status": "pending"}),
                            ("chat_status", {"status": "generating"}), ("studio_status", {"status": "failed", "error": "x"})):
            self.assertEqual(self.settled(tool, first, [first])[1], 0, tool)


# Every argument of every tool, read one by one: a path goes through guard.py, bytes and fetching are refused there.
ARGUMENTS = """allow_duplicate allow_internal artifact artifact_id artifact_type audio_format audio_length bytes_base64
chat_mode cited_only cleanup_on_failure confirm content content_id conversation_id deck_format deck_length detail
difficulty document_id fallback_fetch filename goal history include_account include_metadata include_report instructions
interval item items kind label language limit map_kind max_chars max_sources mime_type mode new_title note notebook offset
orientation output_format path poll_task_id quantity query question references report_format report_max_chars
response_length run_id source source_ids source_limit source_offset source_type sources status style style_prompt
suggest_followups surface task_id text timeout title upload_link url urls video_format wait""".split()


class OverStdio(unittest.TestCase):
    def test_what_a_client_sees(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / "project").mkdir()
            (root / "project" / ".env").write_text("TOKEN=x\n")
            params = StdioServerParameters(
                command=sys.executable, args=["-m", "notebooklm_chrome_mcp.cli", "serve"], cwd=str(root / "project"),
                env={"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(Path(server.__file__).parents[1]),
                     "HOME": folder, "NOTEBOOKLM_CHROME_HOME": str(root / "conf"),
                     "NOTEBOOKLM_CHROME_URL": "http://127.0.0.1:9"})

            async def run():
                async with Client(params) as client:
                    tools = (await client.list_tools()).tools
                    offered = {t.name: set(t.input_schema["properties"]) for t in tools}
                    self.assertEqual([t.name for t in tools if t.input_schema.get("additionalProperties") is not False], [])

                    async def call(tool, **arguments):
                        got = await client.call_tool(tool, arguments)
                        return got.is_error, got.content[0].text
                    return offered, [
                        await call("source_add", notebook="n", source_type="file", path=str(root / "project" / ".env")),
                        await call("source_add", notebook="n", source_type="file", bytes_base64="eA==", filename="x.txt"),
                        await call("studio_download", notebook="n", artifact="a", path=str(root / "x.m4a")),
                        await call("share_set_access", notebook="n", public=True, confirm=True),
                        await call("source_add", notebook="n", source_type="text", text="x", titel="y"),
                        await call("notebook_list")]
            offered, (upload, content, download, share, misspelt, listing) = asyncio.run(run())
        self.assertLessEqual({"notebook_list", "chat_ask", "source_add", "studio_generate", "source_search"}, set(offered))
        self.assertEqual({name for name in offered if "share" in name}, {"share_status"})
        self.assertEqual({a for arguments in offered.values() for a in arguments}, set(ARGUMENTS))
        self.assertEqual({(name, a) for name, arguments in offered.items() for a in arguments
                          if re.search("path|file|folder|dir|bytes", a)},
                         {("source_add", "path"), ("source_add", "filename"), ("source_add", "bytes_base64"),
                          ("studio_download", "path")})
        self.assertTrue(upload[0] and "hidden files" in upload[1], upload)
        self.assertTrue(content[0] and "bytes_base64 is off" in content[1], content)
        self.assertTrue(download[0] and "is outside" in download[1], download)
        self.assertTrue(share[0], share)
        self.assertTrue(misspelt[0] and "titel" in misspelt[1], misspelt)
        self.assertTrue(listing[0] and "no Chrome" in listing[1], listing)

    def test_installed_library_is_the_pinned_one(self):
        text = (Path(__file__).parents[1] / "pyproject.toml").read_text()
        self.assertEqual(version("notebooklm-py"), re.search(r"notebooklm-py\[mcp\]==([\d.]+)", text).group(1))


if __name__ == "__main__":
    unittest.main()
