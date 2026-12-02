"""输出层：JSON 状态（含 2D/3D 数据）、SVG 平面图、HTML 报告、Excel、DXF、PNG。"""
from __future__ import annotations

import html
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from .model import CLS_NAME, Point, Project, dist
from .router import Graph, Route, route_summary
from .rules import Violation

ROUTE_TYPE_NAME = {
    "overhead": "上走线架",
    "fiber_duct": "专用光纤槽道",
    "floor": "地面走线槽",
    "wall": "沿墙线槽",
    "riser": "柜顶引下",
}

CLS_COLOR = {
    "power": "#d9480f",
    "signal": "#1971c2",
    "comm": "#2f9e44",
    "fiber": "#9c36b5",
    "ground": "#868e96",
}
SEV_NAME = {"hard": "硬性", "soft": "提示", "advisory": "建议"}


# ---------------------------------------------------------------- 工具

def _pts3(project: Project, g: Graph, r: Route) -> list[list[float]]:
    """生成带高度的路径点（引下段画成 L 形，按节点键严格区分机柜端与走线架端）。"""
    if not r.ok or not r.edges:
        return []

    trays = {t.id: t for t in project.trays}
    cur_node = f"C:{r.net.src_cab}"
    out: list[list[float]] = []

    for eid in r.edges:
        e = g.edges[eid]
        u, v = (e.a, e.b) if e.a == cur_node else (e.b, e.a)
        p0, p1 = g.nodes[u], g.nodes[v]
        tray = trays.get(e.tray)
        ztop = tray.elevation if tray else 2000.0

        if e.kind == "drop":
            if u.startswith("C:"):          # 柜 → 架
                c0 = project.cabinets.get(u[2:])
                z0 = c0.h if c0 else ztop
                out.append([p0[0], p0[1], z0])
                out.append([p0[0], p0[1], ztop])
                out.append([p1[0], p1[1], ztop])
            elif v.startswith("C:"):        # 架 → 柜
                c1 = project.cabinets.get(v[2:])
                z1 = c1.h if c1 else ztop
                out.append([p0[0], p0[1], ztop])
                out.append([p1[0], p1[1], ztop])
                out.append([p1[0], p1[1], z1])
            else:
                out.append([p0[0], p0[1], ztop])
                out.append([p1[0], p1[1], ztop])
        else:
            if not out:
                out.append([p0[0], p0[1], ztop])
            out.append([p1[0], p1[1], ztop])
        cur_node = v

    clean = [out[0]]
    for q in out[1:]:
        if abs(q[0] - clean[-1][0]) > 1e-6 or abs(q[1] - clean[-1][1]) > 1e-6 or abs(q[2] - clean[-1][2]) > 1e-6:
            clean.append(q)
    return clean


def _path_types(r: Route, g: Graph, project: Project) -> list[dict]:
    """每根线经过的走线方式与长度：上走线架 / 专用光纤槽道 / 地面线槽 / 柜顶引下。"""
    tray_type = {t.id: t.route_type for t in project.trays}
    acc: dict[str, float] = {}
    order: list[str] = []
    trays = {t.id: t for t in project.trays}
    cabs = project.cabinets
    for eid in r.edges:
        e = g.edges[eid]
        if e.kind == "drop":
            tray = trays.get(e.tray)
            cab_id = e.a[2:] if e.a.startswith("C:") else (e.b[2:] if e.b.startswith("C:") else None)
            cab = cabs.get(cab_id)
            vert = abs(tray.elevation - cab.h) / 1000.0 if (tray and cab) else 0.0
            horiz = max(0.0, e.length / 1000.0 - vert)
            for key, val in (("riser", vert), (tray.route_type if tray else "overhead", horiz)):
                if key not in acc:
                    order.append(key)
                    acc[key] = 0.0
                acc[key] += val
            continue
        key = tray_type.get(e.tray, "overhead")
        if key not in acc:
            order.append(key)
            acc[key] = 0.0
        acc[key] += e.length / 1000.0
    return [{"type": k, "label": ROUTE_TYPE_NAME.get(k, k), "length_m": round(acc[k], 2)} for k in order]


