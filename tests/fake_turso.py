"""In-memory stand-in for Turso's HTTP API, so tests never need a real
database or account. Point VORTEX_SYNC_URL at `.url`."""
import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = "FAKE-DB-TOKEN"


def _cell(v):
    if v is None:
        return {"type": "null"}
    if isinstance(v, int):
        return {"type": "integer", "value": str(v)}
    return {"type": "text", "value": str(v)}


def _arg(a):
    if a["type"] == "null":
        return None
    return int(a["value"]) if a["type"] == "integer" else a["value"]


class _QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # clients are killed mid-request on purpose


class FakeTurso:
    def __init__(self):
        self.down = False           # True -> every query fails with HTTP 500
        self.seen_auth = []         # Authorization headers received
        self._lock = threading.Lock()
        self._db = sqlite3.connect(":memory:", check_same_thread=False,
                                   isolation_level=None)
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                outer.seen_auth.append(self.headers.get("Authorization"))
                if outer.down:
                    return self._reply(500, {"error": "down"})
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    return self._reply(401, {"error": "bad token"})
                self._reply(200, {"results": [
                    outer._run(r) for r in json.loads(body)["requests"]]})

            def _reply(self, code, obj):
                out = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        self._srv = _QuietServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._srv.server_address[1]}"
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()

    def _run(self, req):
        if req["type"] != "execute":
            return {"type": "ok", "response": {"type": "close"}}
        st = req["stmt"]
        try:
            with self._lock:
                cur = self._db.execute(st["sql"],
                                       [_arg(a) for a in st.get("args", [])])
                rows = cur.fetchall()
        except Exception as e:
            return {"type": "error", "error": {"message": str(e)}}
        return {"type": "ok", "response": {"type": "execute", "result": {
            "cols": [{"name": d[0]} for d in cur.description or []],
            "rows": [[_cell(v) for v in row] for row in rows],
            "affected_row_count": max(cur.rowcount, 0),
            "last_insert_rowid": str(cur.lastrowid or 0)}}}

    def query(self, sql, args=()):
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def close(self):
        self._srv.shutdown()
        self._srv.server_close()
        self._db.close()
