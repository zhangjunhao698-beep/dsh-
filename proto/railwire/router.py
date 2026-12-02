"""通道网络与路由求解。

核心特性：
1. 引下段正交（含端点闭区间），图上不出现斜线。
2. 线类 × 走线方式约束：接地走地面/沿墙，光缆走专用光纤槽道，电源与信号/通信走上走线架/沿墙。
3. 边权 = 长度 × 拥堵系数 + 实际转角(>15°)拐弯惩罚。
4. 车道分配（lane）：同一段走线架上的线束按车道错开，图纸上每条线可见、不重叠。
"""
from __future__ import annotations

import heapq
import math
from dataclasses import dataclass, field
from typing import Any

from .model import (CLS_NAME, Cabinet, Net, Point, Project, Tray, dist,
                    point_segment_distance, turn_angle, wall_crossing_allowed)

DROP_CAPACITY = 2500.0   # 单柜引下线束可用截面积 mm²
MAX_DROP = 4000.0        # 柜体到走线架的最大引下水平距离
BEND_PENALTY = 0.35      # 每次转线的等效长度惩罚（米）
TURN_LIMIT_DEG = 90.0
# 线类 × 走线方式：接地走地面/沿墙，光缆走专用光纤槽道，电源与信号/通信走顶部走线架
CLASS_ROUTE = {
    "ground": {"floor", "wall"},
    "fiber": {"fiber_duct"},
    "power": {"overhead", "wall"},
    "signal": {"overhead", "wall"},
    "comm": {"overhead", "wall"},
}
LANE_MIN_WIDTH = 26.0    # 车道最小间距（mm），太挤时按走线架宽均分


@dataclass
class Edge:
    id: int
    a: str
    b: str
    length: float
    allowed: tuple[str, ...]
    capacity: float
    tray: str
    route_type: str = "overhead"   # overhead | floor | wall | fiber_duct
    kind: str = "tray"             # tray | drop | riser
    limit: float = 0.4
    used: float = 0.0

    @property
    def fill(self) -> float:
        return self.used / self.capacity if self.capacity else 0.0


@dataclass
class Graph:
    nodes: dict[str, Point] = field(default_factory=dict)
    edges: dict[int, Edge] = field(default_factory=dict)
    adj: dict[str, list[tuple[int, str]]] = field(default_factory=dict)

    def add_node(self, key: str, p: Point) -> str:
        self.nodes.setdefault(key, p)
        self.adj.setdefault(key, [])
        return key

    def add_edge(self, a: str, b: str, **kw: Any) -> int:
        eid = len(self.edges)
        e = Edge(id=eid, a=a, b=b, **kw)
        self.edges[eid] = e
        self.adj[a].append((eid, b))
        self.adj[b].append((eid, a))
        return eid


@dataclass
class Route:
    net: Net
    points: list[Point]
    edges: list[int] = field(default_factory=list)
    length: float = 0.0
    bends: list[float] = field(default_factory=list)
    ok: bool = True
    reason: str = ""
    corners: int = 0
    display: list[Point] = field(default_factory=list)   # 车道偏移后的展示路径

    @property
    def max_turn(self) -> float:
        return max(self.bends) if self.bends else 0.0


# ---------------------------------------------------------------- 几何

def _key(p: Point) -> str:
    return f"N:{round(float(p[0]), 1):.1f}:{round(float(p[1]), 1):.1f}"


def _segment_intersection(p1: Point, p2: Point, p3: Point, p4: Point) -> Point | None:
    x1, y1 = p1
    x2, y2 = p2
    x3, y3 = p3
    x4, y4 = p4
    den = (x1 - x2) * (y3 - y4) - (y1 - y2) * (x3 - x4)
    if abs(den) < 1e-9:
        return None
    t = ((x1 - x3) * (y3 - y4) - (y1 - y3) * (x3 - x4)) / den
    u = ((x1 - x3) * (y1 - y2) - (y1 - y3) * (x1 - x2)) / den
    if -1e-9 <= t <= 1 + 1e-9 and -1e-9 <= u <= 1 + 1e-9:
        return (x1 + t * (x2 - x1), y1 + t * (y2 - y1))
    return None


def _cum_at(points: list[Point], idx: int) -> float:
    return sum(dist(points[k], points[k + 1]) for k in range(idx))


