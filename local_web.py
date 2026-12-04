"""Loopback-only test interface. Default demo never calls a paid API."""

import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from catalog import ROOT
from runtime import Service


def examples():
    path = ROOT / "reports/v3-release-results.json"
    if not path.exists():
        return []
    return json.loads(path.read_text())


def make_server(service, port=8787, live=False):
    samples = examples()
    demo = {s["query"]: s["result"] for s in samples}
    capacity = threading.BoundedSemaphore(4)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, status, value, html=False):
            body = (
                value.encode()
                if html
                else json.dumps(value, ensure_ascii=False).encode()
            )
            self.send_response(status)
            self.send_header(
                "Content-Type",
                "text/html; charset=utf-8"
                if html
                else "application/json; charset=utf-8",
            )
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/":
                self.reply(200, (ROOT / "web_ui.html").read_text(), html=True)
            elif self.path == "/api/config":
                self.reply(
                    200,
                    {
                        "live": live,
                        "examples": [
                            {"label": s["query"][:70], "query": s["query"]}
                            for s in samples[:6]
                        ],
                    },
                )
            elif self.path == "/health":
                self.reply(200, {"status": "ok", "live": live})
            else:
                self.reply(404, {"message": "Не найдено"})

        def do_POST(self):
            if self.path != "/api/query":
                self.reply(404, {"message": "Не найдено"})
                return
            # Same-origin JSON only; this loopback service is not a public deployment.
            origin = self.headers.get("Origin")
            if origin and origin not in {
                f"http://127.0.0.1:{self.server.server_port}",
                f"http://localhost:{self.server.server_port}",
            }:
                self.reply(403, {"message": "Недопустимый источник запроса"})
                return
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                self.reply(415, {"message": "Ожидается JSON"})
                return
            if not capacity.acquire(blocking=False):
                self.reply(429, {"message": "Сервис занят. Попробуйте немного позже."})
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                if not 0 < length <= 30000:
                    raise ValueError("Слишком длинный запрос")
                data = json.loads(self.rfile.read(length))
                if live:
                    result = service.request(
                        data["session"], data["request_id"], data["query"]
                    )
                elif data["query"] in {"/new", "/start"}:
                    result = {
                        "status": "ready",
                        "message": "Выберите сохранённый пример.",
                        "tasks": [],
                    }
                else:
                    result = demo.get(
                        data["query"],
                        {
                            "status": "demo",
                            "message": "В деморежиме доступны сохранённые примеры. Для новых вопросов запустите рабочий режим.",
                            "tasks": [],
                        },
                    )
                self.reply(200, result)
            except (ValueError, KeyError, TypeError):
                self.reply(
                    400,
                    {
                        "message": "Не удалось прочитать вопрос. Проверьте формат и длину."
                    },
                )
            finally:
                capacity.release()

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--port", type=int, default=8787)
    args = parser.parse_args()
    service = None
    if args.live:
        from source_search import SourceDirectory

        service = Service(SourceDirectory())
    server = make_server(service, args.port, args.live)
    print(
        f"Listening on http://127.0.0.1:{server.server_port}; live={args.live}",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
