"""铁路电务机械室自动布线系统（railwire）AI 工程助手模块。

功能：
1. 多文件结构化 RAG 检索：自动加载 jxsknowledge.md、knowledge.md 以及 data/knowledge/*.md。
   - 将文件名与章节标题直接注入 page_content，大幅提升向量召回率与来源可追溯性。
   - 按所有知识库文件的联合 MD5 缓存 FAISS 索引到 .cache/faiss_kb，增删改文件时自动重建。
2. 实时读取当前运行工程的 out/state.json，支持整体布线结果解读、违规明细查询、单根线缆/机柜溯源分析。
3. 支持受人工审批中间件（HumanInTheLoopMiddleware）保护的 rules.json 规则开关修改。
4. 提供可直接接入 railwire/server.py 的会话接口：chat_with_agent()、resume_approval()、reload_retriever()。
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Sequence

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

# ---------------------------------------------------------
# 0. 动态路径解析（支持多知识库文件，不受工作目录 cwd 影响）
# ---------------------------------------------------------
_HERE = Path(__file__).resolve().parent
PROJECT_ROOT = _HERE.parent if (_HERE.parent / "data").exists() else _HERE
CACHE_DIR = PROJECT_ROOT / ".cache" / "faiss_kb"
DEFAULT_STATE_PATH = PROJECT_ROOT / "out" / "state.json"
DEFAULT_RULES_PATH = PROJECT_ROOT / "data" / "rules.json"

# 默认自动扫描的知识库文件名
DEFAULT_KB_NAMES = ("jxsknowledge.md", "knowledge.md")


def resolve_kb_paths(md_paths: str | Path | Sequence[str | Path] | None = None) -> list[Path]:
    """动态定位所有可用的 Markdown 知识库文件（去重并排序）。

    查找优先级：
    1. 函数显式传入的 md_paths（支持单个路径或路径列表）；
    2. 环境变量 RAILWIRE_KB_PATHS（逗号或分号分隔）或 RAILWIRE_KB_PATH；
    3. 自动发现：
       - proto/data/knowledge/*.md（推荐：以后新增任意 .md 直接丢进此目录即可）
       - proto/data/、proto/、proto/railwire/、当前工作目录下的 jxsknowledge.md 与 knowledge.md
    """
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

        # 扫描专用知识库目录 data/knowledge/*.md
        kb_dir = PROJECT_ROOT / "data" / "knowledge"
        if kb_dir.is_dir():
            for md in sorted(kb_dir.glob("*.md")):
                _add(md)

        # 扫描常见位置的默认知识库文件（jxsknowledge.md、knowledge.md）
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
    """计算所有知识库文件（文件名 + 内容）的联合 MD5，任一文件增删改均触发缓存重建。"""
    h = hashlib.md5()
    for p in sorted(paths, key=lambda x: str(x)):
        h.update(str(p).encode("utf-8"))
        h.update(b"\0")
        with p.open("rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        h.update(b"\0")
    return h.hexdigest()


def _safe_load_json(path: str | Path) -> tuple[dict[str, Any] | None, str | None]:
    """安全读取 JSON 文件，防止文件缺失、空文件或损坏导致 Agent 崩溃。"""
    p = Path(path)
    if not p.is_absolute():
        p = PROJECT_ROOT / p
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
    """构建或加载本地缓存的多文件 FAISS 向量检索器。"""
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
    """获取检索器；若磁盘上的知识库文件发生增删改，自动感知并热更新索引。"""
    global _cached_retriever, _cached_kb_hash
    kb_files = resolve_kb_paths()
    cur_hash = _combined_md5(kb_files)
    if _cached_retriever is None or _cached_kb_hash != cur_hash:
        with _retriever_lock:
            if _cached_retriever is None or _cached_kb_hash != cur_hash:
                _cached_retriever, _, _cached_kb_hash = build_retriever(kb_files)
    return _cached_retriever


def reload_retriever() -> list[Path]:
    """强制重建知识库向量索引，返回已加载的知识库文件列表。"""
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
    only_mandatory_ab: bool = False  # True 时提示只认 A/B 级强制条款


# ---------------------------------------------------------
# 3. 工程工具集：查规范 + 解读当前运行结果 + 查违规 + 查单线/机柜 + 改规则(需审批)
# ---------------------------------------------------------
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

    overview = {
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
    if not violations:
        return f"当前工程中未发现规则 {rid} 的违规记录（校验通过）。"
    return json.dumps(
        {"total": len(violations), "showing": min(len(violations), 15), "items": violations[:15]},
        ensure_ascii=False,
        indent=2,
    )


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
    """修改 data/rules.json 中某条规范校验规则的开关状态（高危写操作，需工程师签认后执行）。"""
    path = Path(runtime.context.rules_json_path)
    if not path.is_absolute():
        path = PROJECT_ROOT / path

    data, err = _safe_load_json(path)
    if err or data is None:
        return err or "无法读取 rules.json。"

    rid = rule_id.strip().upper()
    target = next((r for r in data.get("rules", []) if str(r.get("id", "")).upper() == rid), None)
    if target is None:
        return f"rules.json 中未找到规则 {rid}，未做修改。"

    old_val = target.get("enabled")
    target["enabled"] = bool(enabled)
    try:
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as e:
        return f"写入 rules.json 失败：{e}"

    return (
        f"已将 {runtime.context.project_name} 的规则 {rid}（{target.get('title', '')}）"
        f"由 enabled={old_val} 修改为 enabled={enabled}（理由：{reason}）。请点击页面「重新计算」使新规则生效。"
    )


# ---------------------------------------------------------
# 4. 结构化输出模型（可选，用于导出审图意见表）
# ---------------------------------------------------------
class EngineeringReview(BaseModel):
    conclusion: str = Field(description="审查结论或问答正文")
    cited_clauses: list[str] = Field(description="引用的标准条文与页码，如 Q/CR 9521-2018 §4.1.1-7) p.94")
    confidence_level: Literal["A", "B", "C", "D", "混合"] = Field(description="主要依据的可信度等级")
    action_items: list[str] = Field(description="可落地的整改或布线调整建议")


# ---------------------------------------------------------
# 5. 懒加载组装 Agent（带人工审批中间件 + 多轮记忆）
# ---------------------------------------------------------
SYSTEM_PROMPT = """你是铁路电务机械室自动布线系统（railwire）的工程规范审查与验收解读助手。
你的服务对象包括设计工程师和项目验收方，帮助他们快速理解本软件的架构设计、规范依据，并解读当前正在运行的布线结果。

工作准则：
1. 凡涉及标准条款、间距数值、机柜端子编号、接地工艺、软件架构与算法原理，必须先调用 search_railwire_spec 查证，严禁凭记忆编造条文号。
2. 凡涉及当前工程的整体布线效果、线缆长度、走线架负载、布通率，调用 get_project_overview 读取真实数据后作答。
3. 凡涉及当前图纸的具体违规明细，调用 query_violations 读取真实 JSON 证据；涉及单根线缆（如 GL-001、XH-036）或具体机柜（如 6-2、C-13）时，调用 query_cable_or_cabinet 查证。
4. 回答中尽量标注依据的可信度级别〔A/B/C/D〕与具体条款号；如果知识库未覆盖，明确告知用户“根据现有知识库无法确认此问题，建议查阅原版纸质标准或联系设计工程师”。
5. 语言专业、清晰、简洁，优先用条理化的要点和真实数据支撑结论，便于验收方快速抓重点。
"""

_agent_lock = threading.Lock()
_cached_agent: Any = None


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
                    checkpointer=InMemorySaver(),
                )
    return _cached_agent


# ---------------------------------------------------------
# 6. Web 服务调用入口（供 railwire/server.py 直接调用）
# ---------------------------------------------------------
def _extract_reply_and_interrupt(result: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    interrupts = result.get("__interrupt__")
    if interrupts:
        first = interrupts[0]
        val = getattr(first, "value", first)
        action_reqs = val.get("action_requests", []) if isinstance(val, dict) else []
        desc = "检测到高危写操作（修改规范规则配置），请确认是否批准执行："
        if action_reqs:
            req = action_reqs[0]
            desc = req.get("description") or f"即将调用 {req.get('name')}，参数：{req.get('args')}"
        return desc, {"action_requests": action_reqs, "raw": str(val)}

    msgs = result.get("messages", [])
    for m in reversed(msgs):
        content = getattr(m, "content", None)
        if isinstance(content, str) and content.strip():
            return content.strip(), None
    return "（AI 未返回文本内容，请重试）", None


def chat_with_agent(
    message: str,
    thread_id: str = "default",
    state_json_path: str | Path | None = None,
    rules_json_path: str | Path | None = None,
    only_mandatory_ab: bool = False,
) -> dict[str, Any]:
    """处理一轮前端 AI 对话请求。"""
    ag = get_agent()
    ctx = RailwireContext(
        state_json_path=str(state_json_path or DEFAULT_STATE_PATH),
        rules_json_path=str(rules_json_path or DEFAULT_RULES_PATH),
        only_mandatory_ab=only_mandatory_ab,
    )
    config = {"configurable": {"thread_id": thread_id}}
    result = ag.invoke(
        {"messages": [HumanMessage(content=message)]},
        config=config,
        context=ctx,
    )
    reply, pending = _extract_reply_and_interrupt(result)
    return {"reply": reply, "pending_approval": pending, "thread_id": thread_id}


def resume_approval(
    thread_id: str,
    decision: Literal["approve", "reject"],
    state_json_path: str | Path | None = None,
    rules_json_path: str | Path | None = None,
    only_mandatory_ab: bool = False,
) -> dict[str, Any]:
    """恢复被 HumanInTheLoopMiddleware 挂起的审批操作。"""
    ag = get_agent()
    ctx = RailwireContext(
        state_json_path=str(state_json_path or DEFAULT_STATE_PATH),
        rules_json_path=str(rules_json_path or DEFAULT_RULES_PATH),
        only_mandatory_ab=only_mandatory_ab,
    )
    config = {"configurable": {"thread_id": thread_id}}
    result = ag.invoke(
        Command(resume={"decisions": [{"type": decision}]}),
        config=config,
        context=ctx,
    )
    reply, pending = _extract_reply_and_interrupt(result)
    return {"reply": reply, "pending_approval": pending, "thread_id": thread_id}