def _point_at(points: list[Point], along: float) -> Point:
    acc = 0.0
    for i in range(len(points) - 1):
        seg = dist(points[i], points[i + 1])
        if along <= acc + seg + 1e-6:
            r = (along - acc) / seg if seg else 0.0
            return (points[i][0] + r * (points[i + 1][0] - points[i][0]),
                    points[i][1] + r * (points[i + 1][1] - points[i][1]))
        acc += seg
    return points[-1]


def _along_of(points: list[Point], q: Point) -> float:
    best = (0.0, float("inf"))
    acc = 0.0
    for i in range(len(points) - 1):
        a, b = points[i], points[i + 1]
        seg = dist(a, b)
        if seg == 0:
            continue
        t = max(0.0, min(1.0, ((q[0] - a[0]) * (b[0] - a[0]) + (q[1] - a[1]) * (b[1] - a[1])) / (seg * seg)))
        proj = (a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1]))
        d = dist(proj, q)
        if d < best[1]:
            best = (acc + t * seg, d)
        acc += seg
    return best[0]


def orthogonal_foot(p: Point, a: Point, b: Point) -> tuple[Point, float, bool]:
    """点 p 到轴对齐线段的垂足。返回 (垂足, 距离, 垂足是否落在线段内)。"""
    horiz = abs(a[1] - b[1]) < 1e-6
    vert = abs(a[0] - b[0]) < 1e-6
    if horiz:
        y = a[1]
        x0, x1 = min(a[0], b[0]), max(a[0], b[0])
        x = p[0]
        inside = x0 - 1e-6 <= x <= x1 + 1e-6
        return (x, y), abs(p[1] - y), inside
    if vert:
        x = a[0]
        y0, y1 = min(a[1], b[1]), max(a[1], b[1])
        y = p[1]
        inside = y0 - 1e-6 <= y <= y1 + 1e-6
        return (x, y), abs(p[0] - x), inside
    d, q, _t = point_segment_distance(p, a, b)
    return q, d, True


# ---------------------------------------------------------------- 建图

def best_drop(project: Project, cab: Cabinet, tray: Tray):
    """在走线架上找"垂足落在线段内、且不穿墙"的正交引下点。"""
    best = None
    for i in range(len(tray.points) - 1):
        a, b = tray.points[i], tray.points[i + 1]
        foot, d, inside = orthogonal_foot(cab.drop_point, a, b)
        if not inside:
            continue
        if d > MAX_DROP:
            continue
        if not wall_crossing_allowed(project, cab.drop_point, foot):
            continue
        if best is None or d < best[1]:
            best = (foot, d, i)
    return best


def build_graph(project: Project) -> Graph:
    g = Graph()
    trays = project.trays

    drop_hits: dict[str, list[tuple[float, Point, str]]] = {t.id: [] for t in trays}
    for cab in project.cabinets.values():
        linked = 0
        for tray in trays:
            if cab.drops is not None and tray.id not in cab.drops:
                continue
            hit = best_drop(project, cab, tray)
            if hit is None:
                continue
            foot, d, _seg = hit
            linked += 1
            drop_hits[tray.id].append((_along_of(tray.points, foot), foot, cab.id))
        if linked == 0:
            project.issues.append(f"{cab.id}「{cab.name}」无正交引下点（走线架不在柜体正上方或距离过远），无法布线")

    for tray in trays:
        cuts: set[float] = {0.0}
        acc = 0.0
        for i in range(len(tray.points) - 1):
            acc += dist(tray.points[i], tray.points[i + 1])
            cuts.add(round(acc, 1))
        total = acc
        for i in range(len(tray.points) - 1):
            for other in trays:
                if other.id == tray.id:
                    continue
                for j in range(len(other.points) - 1):
                    hit = _segment_intersection(tray.points[i], tray.points[i + 1],
                                                other.points[j], other.points[j + 1])
                    if hit is not None:
                        cuts.add(round(_along_of(tray.points, hit), 1))
        for along, _q, _cid in drop_hits[tray.id]:
            cuts.add(round(along, 1))
        cuts = sorted(c for c in cuts if -1e-6 <= c <= total + 1e-6)
        keys = [g.add_node(_key(_point_at(tray.points, c)), _point_at(tray.points, c)) for c in cuts]
        cap = tray.inner_area
        for i in range(len(keys) - 1):
            p1, p2 = g.nodes[keys[i]], g.nodes[keys[i + 1]]
            if dist(p1, p2) < 1e-6:
                continue
            if not wall_crossing_allowed(project, p1, p2):
                project.issues.append(f"走线架 {tray.id} 有一段穿越隔墙但未经过预留孔洞，已剔除")
                continue
            g.add_edge(keys[i], keys[i + 1], length=dist(p1, p2),
                       allowed=tuple(tray.allowed), capacity=cap, tray=tray.id,
                       limit=tray.fill_limit, route_type=tray.route_type)

    for cab in project.cabinets.values():
        cab_key = g.add_node(f"C:{cab.id}", cab.drop_point)
        for tray in trays:
            if cab.drops is not None and tray.id not in cab.drops:
                continue
            hit = best_drop(project, cab, tray)
            if hit is None:
                continue
            foot, d, _seg = hit
            drop_key = _key(foot)
            if drop_key not in g.nodes:
                g.add_node(drop_key, foot)
            vertical = abs(tray.elevation - cab.h)
            g.add_edge(cab_key, drop_key, length=d + vertical,
                       allowed=tuple(tray.allowed), capacity=DROP_CAPACITY,
                       tray=tray.id, kind="drop", limit=0.8, route_type=tray.route_type)
    return g


