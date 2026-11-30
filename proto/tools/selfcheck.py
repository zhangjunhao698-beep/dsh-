import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from railwire.model import load_project
from railwire.netlist import generate_sample
from railwire.outputs import _pts3
from railwire.router import build_graph, route_all
from railwire.rules import evaluate, load_rules
import collections

proj = load_project(Path(__file__).parent / "data" / "layout.json")
proj.nets = generate_sample(proj)
g = build_graph(proj)
routes, g = route_all(proj, g)
rules = load_rules(Path(__file__).parent / "data" / "rules.json")
viol = evaluate(proj, routes, g, rules)


def overlap_len(a, b, cab):
    """线段与柜体矩形内部的重叠长度（mm），边界接触不算。"""
    x0, x1 = cab.x, cab.x + cab.w
    y0, y1 = cab.y, cab.y + cab.d
    ts = [0.0, 1.0]
    dx, dy = b[0] - a[0], b[1] - a[1]
    for (p0, p1, lo, hi) in ((a[0], b[0], x0, x1), (a[1], b[1], y0, y1)):
        if abs(p1 - p0) > 1e-9:
            for bound in (lo, hi):
                t = (bound - p0) / (p1 - p0)
                if 0 < t < 1:
                    ts.append(t)
    ts.sort()
    total = 0.0
    for t0, t1 in zip(ts, ts[1:]):
        tm = (t0 + t1) / 2
        x, y = a[0] + dx * tm, a[1] + dy * tm
        if x0 + 1 < x < x1 - 1 and y0 + 1 < y < y1 - 1:
            total += (t1 - t0) * (dx * dx + dy * dy) ** 0.5
    return total


hits = []
for r in routes:
    if not r.ok:
        continue
    pts = _pts3(proj, g, r)
    for a, b in zip(pts, pts[1:]):
        if abs(a[2] - b[2]) > 1e-6:
            continue
        for c in proj.cabinets.values():
            if a[2] < c.h - 1:
                ov = overlap_len((a[0], a[1]), (b[0], b[1]), c)
                if ov > 200:
                    hits.append((r.net.id, r.net.cls, c.id, round(a[2]), round(ov)))
print(f"[3b] 真正穿柜的水平段（重叠>200mm）: {len(hits)}")
for h in hits[:10]:
    print("    ", h)

print("[6] 违规:", dict(collections.Counter(v.rule_id for v in viol)))
for v in viol:
    if v.rule_id == "R11":
        print("   R11:", v.target, "|", v.detail[:70])
