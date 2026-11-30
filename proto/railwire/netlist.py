"""线缆网表：Excel 配线表 / 电路图 DXF 两种输入，以及示例网表生成。

端子写法（柜内键）：
  侧面端子  {板号}{列:02d}-{行:02d}   例 104-12（1 板 04 列 12 行）、201-03
  零层端子  D{板号}-{序号}            例 D1-5、D1-17（17/18 为排流线专用）
  电源端子  P{板号}-{柱号}            例 P1-1
也接受完整编号（C-12-104-12）与旧写法（Z5 / A01）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .model import CLS_NAME, Net, Project, Terminal

CLS_MAP = {
    "电源": "power", "power": "power", "220v": "power", "24v": "power", "110v": "power", "kf": "power",
    "信号": "signal", "signal": "signal", "控制": "signal", "联锁": "signal",
    "通信": "comm", "comm": "comm", "网络": "comm", "rs485": "comm", "监测": "comm", "ctc": "comm",
    "接地": "ground", "ground": "ground", "pe": "ground", "排流": "ground",
}

COL_ALIASES = {
    "src_cab": ["起点设备", "起点柜", "源设备", "from_cab", "src", "设备1"],
    "src_term": ["起点端子", "源端子", "from_term", "端子1"],
    "dst_cab": ["终点设备", "终点柜", "目标设备", "to_cab", "dst", "设备2"],
    "dst_term": ["终点端子", "目标端子", "to_term", "端子2"],
    "cls": ["线类", "类型", "线缆类型", "class", "cls"],
    "core": ["线径", "截面", "单芯截面", "mm2", "core"],
    "cores": ["芯数", "根数", "cores"],
    "shield": ["屏蔽", "shield", "屏蔽层"],
    "note": ["备注", "说明", "note"],
    "kind": ["用途", "类别", "kind"],
}


@dataclass
class NetlistResult:
    nets: list[Net] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    source: str = ""


def _norm(s: Any) -> str:
    return str(s).strip().replace(" ", "").lower()


def _find_col(header: list[str], key: str) -> int | None:
    for i, h in enumerate(header):
        hn = _norm(h)
        for a in COL_ALIASES[key]:
            if _norm(a) == hn or _norm(a) in hn:
                return i
    return None


def _to_class(v: Any) -> str | None:
    s = _norm(v)
    if not s:
        return None
    if s in CLS_MAP:
        return CLS_MAP[s]
    for k, cls in CLS_MAP.items():
        if k in s:
            return cls
    return None


def _to_float(v: Any, default: float) -> float:
    try:
        return float(str(v).strip())
    except Exception:
        return default


def _to_bool(v: Any) -> bool:
    return _norm(v) in {"是", "y", "yes", "true", "1", "屏蔽", "有"}


def _to_kind(v: Any) -> str:
    s = _norm(v)
    if "环" in s or "ring" in s:
        return "ring"
    if "排流" in s or "drain" in s:
        return "drain"
    return "normal"


# ---------------------------------------------------------------- Excel

def read_excel_netlist(path: str | Path, project: Project) -> NetlistResult:
    from openpyxl import load_workbook

    res = NetlistResult(source=f"excel:{Path(path).name}")
    wb = load_workbook(path, data_only=True)
    ws = wb.active

    rows = list(ws.iter_rows(values_only=True))
    header_idx = None
    for i, row in enumerate(rows[:10]):
        cells = [str(c) if c is not None else "" for c in row]
        if _find_col(cells, "src_cab") is not None and _find_col(cells, "dst_cab") is not None:
            header_idx = i
            break
    if header_idx is None:
        res.issues.append("Excel 中找不到表头（需要「起点设备」与「终点设备」两列）")
        return res

    header = [str(c) if c is not None else "" for c in rows[header_idx]]
    idx = {k: _find_col(header, k) for k in COL_ALIASES}

    seq = 0
    for r, row in enumerate(rows[header_idx + 1:], start=header_idx + 2):
        if row is None or all(c is None for c in row):
            continue

        def cell(key: str) -> Any:
            i = idx[key]
            return row[i] if i is not None and i < len(row) else None

        src_raw, dst_raw = cell("src_cab"), cell("dst_cab")
        if src_raw is None or dst_raw is None:
            continue
        src_cab = project.resolve_cabinet(str(src_raw))
        dst_cab = project.resolve_cabinet(str(dst_raw))
        if src_cab is None:
            res.issues.append(f"第{r}行：起点设备「{src_raw}」无法匹配到柜体")
            continue
        if dst_cab is None:
            res.issues.append(f"第{r}行：终点设备「{dst_raw}」无法匹配到柜体")
            continue
        st = src_cab.terminal(str(cell("src_term") or ""))
        dt = dst_cab.terminal(str(cell("dst_term") or ""))
        if st is None:
            res.issues.append(f"第{r}行：{src_cab.id} 无端子「{cell('src_term')}」")
            continue
        if dt is None:
            res.issues.append(f"第{r}行：{dst_cab.id} 无端子「{cell('dst_term')}」")
            continue
        cls = _to_class(cell("cls")) or "signal"
        seq += 1
        res.nets.append(Net(
            id=f"W{seq:04d}", src_cab=src_cab.id, src_term=st.key,
            dst_cab=dst_cab.id, dst_term=dt.key, cls=cls,
            core_mm2=_to_float(cell("core"), 1.0),
            cores=max(1, int(_to_float(cell("cores"), 1))),
            shielded=_to_bool(cell("shield")),
            note=str(cell("note") or ""), kind=_to_kind(cell("kind")),
        ))
    return res


# ---------------------------------------------------------------- 电路图 DXF

def read_circuit_dxf(path: str | Path, project: Project,
                     wire_layer: str = "SIG-WIRE",
                     text_layer: str = "SIG-WIRE-TXT",
                     snap_tol: float = 800.0) -> NetlistResult:
    import ezdxf

    res = NetlistResult(source=f"dxf:{Path(path).name}")
    doc = ezdxf.readfile(str(path))
    msp = doc.modelspace()

    def nearest_cab(p) -> str | None:
        best = (None, float("inf"))
        for cab in project.cabinets.values():
            d = ((p[0] - cab.cx) ** 2 + (p[1] - cab.cy) ** 2) ** 0.5
            if d < best[1]:
                best = (cab.id, d)
        return best[0] if best[1] <= snap_tol else None

    def xdata_ends(entity) -> tuple[str | None, str | None]:
        if not entity.has_xdata("RAILWIRE"):
            return None, None
        frm = to = None
        for tag in entity.get_xdata("RAILWIRE"):
            v = str(tag[1])
            if v.upper().startswith("FROM:"):
                frm = v.split(":", 1)[1].strip()
            elif v.upper().startswith("TO:"):
                to = v.split(":", 1)[1].strip()
        return frm, to

    def text_ends(s: str) -> tuple[str | None, str | None]:
        m = re.match(r"\s*([A-Za-z0-9\-]+[:/][A-Za-z0-9\-]+)\s*(?:>|->|—)\s*([A-Za-z0-9\-]+[:/][A-Za-z0-9\-]+)", s)
        return (m.group(1), m.group(2)) if m else (None, None)

    texts: list[tuple[tuple[float, float], str]] = []
    text_ents = []
    for kind in ("TEXT", "MTEXT"):
        text_ents.extend(msp.query(f'{kind}[layer=="{text_layer}"]'))
    for e in text_ents:
        try:
            p = e.dxf.insert
            texts.append(((p.x, p.y), e.plain_text() if e.dxftype() == "MTEXT" else e.dxf.text))
        except Exception:
            continue

    seq = 0
    wire_ents = []
    for kind in ("LINE", "LWPOLYLINE", "POLYLINE"):
        wire_ents.extend(msp.query(f'{kind}[layer=="{wire_layer}"]'))
    for e in wire_ents:
        pts: list[tuple[float, float]] = []
        if e.dxftype() == "LINE":
            pts = [(e.dxf.start.x, e.dxf.start.y), (e.dxf.end.x, e.dxf.end.y)]
        elif e.dxftype() == "LWPOLYLINE":
            pts = [(p[0], p[1]) for p in e.get_points("xy")]
        else:
            pts = [(v.dxf.location.x, v.dxf.location.y) for v in e.vertices]
        if len(pts) < 2:
            continue

        frm, to = xdata_ends(e)
        if frm is None:
            mid = ((pts[0][0] + pts[-1][0]) / 2, (pts[0][1] + pts[-1][1]) / 2)
            cand = min(texts, key=lambda t: (t[0][0] - mid[0]) ** 2 + (t[0][1] - mid[1]) ** 2, default=None)
            if cand is not None:
                frm, to = text_ends(cand[1])

        if frm is None or to is None:
            a, b = nearest_cab(pts[0]), nearest_cab(pts[-1])
            if not a or not b:
                res.issues.append(f"连线 {e.dxf.handle}：端点无法吸附到柜体，已跳过")
                continue
            ca, cb = project.cabinets[a], project.cabinets[b]
            # 兜底：取两柜第一个空闲侧面端子，明确告警
            res.issues.append(f"连线 {e.dxf.handle}：无 FROM/TO 标注，按最近柜体 {a}→{b} 兜底，端子需人工确认")
            seq += 1
            res.nets.append(Net(id=f"X{seq:04d}", src_cab=a, src_term="101-01",
                                dst_cab=b, dst_term="101-01", cls="signal", note="兜底：端子未确认"))
            continue

        def split(ref: str) -> tuple[str, str] | None:
            ref = ref.strip()
            for sep in (":", "/"):
                if sep in ref:
                    cab_ref, term = ref.split(sep, 1)
                    cab = project.resolve_cabinet(cab_ref)
                    if cab is not None:
                        return cab.id, term
            return None

        s, d = split(frm), split(to)
        if not s or not d:
            res.issues.append(f"连线 {e.dxf.handle}：FROM/TO「{frm}」/「{to}」无法解析为柜体:端子")
            continue
        sc, dc = project.cabinets[s[0]], project.cabinets[d[0]]
        st, dt = sc.terminal(s[1]), dc.terminal(d[1])
        if not st or not dt:
            res.issues.append(f"连线 {e.dxf.handle}：端子 {frm}/{to} 在柜体模型中不存在")
            continue
        seq += 1
        res.nets.append(Net(id=f"X{seq:04d}", src_cab=sc.id, src_term=st.key,
                            dst_cab=dc.id, dst_term=dt.key, cls="signal",
                            note="来自电路图 DXF"))
    return res


# ---------------------------------------------------------------- 示例网表

def generate_sample(project: Project) -> list[Net]:
    """典型车站室内配线：电源、电源环连、信号、通信、接地、排流线。"""
    nets: list[Net] = []
    seq = 0

    def add(src: str, st: str, dst: str, dt: str, cls: str, core: float, cores: int,
            shielded: bool = False, note: str = "", kind: str = "normal") -> None:
        nonlocal seq
        seq += 1
        nets.append(Net(id=f"W{seq:04d}", src_cab=src, src_term=st, dst_cab=dst, dst_term=dt,
                        cls=cls, core_mm2=core, cores=cores, shielded=shielded,
                        note=note, kind=kind))

    cabs = list(project.cabinets.values())
    pwr = next((c for c in cabs if c.name == "智能电源屏"), None)
    gnd = next((c for c in cabs if c.name == "接地汇集排"), None)
    targets = [c for c in cabs
               if c.name not in ("智能电源屏", "接地汇集排", "控制台")
               and "D1" in c.boards and "101-01" in c.terminals]

    # 电源：电源屏零层 → 各柜零层 D1-1 / D1-2（-KF / +KF）
    if pwr:
        for i, cab in enumerate(targets):
            src_term = f"D1-{(i % 12) + 1}"
            add(pwr.id, src_term, cab.id, "D1-1", "power", 2.5, 2, note="-KF 控制电源")
            add(pwr.id, src_term, cab.id, "D1-2", "power", 2.5, 2, note="+KF 控制电源")

    # 电源环连：同一排相邻柜同名电源端子串接（成环）
    for row in ([c for c in targets if c.y > 3000], [c for c in targets if c.y <= 3000]):
        row.sort(key=lambda c: c.x)
        for a, b in zip(row, row[1:] + row[:1]):  # 首尾相接，形成真正的环网
            add(a.id, "D1-1", b.id, "D1-1", "power", 2.5, 2, note="电源环连（柜间串接）", kind="ring")
            add(a.id, "D1-2", b.id, "D1-2", "power", 2.5, 2, note="电源环连（柜间串接）", kind="ring")

    # 信号：组合柜 → 分线柜（室外电缆芯线，屏蔽）
    fxj = [c.id for c in cabs if c.name == "分线柜"]
    if fxj:
        for i, cab in enumerate(c for c in cabs if c.name == "组合柜"):
            target = fxj[i % len(fxj)]
            for k in range(1, 7):
                add(cab.id, f"101-{k:02d}", target, f"1{i + 1:02d}-{k:02d}", "signal", 1.0, 4,
                    shielded=True, note=f"室外电缆芯线 {k}（联锁）")

    # 信号：联锁 → 执行柜
    ls = next((c.id for c in cabs if c.name == "计算机联锁柜"), None)
    if ls:
        j = 0
        for cab in cabs:
            if cab.name in ("组合柜", "区间组合柜", "站内综合柜"):
                j += 1
                for k in range(1, 4):
                    add(ls, f"201-{(j - 1) * 3 + k:02d}", cab.id, f"102-{k:02d}", "signal", 1.0, 2,
                        note="联锁驱动/采集")

    # 信号：移频/电码化/区间柜 → 分线柜
    if fxj:
        idx = 0
        for name in ("站内移频柜", "站内电码化柜", "区间移频柜", "区间综合柜"):
            for cab in (c for c in cabs if c.name == name):
                for k in range(1, 4):
                    idx += 1
                    add(cab.id, f"101-{k:02d}", fxj[0], f"103-{idx:02d}", "signal", 1.0, 4,
                        shielded=True, note="轨道电路/电码化")

    # 通信：联锁 → 监测 / TDCS
    if ls:
        for name, n in (("微机监测柜", 4), ("TDCS/CTC柜", 2)):
            for cab in (c for c in cabs if c.name == name):
                for k in range(1, n + 1):
                    add(ls, f"202-{k:02d}", cab.id, f"101-{k:02d}", "comm", 0.5, 2, note="监测/远动通道")

    # 接地：各柜 → 接地汇集排
    if gnd:
        for i, cab in enumerate(c for c in cabs if c.name != "接地汇集排" and "D1-3" in c.terminals):
            src = "D2-1" if cab.name == "智能电源屏" else "D1-3"
            add(cab.id, src, gnd.id, f"D1-{(i % 10) + 1}", "ground", 16.0, 1, note="保护接地")

    # 排流线：有屏蔽线的柜 → 接地汇集排（D1-17 为排流线专用端子）
    if gnd:
        holders = {n.src_cab for n in nets if n.shielded} | {n.dst_cab for n in nets if n.shielded}
        for i, cid in enumerate(sorted(holders)):
            if "D1-17" in project.cabinets[cid].terminals:
                add(cid, "D1-17", gnd.id, f"D1-{(i % 8) + 1}", "ground", 4.0, 1,
                    note="屏蔽层排流线（串接至 DLE）", kind="drain")
    return nets
