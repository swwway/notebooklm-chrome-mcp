"""HTTP for notebooklm-py through a Chrome that is already signed in to Google.

Every request the library makes is carried out by fetch() inside a hidden blank page of that Chrome, on the
request's own origin, with the browser's own session. This client asks the browser for no cookie and writes none
down, so no copy of the login ends up on disk.

The page loads nothing of the NotebookLM interface. In a current Chrome it is hidden (not in the tab strip) and lives
as long as this process's DevTools socket; an older Chrome gets a background tab, closed when the run ends. Only the
standard library plus httpx.
"""
import asyncio
import base64
import http.client
import json
import os
import sys
import urllib.request
from urllib.parse import urlsplit

BLANK = "/__nlm_blank"
# Headers a page may not set, or that only make sense for the library's own socket.
DROPPED = {"cookie", "host", "origin", "referer", "user-agent", "content-length", "accept-encoding",
           "connection", "transfer-encoding", "keep-alive", "upgrade", "te", "trailer", "expect"}
# Not passed on to the library. The browser has already decoded the body: the first three would make httpx
# decode it a second time. Cookies stay in the browser: a Set-Cookie handed to httpx lands in its cookie jar,
# and the library writes that jar into its storage file.
STRIPPED = {"content-encoding", "content-length", "transfer-encoding", "set-cookie", "set-cookie2"}
# A body larger than this travels in pieces, both ways: no DevTools message and no JavaScript string grows
# with the file (a 200 MB source in one message would cost the browser about a gigabyte).
CHUNK = 3 << 20
CALL_TIMEOUT = 30.0  # seconds Chrome has to answer one command
SEND_RATE = 65536    # bytes a second: the slowest upload that is still given time to finish
REPEAT = 5.0         # seconds Chrome has to send a navigation it dropped once more
# Google answers some calls only when the work is done: adding a web page as a source waits for Google to fetch that
# page, which can take longer than the library's 30 s. A call cut off there is reported as failed although the source
# was added. A call is given this long to start its answer.
RPC_HEAD = 120.0
# A chat answer is streamed as snapshots: every frame carries the whole answer so far, its sources included. A long
# answer over thirty sources can reach 500 MiB, and the library gives up at 256 MiB. The library reads the last
# snapshot, so past THIN_AFTER a snapshot gives way to the next one. A shorter stream is handed on byte for byte.
CHAT_PATH = "GenerateFreeFormStreamed"
THIN_AFTER = 8 << 20

# What the blank page keeps for this client: pieces of a request body on their way out, the reader of an
# answer on its way in. `pull` hands over the next piece of an answer and drops the request when no byte
# comes for `ms`.
PAGE_JS = r"""globalThis.__nlm = {
  kept: {},
  dec: (s) => Uint8Array.fromBase64 ? Uint8Array.fromBase64(s) : Uint8Array.from(atob(s), (c) => c.charCodeAt(0)),
  enc: (b) => {
    if (b.toBase64) return b.toBase64();
    let s = ""; for (let i = 0; i < b.length; i += 32768) s += String.fromCharCode.apply(null, b.subarray(i, i + 32768));
    return btoa(s);
  },
  pull: async (name, max, ms) => {
    const nlm = globalThis.__nlm, k = nlm.kept[name], got = []; let size = 0, done = false, timer;
    try {
      while (size < max) {
        clearTimeout(timer); timer = setTimeout(() => k.ctl.abort(), ms);
        const { done: end, value } = await k.reader.read();
        if (end) { done = true; break; }
        got.push(value); size += value.length;
      }
    } catch (e) {
      delete nlm.kept[name];
      return { error: String((e && e.message) || e), aborted: !!(e && e.name === "AbortError") };
    } finally { clearTimeout(timer); }
    if (done) delete nlm.kept[name];
    const bytes = new Uint8Array(size); let at = 0;
    for (const part of got) { bytes.set(part, at); at += part.length; }
    return { data: nlm.enc(bytes), done };
  },
  drop: (name) => { const k = globalThis.__nlm.kept[name]; if (k && k.ctl) k.ctl.abort(); delete globalThis.__nlm.kept[name]; return 0; },
}; 0"""

