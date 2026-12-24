"""The page's own JavaScript, run by Node against a local site."""
import http.server
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest

from notebooklm_chrome_mcp import chrome_http

NODE_JS = r"""
const base = process.argv[2], nlm = globalThis.__nlm, text = (s) => new TextEncoder().encode(s);
globalThis.location = new URL(base);
const node = globalThis.fetch;  // a browser hides a redirect it was told not to follow; Node shows it
globalThis.fetch = async (url, init) => {
  const r = await node(url, init);
  return init.redirect === "manual" && r.status >= 300 && r.status < 400 ? { type: "opaqueredirect", status: 0 } : r;
};
const ask = (more) => open({ method: "GET", headers: {}, ms: 5000, read_ms: 5000, chunk: 1 << 20, parts: null, body: null, ...more });
(async () => {
  const out = {};
  let r = await ask({ method: "POST", url: base + "/echo", headers: { "x-a": "1" }, take: "d1", body: nlm.enc(text("hello")) });
  const small = Buffer.from(nlm.dec(r.data)).toString();
  out.small = [r.status, r.done, small.slice(0, 5), small.length, Object.keys(nlm.kept).length];
  nlm.kept.u2 = ["aaa", "bbb", "ccc"].map((s) => nlm.dec(nlm.enc(text(s))));           // a body handed over in parts
  r = await ask({ method: "POST", url: base + "/echo", take: "d2", parts: "u2", chunk: 1000 });
  let got = [Buffer.from(nlm.dec(r.data))], pulls = 0;
  while (!r.done) { r = await nlm.pull("d2", 1000, 5000); got.push(Buffer.from(nlm.dec(r.data))); pulls += 1; }
  got = Buffer.concat(got);
  out.big = [got.subarray(0, 9).toString(), got.length, pulls > 2, Object.keys(nlm.kept).length];
  r = await ask({ url: base + "/stall", take: "d3", read_ms: 300, chunk: 1000 });        // an answer that stops coming
  out.stall = [!!r.error, r.aborted === true, Object.keys(nlm.kept).length];
  r = await ask({ url: base + "/never", take: "d4", ms: 300 });                          // no answer at all
  out.never = [!!r.error, r.aborted === true];
  r = await ask({ url: base + "/echo", take: "d5", chunk: 1000 });                       // given up half-way by the client
  nlm.drop("d5");
  out.drop = [r.done, Object.keys(nlm.kept).length];
  r = await ask({ url: base + "/cut", take: "d6" });                                     // the site hung up: not our deadline
  out.cut = [!!r.error, r.aborted === true];
  r = await ask({ url: base + "/redirect", take: "d7" });
  out.redirect = [r, Object.keys(nlm.kept).length];
  r = await ask({ url: "http://127.0.0.1:9/", take: "d8" });
  out.foreign = r;
  console.log(JSON.stringify(out));
  process.exit(0);
})();
"""


class Site(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    asked = []

    def answer(self, body, promised=None):
        self.send_response(200)
        self.send_header("content-length", str(promised or len(body)))
        self.send_header("connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def do_POST(self):
        self.asked.append(self.path)
        self.answer(self.rfile.read(int(self.headers.get("content-length") or 0)) + b"x" * 300000)

    def do_GET(self):
        self.asked.append(self.path)
        try:
            if self.path == "/cut":
                self.close_connection = True
                return
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("location", "/elsewhere")
                self.send_header("content-length", "0")
                self.end_headers()
                return
            if self.path == "/never":
                time.sleep(1.5)
            elif self.path == "/stall":
                self.answer(b"0123456789", promised=1000)
                time.sleep(1.5)
                return
            self.answer(b"x" * 5000)
        except OSError:
            pass

    def log_message(self, *args):
        pass


@unittest.skipUnless(shutil.which("node"), "needs Node.js 18 or newer")
class PageJavaScript(unittest.TestCase):
    def test_pieces_deadlines_and_clean_up(self):
        site = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
        site.daemon_threads = True
        threading.Thread(target=site.serve_forever, daemon=True).start()
        self.addCleanup(site.server_close)
        self.addCleanup(site.shutdown)
        with tempfile.TemporaryDirectory() as folder:
            program = os.path.join(folder, "page.js")
            with open(program, "w", encoding="utf-8") as f:
                f.write(chrome_http.PAGE_JS + ";\nconst open = " + chrome_http.FETCH_JS + ";\n" + NODE_JS)
            ran = subprocess.run(["node", program, f"http://127.0.0.1:{site.server_address[1]}"], capture_output=True,
                                 text=True, timeout=60)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        out = json.loads(ran.stdout.strip().splitlines()[-1])
        self.assertEqual(out, {"small": [200, True, "hello", 300005, 0], "big": ["aaabbbccc", 300009, True, 0],
                               "stall": [True, True, 0], "never": [True, True], "drop": [False, 0],
                               "cut": [True, False], "redirect": [{"redirected": True}, 0],
                               "foreign": {"error": "the address is not on this page's origin"}})
        self.assertIn("/redirect", Site.asked)
        self.assertNotIn("/elsewhere", Site.asked)


if __name__ == "__main__":
    unittest.main()
