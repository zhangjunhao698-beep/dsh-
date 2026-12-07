"""本地 Web 服务（FastAPI + Uvicorn 企业级重构版）。

核心升级：
1. 全面迁移至 FastAPI，提供 Pydantic 强类型入参校验与自动 OpenAPI 文档（/docs）。
2. 新增 POST /api/ai/chat/stream（SSE 流式对话），实时推送工具执行进度、逐字正文与审批卡片，支持客户端断开感知。
3. 审批联动重算：POST /api/ai/approve 在批准修改规则后自动触发重新计算，消除 rules.json 与 state.json 脏状态。
4. 同步计算安全隔离：所有重计算与文件 IO 均在线程池中运行（def / asyncio.to_thread），绝不阻塞事件循环。
5. 新增 POST /api/upload（动态上传布置图/配线表并重算）与 GET /api/audit/rules（规则变更签认审计留痕）。
6. 结构化滚动日志（logs/railwire.log）+ 全局异常脱敏 + request_id 追踪；保留 serve() 签名实现 CLI 零改动兼容。
"""
from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import threading
import time
import uuid
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Literal

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from .cli import DATA, ROOT, build

WEB = ROOT / "web"
LOG_DIR = ROOT / "logs"
STATE_LOCK = threading.Lock()
MAX_UPLOAD_BYTES = 20 * 1024 * 1024  # 20 MB


# ---------------------------------------------------------
# 1. 结构化滚动日志配置
# ---------------------------------------------------------
def _setup_logging() -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log = logging.getLogger("railwire")
    if not log.handlers:
        log.setLevel(logging.INFO)
        fmt = logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s - %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        fh = RotatingFileHandler(
            LOG_DIR / "railwire.log",
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        fh.setFormatter(fmt)
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        log.addHandler(fh)
        log.addHandler(sh)
    return log


logger = _setup_logging()


# ---------------------------------------------------------
# 2. 工程状态管理器
# ---------------------------------------------------------
class AppState:
    def __init__(self, layout: str, nets: str, rules: str, out: str):
        self.layout = str(layout)
        self.nets = str(nets)
        self.rules = str(rules)
        self.out = str(out)
        self.payload: dict[str, Any] | None = None
        self.error: str | None = None
        self.files: dict[str, str] = {}

    @property
    def state_json_path(self) -> Path:
        return Path(self.out) / "state.json"

    @property
    def audit_log_path(self) -> Path:
        return Path(self.out) / "rule_audit.jsonl"

    def rebuild(self) -> dict[str, Any]:
        with STATE_LOCK:
            t0 = time.perf_counter()
            try:
                res = build(self.layout, self.nets, self.rules, self.out)
                payload = json.loads(self.state_json_path.read_text(encoding="utf-8"))
                payload["links"] = {k: f"/download/{Path(p).name}" for k, p in res.files.items()}
                payload["inputs"] = {
                    "layout": Path(self.layout).name,
                    "nets": Path(self.nets).name,
                }
                self.payload = payload
                self.files = dict(res.files)
                self.error = None
                logger.info(
                    "布线计算完成（%.2fs）：layout=%s, nets=%s, routed=%s/%s",
                    time.perf_counter() - t0,
                    Path(self.layout).name,
                    Path(self.nets).name,
                    payload.get("stats", {}).get("routed"),
                    payload.get("stats", {}).get("nets"),
                )
                return payload
            except Exception as e:
                logger.exception("布线计算失败：%s", e)
                self.error = str(e)
                if self.payload is None:
                    self.payload = {"error": self.error}
                raise


# ---------------------------------------------------------
# 3. Pydantic 请求体模型
# ---------------------------------------------------------
class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000, description="用户提问内容")
    thread_id: str = Field(default="default", min_length=1, max_length=128)
    only_mandatory_ab: bool = Field(default=False, description="是否开启设计签认模式（严分 A/B 与 C/D）")
    operator: str = Field(default="设计工程师", max_length=64)


class ApproveRequest(BaseModel):
    thread_id: str = Field(..., min_length=1, max_length=128)
    decision: Literal["approve", "reject"]
    only_mandatory_ab: bool = False
    operator: str = Field(default="设计工程师", max_length=64)
    auto_rebuild: bool = Field(default=True, description="批准修改规则后是否自动触发重新计算")