# One request. Answers with the status, the headers and the first piece of the body; the rest is pulled.
FETCH_JS = r"""async (q) => {
  const nlm = globalThis.__nlm;
  const ctl = new AbortController(), timer = setTimeout(() => ctl.abort(), q.ms);
  try {
    if (new URL(q.url).origin !== location.origin) return { error: "the address is not on this page's origin" };
    const init = { method: q.method, headers: q.headers, credentials: "include", cache: "no-store",
                   redirect: "manual", signal: ctl.signal };
    if (q.parts) init.body = new Blob(nlm.kept[q.parts]);
    else if (q.body !== null) init.body = nlm.dec(q.body);
    const r = await fetch(q.url, init);
    clearTimeout(timer);
    if (r.type === "opaqueredirect") return { redirected: true };
    const head = { status: r.status, headers: [...r.headers.entries()] };
    if (!r.body) return { ...head, data: "", done: true };
    nlm.kept[q.take] = { reader: r.body.getReader(), ctl };
    return { ...head, ...(await nlm.pull(q.take, q.chunk, q.read_ms)) };
  } catch (e) { return { error: String((e && e.message) || e), aborted: !!(e && e.name === "AbortError") }; }
  finally { clearTimeout(timer); delete nlm.kept[q.parts]; }
}"""


class ChromeError(Exception):
    """Chrome is not there, not answering, or refused the command."""


class NoChrome(ChromeError):
    """No Chrome with a debugging port at that address."""


class ChromeRefused(ChromeError):
    """Chrome answered the command with an error."""


class PageGone(ChromeRefused):
    """The page the command was meant for no longer exists: the command did not run."""


class FetchFailed(ChromeError):
    """The browser made the request and it failed: the page is fine, the network or the site is not."""

    def __init__(self, message, timed_out=False):
        super().__init__(message)
        self.timed_out = timed_out


class MaybeSent(ChromeError):
    """Chrome broke off while the request was on its way: Google may have done it."""


def loopback(url):
    """A DevTools port gives full control of the browser, so it is only ever used on this machine."""
    parts = urlsplit(url)
    return parts.scheme in ("http", "ws") and parts.hostname in ("127.0.0.1", "localhost", "::1")


def _get_json(url, timeout=10):
    # Past any http_proxy of the environment: Chrome is on this machine.
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=timeout) as r:
        return json.load(r)


class Snapshots:
    """The body of a streamed chat answer, collected while it is pulled. A frame is a length on one line and JSON on
    the next; a snapshot is a frame whose JSON opens with [["wrb.fr". Past `limit` bytes kept, a snapshot is dropped
    as soon as a later one is at least as large; a smaller one (a closing word, a correction) drops nothing."""

    def __init__(self, limit=None):
        self.limit = THIN_AFTER if limit is None else limit
        self.kept, self.size, self.rest, self.length, self.last, self.dropped = [], 0, b"", None, None, 0

    def feed(self, data):
        lines = (self.rest + data).split(b"\n")
        self.rest = lines.pop()
        for line in lines:
            if self.length is None and line.strip().isdigit():
                self.length = line  # the frame it announces is the next line
            elif self.length is None:
                self._keep(line + b"\n", False)
            else:
                frame, self.length = self.length + b"\n" + line + b"\n", None
                self._keep(frame, line.lstrip().startswith(b'[["wrb.fr"'))

    def _keep(self, piece, snapshot):
        if snapshot and self.last is not None and self.size > self.limit and len(piece) >= len(self.kept[self.last]):
            self.size -= len(self.kept[self.last])
            self.kept[self.last] = b""
            self.dropped += 1
        self.kept.append(piece)
        self.size += len(piece)
        if snapshot:
            self.last = len(self.kept) - 1

    def body(self):
        return b"".join(self.kept) + (self.length + b"\n" if self.length is not None else b"") + self.rest


