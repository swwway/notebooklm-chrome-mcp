"""The transport against a real headless Chrome with an empty profile. Every host name leads to one local site, so
nothing leaves this machine; Chrome's own requests (DNS over HTTPS) land there too. Skipped without Chrome or openssl;
CHROME_BIN names another browser."""
import asyncio
import http.server
import json
import os
import shutil
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from notebooklm_chrome_mcp import chrome_http

CHROME = os.environ.get("CHROME_BIN") or next(filter(None, map(shutil.which, (
    "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"))), None)
APP = "https://notebook.google.com"
FILE = bytes(i % 253 for i in range(5_000_000))
REDIRECTS = {"/moved": "/next", "/next": "https://lh3.googleusercontent.com/file", "/astray": "https://evil.example/collect",
             "/signedout": "https://accounts.google.com/signin"}


class Site(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    asked = []

    def answer(self):
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        self.asked.append((self.command, self.headers["host"], self.path, "SID=real-secret" in (self.headers["cookie"] or "")))
        if self.path == "/slow":
            time.sleep(1)
        to = REDIRECTS.get(self.path)
        self.send_response(302 if to else 200)
        if to:
            self.send_header("location", to)
        self.send_header("content-type", "text/html" if self.path == "/signin" else "application/octet-stream")
        self.send_header("set-cookie", "SID=real-secret; Path=/; Secure; HttpOnly")
        data = b"" if to else body or FILE
        self.send_header("content-length", str(len(data)))
        try:
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            pass  # the browser had seen enough

    do_GET = do_POST = answer

    def log_message(self, *args):
        pass


@unittest.skipUnless(CHROME and shutil.which("openssl"), "needs Chrome and openssl")
class RealChrome(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.addClassCleanup(folder.cleanup)
        cert, key = Path(folder.name, "cert.pem"), Path(folder.name, "key.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=localhost",
                        "-keyout", key, "-out", cert], check=True, capture_output=True)
        site = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        site.socket = tls.wrap_socket(site.socket, server_side=True)
        site.daemon_threads, site.handle_error = True, lambda *_: None  # the browser drops connections as it likes
        threading.Thread(target=site.serve_forever, daemon=True).start()
        cls.addClassCleanup(site.server_close)
        cls.addClassCleanup(site.shutdown)
        profile = Path(folder.name, "profile")
        chrome = subprocess.Popen(
            [CHROME, "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={profile}", "--no-first-run",
             "--disable-background-networking", "--ignore-certificate-errors", f"--host-resolver-rules=MAP * 127.0.0.1:{site.server_address[1]}",
             *(["--no-sandbox"] if os.geteuid() == 0 else []), "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.addClassCleanup(chrome.wait, 20)
        cls.addClassCleanup(chrome.terminate)
        port = profile / "DevToolsActivePort"
        for _ in range(300):
            if port.exists() and port.read_text().strip():
                break
            time.sleep(0.1)
        cls.base = f"http://127.0.0.1:{port.read_text().split()[0]}"

    async def asyncSetUp(self):
        Site.asked.clear()
        self.chrome = chrome_http.Chrome(self.base)
        await self.chrome.connect()
        self.addAsyncCleanup(self.chrome.close)

    async def test_bodies_both_ways_and_no_cookie_on_the_way(self):
        parsed, plain = [], json.loads

        def loads(data):
            parsed.append(data if isinstance(data, bytes) else data.encode())
            return plain(data)
        with mock.patch.object(json, "loads", loads):
            for _ in range(2):  # the second request carries the cookie the first one was given
                status, headers, body = await self.chrome.fetch("POST", APP + "/echo", {"x-a": "1"}, FILE, 30)
                self.assertEqual((status, body == FILE), (200, True))
        self.assertEqual([a[3] for a in Site.asked if a[2] == "/echo"][1:], [True])
        self.assertNotIn("set-cookie", {k for k, _ in headers})
        self.assertFalse([p[:80] for p in parsed if b"real-secret" in p])

    async def test_page_closed_halfway_never_sends_the_request_again(self):
        plain = self.chrome.evaluate

        async def closing(session, expression, timeout=None):
            if expression.startswith("__nlm.pull"):
                await self.chrome.call("Target.closeTarget", {"targetId": self.chrome._pages[APP][1]})
                await asyncio.sleep(0.2)
            return await plain(session, expression, timeout)
        with mock.patch.object(self.chrome, "evaluate", closing), self.assertRaises(chrome_http.MaybeSent):
            await self.chrome.fetch("POST", APP + "/echo", {}, FILE, 30)
        self.assertEqual([a[2] for a in Site.asked].count("/echo"), 1)

    async def test_page_closed_before_the_answer_sends_the_request_once(self):
        other = chrome_http.Chrome(self.base)
        await other.connect()
        self.addAsyncCleanup(other.close)

        async def cut_off(host):
            sending = asyncio.ensure_future(self.chrome.fetch("POST", f"https://{host}/slow", {}, b"x", 30))
            while host not in [a[1] for a in Site.asked]:
                await asyncio.sleep(0.01)
            await other.call("Target.closeTarget", {"targetId": self.chrome._pages[f"https://{host}"][1]})
            with self.assertRaisesRegex(chrome_http.MaybeSent, "the page was closed"):
                await sending
        hosts = [f"n{n}.google.com" for n in range(8)]
        await asyncio.wait_for(asyncio.gather(*map(cut_off, hosts)), 25)
        await asyncio.sleep(1)
        self.assertEqual(sorted(a[1] for a in Site.asked if a[2] == "/slow"), hosts)

    async def test_redirects_between_google_sites(self):
        status, headers, body = await self.chrome.fetch("GET", APP + "/moved", {}, b"", 30)
        self.assertEqual((status, body == FILE), (200, True))
        self.assertNotIn("set-cookie", {k.lower() for k, _ in headers})
        self.assertIn(("lh3.googleusercontent.com", "/file"), [a[1:3] for a in Site.asked])
        got = await self.chrome.fetch("GET", APP + "/signedout", {}, b"", 30)
        self.assertEqual(got, (302, [("location", b"https://accounts.google.com/signin")], b""))

    async def test_redirect_off_google_never_leaves_the_browser(self):
        with self.assertRaisesRegex(chrome_http.FetchFailed, "leads to evil.example, which is not Google over https"):
            await self.chrome.fetch("GET", APP + "/astray", {}, b"", 30)
        with self.assertRaisesRegex(chrome_http.FetchFailed, "answered with a redirect"):
            await self.chrome.fetch("POST", APP + "/astray", {}, b"x", 30)
        await asyncio.sleep(0.5)
        self.assertEqual({a[0] for a in Site.asked if a[2] == "/astray"}, {"GET", "POST"})
        self.assertNotIn("evil.example", {a[1] for a in Site.asked})


if __name__ == "__main__":
    unittest.main()
