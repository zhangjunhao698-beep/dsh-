"""规则引擎：把规范/工艺要求变成可执行、可举证的检查（R01-R20）。

阈值全部来自 data/rules.json（设计方签认后修改），代码只实现判定逻辑。
标 clause 为"行业惯例（拟定）"的规则按通行做法拟定，签认前可置 enabled=false。
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .model import (
    EMC_POWER_SUB_CLASSES,
    Point,
    Project,
    dist,
    segments_intersect,
    turn_angle,
    wall_crossing,
)
from .router import Graph, Route, TURN_LIMIT_DEG, route_summary

# 定长补零三段式端子编号：D1-01 / P1-01 / 104-12
TERM_RE = re.compile(r"^(D\d+-\d{2}|P\d+-\d{2}|\d{3}-\d{2})$")

# 允许直接终止室外未防雷脏线的防雷/成端类机柜关键字
LIGHTNING_CAB_KEYWORDS = ("防雷", "分线", "成端", "综合柜")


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


# ---------------------------------------------------------------- 检查（R01-R20）

def _r01_mixed_tray(project, routes, g, p):
    """强弱电隔离与交直流电源分离校验（增强版）：
    1. 电源线（含等效强电的道岔 380V 动作线、信号机 220V 点灯线）严禁与弱电信号/通信/光缆同槽（hard）；
    2. 同一电源槽内若同时敷设交流 380V/220V（power_ac）与直流 24V（power_dc），提醒分槽或加金属隔板（soft）。
    """
    check_ac_dc = bool(p.get("check_ac_dc_split", True))
    out: list[Violation] = []
    by_tray_cls: dict[str, set[str]] = {}
    by_tray_power_subs: dict[str, set[str]] = {}
    by_tray_emc_power: dict[str, set[str]] = {}
    by_tray_weak: dict[str, set[str]] = {}

    for r in routes:
        if not r.ok:
            continue
        n = r.net
        sub = n.effective_sub_cls
        for eid in r.edges:
            e = g.edges[eid]
            if e.kind != "tray":
                continue
            by_tray_cls.setdefault(e.tray, set()).add(n.cls)
            if n.is_emc_power:
                tag = sub if sub in EMC_POWER_SUB_CLASSES else "power"
                by_tray_emc_power.setdefault(e.tray, set()).add(tag)
                if sub in ("power_ac", "power_dc"):
                    by_tray_power_subs.setdefault(e.tray, set()).add(sub)
            elif n.cls in ("signal", "comm", "fiber"):
                by_tray_weak.setdefault(e.tray, set()).add(n.cls)

    for tray_id in sorted(by_tray_cls):
        pwr = by_tray_emc_power.get(tray_id, set())
        weak = by_tray_weak.get(tray_id, set())
        if pwr and weak:
            mixed = sorted(pwr | weak)
            out.append(Violation(
                "R01", "电源线与信号线不得同槽敷设", "hard", tray_id,
                f"走线架 {tray_id} 同时敷设了强电/功率类({'/'.join(sorted(pwr))})与弱电类({'/'.join(sorted(weak))})线缆",
                {"tray": tray_id, "classes": sorted(by_tray_cls[tray_id]),
                 "emc_power": sorted(pwr), "weak": sorted(weak), "mixed": mixed},
                "为电源线及道岔380V/点灯220V等强电线指定独立走线架，或在槽内加装接地金属隔板并满足间距要求",
            ))

        psubs = by_tray_power_subs.get(tray_id, set())
        if check_ac_dc and {"power_ac", "power_dc"}.issubset(psubs):
            out.append(Violation(
                "R01", "交流大功率电源与直流 24V 电源同槽混敷", "soft", tray_id,
                f"走线架 {tray_id} 同时敷设了交流引入电源(power_ac)与直流 24V 电源(power_dc)",
                {"tray": tray_id, "power_sub_classes": sorted(psubs)},
                "交流大功率电源宜走下走线或加装金属隔板，与直流 24V 控制电源分开绑扎",
            ))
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
        if not r.ok or n.cls not in ("signal", "comm", "fiber"):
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
    """电源环连：受电柜的每路直流控制电源，除电源屏直供外还应有柜间环连（>=2 条且含环连）。
    交流大功率引入电源（power_ac）不强制要求做柜间环连。
    """
    out: list[Violation] = []
    incoming: dict[str, list] = {}
    ring_terms: set[str] = set()
    for r in routes:
        n = r.net
        if not r.ok or n.cls != "power":
            continue
        if n.effective_sub_cls == "power_ac":
            continue
        key = n.dst_term
        if key in ("D1-01", "D1-02", "D1-1", "D1-2"):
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
    """排流线与接地分区隔离校验（增强版）：
    1. 屏蔽电缆所在机柜必须在零层 17/18 专用端子接排流线至接地汇集排（DLE）；
    2. 17 号与 18 号排流专用端子严禁直接串接；
    3. 防雷泄流地（ground_lightning / FLE）与保护/屏蔽地（ground_protect / ground_shield / DLE）
       在汇入总接地端子箱前严禁共槽混走或混接同一汇集排。
    """
    out: list[Violation] = []
    shielded_cabs = {n.src_cab for n in project.nets if n.shielded} | \
                    {n.dst_cab for n in project.nets if n.shielded}
    drain_terms: dict[str, list[str]] = {}
    for n in project.nets:
        if n.kind == "drain":
            drain_terms.setdefault(n.src_cab, []).append(n.src_term)
            drain_terms.setdefault(n.dst_cab, []).append(n.dst_term)

        # 检查同柜 17 与 18 排流端子直接串接
        if n.src_cab == n.dst_cab:
            cab = project.cabinets.get(n.src_cab)
            if cab:
                ts = cab.terminal(n.src_term)
                td = cab.terminal(n.dst_term)
                if ts and td and ts.is_drain and td.is_drain and ts.key != td.key:
                    out.append(Violation(
                        "R14", "17/18 号排流专用端子违规直接串接", "hard", n.id,
                        f"{cab.name}({cab.id}) 线缆 {n.id} 将 {ts.key} 与 {td.key} 直接串接",
                        {"net": n.id, "cabinet": cab.id, "src_term": ts.key, "dst_term": td.key},
                        "17 与 18 端子归属不同屏蔽排流链路，应分别独立引至接地汇集排，严禁直接短接",
                    ))

    for cid in sorted(shielded_cabs):
        cab = project.cabinets[cid]
        if cab.name == "接地汇集排" or "D1-17" not in cab.terminals:
            continue
        terms = drain_terms.get(cid, [])
        if not terms:
            out.append(Violation("R14", "屏蔽电缆未做排流线", "hard", cid,
                                 f"{cab.name} 有屏蔽电缆，但未接排流线至接地汇集排",
                                 {"cabinet": cid, "expected_terminal": "D1-17/D1-18"},
                                 "从 D1-17 引排流线至 DLE/D28-1，并与 18 端子分开串接"))
            continue
        for tkey in terms:
            t = cab.terminal(tkey)
            if t is None or not t.is_drain:
                out.append(Violation("R14", "排流线接到了非专用端子", "hard", cid,
                                     f"{cab.name} 排流线接在 {tkey}，未接在 17/18 专用端子上",
                                     {"cabinet": cid, "terminal": tkey},
                                     "改用零层 17、18 专用端子（D1-17 / D1-18）"))

    # 检查防雷地（ground_lightning / FLE）与保护/屏蔽地（DLE）是否共槽或混接同一汇集排
    by_tray_gnd: dict[str, set[str]] = {}
    by_bar_gnd: dict[str, set[str]] = {}
    for r in routes:
        if not r.ok or r.net.cls != "ground":
            continue
        sub = r.net.effective_sub_cls
        if sub not in ("ground_lightning", "ground_protect", "ground_shield"):
            continue
        g_group = "FLE" if sub == "ground_lightning" else "DLE"
        for eid in r.edges:
            e = g.edges[eid]
            if e.kind == "tray":
                by_tray_gnd.setdefault(e.tray, set()).add(g_group)
        for cid in (r.net.src_cab, r.net.dst_cab):
            cab = project.cabinets.get(cid)
            if cab and ("接地" in cab.name or cab.code.upper() in ("DLE", "FLE")):
                by_bar_gnd.setdefault(cid, set()).add(g_group)

    for tray_id, groups in sorted(by_tray_gnd.items()):
        if {"FLE", "DLE"}.issubset(groups):
            out.append(Violation(
                "R14", "防雷接地线与保护/屏蔽接地线共槽混敷", "hard", tray_id,
                f"走线槽 {tray_id} 同时敷设了防雷地(FLE)与保护/屏蔽地(DLE)线缆",
                {"tray": tray_id, "ground_groups": sorted(groups)},
                "按 Q/CR 9521 §4.8.2 将防雷泄流地(FLE)与等电位/屏蔽地(DLE)分槽独立敷设",
            ))

    for cid, groups in sorted(by_bar_gnd.items()):
        if {"FLE", "DLE"}.issubset(groups):
            cab = project.cabinets[cid]
            out.append(Violation(
                "R14", "防雷地与保护/屏蔽地混接同一汇集排", "hard", cid,
                f"{cab.name}({cab.code}) 同时接入了防雷泄流地(FLE)与保护/屏蔽地(DLE)",
                {"cabinet": cid, "code": cab.code, "ground_groups": sorted(groups)},
                "防雷地须独立接至防雷接地汇集排(FLE)，汇入总接地端子箱前严禁与 DLE 混接",
            ))
    return out


def _r15_term_format(project, routes, g, p):
    out: list[Violation] = []
    for n in project.nets:
        for cab_id, key in ((n.src_cab, n.src_term), (n.dst_cab, n.dst_term)):
            if not TERM_RE.match(key):
                out.append(Violation("R15", "端子编号不符合三段式", "advisory", n.id,
                                     f"{n.id} 的端子「{key}」不符合定长三段式（如 104-12 / D1-05 / P1-01）",
                                     {"net": n.id, "cabinet": cab_id, "terminal": key},
                                     "按 {柜}-{板}{列:02d}-{行:02d} 或 D{板}-{序号:02d} 重编"))
    return out


def _r16_crossings(project, routes, g, p):
    """同层线路交叉检查：仅比较同一标高层的走线架线段，并排除共享端点的汇合线段。"""
    limit = int(p.get("max_crossings", 30))
    tray_elev = {t.id: t.elevation for t in project.trays}
    segs: list[tuple[str, float, Point, Point]] = []
    for r in routes:
        if not r.ok:
            continue
        for eid in r.edges:
            e = g.edges[eid]
            if e.kind != "tray":
                continue
            segs.append((r.net.id, tray_elev.get(e.tray, 0.0), g.nodes[e.a], g.nodes[e.b]))

    cross = 0
    for i in range(len(segs)):
        nid1, z1, p1, p2 = segs[i]
        for j in range(i + 1, len(segs)):
            nid2, z2, p3, p4 = segs[j]
            if nid1 == nid2:
                continue
            if abs(z1 - z2) > 100.0:
                continue
            if (dist(p1, p3) < 1e-3 or dist(p1, p4) < 1e-3 or
                    dist(p2, p3) < 1e-3 or dist(p2, p4) < 1e-3):
                continue
            if segments_intersect(p1, p2, p3, p4):
                cross += 1
    if cross > limit:
        return [Violation("R16", "同层线路交叉过多", "advisory", "layout",
                          f"同层平面交叉 {cross} 处，超过 {limit} 处（交叉多则施工绑扎困难）",
                          {"crossings": cross, "limit": limit},
                          "调整走线架分层或改变柜体排列，减少交叉")]
    return []


def _r17_fiber(project, routes, g, p):
    """光缆专用槽道与最小弯曲半径校验：
    1. 光缆必须敷设在专用光纤槽道（route_type == 'fiber_duct'）中，禁止与铜缆混压；
    2. 最小允许弯曲半径 R_min = max(min_radius_mm, radius_od_factor × OD)，
       路径转角不得超过 max_turn_deg，且连续两拐点间的直线段不得小于 2×R_min（防止 S 弯/急弯空间不足）。
    """
    min_r_floor = float(p.get("min_radius_mm", 60.0))
    od_factor = float(p.get("radius_od_factor", 20.0))
    max_turn = float(p.get("max_turn_deg", TURN_LIMIT_DEG))
    require_duct = bool(p.get("require_fiber_duct", True))
    out: list[Violation] = []

    for r in routes:
        if not r.ok or r.net.cls != "fiber":
            continue
        min_r = round(max(min_r_floor, od_factor * r.net.cable_od), 1)

        # 1. 专用光纤槽道检查
        if require_duct:
            bad_trays = sorted({
                g.edges[eid].tray for eid in r.edges
                if g.edges[eid].kind == "tray" and g.edges[eid].route_type != "fiber_duct"
            })
            if bad_trays:
                out.append(Violation(
                    "R17", "光缆未敷设于专用光纤槽道", "hard", r.net.id,
                    f"{r.net.id} 经过了非光纤专用槽道：{', '.join(bad_trays)}（存在受压损伤风险）",
                    {"net": r.net.id, "trays": bad_trays, "min_bend_radius_mm": min_r},
                    "将光缆改走专用光纤槽道（route_type=fiber_duct）或加装光纤保护软管",
                ))

        # 2. 弯曲半径与拐角过渡空间检查
        if r.bends:
            worst_turn = max(r.bends)
            if worst_turn > max_turn + 1e-9:
                out.append(Violation(
                    "R17", "光缆转角超限（弯曲半径不足）", "hard", r.net.id,
                    f"{r.net.id} 最大转角 {worst_turn:.0f}° > {max_turn:.0f}°，不满足最小弯曲半径 {min_r:.0f}mm 要求",
                    {"net": r.net.id, "max_turn_deg": round(worst_turn, 1),
                     "limit_deg": max_turn, "cable_od_mm": r.net.cable_od,
                     "min_bend_radius_mm": min_r},
                    f"改用 R≥{min_r:.0f}mm 弧形弯通或调整路径消除锐角折返",
                ))

        pts = r.points
        if len(pts) >= 4:
            bend_idxs = [i for i in range(1, len(pts) - 1)
                         if turn_angle(pts[i - 1], pts[i], pts[i + 1]) > 15.0]
            min_seg_req = 2.0 * min_r
            for k in range(len(bend_idxs) - 1):
                i1, i2 = bend_idxs[k], bend_idxs[k + 1]
                seg_len = sum(dist(pts[m], pts[m + 1]) for m in range(i1, i2))
                if seg_len < min_seg_req - 1e-6:
                    out.append(Violation(
                        "R17", "光缆连续拐弯间距不足（弯曲半径受限）", "hard", r.net.id,
                        f"{r.net.id} 连续两拐点间距仅 {seg_len:.0f}mm，小于 2×最小弯曲半径 {min_seg_req:.0f}mm",
                        {"net": r.net.id, "seg_mm": round(seg_len, 1),
                         "required_mm": round(min_seg_req, 1),
                         "cable_od_mm": r.net.cable_od, "min_bend_radius_mm": min_r},
                        f"拉大相邻拐点间距至 ≥{min_seg_req:.0f}mm，并配置标准圆弧弯通",
                    ))
                    break
    return out


def _r18_zpw2000(project, routes, g, p):
    """ZPW-2000 移频轨道电路防串音与分束校验（TB/T 3206 §7.6 / Q/CR 9521 §4.5.1）：
    1. 同载频发送(zpw_tx)与接收(zpw_rx)严禁共用同一根电缆（cable_group）（hard）；
    2. 同一电缆内存在 ≥2 对相同基准载频发送（或接收）线对时，必须采用内屏蔽电缆（hard）；
    3. 同一走线架同时走 zpw_tx 与 zpw_rx 时，给出槽内由内到外分束绑扎提醒（soft）；
    4. 区间综合柜零层 D1~D5 端子按“奇发偶收”核查（soft）。
    """
    check_tray_bundle = bool(p.get("check_tray_bundle", True))
    check_qzh_parity = bool(p.get("check_qzh_parity", True))
    out: list[Violation] = []

    # 按电缆编号分组（cable_group）
    by_cable: dict[str, list] = {}
    by_tray_zpw: dict[str, set[str]] = {}

    for r in routes:
        if not r.ok:
            continue
        n = r.net
        sub = n.effective_sub_cls
        if sub not in ("zpw_tx", "zpw_rx"):
            continue
        if n.cable_group:
            by_cable.setdefault(n.cable_group.strip(), []).append(n)
        for eid in r.edges:
            e = g.edges[eid]
            if e.kind == "tray":
                by_tray_zpw.setdefault(e.tray, set()).add(sub)

        # 4. 综合柜零层端子奇偶核查（左奇发送、右偶接收）
        if check_qzh_parity:
            for cid, tkey in ((n.src_cab, n.src_term), (n.dst_cab, n.dst_term)):
                cab = project.cabinets.get(cid)
                if not cab or "综合柜" not in cab.name:
                    continue
                t = cab.terminal(tkey)
                if not t or t.kind != "zero" or t.is_drain:
                    continue
                idx = t.zero_index
                if idx is None:
                    continue
                if sub == "zpw_tx" and idx % 2 == 0:
                    out.append(Violation(
                        "R18", "ZPW-2000 发送线接入综合柜零层偶数端子", "soft", n.id,
                        f"{n.id}(发送 FS) 接入 {cab.name}({cid}) 零层偶数端子 {t.key}（规范惯例：奇发偶收）",
                        {"net": n.id, "cabinet": cid, "terminal": t.key, "sub_cls": sub},
                        "调整至综合柜零层奇数端子（D*-01/03/05…），与接收线分开排列",
                    ))
                elif sub == "zpw_rx" and idx % 2 == 1:
                    out.append(Violation(
                        "R18", "ZPW-2000 接收线接入综合柜零层奇数端子", "soft", n.id,
                        f"{n.id}(接收 JS) 接入 {cab.name}({cid}) 零层奇数端子 {t.key}（规范惯例：奇发偶收）",
                        {"net": n.id, "cabinet": cid, "terminal": t.key, "sub_cls": sub},
                        "调整至综合柜零层偶数端子（D*-02/04/06…），与发送线分开排列",
                    ))

    # 1 & 2. 缆芯级防串音检查
    for cab_grp, nets in sorted(by_cable.items()):
        by_freq: dict[str, dict[str, list]] = {}
        for n in nets:
            freq = n.effective_carrier_freq or "UNKNOWN"
            sub = n.effective_sub_cls
            by_freq.setdefault(freq, {"zpw_tx": [], "zpw_rx": []})[sub].append(n)

        for freq, dirs in sorted(by_freq.items()):
            txs, rxs = dirs["zpw_tx"], dirs["zpw_rx"]
            if freq != "UNKNOWN" and txs and rxs:
                out.append(Violation(
                    "R18", "ZPW-2000 同载频发送与接收严禁共缆", "hard", cab_grp,
                    f"电缆 {cab_grp} 中同载频 {freq}Hz 同时存在发送({[x.id for x in txs]})与接收({[x.id for x in rxs]})线对",
                    {"cable_group": cab_grp, "carrier_freq": freq,
                     "tx_nets": [x.id for x in txs], "rx_nets": [x.id for x in rxs]},
                    "将同载频发送与接收线对拆至不同电缆敷设（TB/T 3206 §7.6）",
                ))
            for dir_key, items in (("zpw_tx", txs), ("zpw_rx", rxs)):
                if freq != "UNKNOWN" and len(items) >= 2:
                    unshielded = [x.id for x in items if not x.is_inner_shielded]
                    if unshielded:
                        out.append(Violation(
                            "R18", "ZPW-2000 同载频多对未采用内屏蔽电缆", "hard", cab_grp,
                            f"电缆 {cab_grp} 含 {len(items)} 对同载频 {freq}Hz {'发送' if dir_key == 'zpw_tx' else '接收'}线，"
                            f"未选型内屏蔽数字信号电缆：{', '.join(unshielded)}",
                            {"cable_group": cab_grp, "carrier_freq": freq,
                             "direction": dir_key, "nets": [x.id for x in items]},
                            "改用内屏蔽铁路数字信号电缆（如 SPTYWPL23），并避免同载频共用同一四线组",
                        ))

    # 3. 槽内发/收分束提醒
    if check_tray_bundle:
        for tray_id, subs in sorted(by_tray_zpw.items()):
            if {"zpw_tx", "zpw_rx"}.issubset(subs):
                out.append(Violation(
                    "R18", "ZPW-2000 发送与接收线同槽需分束绑扎", "soft", tray_id,
                    f"走线架 {tray_id} 同时经过 ZPW-2000 发送(FS)与接收(JS)线缆，存在近端串音风险",
                    {"tray": tray_id, "sub_classes": sorted(subs)},
                    "槽内按 Q/CR 9521 §4.5.1-3 由内到外（接收→发送→其他）分束绑扎，或改为独立通道",
                ))
    return out


def _r19_dirty_clean(project, routes, g, p):
    """室外未防雷“脏线”与室内“净线”隔离校验（Q/CR 9521 / TB 10007）：
    1. 室外未防雷引入线（outdoor_dirty）严禁与室内净线（indoor_clean 及普通室内信号/通信线）同槽混敷（hard）；
    2. 室外未防雷引入线必须至少一端终止在防雷分线柜/电缆成端柜/综合柜，严禁绕过防雷层直连联锁或组合柜（hard）。
    """
    cab_kws = tuple(p.get("lightning_cabinet_keywords", LIGHTNING_CAB_KEYWORDS))
    out: list[Violation] = []
    by_tray_dirty: dict[str, list[str]] = {}
    by_tray_clean: dict[str, list[str]] = {}

    for r in routes:
        if not r.ok:
            continue
        n = r.net
        sub = n.effective_sub_cls
        if sub == "outdoor_dirty":
            for eid in r.edges:
                e = g.edges[eid]
                if e.kind == "tray":
                    by_tray_dirty.setdefault(e.tray, []).append(n.id)

            c_src = project.cabinets.get(n.src_cab)
            c_dst = project.cabinets.get(n.dst_cab)
            src_ok = bool(c_src and any(k in c_src.name for k in cab_kws))
            dst_ok = bool(c_dst and any(k in c_dst.name for k in cab_kws))
            if not (src_ok or dst_ok):
                out.append(Violation(
                    "R19", "室外未防雷电缆绕过防雷柜直连室内设备", "hard", n.id,
                    f"室外脏线 {n.id} 连接 {c_src.name if c_src else n.src_cab} → "
                    f"{c_dst.name if c_dst else n.dst_cab}，两端均非防雷分线/成端/综合柜",
                    {"net": n.id, "src": n.src_cab, "dst": n.dst_cab},
                    "室外引入电缆必须先接入防雷分线柜或区间综合柜防雷侧，经防雷器后再引出室内净线",
                ))
        elif sub == "indoor_clean" or (n.cls in ("signal", "comm") and not n.is_emc_power):
            for eid in r.edges:
                e = g.edges[eid]
                if e.kind == "tray":
                    by_tray_clean.setdefault(e.tray, []).append(n.id)

    for tray_id, d_nets in sorted(by_tray_dirty.items()):
        c_nets = by_tray_clean.get(tray_id, [])
        if c_nets:
            out.append(Violation(
                "R19", "室外未防雷脏线与室内净线同槽混敷", "hard", tray_id,
                f"走线槽 {tray_id} 同时敷设了室外脏线({len(d_nets)}根)与室内净线({len(c_nets)}根)，存在雷电浪涌二次耦合风险",
                {"tray": tray_id, "dirty_nets": d_nets[:10], "clean_nets": c_nets[:10]},
                "室外未防雷引入电缆须走独立下走线/专用引入槽，严禁与室内已防雷软线同槽并行",
            ))
    return out


def _r20_redundancy_and_special(project, routes, g, p):
    """主备冗余双系物理分离与特种敏感弱电校验：
    1. 同 redundancy_group 的主备线缆走线架重合率超过 max_overlap_ratio（默认 0.5）时预警共因失效（soft）；
    2. 室内应答器尾缆（balise_tail）若走上走线架（overhead），提示改走下走线（soft）；
    3. 射频/同轴电缆（coax_rf）按 15×OD 复核连续拐点间距（soft）。
    """
    max_overlap = float(p.get("max_overlap_ratio", 0.5))
    coax_factor = float(p.get("coax_radius_od_factor", 15.0))
    out: list[Violation] = []

    by_red: dict[str, list[tuple[str, set[int]]]] = {}
    for r in routes:
        if not r.ok:
            continue
        n = r.net
        sub = n.effective_sub_cls

        if n.redundancy_group:
            tray_edges = {eid for eid in r.edges if g.edges[eid].kind == "tray"}
            by_red.setdefault(n.redundancy_group.strip(), []).append((n.id, tray_edges))

        if sub == "balise_tail":
            overhead_trays = sorted({
                g.edges[eid].tray for eid in r.edges
                if g.edges[eid].kind == "tray" and g.edges[eid].route_type == "overhead"
            })
            if overhead_trays:
                out.append(Violation(
                    "R20", "室内应答器尾缆走上走线架（建议下走线）", "soft", n.id,
                    f"应答器尾缆 {n.id} 经过了上走线架 {', '.join(overhead_trays)}",
                    {"net": n.id, "trays": overhead_trays},
                    "按 Q/CR 9521 §4.1.1-7 将室内应答器尾缆改走地板下走线槽（route_type=floor）",
                ))

        if sub == "coax_rf" and len(r.points) >= 4:
            min_r = round(coax_factor * n.cable_od, 1)
            pts = r.points
            bend_idxs = [i for i in range(1, len(pts) - 1)
                         if turn_angle(pts[i - 1], pts[i], pts[i + 1]) > 15.0]
            min_seg_req = 2.0 * min_r
            for k in range(len(bend_idxs) - 1):
                i1, i2 = bend_idxs[k], bend_idxs[k + 1]
                seg_len = sum(dist(pts[m], pts[m + 1]) for m in range(i1, i2))
                if seg_len < min_seg_req - 1e-6:
                    out.append(Violation(
                        "R20", "射频/同轴电缆连续拐弯间距不足（15D 弯曲半径受限）", "soft", n.id,
                        f"{n.id} 连续两拐点间距仅 {seg_len:.0f}mm，小于 2×15D = {min_seg_req:.0f}mm",
                        {"net": n.id, "seg_mm": round(seg_len, 1),
                         "required_mm": round(min_seg_req, 1), "min_bend_radius_mm": min_r},
                        f"拉大相邻拐点间距至 ≥{min_seg_req:.0f}mm，满足同轴电缆 15D 弯曲半径要求",
                    ))
                    break

    for grp, items in sorted(by_red.items()):
        if len(items) < 2:
            continue
        for i in range(len(items)):
            nid1, e1 = items[i]
            if not e1:
                continue
            for j in range(i + 1, len(items)):
                nid2, e2 = items[j]
                if not e2:
                    continue
                inter = e1 & e2
                denom = min(len(e1), len(e2))
                overlap = len(inter) / denom if denom else 0.0
                if overlap > max_overlap + 1e-9:
                    shared_trays = sorted({g.edges[eid].tray for eid in inter})
                    out.append(Violation(
                        "R20", "主备冗余双系线缆共路径比例过高", "soft", f"{grp}({nid1}/{nid2})",
                        f"冗余组 {grp} 的 {nid1} 与 {nid2} 走线架路段重合度达 {overlap:.0%}（上限 {max_overlap:.0%}），"
                        f"共用槽道：{', '.join(shared_trays)}",
                        {"redundancy_group": grp, "nets": [nid1, nid2],
                         "overlap_ratio": round(overlap, 3), "limit": max_overlap,
                         "shared_trays": shared_trays},
                        "为主备双系规划不同侧/不同层走线架路由，降低单点机械损伤或火灾共因失效风险",
                    ))
    return out


CHECKS: dict[str, Callable] = {
    "R01": _r01_mixed_tray, "R02": _r02_fill, "R03": _r03_bend, "R04": _r04_terminal_load,
    "R05": _r05_spare, "R06": _r06_reach, "R07": _r07_detour, "R08": _r08_penetration,
    "R09": _r09_consistency, "R10": _r10_board_usage, "R11": _r11_power_ring,
    "R12": _r12_layer_gap, "R13": _r13_cycle, "R14": _r14_drain,
    "R15": _r15_term_format, "R16": _r16_crossings, "R17": _r17_fiber,
    "R18": _r18_zpw2000, "R19": _r19_dirty_clean, "R20": _r20_redundancy_and_special,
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
