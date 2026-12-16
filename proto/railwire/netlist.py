"""线缆网表：Excel 配线表 / 电路图 DXF 两种输入，以及示例网表生成。

端子写法（柜内键，定长补零）：
  侧面端子  {板号}{列:02d}-{行:02d}   例 104-12（1 板 04 列 12 行）、201-03
  零层端子  D{板号}-{序号:02d}        例 D1-05、D1-17（17/18 为排流线专用）
  电源端子  P{板号}-{柱号:02d}        例 P1-01
也兼容完整编号（ZHG-01-104-12）、未补零写法（D1-5）与旧写法（Z5 / A01）。

线缆语义编号规则：
  DY-001  电源线      DYH-001 电源环连
  XH-001  信号线      TX-001  通信线
  GL-001  光缆/尾纤
  JD-001  保护接地    PL-001  屏蔽层排流线

支持 R18-R20 线缆二级子类扩展列（可选，向下兼容旧表）：
  子类(sub_cls) / 载频(carrier_freq) / 电缆号(cable_group) / 内屏蔽(inner_shielded) / 冗余组(redundancy_group)
"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from .model import CLS_NAME, SUB_CLS_NAME, Net, Project, Terminal

CLS_MAP = {
    "电源": "power", "power": "power", "220v": "power", "24v": "power", "110v": "power", "kf": "power",
    "光缆": "fiber", "光纤": "fiber", "尾纤": "fiber", "fiber": "fiber", "optical": "fiber", "光": "fiber",
    "信号": "signal", "signal": "signal", "控制": "signal", "联锁": "signal",
    "通信": "comm", "comm": "comm", "网络": "comm", "rs485": "comm", "监测": "comm", "ctc": "comm",
    "接地": "ground", "ground": "ground", "pe": "ground", "排流": "ground",
}

# 二级子类中英文别名映射（兼容直接填英文代码或中文业务简称）
SUB_CLS_MAP = {
    # ZPW-2000 移频
    "zpw_tx": "zpw_tx", "zpw发送": "zpw_tx", "zpw-2000发送": "zpw_tx", "移频发送": "zpw_tx", "发送": "zpw_tx", "fs": "zpw_tx",
    "zpw_rx": "zpw_rx", "zpw接收": "zpw_rx", "zpw-2000接收": "zpw_rx", "移频接收": "zpw_rx", "接收": "zpw_rx", "js": "zpw_rx",
    # 室外脏线 / 室内净线
    "outdoor_dirty": "outdoor_dirty", "室外脏线": "outdoor_dirty", "脏线": "outdoor_dirty", "未防雷": "outdoor_dirty", "室外引入": "outdoor_dirty",
    "indoor_clean": "indoor_clean", "室内净线": "indoor_clean", "净线": "indoor_clean", "已防雷": "indoor_clean",
    # 功率信号（等效强电）
    "switch_power": "switch_power", "道岔动作": "switch_power", "道岔强电": "switch_power", "道岔启动": "switch_power",
    "lamp_220v": "lamp_220v", "信号机点灯": "lamp_220v", "点灯": "lamp_220v", "点灯线": "lamp_220v",
    # 交直流电源
    "power_ac": "power_ac", "交流电源": "power_ac", "交流引入": "power_ac", "ac": "power_ac",
    "power_dc": "power_dc", "直流电源": "power_dc", "直流环连": "power_dc", "dc": "power_dc", "24v直流": "power_dc",
    # 接地细分
    "ground_protect": "ground_protect", "保护地": "ground_protect", "等电位地": "ground_protect", "保护接地": "ground_protect",
    "ground_shield": "ground_shield", "屏蔽地": "ground_shield", "排流地": "ground_shield", "屏蔽排流": "ground_shield",
    "ground_lightning": "ground_lightning", "防雷地": "ground_lightning", "防雷泄流地": "ground_lightning", "fle": "ground_lightning",
    # 特种弱电
    "balise_tail": "balise_tail", "应答器尾缆": "balise_tail", "应答器": "balise_tail", "leu": "balise_tail",
    "csm_monitor": "csm_monitor", "微机监测": "csm_monitor", "监测线": "csm_monitor", "csm": "csm_monitor",
    "coax_rf": "coax_rf", "同轴": "coax_rf", "射频": "coax_rf", "视频": "coax_rf", "rf": "coax_rf",
}

COL_ALIASES = {
    "net_id": ["线号", "缆号", "编号", "线缆编号", "net_id", "cable_id"],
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
    # ---- R18-R20 线缆子类扩展列（可选）----
    "sub_cls": ["子类", "线缆子类", "细分类型", "细分", "sub_cls", "subclass"],
    "carrier_freq": ["载频", "基准载频", "频率", "carrier_freq", "freq"],
    "cable_group": ["电缆号", "归属电缆", "缆组", "四线组", "cable_group"],
    "inner_shielded": ["内屏蔽", "内屏蔽电缆", "inner_shielded"],
    "redundancy_group": ["冗余组", "主备组", "双系组", "redundancy_group"],
}


@dataclass
class NetlistResult:
    nets: list[Net] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    source: str = ""
    file_stats: list[dict[str, Any]] = field(default_factory=list)


def net_prefix(cls: str, kind: str = "normal") -> str:
    """按线类与用途生成语义化线号前缀。"""
    if kind == "ring":
        return "DYH"
    if kind == "drain":
        return "PL"
    return {"power": "DY", "signal": "XH", "comm": "TX", "fiber": "GL", "ground": "JD"}.get(cls, "XL")


class _IdGen:
    def __init__(self) -> None:
        self._cnt: dict[str, int] = defaultdict(int)

    def next(self, cls: str, kind: str = "normal") -> str:
        pre = net_prefix(cls, kind)
        self._cnt[pre] += 1
        return f"{pre}-{self._cnt[pre]:03d}"


def _norm(s: Any) -> str:
    if s is None:
        return ""
    return str(s).strip().replace(" ", "").lower()


def _find_col(header: list[str], key: str) -> int | None:
    aliases = [_norm(a) for a in COL_ALIASES[key]]
    for i, h in enumerate(header):
        if _norm(h) in aliases:
            return i
    for i, h in enumerate(header):
        hn = _norm(h)
        if any(a in hn for a in aliases):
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


def _to_sub_cls(v: Any) -> str:
    s = _norm(v)
    if not s:
        return ""
    if s in SUB_CLS_NAME:
        return s
    if s in SUB_CLS_MAP:
        return SUB_CLS_MAP[s]
    for k, sub in SUB_CLS_MAP.items():
        if k in s:
            return sub
    return s


def _to_float(v: Any, default: float) -> float:
    try:
        return float(str(v).strip())
    except Exception:
        return default


def _to_bool(v: Any) -> bool:
    return _norm(v) in {"是", "y", "yes", "true", "1", "屏蔽", "内屏蔽", "有"}


def _to_kind(v: Any) -> str:
    s = _norm(v)
    if "环" in s or "ring" in s:
        return "ring"
    if "排流" in s or "drain" in s:
        return "drain"
    return "normal"


def _to_str(v: Any) -> str:
    if v is None:
        return ""
    s = str(v).strip()
    return "" if s.lower() == "none" else s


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

    idgen = _IdGen()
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
        kind = _to_kind(cell("kind"))
        raw_id = str(cell("net_id") or "").strip()
        nid = raw_id if (raw_id and not re.match(r"^W\d+$", raw_id, re.I)) else idgen.next(cls, kind)

        # 读取可选的子类细分字段（旧表无这些列时保持默认空值/False）
        sub_cls = _to_sub_cls(cell("sub_cls"))
        carrier_freq = _to_str(cell("carrier_freq"))
        if carrier_freq.endswith(".0"):
            carrier_freq = carrier_freq[:-2]
        cable_group = _to_str(cell("cable_group"))
        inner_shielded = _to_bool(cell("inner_shielded"))
        redundancy_group = _to_str(cell("redundancy_group"))

        res.nets.append(Net(
            id=nid, src_cab=src_cab.id, src_term=st.key,
            dst_cab=dst_cab.id, dst_term=dt.key, cls=cls,
            core_mm2=_to_float(cell("core"), 0.0 if cls == "fiber" else 1.0),
            cores=max(1, int(_to_float(cell("cores"), 2 if cls == "fiber" else 1))),
            shielded=_to_bool(cell("shield")) or inner_shielded,
            note=_to_str(cell("note")), kind=kind,
            sub_cls=sub_cls,
            carrier_freq=carrier_freq,
            cable_group=cable_group,
            inner_shielded=inner_shielded,
            redundancy_group=redundancy_group,
            source_file=Path(path).name,
        ))
    res.file_stats.append({"path": str(path), "name": Path(path).name, "count": len(res.nets)})
    return res



# ---------------------------------------------------------------- 设计院 CAD 配线图映射与解析（LDD29..LDD34）

# 按机柜规范前缀匹配（不受 cab.name 是否映射为标准模板名的影响）
_RACK_CODE_TO_PREFIX_IDX: dict[str, tuple[str, int]] = {
    "11": ("ZHG-", 0), "12": ("ZHG-", 1), "13": ("ZHG-", 2), "14": ("ZHG-", 3),
    "21": ("ZHG-", 4), "22": ("ZHG-", 5), "23": ("ZHG-", 6), "24": ("ZHG-", 7),
    "31": ("ZHG-", 8), "32": ("ZHG-", 9), "33": ("ZHG-", 10), "34": ("ZHG-", 11),
    "M1": ("DMH-", 0), "M2": ("DMH-", 1),
    "ZY1": ("QZG-", 0), "ZY2": ("QZG-", 1),
    "JK": ("JKG-", 0),
}


def _cabs_by_prefix(project: Project, prefixes: tuple[str, ...]) -> list[Any]:
    return sorted(
        [c for c in project.cabinets.values() if any(c.id.upper().startswith(p) for p in prefixes)],
        key=lambda c: c.id,
    )


def _resolve_design_cabinet(project: Project, code: str) -> Any | None:
    """将设计院配线图中的架号（如 11..34 / M1 / ZY1 / F1 / JKD）映射到当前工程机柜。"""
    c = code.strip().upper()
    if c in project.cabinets:
        return project.cabinets[c]
    if c in _RACK_CODE_TO_PREFIX_IDX:
        pre, idx = _RACK_CODE_TO_PREFIX_IDX[c]
        cands = _cabs_by_prefix(project, (pre,))
        if idx < len(cands):
            return cands[idx]
        if cands:
            return cands[idx % len(cands)]
    if c.startswith("F1"):
        cands = _cabs_by_prefix(project, ("FLF-", "FXG-"))
        return cands[0] if cands else None
    if c.startswith("JKD"):
        cands = _cabs_by_prefix(project, ("JKG-",))
        return cands[0] if cands else None
    return project.resolve_cabinet(c)


def _clean_dxf_text(s: str) -> str:
    s = s.replace("\\P", " ")
    s = re.sub(r"\\[A-Za-z][^;]*;", "", s)
    return s.replace("{", "").replace("}", "").strip()


def _parse_cad_wiring_tables(doc, path: str | Path, project: Project) -> NetlistResult:
    """自动识别并解析设计院 CAD 配线图（LDD29 / LDD30 / LDD31 / LDD32 / LDD33 / LDD34）。"""
    fname = Path(path).name
    res = NetlistResult(source=f"dxf:{fname}")
    msp = doc.modelspace()

    texts: list[tuple[float, float, str, str]] = []
    for e in msp.query("TEXT MTEXT"):
        try:
            p = e.dxf.insert
            raw_t = e.plain_text() if e.dxftype() == "MTEXT" else e.dxf.text
            t = _clean_dxf_text(str(raw_t or ""))
            if t:
                texts.append((float(p.x), float(p.y), t, e.dxf.layer))
        except Exception:
            continue

    all_joined = " ".join(t[2] for t in texts[:300]) + " " + " ".join(t[2] for t in texts[-100:])
    idgen = _IdGen()

    def _add_net(src_cab, src_term_ref: str, dst_cab, dst_term_ref: str, cls: str,
                 core_mm2: float = 1.0, cores: int = 2, shielded: bool = False,
                 note: str = "", kind: str = "normal", sub_cls: str = "") -> None:
        if src_cab is None or dst_cab is None or src_cab.id == dst_cab.id:
            return
        st = src_cab.ensure_terminal(src_term_ref) if hasattr(src_cab, "ensure_terminal") else src_cab.terminal(src_term_ref)
        dt = dst_cab.ensure_terminal(dst_term_ref) if hasattr(dst_cab, "ensure_terminal") else dst_cab.terminal(dst_term_ref)
        if st is None or dt is None:
            return
        res.nets.append(Net(
            id=idgen.next(cls, kind), src_cab=src_cab.id, src_term=st.key,
            dst_cab=dst_cab.id, dst_term=dt.key, cls=cls,
            core_mm2=core_mm2, cores=cores, shielded=shielded,
            note=note, kind=kind, sub_cls=sub_cls, source_file=fname,
        ))

    # 1) LDD31：组合内部配线表 -> 自动跳过（单柜内部配线不走机房走线架）
    if "内部配线" in fname or ("黄色电码化" in all_joined and "JKD-" not in all_joined and "F1-" not in all_joined):
        res.issues.append(f"{fname}：识别为单柜内部继电器配线表，已自动跳过（不经过机房走线架）")
        res.file_stats.append({"path": str(path), "name": fname, "count": 0})
        return res

    # 2) LDD29：接口柜配线图（JKD-1001..1009 / JKD-901..906 -> CBI & ZHG）
    jkd_hdrs = [t for t in texts if re.match(r"^JKD-\d+$", t[2])]
    if jkd_hdrs:
        jkg_cabs = _cabs_by_prefix(project, ("JKG-",))
        cbi_cabs = _cabs_by_prefix(project, ("CBI-",))
        for hx, hy, hname, _ in jkd_hdrs:
            blk_num = int(hname.split("-")[1])
            jkg = jkg_cabs[0] if (blk_num >= 1000 and jkg_cabs) else (jkg_cabs[1] if len(jkg_cabs) > 1 else (jkg_cabs[0] if jkg_cabs else None))
            board_id = max(1, blk_num % 100)
            cell_txts = [t for t in texts if (hx - 25 <= t[0] <= hx + 25) and (hy - 290 <= t[1] <= hy - 5)]
            dest_refs = [t for t in cell_txts if re.match(r"^[A-Z0-9]+-\d{3}-\d{1,2}$", t[2])]
            pio_refs = [t for t in cell_txts if re.match(r"^PIO-", t[2], re.I)]
            sig_names = [t for t in cell_txts if t not in dest_refs and t not in pio_refs
                         and not re.fullmatch(r"\d{1,2}", t[2]) and t[2] != "名称"]

            for dx, dy, dref, _ in dest_refs:
                side_col = 1 if dx < hx else 2
                row_idx = max(1, min(18, int(round((hy - 24.5 - dy) / 15.0)) + 1))
                jkg_term = f"{board_id}{side_col:02d}-{row_idx:02d}"
                sig = min(sig_names, key=lambda s: abs(s[0] - dx) + abs(s[1] - (dy + 10.0)), default=None)
                sig_lbl = sig[2] if sig and abs(sig[1] - (dy + 10.0)) < 6.0 else ""

                rack_code, bcol, brow = dref.split("-")
                dst_cab = _resolve_design_cabinet(project, rack_code)
                _add_net(jkg, jkg_term, dst_cab, f"{bcol}-{int(brow):02d}",
                         "signal", 1.0, 2, note=f"接口配线 {sig_lbl} ({hname})".strip(), sub_cls="indoor_clean")

            for px, py, pref, _ in pio_refs:
                side_col = 1 if px < hx else 2
                row_idx = max(1, min(18, int(round((hy - 19.5 - py) / 15.0)) + 1))
                jkg_term = f"{board_id}{side_col:02d}-{row_idx:02d}"
                m_pio = re.match(r"^PIO-I(\d+)-(\d+)$", pref, re.I)
                if m_pio and cbi_cabs:
                    cbi = cbi_cabs[(int(m_pio.group(1)) - 1) % len(cbi_cabs)]
                    cbi_term = f"101-{min(18, int(m_pio.group(2))):02d}"
                    _add_net(jkg, jkg_term, cbi, cbi_term,
                             "signal", 0.5, 2, note=f"联锁PIO总线 {pref} ({hname})", sub_cls="indoor_clean")

        res.file_stats.append({"path": str(path), "name": fname, "count": len(res.nets)})
        return res

    # 3) LDD30：室外防雷分线柜配线图（F1-1..F1-10 -> ZHG-01..12）
    f_hdrs = [t for t in texts if re.match(r"^F\d+-\d+$", t[2])]
    if f_hdrs:
        flf_cabs = _cabs_by_prefix(project, ("FLF-", "FXG-"))
        for hx, hy, hname, _ in f_hdrs:
            blk_idx = int(hname.split("-")[1])
            flf = flf_cabs[0] if (blk_idx <= 5 and flf_cabs) else (flf_cabs[-1] if flf_cabs else None)
            board_id = ((blk_idx - 1) % 5) + 1
            cell_txts = [t for t in texts if (hx - 260 <= t[0] <= hx + 260) and (hy - 115 <= t[1] <= hy - 5)]
            dest_refs = [t for t in cell_txts if re.match(r"^[A-Z0-9]+-\d{3}-\d{1,2}$", t[2])]
            sig_names = [t for t in cell_txts if t not in dest_refs and len(t[2]) >= 2 and not re.fullmatch(r"\d+", t[2])]

            for dx, dy, dref, _ in dest_refs:
                col_idx = max(1, min(12, int(round((dx - (hx - 240.0)) / 40.0)) + 1))
                row_idx = max(1, min(6, int(round((hy - 41.0 - dy) / 14.0)) + 1))
                flf_term = f"{board_id}{col_idx:02d}-{row_idx:02d}"
                sig = min(sig_names, key=lambda s: abs(s[0] - dx) + abs(s[1] - (dy + 7.0)), default=None)
                sig_lbl = sig[2] if sig and abs(sig[1] - (dy + 7.0)) < 5.0 else ""

                rack_code, bcol, brow = dref.split("-")
                dst_cab = _resolve_design_cabinet(project, rack_code)
                _add_net(flf, flf_term, dst_cab, f"{bcol}-{int(brow):02d}",
                         "signal", 1.0, 4, shielded=True,
                         note=f"分线柜室内净线 {sig_lbl} ({hname})".strip(), sub_cls="indoor_clean")

        res.file_stats.append({"path": str(path), "name": fname, "count": len(res.nets)})
        return res

    # 4) LDD32：组合柜间电源端子配线图（右侧母线矩阵 W22 接入点 -> 柜间电源环连）
    if "电源零层端子" in all_joined:
        rack_cols = [t for t in texts if 940 <= t[0] <= 1090 and 265 <= t[1] <= 275
                     and re.fullmatch(r"(1[1-4]|2[1-4]|3[1-3]|M[12]|ZY[12]|JK)", t[2])]
        term_rows = [t for t in texts if 920 <= t[0] <= 935 and 10 <= t[1] <= 270
                     and re.match(r"^D\d+-\d+$", t[2])]
        pwr_names = [t for t in texts if 885 <= t[0] <= 905 and 10 <= t[1] <= 270]
        dots = []
        for e in msp.query("INSERT"):
            ix, iy = float(e.dxf.insert.x), float(e.dxf.insert.y)
            if 940 <= ix <= 1090 and 10 <= iy <= 270:
                dots.append((ix, iy))

        for tx, ty, tkey, _ in term_rows:
            matched_cabs = []
            for rx, _, rcode, _ in sorted(rack_cols, key=lambda item: item[0]):
                if any(abs(dx - rx) <= 4.5 and abs(dy - ty) <= 2.2 for dx, dy in dots):
                    cab = _resolve_design_cabinet(project, rcode)
                    if cab and cab not in matched_cabs:
                        matched_cabs.append(cab)
            if len(matched_cabs) >= 2:
                pname_t = min(pwr_names, key=lambda p: abs(p[1] - (ty - 1.5)), default=None)
                pname = pname_t[2] if pname_t and abs(pname_t[1] - (ty - 1.5)) < 4.0 else tkey
                sub = "power_dc" if pname in ("KZ", "KF") else "power_ac"
                for a, b in zip(matched_cabs, matched_cabs[1:]):
                    _add_net(a, tkey, b, tkey, "power", 2.5, 2,
                             note=f"电源环连 {pname}", kind="ring", sub_cls=sub)

        res.file_stats.append({"path": str(path), "name": fname, "count": len(res.nets)})
        return res

    # 5) LDD33：电源屏及电源电缆配线图（电缆规格 20XV-2X16 + 零层端子 D1-1..D9-3）
    cable_specs = [t for t in texts if re.search(r"\d+XV-\d+[Xx×]\d+(?:\.\d+)?", t[2], re.I)]
    if cable_specs:
        dyp_cabs = _cabs_by_prefix(project, ("DYP-",))
        src_dyp = dyp_cabs[0] if dyp_cabs else None
        term_items = [t for t in texts if re.match(r"^D\d+-\d+$", t[2])]
        rack_hints = [t for t in texts if re.match(r"^\(.*架.*\)|^\(.*柜.*\)$", t[2])]

        for cx, cy, cspec, _ in cable_specs:
            m_sp = re.search(r"(\d+)[Xx×](\d+(?:\.\d+)?)", cspec)
            cores = int(m_sp.group(1)) if m_sp else 2
            core_mm2 = float(m_sp.group(2)) if m_sp else 4.0
            near_terms = [t for t in term_items if abs(t[1] - cy) <= 6.0 and abs(t[0] - cx) <= 75.0]
            if not near_terms or not src_dyp:
                continue
            tx, ty, tkey, _ = min(near_terms, key=lambda t: abs(t[0] - cx) + abs(t[1] - cy))
            hint = min(rack_hints, key=lambda h: abs(h[1] - ty) + abs(h[0] - tx), default=None)
            htxt = hint[2] if hint and abs(hint[1] - ty) <= 6.0 else ""
            if "电码" in htxt:
                dst_cab = _resolve_design_cabinet(project, "M1")
            elif "轨道" in htxt:
                dst_cab = _resolve_design_cabinet(project, "ZY1")
            else:
                dst_cab = _resolve_design_cabinet(project, "11")
            _add_net(src_dyp, tkey, dst_cab, tkey, "power", core_mm2, cores,
                     note=f"电源屏馈线 {cspec} {htxt}".strip(), sub_cls="power_ac")

        res.file_stats.append({"path": str(path), "name": fname, "count": len(res.nets)})
        return res

    # 6) LDD34：组合侧面配线图（12 张组合架侧面分表中的跨柜去向）
    sheet_hdrs = sorted([t for t in texts if "组合侧面配线图" in t[2]], key=lambda i: (-round(i[1], -1), i[0]))
    if sheet_hdrs:
        zhg_cabs = _cabs_by_prefix(project, ("ZHG-",))
        cross_refs = [t for t in texts if re.match(
            r"^(F\d+-\d+-\d+|JKD-\d+-\d+|(1[1-4]|2[1-4]|3[1-4]|M[12]|ZY[12])-\d{3}-\d{1,2})$", t[2]
        )]
        for rx, ry, rref, _ in cross_refs:
            owner_idx = 0
            best_d = float("inf")
            for idx, (hx, hy, _, _) in enumerate(sheet_hdrs):
                if (hx - 950 <= rx <= hx + 180) and (hy - 20 <= ry <= hy + 340):
                    d = abs(hx - rx) + abs(hy - ry)
                    if d < best_d:
                        best_d = d
                        owner_idx = idx
            src_zhg = zhg_cabs[owner_idx % len(zhg_cabs)] if zhg_cabs else None
            hx, hy, _, _ = sheet_hdrs[owner_idx]
            rel_x = max(0.0, min(900.0, rx - (hx - 900.0)))
            rel_y = max(0.0, min(300.0, (hy + 320.0) - ry))
            board_id = max(1, min(10, int(rel_y // 30) + 1))
            col_id = max(1, min(6, int((rel_x % 150) // 25) + 1))
            row_id = max(1, min(18, int((rel_y % 30) // 1.6) + 1))
            src_term = f"{board_id}{col_id:02d}-{row_id:02d}"

            if rref.startswith("F1-"):
                _, bcol, brow = rref.split("-")
                dst_cab = _resolve_design_cabinet(project, "F1")
                _add_net(src_zhg, src_term, dst_cab, f"{bcol}-{int(brow):02d}",
                         "signal", 1.0, 4, shielded=True, note=f"组合侧面->分线柜 {rref}", sub_cls="indoor_clean")
            elif rref.startswith("JKD-"):
                _, blk_s, pin_s = rref.split("-")
                blk_n, pin_n = int(blk_s), int(pin_s)
                dst_cab = _resolve_design_cabinet(project, "JKD-1001" if blk_n >= 1000 else "JKD-901")
                sc = 1 if pin_n <= 18 else 2
                rw = pin_n if pin_n <= 18 else (pin_n - 18)
                _add_net(src_zhg, src_term, dst_cab, f"{blk_n % 100}{sc:02d}-{rw:02d}",
                         "signal", 1.0, 2, note=f"组合侧面->接口柜 {rref}", sub_cls="indoor_clean")
            else:
                rack_code, bcol, brow = rref.split("-")
                dst_cab = _resolve_design_cabinet(project, rack_code)
                _add_net(src_zhg, src_term, dst_cab, f"{bcol}-{int(brow):02d}",
                         "signal", 1.0, 2, note=f"组合架间配线 {rref}", sub_cls="indoor_clean")

        res.file_stats.append({"path": str(path), "name": fname, "count": len(res.nets)})
        return res

    res.issues.append(f"{fname}：未识别到 SIG-WIRE 连线或已知设计院配线表结构")
    res.file_stats.append({"path": str(path), "name": fname, "count": 0})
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

    idgen = _IdGen()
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
            st_key = "101-01" if "101-01" in ca.terminals else next(iter(ca.terminals), None)
            dt_key = "101-01" if "101-01" in cb.terminals else next(iter(cb.terminals), None)
            if not st_key or not dt_key:
                res.issues.append(f"连线 {e.dxf.handle}：柜体 {a}/{b} 无可用端子，已跳过")
                continue
            res.issues.append(f"连线 {e.dxf.handle}：无 FROM/TO 标注，按最近柜体 {a}→{b} 兜底，端子需人工确认")
            res.nets.append(Net(id=idgen.next("signal"), src_cab=a, src_term=st_key,
                                dst_cab=b, dst_term=dt_key, cls="signal", note="兜底：端子未确认",
                                source_file=Path(path).name))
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
        res.nets.append(Net(id=idgen.next("signal"), src_cab=sc.id, src_term=st.key,
                            dst_cab=dc.id, dst_term=dt.key, cls="signal",
                            note="来自电路图 DXF", source_file=Path(path).name))
    if not wire_ents and not res.nets:
        return _parse_cad_wiring_tables(doc, path, project)
    res.file_stats.append({"path": str(path), "name": Path(path).name, "count": len(res.nets)})
    return res


# ---------------------------------------------------------------- 示例网表

def generate_sample(project: Project) -> list[Net]:
    """典型车站室内配线：电源(DY)、电源环连(DYH)、信号(XH)、通信(TX)、光缆(GL)、接地(JD)、排流线(PL)。
    动态按机柜类型名匹配，自动适配规范柜体编号（ZHG-01 / DYP-01 / FXG-01 / DLE-01 等）。
    """
    nets: list[Net] = []
    idgen = _IdGen()

    def add(src: str, st: str, dst: str, dt: str, cls: str, core: float, cores: int,
            shielded: bool = False, note: str = "", kind: str = "normal",
            sub_cls: str = "", carrier_freq: str = "", cable_group: str = "",
            inner_shielded: bool = False, redundancy_group: str = "") -> None:
        nets.append(Net(
            id=idgen.next(cls, kind), src_cab=src, src_term=st, dst_cab=dst, dst_term=dt,
            cls=cls, core_mm2=core, cores=cores, shielded=shielded,
            note=note, kind=kind,
            sub_cls=sub_cls, carrier_freq=carrier_freq, cable_group=cable_group,
            inner_shielded=inner_shielded, redundancy_group=redundancy_group,
        ))

    cabs = list(project.cabinets.values())
    pwr = next((c for c in cabs if c.name == "智能电源屏"), None)
    gnd = next((c for c in cabs if c.name == "接地汇集排"), None)
    targets = [c for c in cabs
               if c.name not in ("智能电源屏", "接地汇集排", "控制台")
               and "D1" in c.boards and "101-01" in c.terminals]

    # 电源：电源屏零层 → 各柜零层 D1-01 / D1-02（-KF / +KF 24V 直流控制电源）
    if pwr:
        for i, cab in enumerate(targets):
            src_term = f"D1-{(i % 12) + 1:02d}"
            add(pwr.id, src_term, cab.id, "D1-01", "power", 2.5, 2,
                note="-KF 控制电源", sub_cls="power_dc")
            add(pwr.id, src_term, cab.id, "D1-02", "power", 2.5, 2,
                note="+KF 控制电源", sub_cls="power_dc")

    # 电源环连：同一排相邻柜同名电源端子串接（成环）
    for row in ([c for c in targets if c.y > 3000], [c for c in targets if c.y <= 3000]):
        row.sort(key=lambda c: c.x)
        for a, b in zip(row, row[1:] + row[:1]):
            add(a.id, "D1-01", b.id, "D1-01", "power", 2.5, 2,
                note="电源环连（柜间串接）", kind="ring", sub_cls="power_dc")
            add(a.id, "D1-02", b.id, "D1-02", "power", 2.5, 2,
                note="电源环连（柜间串接）", kind="ring", sub_cls="power_dc")

    # 信号：组合柜 → 分线柜（室内已防雷配线，屏蔽）
    fxj = [c.id for c in cabs if c.name == "分线柜"]
    if fxj:
        for i, cab in enumerate(c for c in cabs if c.name == "组合柜"):
            target = fxj[i % len(fxj)]
            for k in range(1, 7):
                add(cab.id, f"101-{k:02d}", target, f"1{i + 1:02d}-{k:02d}", "signal", 1.0, 4,
                    shielded=True, note=f"室内净线芯线 {k}（联锁）", sub_cls="indoor_clean")

    # 信号：联锁 → 执行柜
    ls = next((c.id for c in cabs if c.name == "计算机联锁柜"), None)
    if ls:
        j = 0
        for cab in cabs:
            if cab.name in ("组合柜", "区间组合柜", "站内综合柜"):
                j += 1
                for k in range(1, 4):
                    add(ls, f"201-{(j - 1) * 3 + k:02d}", cab.id, f"102-{k:02d}", "signal", 1.0, 2,
                        note="联锁驱动/采集", sub_cls="indoor_clean")

    # 信号：移频/电码化/区间柜 → 分线柜
    if fxj:
        idx = 0
        for name in ("站内移频柜", "站内电码化柜", "区间移频柜", "区间综合柜"):
            for cab in (c for c in cabs if c.name == name):
                for k in range(1, 4):
                    idx += 1
                    add(cab.id, f"101-{k:02d}", fxj[0], f"103-{idx:02d}", "signal", 1.0, 4,
                        shielded=True, note="轨道电路/电码化", sub_cls="indoor_clean")

    # 通信：联锁 → 监测 / TDCS
    if ls:
        for name, n, sub in (("微机监测柜", 4, "csm_monitor"), ("TDCS/CTC柜", 2, "")):
            for cab in (c for c in cabs if c.name == name):
                for k in range(1, n + 1):
                    add(ls, f"202-{k:02d}", cab.id, f"101-{k:02d}", "comm", 0.5, 2,
                        note="监测/远动通道", sub_cls=sub)

    # 光缆：联锁 ↔ 列控中心 / 接口柜（双通道冗余光纤，走专用光纤槽道）
    has_fiber_duct = any("fiber" in t.allowed for t in project.trays)
    if ls and has_fiber_duct:
        tcc = next((c for c in cabs if c.name == "车站列控中心"), None)
        if tcc and "203-01" in project.cabinets[ls].terminals and "101-01" in tcc.terminals:
            add(ls, "203-01", tcc.id, "101-01", "fiber", 0.0, 4,
                note="联锁-列控主用单模光缆", redundancy_group="CBI-TCC-AB")
            add(ls, "203-02", tcc.id, "101-02", "fiber", 0.0, 4,
                note="联锁-列控备用单模光缆", redundancy_group="CBI-TCC-AB")
        jk = next((c for c in cabs if c.name == "接口柜"), None)
        if jk and "203-03" in project.cabinets[ls].terminals and "101-01" in jk.terminals:
            add(ls, "203-03", jk.id, "101-01", "fiber", 0.0, 4,
                note="联锁-接口柜主用光缆", redundancy_group="CBI-JKG-AB")
            add(ls, "203-04", jk.id, "101-02", "fiber", 0.0, 4,
                note="联锁-接口柜备用光缆", redundancy_group="CBI-JKG-AB")

    # 接地：各柜 → 接地汇集排（等电位保护地）
    if gnd:
        for i, cab in enumerate(c for c in cabs if c.name != "接地汇集排" and "D1-03" in c.terminals):
            src = "D2-01" if cab.name == "智能电源屏" else "D1-03"
            add(cab.id, src, gnd.id, f"D1-{(i % 10) + 1:02d}", "ground", 16.0, 1,
                note="保护接地", sub_cls="ground_protect")

    # 排流线：有屏蔽线的柜 → 接地汇集排（D1-17 为排流线专用端子）
    if gnd:
        holders = {n.src_cab for n in nets if n.shielded} | {n.dst_cab for n in nets if n.shielded}
        for i, cid in enumerate(sorted(holders)):
            if "D1-17" in project.cabinets[cid].terminals:
                add(cid, "D1-17", gnd.id, f"D1-{(i % 8) + 1:02d}", "ground", 4.0, 1,
                    note="屏蔽层排流线（串接至 DLE）", kind="drain", sub_cls="ground_shield")
    return nets


# ---------------------------------------------------------------- 多配线表合并与去重

def merge_netlists(
    results: Sequence[NetlistResult],
    *,
    filter_intra_cabinet: bool = True,
    deduplicate: bool = True,
) -> NetlistResult:
    """将多份配线表解析结果合并为统一的 NetlistResult。

    处理规则：
    1. 过滤柜内跳线（src_cab == dst_cab）：避免误传柜内配线表（如 LDD31）污染机房走线架；
    2. 跨表重复连线去重：相同无向端子对 + 相同线类只保留首次录入的记录；
    3. 全局线号冲突重编：不同配线表各自从 DY-001/XH-001 起编号时自动重编全局唯一 ID，
       避免触发 R09 重号告警，并在 note 中保留原线号溯源；
    4. 汇总各来源文件的解析线缆数（file_stats）与告警信息。
    """
    merged = NetlistResult(
        source="+".join(r.source for r in results if r.source) or "merged",
    )
    multi = len(results) > 1

    used_ids: set[str] = set()
    seen_links: set[tuple[frozenset[tuple[str, str]], str]] = set()
    idgen = _IdGen()

    skipped_intra = 0
    skipped_dup = 0
    renamed_cnt = 0

    for r in results:
        src_label = r.source.split(":", 1)[-1] if ":" in r.source else (r.source or "配线表")
        kept_from_file = 0

        for msg in r.issues:
            merged.issues.append(f"[{src_label}] {msg}" if multi else msg)

        for n in r.nets:
            # 1) 过滤柜内跳线（同一机柜内部配线不走机房走线架）
            if filter_intra_cabinet and n.src_cab == n.dst_cab:
                skipped_intra += 1
                continue

            # 2) 跨表重复连线去重（无向端子对 + 线类）
            link_key = (frozenset({(n.src_cab, n.src_term), (n.dst_cab, n.dst_term)}), n.cls)
            if deduplicate and link_key in seen_links:
                skipped_dup += 1
                continue
            seen_links.add(link_key)

            # 3) 全局线号去重（防 R09）
            orig_id = n.id
            new_id = orig_id
            new_note = n.note
            if new_id in used_ids:
                while True:
                    cand = idgen.next(n.cls, n.kind)
                    if cand not in used_ids:
                        new_id = cand
                        break
                tag = f"原线号:{orig_id}"
                new_note = f"{new_note}（{tag}）" if new_note else tag
                renamed_cnt += 1
            used_ids.add(new_id)

            merged.nets.append(Net(
                id=new_id,
                src_cab=n.src_cab, src_term=n.src_term,
                dst_cab=n.dst_cab, dst_term=n.dst_term,
                cls=n.cls, core_mm2=n.core_mm2, cores=n.cores,
                shielded=n.shielded, spare_ratio=n.spare_ratio,
                note=new_note, kind=n.kind,
                sub_cls=n.sub_cls, carrier_freq=n.carrier_freq,
                cable_group=n.cable_group, inner_shielded=n.inner_shielded,
                redundancy_group=n.redundancy_group,
                source_file=n.source_file or src_label,
            ))
            kept_from_file += 1

        # 记录该文件实际并入的有效线缆数
        if r.file_stats:
            for st in r.file_stats:
                merged.file_stats.append({**st, "count": kept_from_file})
        else:
            merged.file_stats.append({"path": r.source, "name": src_label, "count": kept_from_file})

    if skipped_intra:
        merged.issues.append(f"多表合并：已自动过滤 {skipped_intra} 条同柜内部跳线（不经过机房走线架）")
    if skipped_dup:
        merged.issues.append(f"多表合并：已自动去重 {skipped_dup} 条跨表重复连线")
    if renamed_cnt:
        merged.issues.append(f"多表合并：已为 {renamed_cnt} 条跨表重号分配全局唯一线号（原线号已记入备注）")
    return merged


def load_netlists(
    sources: str | Path | Sequence[str | Path],
    project: Project,
) -> NetlistResult:
    """统一网表加载入口：兼容单个路径、'sample' 或多文件列表（.xlsx / .xlsm / .dxf）。"""
    if isinstance(sources, (str, Path)):
        src_list = [sources]
    else:
        src_list = list(sources)

    if not src_list:
        raise ValueError("未指定任何配线网表输入")

    # 单个 sample 模式保持原样返回
    if len(src_list) == 1 and str(src_list[0]).strip().lower() == "sample":
        nets = generate_sample(project)
        return NetlistResult(
            nets=nets,
            issues=[],
            source="sample",
            file_stats=[{"path": "sample", "name": "示例网表(sample)", "count": len(nets)}],
        )

    results: list[NetlistResult] = []
    for src in src_list:
        s = str(src).strip()
        if s.lower() == "sample":
            nets = generate_sample(project)
            results.append(NetlistResult(
                nets=nets, issues=[], source="sample",
                file_stats=[{"path": "sample", "name": "示例网表(sample)", "count": len(nets)}],
            ))
            continue
        p = Path(s)
        ext = p.suffix.lower()
        if ext in (".xlsx", ".xlsm"):
            results.append(read_excel_netlist(p, project))
        elif ext == ".dxf":
            results.append(read_circuit_dxf(p, project))
        else:
            raise ValueError(f"不支持的网表格式：{s}（仅支持 .xlsx / .xlsm / .dxf 或 sample）")

    return merge_netlists(results)