def _tray_load(g: Graph, tray_id: str) -> float:
    fills = [e.fill for e in g.edges.values() if e.kind == "tray" and e.tray == tray_id]
    return round(max(fills), 3) if fills else 0.0


# ---------------------------------------------------------------- JSON 状态

def state_dict(project: Project, routes: list[Route], g: Graph,
               violations: list[Violation], netlist_issues: list[str] | None = None) -> dict[str, Any]:
    summary = route_summary(routes, g)

    used: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for r in routes:
        if not r.ok:
            continue
        used[r.net.src_cab][r.net.src_term].append(r.net.id)
        used[r.net.dst_cab][r.net.dst_term].append(r.net.id)

    cabinets = []
    for c in project.cabinets.values():
        boards = []
        for bid, b in c.boards.items():
            b_used = [k for k in used.get(c.id, {}) if c.terminal(k) is not None
                      and c.terminal(k).board == bid]
            boards.append({**b.grid(), "used": len(b_used)})
        cabinets.append({
            "id": c.id, "code": c.code, "name": c.name,
            "x": c.x, "y": c.y, "w": c.w, "d": c.d, "h": c.h, "facing": c.facing,
            "drop": [round(c.drop_point[0], 1), round(c.drop_point[1], 1)],
            "boards": boards,
            "terminals": {k: v for k, v in used.get(c.id, {}).items()},
        })

    routes_out = []
    for r in routes:
        if not r.ok:
            continue
        routes_out.append({
            "net": r.net.id, "cls": r.net.cls, "kind": r.net.kind,
            "src": r.net.src_cab, "dst": r.net.dst_cab,
            "src_term": r.net.src_term, "dst_term": r.net.dst_term,
            "src_tid": (project.cabinets[r.net.src_cab].terminal(r.net.src_term).id
                         if project.cabinets[r.net.src_cab].terminal(r.net.src_term) else ""),
            "dst_tid": (project.cabinets[r.net.dst_cab].terminal(r.net.dst_term).id
                         if project.cabinets[r.net.dst_cab].terminal(r.net.dst_term) else ""),
            "note": r.net.note, "cores": r.net.cores, "core": r.net.core_mm2,
            "shielded": r.net.shielded, "od": r.net.cable_od,
            "min_bend_r": r.net.min_bend_radius,
            "length_m": round(r.length / 1000, 2), "corners": r.corners,
            "path": _path_types(r, g, project),
            "points": [[round(x, 1), round(y, 1)] for x, y in (r.display or r.points)],
            "pts3": [[round(x, 1), round(y, 1), round(z, 1)] for x, y, z in _pts3(project, g, r)],
        })

    groups: dict[tuple[str, str], list[str]] = defaultdict(list)
    seg_map: dict[tuple[str, str], set[int]] = defaultdict(set)
    for r in routes:
        if not r.ok:
            continue
        seen = set()
        for eid in r.edges:
            e = g.edges[eid]
            if e.kind != "tray" or e.tray in seen:
                continue
            seen.add(e.tray)
            groups[(e.tray, r.net.cls)].append(r.net.id)
            seg_map[(e.tray, r.net.cls)].add(eid)
    bundles = []
    for (tray_id, cls), nets in groups.items():
        tray = next((t for t in project.trays if t.id == tray_id), None)
        if tray is None:
            continue
        segs = []
        for eid in sorted(seg_map[(tray_id, cls)]):
            e = g.edges[eid]
            a, b = g.nodes[e.a], g.nodes[e.b]
            segs.append([[round(a[0], 1), round(a[1], 1)], [round(b[0], 1), round(b[1], 1)]])
        bundles.append({"tray": tray_id, "cls": cls, "count": len(nets),
                        "count_ring": sum(1 for r in routes if r.net.id in nets and r.net.kind == "ring"),
                        "points": tray.points, "segs": segs, "nets": sorted(nets)})

    return {
        "meta": project.meta,
        "bundles": bundles,
        "stats": {**project.stats(), **summary, "violations": len(violations),
                  "hard": sum(1 for v in violations if v.severity == "hard")},
        "rooms": [{"id": r.id, "name": r.name, "polygon": r.polygon, "floor": r.floor}
                  for r in project.rooms],
        "penetrations": [{"id": p.id, "x": p.x, "y": p.y, "w": p.w, "h": p.h}
                         for p in project.penetrations],
        "trays": [{"id": t.id, "name": t.name, "points": t.points, "allowed": t.allowed,
                   "route_type": t.route_type, "route_label": ROUTE_TYPE_NAME.get(t.route_type, t.route_type),
                   "elevation": t.elevation, "width": t.width, "height": t.height,
                   "inner_area": round(t.inner_area, 1), "fill_limit": t.fill_limit,
                   "load_ratio": _tray_load(g, t.id)} for t in project.trays],
        "cabinets": cabinets,
        "routes": routes_out,
        "violations": [v.as_dict() for v in violations],
        "netlist_issues": netlist_issues or [],
    }


