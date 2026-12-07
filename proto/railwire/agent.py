"""铁路电务机械室自动布线系统（railwire）AI 工程助手模块（v3 企业级增强版）。

核心升级：
1. 多文件结构化 RAG 检索（jxsknowledge.md / knowledge.md / data/knowledge/*.md）+ FAISS 本地 MD5 缓存热更新。
2. 持久化对话与审批检查点：优先使用 SqliteSaver（WAL 模式 + busy_timeout），缺失依赖时优雅降级为 InMemorySaver。
3. 原子写回 rules.json（临时文件 + os.replace）+ 只增不改的 JSONL 规则变更审计日志（out/rule_audit.jsonl）。
4. 脏状态感知：检测 rules.json 是否晚于 state.json 修改，避免 AI 读到过期违规数据。
5. 原生流式事件生成器 stream_chat_with_agent()，配合 FastAPI SSE 实现工具进度推送、逐字输出与审批中断联动。
"""
from __future__ import annotations

import datetime
import hashlib
import json
import logging
import os
import sqlite3
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Literal, Sequence

from dotenv import load_dotenv
from langchain.agents import create_agent
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain.chat_models import init_chat_model
from langchain.tools import ToolRuntime, tool
from langchain_community.embeddings import DashScopeEmbeddings
from langchain_community.vectorstores import FAISS
from langchain_core.messages import HumanMessage
from langchain_text_splitters import (
    MarkdownHeaderTextSplitter,
    RecursiveCharacterTextSplitter,
)
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from pydantic import BaseModel, Field

load_dotenv()
logger = logging.getLogger("railwire.agent")

# ---------------------------------------------------------
# 0. 动态路径解析（不受工作目录 cwd 影响）
# ---------------------------------------------------------
_HERE = Path(__file__).resolve().parent
PROJECT_ROOT = _HERE.parent if (_HERE.parent / "data").exists() else _HERE
CACHE_DIR = PROJECT_ROOT / ".cache" / "faiss_kb"
CHECKPOINT_DB = PROJECT_ROOT / ".cache" / "agent_checkpoints.sqlite"
DEFAULT_STATE_PATH = PROJECT_ROOT / "out" / "state.json"
DEFAULT_RULES_PATH = PROJECT_ROOT / "data" / "rules.json"
DEFAULT_AUDIT_PATH = PROJECT_ROOT / "out" / "rule_audit.jsonl"

DEFAULT_KB_NAMES = ("jxsknowledge.md", "knowledge.md")

TOOL_STATUS_LABELS = {
    "search_railwire_spec": "正在检索铁路信号规范与项目知识库…",
    "get_project_overview": "正在读取当前工程布线总览（state.json）…",
    "query_violations": "正在查询当前工程规范校验违规明细…",
    "query_cable_or_cabinet": "正在定位线缆路由与机柜端子信息…",
    "update_rule_config": "正在准备规则配置修改与工程师签认审批…",
}


def resolve_kb_paths(md_paths: str | Path | Sequence[str | Path] | None = None) -> list[Path]:
    """动态定位所有可用的 Markdown 知识库文件（去重并排序）。"""
    found: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path) -> None:
        if not p.is_absolute():
            p = PROJECT_ROOT / p
        if p.is_file():
            rp = p.resolve()
            if rp not in seen:
                seen.add(rp)
                found.append(rp)

    if md_paths is not None:
        items = [md_paths] if isinstance(md_paths, (str, Path)) else list(md_paths)
        for item in items:
            _add(Path(item))
    else:
        env_multi = os.getenv("RAILWIRE_KB_PATHS") or os.getenv("RAILWIRE_KB_PATH")
        if env_multi:
            for part in env_multi.replace(";", ",").split(","):
                part = part.strip()
                if part:
                    p = Path(part)
                    if p.is_dir():
                        for md in sorted(p.glob("*.md")):
                            _add(md)
                    else:
                        _add(p)

        kb_dir = PROJECT_ROOT / "data" / "knowledge"
        if kb_dir.is_dir():
            for md in sorted(kb_dir.glob("*.md")):
                _add(md)

        for base in (PROJECT_ROOT / "data", PROJECT_ROOT, _HERE, Path.cwd()):
            for name in DEFAULT_KB_NAMES:
                _add(base / name)

    if not found:
        raise FileNotFoundError(
            "未找到任何 Markdown 知识库文件（jxsknowledge.md / knowledge.md）。\n"
            f"请将知识库文件放到 {PROJECT_ROOT / 'data' / 'knowledge'} 或 {PROJECT_ROOT / 'data'} 目录下，"
            "或通过环境变量 RAILWIRE_KB_PATHS 指定路径。"
        )
    return sorted(found, key=lambda p: p.name.lower())