# ---------------------------------------------------------------- 路由

def _shortest(g: Graph, src: str, dst: str, cls: str, forbid: set[int] | None = None) -> list[int] | None:
    forbid = forbid or set()
    INF = float("inf")
    dist_: dict[tuple[str, int], float] = {(src, -1): 0.0}
    parent: dict[tuple[str, int], tuple[tuple[str, int], int]] = {}
    pq: list[tuple[float, str, int]] = [(0.0, src, -1)]

    while pq:
        d, node, le = heapq.heappop(pq)
        if d > dist_.get((node, le), INF) + 1e-9:
            continue
        if node == dst:
            path: list[int] = []
            cur = (node, le)
            while cur in parent:
                prev_state, eid = parent[cur]
                path.append(eid)
                cur = prev_state
            path.reverse()
            return path
        if node.startswith("C:") and node != src:
            continue  # 线缆不得穿柜

        prev_pt = None
        if le >= 0:
            prev_e = g.edges[le]
            prev_node = prev_e.a if prev_e.b == node else prev_e.b
            prev_pt = g.nodes[prev_node]

        for eid, other in g.adj[node]:
            e = g.edges[eid]
            if eid in forbid or cls not in e.allowed:
                continue
            if e.kind == "tray" and CLASS_ROUTE.get(cls) and e.route_type not in CLASS_ROUTE[cls]:
                continue
            cong = 1.0 + 6.0 * (e.used / e.capacity) ** 4 if e.capacity else 1.0
            bend_cost = 0.0
            if prev_pt is not None:
                if turn_angle(prev_pt, g.nodes[node], g.nodes[other]) > 15.0:
                    bend_cost = BEND_PENALTY
            step = (e.length / 1000.0) * cong + bend_cost
            ns = (other, eid)
            nd = d + step
            if nd < dist_.get(ns, INF) - 1e-9:
                dist_[ns] = nd
                parent[ns] = ((node, le), eid)
                heapq.heappush(pq, (nd, other, eid))
    return None


def _path_points(g: Graph, seq: list[int], src: str) -> list[Point]:
    pts = [g.nodes[src]]
    cur = src
    for eid in seq:
        e = g.edges[eid]
        nxt = e.b if e.a == cur else e.a
        pts.append(g.nodes[nxt])
        cur = nxt
    clean = [pts[0]]
    for p in pts[1:]:
        if dist(p, clean[-1]) > 1e-6:
            clean.append(p)
    return clean


def route_all(project: Project, g: Graph | None = None) -> tuple[list[Route], Graph]:
    g = g or build_graph(project)
    order = {"ground": 0, "power": 1, "fiber": 2, "comm": 3, "signal": 4}
    nets = sorted(project.nets, key=lambda n: (order.get(n.cls, 9), -n.cable_area))

    routes: list[Route] = []
    for net in nets:
        src, dst = f"C:{net.src_cab}", f"C:{net.dst_cab}"
        if src == dst:
            p = g.nodes[src]
            routes.append(Route(net=net, points=[p, p], edges=[], length=0.0, bends=[]))
            continue
        seq = _shortest(g, src, dst, net.cls)
        if seq is None:
            routes.append(Route(net=net, points=[], edges=[], length=0.0, bends=[],
                                ok=False, reason=f"{net.cls} 类线无可用通道"))
            continue
        pts = _path_points(g, seq, src)
        length = sum(g.edges[e].length for e in seq)
        bends = [turn_angle(pts[i - 1], pts[i], pts[i + 1]) for i in range(1, len(pts) - 1)]
        for e in seq:
            g.edges[e].used += net.cable_area
        routes.append(Route(net=net, points=pts, edges=seq, length=length, bends=bends,
                            corners=sum(1 for b in bends if b > 15)))
    assign_lanes(project, routes, g)
    return routes, g