# ---------------------------------------------------------------- SVG

def _svg_plan(project: Project, routes: list[Route], width: int = 1400) -> str:
    xs = [p[0] for r in project.rooms for p in r.polygon]
    ys = [p[1] for r in project.rooms for p in r.polygon]
    x0, x1 = min(xs) - 400, max(xs) + 400
    y0, y1 = min(ys) - 400, max(ys) + 400
    W, H = x1 - x0, y1 - y0
    scale = width / W
    height = int(H * scale)

    def X(x): return (x - x0) * scale
    def Y(y): return (y1 - y) * scale

    out = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" '
           f'height="{height}" font-family="Microsoft YaHei, Segoe UI, sans-serif">',
           f'<rect width="{width}" height="{height}" fill="#fff"/>']

    for r in project.rooms:
        pts = " ".join(f"{X(x):.1f},{Y(y):.1f}" for x, y in r.polygon)
        out.append(f'<polygon points="{pts}" fill="#f8f9fa" stroke="#495057" stroke-width="1.4"/>')
        cx = sum(X(x) for x, _ in r.polygon) / len(r.polygon)
        cy = sum(Y(y) for _, y in r.polygon) / len(r.polygon)
        out.append(f'<text x="{cx:.0f}" y="{cy - 10:.0f}" text-anchor="middle" font-size="14" '
                   f'fill="#868e96">{html.escape(r.name)}</text>')

    for pen in project.penetrations:
        out.append(f'<rect x="{X(pen.x - pen.w / 2):.1f}" y="{Y(pen.y + pen.h / 2):.1f}" '
                   f'width="{pen.w * scale:.1f}" height="{pen.h * scale:.1f}" fill="none" '
                   f'stroke="#fab005" stroke-dasharray="4 3"/>')

    for t in project.trays:
        pts = " ".join(f"{X(x):.1f},{Y(y):.1f}" for x, y in t.points)
        bg = "#fff3bf" if t.route_type == "fiber_duct" else "#dee2e6"
        fg = "#f08c00" if t.route_type == "fiber_duct" else "#adb5bd"
        out.append(f'<polyline points="{pts}" fill="none" stroke="{bg}" stroke-width="9" '
                   f'stroke-linecap="round" stroke-linejoin="round"/>')
        out.append(f'<polyline points="{pts}" fill="none" stroke="{fg}" stroke-width="1" '
                   f'stroke-dasharray="7 5"/>')
        mid = t.points[len(t.points) // 2] if len(t.points) > 1 else t.points[0]
        out.append(f'<text x="{X(mid[0]):.0f}" y="{Y(mid[1]) - 7:.0f}" font-size="9" '
                   f'fill="{fg}">{html.escape(t.id)}</text>')

    for r in routes:
        pts = r.display or r.points
        if not r.ok or len(pts) < 2:
            continue
        d = " ".join(f"{X(x):.1f},{Y(y):.1f}" for x, y in pts)
        out.append(f'<polyline points="{d}" fill="none" stroke="{CLS_COLOR.get(r.net.cls, "#343a40")}" '
                   f'stroke-width="1.5" opacity="0.72" stroke-linejoin="round"/>')

    for c in project.cabinets.values():
        out.append(f'<rect x="{X(c.x):.1f}" y="{Y(c.y + c.d):.1f}" width="{c.w * scale:.1f}" '
                   f'height="{c.d * scale:.1f}" fill="#e7f5ff" stroke="#1c7ed6" stroke-width="1"/>')
        out.append(f'<text x="{X(c.cx):.0f}" y="{Y(c.cy) + 3:.0f}" text-anchor="middle" font-size="7.5" '
                   f'fill="#1864ab">{c.code}</text>')
        out.append(f'<text x="{X(c.cx):.0f}" y="{Y(c.y) - 4:.0f}" text-anchor="middle" font-size="7" '
                   f'fill="#495057">{html.escape(c.name)}</text>')

    lx, ly = 14, 16
    lw = 12 + len(CLS_COLOR) * 48
    out.append(f'<rect x="{lx - 8}" y="{ly - 12}" width="{lw}" height="26" fill="#fff" stroke="#dee2e6"/>')
    for i, (cls, color) in enumerate(CLS_COLOR.items()):
        out.append(f'<line x1="{lx + i * 48}" y1="{ly}" x2="{lx + i * 48 + 18}" y2="{ly}" '
                   f'stroke="{color}" stroke-width="3"/>')
        out.append(f'<text x="{lx + i * 48 + 22}" y="{ly + 4}" font-size="9" fill="#495057">'
                   f'{CLS_NAME[cls]}</text>')
    out.append("</svg>")
    return "\n".join(out)


def write_svg(project: Project, routes: list[Route], path: str | Path) -> Path:
    Path(path).write_text(_svg_plan(project, routes), encoding="utf-8")
    return Path(path)


# ---------------------------------------------------------------- HTML 报告

def write_html(project: Project, routes: list[Route], violations: list[Violation],
               stats: dict[str, Any], path: str | Path, svg_path: str | Path | None = None) -> Path:
    svg = Path(svg_path).read_text(encoding="utf-8") if svg_path and Path(svg_path).exists() \
        else _svg_plan(project, routes)
    rows = []
    for v in sorted(violations, key=lambda x: {"hard": 0, "soft": 1, "advisory": 2}[x.severity]):
        rows.append(
            f"<tr class='{v.severity}'><td><span class='badge {v.severity}'>{SEV_NAME[v.severity]}</span></td>"
            f"<td>{html.escape(v.rule_id)}</td><td>{html.escape(v.title)}</td>"
            f"<td>{html.escape(v.target)}</td><td>{html.escape(v.detail)}</td>"
            f"<td class='mono'>{html.escape(json.dumps(v.evidence, ensure_ascii=False))}</td>"
            f"<td>{html.escape(v.fix_hint)}</td></tr>")
    if not rows:
        rows.append("<tr><td colspan='7'>未发现违规（注意：未启用或未实现的规则不在检查范围内）</td></tr>")

    cards = "".join(
        f"<div class='card'><div class='k'>{html.escape(str(k))}</div><div class='v'>{html.escape(str(v))}</div></div>"
        for k, v in [("线缆条数", stats.get("nets")), ("已布线", stats.get("routed")),
                     ("总长 m", stats.get("length_m")), ("硬性违规", stats.get("hard")),
                     ("端子数", stats.get("terminals")), ("端子板数", stats.get("boards"))])

    doc = f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"/>
<title>布线校验报告 · {html.escape(project.meta.get('project', ''))}</title>
<style>
 body{{font-family:"Microsoft YaHei",Segoe UI,sans-serif;margin:24px;color:#212529}}
 h1{{font-size:20px;margin:0 0 4px}} .sub{{color:#868e96;font-size:12px;margin-bottom:16px}}
 .cards{{display:flex;gap:12px;margin:16px 0;flex-wrap:wrap}}
 .card{{border:1px solid #dee2e6;border-radius:8px;padding:10px 14px;min-width:100px}}
 .card .k{{font-size:11px;color:#868e96}} .card .v{{font-size:19px;font-weight:600}}
 table{{border-collapse:collapse;width:100%;font-size:12px}}
 th,td{{border-bottom:1px solid #e9ecef;padding:6px 8px;text-align:left;vertical-align:top}}
 th{{background:#f8f9fa}} .mono{{font-family:Consolas,monospace;font-size:11px;max-width:320px;word-break:break-all}}
 .badge{{padding:1px 6px;border-radius:10px;font-size:11px}}
 .badge.hard{{background:#ffe3e3;color:#c92a2a}} .badge.soft{{background:#fff3bf;color:#e67700}}
 .badge.advisory{{background:#e7f5ff;color:#1864ab}} tr.hard td{{background:#fff5f5}}
 .note{{background:#f8f9fa;border-left:3px solid #adb5bd;padding:8px 12px;font-size:12px;margin-top:16px}}
</style></head><body>
<h1>室内布线校验报告</h1>
<div class="sub">{html.escape(project.meta.get('project', ''))} · 生成于 {html.escape(str(stats.get('generated_at', '')))}</div>
<div class="cards">{cards}</div>
{svg}
<h2 style="font-size:15px;margin-top:18px">校验明细</h2>
<table><thead><tr><th>级别</th><th>规则</th><th>名称</th><th>对象</th><th>说明</th><th>证据</th><th>建议</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table>
<div class="note">规则阈值来自 <code>data/rules.json</code>；标「行业惯例（拟定）」的条款需设计方签认。
系统只对已实现判定逻辑且已启用的规则负责。</div>
</body></html>"""
    Path(path).write_text(doc, encoding="utf-8")
    return Path(path)


# ---------------------------------------------------------------- Excel

def _style_header(ws) -> None:
    from openpyxl.styles import Font, PatternFill
    fill = PatternFill("solid", fgColor="F1F3F5")
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = fill
    ws.freeze_panes = "A2"


def write_xlsx_terminal_table(project: Project, routes: list[Route], path: str | Path) -> Path:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "端子接线表"
    ws.append(["线号", "用途", "起点柜", "起点柜名称", "起点端子", "起点端子编号",
               "终点柜", "终点柜名称", "终点端子", "终点端子编号",
               "线类", "线径mm²", "芯数", "屏蔽", "长度m", "拐点", "备注"])
    for r in sorted((x for x in routes if x.ok), key=lambda x: x.net.id):
        n = r.net
        sc, dc = project.cabinets[n.src_cab], project.cabinets[n.dst_cab]
        st, dt = sc.terminal(n.src_term), dc.terminal(n.dst_term)
        ws.append([n.id, {"normal": "普通", "ring": "电源环连", "drain": "排流线"}.get(n.kind, n.kind),
                   n.src_cab, sc.name, n.src_term, st.id if st else "",
                   n.dst_cab, dc.name, n.dst_term, dt.id if dt else "",
                   CLS_NAME.get(n.cls, n.cls), n.core_mm2, n.cores, "是" if n.shielded else "否",
                   round(r.length / 1000, 2), r.corners, n.note])
    _style_header(ws)
    for col, w in zip("ABCDEFGHIJKLMNOPQ",
                      [10, 10, 9, 15, 9, 14, 9, 15, 9, 14, 7, 8, 6, 6, 8, 6, 26]):
        ws.column_dimensions[col].width = w
    wb.save(path)
    return Path(path)


def write_xlsx_boards(project: Project, routes: list[Route], path: str | Path) -> Path:
    from openpyxl import Workbook

    used: dict[tuple[str, str], dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for r in routes:
        if not r.ok:
            continue
        sc, dc = project.cabinets[r.net.src_cab], project.cabinets[r.net.dst_cab]
        st, dt = sc.terminal(r.net.src_term), dc.terminal(r.net.dst_term)
        if st:
            used[(sc.id, st.board)][st.key].append(f"{r.net.id}→{dc.name}:{dt.key if dt else '?'}")
        if dt:
            used[(dc.id, dt.board)][dt.key].append(f"{r.net.id}←{sc.name}:{st.key if st else '?'}")

    wb = Workbook()
    ws = wb.active
    ws.title = "端子板配线表"
    ws.append(["柜体", "板号", "版面", "用途", "端子号", "端子编号", "接线（线号 + 对端）", "占用"])
    for cab in project.cabinets.values():
        for bid, board in cab.boards.items():
            entries = used.get((cab.id, bid), {})
            for key, terms in sorted(entries.items()):
                t = cab.terminal(key)
                ws.append([f"{cab.id} {cab.name}", bid, board.layout, board.purpose, key,
                           t.id if t else "", "；".join(terms), len(terms)])
    _style_header(ws)
    for col, w in zip("ABCDEFGH", [18, 8, 9, 20, 10, 16, 56, 6]):
        ws.column_dimensions[col].width = w
    wb.save(path)
    return Path(path)


def write_xlsx_bom(project: Project, routes: list[Route], path: str | Path) -> Path:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "线材清册"
    ws.append(["线类", "线径mm²", "芯数", "屏蔽", "根数", "净长m", "含余量m(×1.05)", "估算外径mm"])
    agg: dict[tuple, list[float]] = defaultdict(lambda: [0, 0.0, 0.0])
    for r in routes:
        if not r.ok:
            continue
        n = r.net
        key = (CLS_NAME.get(n.cls, n.cls), n.core_mm2, n.cores, "是" if n.shielded else "否")
        agg[key][0] += 1
        agg[key][1] += r.length / 1000
        agg[key][2] = n.cable_od
    for (cls, core, cores, shield), (cnt, length, od) in sorted(agg.items()):
        ws.append([cls, core, cores, shield, cnt, round(length, 2), round(length * 1.05, 2), od])
    _style_header(ws)
    for col, w in zip("ABCDEFGH", [10, 10, 8, 8, 8, 10, 14, 12]):
        ws.column_dimensions[col].width = w
    wb.save(path)
    return Path(path)


def write_xlsx_violations(violations: list[Violation], path: str | Path) -> Path:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "校验报告"
    ws.append(["级别", "规则", "名称", "对象", "说明", "证据", "建议"])
    for v in violations:
        ws.append([SEV_NAME[v.severity], v.rule_id, v.title, v.target, v.detail,
                   json.dumps(v.evidence, ensure_ascii=False), v.fix_hint])
    _style_header(ws)
    for col, w in zip("ABCDEFG", [8, 8, 28, 20, 48, 48, 34]):
        ws.column_dimensions[col].width = w
    wb.save(path)
    return Path(path)


def write_rules_sheet(rules, path: str | Path) -> Path:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "规则签认表"
    ws.append(["规则ID", "规则名称", "依据条款（设计方填）", "阈值参数", "严重度",
               "是否启用", "签认人", "签认日期", "意见"])
    for r in rules:
        ws.append([r.id, r.title, r.clause, json.dumps(r.params, ensure_ascii=False),
                   r.severity, "是" if r.enabled else "否", "", "", ""])
    _style_header(ws)
    for col, w in zip("ABCDEFGHI", [8, 32, 36, 34, 8, 9, 10, 12, 24]):
        ws.column_dimensions[col].width = w
    note = wb.create_sheet("填表说明")
    for row in [["说明"],
                ["1. 依据条款填到条号；不能填条号的规则，建议在 rules.json 里置 enabled=false"],
                ["2. 标「行业惯例（拟定）」的是按通行做法拟的阈值，需你方确认"],
                ["3. 阈值改完同步更新 data/rules.json"],
                ["4. 系统只对已启用且已签认的规则负责"]]:
        note.append(row)
    note.column_dimensions["A"].width = 100
    wb.save(path)
    return Path(path)


# ---------------------------------------------------------------- DXF / PNG

def write_dxf_overlay(project: Project, routes: list[Route], src_dxf: str | Path | None,
                      path: str | Path) -> Path:
    import ezdxf

    if src_dxf and Path(src_dxf).exists():
        doc = ezdxf.readfile(str(src_dxf))
    else:
        doc = ezdxf.new("R2010", setup=True)
        msp = doc.modelspace()
        for r in project.rooms:
            msp.add_lwpolyline(r.polygon + [r.polygon[0]], dxfattribs={"layer": "ROOM"})
        for c in project.cabinets.values():
            msp.add_lwpolyline(c.corner() + [c.corner()[0]], dxfattribs={"layer": "CABINET"})

    if "SIG-WIRING" not in doc.layers:
        doc.layers.add("SIG-WIRING", color=1)
    if "SIG-WIRING-TXT" not in doc.layers:
        doc.layers.add("SIG-WIRING-TXT", color=3)

    msp = doc.modelspace()
    for r in routes:
        pts = r.display or r.points
        if not r.ok or len(pts) < 2:
            continue
        msp.add_lwpolyline([(x, y) for x, y in pts],
                           dxfattribs={"layer": "SIG-WIRING",
                                       "color": {"power": 1, "signal": 5, "comm": 3,
                                                 "fiber": 6, "ground": 8}.get(r.net.cls, 7)})
    doc.saveas(str(path))
    return Path(path)


def write_png(project: Project, routes: list[Route], path: str | Path, dpi: int = 170) -> Path:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle

    matplotlib.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "Noto Sans CJK SC", "DejaVu Sans"]
    matplotlib.rcParams["axes.unicode_minus"] = False

    fig, ax = plt.subplots(figsize=(13, 8.5))
    for room in project.rooms:
        pts = room.polygon + [room.polygon[0]]
        ax.plot([p[0] for p in pts], [p[1] for p in pts], color="#343a40", lw=1.2)
        cx = sum(p[0] for p in room.polygon) / len(room.polygon)
        cy = sum(p[1] for p in room.polygon) / len(room.polygon)
        ax.text(cx, cy + 3500, room.name, ha="center", fontsize=9, color="#adb5bd")

    for pen in project.penetrations:
        ax.add_patch(Rectangle((pen.x - pen.w / 2, pen.y - pen.h / 2), pen.w, pen.h,
                               fill=False, ec="#f59f00", ls="--", lw=0.8))

    for t in project.trays:
        bg = "#fff3bf" if t.route_type == "fiber_duct" else "#dee2e6"
        fg = "#f08c00" if t.route_type == "fiber_duct" else "#868e96"
        ax.plot([p[0] for p in t.points], [p[1] for p in t.points],
                color=bg, lw=8, solid_capstyle="round", zorder=1)
        ax.plot([p[0] for p in t.points], [p[1] for p in t.points],
                color=fg, lw=0.8, ls=(0, (5, 4)), zorder=2)

    for r in routes:
        if not r.ok:
            continue
        pts = r.display or r.points
        ax.plot([p[0] for p in pts], [p[1] for p in pts],
                color=CLS_COLOR.get(r.net.cls, "#343a40"), lw=0.9, alpha=0.55, zorder=3)

    for c in project.cabinets.values():
        ax.add_patch(Rectangle((c.x, c.y), c.w, c.d, facecolor="#e7f5ff", edgecolor="#1c7ed6",
                               lw=0.9, zorder=4))
        ax.text(c.cx, c.cy, f"{c.code}", ha="center", va="center", fontsize=7,
                color="#1864ab", zorder=5)
        ax.text(c.cx, c.y - 120, c.name, ha="center", va="top", fontsize=6, color="#495057", zorder=5)

    ax.set_aspect("equal")
    ax.axis("off")
    handles = [plt.Line2D([], [], color=v, lw=2, label=CLS_NAME[k]) for k, v in CLS_COLOR.items()]
    ax.legend(handles=handles, loc="lower right", fontsize=8, frameon=False)
    ax.set_title("室内布线结果（示例工程）", fontsize=11)
    fig.tight_layout()
    fig.savefig(path, dpi=dpi, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return Path(path)
