"""The DevTools transport against a fake Chrome: nothing here opens a browser or the network."""
import asyncio
import json
import os
import sys
import time
import unittest
from unittest import mock

import httpx
from fakes import ANSWER, CHAT_END, CHAT_SNAPS, CHAT_STREAM, NAME, SECRET, SIGN_IN, FakeChrome

from notebooklm_chrome_mcp import chrome_http, cli

APP = "https://app.example"


class WithFakeChrome(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = FakeChrome()
        await self.fake.start()
        self.base = f"http://127.0.0.1:{self.fake.port}"
        for name, value in (("CALL_TIMEOUT", 3), ("GOOGLE", (*chrome_http.GOOGLE, "app.example"))):
            patch = mock.patch.object(chrome_http, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.addAsyncCleanup(self.stop)

    async def stop(self):
        self.fake.hang_up()
        self.fake.server.close()

    def closed(self):
        return [m["params"]["targetId"] for m in self.fake.seen if m["method"] == "Target.closeTarget"]


class Socket(WithFakeChrome):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.chrome = chrome_http.Chrome(self.base)
        self.addAsyncCleanup(self.chrome.close)

    async def test_only_an_orphaned_page_of_ours_is_swept(self):
        self.fake.left = [
            {"targetId": "ORPHAN", "type": "page", "attached": False, "url": APP + "/__nlm_blank"},
            {"targetId": "BUSY", "type": "page", "attached": True, "url": APP + "/__nlm_blank"},
            {"targetId": "USER", "type": "page", "attached": False, "url": "https://mail.example/inbox"},
            {"targetId": "FRAME", "type": "iframe", "attached": False, "url": "https://x.example/__nlm_blank"}]
        await self.chrome.connect()
        self.assertEqual(self.closed(), ["ORPHAN"])

    async def test_request_and_answer_survive_the_trip(self):
        await self.chrome.connect()
        self.fake.seen.clear()
        status, headers, body = await self.chrome.fetch("POST", APP + "/rpc?x=1", {"x-keep": "1"}, b"payload", 20)
        heads = dict(headers)
        self.assertEqual((status, body), (200, ANSWER))
        self.assertNotIn("content-encoding", heads)
        self.assertEqual(heads["content-disposition"].decode(), NAME)
        self.assertIn("Fetch.fulfillRequest", [m["method"] for m in self.fake.seen])
        self.assertTrue(self.fake.seen[0]["params"]["hidden"])
        sent = self.fake.requests[-1]
        self.assertIn('credentials: "include"', sent["js"])
        self.assertEqual((sent["q"]["url"], sent["body"], sent["q"]["parts"]), (APP + "/rpc?x=1", b"payload", None))

    async def test_long_chat_answer_is_thinned_and_nothing_else_is(self):
        await self.chrome.connect()
        with mock.patch.object(chrome_http, "THIN_AFTER", 20000), mock.patch.object(chrome_http, "CHUNK", 5000):
            _, _, body = await self.chrome.fetch("POST", APP + "/_/S/GenerateFreeFormStreamed?bl=1", {}, b"q", 20)
            self.assertTrue(body.endswith(CHAT_SNAPS[-1] + CHAT_END))
            self.assertLess(len(body), len(CHAT_STREAM) // 3)
            _, _, body = await self.chrome.fetch("POST", APP + "/same-stream", {}, b"q", 20)
            self.assertEqual(body, CHAT_STREAM)

    async def test_large_bodies_travel_in_pieces(self):
        await self.chrome.connect()
        big = bytes(i % 241 for i in range(50000))
        with mock.patch.object(chrome_http, "CHUNK", 16384):
            _, _, body = await self.chrome.fetch("POST", APP + "/upload", {}, big, 20)
        self.assertEqual(self.fake.requests[-1]["body"], big)
        self.assertIsNone(self.fake.requests[-1]["q"]["body"])
        self.assertEqual(body, ANSWER)
        self.assertFalse(self.fake.kept)

    async def test_file_behind_a_redirect_keeps_cookies_in_the_browser(self):
        await self.chrome.connect()
        status, headers, body = await self.chrome.fetch("GET", APP + "/moved", {}, b"", 20)
        heads = dict(headers)
        self.assertEqual((status, body), (200, ANSWER))
        self.assertEqual(heads.get("content-type"), b"audio/mp4")
        self.assertNotIn("set-cookie", heads)
        self.assertNotIn("content-encoding", heads)
        self.assertEqual(heads["content-disposition"].decode(), NAME)
        self.assertIn("Fetch.failRequest", [m["method"] for m in self.fake.seen])
        self.assertEqual(self.closed(), [f"T{self.fake.targets}"])
        self.assertEqual(self.fake.went, [APP + "/moved", APP + "/next", "https://media.app.example/file"])

    async def test_a_navigation_dropped_by_chrome_is_a_failure_only_without_its_repeat(self):
        await self.chrome.connect()
        with mock.patch.object(chrome_http, "REPEAT", 0.3):
            status, _, body = await self.chrome.fetch("GET", APP + "/moved/dropped", {}, b"", 20)
            self.assertEqual((status, body, self.fake.went), (200, ANSWER, [APP + p for p in ("/moved/dropped", "/dropped", "/dropped")]))
            started = time.monotonic()
            for path, reason in (("/moved/lost", "Aborted"), ("/moved/refused", "ConnectionRefused")):
                with self.assertRaisesRegex(chrome_http.FetchFailed, f"could not load .*: {reason}"):
                    await self.chrome.fetch("GET", APP + path, {}, b"", 20)
            self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(len(self.closed()), 3)

    async def test_redirect_off_google_never_leaves_the_browser(self):
        await self.chrome.connect()
        for path, named in (("/astray", "evil.example"), ("/downgraded", "media.app.example")):
            self.fake.went.clear()
            with self.assertRaisesRegex(chrome_http.FetchFailed, f"leads to {named}, which is not Google over https"):
                await self.chrome.fetch("GET", APP + path, {}, b"", 20)
            self.assertEqual(self.fake.went, [APP + path])
            self.assertEqual(self.fake.seen[-2]["method"], "Fetch.failRequest")
            self.assertEqual(self.closed()[-1], f"T{self.fake.targets}")

    async def test_sign_in_page_is_reported_as_a_redirect(self):
        await self.chrome.connect()
        got = await self.chrome.fetch("GET", APP + "/signedout", {}, b"", 20)
        self.assertEqual(got, (302, [("location", SIGN_IN.encode())], b""))

    async def test_network_events_with_cookies_are_not_parsed(self):
        def loads(data, plain=json.loads):
            self.assertNotIn(SECRET, data if isinstance(data, str) else data.decode())
            return plain(data)
        await self.chrome.connect()
        with mock.patch.object(json, "loads", loads):
            _, _, body = await self.chrome.fetch("POST", APP + "/rpc", {}, b"x", 20)
        self.assertEqual(body, ANSWER)

    async def test_closed_page_is_replaced_and_the_request_sent_once(self):
        await self.chrome.connect()
        await self.chrome.fetch("POST", APP + "/rpc", {}, b"first", 20)
        for words in ("Session with given id not found.", "No target with given id found"):
            session, target = self.chrome._pages[APP]
            self.fake.gone[session] = words
            pages, asked = self.fake.targets, len(self.fake.requests)
            _, _, body = await self.chrome.fetch("POST", APP + "/rpc", {}, b"again", 20)
            self.assertEqual(body, ANSWER)
            self.assertEqual((self.fake.targets, len(self.fake.requests)), (pages + 1, asked + 1))
            self.assertIn(target, self.closed())

    async def test_page_closed_halfway_never_sends_the_request_again(self):
        await self.chrome.connect()
        with mock.patch.object(chrome_http, "CHUNK", 20000), self.assertRaises(chrome_http.MaybeSent):
            await self.chrome.fetch("POST", APP + "/halfway", {}, b"x", 20)
        self.assertEqual(len(self.fake.requests), 1)
        _, _, body = await self.chrome.fetch("POST", APP + "/rpc", {}, b"next", 20)
        self.assertEqual(body, ANSWER)

    async def test_page_closed_before_the_answer_is_reported_at_once(self):
        await self.chrome.connect()
        started = time.monotonic()
        with self.assertRaisesRegex(chrome_http.MaybeSent, "the page was closed"):
            await self.chrome.fetch("POST", APP + "/closed", {}, b"x", 20)
        with self.assertRaisesRegex(chrome_http.MaybeSent, "was closed"):  # and while the browser follows a redirect
            await self.chrome.fetch("GET", APP + "/moved/shut", {}, b"", 20)
        self.assertLess(time.monotonic() - started, 2)
        _, _, body = await self.chrome.fetch("POST", APP + "/rpc", {}, b"next", 20)
        self.assertEqual(body, ANSWER)

    async def test_closing_one_page_leaves_the_others_waiting(self):
        first, second = (asyncio.get_running_loop().create_future() for _ in range(2))
        self.chrome._waiting = {1: ("S1", first), 2: ("S2", second)}
        self.chrome._captures = {"S1": asyncio.Queue(), "S2": asyncio.Queue()}
        self.chrome._gone("closed", "S1")
        self.assertIsInstance(first.exception(), chrome_http.ChromeError)
        self.assertFalse(second.done())
        self.assertEqual([q.qsize() for q in self.chrome._captures.values()], [1, 0])

    async def test_answer_nobody_waits_for_does_not_end_the_socket(self):
        await self.chrome.connect()
        self.fake.stray = True
        _, _, body = await self.chrome.fetch("GET", APP + "/after-stray", {}, b"", 20)
        self.assertEqual(body, ANSWER)
        self.assertFalse(self.chrome.dead())

    async def test_failed_requests_are_errors_and_never_repeated_by_navigation(self):
        await self.chrome.connect()
        await self.chrome.page(APP)
        pages = self.fake.targets
        for method, path in (("POST", "/moved"), ("GET", "/stalled"), ("GET", "/unreachable")):
            with self.assertRaises(chrome_http.FetchFailed, msg=path):
                await self.chrome.fetch(method, APP + path, {}, b"", 20)
        self.assertEqual(self.fake.targets, pages)

    async def test_death_of_chrome_is_reported_at_once(self):
        await self.chrome.connect()
        started = time.monotonic()
        with self.assertRaises(chrome_http.ChromeError):
            await self.chrome.fetch("GET", APP + "/moved/dies", {}, b"", 8)
        self.assertLess(time.monotonic() - started, 4)
        self.assertTrue(self.chrome.dead())


class SignedIn(WithFakeChrome):
    async def test_told_by_the_app_token_not_by_the_status(self):
        for path, want in (("/home", True), ("/signedout", False), ("/trynow", False)):
            self.assertIs(await chrome_http.signed_in(self.base, APP + path), want, path)

    async def test_foreign_app_address_is_refused(self):
        with self.assertRaises(chrome_http.ChromeError):
            await chrome_http.signed_in(self.base, "https://evil.example")
        self.assertEqual(self.fake.sockets, 0)

    async def test_check_command(self):
        async def check(url, path):
            env = {"NOTEBOOKLM_CHROME_URL": url, "NOTEBOOKLM_BASE_URL": APP + path}
            with mock.patch.dict(os.environ, env), mock.patch.object(sys, "argv", ["x", "check"]):
                return await asyncio.to_thread(cli.main)
        self.assertEqual(await check(self.base, "/home"), 0)
        self.assertEqual(await check(self.base, "/signedout"), 1)
        self.assertEqual(await check("http://127.0.0.1:9", "/home"), 2)
        self.assertEqual(await check("http://10.0.0.5:9222", "/home"), 2)


class Proxy(WithFakeChrome):
    async def test_a_proxy_of_the_environment_never_sees_the_debugging_port(self):
        with mock.patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:9", "no_proxy": "", "NO_PROXY": ""}):
            self.assertIs(await chrome_http.signed_in(self.base, APP + "/home"), True)


class Loopback(unittest.IsolatedAsyncioTestCase):
    async def test_devtools_port_of_another_machine_is_refused(self):
        for url in ("http://10.0.0.5:9222", "http://chrome.example:9222", "https://127.0.0.1:9222",
                    "http://127.0.0.1.evil.example:9222", "http://127.0.0.1@evil.example:9222"):
            with self.assertRaises(chrome_http.NoChrome, msg=url):
                chrome_http.Chrome(url)
        with mock.patch.object(chrome_http, "_get_json", return_value={"webSocketDebuggerUrl": "ws://evil.example/x"}), \
                mock.patch.object(asyncio, "open_connection", side_effect=OSError) as opened:
            with self.assertRaisesRegex(chrome_http.NoChrome, "another machine"):
                await chrome_http.Chrome("http://127.0.0.1:9222").connect()
        opened.assert_not_called()

    def test_only_google_over_https(self):
        for url in ("https://notebook.google.com/x", "https://lh3.googleusercontent.com/a", "https://notebook.google/"):
            self.assertTrue(chrome_http.google(url), url)
        for url in ("http://notebook.google.com/x", "https://google.com.evil.example/", "https://evilgoogle.com/",
                    "https://notebook.google.com@evil.example/", "https://google.evil/", "file:///etc/passwd"):
            self.assertFalse(chrome_http.google(url), url)


class HttpxLayer(WithFakeChrome):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        for cls in (httpx.AsyncClient, httpx.Client):
            plain = cls.__init__
            self.addCleanup(setattr, cls, "__init__", plain)
        chrome_http.install(self.base)

    async def test_one_socket_and_no_library_cookie(self):
        async with httpx.AsyncClient() as client:
            got, other = await asyncio.gather(
                client.post(APP + "/rpc", content=b"abc", headers={"cookie": "SID=secret", "user-agent": "lib",
                                                                   "x-keep": "1"}),
                client.get(APP + "/other"))
            self.assertEqual(self.fake.sockets, 1)
            self.assertEqual((got.status_code, got.content, other.content), (200, ANSWER, ANSWER))
            self.assertIn("überblick.m4a", got.headers["content-disposition"])
            sent = [r for r in self.fake.requests if r["q"]["url"].endswith("/rpc")][0]
            self.assertFalse({"cookie", "user-agent"} & set(sent["q"]["headers"]))
            self.assertEqual((sent["q"]["headers"].get("x-keep"), sent["body"]), ("1", b"abc"))
            other_q = [r for r in self.fake.requests if r["q"]["url"].endswith("/other")][0]["q"]
            self.assertTrue(sent["q"]["ms"] >= chrome_http.RPC_HEAD * 1000 > other_q["ms"])
            await client.get(APP + "/moved")
            self.assertFalse(list(client.cookies.jar))

    async def test_reconnects_after_chrome_restarts(self):
        async with httpx.AsyncClient() as client:
            await client.get(APP + "/one")
            self.fake.hang_up()
            await asyncio.sleep(0.2)
            self.assertEqual((await client.get(APP + "/two")).status_code, 200)
            self.assertEqual(self.fake.sockets, 2)

    async def test_sent_request_is_never_reported_as_not_sent(self):
        async with httpx.AsyncClient() as client:
            for path, kind in (("/stalled", httpx.ReadTimeout), ("/moved", httpx.ReadError), ("/dies", httpx.ReadError)):
                with self.assertRaises(kind):
                    await client.post(APP + path, content=b"x")

    async def test_foreign_and_direct_requests_are_refused(self):
        async with httpx.AsyncClient() as client:
            for url in ("https://evil.example/collect", "http://app.example/plain"):
                with self.assertRaisesRegex(httpx.ConnectError, "not Google"):
                    await client.get(url)
        self.assertEqual(self.fake.requests, [])
        with self.assertRaisesRegex(httpx.ConnectError, "direct HTTP is off"):
            httpx.Client().get("http://127.0.0.1:9/")

    async def test_lets_the_browser_go_when_idle(self):
        with mock.patch.dict(os.environ, {"NOTEBOOKLM_CHROME_IDLE": "0.3"}):
            chrome_http.install(self.base)
        async with httpx.AsyncClient() as client:
            await client.get(APP + "/one")
            self.assertIsNotNone(client._transport.chrome)
            await asyncio.sleep(0.8)
            self.assertIsNone(client._transport.chrome)
            self.assertEqual((await client.get(APP + "/two")).status_code, 200)
            self.assertEqual(self.fake.sockets, 2)


if __name__ == "__main__":
    unittest.main()
