"""A Chrome made of one socket, and a chat answer as Google streams it."""
import asyncio
import base64
import hashlib
import json
import re
from urllib.parse import urljoin, urlsplit

ANSWER = bytes(i % 251 for i in range(70000))  # no two pieces alike: a piece lost or swapped shows
NAME = 'attachment; filename="überblick.m4a"'      # a header that is not ASCII, as file names often are not
HOME_PAGE = b'<html><script>window.WIZ_global_data = {"SNlM0e":"token"};</script></html>'  # the app, signed in


def chat_frame(payload):
    line = payload.encode()
    return b"%d\n%s\n" % (len(line), line)


def chat_snapshot(text, final=False):
    """One snapshot of a streamed answer, laid out as notebooklm-py reads it: text, turn, answer mark, final flag."""
    inner = [[text, None, ["conv-1", "turn-1", 1], None, [None, None, None, [], 1]], None, None, None, final]
    return chat_frame(json.dumps([["wrb.fr", None, json.dumps(inner)]]))


# A chat answer as Google streams it: every snapshot is the whole answer so far, bookkeeping frames in between.
CHAT_WORDS = ["word%d" % i for i in range(120)]
CHAT_SNAPS = [chat_snapshot(" ".join(CHAT_WORDS[:i + 1]), i == len(CHAT_WORDS) - 1) for i in range(len(CHAT_WORDS))]
CHAT_MARK, CHAT_END = chat_frame('[["di",12]]'), chat_frame('[["e",4,null,null,1234]]')
CHAT_STREAM = b")]}'\n\n" + b"".join(CHAT_SNAPS[:60]) + CHAT_MARK + b"".join(CHAT_SNAPS[60:]) + CHAT_END
SECRET = "real-secret"  # stands for every cookie of the browser: the client must neither parse nor pass it on
SIGN_IN = "https://accounts.google.com/v3/signin/identifier?x=1"
REDIRECTS = {"/moved": "/next", "/next": "https://media.app.example/file", "/signedout": SIGN_IN,
             "/moved/dropped": "/dropped", "/moved/lost": "/lost", "/moved/refused": "/refused",
             "/astray": "https://evil.example/collect", "/downgraded": "http://media.app.example/file"}