class Chrome:
    """The browser's DevTools socket and the hidden pages this process keeps on it, one per origin."""

    def __init__(self, base):
        if not loopback(base):
            raise NoChrome(f"{base} is not a loopback http address: the DevTools port is only used on this machine")
        self.base = base.rstrip("/")
        self._reader = self._writer = self._pump_task = None
        self._waiting, self._seq, self._bodies, self._pages, self._captures = {}, 0, 0, {}, {}
        self._send_lock, self._page_lock, self._later = asyncio.Lock(), asyncio.Lock(), set()

    async def connect(self):
        try:
            socket_url = (await asyncio.to_thread(_get_json, self.base + "/json/version"))["webSocketDebuggerUrl"]
            if not loopback(socket_url):
                raise ValueError("Chrome names a DevTools socket on another machine")
            ws = urlsplit(socket_url)
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(ws.hostname, ws.port or 80), 10)
            key = base64.b64encode(os.urandom(16)).decode()
            self._writer.write((f"GET {ws.path} HTTP/1.1\r\nHost: {ws.netloc}\r\n"
                                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                                f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
            head = await asyncio.wait_for(self._reader.readuntil(b"\r\n\r\n"), 40)
        except (OSError, ValueError, KeyError, http.client.HTTPException, asyncio.TimeoutError,
                asyncio.IncompleteReadError) as e:
            raise NoChrome(f"no Chrome with a debugging port at {self.base}: {e or type(e).__name__}") from None
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise NoChrome(f"Chrome at {self.base} refused the DevTools socket: {head[:60]!r}")
        self._pump_task = asyncio.ensure_future(self._pump())
        await self._sweep()

    async def _sweep(self):
        """Close the pages a killed client left behind. Chrome drops a dead client's hidden pages except the
        first one it made (seen on Chrome 156): a command cut off by Esc or a timeout would leave
        one page in the browser for good, out of sight of the tab strip. Ours by the address; orphaned by
        having no client attached — a live client stays attached to its page for as long as it lives."""
        try:
            try:
                infos = (await self.call("Target.getTargets", {"filter": [{}]})).get("targetInfos", [])
            except ChromeRefused:  # a Chrome that does not know the filter
                infos = (await self.call("Target.getTargets")).get("targetInfos", [])
            for t in infos:
                if t.get("type") == "page" and not t.get("attached") and str(t.get("url", "")).endswith(BLANK):
                    await self._quiet("Target.closeTarget", {"targetId": t["targetId"]}, None)
        except ChromeError:
            pass  # tidying up must never fail a request

    def dead(self):
        """True when the socket is gone: Chrome was restarted or closed."""
        return self._pump_task is None or self._pump_task.done()

    async def _send(self, opcode, data):
        n, mask = len(data), os.urandom(4)
        head = bytes([0x80 | opcode]) + (bytes([0x80 | n]) if n < 126 else
                                         bytes([0x80 | 126]) + n.to_bytes(2, "big") if n < 65536 else
                                         bytes([0x80 | 127]) + n.to_bytes(8, "big"))
        pad = (mask * (n // 4 + 1))[:n]  # the mask over the whole payload, XOR-ed as two big integers
        masked = (int.from_bytes(data, "big") ^ int.from_bytes(pad, "big")).to_bytes(n, "big") if n else b""
        async with self._send_lock:
            self._writer.write(head + mask + masked)
            await self._writer.drain()

    async def _message(self):
        """One whole message: (opcode, payload), fragments joined. Pings are answered here, a close ends it."""
        opcode, payload = None, b""
        while True:
            b0, b1 = await self._reader.readexactly(2)
            n = b1 & 0x7F
            if n == 126:
                n = int.from_bytes(await self._reader.readexactly(2), "big")
            elif n == 127:
                n = int.from_bytes(await self._reader.readexactly(8), "big")
            mask = await self._reader.readexactly(4) if b1 & 0x80 else None
            data = await self._reader.readexactly(n)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            op = b0 & 0x0F
            if op == 0x8:
                return op, data
            if op == 0x9:  # a ping may sit between the fragments of a message: the fragments are kept
                await self._send(0xA, data)
                continue
            if op == 0xA:
                continue
            opcode = op or opcode
            payload += data
            if b0 & 0x80:
                return opcode, payload

    async def _pump(self):
        try:
            while True:
                op, data = await self._message()
                if op == 0x8:
                    break
                if op != 0x1 or data.startswith(b'{"method":"Network.'):
                    continue  # Network events carry cookies: dropped before they are parsed
                try:
                    msg = json.loads(data)
                except ValueError:
                    continue
                if "id" in msg:
                    _, fut = self._waiting.pop(msg["id"], (None, None))
                    if fut and not fut.done():
                        fut.set_result(msg)
                elif msg.get("method") == "Target.detachedFromTarget":
                    self._gone("the page was closed", msg["params"].get("sessionId"))
                elif msg.get("method") == "Fetch.requestPaused" and msg.get("sessionId") in self._captures:
                    self._captures[msg["sessionId"]].put_nowait(msg["params"])
                elif msg.get("method") == "Fetch.requestPaused":
                    # The blank page itself: answered here, nothing of the real site is loaded.
                    self._soon(self._quiet("Fetch.fulfillRequest", {
                        "requestId": msg["params"]["requestId"], "responseCode": 200,
                        "responseHeaders": [{"name": "content-type", "value": "text/html; charset=utf-8"}],
                        "body": base64.b64encode(b"<!doctype html><title>nlm</title>").decode(),
                    }, msg.get("sessionId")))
        except (asyncio.IncompleteReadError, ConnectionError, OSError, asyncio.CancelledError):
            pass
        finally:
            self._gone("Chrome closed the DevTools socket")

    def _gone(self, why, session=None):
        """Nobody is left waiting for a page that is gone, or for the whole browser."""
        for of, fut in list(self._waiting.values()):
            if session in (None, of) and not fut.done():
                fut.set_exception(ChromeError(why))
        for of, paused in self._captures.items():
            if session in (None, of):
                paused.put_nowait(None)

    def _soon(self, coro):
        """A side task (an answer to the browser, a clean-up) that nobody awaits; kept so it is not lost."""
        task = asyncio.ensure_future(coro)
        self._later.add(task)
        task.add_done_callback(self._later.discard)

    async def _quiet(self, method, params, session):
        try:
            await self.call(method, params, session, 10)
        except ChromeError:
            pass

    async def call(self, method, params=None, session=None, timeout=None):
        timeout = timeout or CALL_TIMEOUT
        if self.dead():
            raise ChromeError("Chrome closed the DevTools socket")
        self._seq += 1
        i, fut = self._seq, asyncio.get_running_loop().create_future()
        self._waiting[i] = session, fut
        msg = {"id": i, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        try:
            await self._send(0x1, json.dumps(msg).encode())
            got = await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            raise ChromeError(f"{method}: Chrome did not answer in {timeout:.0f} s") from None
        except (ConnectionError, OSError) as e:
            raise ChromeError(f"{method}: {e}") from None
        finally:
            self._waiting.pop(i, None)
        if "error" in got:
            text = str(got["error"].get("message"))
            gone = "Session with given id not found" in text or "No target with given id" in text
            raise (PageGone if gone else ChromeRefused)(f"{method}: {text}")
        return got.get("result", {})

    async def evaluate(self, session, expression, timeout=None):
        got = await self.call("Runtime.evaluate", {"expression": expression, "returnByValue": True,
                                                   "awaitPromise": True}, session, timeout)
        if "exceptionDetails" in got:
            raise ChromeError("the page threw: " + str(got["exceptionDetails"].get("text")))
        return got.get("result", {}).get("value")

    async def _hidden(self):
        """A new page of this process: (DevTools session, target)."""
        try:  # hidden: not in the tab strip, closed by Chrome when this socket goes
            target = (await self.call("Target.createTarget", {"url": "about:blank", "hidden": True}))["targetId"]
        except ChromeRefused:  # an older Chrome: a background tab, closed in close()
            target = (await self.call("Target.createTarget", {"url": "about:blank", "background": True}))["targetId"]
        return (await self.call("Target.attachToTarget", {"targetId": target, "flatten": True}))["sessionId"], target

    async def page(self, origin):
        """The DevTools session and target of this process's blank page on `origin` (made on first use)."""
        async with self._page_lock:
            if origin in self._pages:
                return self._pages[origin]
            session, target = await self._hidden()
            try:
                await self.call("Page.enable", None, session)
                # A site's service worker must not answer in the site's place. Chrome ignores the bypass unless
                # the Network domain is on (checked against a local service worker); nothing of
                # this page's traffic is buffered for it, and its events are read off the socket and dropped.
                await self.call("Network.enable", {"maxTotalBufferSize": 0, "maxResourceBufferSize": 0}, session)
                await self.call("Network.setBypassServiceWorker", {"bypass": True}, session)
                await self.call("Fetch.enable", {"patterns": [{"urlPattern": origin + BLANK + "*",
                                                               "requestStage": "Request"}]}, session)
                await self.call("Page.navigate", {"url": origin + BLANK}, session)
                for _ in range(100):
                    if await self.evaluate(session, "location.origin + ' ' + document.readyState") == origin + " complete":
                        break
                    await asyncio.sleep(0.1)
                else:
                    raise ChromeError(f"the blank page on {origin} did not load in 10 s")
                await self.call("Fetch.disable", None, session)
                await self.evaluate(session, PAGE_JS)
            except ChromeError:
                await self._quiet("Target.closeTarget", {"targetId": target}, None)
                raise
            self._pages[origin] = (session, target)
            return self._pages[origin]

    async def fetch(self, method, url, headers, body, timeout):
        """One request made by the browser. Returns (status, [(name, value as bytes)], body as bytes)."""
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        for last in (False, True):
            session, target = await self.page(origin)
            try:
                return await self._fetch(session, method, url, headers, body, timeout)
            except FetchFailed:
                raise
            except ChromeError as e:
                # The page was closed, crashed or froze: the next request gets a new one. A command Chrome
                # never ran, because the page was already gone, is safe to repeat; anything else is not.
                if self._pages.get(origin) == (session, target):
                    del self._pages[origin]
                    await self._quiet("Target.closeTarget", {"targetId": target}, None)
                if not isinstance(e, PageGone):
                    raise MaybeSent(str(e)) from e
                if last or self.dead():
                    raise

    async def _fetch(self, session, method, url, headers, body, timeout):
        parts = urlsplit(url)
        where = f"{parts.scheme}://{parts.netloc}{parts.path}"
        self._bodies += 1
        up, down = f"up{self._bodies}", f"down{self._bodies}"
        # Until the answer starts: the read timeout (a call: RPC_HEAD at least) plus the time to send the body at
        # SEND_RATE or faster.
        wait = (max(timeout, RPC_HEAD) if method == "POST" else timeout) + len(body or b"") / SEND_RATE
        q = {"method": method, "url": url, "headers": headers, "ms": int(wait * 1000), "read_ms": int(timeout * 1000),
             "chunk": CHUNK, "take": down, "parts": None, "body": None}
        sent = False
        try:
            if body and len(body) > CHUNK:
                await self.evaluate(session, f"__nlm.kept.{up} = []; 0")
                for i in range(0, len(body), CHUNK):
                    piece = base64.b64encode(body[i:i + CHUNK]).decode()
                    await self.evaluate(session, f"__nlm.kept.{up}.push(__nlm.dec('{piece}')); 0")
                q["parts"] = up
            elif body:
                q["body"] = base64.b64encode(body).decode()
            got = await self.evaluate(session, f"({FETCH_JS})({json.dumps(q)})", wait + timeout + 15)
            sent = True
            if got.get("redirected"):
                # A page may not see where a redirect leads (media files, the sign-in page). The browser itself may:
                # the same address as its own navigation, every hop checked.
                if method != "GET":
                    raise FetchFailed(f"{where} answered with a redirect: signed out, or the address has moved")
                return await self._navigate(url, timeout)
            status, seen, pieces = got.get("status"), got.get("headers"), []
            thin = Snapshots() if CHAT_PATH in parts.path else None  # a chat answer: never held whole
            while True:
                if got.get("error"):
                    if got.get("aborted"):
                        raise FetchFailed(f"no answer from {where} in {wait if status is None else timeout:.0f} s",
                                          timed_out=True)
                    raise FetchFailed(f"the browser could not fetch {where}: {got['error']}")
                piece = base64.b64decode(got["data"])
                thin.feed(piece) if thin else pieces.append(piece)
                if got["done"]:
                    break
                got = await self.evaluate(session, f'__nlm.pull("{down}", {CHUNK}, {q["read_ms"]})', timeout + 15)
        except FetchFailed:
            raise
        except BaseException as e:  # broken off or cancelled: the page must not keep the bodies of this request
            self._soon(self._quiet("Runtime.evaluate", {
                "expression": f'__nlm.drop("{down}"); delete __nlm.kept.{up}; 0'}, session))
            if sent and isinstance(e, PageGone):  # only the rest of the answer was lost, not the request
                raise MaybeSent(str(e)) from e
            raise
        # A page sees header values one character per byte: Latin-1 gives the bytes back as the site sent them.
        return (status, [(k, v.encode("latin-1", "replace")) for k, v in seen if k.lower() not in STRIPPED],
                thin.body() if thin else b"".join(pieces))

    async def _navigate(self, url, timeout):
        """GET as the browser's own navigation: redirects between Google's sites followed with the browser's cookies
        (the way Google renews an app's session), the final answer taken as bytes before any page gets it. Every
        request is held until its address, as Chrome itself reads it, has passed google()."""
        parts = urlsplit(url)
        where = f"{parts.scheme}://{parts.netloc}{parts.path}"
        session, target = await self._hidden()
        paused = self._captures[session] = asyncio.Queue()
        try:
            await self.call("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": stage}
                                                          for stage in ("Request", "Response")]}, session)
            self._soon(self._quiet("Page.navigate", {"url": url}, session))
            dropped = False
            while True:
                try:
                    hop = await asyncio.wait_for(paused.get(), min(timeout, REPEAT) if dropped else timeout)
                except asyncio.TimeoutError:
                    if dropped:
                        raise FetchFailed(f"the browser could not load {where}: Aborted") from None
                    raise FetchFailed(f"the browser did not get an answer from {where} in {timeout:.0f} s",
                                      timed_out=True) from None
                if hop is None:
                    raise ChromeError("the page or the browser was closed")
                status, landed = hop.get("responseStatusCode"), hop["request"]["url"]
                if not google(landed):
                    await self._quiet("Fetch.failRequest", {"requestId": hop["requestId"], "errorReason": "Aborted"}, session)
                    raise FetchFailed(f"{where} leads to {urlsplit(landed).hostname}, which is not Google over https")
                # Chrome may drop a navigation's request and send it again by itself: seen with every audio and video
                # of NotebookLM (lh3.googleusercontent.com, Chrome 156). Only a drop with no repeat is a failure.
                dropped = hop.get("responseErrorReason") == "Aborted"
                if dropped:
                    continue
                if hop.get("responseErrorReason"):
                    raise FetchFailed(f"the browser could not load {where}: {hop['responseErrorReason']}")
                if not status or status in (301, 302, 303, 307, 308):  # a request about to leave, or a redirect
                    await self.call("Fetch.continueRequest", {"requestId": hop["requestId"]}, session)
                    continue
                seen = [(h["name"], h["value"]) for h in hop.get("responseHeaders") or []]
                page = any(k.lower() == "content-type" and "text/html" in v.lower() for k, v in seen)
                if page and urlsplit(landed).hostname != parts.hostname:
                    # A page of another site instead of the answer — Google's sign-in page, as a rule. Said as
                    # the redirect it was: the library follows it, sees where it landed and reports «signed
                    # out» in its usual words.
                    await self._quiet("Fetch.failRequest", {"requestId": hop["requestId"], "errorReason": "Aborted"}, session)
                    return 302, [("location", landed.encode())], b""
                handle = (await self.call("Fetch.takeResponseBodyAsStream", {"requestId": hop["requestId"]}, session))["stream"]
                chunks = []
                try:
                    while True:
                        part = await self.call("IO.read", {"handle": handle, "size": 1 << 20}, session, timeout + 15)
                        data = part.get("data") or ""
                        chunks.append(base64.b64decode(data) if part.get("base64Encoded") else data.encode())
                        if part.get("eof"):
                            break
                finally:
                    await self._quiet("IO.close", {"handle": handle}, session)
                    await self._quiet("Fetch.failRequest", {"requestId": hop["requestId"], "errorReason": "Aborted"}, session)
                return status, [(k, v.encode()) for k, v in seen if k.lower() not in STRIPPED], b"".join(chunks)
        finally:
            self._captures.pop(session, None)
            await self._quiet("Target.closeTarget", {"targetId": target}, None)

    async def close(self):
        for _, target in list(self._pages.values()):
            await self._quiet("Target.closeTarget", {"targetId": target}, None)
        self._pages.clear()
        for task in list(self._later):
            task.cancel()
        if self._pump_task:
            self._pump_task.cancel()
        if self._writer:
            self._writer.close()


APP = "https://notebook.google.com"
# «google» is Google's own top-level domain: an account or a country without NotebookLM is sent to notebook.google.
GOOGLE = ("google.com", "google", "googleusercontent.com", "googleapis.com", "gstatic.com", "googlevideo.com", "youtube.com")


def google(url):
    """The transport carries the user's Google session: it opens pages on Google's own hosts only, over https."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower().rstrip(".")
    return parts.scheme == "https" and any(host == d or host.endswith("." + d) for d in GOOGLE)


def install(base):
    """Make every httpx client of this process speak through the Chrome at `base`; nothing goes out directly."""
    import httpx

    def trace(request, outcome, started):
        """NOTEBOOKLM_CHROME_TRACE=1: one line per request on stderr — host and path only, never a query or a body."""
        if os.environ.get("NOTEBOOKLM_CHROME_TRACE"):
            took = asyncio.get_running_loop().time() - started
            print(f"[chrome] {request.method} {request.url.host}{request.url.path[:70]} -> {outcome}, {took:.1f} s",
                  file=sys.stderr)

    idle = float(os.environ.get("NOTEBOOKLM_CHROME_IDLE") or 0)

    class ChromeTransport(httpx.AsyncBaseTransport):
        def __init__(self):
            self.chrome = self.lock = self.timer = None
            self.busy = 0

        def _rest(self):
            """NOTEBOOKLM_CHROME_IDLE=<s>: a long-lived process (the MCP server) lets the browser go after that
            much silence — the socket and the hidden pages close, the next request opens them again."""
            if self.timer is not None:
                self.timer.cancel()
            if idle > 0 and self.busy == 0 and self.chrome is not None:
                loop = asyncio.get_running_loop()
                self.timer = loop.call_later(idle, lambda: asyncio.ensure_future(self._release()))

        async def _release(self):
            async with self.lock:
                if self.busy == 0 and self.chrome is not None:
                    await self.chrome.close()
                    self.chrome = None

        async def connected(self):
            if self.lock is None:
                self.lock = asyncio.Lock()
            async with self.lock:  # two first requests at once share one socket
                if self.chrome is not None and self.chrome.dead():  # Chrome was restarted: a new socket, new pages
                    await self.chrome.close()
                    self.chrome = None
                if self.chrome is None:
                    chrome = Chrome(base)
                    await chrome.connect()
                    self.chrome = chrome
                return self.chrome

        async def handle_async_request(self, request):
            body = await request.aread()
            headers = {k: v for k, v in request.headers.items()
                       if k.lower() not in DROPPED and not k.lower().startswith(("sec-", "proxy-"))}
            limits = request.extensions.get("timeout") or {}
            timeout = max(float(limits.get("read") or 0), 30.0) if limits else 300.0
            started = asyncio.get_running_loop().time()
            if not google(str(request.url)):
                trace(request, "refused: not a Google host", started)
                raise httpx.ConnectError(f"{request.url.scheme}://{request.url.host} is not Google over https: the "
                                         "signed-in Chrome carries only NotebookLM's own requests", request=request)
            self.busy += 1
            try:
                chrome = await self.connected()
                status, got, content = await chrome.fetch(request.method, str(request.url), headers, body, timeout)
            except ChromeError as e:
                trace(request, f"failed: {e}", started)
                # The library repeats a ConnectError by itself and reports it «not sent»: only a request that
                # never left may be one. Sent and unanswered — a timeout; sent and broken off — a read error.
                if isinstance(e, FetchFailed) and e.timed_out:
                    raise httpx.ReadTimeout(str(e), request=request) from None
                if isinstance(e, (FetchFailed, MaybeSent)):
                    raise httpx.ReadError(str(e), request=request) from None
                raise httpx.ConnectError(str(e), request=request) from None
            finally:
                self.busy -= 1
                self._rest()
            trace(request, f"{status} {len(body)}>{len(content)} bytes", started)
            return httpx.Response(status, headers=[(k.encode("ascii", "ignore"), v) for k, v in got],
                                  content=content, request=request)

        async def aclose(self):
            if self.timer is not None:
                self.timer.cancel()
            if self.chrome is not None:
                await self.chrome.close()
                self.chrome = None

    class NoDirect(httpx.BaseTransport):
        def handle_request(self, request):
            raise httpx.ConnectError("direct HTTP is off: this run goes through the signed-in Chrome", request=request)

    def patch(cls, make):
        # The class's own __init__, kept once: a second install() replaces the first instead of wrapping it
        # (wrapped, the first transport would win).
        plain = cls.__dict__.get("_nlm_plain_init") or cls.__init__
        cls._nlm_plain_init = plain

        def init(self, *args, **kwargs):
            for key in ("proxy", "proxies", "mounts", "http2", "verify", "cert", "limits"):
                kwargs.pop(key, None)
            kwargs["trust_env"], kwargs["transport"] = False, make()
            plain(self, *args, **kwargs)
        cls.__init__ = init

    patch(httpx.AsyncClient, ChromeTransport)
    patch(httpx.Client, NoDirect)


async def signed_in(base, app=None):
    """True when the Chrome at `base` opens NotebookLM as a signed-in user. Raises ChromeError when it cannot tell."""
    app = (app or os.environ.get("NOTEBOOKLM_BASE_URL") or APP).rstrip("/")
    if not google(app):
        raise ChromeError(f"{app} is not a Google address")
    chrome = Chrome(base)
    await chrome.connect()
    try:
        status, _, content = await chrome.fetch("GET", app + "/", {}, b"", 40)
        return status == 200 and b'"SNlM0e"' in content
    finally:
        await chrome.close()
