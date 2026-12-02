"""本地 Web 服务（标准库实现，无框架依赖）：浏览布线结果、触发重算、下载产物、AI 规范助手。"""
from __future__ import annotations

import json
import mimetypes
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from .cli import DATA, ROOT, build

WEB = ROOT / "web"
STATE_LOCK = threading.Lock()


class AppState:
    def __init__(self, layout: str, nets: str, rules: str, out: str):
        self.layout, self.nets, self.rules, self.out = layout, nets, rules, out
        self.payload: dict | None = None
        self.error: str | None = None
        self.files: dict[str, str] = {}

    def rebuild(self) -> None:
        with STATE_LOCK:
            try:
                res = build(self.layout, self.nets, self.rules, self.out)
                self.payload = json.loads((Path(self.out) / "state.json").read_text(encoding="utf-8"))
                self.payload["links"] = {k: f"/download/{Path(p).name}" for k, p in res.files.items()}
                self.payload["inputs"] = {"layout": Path(self.layout).name,
                                          "nets": Path(self.nets).name}
                self.error = None
            except Exception:
                self.error = traceback.format_exc(limit=6)
                if self.payload is None:
                    self.payload = {"error": self.error}


def make_handler(app: AppState):
    class Handler(BaseHTTPRequestHandler):
        server_version = "RailWire/0.1"

        def log_message(self, fmt, *args):  # 安静点
            return

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code: int = 200) -> None:
            self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

        def _read_json_body(self) -> dict:
            length = int(self.headers.get("Content-Length", 0) or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8")
            return json.loads(raw) if raw.strip() else {}

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                f = WEB / "index.html"
                if not f.exists():
                    return self._send(500, b"web/index.html missing", "text/plain; charset=utf-8")
                return self._send(200, f.read_bytes(), "text/html; charset=utf-8")
            if path.startswith("/static/"):
                f = (WEB / unquote(path[len("/static/"):])).resolve()
                if WEB.resolve() not in f.parents or not f.exists():
                    return self._send(404, b"not found", "text/plain")
                ctype = mimetypes.guess_type(str(f))[0] or "application/octet-stream"
                return self._send(200, f.read_bytes(), ctype + ("; charset=utf-8" if ctype.startswith("text/") else ""))
            if path == "/api/state":
                if app.payload is None:
                    app.rebuild()
                if app.error and app.payload and "error" in app.payload:
                    return self._json({"error": app.error}, 500)
                return self._json(app.payload)
            if path == "/api/rules":
                f = Path(app.rules) if Path(app.rules).exists() else (DATA / "rules.json")
                return self._json(json.loads(f.read_text(encoding="utf-8")))
            if path == "/api/catalog":
                f = DATA / "device_models.json"
                return self._json(json.loads(f.read_text(encoding="utf-8")))
            if path == "/api/health":
                return self._json({"ok": True, "error": app.error})
            if path == "/report":
                f = Path(app.out) / "校验报告.html"
                if f.exists():
                    return self._send(200, f.read_bytes(), "text/html; charset=utf-8")
                return self._send(404, b"report not generated", "text/plain")
            if path.startswith("/download/"):
                name = unquote(path[len("/download/"):])
                f = (Path(app.out) / name).resolve()
                if Path(app.out).resolve() not in f.parents or not f.exists():
                    return self._send(404, b"not found", "text/plain")
                ctype = mimetypes.guess_type(str(f))[0] or "application/octet-stream"
                return self._send(200, f.read_bytes(), ctype)
            return self._send(404, b"not found", "text/plain")

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            if path == "/api/run":
                app.rebuild()
                if app.error:
                    return self._json({"error": app.error}, 500)
                return self._json(app.payload)

            if path == "/api/ai/chat":
                try:
                    from .agent import chat_with_agent
                    body = self._read_json_body()
                    msg = str(body.get("message", "")).strip()
                    if not msg:
                        return self._json({"error": "消息不能为空"}, 400)
                    res = chat_with_agent(
                        message=msg,
                        thread_id=str(body.get("thread_id") or "default"),
                        state_json_path=Path(app.out) / "state.json",
                        rules_json_path=app.rules,
                        only_mandatory_ab=bool(body.get("only_mandatory_ab", False)),
                    )
                    return self._json(res)
                except Exception as e:
                    return self._json({"error": str(e)}, 500)

            if path == "/api/ai/approve":
                try:
                    from .agent import resume_approval
                    body = self._read_json_body()
                    decision = str(body.get("decision") or "reject")
                    if decision not in ("approve", "reject"):
                        return self._json({"error": f"无效的审批动作：{decision}"}, 400)
                    res = resume_approval(
                        thread_id=str(body.get("thread_id") or "default"),
                        decision=decision,  # type: ignore[arg-type]
                        state_json_path=Path(app.out) / "state.json",
                        rules_json_path=app.rules,
                        only_mandatory_ab=bool(body.get("only_mandatory_ab", False)),
                    )
                    return self._json(res)
                except Exception as e:
                    return self._json({"error": str(e)}, 500)

            if path == "/api/ai/rebuild_kb":
                try:
                    from .agent import reload_retriever
                    files = reload_retriever()
                    return self._json({"ok": True, "files": [str(p.name) for p in files]})
                except Exception as e:
                    return self._json({"error": str(e)}, 500)

            return self._send(404, b"not found", "text/plain")

    return Handler


def serve(layout: str, nets: str, rules: str, out: str, port: int = 8765) -> None:
    app = AppState(layout, nets, rules, out)
    app.rebuild()
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(app))
    url = f"http://127.0.0.1:{port}/"
    print(f"本地界面已启动：{url}")
    print(f"输入：{Path(layout).name} + {Path(nets).name}")
    print("按 Ctrl+C 停止")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        httpd.server_close()