# ---------------------------------------------------------------- 车道分配

def assign_lanes(project: Project, routes: list[Route], g: Graph) -> None:
    """同一段走线架上的线按车道错开，避免图面重叠；结果写入 route.display。"""
    by_id = {r.net.id: r for r in routes if r.ok}
    order = {"ground": 0, "power": 1, "fiber": 2, "comm": 3, "signal": 4}
    tray_nets: dict[str, list[str]] = {}

    for r in routes:
        if not r.ok:
            continue
        seen: set[str] = set()
        for eid in r.edges:
            e = g.edges[eid]
            if e.kind != "tray" or e.tray in seen:
                continue
            seen.add(e.tray)
            tray_nets.setdefault(e.tray, []).append(r.net.id)

    for tray_id in tray_nets:
        tray_nets[tray_id].sort(key=lambda nid: (order.get(by_id[nid].net.cls, 9), nid))

    tray_width = {t.id: t.width for t in project.trays}
    index: dict[tuple[str, str], float] = {}
    for tray_id, nets in tray_nets.items():
        n = len(nets)
        w = tray_width.get(tray_id, 300)
        lane_w = (w - 40.0) / (n - 1) if n > 1 else 0.0
        lane_w = max(3.0, min(LANE_MIN_WIDTH, lane_w))
        for i, nid in enumerate(nets):
            index[(nid, tray_id)] = (i - (n - 1) / 2.0) * lane_w

    for r in routes:
        if not r.ok or not r.edges:
            r.display = list(r.points)
            continue
        cur = r.points[0]
        segs: list[tuple[int, Point, Point]] = []
        for eid in r.edges:
            e = g.edges[eid]
            a, b = g.nodes[e.a], g.nodes[e.b]
            p0, p1 = (a, b) if dist(cur, a) <= dist(cur, b) else (b, a)
            segs.append((eid, p0, p1))
            cur = p1

        out: list[Point] = [segs[0][1]]
        for eid, a, b in segs:
            e = g.edges[eid]
            off = index.get((r.net.id, e.tray), 0.0) if e.kind == "tray" else 0.0
            dx, dy = b[0] - a[0], b[1] - a[1]
            L = math.hypot(dx, dy)
            if L < 1e-6 or abs(off) < 1e-6:
                if dist(out[-1], b) > 1e-6:
                    out.append(b)
                continue
            nx, ny = -dy / L, dx / L
            na = (a[0] + nx * off, a[1] + ny * off)
            nb = (b[0] + nx * off, b[1] + ny * off)
            if dist(out[-1], na) > 0.5:
                out.append(na)
            out.append(nb)
        if dist(out[-1], segs[-1][2]) > 0.5:
            out.append(segs[-1][2])
        r.display = out


# ---------------------------------------------------------------- 统计

def route_summary(routes: list[Route], g: Graph) -> dict[str, Any]:
    ok = [r for r in routes if r.ok]
    by_cls: dict[str, dict[str, float]] = {}
    for r in ok:
        d = by_cls.setdefault(r.net.cls, {"count": 0, "length_m": 0.0})
        d["count"] += 1
        d["length_m"] += r.length / 1000.0
    edges = [e for e in g.edges.values() if e.kind == "tray"]
    hottest = sorted(edges, key=lambda e: e.fill, reverse=True)[:5]
    return {
        "nets": len(routes), "routed": len(ok), "failed": len(routes) - len(ok),
        "length_m": round(sum(r.length for r in ok) / 1000.0, 1),
        "corners": sum(r.corners for r in ok),
        "by_class": {k: {"count": v["count"], "length_m": round(v["length_m"], 1)}
                     for k, v in by_cls.items()},
        "hottest_edges": [{"tray": e.tray, "fill": round(e.fill, 3), "limit": e.limit,
                           "used": round(e.used), "capacity": round(e.capacity)} for e in hottest],
    }
