"""本地 Web 服务（FastAPI + Uvicorn 企业级重构版 · 支持多配线表上传与合并管理）。

核心特性：
1. 全面采用 FastAPI + Pydantic 强类型入参校验 + 自动 OpenAPI 文档（/docs）。
2. 支持多份配线表合并管理：
   - POST /api/upload：支持一次上传多份 .xlsx/.xlsm/.dxf，支持 append（追加合并去重）与 replace（清空替换）；
   - GET  /api/inputs：查询当前布置图与已加载的所有配线表清单及各自解析线数；
   - DELETE /api/inputs/nets/{file_id}：单独移除某份配线表并自动重算。
3. SSE 流式 AI 对话（/api/ai/chat/stream）+ 审批联动重算（/api/ai/approve）+ 审计留痕（/api/audit/rules）。
4. 同步计算安全隔离、滚动日志（logs/railwire.log）、全局异常脱敏与 CLI 零改动兼容。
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
from typing import Any, Literal, Sequence

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from .cli import DATA, ROOT, build

WEB = ROOT / "web"
LOG_DIR = ROOT / "logs"
STATE_LOCK = threading.Lock()
MAX_UPLOAD_BYTES = 20 * 1024 * 1024  # 单文件最大 20 MB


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
# 2. 工程状态管理器（支持多份配线表清单）
# ---------------------------------------------------------
def _make_net_entry(path: str | Path, display_name: str | None = None) -> dict[str, Any]:
    s = str(path)
    if s.strip().lower() == "sample":
        name = display_name or "示例网表(sample)"
    else:
        name = display_name or Path(s).name
    return {
        "id": uuid.uuid4().hex[:8],
        "name": name,
        "path": s,
        "count": 0,
    }


class AppState:
    def __init__(
        self,
        layout: str,
        nets: str | Sequence[str],
        rules: str,
        out: str,
    ):
        self.layout = str(layout)
        self.layout_name = Path(layout).name
        if isinstance(nets, (str, Path)):
            self.nets_files: list[dict[str, Any]] = [_make_net_entry(nets)]
        else:
            self.nets_files = [_make_net_entry(p) for p in nets] or [_make_net_entry("sample")]
        self.rules = str(rules)
        self.out = str(out)
        self.payload: dict[str, Any] | None = None
        self.error: str | None = None
        self.files: dict[str, str] = {}

    @property
    def nets(self) -> str:
        """向后兼容属性：返回主配线路径或摘要。"""
        return self.nets_files[0]["path"] if self.nets_files else "sample"

    @property
    def state_json_path(self) -> Path:
        return Path(self.out) / "state.json"

    @property
    def audit_log_path(self) -> Path:
        return Path(self.out) / "rule_audit.jsonl"

    def inputs_summary(self) -> dict[str, Any]:
        nf = [
            {
                "id": f["id"],
                "name": f["name"],
                "parser": f.get("parser", ""),
                "candidates": int(f.get("candidates", 0)),
                "count": int(f.get("count", 0)),
                "filtered_intra": int(f.get("filtered_intra", 0)),
                "deduplicated": int(f.get("deduplicated", 0)),
                "unmatched": int(f.get("unmatched", 0)),
                "coverage_pct": float(f.get("coverage_pct", 100.0)),
                "balanced": bool(f.get("balanced", True)),
                "note": f.get("note", ""),
            }
            for f in self.nets_files
        ]
        if not nf:
            nets_label = "未加载配线表"
        elif len(nf) == 1:
            nets_label = nf[0]["name"]
        else:
            nets_label = f"{len(nf)}份配线表（{nf[0]['name']} 等）"
        return {
            "layout": self.layout_name,
            "nets": nets_label,
            "nets_files": nf,
        }

    def rebuild(self) -> dict[str, Any]:
        with STATE_LOCK:
            t0 = time.perf_counter()
            try:
                sources = [f["path"] for f in self.nets_files]
                res = build(self.layout, sources, self.rules, self.out)

                # 回填每份配线表的完整性对账统计（候选数/有效入网/同柜过滤/跨表去重/未识别/完整率）
                stats_list = getattr(res.netlist, "file_stats", []) or []
                for idx, entry in enumerate(self.nets_files):
                    if idx < len(stats_list):
                        st = stats_list[idx]
                        for k in ("parser", "candidates", "count", "filtered_intra",
                                  "deduplicated", "unmatched", "coverage_pct", "balanced", "note"):
                            if k in st:
                                entry[k] = st[k]

                payload = json.loads(self.state_json_path.read_text(encoding="utf-8"))
                payload["links"] = {k: f"/download/{Path(p).name}" for k, p in res.files.items()}
                payload["inputs"] = self.inputs_summary()
                self.payload = payload
                self.files = dict(res.files)
                self.error = None
                logger.info(
                    "布线计算完成（%.2fs）：layout=%s, nets=%s, routed=%s/%s",
                    time.perf_counter() - t0,
                    self.layout_name,
                    payload["inputs"]["nets"],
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
def create_app(layout: str, nets: str | Sequence[str], rules: str, out: str) -> FastAPI:
    app_state = AppState(layout, nets, rules, out)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        logger.info("RailWire FastAPI 服务启动：layout=%s, nets=%s", layout, nets)
        try:
            await asyncio.to_thread(app_state.rebuild)
        except Exception:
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
        version="0.4.0",
        lifespan=lifespan,
    )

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

    # ---------------- 工程状态、输入清单与多文件上传 ----------------
    @app.get("/api/health")
    def api_health():
        return {"ok": app_state.error is None, "error": app_state.error}

    @app.get("/api/inputs")
    def api_inputs():
        """返回当前已加载的布置图与所有配线表文件清单（含完整性对账指标）。"""
        return JSONResponse(
            content=app_state.inputs_summary(),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/reconciliation")
    def api_reconciliation():
        """返回最新一次计算的配线解析完整性对账汇总与未识别明细。"""
        payload = app_state.payload or {}
        rec = payload.get("reconciliation") or {}
        audit_link = (payload.get("links") or {}).get("audit_xlsx", "")
        return JSONResponse(
            content={"reconciliation": rec, "audit_download": audit_link},
            headers={"Cache-Control": "no-store"},
        )

    @app.delete("/api/inputs/nets/{file_id}")
    async def api_delete_net_file(file_id: str):
        """从当前工程中移除指定的一份配线表并自动重算。"""
        target = next((f for f in app_state.nets_files if f["id"] == file_id), None)
        if target is None:
            raise HTTPException(status_code=404, detail="未找到指定的配线文件")
        if len(app_state.nets_files) <= 1:
            raise HTTPException(
                status_code=400,
                detail="至少需保留 1 份配线表；如需整体更换，请使用「清空并替换」模式上传",
            )

        prev_nets = [dict(f) for f in app_state.nets_files]
        app_state.nets_files = [f for f in app_state.nets_files if f["id"] != file_id]
        try:
            payload = await asyncio.to_thread(app_state.rebuild)
            return JSONResponse(content=payload, headers={"Cache-Control": "no-store"})
        except Exception as e:
            app_state.nets_files = prev_nets
            raise HTTPException(status_code=400, detail=f"移除后重算失败，已恢复：{e}")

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
        mode: Literal["append", "replace"] = Form("replace"),
        files: list[UploadFile] | None = File(None),
        file: UploadFile | None = File(None),
    ):
        """动态上传机房布置图（单文件）或配线表（支持多文件 + append/replace 模式），校验后自动重算。"""
        uploaded: list[UploadFile] = []
        if files:
            uploaded.extend(files)
        if file is not None:
            uploaded.append(file)
        if not uploaded:
            raise HTTPException(status_code=400, detail="请至少选择 1 个上传文件")

        allowed = {".json", ".dxf"} if kind == "layout" else {".xlsx", ".xlsm", ".dxf"}
        upload_dir = Path(app_state.out) / "uploads"
        upload_dir.mkdir(parents=True, exist_ok=True)

        saved_entries: list[dict[str, Any]] = []
        for uf in uploaded:
            orig_name = Path(uf.filename or "").name
            ext = Path(orig_name).suffix.lower()
            if ext not in allowed:
                raise HTTPException(
                    status_code=400,
                    detail=f"文件「{orig_name}」类型 {ext or '未知'} 不支持，允许：{', '.join(sorted(allowed))}",
                )
            raw = await uf.read()
            if not raw:
                raise HTTPException(status_code=400, detail=f"文件「{orig_name}」为空")
            if len(raw) > MAX_UPLOAD_BYTES:
                raise HTTPException(status_code=413, detail=f"文件「{orig_name}」超过 20MB 大小限制")

            safe_target = upload_dir / f"{kind}_{uuid.uuid4().hex[:8]}{ext}"
            safe_target.write_bytes(raw)
            saved_entries.append(_make_net_entry(safe_target, display_name=orig_name))

        prev_layout, prev_layout_name = app_state.layout, app_state.layout_name
        prev_nets = [dict(f) for f in app_state.nets_files]

        if kind == "layout":
            first = saved_entries[0]
            app_state.layout = first["path"]
            app_state.layout_name = first["name"]
        else:
            if mode == "append":
                app_state.nets_files = prev_nets + saved_entries
            else:
                app_state.nets_files = saved_entries

        try:
            payload = await asyncio.to_thread(app_state.rebuild)
            return JSONResponse(content=payload, headers={"Cache-Control": "no-store"})
        except Exception as e:
            # 失败时完整回滚到上一个有效状态
            app_state.layout, app_state.layout_name = prev_layout, prev_layout_name
            app_state.nets_files = prev_nets
            raise HTTPException(status_code=400, detail=f"解析或布线失败，已恢复原输入：{e}")

    # ---------------- AI 助手接口（SSE 流式 + 同步兼容 + 审批联动重算） ----------------
    @app.post("/api/ai/chat/stream")
    async def api_ai_chat_stream(req: ChatRequest, request: Request):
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
        from .agent import chat_with_agent
        return chat_with_agent(
            message=req.message.strip(),
            thread_id=req.thread_id,
            state_json_path=app_state.state_json_path,
            rules_json_path=app_state.rules,
            only_mandatory_ab=req.only_mandatory_ab,
            operator=req.operator,
        )

    @app.post("/api/ai/approve")
    def api_ai_approve(req: ApproveRequest):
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


def serve(layout: str, nets: str | Sequence[str], rules: str, out: str, port: int = 8765) -> None:
    """保留原有 CLI 调用签名，底层支持单份或多份配线表启动。"""
    app = create_app(layout, nets, rules, out)
    url = f"http://127.0.0.1:{port}/"
    nets_disp = Path(nets).name if isinstance(nets, (str, Path)) else f"{len(nets)}份配线表"
    print(f"本地界面已启动（FastAPI）：{url}")
    print(f"API 文档：{url}docs")
    print(f"输入：{Path(layout).name} + {nets_disp}")
    print("按 Ctrl+C 停止")
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
