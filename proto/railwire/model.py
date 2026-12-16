"""领域模型：房间 / 柜体 / 端子板 / 端子 / 走线架 / 线缆网表。

坐标单位 mm，平面 (x, y)，高度 z。
端子按"板级"建模：每块端子板有版面（2×18、12×18、4 柱），端子编号遵循定长三段式：
  侧面端子：  {柜}-{板号}{列号:02d}-{行号:02d}   例 C-12-104-12（板1 列04 行12）
  零层端子：  {柜}-{板号}-{序号:02d}            例 C-12-D1-05
  电源端子板：{柜}-{板号}-{柱号:02d}            例 C-18-P1-01
界面与出图用"柜内键"（104-12 / D1-05 / P1-01）显示，避免重复柜名。

线缆在 5 大主类（power/signal/comm/fiber/ground）基础上，通过可选字段 sub_cls 等
支持二级专业细分（ZPW-2000 发送/接收、室外脏线/室内净线、道岔380V/点灯220V、
交直流电源分离、防雷地 FLE/保护地 DLE、应答器尾缆、同轴射频及主备冗余双系）。
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

Point = tuple[float, float]

# 隔墙所在的 x 坐标（房间按 x 划分）；跨墙必须走预留孔洞
WALLS = [3000.0, 8500.0]

CLS_NAME = {"power": "电源", "signal": "信号", "comm": "通信", "fiber": "光缆", "ground": "接地"}

# 设计院图纸设备名称 -> 标准设备模板名称（对应 device_models.json 与 layout.json 的 type_defaults）
# 按匹配优先级从具体到通用排列，实现非标准名称自动识别与模板替换
DEVICE_TYPE_RULES: list[tuple[str, str]] = [
    ("防雷分线", "分线柜"),
    ("分线柜", "分线柜"),
    ("防雷柜", "防雷柜"),
    ("区间综合", "区间综合柜"),
    ("站内综合", "站内综合柜"),
    ("综合架", "区间综合柜"),
    ("区间组合", "区间组合柜"),
    ("车站组合", "组合柜"),
    ("组合架", "组合柜"),
    ("组合柜", "组合柜"),
    ("微机监测接口", "接口柜"),
    ("联锁接口", "接口柜"),
    ("接口柜", "接口柜"),
    ("微机监测", "微机监测柜"),
    ("监测柜", "微机监测柜"),
    ("区间移频", "区间移频柜"),
    ("电码化移频", "站内移频柜"),
    ("站内移频", "站内移频柜"),
    ("移频", "站内移频柜"),
    ("电码化", "站内电码化柜"),
    ("联锁屏", "智能电源屏"),
    ("区间屏", "智能电源屏"),
    ("电源屏", "智能电源屏"),
    ("联锁柜", "计算机联锁柜"),
    ("计算机联锁", "计算机联锁柜"),
    ("列控", "车站列控中心"),
    ("TDCS", "TDCS/CTC柜"),
    ("CTC", "TDCS/CTC柜"),
    ("转辙机", "转辙机柜"),
    ("终端桌", "控制台"),
    ("控制台", "控制台"),
    ("接地", "接地汇集排"),
]


def load_device_catalog(catalog_path: str | Path | None = None) -> dict[str, Any]:
    """加载 data/device_models.json 设备模板库（找不到时安全返回空结构）。"""
    p = Path(catalog_path) if catalog_path else (Path(__file__).resolve().parents[1] / "data" / "device_models.json")
    if not p.is_file():
        return {"types": {}}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {"types": {}}


def resolve_device_type(
    raw_name: str,
    known_types: dict[str, Any] | None = None,
    catalog: dict[str, Any] | None = None,
) -> str:
    """将设计院图纸上的非标准设备名称自动映射到系统标准设备模板名称。
    优先匹配 device_models.json 的标准名与 aliases 别名，再兜底使用内置关键字规则。
    """
    name = str(raw_name or "").strip()
    if not name:
        return "组合柜"
    cat_types = (catalog or load_device_catalog()).get("types", {})
    if name in cat_types or (known_types and name in known_types):
        return name

    nu = name.upper()
    # 1) 优先精确匹配 device_models.json 中的 aliases
    for std_name, cfg in cat_types.items():
        for alias in cfg.get("aliases", []):
            au = str(alias).strip().upper()
            if au and au == nu:
                return std_name

    # 2) 其次按最长别名子串匹配（防止短别名“组合架”抢先截胡“区间组合架”）
    best_match: tuple[int, str] | None = None
    for std_name, cfg in cat_types.items():
        for alias in cfg.get("aliases", []):
            au = str(alias).strip().upper()
            if au and au in nu:
                if best_match is None or len(au) > best_match[0]:
                    best_match = (len(au), std_name)
    if best_match is not None:
        return best_match[1]

    # 2) 兜底按内置关键字规则匹配
    for kw, std_name in DEVICE_TYPE_RULES:
        if kw.upper() in nu:
            return std_name
    return name


def spec_from_catalog(
    raw_name: str,
    defaults: dict[str, Any] | None = None,
    catalog: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any], str]:
    """根据原始设备名自动匹配标准模板，返回 (标准模板名, 合并后的端子板/高度规格, 默认型号ID)。"""
    cat = catalog or load_device_catalog()
    cat_types = cat.get("types", {})
    std_name = resolve_device_type(raw_name, defaults, cat)

    # 基础默认规格 + layout.json 的 type_defaults
    spec = dict(DEFAULT_SPEC)
    if defaults:
        spec.update(defaults.get(std_name, {}))
        spec.update(defaults.get(raw_name, {}))

    # 直接调用 device_models.json 对应模板的首个型号参数（高度、侧面端子板数量等）
    model_id = ""
    tcfg = cat_types.get(std_name)
    if tcfg and tcfg.get("models"):
        m0 = tcfg["models"][0]
        model_id = str(m0.get("id", ""))
        if "h" in m0:
            spec["height"] = float(m0["h"])
        if "side" in m0 and std_name not in (defaults or {}):
            spec["side_boards"] = len(m0["side"])
    return std_name, spec, model_id


# 二级线缆子类名称映射（向下兼容：未填写 sub_cls 时保持为空字符串 ""）
SUB_CLS_NAME = {
    # signal 子类
    "zpw_tx": "ZPW-2000 发送线(FS)",
    "zpw_rx": "ZPW-2000 接收线(JS)",
    "outdoor_dirty": "室外未防雷引入线(脏线)",
    "indoor_clean": "室内已防雷配线(净线)",
    "switch_power": "道岔动作强电线(380V/220V)",
    "lamp_220v": "信号机点灯线(AC220V)",
    # power 子类
    "power_ac": "交流大功率电源(380V/220V)",
    "power_dc": "直流控制电源(24V环连)",
    # ground 子类
    "ground_protect": "等电位保护地(DLE)",
    "ground_shield": "电缆屏蔽排流地(DLE)",
    "ground_lightning": "防雷泄流地(FLE)",
    # comm / fiber 子类
    "balise_tail": "室内应答器尾缆(LEU)",
    "csm_monitor": "微机监测采集线(CSM)",
    "coax_rf": "射频/同轴/视频电缆",
}

# 在电磁兼容（EMC）混槽判定中等效视为强电干扰源的信号子类
EMC_POWER_SUB_CLASSES = frozenset({"switch_power", "lamp_220v"})

_DP_TERM_RE = re.compile(r"^([DP]\d+)-(\d+)$")
_ZPW_FREQ_RE = re.compile(r"(1700|2000|2300|2600)")


# ---------------------------------------------------------------- 几何工具

def dist(a: Point, b: Point) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def polyline_length(pts: list[Point]) -> float:
    return sum(dist(pts[i], pts[i + 1]) for i in range(len(pts) - 1))


def turn_angle(p0: Point, p1: Point, p2: Point) -> float:
    v1 = (p1[0] - p0[0], p1[1] - p0[1])
    v2 = (p2[0] - p1[0], p2[1] - p1[1])
    n1 = math.hypot(*v1)
    n2 = math.hypot(*v2)
    if n1 == 0 or n2 == 0:
        return 0.0
    cos = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (n1 * n2)))
    return math.degrees(math.acos(cos))


def point_segment_distance(p: Point, a: Point, b: Point) -> tuple[float, Point, float]:
    ax, ay = a
    bx, by = b
    dx, dy = bx - ax, by - ay
    L2 = dx * dx + dy * dy
    if L2 == 0:
        return dist(p, a), a, 0.0
    t = max(0.0, min(1.0, ((p[0] - ax) * dx + (p[1] - ay) * dy) / L2))
    q = (ax + t * dx, ay + t * dy)
    return dist(p, q), q, t


def point_in_polygon(p: Point, poly: list[Point]) -> bool:
    x, y = p
    inside = False
    j = len(poly) - 1
    for i in range(len(poly)):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def segments_intersect(p1: Point, p2: Point, p3: Point, p4: Point) -> bool:
    def ccw(a: Point, b: Point, c: Point) -> bool:
        return (c[1] - a[1]) * (b[0] - a[0]) > (b[1] - a[1]) * (c[0] - a[0])

    return ccw(p1, p3, p4) != ccw(p2, p3, p4) and ccw(p1, p2, p3) != ccw(p1, p2, p4)


def wall_crossing(a: Point, b: Point) -> tuple[bool, float, float]:
    for wx in WALLS:
        if (a[0] - wx) * (b[0] - wx) < 0:
            t = (wx - a[0]) / (b[0] - a[0])
            return True, wx, a[1] + t * (b[1] - a[1])
    return False, 0.0, 0.0


# ---------------------------------------------------------------- 端子

@dataclass
class Terminal:
    id: str            # 完整编号，如 C-12-104-12 / C-12-D1-05
    key: str           # 柜内键，如 104-12 / D1-05（Excel/图面填这个）
    cabinet: str
    board: str         # 板号，如 D1 / 1 / P1
    kind: str          # zero | side | power
    col: int           # 列号（零层 2×18：1/2；侧面 1..12）
    row: int           # 行号（1..18）
    seq: int           # 板上序号（0 起），用于版面定位
    label: str         # 图面短标签，如 04-12 / D1-05

    @property
    def is_drain(self) -> bool:
        """排流线专用端子：18 柱端子板的 17、18 号。"""
        return self.kind == "zero" and self.seq in (16, 17)

    @property
    def zero_index(self) -> int | None:
        """零层端子 1-based 序号（1..36），非零层返回 None。"""
        return (self.seq + 1) if self.kind == "zero" else None


@dataclass
class TerminalBoard:
    id: str
    kind: str          # zero | side | power
    layout: str        # "2x18" | "12x18" | "3x18" | "4"
    rows: int
    cols: int
    cabinet: str
    purpose: str = ""  # 用途（表头第二行）
    terminals: dict[str, Terminal] = field(default_factory=dict)

    @property
    def capacity(self) -> int:
        return len(self.terminals)

    def grid(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "layout": self.layout,
                "rows": self.rows, "cols": self.cols, "purpose": self.purpose,
                "count": self.capacity}


def _fmt(n: int, width: int = 2) -> str:
    return str(n).zfill(width)


def build_boards(cab_id: str, name: str, spec: dict) -> dict[str, TerminalBoard]:
    """按柜型生成端子板。spec 来自 layout.json 的 type_defaults。"""
    boards: dict[str, TerminalBoard] = {}

    # 零层端子板：默认 D1，2×18 版面（左奇右偶），序号 D1-01..D1-36
    n_zero = int(spec.get("zero_boards", 1))
    for b in range(1, n_zero + 1):
        bid = f"D{b}"
        board = TerminalBoard(id=bid, kind="zero", layout="2x18", rows=18, cols=2,
                              cabinet=cab_id, purpose=spec.get("zero_purpose", "电源/零层引入"))
        seq = 0
        for r in range(1, 19):
            for c in range(1, 3):
                seq += 1
                key = f"{bid}-{_fmt(seq)}"
                t = Terminal(id=f"{cab_id}-{key}", key=key, cabinet=cab_id,
                             board=bid, kind="zero", col=c, row=r, seq=seq - 1,
                             label=key)
                board.terminals[t.key] = t
        boards[bid] = board

    # 侧面端子板：默认 1..n 块，12 列 × 18 行
    n_side = int(spec.get("side_boards", 1))
    for b in range(1, n_side + 1):
        bid = str(b)
        board = TerminalBoard(id=bid, kind="side", layout="12x18", rows=18, cols=12,
                              cabinet=cab_id, purpose=spec.get("side_purpose", "组合侧面端子"))
        for col in range(1, 13):
            for row in range(1, 19):
                seq = (col - 1) * 18 + (row - 1)
                key = f"{bid}{_fmt(col)}-{_fmt(row)}"
                t = Terminal(id=f"{cab_id}-{key}", key=key, cabinet=cab_id, board=bid,
                             kind="side", col=col, row=row, seq=seq,
                             label=f"{_fmt(col)}-{_fmt(row)}")
                board.terminals[t.key] = t
        boards[bid] = board

    # 电源端子板（电源屏/组合柜用）：4 柱，编号 P1-01..P1-04
    for bid in spec.get("power_boards", []):
        board = TerminalBoard(id=bid, kind="power", layout="4", rows=4, cols=1,
                              cabinet=cab_id, purpose="电源引入")
        for r in range(1, 5):
            key = f"{bid}-{_fmt(r)}"
            t = Terminal(id=f"{cab_id}-{key}", key=key, cabinet=cab_id,
                         board=bid, kind="power", col=1, row=r, seq=r - 1, label=key)
            board.terminals[t.key] = t
        boards[bid] = board
    return boards


# ---------------------------------------------------------------- 实体

@dataclass
class Room:
    id: str
    name: str
    polygon: list[Point]
    floor: str = ""


@dataclass
class Penetration:
    id: str
    x: float
    y: float
    w: float
    h: float
    between: list[str] = field(default_factory=list)
    sealed: bool = True


@dataclass
class Cabinet:
    id: str
    code: str
    name: str
    x: float
    y: float
    w: float
    d: float
    h: float
    facing: str
    drops: list[str] | None = None
    model_id: str = ""
    boards: dict[str, TerminalBoard] = field(default_factory=dict)
    terminals: dict[str, Terminal] = field(default_factory=dict)

    @property
    def cx(self) -> float:
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        return self.y + self.d / 2

    @property
    def center(self) -> Point:
        return (self.cx, self.cy)

    @property
    def drop_point(self) -> Point:
        """柜顶引下点：柜门侧柜顶边中点。"""
        if self.facing == "S":
            return (self.cx, self.y)
        if self.facing == "N":
            return (self.cx, self.y + self.d)
        if self.facing == "E":
            return (self.x + self.w, self.cy)
        return (self.x, self.cy)

    def corner(self) -> list[Point]:
        return [(self.x, self.y), (self.x + self.w, self.y),
                (self.x + self.w, self.y + self.d), (self.x, self.y + self.d)]

    def terminal(self, ref: str) -> Terminal | None:
        """按柜内键或完整编号查端子，兼容补零写法（D1-05 / P1-01）与旧写法（D1-5 / Z5 / A01）。"""
        ref = str(ref).strip()
        if not ref:
            return None
        k = ref.upper().replace(" ", "")
        if k in self.terminals:
            return self.terminals[k]
        if k.startswith(self.id.upper() + "-"):
            k = k[len(self.id) + 1:]
            if k in self.terminals:
                return self.terminals[k]
        m = _DP_TERM_RE.match(k)
        if m:
            padded = f"{m.group(1)}-{_fmt(int(m.group(2)))}"
            if padded in self.terminals:
                return self.terminals[padded]
        if k.startswith("Z") and k[1:].isdigit():
            return self.terminals.get(f"D1-{_fmt(int(k[1:]))}")
        if len(k) >= 3 and k[0].isalpha() and k[1:].isdigit():
            col = ord(k[0]) - ord("A") + 1
            row = int(k[1:])
            return self.terminals.get(f"1{_fmt(col)}-{_fmt(row)}")
        return None

    def ensure_terminal(self, ref: str) -> Terminal | None:
        """查找端子；若属于真实图纸标准板号（D1..D9 或 1..12 板 01..12 列 01..18 行）且尚未建板，则自动补建。"""
        t = self.terminal(ref)
        if t is not None:
            return t
        k = str(ref).strip().upper().replace(" ", "")
        if k.startswith(self.id.upper() + "-"):
            k = k[len(self.id) + 1:]

        # 1) 零层端子 D1-01..D9-36
        m_zero = re.match(r"^D([1-9])-(\d{1,2})$", k)
        if m_zero:
            bid = f"D{m_zero.group(1)}"
            seq_num = int(m_zero.group(2))
            if 1 <= seq_num <= 36 and bid not in self.boards:
                board = TerminalBoard(
                    id=bid, kind="zero", layout="2x18", rows=18, cols=2,
                    cabinet=self.id, purpose="零层引入/电源端子",
                )
                seq = 0
                for r in range(1, 19):
                    for c in range(1, 3):
                        seq += 1
                        key = f"{bid}-{_fmt(seq)}"
                        tm = Terminal(
                            id=f"{self.id}-{key}", key=key, cabinet=self.id,
                            board=bid, kind="zero", col=c, row=r, seq=seq - 1, label=key,
                        )
                        board.terminals[tm.key] = tm
                self.boards[bid] = board
                self.terminals.update(board.terminals)
            return self.terminal(k)

        # 2) 侧面端子 {板号 1..12}{列号 01..12}-{行号 01..18}，如 801-5 / 1001-1
        m_side = re.match(r"^(\d{1,2})(\d{2})-(\d{1,2})$", k)
        if m_side:
            bid = str(int(m_side.group(1)))
            col = int(m_side.group(2))
            row = int(m_side.group(3))
            if 1 <= int(bid) <= 12 and 1 <= col <= 14 and 1 <= row <= 18:
                max_cols = max(12, col)
                if bid not in self.boards:
                    board = TerminalBoard(
                        id=bid, kind="side", layout=f"{max_cols}x18", rows=18, cols=max_cols,
                        cabinet=self.id, purpose="组合侧面/分线端子",
                    )
                    for c in range(1, max_cols + 1):
                        for r in range(1, 19):
                            seq = (c - 1) * 18 + (r - 1)
                            key = f"{bid}{_fmt(c)}-{_fmt(r)}"
                            tm = Terminal(
                                id=f"{self.id}-{key}", key=key, cabinet=self.id, board=bid,
                                kind="side", col=c, row=r, seq=seq, label=f"{_fmt(c)}-{_fmt(r)}",
                            )
                            board.terminals[tm.key] = tm
                    self.boards[bid] = board
                    self.terminals.update(board.terminals)
                elif col > self.boards[bid].cols:
                    board = self.boards[bid]
                    for c in range(board.cols + 1, col + 1):
                        for r in range(1, 19):
                            seq = (c - 1) * 18 + (r - 1)
                            key = f"{bid}{_fmt(c)}-{_fmt(r)}"
                            tm = Terminal(
                                id=f"{self.id}-{key}", key=key, cabinet=self.id, board=bid,
                                kind="side", col=c, row=r, seq=seq, label=f"{_fmt(c)}-{_fmt(r)}",
                            )
                            board.terminals[tm.key] = tm
                            self.terminals[tm.key] = tm
                    board.cols = col
                    board.layout = f"{col}x18"
            return self.terminal(k)

        return None



@dataclass
class Tray:
    id: str
    name: str
    kind: str
    elevation: float
    width: float
    height: float
    allowed: list[str]
    fill_limit: float
    points: list[Point]
    route_type: str = "overhead"   # overhead | floor | wall | fiber_duct

    @property
    def inner_area(self) -> float:
        return self.width * self.height * (0.6 if self.kind == "tray" else 1.0)

    @property
    def lane_width(self) -> float:
        """线束车道宽度：按 300mm 走线架上约 8 束估算，最小 30mm。"""
        return max(30.0, self.width / 8.0)

    def nearest(self, p: Point) -> tuple[Point, float, int]:
        best = (self.points[0], float("inf"), 0)
        for i in range(len(self.points) - 1):
            d, q, _t = point_segment_distance(p, self.points[i], self.points[i + 1])
            if d < best[1]:
                best = (q, d, i)
        return best


@dataclass
class Net:
    id: str
    src_cab: str
    src_term: str          # 柜内键
    dst_cab: str
    dst_term: str
    cls: str
    core_mm2: float = 1.0
    cores: int = 1
    shielded: bool = False
    spare_ratio: float = 0.1
    note: str = ""
    kind: str = "normal"   # normal | ring（电源环连）| drain（排流线）
    # ---- 二级子类与专项电磁/安全属性（全部带默认值，100% 向下兼容旧配线表）----
    sub_cls: str = ""            # 见 SUB_CLS_NAME，如 zpw_tx / zpw_rx / outdoor_dirty / switch_power 等
    carrier_freq: str = ""       # ZPW-2000 基准载频，如 "1700" / "2000" / "2300" / "2600"
    cable_group: str = ""        # 多芯电缆/四线组归属编号（如 "CAB-ZPW-01"），用于 R18 同缆防串音校验
    inner_shielded: bool = False  # 是否采用内屏蔽数字信号电缆（如 SPTYWPL23）
    redundancy_group: str = ""   # 主备冗余组编号（如 "TCC-AB-01"），用于 R20 共路径风险校验
    source_file: str = ""        # 来源配线文件名（多文件合并时用于溯源定位）

    @property
    def effective_sub_cls(self) -> str:
        """返回生效的二级子类：优先使用显式填写的 sub_cls，否则按 cls/kind/note 做安全推断。"""
        if self.sub_cls:
            return self.sub_cls.strip().lower()
        note = self.note or ""
        nu = note.upper()

        if self.cls == "ground":
            if self.kind == "drain" or "排流" in note or "屏蔽" in note:
                return "ground_shield"
            if "防雷" in note or "FLE" in nu:
                return "ground_lightning"
            return "ground_protect"

        if self.cls == "power":
            if self.kind == "ring" or "24V" in nu or "DC" in nu or "直流" in note or "KZ" in nu or "KF" in nu:
                return "power_dc"
            if "380V" in nu or "220V" in nu or "AC" in nu or "交流" in note or "外电网" in note or "UPS" in nu:
                return "power_ac"
            return ""

        if self.cls == "signal":
            if any(k in note for k in ("室外引入", "未防雷", "脏线", "室外电缆")):
                return "outdoor_dirty"
            if any(k in note for k in ("室内净线", "已防雷")):
                return "indoor_clean"
            if ("ZPW" in nu or "移频" in note or "轨道" in note) and ("发送" in note or "FS" in nu):
                return "zpw_tx"
            if ("ZPW" in nu or "移频" in note or "轨道" in note) and ("接收" in note or "JS" in nu):
                return "zpw_rx"
            if any(k in note for k in ("道岔动作", "道岔启动", "五线制", "四线制动作")):
                return "switch_power"
            if any(k in note for k in ("点灯", "XJZ220", "XJF220")):
                return "lamp_220v"
            return ""

        if self.cls in ("comm", "fiber"):
            if "应答器" in note or "LEU" in nu:
                return "balise_tail"
            if "监测" in note or "CSM" in nu:
                return "csm_monitor"
            if any(k in note for k in ("同轴", "射频", "视频")) or "RF" in nu:
                return "coax_rf"
        return ""

    @property
    def effective_carrier_freq(self) -> str:
        """提取 ZPW-2000 基准载频（优先显式 carrier_freq，否则从 note 中提取 1700/2000/2300/2600）。"""
        if self.carrier_freq:
            m = _ZPW_FREQ_RE.search(str(self.carrier_freq))
            return m.group(1) if m else str(self.carrier_freq).strip()
        m = _ZPW_FREQ_RE.search(self.note or "")
        return m.group(1) if m else ""

    @property
    def is_inner_shielded(self) -> bool:
        """判断是否采用内屏蔽数字信号电缆（如 SPTYWPL23 / PTYAH23）。"""
        if self.inner_shielded:
            return True
        nu = (self.note or "").upper()
        return ("内屏蔽" in (self.note or "")) or ("SPTYWPL" in nu) or ("PTYAH" in nu)

    @property
    def is_emc_power(self) -> bool:
        """在电磁兼容（R01 混槽）判定中是否等效强电干扰源。"""
        return self.cls == "power" or self.effective_sub_cls in EMC_POWER_SUB_CLASSES

    @property
    def cable_od(self) -> float:
        if self.cls == "fiber":
            # 室内尾纤/多芯光缆外径估算（mm）：2 芯约 3.0mm，4 芯约 4.5mm，12 芯约 6.8mm
            return round(max(3.0, 2.0 + 1.35 * math.sqrt(max(1, self.cores))), 2)
        d1 = math.sqrt(4 * self.core_mm2 / math.pi) * 1.9
        d = d1 * math.sqrt(max(1, self.cores)) * 1.15
        if self.shielded or self.is_inner_shielded:
            d += 2.0
        return round(d, 2)

    @property
    def min_bend_radius(self) -> float:
        """最小允许弯曲半径（mm）：光缆按动态 20×OD 且不小于 60mm，同轴/射频按 15×OD，普通铜缆按 10×OD。"""
        if self.cls == "fiber":
            return round(max(60.0, 20.0 * self.cable_od), 1)
        if self.effective_sub_cls == "coax_rf":
            return round(15.0 * self.cable_od, 1)
        return round(10.0 * self.cable_od, 1)

    @property
    def cable_area(self) -> float:
        return math.pi * (self.cable_od / 2) ** 2 * 1.25

    @property
    def color_hint(self) -> str:
        """分色惯例：联锁蓝、监测/CTC 黄、零层大电源红蓝、光缆黄/橙、其他绿。"""
        sub = self.effective_sub_cls
        if self.cls == "power":
            return "红/蓝（交流/直流分束）" if sub in ("power_ac", "power_dc") else "红/蓝（正/负）"
        if self.cls == "ground":
            return "黄绿（FLE防雷地独立）" if sub == "ground_lightning" else "黄绿"
        if self.cls == "fiber":
            return "黄（单模）/橙（多模）"
        if self.cls == "comm" or sub == "csm_monitor":
            return "黄"
        if sub in ("zpw_tx", "zpw_rx"):
            return "蓝/紫（ZPW发收分束）"
        return "蓝" if "联锁" in self.note else "绿"


@dataclass
class Project:
    meta: dict
    rooms: list[Room]
    penetrations: list[Penetration]
    trays: list[Tray]
    cabinets: dict[str, Cabinet]
    nets: list[Net] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)

    def resolve_cabinet(self, key: str) -> Cabinet | None:
        key = str(key).strip()
        if key in self.cabinets:
            return self.cabinets[key]
        matches = [c for c in self.cabinets.values() if c.code == key]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            by_name = [c for c in matches if c.name in key]
            if len(by_name) == 1:
                return by_name[0]
        return None

    def stats(self) -> dict[str, Any]:
        return {
            "rooms": len(self.rooms),
            "trays": len(self.trays),
            "cabinets": len(self.cabinets),
            "boards": sum(len(c.boards) for c in self.cabinets.values()),
            "terminals": sum(len(c.terminals) for c in self.cabinets.values()),
            "nets": len(self.nets),
        }


# ---------------------------------------------------------------- 构建

DEFAULT_SPEC = {
    "height": 2350, "zero_boards": 1, "side_boards": 1,
    "zero_purpose": "零层端子（电源/引线）", "side_purpose": "组合侧面端子", "power_boards": [],
}


def wall_crossing_allowed(project: "Project", a: Point, b: Point) -> bool:
    """跨墙时交点必须落在某个预留孔洞范围内，否则不允许。"""
    hit, wx, wy = wall_crossing(a, b)
    if not hit:
        return True
    for pen in project.penetrations:
        if abs(pen.x - wx) <= pen.w / 2 + 1 and abs(pen.y - wy) <= pen.h / 2:
            return True
    return False


def load_project(layout_path: str | Path) -> Project:
    raw = json.loads(Path(layout_path).read_text(encoding="utf-8"))
    defaults = raw.get("type_defaults", {})
    rooms = [Room(**r) for r in raw["rooms"]]
    pens = [Penetration(**p) for p in raw.get("penetrations", [])]
    trays = [Tray(**t) for t in raw["trays"]]
    cabinets: dict[str, Cabinet] = {}
    catalog = load_device_catalog()
    for c in raw["cabinets"]:
        std_name, spec, model_id = spec_from_catalog(c["name"], defaults, catalog)
        cab = Cabinet(
            id=c["id"], code=str(c["code"]), name=std_name,
            x=float(c["x"]), y=float(c["y"]), w=float(c["w"]), d=float(c["d"]),
            h=float(spec.get("height", 2350)), facing=c.get("facing", "S"),
            drops=c.get("drops"), model_id=c.get("model_id", model_id),
        )
        cab.boards = build_boards(cab.id, cab.name, spec)
        for b in cab.boards.values():
            cab.terminals.update(b.terminals)
        cabinets[cab.id] = cab
    return Project(meta=raw.get("meta", {}), rooms=rooms, penetrations=pens,
                   trays=trays, cabinets=cabinets)