def _combined_md5(paths: Sequence[Path]) -> str:
    h = hashlib.md5()
    for p in sorted(paths, key=lambda x: str(x)):
        h.update(str(p).encode("utf-8"))
        h.update(b"\0")
        with p.open("rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        h.update(b"\0")
    return h.hexdigest()


def _resolve_path(path: str | Path) -> Path:
    p = Path(path)
    return p if p.is_absolute() else (PROJECT_ROOT / p)


def _safe_load_json(path: str | Path) -> tuple[dict[str, Any] | None, str | None]:
    """安全读取 JSON 文件，防止文件缺失、空文件或损坏导致 Agent 崩溃。"""
    p = _resolve_path(path)
    if not p.exists():
        return None, f"未找到文件：{p}（请先运行布线计算生成结果）"
    try:
        raw = p.read_text(encoding="utf-8").strip()
        if not raw:
            return None, f"文件内容为空：{p}（请点击「重新计算」重新生成）"
        return json.loads(raw), None
    except json.JSONDecodeError as e:
        return None, f"文件 {p.name} 不是合法的 JSON（行 {e.lineno} 列 {e.colno}），请重新运行计算生成。"
    except OSError as e:
        return None, f"读取文件 {p} 失败：{e}"


def _atomic_write_json(path: Path, data: Any) -> None:
    """原子写入 JSON 文件（写临时文件 + os.replace），防止并发或中断导致配置损坏。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise


def _rules_stale_notice(state_path: str | Path, rules_path: str | Path) -> str | None:
    """检测 rules.json 是否比 state.json 更新（规则已修改但尚未重新计算）。"""
    sp = _resolve_path(state_path)
    rp = _resolve_path(rules_path)
    if sp.exists() and rp.exists():
        if rp.stat().st_mtime > sp.stat().st_mtime + 1.0:
            return "注意：rules.json 在最近一次布线计算之后被修改过，当前 state.json 为旧结果，建议点击「重新计算」刷新校验结果。"
    return None


# ---------------------------------------------------------
# 0.5 规则变更审计日志（只增不改 JSONL）
# ---------------------------------------------------------
_audit_lock = threading.Lock()


def append_rule_audit(entry: dict[str, Any], audit_path: str | Path = DEFAULT_AUDIT_PATH) -> None:
    p = _resolve_path(audit_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
        **entry,
    }
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with _audit_lock:
        with p.open("a", encoding="utf-8") as f:
            f.write(line)


def read_rule_audit(limit: int = 50, audit_path: str | Path = DEFAULT_AUDIT_PATH) -> list[dict[str, Any]]:
    p = _resolve_path(audit_path)
    if not p.exists():
        return []
    records: list[dict[str, Any]] = []
    try:
        with p.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        return []
    return list(reversed(records[-limit:]))


# ---------------------------------------------------------
# 1. 多文件结构化向量库构建 + 本地 FAISS 持久化缓存（懒加载）
# ---------------------------------------------------------
_retriever_lock = threading.Lock()
_cached_retriever: Any = None
_cached_kb_hash: str | None = None


def build_retriever(
    md_paths: str | Path | Sequence[str | Path] | None = None,
    force_rebuild: bool = False,
):
    kb_files = resolve_kb_paths(md_paths)
    kb_hash = _combined_md5(kb_files)
    hash_file = CACHE_DIR / "kb_md5.txt"

    api_key = os.getenv("DASHSCOPE_API_KEY")
    if not api_key:
        raise RuntimeError("未配置环境变量 DASHSCOPE_API_KEY，无法初始化 DashScope 向量模型。")

    embeddings = DashScopeEmbeddings(
        model="text-embedding-v2",
        dashscope_api_key=api_key,
    )

    if (
        not force_rebuild
        and (CACHE_DIR / "index.faiss").exists()
        and hash_file.exists()
        and hash_file.read_text(encoding="utf-8").strip() == kb_hash
    ):
        vectorstore = FAISS.load_local(
            str(CACHE_DIR),
            embeddings,
            allow_dangerous_deserialization=True,
        )
        return vectorstore.as_retriever(search_kwargs={"k": 5}), kb_files, kb_hash

    md_splitter = MarkdownHeaderTextSplitter(
        headers_to_split_on=[("##", "h2"), ("###", "h3")],
        strip_headers=False,
    )
    char_splitter = RecursiveCharacterTextSplitter(chunk_size=1000, chunk_overlap=120)

    all_splits = []
    for kb_file in kb_files:
        text = kb_file.read_text(encoding="utf-8").strip()
        if not text:
            continue
        header_docs = md_splitter.split_text(text)
        splits = char_splitter.split_documents(header_docs)
        for doc in splits:
            doc.metadata["source"] = kb_file.name
            loc = " > ".join(v for k, v in doc.metadata.items() if k in ("h2", "h3") and v)
            prefix = f"[来源: {kb_file.name} | 章节: {loc or '正文'}]\n"
            if not doc.page_content.startswith("[来源:"):
                doc.page_content = prefix + doc.page_content
        all_splits.extend(splits)

    if not all_splits:
        raise RuntimeError("知识库文件内容均为空，无法构建向量索引。")

    vectorstore = FAISS.from_documents(all_splits, embeddings)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    vectorstore.save_local(str(CACHE_DIR))
    hash_file.write_text(kb_hash, encoding="utf-8")
    return vectorstore.as_retriever(search_kwargs={"k": 5}), kb_files, kb_hash


def get_retriever():
    global _cached_retriever, _cached_kb_hash
    kb_files = resolve_kb_paths()
    cur_hash = _combined_md5(kb_files)
    if _cached_retriever is None or _cached_kb_hash != cur_hash:
        with _retriever_lock:
            if _cached_retriever is None or _cached_kb_hash != cur_hash:
                _cached_retriever, _, _cached_kb_hash = build_retriever(kb_files)
    return _cached_retriever


def reload_retriever() -> list[Path]:
    global _cached_retriever, _cached_kb_hash
    with _retriever_lock:
        _cached_retriever, kb_files, _cached_kb_hash = build_retriever(force_rebuild=True)
    return kb_files


# ---------------------------------------------------------
# 2. 定义工程上下文
# ---------------------------------------------------------
@dataclass(frozen=True)
class RailwireContext:
    project_name: str = "铁路电务机械室自动布线工程"
    state_json_path: str = str(DEFAULT_STATE_PATH)
    rules_json_path: str = str(DEFAULT_RULES_PATH)
    audit_log_path: str = str(DEFAULT_AUDIT_PATH)
    thread_id: str = "default"
    operator: str = "设计工程师"
    only_mandatory_ab: bool = False


# ---------------------------------------------------------
# 3. 工程工具集
# ---------------------------------------------------------
_rules_write_lock = threading.Lock()


@tool
def search_railwire_spec(question: str, runtime: ToolRuntime[RailwireContext]) -> str:
    """查询铁路信号机械室布线规范、项目架构实现、机柜端子编号、接地工艺与 R01-R17 校验依据。"""
    try:
        retriever = get_retriever()
        docs = retriever.invoke(question)
    except Exception as e:
        return f"知识库检索失败：{e}"

    if not docs:
        return (
            "知识库未检索到相关条款。请在回答中明确告知用户："
            "根据现有知识库无法确认此问题，并建议用户查阅原版纸质标准或联系设计工程师。"
        )

    blocks = []
    for i, d in enumerate(docs, 1):
        src = d.metadata.get("source", "知识库")
        loc = " > ".join(v for k, v in d.metadata.items() if k in ("h2", "h3") and v)
        blocks.append(f"[片段{i} | 来源: {src} | 章节: {loc or '正文'}]\n{d.page_content}")

    note = ""
    if runtime.context.only_mandatory_ab:
        note = (
            "\n【系统约束】当前为设计签认模式，回答时请明确区分〔A/B〕强制标准与〔C/D〕参考做法，"
            "不得将 C/D 级当作强制条款。\n"
        )
    return note + "\n\n---\n\n".join(blocks)


@tool
def get_project_overview(runtime: ToolRuntime[RailwireContext]) -> str:
    """读取当前正在运行的工程 state.json，返回整体布线统计、各线类长度、走线架负载排名及违规汇总，用于项目结果分析与验收解读。"""
    state, err = _safe_load_json(runtime.context.state_json_path)
    if err or state is None:
        return err or "无法读取工程状态。"

    stats = state.get("stats", {})
    trays = sorted(
        state.get("trays", []),
        key=lambda t: (t.get("load_ratio") or 0.0) / max(t.get("fill_limit") or 0.4, 1e-6),
        reverse=True,
    )
    tray_summary = [
        {
            "id": t.get("id"),
            "route_label": t.get("route_label") or t.get("route_type"),
            "elevation_mm": t.get("elevation"),
            "size": f"{t.get('width')}x{t.get('height')}",
            "load_ratio": f"{(t.get('load_ratio') or 0) * 100:.1f}%",
            "fill_limit": f"{(t.get('fill_limit') or 0.4) * 100:.0f}%",
        }
        for t in trays
    ]
    viols = state.get("violations", [])
    sev_cnt = {"hard": 0, "soft": 0, "advisory": 0}
    by_rule: dict[str, int] = {}
    for v in viols:
        s = v.get("severity", "advisory")
        sev_cnt[s] = sev_cnt.get(s, 0) + 1
        rid = v.get("rule_id", "?")
        by_rule[rid] = by_rule.get(rid, 0) + 1

    overview: dict[str, Any] = {
        "project": state.get("meta", {}).get("project", runtime.context.project_name),
        "stats": {
            "rooms": stats.get("rooms"),
            "cabinets": stats.get("cabinets"),
            "boards": stats.get("boards"),
            "terminals": stats.get("terminals"),
            "nets": stats.get("nets"),
            "routed": stats.get("routed"),
            "failed": stats.get("failed", 0),
            "length_m": stats.get("length_m"),
            "corners": stats.get("corners"),
            "by_class": stats.get("by_class", {}),
        },
        "violation_summary": {"by_severity": sev_cnt, "by_rule": by_rule},
        "trays_by_load": tray_summary,
        "netlist_issues": state.get("netlist_issues", [])[:10],
    }
    stale = _rules_stale_notice(runtime.context.state_json_path, runtime.context.rules_json_path)
    if stale:
        overview["stale_warning"] = stale
    return json.dumps(overview, ensure_ascii=False, indent=2)


@tool
def query_violations(rule_id: str, runtime: ToolRuntime[RailwireContext]) -> str:
    """查询当前工程 state.json 中指定规则（如 R01、R07、R14、R17，或传 ALL 查全部）的违规记录与证据。"""
    state, err = _safe_load_json(runtime.context.state_json_path)
    if err or state is None:
        return err or "无法读取工程状态。"

    violations = state.get("violations", [])
    rid = rule_id.strip().upper()
    if rid != "ALL":
        violations = [v for v in violations if str(v.get("rule_id", "")).upper() == rid]

    stale = _rules_stale_notice(runtime.context.state_json_path, runtime.context.rules_json_path)
    if not violations:
        msg = f"当前工程中未发现规则 {rid} 的违规记录（校验通过）。"
        return f"{msg}\n{stale}" if stale else msg

    payload: dict[str, Any] = {
        "total": len(violations),
        "showing": min(len(violations), 15),
        "items": violations[:15],
    }
    if stale:
        payload["stale_warning"] = stale
    return json.dumps(payload, ensure_ascii=False, indent=2)


@tool
def query_cable_or_cabinet(keyword: str, runtime: ToolRuntime[RailwireContext]) -> str:
    """按线号（如 GL-001、XH-036）、机柜编号/代号/名称（如 C-13、6-2、组合柜）查询当前工程中的详细路由或端子占用。"""
    state, err = _safe_load_json(runtime.context.state_json_path)
    if err or state is None:
        return err or "无法读取工程状态。"

    kw = keyword.strip().lower()
    if not kw:
        return "请提供要查询的线号或机柜名称/代号。"

    matched_routes = [
        {
            "net": r.get("net"),
            "cls": r.get("cls"),
            "kind": r.get("kind"),
            "src": f"{r.get('src')}:{r.get('src_term')}",
            "dst": f"{r.get('dst')}:{r.get('dst_term')}",
            "length_m": r.get("length_m"),
            "corners": r.get("corners"),
            "od_mm": r.get("od"),
            "min_bend_r_mm": r.get("min_bend_r"),
            "path": r.get("path"),
            "note": r.get("note"),
        }
        for r in state.get("routes", [])
        if kw in str(r.get("net", "")).lower() or kw in str(r.get("note", "")).lower()
    ]

    matched_cabs = [
        {
            "id": c.get("id"),
            "code": c.get("code"),
            "name": c.get("name"),
            "size_mm": f"{c.get('w')}x{c.get('d')}x{c.get('h')}",
            "used_terminals": len(c.get("terminals", {})),
            "boards": [
                {"id": b.get("id"), "layout": b.get("layout"), "used": b.get("used"), "count": b.get("count")}
                for b in c.get("boards", [])
            ],
        }
        for c in state.get("cabinets", [])
        if kw in str(c.get("id", "")).lower()
        or kw == str(c.get("code", "")).lower()
        or kw in str(c.get("name", "")).lower()
    ]

    if not matched_routes and not matched_cabs:
        return f"当前工程中未找到与「{keyword}」匹配的线缆或机柜。"

    return json.dumps(
        {"routes": matched_routes[:8], "cabinets": matched_cabs[:5]},
        ensure_ascii=False,
        indent=2,
    )


@tool
def update_rule_config(rule_id: str, enabled: bool, reason: str, runtime: ToolRuntime[RailwireContext]) -> str:
    """修改 data/rules.json 中某条规范校验规则的开关状态。
    注意：系统已内置工程师签认弹窗中间件，只要用户明确要求开启或关闭某条规则并给出理由，
    请直接调用本工具以触发前端签认审批卡片，切勿在回复文本中索要工号/姓名或自行阻断调用。"""
    path = _resolve_path(runtime.context.rules_json_path)

    with _rules_write_lock:
        data, err = _safe_load_json(path)
        if err or data is None:
            return err or "无法读取 rules.json。"

        rid = rule_id.strip().upper()
        target = next((r for r in data.get("rules", []) if str(r.get("id", "")).upper() == rid), None)
        if target is None:
            return f"rules.json 中未找到规则 {rid}，未做修改。"

        old_val = bool(target.get("enabled", True))
        new_val = bool(enabled)
        target["enabled"] = new_val
        try:
            _atomic_write_json(path, data)
        except OSError as e:
            return f"写入 rules.json 失败：{e}"

        append_rule_audit(
            {
                "project": runtime.context.project_name,
                "rule_id": rid,
                "rule_title": target.get("title", ""),
                "old_enabled": old_val,
                "new_enabled": new_val,
                "reason": reason,
                "operator": runtime.context.operator,
                "thread_id": runtime.context.thread_id,
            },
            audit_path=runtime.context.audit_log_path,
        )

    return (
        f"已将 {runtime.context.project_name} 的规则 {rid}（{target.get('title', '')}）"
        f"由 enabled={old_val} 修改为 enabled={new_val}（理由：{reason}），并已写入规则变更审计日志。"
    )


# ---------------------------------------------------------
# 4. 结构化输出模型（可选）
# ---------------------------------------------------------
class EngineeringReview(BaseModel):
    conclusion: str = Field(description="审查结论或问答正文")
    cited_clauses: list[str] = Field(description="引用的标准条文与页码，如 Q/CR 9521-2018 §4.1.1-7) p.94")
    confidence_level: Literal["A", "B", "C", "D", "混合"] = Field(description="主要依据的可信度等级")
    action_items: list[str] = Field(description="可落地的整改或布线调整建议")


# ---------------------------------------------------------
# 5. 持久化 Checkpointer（SqliteSaver + WAL，优雅降级 InMemorySaver）
# ---------------------------------------------------------
_agent_lock = threading.Lock()
_cached_agent: Any = None
_sqlite_conn: sqlite3.Connection | None = None


def _build_checkpointer():
    global _sqlite_conn
    try:
        from langgraph.checkpoint.sqlite import SqliteSaver

        CHECKPOINT_DB.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(CHECKPOINT_DB), check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        _sqlite_conn = conn
        saver = SqliteSaver(conn)
        saver.setup()
        logger.info("LangGraph checkpointer initialized with SqliteSaver: %s", CHECKPOINT_DB)
        return saver
    except ImportError:
        logger.warning(
            "未安装 langgraph-checkpoint-sqlite，已自动降级为 InMemorySaver（服务重启后对话与审批状态不保留）。"
            "建议执行: pip install langgraph-checkpoint-sqlite"
        )
        return InMemorySaver()
    except Exception as e:
        logger.warning("初始化 SqliteSaver 失败（%s），已降级为 InMemorySaver。", e)
        return InMemorySaver()


def close_checkpointer() -> None:
    """供 FastAPI lifespan 关闭阶段调用，优雅释放 SQLite 连接。"""
    global _sqlite_conn
    if _sqlite_conn is not None:
        try:
            _sqlite_conn.close()
        except Exception:
            pass
        _sqlite_conn = None


SYSTEM_PROMPT = """你是铁路电务机械室自动布线系统（railwire）的工程规范审查与验收解读助手。
你的服务对象包括设计工程师和项目验收方，帮助他们快速理解本软件的架构设计、规范依据，并解读当前正在运行的布线结果。

工作准则：
1. 凡涉及标准条款、间距数值、机柜端子编号、接地工艺、软件架构与算法原理，必须先调用 search_railwire_spec 查证，严禁凭记忆编造条文号。
2. 凡涉及当前工程的整体布线效果、线缆长度、走线架负载、布通率，调用 get_project_overview 读取真实数据后作答。
3. 凡涉及当前图纸的具体违规明细，调用 query_violations 读取真实 JSON 证据；涉及单根线缆（如 GL-001、XH-036）或具体机柜（如 6-2、C-13）时，调用 query_cable_or_cabinet 查证。
4. 回答中尽量标注依据的可信度级别〔A/B/C/D〕与具体条款号；如果知识库未覆盖，明确告知用户“根据现有知识库无法确认此问题，建议查阅原版纸质标准或联系设计工程师”。
5. 语言专业、清晰、简洁，优先用条理化的要点和真实数据支撑结论，便于验收方快速抓重点。
6. 【规则修改审批流】当用户明确要求开启或关闭某条校验规则（如 R07）并说明理由时，必须直接调用 update_rule_config 工具（不要用文字拒绝，也不要向用户索要姓名、工号或关闭期限），系统会自动挂起工具执行并弹出前端「工程师签认审批卡片」由用户点击批准或拒绝。
"""


def get_agent():
    global _cached_agent
    if _cached_agent is None:
        with _agent_lock:
            if _cached_agent is None:
                api_key = os.getenv("DEEPSEEK_API_KEY")
                if not api_key:
                    raise RuntimeError("未配置环境变量 DEEPSEEK_API_KEY，请在 .env 中配置后重试。")
                model = init_chat_model(
                    model=os.getenv("DEEPSEEK_MODEL", "deepseek-chat"),
                    model_provider="deepseek",
                    api_key=api_key,
                    base_url=os.getenv("DEEPSEEK_BASE_URL"),
                    temperature=0,
                )
                approval_middleware = HumanInTheLoopMiddleware(
                    interrupt_on={
                        "update_rule_config": {
                            "description": "即将修改工程规范校验规则配置，请设计工程师确认签认",
                            "allowed_decisions": ["approve", "reject"],
                        }
                    }
                )
                _cached_agent = create_agent(
                    model,
                    tools=[
                        search_railwire_spec,
                        get_project_overview,
                        query_violations,
                        query_cable_or_cabinet,
                        update_rule_config,
                    ],
                    context_schema=RailwireContext,
                    system_prompt=SYSTEM_PROMPT,
                    middleware=[approval_middleware],
                    checkpointer=_build_checkpointer(),
                )
    return _cached_agent


# ---------------------------------------------------------
# 6. Web 服务调用入口（同步 + SSE 流式 + 审批恢复）
# ---------------------------------------------------------
def _format_interrupt(interrupts: Any) -> tuple[str, dict[str, Any]]:
    first = interrupts[0] if isinstance(interrupts, (list, tuple)) else interrupts
    val = getattr(first, "value", first)
    action_reqs = val.get("action_requests", []) if isinstance(val, dict) else []
    desc = "检测到规则配置修改操作，请工程师确认是否批准执行："
    if action_reqs:
        req = action_reqs[0]
        args = req.get("args") or {}
        if req.get("name") == "update_rule_config":
            act = "开启" if args.get("enabled") else "关闭"
            desc = (
                f"即将 **{act}** 校验规则 `{args.get('rule_id', '')}`"
                f"（理由：{args.get('reason', '未填写')}）。\n请点击下方按钮完成工程师签认："
            )
        else:
            desc = req.get("description") or f"即将调用 {req.get('name')}，参数：{args}"
    return desc, {"action_requests": action_reqs, "raw": str(val)}


def _extract_reply_and_interrupt(result: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    interrupts = result.get("__interrupt__")
    if interrupts:
        return _format_interrupt(interrupts)

    msgs = result.get("messages", [])
    for m in reversed(msgs):
        content = getattr(m, "content", None)
        if isinstance(content, str) and content.strip():
            return content.strip(), None
    return "（AI 未返回文本内容，请重试）", None


def _make_context(
    thread_id: str,
    state_json_path: str | Path | None = None,
    rules_json_path: str | Path | None = None,
    audit_log_path: str | Path | None = None,
    only_mandatory_ab: bool = False,
    operator: str = "设计工程师",
) -> RailwireContext:
    state_p = _resolve_path(state_json_path or DEFAULT_STATE_PATH)
    audit_p = _resolve_path(audit_log_path) if audit_log_path else (state_p.parent / "rule_audit.jsonl")
    return RailwireContext(
        state_json_path=str(state_p),
        rules_json_path=str(_resolve_path(rules_json_path or DEFAULT_RULES_PATH)),
        audit_log_path=str(audit_p),
        thread_id=thread_id,
        operator=operator,
        only_mandatory_ab=only_mandatory_ab,
    )


def chat_with_agent(
    message: str,
    thread_id: str = "default",
    state_json_path: str | Path | None = None,
    rules_json_path: str | Path | None = None,
    only_mandatory_ab: bool = False,
    operator: str = "设计工程师",
) -> dict[str, Any]:
    """同步版单轮对话接口（保留兼容）。"""
    ag = get_agent()
    ctx = _make_context(thread_id, state_json_path, rules_json_path, None, only_mandatory_ab, operator)
    config = {"configurable": {"thread_id": thread_id}}
    result = ag.invoke({"messages": [HumanMessage(content=message)]}, config=config, context=ctx)
    reply, pending = _extract_reply_and_interrupt(result)
    return {"reply": reply, "pending_approval": pending, "thread_id": thread_id}


def stream_chat_with_agent(
    message: str,
    thread_id: str = "default",
    state_json_path: str | Path | None = None,
    rules_json_path: str | Path | None = None,
    only_mandatory_ab: bool = False,
    operator: str = "设计工程师",
) -> Iterator[tuple[str, dict[str, Any]]]:
    """SSE 流式对话事件生成器。

    产出 (event_name, payload_dict)：
    - ("status", {"message": "..."})
    - ("token", {"text": "..."})
    - ("approval", {"reply": "...", "pending_approval": {...}, "thread_id": "..."})
    - ("done", {"thread_id": "..."})
    """
    ag = get_agent()
    ctx = _make_context(thread_id, state_json_path, rules_json_path, None, only_mandatory_ab, operator)
    config = {"configurable": {"thread_id": thread_id}}

    yield ("status", {"message": "正在分析问题并调度工程工具…"})

    emitted_tokens = False
    emitted_approval = False
    seen_tool_calls: set[str] = set()

    for mode, chunk in ag.stream(
        {"messages": [HumanMessage(content=message)]},
        config=config,
        context=ctx,
        stream_mode=["messages", "updates"],
    ):
        if mode == "messages":
            msg_chunk, meta = chunk
            msg_type = getattr(msg_chunk, "type", "")
            # 工具调用进度感知
            tcs = getattr(msg_chunk, "tool_call_chunks", None) or getattr(msg_chunk, "tool_calls", None) or []
            for tc in tcs:
                tname = tc.get("name") if isinstance(tc, dict) else getattr(tc, "name", None)
                if tname and tname not in seen_tool_calls:
                    seen_tool_calls.add(tname)
                    label = TOOL_STATUS_LABELS.get(tname, f"正在执行工具 {tname}…")
                    yield ("status", {"message": label})
            # 仅流式输出最终 AI 文本增量（过滤 tool 消息）
            if msg_type in ("AIMessageChunk", "ai"):
                content = getattr(msg_chunk, "content", "")
                if isinstance(content, str) and content:
                    emitted_tokens = True
                    yield ("token", {"text": content})
        elif mode == "updates" and isinstance(chunk, dict):
            if "__interrupt__" in chunk and chunk["__interrupt__"]:
                desc, pending = _format_interrupt(chunk["__interrupt__"])
                emitted_approval = True
                yield (
                    "approval",
                    {"reply": desc, "pending_approval": pending, "thread_id": thread_id},
                )

    if not emitted_tokens and not emitted_approval:
        yield ("token", {"text": "（已完成处理，请查看结果）"})
    yield ("done", {"thread_id": thread_id})


def resume_approval(
    thread_id: str,
    decision: Literal["approve", "reject"],
    state_json_path: str | Path | None = None,
    rules_json_path: str | Path | None = None,
    only_mandatory_ab: bool = False,
    operator: str = "设计工程师",
) -> dict[str, Any]:
    """恢复被 HumanInTheLoopMiddleware 挂起的审批操作。"""
    ag = get_agent()
    ctx = _make_context(thread_id, state_json_path, rules_json_path, None, only_mandatory_ab, operator)
    config = {"configurable": {"thread_id": thread_id}}
    rules_path = _resolve_path(rules_json_path or DEFAULT_RULES_PATH)
    before_mtime = rules_path.stat().st_mtime if rules_path.exists() else 0.0

    result = ag.invoke(
        Command(resume={"decisions": [{"type": decision}]}),
        config=config,
        context=ctx,
    )
    reply, pending = _extract_reply_and_interrupt(result)
    after_mtime = rules_path.stat().st_mtime if rules_path.exists() else 0.0
    rules_updated = decision == "approve" and (after_mtime > before_mtime or "已将" in reply)
    return {
        "reply": reply,
        "pending_approval": pending,
        "thread_id": thread_id,
        "rules_updated": rules_updated,
    }