class FakeChrome:
    """Enough of Chrome's DevTools endpoint to carry a request: /json/version, the socket, a dozen commands, and
    the page's side of the transport — bodies kept in pieces, as PAGE_JS and FETCH_JS do in a real page."""

    def __init__(self):
        self.seen, self.server, self.port = [], None, 0
        self.kept, self.requests = {}, []       # what the page holds; the requests it was asked to make
        self.targets, self.read = 0, {}         # pages made; how far each stream of a taken answer was read
        self.sockets, self.writers = 0, []      # DevTools sockets opened; the ones still open
        self.origins = {}                       # session -> the origin its blank page is on
        self.gone, self.stray = {}, False       # sessions whose page was closed (and Chrome's words); an answer nobody awaits
        self.bodies = {}                        # answers that are not ANSWER, by the name the page keeps them under
        self.left = []                          # the targets Chrome has when a client connects
        self.paused, self.went = {}, []         # navigations held for the client; addresses the browser went to
        self.stages = {}                        # session -> where its requests are held, by its last Fetch.enable

    async def start(self):
        self.server = await asyncio.start_server(self.serve, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    def hang_up(self):
        """Chrome was restarted: every open DevTools socket is cut."""
        for writer in self.writers:
            writer.close()
        self.writers = []

    async def serve(self, reader, writer):
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        if "upgrade: websocket" not in head.lower():
            body = json.dumps({"webSocketDebuggerUrl": f"ws://127.0.0.1:{self.port}/devtools/browser/fake"}).encode()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n"
                         b"Connection: close\r\n\r\n" % len(body) + body)
            await writer.drain()
            writer.close()
            return
        self.sockets += 1
        self.writers.append(writer)
        key = [l.split(":", 1)[1].strip() for l in head.split("\r\n") if l.lower().startswith("sec-websocket-key")][0]
        accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
        writer.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                     b"Sec-WebSocket-Accept: " + accept + b"\r\n\r\n")
        try:
            while True:
                b0, b1 = await reader.readexactly(2)
                n = b1 & 0x7F
                if n == 126:
                    n = int.from_bytes(await reader.readexactly(2), "big")
                elif n == 127:
                    n = int.from_bytes(await reader.readexactly(8), "big")
                mask = await reader.readexactly(4)
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(await reader.readexactly(n)))
                if b0 & 0x0F == 0x8:
                    break
                if b0 & 0x0F != 0x1:
                    continue
                msg = json.loads(data)
                self.seen.append(msg)
                frames = self.answer(msg)
                if frames is None:  # the browser dies on this command
                    break
                for frame in frames:
                    writer.write(frame)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        writer.close()

    @staticmethod
    def frame(payload, opcode=0x1, fin=True):
        n = len(payload)
        head = bytes([(0x80 if fin else 0) | opcode]) + (bytes([n]) if n < 126 else bytes([126]) + n.to_bytes(2, "big")
                                                         if n < 65536 else bytes([127]) + n.to_bytes(8, "big"))
        return head + payload

    def event(self, sid, **params):
        return self.frame(json.dumps({"method": "Fetch.requestPaused", "sessionId": sid, "params": params}).encode())

    def answer(self, msg):
        method, params, sid = msg["method"], msg.get("params", {}), msg.get("sessionId")
        result, before = {}, []
        if sid in self.gone:  # the page was closed under the client: Chrome never runs the command
            return [self.frame(json.dumps({"id": msg["id"], "sessionId": sid,
                                           "error": {"code": -32001, "message": self.gone[sid]}}).encode())]
        if self.stray:  # the late answer to a command the client gave up on
            self.stray = False
            before.append(self.frame(json.dumps({"id": 987654321, "result": {}}).encode()))
        if method == "Target.getTargets":
            result = {"targetInfos": self.left}
        elif method == "Target.createTarget":
            self.targets += 1
            result = {"targetId": f"T{self.targets}"}
        elif method == "Target.attachToTarget":
            result = {"sessionId": "S" + params["targetId"][1:]}
        elif method == "Fetch.enable":
            self.stages[sid] = {p["requestStage"] for p in params["patterns"]}
        elif method == "Page.navigate" and params["url"].endswith("/__nlm_blank"):
            self.origins[sid] = params["url"][:-len("/__nlm_blank")]
            before.append(self.event(sid, requestId="R1"))  # the blank page asks for itself: the client must answer it
        elif method == "Page.navigate" and "/dies" in params["url"]:
            return None
        elif method == "Page.navigate" and "/shut" in params["url"]:
            return [self.frame(json.dumps({"method": "Target.detachedFromTarget", "params": {"sessionId": sid}}).encode())]
        elif method == "Page.navigate":  # a navigation the client watches: held before it leaves and at its answer
            before.append(self.hold(sid, params["url"], None))
        elif method == "Fetch.continueRequest":
            url, status = self.paused.pop(params["requestId"])
            path = urlsplit(url).path
            if status:
                before.append(self.hold(sid, urljoin(url, REDIRECTS[path]), None))
            elif path in ("/dropped", "/lost") and url not in self.went:  # Chrome drops the request, then sends it again
                self.went.append(url)
                before.append(self.event(sid, requestId="gone", request={"url": url}, responseErrorReason="Aborted"))
                if path == "/dropped":
                    before.append(self.hold(sid, url, None))
            elif path == "/refused":
                before.append(self.event(sid, requestId="gone", request={"url": url}, responseErrorReason="ConnectionRefused"))
            else:
                before.append(self.answered(sid, url))
        elif method == "Fetch.takeResponseBodyAsStream":
            result = {"stream": "stream1"}
        elif method == "IO.read":
            at = self.read.get(params["handle"], 0)
            piece = ANSWER[at:at + 20000]  # smaller than asked for, as Chrome may
            self.read[params["handle"]] = at + len(piece)
            result = {"data": base64.b64encode(piece).decode(), "base64Encoded": True, "eof": at + len(piece) >= len(ANSWER)}
        elif method == "IO.close":
            self.read.pop(params["handle"], None)
        elif method == "Runtime.evaluate" and "/closed" in params["expression"]:  # the user closes the page: no answer
            return [self.frame(json.dumps({"method": "Target.detachedFromTarget", "params": {"sessionId": sid}}).encode())]
        elif method == "Runtime.evaluate":
            if "fetch(" in params["expression"] and "/dies" in params["expression"]:
                return None
            before.append(self.frame(b'{"method":"Network.requestWillBeSentExtraInfo","params":{"headers":'
                                     b'{"Cookie":"SID=%s"}},"sessionId":"S1"}' % SECRET.encode()))
            result = {"result": {"value": self.page(sid, params["expression"])}}
        raw = json.dumps({"id": msg["id"], "result": result, **({"sessionId": sid} if sid else {})}).encode()
        half = len(raw) // 2  # every answer in two fragments with a ping between them
        return before + [self.frame(raw[:half], 0x1, fin=False), self.frame(b"hi", 0x9), self.frame(raw[half:], 0x0)]

    def answered(self, sid, url):
        self.went.append(url)
        return self.hold(sid, url, 302 if urlsplit(url).path in REDIRECTS else 200)

    def hold(self, sid, url, status):
        """The event of a request that waits for the client: about to leave (no status) or answered."""
        if status is None and "Request" not in self.stages[sid]:
            return self.answered(sid, url)
        name = f"hop{len(self.seen)}"
        self.paused[name] = (url, status)
        if status is None:
            return self.event(sid, requestId=name, request={"url": url})
        if status == 302:
            heads = {"location": REDIRECTS[urlsplit(url).path], "content-type": "text/html"}
        elif url == SIGN_IN:
            heads = {"content-type": "text/html; charset=utf-8"}
        else:  # a media file; the browser's own cookie comes with it and must stay in the browser
            heads = {"content-type": "audio/mp4", "content-encoding": "gzip", "set-cookie": f"OSID={SECRET}; Path=/",
                     "content-disposition": NAME}
        return self.event(sid, requestId=name, request={"url": url}, responseStatusCode=status,
                          responseHeaders=[{"name": k, "value": v} for k, v in heads.items()])

    def piece(self, name, at, size):
        """The next piece of the answer kept under `name`, the way __nlm.pull hands it over."""
        whole = self.bodies.get(name, ANSWER)
        data, done = whole[at:at + size], at + size >= len(whole)
        if done:
            self.kept.pop(name, None)
            self.bodies.pop(name, None)
        else:
            self.kept[name] = at + size
        return {"data": base64.b64encode(data).decode(), "done": done}

    def page(self, sid, js):
        """What the blank page would return for this piece of JavaScript."""
        if "document.readyState" in js:
            return self.origins.get(sid, "") + " complete"
        made = re.fullmatch(r"__nlm\.kept\.(\w+) = \[\]; 0", js)
        if made:
            self.kept[made.group(1)] = []
            return 0
        pushed = re.fullmatch(r"__nlm\.kept\.(\w+)\.push\(__nlm\.dec\('([A-Za-z0-9+/=]*)'\)\); 0", js)
        if pushed:
            self.kept[pushed.group(1)].append(base64.b64decode(pushed.group(2)))
            return 0
        pulled = re.fullmatch(r'__nlm\.pull\("(\w+)", (\d+), \d+\)', js)
        if pulled:
            return self.piece(pulled.group(1), self.kept[pulled.group(1)], int(pulled.group(2)))
        dropped = re.fullmatch(r'__nlm\.drop\("(\w+)"\); delete __nlm\.kept\.(\w+); 0', js)
        if dropped:
            self.kept.pop(dropped.group(1), None)
            self.kept.pop(dropped.group(2), None)
            return 0
        if "fetch(" not in js:
            return 0  # PAGE_JS
        q = json.loads(js.rsplit(")(", 1)[1][:-1])
        body = b"".join(self.kept.pop(q["parts"])) if q["parts"] else base64.b64decode(q["body"] or "")
        self.requests.append({"q": q, "js": js, "body": body})
        if any(path in q["url"] for path in REDIRECTS):
            return {"redirected": True}
        if "/unreachable" in q["url"]:
            return {"error": "Failed to fetch", "aborted": False}
        if "/stalled" in q["url"]:
            return {"error": "signal is aborted without reason", "aborted": True}  # the page's own deadline
        # Said to be gzip, as browsers report an answer they have already unpacked. A page sees header values
        # one character per byte: the file name arrives as the Latin-1 view of its UTF-8 bytes.
        head = {"status": 200, "headers": [["content-type", "text/plain"], ["content-encoding", "gzip"],
                                           ["content-disposition", NAME.encode().decode("latin-1")]]}
        if "/home" in q["url"]:
            self.bodies[q["take"]] = HOME_PAGE
        if "GenerateFreeFormStreamed" in q["url"] or "/same-stream" in q["url"]:
            self.bodies[q["take"]] = CHAT_STREAM
        if "/halfway" in q["url"]:  # the user closes the page once the answer has begun
            self.gone[sid] = "Session with given id not found."
        return {**head, **self.piece(q["take"], 0, q["chunk"])}
