"""全方位自检：模型 / 输入 / 求解 / 规则 / 输出 / 服务。

用法：  python tools/audit.py
输出：  每项一行 PASS/FAIL/WARN，最后给汇总，退出码非 0 表示有 FAIL。
"""
from __future__ import annotations

import json
import re
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from railwire.dxfio import read_layout_dxf
from railwire.model import load_project
from railwire.netlist import (generate_sample, read_circuit_dxf, read_excel_netlist)
from railwire.outputs import _path_types, _pts3, state_dict
from railwire.router import build_graph, route_all
from railwire.rules import CHECKS, evaluate, load_rules

RESULTS: list[tuple[str, str, str]] = []


def check(name: str, ok: bool, detail: str = "", warn: bool = False) -> None:
    RESULTS.append((name, "WARN" if (warn and not ok) else ("PASS" if ok else "FAIL"), detail))


def main() -> int:
    layout_json = ROOT / "data" / "layout.json"
    rules_path = ROOT / "data" / "rules.json"
    samples = ROOT / "data" / "samples"

    # ---------------- A. 模型 ----------------
    proj = load_project(layout_json)
    boards_ok, term_ok, fmt_ok = True, True, True
    ids = set()
    for c in proj.cabinets.values():
        total = sum(len(b.terminals) for b in c.boards.values())
        if total != len(c.terminals):
            boards_ok = False
        for b in c.boards.values():
            expect = b.rows * b.cols
            if b.kind in ("zero",) and b.layout == "2x18":
                if len(b.terminals) != 36:
                    term_ok = False
            if b.kind == "side" and len(b.terminals) != b.rows * b.cols:
                term_ok = False
            for t in b.terminals.values():
                if t.id in ids:
                    term_ok = False
                ids.add(t.id)
                if not re.match(r"^(D\d+-\d+|P\d+-\d+|\d{3}-\d{2})$", t.key):
                    fmt_ok = False
    check("模型：柜-板-端子层级一致", boards_ok, f"{len(proj.cabinets)} 柜 / "
          f"{sum(len(c.boards) for c in proj.cabinets.values())} 板")
    check("模型：板容量与端子数匹配", term_ok, f"{len(ids)} 个端子")
    check("模型：端子键符合三段式", fmt_ok)

    # ---------------- B. 输入 ----------------
    demo = json.loads((samples / "配线表-示例.xlsx").exists() and "{}" or "{}")
    xl = read_excel_netlist(samples / "配线表-示例.xlsx", proj)
    check("输入：Excel 配线表解析", len(xl.nets) > 0,
          f"{len(xl.nets)} 条，告警 {len(xl.issues)}")

    cir = read_circuit_dxf(samples / "电路图-示例.dxf", proj)
    check("输入：电路图 DXF 解析", len(cir.nets) > 0,
          f"{len(cir.nets)} 条，告警 {len(cir.issues)}")

    p_dxf = read_layout_dxf(samples / "室内信号设备平面布置图.dxf",
                            json.loads(layout_json.read_text(encoding="utf-8"))["type_defaults"])
    same = (len(p_dxf.cabinets) == len(proj.cabinets) and len(p_dxf.trays) == len(proj.trays))
    rt_ok = all(t.route_type for t in p_dxf.trays)
    check("输入：布置图 DXF 与 JSON 一致", same,
          f"柜 {len(p_dxf.cabinets)} / 架 {len(p_dxf.trays)}")
    check("输入：DXF 保留走线方式", rt_ok,
          ", ".join(f"{t.id}:{t.route_type}" for t in p_dxf.trays[:3]))

    # ---------------- C. 求解 ----------------
    proj.nets = generate_sample(proj)
    g = build_graph(proj)
    routes, g = route_all(proj, g)
    ok = [r for r in routes if r.ok]
    check("求解：全部布通", len(ok) == len(routes), f"{len(ok)}/{len(routes)}")

    ground_bad = [r for r in ok if r.net.cls == "ground"
                  and any(x["type"] == "overhead" for x in _path_types(r, g, proj))]
    check("求解：接地线不走顶部走线架", not ground_bad, f"违规 {len(ground_bad)}")

    slanted = 0
    for r in ok:
        pts = _pts3(proj, g, r)
        for a, b in zip(pts, pts[1:]):
            dx, dy, dz = abs(b[0] - a[0]), abs(b[1] - a[1]), abs(b[2] - a[2])
            if (dx > 1e-6 or dy > 1e-6) and dz > 1e-6 and not ((dx > 1e-6) != (dy > 1e-6)):
                slanted += 1
    check("求解：三维无斜线段", slanted == 0, f"{slanted} 段")

    top = max(c.h for c in proj.cabinets.values())
    low = [t for t in proj.trays if t.route_type == "overhead" and t.elevation < top]
    check("求解：走线架高于最高柜顶", not low, f"最高柜 {top}mm")

    over = [e for e in g.edges.values() if e.kind == "tray" and e.fill > e.limit + 1e-9]
    check("求解：填充率不超限", not over, f"超限段 {len(over)}")

    # 穿柜（水平段低于柜顶穿过柜体）
    def overlap(a, b, cab):
        x0, x1, y0, y1 = cab.x, cab.x + cab.w, cab.y, cab.y + cab.d
        dx, dy = b[0] - a[0], b[1] - a[1]
        ts = [0.0, 1.0]
        for p0, p1, lo, hi in ((a[0], b[0], x0, x1), (a[1], b[1], y0, y1)):
            if abs(p1 - p0) > 1e-9:
                for bd in (lo, hi):
                    tt = (bd - p0) / (p1 - p0)
                    if 0 < tt < 1:
                        ts.append(tt)
        ts.sort()
        tot = 0.0
        for t0, t1 in zip(ts, ts[1:]):
            tm = (t0 + t1) / 2
            x, y = a[0] + dx * tm, a[1] + dy * tm
            if x0 + 1 < x < x1 - 1 and y0 + 1 < y < y1 - 1:
                tot += (t1 - t0) * (dx * dx + dy * dy) ** 0.5
        return tot

    through = 0
    for r in ok:
        pts = _pts3(proj, g, r)
        for a, b in zip(pts, pts[1:]):
            if abs(a[2] - b[2]) > 1e-6:
                continue
            for c in proj.cabinets.values():
                if a[2] < c.h - 1 and overlap((a[0], a[1]), (b[0], b[1]), c) > 200:
                    through += 1
    check("求解：水平段不穿柜", through == 0, f"{through} 段")

    # ---------------- D. 规则 ----------------
    rules = load_rules(rules_path)
    missing = [r.id for r in rules if r.id not in CHECKS]
    check("规则：全部有条目实现", not missing, f"{len(rules)} 条，缺 {missing}")
    viol = evaluate(proj, routes, g, rules)
    hard = [v for v in viol if v.severity == "hard"]
    check("规则：无硬性违规", not hard, f"硬性 {len(hard)} / 总 {len(viol)}")

    # ---------------- E. 输出 ----------------
    out = ROOT / "out"
    need = ["state.json", "布线平面图.svg", "校验报告.html", "端子接线表.xlsx",
            "端子板配线表.xlsx", "线材清册.xlsx", "校验报告.xlsx", "布线叠加图.dxf"]
    miss = [n for n in need if not (out / n).exists()]
    check("输出：产物齐全", not miss, f"缺 {miss}" if miss else f"{len(need)} 个文件")

    try:
        import ezdxf
        doc = ezdxf.readfile(str(out / "布线叠加图.dxf"))
        n = len(list(doc.modelspace().query('LWPOLYLINE[layer=="SIG-WIRING"]')))
        check("输出：DXF 可回读且含布线", n > 0, f"{n} 条布线")
    except Exception as exc:  # noqa: BLE001
        check("输出：DXF 可回读且含布线", False, str(exc)[:60])

    try:
        from openpyxl import load_workbook
        ws = load_workbook(out / "端子板配线表.xlsx").active
        check("输出：端子板配线表可读", ws.max_row > 10, f"{ws.max_row - 1} 行")
    except Exception as exc:  # noqa: BLE001
        check("输出：端子板配线表可读", False, str(exc)[:60])

    # ---------------- F. 服务 ----------------
    base = "http://127.0.0.1:8765"
    for path, label in (("/api/state", "状态"), ("/api/rules", "规则"), ("/api/catalog", "型号库"),
                        ("/", "前端页面"), ("/report", "报告")):
        try:
            with urllib.request.urlopen(base + path, timeout=5) as resp:
                code = resp.status
            check(f"服务：{label}", code == 200, f"HTTP {code}")
        except Exception as exc:  # noqa: BLE001
            check(f"服务：{label}", False, "服务未启动")

    # ---------------- 汇总 ----------------
    print("=" * 78)
    for name, status, detail in RESULTS:
        mark = {"PASS": "PASS", "WARN": "WARN", "FAIL": "FAIL"}[status]
        print(f"[{mark}] {name:<28} {detail}")
    fails = [r for r in RESULTS if r[1] == "FAIL"]
    warns = [r for r in RESULTS if r[1] == "WARN"]
    print("=" * 78)
    print(f"合计 {len(RESULTS)} 项：PASS {len(RESULTS) - len(fails) - len(warns)} / "
          f"WARN {len(warns)} / FAIL {len(fails)}")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
