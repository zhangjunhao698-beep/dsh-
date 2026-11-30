"""规则引擎：把规范/工艺要求变成可执行、可举证的检查。

阈值全部来自 data/rules.json（设计方签认后修改），代码只实现判定逻辑。
标 clause 为"行业惯例（拟定）"的规则是我不确定条款号、按通行做法拟的，签认前可置 enabled=false。
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .model import Point, Project, dist, segments_intersect, wall_crossing
from .router import Graph, Route, TURN_LIMIT_DEG, route_summary

TERM_RE = re.compile(r"^(D\d+-\d+|P\d+-\d+|\d{3}-\d{2})$")


@dataclass
class Violation:
    rule_id: str
    title: str
    severity: str
    target: str
    detail: str
    evidence: dict[str, Any] = field(default_factory=dict)
    fix_hint: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"rule_id": self.rule_id, "title": self.title, "severity": self.severity,
                "target": self.target, "detail": self.detail,
                "evidence": self.evidence, "fix_hint": self.fix_hint}


@dataclass
class RuleDef:
    id: str
    title: str
    clause: str
    severity: str
    params: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True


def load_rules(path: str | Path) -> list[RuleDef]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return [RuleDef(**r) for r in raw["rules"]]


# ---------------------------------------------------------------- 检查

def _r01_mixed_tray(project, routes, g, p):
    out: list[Violation] = []
    by_tray: dict[str, set[str]] = {}
    for r in routes:
        if not r.ok:
            continue
        for eid in r.edges:
            e = g.edges[eid]
            if e.kind != "tray":
                continue
            by_tray.setdefault(e.tray, set()).add(r.net.cls)
    for tray_id, classes in by_tray.items():
        if "power" in classes and ({"signal", "comm"} & classes):
            out.append(Violation("R01", "电源线与信号线不得同槽敷设", "hard", tray_id,
                                 f"走线架 {tray_id} 同时敷设了 {'/'.join(sorted(classes))} 类线缆",
                                 {"tray": tray_id, "classes": sorted(classes)},
                                 "为电源线指定独立走线架，或在槽内加装金属隔板并满足间距要求"))
    return out


def _r02_fill(project, routes, g, p):
    out: list[Violation] = []
    for e in g.edges.values():
        if e.kind != "tray" or e.capacity <= 0:
            continue
        if e.fill > e.limit + 1e-9:
            out.append(Violation("R02", "走线架/线槽填充率超限", "hard", f"{e.tray}#{e.id}",
                                 f"{e.tray} 段填充率 {e.fill:.1%}，超过上限 {e.limit:.0%}",
                                 {"tray": e.tray, "edge": e.id, "used_mm2": round(e.used, 1),
                                  "capacity_mm2": round(e.capacity, 1), "fill": round(e.fill, 3),
                                  "limit": e.limit},
                                 "改走相邻走线架、增设层架或加大截面"))
    return out


def _r03_bend(project, routes, g, p):
    limit = float(p.get("max_turn_deg", TURN_LIMIT_DEG))
    out: list[Violation] = []
    for r in routes:
        if not r.ok or not r.bends:
            continue
        worst = max(r.bends)
        if worst > limit + 1e-9:
            out.append(Violation("R03", "线缆转角超过允许值（弯曲半径不足）", "soft", r.net.id,
                                 f"{r.net.id} 最大转角 {worst:.0f}°，超过 {limit:.0f}°",
                                 {"net": r.net.id, "max_turn_deg": round(worst, 1),
                                  "limit_deg": limit, "cable_od_mm": r.net.cable_od},
                                 "改为两个 45° 过渡或加大转角半径"))
    return out


def _r04_terminal_load(project, routes, g, p):
    limits = {"side": int(p.get("max_side", 2)), "zero": int(p.get("max_zero", 4)),
              "power": int(p.get("max_power", 2))}
    load: dict[str, list[str]] = {}
    for r in routes:
        if not r.ok:
            continue
        load.setdefault(f"{r.net.src_cab}/{r.net.src_term}", []).append(r.net.id)
        load.setdefault(f"{r.net.dst_cab}/{r.net.dst_term}", []).append(r.net.id)
    out: list[Violation] = []
    for term, nets in load.items():
        cab_id, key = term.split("/", 1)
        cab = project.cabinets.get(cab_id)
        t = cab.terminal(key) if cab else None
        kind = t.kind if t else "side"
        limit = limits.get(kind, 2)
        if len(nets) > limit:
            out.append(Violation("R04", "单个端子接线数量超限", "hard", term,
                                 f"端子 {cab_id}:{key} 接了 {len(nets)} 根线，上限 {limit} 根（{kind}）",
                                 {"terminal": term, "kind": kind, "nets": nets, "limit": limit},
                                 "改用同板备用端子或加装过渡端子"))
    return out


def _r05_spare(project, routes, g, p):
    ratio = float(p.get("min_spare_ratio", 0.1))
    out: list[Violation] = []
    for r in routes:
        n = r.net
        if not r.ok or n.cls not in ("signal", "comm"):
            continue
        if n.cores < 2:
            out.append(Violation("R05", "芯线无备用（不满足备用芯比例）", "soft", n.id,
                                 f"{n.id} 仅 {n.cores} 芯，无法满足备用芯 {ratio:.0%}",
                                 {"net": n.id, "cores": n.cores,
                                  "required_spare": math.ceil(n.cores * ratio)},
                                 "改用 4 芯及以上电缆，或按整束统一预留备用芯"))
    return out


def _r06_reach(project, routes, g, p):
    out: list[Violation] = []
    for msg in project.issues:
        out.append(Violation("R06", "柜体未接入走线架", "hard", "model", msg, {"message": msg},
                             "补画至该柜的走线架分支，或显式指定 drops"))
    for r in routes:
        if not r.ok:
            out.append(Violation("R06", "线缆无可用通道", "hard", r.net.id, f"{r.net.id}：{r.reason}",
                                 {"net": r.net.id, "cls": r.net.cls},
                                 "检查走线架的允许线类、跨房间孔洞与连通性"))
    return out


def _r07_detour(project, routes, g, p):
    ratio_limit = float(p.get("max_detour_ratio", 2.5))
    classes = set(p.get("classes", ["signal", "comm"]))
    out: list[Violation] = []
    for r in routes:
        if not r.ok or r.net.cls not in classes:
            continue
        a = project.cabinets[r.net.src_cab].center
        b = project.cabinets[r.net.dst_cab].center
        straight = dist(a, b)
        if straight < 1:
            continue
        ratio = r.length / straight
        if ratio > ratio_limit:
            out.append(Violation("R07", "绕行距离过大（线材利用率低）", "advisory", r.net.id,
                                 f"{r.net.id} 实际 {r.length / 1000:.2f} m，直线 {straight / 1000:.2f} m，"
                                 f"绕行比 {ratio:.2f}",
                                 {"net": r.net.id, "actual_m": round(r.length / 1000, 2),
                                  "straight_m": round(straight / 1000, 2), "ratio": round(ratio, 2)},
                                 "检查走线架是否缺少就近分支"))
    return out


def _r08_penetration(project, routes, g, p):
    out: list[Violation] = []
    for r in routes:
        if not r.ok:
            continue
        for i in range(len(r.points) - 1):
            hit, wx, wy = wall_crossing(r.points[i], r.points[i + 1])
            if not hit:
                continue
            ok = any(abs(pen.x - wx) <= pen.w / 2 + 1 and abs(pen.y - wy) <= pen.h / 2
                     for pen in project.penetrations)
            if not ok:
                out.append(Violation("R08", "线路穿越隔墙未经过预留孔洞", "hard", r.net.id,
                                     f"{r.net.id} 在 x={wx:.0f}, y={wy:.0f} 处穿越隔墙，该处无预留孔洞",
                                     {"net": r.net.id, "x": round(wx), "y": round(wy)},
                                     "调整走线架走向经过预留孔洞，或补设孔洞并做防火封堵"))
    return out


def _r09_consistency(project, routes, g, p):
    out: list[Violation] = []
    seen: dict[str, int] = {}
    for r in routes:
        seen[r.net.id] = seen.get(r.net.id, 0) + 1
    for nid, c in seen.items():
        if c > 1:
            out.append(Violation("R09", "同一线号出现多条路由", "hard", nid,
                                 f"{nid} 生成了 {c} 条路由", {"net": nid}, "检查配线表是否重复录入"))
    for n in project.nets:
        if n.id not in seen:
            out.append(Violation("R09", "网表线号未生成路由", "hard", n.id,
                                 f"{n.id} 未出现在路由结果中", {"net": n.id}, "重新运行求解"))
    return out


def _r10_board_usage(project, routes, g, p):
    limit = float(p.get("max_board_usage", 0.8))
    used: dict[tuple[str, str], set[str]] = {}
    for r in routes:
        if not r.ok:
            continue
        for cab_id, key in ((r.net.src_cab, r.net.src_term), (r.net.dst_cab, r.net.dst_term)):
            cab = project.cabinets[cab_id]
            t = cab.terminal(key)
            if t is None:
                continue
            used.setdefault((cab_id, t.board), set()).add(t.key)
    out: list[Violation] = []
    for cab in project.cabinets.values():
        for bid, board in cab.boards.items():
            n = len(used.get((cab.id, bid), set()))
            if board.capacity and n / board.capacity > limit:
                out.append(Violation("R10", "端子板占用率过高（无扩容余量）", "soft", f"{cab.id}:{bid}",
                                     f"{cab.name} {bid} 板占用 {n}/{board.capacity} = {n / board.capacity:.0%}，"
                                     f"超过 {limit:.0%}",
                                     {"cabinet": cab.id, "board": bid, "used": n,
                                      "capacity": board.capacity, "limit": limit},
                                     "增设端子板或调整配线分配"))
    return out


def _r11_power_ring(project, routes, g, p):
    """电源环连：受电柜的每路电源，除电源屏直供外还应有柜间环连（>=2 条且含环连）。"""
    out: list[Violation] = []
    incoming: dict[str, list] = {}
    ring_terms: set[str] = set()
    for r in routes:
        n = r.net
        if not r.ok or n.cls != "power":
            continue
        key = n.dst_term
        if key.startswith("D1-1") or key.startswith("D1-2"):
            incoming.setdefault(f"{n.dst_cab}/{key}", []).append(n)
        if n.kind == "ring":
            ring_terms.add(f"{n.dst_cab}/{n.dst_term}")
            ring_terms.add(f"{n.src_cab}/{n.src_term}")
    for term, nets in incoming.items():
        cab_id, key = term.split("/", 1)
        if len(nets) >= 2 and term in ring_terms:
            continue
        out.append(Violation("R11", "电源未形成环连（缺第二路）", "soft", term,
                             f"{cab_id} 的端子 {key} 接了 {len(nets)} 路电源，"
                             + ("有" if term in ring_terms else "无") + "柜间环连",
                             {"cabinet": cab_id, "terminal": key,
                              "nets": [n.id for n in nets],
                              "kinds": sorted({n.kind for n in nets})},
                             "从相邻柜同名电源端子串接，形成环状供电"))
    return out


def _r12_layer_gap(project, routes, g, p):
    min_gap = float(p.get("min_elev_gap", 300))
    proximity = float(p.get("proximity", 500))
    out: list[Violation] = []
    trays = project.trays
    for i in range(len(trays)):
        for j in range(i + 1, len(trays)):
            a, b = trays[i], trays[j]
            sa, sb = set(a.allowed), set(b.allowed)
            if not (({"power"} & sa and ({"signal", "comm"} & sb)) or
                    ({"power"} & sb and ({"signal", "comm"} & sa))):
                continue
            d = _min_distance(a.points, b.points)
            if d > proximity:
                continue
            gap = abs(a.elevation - b.elevation)
            if gap < min_gap:
                out.append(Violation("R12", "上下层走线架净距不足", "hard", f"{a.id} / {b.id}",
                                     f"{a.id}({a.elevation}mm) 与 {b.id}({b.elevation}mm) 平面净距 "
                                     f"{d:.0f}mm，层间净距 {gap:.0f}mm < {min_gap:.0f}mm",
                                     {"tray_a": a.id, "tray_b": b.id, "elev_a": a.elevation,
                                      "elev_b": b.elevation, "gap_mm": gap, "limit_mm": min_gap,
                                      "plan_distance_mm": round(d, 1)},
                                     "加大上下层间距至规范值，或调整走向使两层不在同一竖直面内"))
    return out


def _min_distance(pa: list[Point], pb: list[Point]) -> float:
    m = float("inf")
    for i in range(len(pa) - 1):
        for j in range(len(pb) - 1):
            m = min(m, _seg_seg_distance(pa[i], pa[i + 1], pb[j], pb[j + 1]))
    return m


def _seg_seg_distance(p1, p2, p3, p4) -> float:
    from .model import point_segment_distance
    if segments_intersect(p1, p2, p3, p4):
        return 0.0
    return min(point_segment_distance(p1, p3, p4)[0], point_segment_distance(p2, p3, p4)[0],
               point_segment_distance(p3, p1, p2)[0], point_segment_distance(p4, p1, p2)[0])


def _r13_cycle(project, routes, g, p):
    out: list[Violation] = []
    for r in routes:
        if not r.ok or len(r.points) < 4:
            continue
        seen = set()
        for pt in r.points:
            k = (round(pt[0], 1), round(pt[1], 1))
            if k in seen:
                out.append(Violation("R13", "出现环状布线", "hard", r.net.id,
                                     f"{r.net.id} 路径在 {k} 处重复经过", {"net": r.net.id, "point": k},
                                     "重算路径或检查走线架拓扑是否有环"))
                break
            seen.add(k)
    return out


def _r14_drain(project, routes, g, p):
    """排流线：凡有屏蔽电缆的柜，其 D1-17 端子必须接至接地汇集排（DLE）。"""
    out: list[Violation] = []
    shielded_cabs = {n.src_cab for n in project.nets if n.shielded} | \
                    {n.dst_cab for n in project.nets if n.shielded}
    drained = {n.src_cab for n in project.nets if n.kind == "drain"}
    for cid in sorted(shielded_cabs):
        cab = project.cabinets[cid]
        if "D1-17" not in cab.terminals:
            continue
        if cid not in drained:
            out.append(Violation("R14", "屏蔽电缆未做排流线", "hard", cid,
                                 f"{cab.name} 有屏蔽电缆，但 D1-17 未接排流线至接地汇集排",
                                 {"cabinet": cid, "terminal": "D1-17"},
                                 "从 D1-17 引排流线至 DLE/D28-1，并与 18 端子分开串接"))
        else:
            t = cab.terminals["D1-17"]
            if not t.is_drain:
                out.append(Violation("R14", "排流线接到了非专用端子", "hard", cid,
                                     f"{cab.name} 排流线未接在 17/18 专用端子上",
                                     {"cabinet": cid, "terminal": "D1-17"}, "改用 17、18 端子"))
    return out


def _r15_term_format(project, routes, g, p):
    out: list[Violation] = []
    for n in project.nets:
        for cab_id, key in ((n.src_cab, n.src_term), (n.dst_cab, n.dst_term)):
            if not TERM_RE.match(key):
                out.append(Violation("R15", "端子编号不符合三段式", "advisory", n.id,
                                     f"{n.id} 的端子「{key}」不符合 板号/列号/行号 三段式",
                                     {"net": n.id, "cabinet": cab_id, "terminal": key},
                                     "按 {柜}-{板}{列}-{行} 重编，如 C-12-104-12"))
    return out


def _r16_crossings(project, routes, g, p):
    limit = int(p.get("max_crossings", 30))
    segs = []
    for r in routes:
        if not r.ok or len(r.points) < 2:
            continue
        pts = r.points
        for i in range(len(pts) - 1):
            segs.append((r.net.id, pts[i], pts[i + 1]))
    cross = 0
    for i in range(len(segs)):
        for j in range(i + 1, len(segs)):
            if segs[i][0] == segs[j][0]:
                continue
            if segments_intersect(segs[i][1], segs[i][2], segs[j][1], segs[j][2]):
                cross += 1
    if cross > limit:
        return [Violation("R16", "同层线路交叉过多", "advisory", "layout",
                          f"平面交叉 {cross} 处，超过 {limit} 处（交叉多则施工绑扎困难）",
                          {"crossings": cross, "limit": limit},
                          "调整走线架分层或改变柜体排列，减少交叉")]
    return []


CHECKS: dict[str, Callable] = {
    "R01": _r01_mixed_tray, "R02": _r02_fill, "R03": _r03_bend, "R04": _r04_terminal_load,
    "R05": _r05_spare, "R06": _r06_reach, "R07": _r07_detour, "R08": _r08_penetration,
    "R09": _r09_consistency, "R10": _r10_board_usage, "R11": _r11_power_ring,
    "R12": _r12_layer_gap, "R13": _r13_cycle, "R14": _r14_drain,
    "R15": _r15_term_format, "R16": _r16_crossings,
}


def evaluate(project: Project, routes, g: Graph, rules: list[RuleDef]) -> list[Violation]:
    out: list[Violation] = []
    for rule in rules:
        if not rule.enabled:
            continue
        fn = CHECKS.get(rule.id)
        if fn is None:
            out.append(Violation(rule.id, rule.title, "advisory", "rule",
                                 "该规则尚未实现判定逻辑", {}, ""))
            continue
        for v in fn(project, routes, g, rule.params):
            v.title = rule.title or v.title
            if rule.clause:
                v.evidence.setdefault("clause", rule.clause)
            out.append(v)
    return out


def summarize(violations: list[Violation]) -> dict[str, int]:
    s = {"hard": 0, "soft": 0, "advisory": 0}
    for v in violations:
        s[v.severity] = s.get(v.severity, 0) + 1
    return s
