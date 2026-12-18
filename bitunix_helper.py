"""
Bitunix helper for My Signals.

Bitunix doesn't let web pages read its price data directly, so this small program
runs on your own computer and passes Bitunix's PUBLIC market data to the page.

- Only forwards read-only market data (prices, candles, coin list). No account, no keys, no trading.
- Only listens on your own computer (127.0.0.1), so nothing else on your network can use it.
- Keep this window open while you use Bitunix in the page. Close it to stop.
"""
import json
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8787
UPSTREAM = "https://fapi.bitunix.com"
ALLOWED_PREFIX = "/api/v1/futures/market/"
MIN_GAP = 0.11  # Bitunix allows about 10 requests per second

_lock = threading.Lock()
_last = [0.0]


def _wait_turn():
    with _lock:
        gap = MIN_GAP - (time.time() - _last[0])
        if gap > 0:
            time.sleep(gap)
        _last[0] = time.time()


class Handler(BaseHTTPRequestHandler):
    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Private-Network", "true")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        if self.path == "/ping":
            body, code = b'{"ok":true}', 200
        elif not self.path.startswith(ALLOWED_PREFIX):
            body, code = b'{"error":"not allowed"}', 404
        else:
            _wait_turn()
            try:
                req = urllib.request.Request(UPSTREAM + self.path, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=25) as r:
                    body, code = r.read(), r.status
            except urllib.error.HTTPError as e:
                body, code = e.read(), e.code
            except Exception as e:  # network problem
                body, code = json.dumps({"error": str(e)}).encode(), 502
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass  # keep the window quiet


if __name__ == "__main__":
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        print(f"Port {PORT} is already in use. The helper may already be running in another window.")
        input("Press Enter to close...")
        raise SystemExit(1)
    print("=" * 56)
    print("  Bitunix helper is running.")
    print("  Keep this window open while you use Bitunix in My Signals.")
    print("  Close this window to stop it.")
    print("=" * 56)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
