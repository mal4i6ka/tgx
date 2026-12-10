"""A page opened directly from its own origin, driven by tgx like a user.

The page loads in a dedicated Chrome; nothing is proxied or rewritten. PINs and
other input go only to the site. tgx reads the page and acts in it over the
browser's own debugging protocol, and other tgx processes reach this window by
local HTTP, the same way they reach a proxied one.
"""
from __future__ import annotations

import json
import threading
import time
from tgx_control import WindowHandler as BaseHTTPRequestHandler, WindowServer as ThreadingHTTPServer
from typing import Any

import tgx_driver
import tgx_windows

# Run in the page on request. `a` holds the call's arguments.
FIND = """(() => {
  window.tgxRefs = {};
  const found = [];
  const collect = (root, path) => {
    if (!root || !root.querySelectorAll) return;
    for (const el of root.querySelectorAll('button,a,input,textarea,select,[role=button],[onclick]')) {
      const box = el.getBoundingClientRect();
      if (!box.width || !box.height) continue;
      const ref = String(found.length + 1);
      found.push({ref, tag: el.tagName.toLowerCase(),
                  text: (el.innerText || el.value || el.placeholder || '').slice(0, 80)});
      window.tgxRefs[ref] = {el, path};
    }
  };
  collect(document, []);
  [...document.querySelectorAll('iframe')].forEach((frame, index) => {
    try { collect(frame.contentDocument, [index]); } catch (e) { /* another origin: not ours to touch */ }
  });
  return found;
})()"""

TOOLS: dict[str, tuple[str, dict[str, Any]]] = {
    "page": ("видимый текст приложения целиком, включая доступные вложенные рамки", {}),
    "elements": ("что на странице можно нажать и заполнить, со ссылками ref", {}),
    "click": ("нажать элемент по ref из elements настоящим кликом браузера",
              {"ref": {"type": "string"}}),
    "fill": ("ввести текст в поле по ref настоящим вводом браузера",
             {"ref": {"type": "string"}, "text": {"type": "string"}}),
    "reload": ("перезагрузить страницу", {}),
}


class DirectWindow:
    """The Chrome, its page and the local endpoint other tgx processes talk to."""

    def __init__(self, name: str, url: str) -> None:
        self.name, self.url = name, url
        self.driver = tgx_driver.Driver(url)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.lock = threading.Lock()

    @property
    def where(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}/"

    def run(self, tool: str, args: dict[str, Any]) -> Any:
        """One action in the page, on request."""
        if tool not in TOOLS:
            return {"error": f"нет действия «{tool}»; есть: {', '.join(TOOLS)}"}
        try:
            with self.lock:
                return getattr(self, "_" + tool)(args)
        except tgx_driver.DriverError as exc:
            return {"error": str(exc)}

    def _page(self, _: dict[str, Any]) -> Any:
        return self.driver.evaluate("""(() => {
          const parts = [document.body ? document.body.innerText : ''];
          for (const frame of document.querySelectorAll('iframe')) {
            try { parts.push(frame.contentDocument.body.innerText); } catch (e) {}
          }
          return {текст: parts.join('\\n').slice(0, 8000)};
        })()""")

    def _elements(self, _: dict[str, Any]) -> Any:
        return {"элементы": self.driver.evaluate(FIND)}

    def _target(self, args: dict[str, Any]) -> dict[str, Any] | None:
        return self.driver.evaluate(f"""(() => {{
          const hit = window.tgxRefs && window.tgxRefs[{json.dumps(str(args.get('ref', '')))}];
          if (!hit) return null;
          const box = hit.el.getBoundingClientRect();
          return {{x: box.left + box.width / 2, y: box.top + box.height / 2}};
        }})()""")

    def _click(self, args: dict[str, Any]) -> Any:
        if not (point := self._target(args)):
            return {"error": "нет такого ref — вызовите elements"}
        for kind in ("mousePressed", "mouseReleased"):
            self.driver.call("Input.dispatchMouseEvent", {
                "type": kind, "x": point["x"], "y": point["y"], "button": "left", "clickCount": 1})
        return {"нажато": True}

    def _fill(self, args: dict[str, Any]) -> Any:
        if not (point := self._target(args)):
            return {"error": "нет такого ref — вызовите elements"}
        self.driver.call("Input.dispatchMouseEvent", {
            "type": "mousePressed", "x": point["x"], "y": point["y"], "button": "left", "clickCount": 1})
        self.driver.call("Input.dispatchMouseEvent", {
            "type": "mouseReleased", "x": point["x"], "y": point["y"], "button": "left", "clickCount": 1})
        self.driver.call("Input.insertText", {"text": str(args.get("text", ""))})
        return {"заполнено": True}

    def _reload(self, _: dict[str, Any]) -> Any:
        self.driver.call("Page.reload")
        return {"перезагружено": True}

    def snapshot(self) -> dict[str, Any]:
        return {"приложение": self.name, "режим": "напрямую, без прокси",
                "действия": [{"name": name, "description": what, "schema": schema}
                             for name, (what, schema) in TOOLS.items()]}

    def _handler(self) -> type:
        win = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                pass

            def _json(self, value: Any) -> None:
                body = json.dumps(value, ensure_ascii=False).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:     # noqa: N802 — имя задаёт библиотека
                if self.path == "/mcp/snapshot":
                    with win.lock:
                        return self._json(win.snapshot())
                self._json({"error": "only /mcp/snapshot"})

            def do_POST(self) -> None:    # noqa: N802 — имя задаёт библиотека
                if self.path != "/mcp/ask":
                    return self._json({"ok": False, "error": "only /mcp/ask"})
                length = int(self.headers.get("Content-Length") or 0)
                ask = json.loads(self.rfile.read(length) or b"{}")
                try:
                    result = win.run(str(ask.get("tool")), ask.get("args") or {})
                    self._json({"ok": True, "результат": result})
                except Exception as exc:  # the caller must hear why, not a dropped connection
                    self._json({"ok": False, "error": str(exc)})

        return Handler

    def start(self) -> str:
        self.driver.start().open()
        self.thread.start()
        tgx_windows.register(self.name, "мини-приложение напрямую", self.where, self.server.control_key)
        return self.where

    def close(self) -> None:
        tgx_windows.unregister(self.where)
        self.server.shutdown()
        self.server.server_close()
        self.driver.close()

    def wait(self, seconds: float) -> bool:
        time.sleep(seconds)
        return False
