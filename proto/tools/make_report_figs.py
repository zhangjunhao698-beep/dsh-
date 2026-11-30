"""生成汇报文档用的插图（不依赖浏览器截图，全部由模型数据绘制）。"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyArrowPatch, Rectangle
import numpy as np

from railwire.model import load_project
from railwire.netlist import generate_sample
from railwire.outputs import _pts3, CLS_COLOR, CLS_NAME
from railwire.router import build_graph, route_all
from railwire.rules import evaluate, load_rules

matplotlib.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
matplotlib.rcParams["axes.unicode_minus"] = False

FIG = ROOT / "out" / "figs"
FIG.mkdir(parents=True, exist_ok=True)

proj = load_project(ROOT / "data" / "layout.json")
proj.nets = generate_sample(proj)
g = build_graph(proj)
routes, g = route_all(proj, g)
viol = evaluate(proj, routes, g, load_rules(ROOT / "data" / "rules.json"))


# ---------------------------------------------------------------- 图1 架构

def fig_arch():
    fig, ax = plt.subplots(figsize=(9.2, 5.6))
    ax.axis("off")
    ax.set_xlim(0, 100)
    ax.set_ylim(0, 62)

    layers = [
        ("① 接入层", "DXF 布置图解析（XDATA 语义）· Excel 配线表 · 电路图 DXF", "#e7f5ff", "#1c7ed6"),
        ("② 模型层", "房间/柜体/端子板/端子 · 走线架通道网络 · 线缆网表", "#e6fcf5", "#0ca678"),
        ("③ 求解层", "线类×走线方式约束 → 通道路由（Dijkstra+拥堵/拐弯）→ 车道分配 → 正交引下", "#fff4e6", "#e8590c"),
        ("④ 校验层", "16 条规则引擎：阈值数据化 · 逐条举证 · 硬性/提示/建议", "#ffe3e3", "#c92a2a"),
        ("⑤ 交互层", "2D/3D 视图 · 点柜看端子 · 点线看走向 · 旋转/透明柜", "#f3f0ff", "#6741d9"),
        ("⑥ 输出层", "DXF 布线图 · 端子接线表 · 端子板配线表 · 线材清册 · 校验报告", "#f8f9fa", "#495057"),
    ]
    y = 55
    for name, desc, fc, ec in layers:
        ax.add_patch(Rectangle((6, y - 6.2), 88, 6.2, facecolor=fc, edgecolor=ec, lw=1.2))
        ax.text(9, y - 3.1, name, fontsize=11, fontweight="bold", va="center", color=ec)
        ax.text(23, y - 3.1, desc, fontsize=8.8, va="center", color="#343a40")
        if y > 8:
            ax.annotate("", xy=(50, y - 6.6), xytext=(50, y - 7.4),
                        arrowprops=dict(arrowstyle="-|>", color="#868e96", lw=1))
        y -= 8.2
    fig.tight_layout()
    fig.savefig(FIG / "fig1_arch.png", dpi=220, facecolor="white")
    plt.close(fig)


# ---------------------------------------------------------------- 图2 平面

def fig_plan():
    fig, ax = plt.subplots(figsize=(11, 7))
    for room in proj.rooms:
        pts = room.polygon + [room.polygon[0]]
        ax.plot([p[0] for p in pts], [p[1] for p in pts], color="#343a40", lw=1.2)
        cx = sum(p[0] for p in room.polygon) / len(room.polygon)
        cy = sum(p[1] for p in room.polygon) / len(room.polygon)
        ax.text(cx, cy + 3400, room.name, ha="center", fontsize=9, color="#adb5bd")

    for pen in proj.penetrations:
        ax.add_patch(Rectangle((pen.x - pen.w / 2, pen.y - pen.h / 2), pen.w, pen.h,
                               fill=False, ec="#f59f00", ls="--", lw=0.8))

    for t in proj.trays:
        floor = t.route_type == "floor"
        ax.plot([p[0] for p in t.points], [p[1] for p in t.points],
                color="#f1e3b3" if floor else "#dee2e6", lw=8, solid_capstyle="round", zorder=1)
        ax.plot([p[0] for p in t.points], [p[1] for p in t.points],
                color="#c9a227" if floor else "#868e96", lw=0.8,
                ls=(0, (3, 3)) if floor else (0, (5, 4)), zorder=2)

    for r in routes:
        if not r.ok:
            continue
        pts = r.display or r.points
        ax.plot([p[0] for p in pts], [p[1] for p in pts],
                color=CLS_COLOR.get(r.net.cls, "#343a40"), lw=0.9, alpha=0.55, zorder=3)

    for c in proj.cabinets.values():
        ax.add_patch(Rectangle((c.x, c.y), c.w, c.d, facecolor="#e7f5ff", edgecolor="#1c7ed6",
                               lw=0.9, zorder=4))
        ax.text(c.cx, c.cy, c.code, ha="center", va="center", fontsize=7, color="#1864ab", zorder=5)
        ax.text(c.cx, c.y - 130, c.name, ha="center", va="top", fontsize=6.2, color="#495057", zorder=5)

    handles = [plt.Line2D([], [], color=v, lw=2, label=CLS_NAME[k]) for k, v in CLS_COLOR.items()]
    ax.legend(handles=handles, loc="lower right", fontsize=8, frameon=False)
    ax.set_aspect("equal")
    ax.axis("off")
    fig.tight_layout()
    fig.savefig(FIG / "fig2_plan.png", dpi=200, facecolor="white")
    plt.close(fig)


# ---------------------------------------------------------------- 图3 三维

def fig_3d():
    yaw, pitch = math.radians(38), math.radians(26)
    xs = [p[0] for r in proj.rooms for p in r.polygon]
    ys = [p[1] for r in proj.rooms for p in r.polygon]
    cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2

    def P(x, y, z):
        dx, dy = x - cx, y - cy
        rx = dx * math.cos(yaw) - dy * math.sin(yaw)
        ry = dx * math.sin(yaw) + dy * math.cos(yaw)
        return rx, ry * math.sin(pitch) + z * math.cos(pitch)

    def depth(x, y):
        dx, dy = x - cx, y - cy
        return dx * math.sin(yaw) + dy * math.cos(yaw)

    fig, ax = plt.subplots(figsize=(11, 6.6))
    for room in proj.rooms:
        pts = [P(p[0], p[1], 0) for p in room.polygon]
        ax.add_patch(plt.Polygon(pts, closed=True, facecolor="#f8f9fa", edgecolor="#adb5bd", lw=0.9))

    items = []
    for t in proj.trays:
        col = "#c9a227" if t.route_type == "floor" else ("#d9480f" if "power" in t.allowed else "#1971c2")
        for i in range(len(t.points) - 1):
            a, b = t.points[i], t.points[i + 1]
            m = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
            items.append((depth(*m), "tray", (a, b, t.elevation, col, t.id)))
    for c in proj.cabinets.values():
        items.append((depth(c.cx, c.cy), "cab", c))
    for r in routes:
        if not r.ok:
            continue
        pts = _pts3(proj, g, r)
        for a, b in zip(pts, pts[1:]):
            m = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
            items.append((depth(*m), "wire", (a, b, r.net.cls)))

    items.sort(key=lambda it: it[0])
    for _, kind, payload in items:
        if kind == "tray":
            a, b, z, col, tid = payload
            p1, p2 = P(a[0], a[1], z), P(b[0], b[1], z)
            ax.plot([p1[0], p2[0]], [p1[1], p2[1]], color=col, lw=5, alpha=0.55,
                    solid_capstyle="round", zorder=2)
        elif kind == "wire":
            a, b, cls = payload
            p1, p2 = P(*a), P(*b)
            ax.plot([p1[0], p2[0]], [p1[1], p2[1]], color=CLS_COLOR.get(cls, "#495057"),
                    lw=0.9, alpha=0.7, zorder=3)
        else:
            c = payload
            corners = [(c.x, c.y), (c.x + c.w, c.y), (c.x + c.w, c.y + c.d), (c.x, c.y + c.d)]
            base = [P(x, y, 0) for x, y in corners]
            top = [P(x, y, c.h) for x, y in corners]
            for i in range(4):
                j = (i + 1) % 4
                poly = plt.Polygon([base[i], base[j], top[j], top[i]], closed=True,
                                   facecolor="#e7f5ff", edgecolor="#adb5bd", lw=0.7,
                                   alpha=0.92, zorder=4)
                ax.add_patch(poly)
            ax.add_patch(plt.Polygon(top, closed=True, facecolor="#d0ebff", edgecolor="#adb5bd",
                                     lw=0.7, alpha=0.95, zorder=5))
            q = P(c.cx, c.cy, c.h)
            ax.text(q[0], q[1], c.name, ha="center", va="bottom", fontsize=6.5, color="#495057", zorder=6)

    # 标高标注
    for t in proj.trays:
        if t.route_type == "floor":
            continue
        p = P(t.points[0][0], t.points[0][1], t.elevation)
        ax.text(p[0] + 0.4, p[1] + 0.3, f"{t.id} {t.elevation/1000:.1f}m", fontsize=7, color="#495057")

    ax.set_aspect("equal")
    ax.axis("off")
    fig.tight_layout()
    fig.savefig(FIG / "fig3_3d.png", dpi=200, facecolor="white")
    plt.close(fig)


# ---------------------------------------------------------------- 图4 端子板

def fig_boards():
    cab = proj.cabinets["C-12"]
    fig, axes = plt.subplots(1, 2, figsize=(11, 5.4),
                             gridspec_kw={"width_ratios": [2, 3.4]})

    used = {}
    for r in routes:
        if not r.ok:
            continue
        for cid, key in ((r.net.src_cab, r.net.src_term), (r.net.dst_cab, r.net.dst_term)):
            if cid == cab.id:
                used[key] = r.net.cls

    # 零层 D1：2×18
    ax = axes[0]
    board = cab.boards["D1"]
    for r_ in range(board.rows):
        for c_ in range(board.cols):
            seq = r_ * board.cols + c_ + 1
            key = f"D1-{seq}"
            cls = used.get(key)
            ax.add_patch(Rectangle((c_ + 0.05, board.rows - r_ - 1 + 0.05), 0.9, 0.9,
                                   facecolor=CLS_COLOR.get(cls, "#f1f3f5") if cls else "#f1f3f5",
                                   edgecolor="#ced4da" if not cls else "white", lw=0.6))
            ax.text(c_ + 0.5, board.rows - r_ - 0.5, str(seq), ha="center", va="center",
                    fontsize=5.5, color="white" if cls else "#adb5bd")
    ax.set_xlim(0, board.cols)
    ax.set_ylim(0, board.rows)
    ax.set_aspect("equal")
    ax.axis("off")

    # 侧面 1 板：12×18
    ax = axes[1]
    board = cab.boards["1"]
    for r_ in range(board.rows):
        for c_ in range(board.cols):
            key = f"1{c_+1:02d}-{r_+1:02d}"
            cls = used.get(key)
            ax.add_patch(Rectangle((c_ + 0.04, board.rows - r_ - 1 + 0.04), 0.92, 0.92,
                                   facecolor=CLS_COLOR.get(cls, "#f1f3f5") if cls else "#f1f3f5",
                                   edgecolor="#ced4da" if not cls else "white", lw=0.5))
    ax.set_xlim(0, board.cols)
    ax.set_ylim(0, board.rows)
    ax.set_aspect("auto")
    ax.axis("off")
    ax.text(0.5, -1.2, "有色格 = 该端子已接线（颜色按线类）；空格 = 备用",
            fontsize=8, color="#868e96")
    fig.tight_layout()
    fig.savefig(FIG / "fig4_boards.png", dpi=220, facecolor="white")
    plt.close(fig)


# ---------------------------------------------------------------- 图5 统计

def fig_stats():
    by_cls = {}
    for r in routes:
        if r.ok:
            by_cls.setdefault(r.net.cls, 0.0)
            by_cls[r.net.cls] += r.length / 1000

    fig, axes = plt.subplots(1, 2, figsize=(11, 3.8))
    ax = axes[0]
    keys = sorted(by_cls, key=lambda k: -by_cls[k])
    ax.bar([CLS_NAME[k] for k in keys], [round(by_cls[k], 1) for k in keys],
           color=[CLS_COLOR[k] for k in keys], width=0.55)
    for i, k in enumerate(keys):
        ax.text(i, by_cls[k] + 6, f"{by_cls[k]:.0f}m", ha="center", fontsize=8)
    ax.set_ylabel("线缆总长 (m)")
    ax.spines[["top", "right"]].set_visible(False)

    ax = axes[1]
    trays = proj.trays
    fills = []
    for t in trays:
        m = max([e.fill for e in g.edges.values() if e.kind == "tray" and e.tray == t.id] or [0])
        fills.append(m)
    labels = [t.id for t in trays]
    ax.bar(labels, [f * 100 for f in fills], color=["#c9a227" if t.route_type == "floor" else "#4dabf7"
                                                    for t in trays], width=0.55)
    for i, (f, t) in enumerate(zip(fills, trays)):
        ax.text(i, f * 100 + 1.2, f"{f*100:.0f}%", ha="center", fontsize=8)
        ax.hlines(t.fill_limit * 100, i - 0.3, i + 0.3, colors="#e03131", lw=1.2, ls="--")
    ax.set_ylabel("最大填充率 (%)")
    ax.tick_params(axis="x", labelrotation=35, labelsize=8)
    ax.spines[["top", "right"]].set_visible(False)
    fig.tight_layout()
    fig.savefig(FIG / "fig5_stats.png", dpi=220, facecolor="white")
    plt.close(fig)


if __name__ == "__main__":
    fig_arch()
    fig_plan()
    fig_3d()
    fig_boards()
    fig_stats()
    print("figures:", *[p.name for p in sorted(FIG.glob("*.png"))], sep="\n  ")
