"""Authenticate the agent-facing loopback API; never send its key to a page."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from secrets import compare_digest, token_urlsafe


class WindowServer(ThreadingHTTPServer):
    def __init__(self, *args, **kwargs):
        self.control_key = token_urlsafe(32)
        super().__init__(*args, **kwargs)


class WindowHandler(BaseHTTPRequestHandler):
    def parse_request(self):
        if not super().parse_request():
            return False
        if self.path.startswith(('/mcp/ask', '/mcp/snapshot')):
            expected = 'Bearer ' + self.server.control_key
            supplied = self.headers.get('Authorization', '')
            if (self.headers.get('Host') != f'127.0.0.1:{self.server.server_port}'
                    or 'Origin' in self.headers or not supplied.isascii()
                    or not compare_digest(supplied, expected)):
                self.send_error(403)
                self.close_connection = True
                return False
        return True
