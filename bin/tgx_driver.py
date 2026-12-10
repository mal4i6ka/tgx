"""Drive a web page in a dedicated Chrome over the DevTools protocol.

The page is loaded from its own origin: nothing is proxied, rewritten or recorded.
No dependency beyond Node and a Chrome the user already has.
"""
import base64
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any


class DriverError(RuntimeError):
    """The browser could not be started or did not answer."""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _chrome() -> str:
    for name in ("CHROME_BIN",):
        if os.environ.get(name):
            return os.environ[name]
    bundled = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    if os.path.exists(bundled):
        return bundled
    found = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chrome")
    if found:
        return found
    raise DriverError("Chrome не найден: установите его или задайте CHROME_BIN")


class Driver:
    """One browser, one page. Only the DevTools websocket is used."""

    def __init__(self, url: str, width: int = 480, height: int = 900) -> None:
        self.url = url
        self.width, self.height = width, height
        self.profile = tempfile.mkdtemp(prefix="tgx-chrome-")
        self.port = _free_port()
        self.proc = None
        self.session: str | None = None

    def start(self) -> "Driver":
        cmd = [_chrome(), f"--remote-debugging-port={self.port}", f"--user-data-dir={self.profile}",
               "--no-first-run", "--no-default-browser-check", "--disable-background-networking",
               f"--window-size={self.width},{self.height}", "about:blank"]
        try:
            self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            raise DriverError(f"Chrome не запустился: {exc}") from exc
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise DriverError(f"Chrome закрылся с кодом {self.proc.returncode}")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json/version", timeout=1) as r:
                    json.load(r)
                return self
            except (urllib.error.URLError, OSError, ValueError):
                time.sleep(0.2)
        raise DriverError("Chrome не открыл порт отладки за 15 с")

    def _script(self) -> str:
        return r"""
const WebSocket = globalThis.WebSocket;
const [socket, method, paramsJson] = process.argv.slice(1);
const ws = new WebSocket(socket);
const timeout = setTimeout(() => { console.error('CDP timeout'); process.exit(2); }, 20000);
let id = 0;
const send = (method, params = {}) => new Promise((ok, fail) => {
  const mine = ++id;
  const onReply = (event) => {
    const msg = JSON.parse(event.data);
    if (msg.id !== mine) return;
    ws.removeEventListener('message', onReply);
    if (msg.error) fail(new Error(msg.error.message)); else ok(msg.result);
  };
  ws.addEventListener('message', onReply);
  ws.send(JSON.stringify({id: mine, method, params}));
});
ws.addEventListener('open', async () => {
  try {
    const out = await send(method, paramsJson ? JSON.parse(paramsJson) : {});
    process.stdout.write(JSON.stringify(out ?? {}));
    clearTimeout(timeout); ws.close(); process.exit(0);
  } catch (e) { console.error(e.message); clearTimeout(timeout); process.exit(1); }
});
ws.addEventListener('error', () => { console.error('CDP socket'); process.exit(1); });
"""

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """One protocol call; the answer is returned as is."""
        if not self.session:
            raise DriverError("страница не открыта: сначала open()")
        r = subprocess.run(["node", "-e", self._script(), self.session, method,
                            json.dumps(params or {})], capture_output=True, text=True, timeout=30)
        if r.returncode:
            raise DriverError(f"{method}: {r.stderr.strip() or 'протокол браузера не ответил'}")
        return json.loads(r.stdout or "{}")

    def open(self) -> "Driver":
        """Open the app's own URL in a fresh tab."""
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/json/new?about:blank", method="PUT")
        with urllib.request.urlopen(req, timeout=5) as r:
            target = json.load(r)
        self.session = target["webSocketDebuggerUrl"]
        self.call("Page.enable")
        self.call("Page.navigate", {"url": self.url})
        return self

    def evaluate(self, expression: str) -> Any:
        """Run a script in the page and return its JSON value."""
        out = self.call("Runtime.evaluate", {"expression": expression, "returnByValue": True,
                                              "awaitPromise": True})
        if "exceptionDetails" in out:
            raise DriverError("скрипт в странице упал")
        return (out.get("result") or {}).get("value")

    def close(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=8)
        shutil.rmtree(self.profile, ignore_errors=True)


if __name__ == "__main__":
    d = Driver(os.environ["TGX_TEST_URL"]).start().open()
    print(d.evaluate("document.body.innerText"))
    d.close()