# ---------------------------------------------------------
# 4. FastAPI 应用工厂
# ---------------------------------------------------------
def create_app(layout: str, nets: str, rules: str, out: str) -> FastAPI:
    app_state = AppState(layout, nets, rules, out)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        logger.info("RailWire FastAPI 服务启动：layout=%s, nets=%s", layout, nets)
        try:
            await asyncio.to_thread(app_state.rebuild)
        except Exception:
            # 启动期允许带错误状态起服，便于在网页端查看和修复
            pass
        yield
        try:
            from .agent import close_checkpointer
            close_checkpointer()
        except Exception:
            pass
        logger.info("RailWire FastAPI 服务已停止。")

    app = FastAPI(
        title="铁路电务机械室自动布线系统（railwire）",
        version="0.3.0",
        lifespan=lifespan,
    )

    # 限制本机来源跨域，便于前后端分离开发
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://127.0.0.1:8765",
            "http://localhost:8765",
            "http://127.0.0.1:5173",
            "http://localhost:5173",
        ],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # 请求追踪中间件（request_id + 耗时日志）
    @app.middleware("http")
    async def request_logging_middleware(request: Request, call_next):
        req_id = uuid.uuid4().hex[:10]
        request.state.request_id = req_id
        t0 = time.perf_counter()
        response = await call_next(request)
        cost_ms = (time.perf_counter() - t0) * 1000
        response.headers["X-Request-Id"] = req_id
        if not request.url.path.startswith("/static/"):
            logger.info(
                "[%s] %s %s -> %s (%.1fms)",
                req_id,
                request.method,
                request.url.path,
                response.status_code,
                cost_ms,
            )
        return response

    # 全局异常脱敏（不向客户端暴露原始堆栈）
    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):
        req_id = getattr(request.state, "request_id", "unknown")
        logger.exception("[%s] 未捕获异常: %s", req_id, exc)
        return JSONResponse(
            status_code=500,
            content={
                "code": "INTERNAL_ERROR",
                "error": f"服务内部错误（{exc}），请查看服务端日志定位。",
                "request_id": req_id,
            },
        )

    # ---------------- 页面与静态资源 ----------------
    @app.get("/", response_class=HTMLResponse)
    @app.get("/index.html", response_class=HTMLResponse)
    def get_index():
        f = WEB / "index.html"
        if not f.exists():
            raise HTTPException(status_code=500, detail="web/index.html missing")
        return HTMLResponse(
            content=f.read_text(encoding="utf-8"),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/static/{rel_path:path}")
    def get_static(rel_path: str):
        f = (WEB / rel_path).resolve()
        if WEB.resolve() not in f.parents or not f.is_file():
            raise HTTPException(status_code=404, detail="not found")
        ctype = mimetypes.guess_type(str(f))[0] or "application/octet-stream"
        return FileResponse(f, media_type=ctype, headers={"Cache-Control": "no-store"})

    @app.get("/report", response_class=HTMLResponse)
    def get_report():
        f = Path(app_state.out) / "校验报告.html"
        if not f.exists():
            raise HTTPException(status_code=404, detail="report not generated")
        return HTMLResponse(
            content=f.read_text(encoding="utf-8"),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/download/{filename:path}")
    def download_output(filename: str):
        out_root = Path(app_state.out).resolve()
        f = (out_root / filename).resolve()
        if out_root not in f.parents or not f.is_file():
            raise HTTPException(status_code=404, detail="not found")
        ctype = mimetypes.guess_type(str(f))[0] or "application/octet-stream"
        return FileResponse(f, media_type=ctype, filename=f.name)

    # ---------------- 工程状态与重算 ----------------
    @app.get("/api/health")
    def api_health():
        return {"ok": app_state.error is None, "error": app_state.error}

    @app.get("/api/state")
    def api_state():
        if app_state.payload is None:
            try:
                app_state.rebuild()
            except Exception as e:
                return JSONResponse(status_code=500, content={"error": str(e)})
        if app_state.error and app_state.payload and "error" in app_state.payload:
            return JSONResponse(status_code=500, content={"error": app_state.error})
        return JSONResponse(content=app_state.payload, headers={"Cache-Control": "no-store"})

    @app.get("/api/rules")
    def api_rules():
        f = Path(app_state.rules) if Path(app_state.rules).exists() else (DATA / "rules.json")
        return JSONResponse(
            content=json.loads(f.read_text(encoding="utf-8")),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/catalog")
    def api_catalog():
        f = DATA / "device_models.json"
        return JSONResponse(
            content=json.loads(f.read_text(encoding="utf-8")),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/audit/rules")
    def api_rule_audit(limit: int = 50):
        from .agent import read_rule_audit
        items = read_rule_audit(limit=max(1, min(limit, 200)), audit_path=app_state.audit_log_path)
        return {"items": items, "total": len(items)}

    @app.post("/api/run")
    def api_run():
        try:
            payload = app_state.rebuild()
            return JSONResponse(content=payload, headers={"Cache-Control": "no-store"})
        except Exception as e:
            return JSONResponse(status_code=500, content={"error": str(e)})

    @app.post("/api/upload")
    async def api_upload(
        kind: Literal["layout", "nets"] = Form(...),
        file: UploadFile = File(...),
    ):
        """动态上传新的机房布置图（.json/.dxf）或配线表（.xlsx/.dxf），校验后自动重算。"""
        orig_name = file.filename or ""
        ext = Path(orig_name).suffix.lower()
        allowed = {".json", ".dxf"} if kind == "layout" else {".xlsx", ".dxf"}
        if ext not in allowed:
            raise HTTPException(
                status_code=400,
                detail=f"不支持的文件类型 {ext or '未知'}，允许：{', '.join(sorted(allowed))}",
            )

        raw = await file.read()
        if not raw:
            raise HTTPException(status_code=400, detail="上传文件为空")
        if len(raw) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="文件超过 20MB 大小限制")

        upload_dir = Path(app_state.out) / "uploads"
        upload_dir.mkdir(parents=True, exist_ok=True)
        # 使用安全规范文件名落盘，彻底杜绝路径穿越
        safe_target = upload_dir / f"{kind}_{uuid.uuid4().hex[:8]}{ext}"
        safe_target.write_bytes(raw)

        prev_layout, prev_nets = app_state.layout, app_state.nets
        if kind == "layout":
            app_state.layout = str(safe_target)
        else:
            app_state.nets = str(safe_target)

        try:
            payload = await asyncio.to_thread(app_state.rebuild)
            payload["inputs"] = {
                "layout": orig_name if kind == "layout" else Path(app_state.layout).name,
                "nets": orig_name if kind == "nets" else Path(app_state.nets).name,
            }
            return JSONResponse(content=payload, headers={"Cache-Control": "no-store"})
        except Exception as e:
            # 失败时回滚到上一个有效输入，防止界面瘫痪
            app_state.layout, app_state.nets = prev_layout, prev_nets
            raise HTTPException(status_code=400, detail=f"解析或布线失败，已恢复原输入：{e}")

    # ---------------- AI 助手接口（SSE 流式 + 同步兼容 + 审批联动重算） ----------------
    @app.post("/api/ai/chat/stream")
    async def api_ai_chat_stream(req: ChatRequest, request: Request):
        """SSE 流式对话接口：推送 status / token / approval / error / done 事件。"""
        from .agent import stream_chat_with_agent

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()
        cancel_ev = threading.Event()

        def _producer():
            try:
                for ev_name, data in stream_chat_with_agent(
                    message=req.message.strip(),
                    thread_id=req.thread_id,
                    state_json_path=app_state.state_json_path,
                    rules_json_path=app_state.rules,
                    only_mandatory_ab=req.only_mandatory_ab,
                    operator=req.operator,
                ):
                    if cancel_ev.is_set():
                        break
                    loop.call_soon_threadsafe(queue.put_nowait, (ev_name, data))
            except Exception as e:
                logger.exception("AI 流式对话异常: %s", e)
                loop.call_soon_threadsafe(queue.put_nowait, ("error", {"error": str(e)}))
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, None)

        threading.Thread(target=_producer, daemon=True).start()

        async def _sse_gen():
            try:
                while True:
                    if await request.is_disconnected():
                        cancel_ev.set()
                        break
                    try:
                        item = await asyncio.wait_for(queue.get(), timeout=0.5)
                    except asyncio.TimeoutError:
                        # 心跳注释帧，防止代理超时断开
                        yield ": keep-alive\n\n"
                        continue
                    if item is None:
                        break
                    ev_name, data = item
                    yield f"event: {ev_name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
            finally:
                cancel_ev.set()

        return StreamingResponse(
            _sse_gen(),
            media_type="text/event-stream; charset=utf-8",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/api/ai/chat")
    def api_ai_chat(req: ChatRequest):
        """同步 JSON 对话接口（向后兼容）。"""
        from .agent import chat_with_agent
        res = chat_with_agent(
            message=req.message.strip(),
            thread_id=req.thread_id,
            state_json_path=app_state.state_json_path,
            rules_json_path=app_state.rules,
            only_mandatory_ab=req.only_mandatory_ab,
            operator=req.operator,
        )
        return res

    @app.post("/api/ai/approve")
    def api_ai_approve(req: ApproveRequest):
        """恢复人工审批；若批准且规则已变更，默认自动联动重算并返回最新 state。"""
        from .agent import resume_approval
        res = resume_approval(
            thread_id=req.thread_id,
            decision=req.decision,
            state_json_path=app_state.state_json_path,
            rules_json_path=app_state.rules,
            only_mandatory_ab=req.only_mandatory_ab,
            operator=req.operator,
        )
        res["rebuilt"] = False
        if req.auto_rebuild and res.get("rules_updated"):
            try:
                new_state = app_state.rebuild()
                res["rebuilt"] = True
                res["state"] = new_state
            except Exception as e:
                res["rebuild_error"] = str(e)
        return res

    @app.post("/api/ai/rebuild_kb")
    def api_ai_rebuild_kb():
        from .agent import reload_retriever
        files = reload_retriever()
        return {"ok": True, "files": [p.name for p in files]}

    return app


def serve(layout: str, nets: str, rules: str, out: str, port: int = 8765) -> None:
    """保留原有 CLI 调用签名，底层切换为 Uvicorn 托管 FastAPI。"""
    app = create_app(layout, nets, rules, out)
    url = f"http://127.0.0.1:{port}/"
    print(f"本地界面已启动（FastAPI）：{url}")
    print(f"API 文档：{url}docs")
    print(f"输入：{Path(layout).name} + {Path(nets).name}")
    print("按 Ctrl+C 停止")
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
