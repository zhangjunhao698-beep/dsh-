"""DXF 读写：支持两种布置图 DXF 输入模式：
1. 标准语义 DXF（带 RAILWIRE XDATA：ROOM / PEN / SIG-TRAY / CAB）
2. 设计院真实 CAD 布置图（如 LDD04：自动解析图例表、LWPOLYLINE + 散落 LINE 矩形机柜、
   AXIS 轴线房间边界、坐标归一化、自动匹配并套用系统标准设备模板，缺走线架时自动生成 4 层基础走线架）。
"""
from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from pathlib import Path

from .model import (
    DEFAULT_SPEC,
    Cabinet,
    Penetration,
    Project,
    Room,
    Tray,
    build_boards,
    load_device_catalog,
    resolve_device_type,
    spec_from_catalog,
)

APPID = "RAILWIRE"
LAYER_ROOM = "ROOM"
LAYER_PEN = "PEN"
LAYER_TRAY = "SIG-TRAY"
LAYER_CAB = "CAB"

# 设备名称 -> 规范三位功能前缀（按匹配优先级排序）
NAME_TO_PREFIX: list[tuple[str, str]] = [
    ("防雷分线", "FLF"),
    ("分线柜", "FXG"),
    ("防雷柜", "FLG"),
    ("区间综合", "QZH"),
    ("站内综合", "ZZH"),
    ("综合架", "QZH"),
    ("区间组合", "QZG"),
    ("车站组合", "ZHG"),
    ("组合架", "ZHG"),
    ("组合柜", "ZHG"),
    ("微机监测接口", "JKG"),
    ("联锁接口", "JKG"),
    ("接口柜", "JKG"),
    ("微机监测", "CSM"),
    ("监测柜", "CSM"),
    ("区间移频", "QYP"),
    ("电码化移频", "ZYP"),
    ("站内移频", "ZYP"),
    ("移频", "YPG"),
    ("电码化", "DMH"),
    ("联锁屏", "DYP"),
    ("区间屏", "DYP"),
    ("电源屏", "DYP"),
    ("联锁柜", "CBI"),
    ("计算机联锁", "CBI"),
    ("列控", "TCC"),
    ("TDCS", "CTC"),
    ("CTC", "CTC"),
    ("转辙机", "ZZJ"),
    ("终端桌", "KZT"),
    ("控制台", "KZT"),
    ("接地", "DLE"),
]


def _prefix_for_name(name: str) -> str:
    nu = name.upper()
    for kw, pre in NAME_TO_PREFIX:
        if kw.upper() in nu:
            return pre
    return "DEV"


def _xd(entity, **kv) -> None:
    entity.set_xdata(APPID, [(1000, f"{k.upper()}:{v}") for k, v in kv.items() if v is not None])


def _read_xd(entity) -> dict[str, str]:
    if not entity.has_xdata(APPID):
        return {}
    out: dict[str, str] = {}
    for tag in entity.get_xdata(APPID):
        s = str(tag[1])
        if ":" in s:
            k, v = s.split(":", 1)
            out[k.upper()] = v
    return out


# ---------------------------------------------------------------- 导出语义 DXF

def export_layout_dxf(layout_path: str | Path, out_path: str | Path) -> Path:
    import ezdxf

    raw = json.loads(Path(layout_path).read_text(encoding="utf-8"))
    doc = ezdxf.new("R2010", setup=True)
    doc.appids.new(APPID)
    for name, color in ((LAYER_ROOM, 7), (LAYER_PEN, 2), (LAYER_TRAY, 8), (LAYER_CAB, 5), ("TEXT", 3)):
        if name not in doc.layers:
            doc.layers.add(name, color=color)
    msp = doc.modelspace()

    for r in raw["rooms"]:
        pl = msp.add_lwpolyline(r["polygon"], close=True, dxfattribs={"layer": LAYER_ROOM})
        _xd(pl, ROOM_ID=r["id"], NAME=r["name"], FLOOR=r.get("floor", ""))
        cx = sum(p[0] for p in r["polygon"]) / len(r["polygon"])
        cy = sum(p[1] for p in r["polygon"]) / len(r["polygon"])
        msp.add_text(r["name"], height=240, dxfattribs={"layer": "TEXT"}).set_placement((cx - 800, cy))

    for p in raw.get("penetrations", []):
        c = msp.add_circle((p["x"], p["y"]), max(p["w"], p["h"]) / 2, dxfattribs={"layer": LAYER_PEN})
        _xd(c, PEN_ID=p["id"], W=p["w"], H=p["h"], BETWEEN=",".join(p.get("between", [])))

    for t in raw["trays"]:
        pl = msp.add_lwpolyline(t["points"], dxfattribs={"layer": LAYER_TRAY})
        _xd(pl, TRAY_ID=t["id"], NAME=t["name"], ALLOWED=",".join(t["allowed"]),
            W=t["width"], H=t["height"], ELEV=t["elevation"], FILL=t["fill_limit"], KIND=t["kind"],
            ROUTE=t.get("route_type", "overhead"))

    if "CAB" not in doc.blocks:
        blk = doc.blocks.new(name="CAB")
        blk.add_lwpolyline([(0, 0), (1, 0), (1, 1), (0, 1)], close=True)
        for i, tag in enumerate(["ID", "CODE", "NAME", "W", "D", "FACING"]):
            blk.add_attdef(tag, (0, -0.2 - i * 0.2), dxfattribs={"height": 0.1})

    for c in raw["cabinets"]:
        ref = msp.add_blockref("CAB", (c["x"], c["y"]), dxfattribs={"layer": LAYER_CAB})
        ref.add_auto_attribs({
            "ID": c["id"], "CODE": str(c["code"]), "NAME": c["name"],
            "W": str(c["w"]), "D": str(c["d"]), "FACING": c.get("facing", "S"),
        })
        if c.get("drops"):
            _xd(ref, DROPS=",".join(c["drops"]))
        msp.add_lwpolyline(
            [(c["x"], c["y"]), (c["x"] + c["w"], c["y"]),
             (c["x"] + c["w"], c["y"] + c["d"]), (c["x"], c["y"] + c["d"])],
            close=True, dxfattribs={"layer": LAYER_CAB},
        )
        msp.add_text(str(c["code"]), height=120, dxfattribs={"layer": "TEXT"}).set_placement(
            (c["x"] + c["w"] / 2 - 60, c["y"] + c["d"] / 2 - 40)
        )

    doc.saveas(str(out_path))
    return Path(out_path)


# ---------------------------------------------------------------- 设计院 CAD 图纸智能解析

def _clean_mtext(s: str) -> str:
    s = s.replace("\\P", " ")
    s = re.sub(r"\\[A-Za-z][^;]*;", "", s)
    return s.replace("{", "").replace("}", "").strip()


def _merge_intervals(ivs: list[tuple[float, float]], tol: float = 5.0) -> list[tuple[float, float]]:
    if not ivs:
        return []
    ivs = sorted(ivs)
    out = [[ivs[0][0], ivs[0][1]]]
    for a, b in ivs[1:]:
        if a <= out[-1][1] + tol:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def _parse_cad_floorplan(doc, dxf_path: str | Path, defaults: dict) -> Project:
    """解析设计院常规 CAD 布置图（无 RAILWIRE XDATA 时自动启用），并自动匹配套用系统设备模板。"""
    msp = doc.modelspace()

    # 1. 收集所有文字（TEXT / MTEXT）
    texts: list[dict] = []
    for e in msp.query("TEXT MTEXT"):
        try:
            pos = e.dxf.insert
            raw_t = e.plain_text() if e.dxftype() == "MTEXT" else e.dxf.text
            t = _clean_mtext(str(raw_t or ""))
            if t:
                texts.append({"layer": e.dxf.layer, "x": float(pos.x), "y": float(pos.y), "text": t})
        except Exception:
            continue

    # 2. 解析图例表（按 y 降序逐行配对 代号 <-> 设备名称）
    legend_map: dict[str, str] = {}
    legend_x_min, legend_y_max = float("inf"), float("-inf")
    hdr_code = next((t for t in texts if t["text"].replace(" ", "") == "代号"), None)
    hdr_name = next((t for t in texts if t["text"].replace(" ", "") == "设备名称"), None)
    if hdr_code and hdr_name:
        cx, nx, hy = hdr_code["x"], hdr_name["x"], hdr_code["y"]
        legend_x_min, legend_y_max = min(cx, nx) - 800.0, hy + 600.0
        code_items = sorted(
            [t for t in texts if abs(t["x"] - cx) < 600 and t["y"] < hy - 100 and re.fullmatch(r"\d{1,2}", t["text"])],
            key=lambda t: -t["y"],
        )
        name_items = sorted(
            [t for t in texts if abs(t["x"] - nx) < 1200 and t["y"] < hy - 100
             and not re.fullmatch(r"\d+", t["text"])
             and t["text"] not in ("信号机械室", "信号机房", "既有机械室", "备", "注")],
            key=lambda t: -t["y"],
        )
        if len(code_items) == len(name_items) and code_items:
            for ci, ni in zip(code_items, name_items):
                legend_map[ci["text"]] = ni["text"]
        else:
            for ci in code_items:
                best = min(name_items, key=lambda ni: abs(ni["y"] - ci["y"]), default=None)
                if best and abs(best["y"] - ci["y"]) < 500:
                    legend_map[ci["text"]] = best["text"]

    # 3. 提取候选机柜矩形（闭合 LWPOLYLINE + 散落正交 LINE 网格）
    rects: list[tuple[float, float, float, float]] = []
    for e in msp.query("LWPOLYLINE"):
        pts = [(p[0], p[1]) for p in e.get_points("xy")]
        if len(pts) >= 4:
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
            if 300 <= (x1 - x0) <= 2200 and 300 <= (y1 - y0) <= 2200:
                rects.append((x0, y0, x1, y1))

    h_segs: list[tuple[float, float, float]] = []
    v_segs: list[tuple[float, float, float]] = []
    axis_lines: list[tuple[float, float, float, float]] = []
    for e in msp.query("LINE"):
        x1, y1 = float(e.dxf.start.x), float(e.dxf.start.y)
        x2, y2 = float(e.dxf.end.x), float(e.dxf.end.y)
        if e.dxf.layer.upper() == "AXIS":
            axis_lines.append((x1, y1, x2, y2))
        if abs(y1 - y2) < 2.0 and 250 <= abs(x2 - x1) <= 10000:
            h_segs.append((round(min(x1, x2), 1), round(max(x1, x2), 1), round((y1 + y2) / 2, 1)))
        elif abs(x1 - x2) < 2.0 and 250 <= abs(y2 - y1) <= 10000:
            v_segs.append((round((x1 + x2) / 2, 1), round(min(y1, y2), 1), round(max(y1, y2), 1)))

    v_by_x: dict[float, list[tuple[float, float]]] = defaultdict(list)
    for x, y0, y1 in v_segs:
        v_by_x[x].append((y0, y1))
    v_merged = {x: _merge_intervals(ivs) for x, ivs in v_by_x.items()}
    xs_sorted = sorted(v_merged.keys())

    for i in range(len(xs_sorted)):
        x0 = xs_sorted[i]
        for j in range(i + 1, len(xs_sorted)):
            x1 = xs_sorted[j]
            if not (300 <= x1 - x0 <= 1200):
                continue
            ys_cross = sorted({y for hx0, hx1, y in h_segs if hx0 <= x0 + 10 and hx1 >= x1 - 10})
            for k in range(len(ys_cross) - 1):
                y0, y1 = ys_cross[k], ys_cross[k + 1]
                if not (300 <= y1 - y0 <= 1600):
                    continue
                left_ok = any(a <= y0 + 10 and b >= y1 - 10 for a, b in v_merged[x0])
                right_ok = any(a <= y0 + 10 and b >= y1 - 10 for a, b in v_merged[x1])
                if left_ok and right_ok:
                    if not any(abs(rx0 - x0) < 20 and abs(ry0 - y0) < 20
                               and abs(rx1 - x1) < 20 and abs(ry1 - y1) < 20
                               for rx0, ry0, rx1, ry1 in rects):
                        rects.append((x0, y0, x1, y1))

    # 4. 匹配机柜文字标注
    raw_cabs: list[dict] = []
    for x0, y0, x1, y1 in rects:
        if x0 >= legend_x_min and y1 <= legend_y_max:
            continue
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        inside = [
            t for t in texts
            if (x0 - 150 <= t["x"] <= x1 + 150) and (y0 - 150 <= t["y"] <= y1 + 150)
            and t["text"] not in ("信号机械室", "信号机房", "既有机械室")
        ]
        best_t = min(inside, key=lambda t: math.hypot(t["x"] - cx, t["y"] - cy), default=None)
        if best_t is None:
            continue
        raw_lbl = best_t["text"]
        raw_name = legend_map.get(raw_lbl, raw_lbl)
        raw_cabs.append({
            "x0": x0, "y0": y0, "x1": x1, "y1": y1,
            "code": raw_lbl, "raw_name": raw_name,
        })

    if not raw_cabs:
        layers = sorted({e.dxf.layer for e in msp})[:12]
        raise ValueError(
            f"未能从 {Path(dxf_path).name} 中识别到机柜或标准语义图层。"
            f"检测到的图层：{', '.join(layers)}。"
        )

    # 5. 根据机柜外包框 + AXIS 轴线提取房间与隔墙，并归一化原点到 (0, 0)
    min_cx, max_cx = min(c["x0"] for c in raw_cabs), max(c["x1"] for c in raw_cabs)
    min_cy, max_cy = min(c["y0"] for c in raw_cabs), max(c["y1"] for c in raw_cabs)

    axis_xs = sorted({round(x1, 1) for x1, y1, x2, y2 in axis_lines
                      if abs(x1 - x2) < 5.0 and (min_cx - 3000 <= x1 <= max_cx + 3000)})
    axis_ys = sorted({round(y1, 1) for x1, y1, x2, y2 in axis_lines
                      if abs(y1 - y2) < 5.0 and (min_cy - 3000 <= y1 <= max_cy + 3000)})

    rx0 = min(min_cx - 1200, (axis_xs[0] - 1200) if axis_xs else min_cx - 1200)
    rx1 = max(max_cx + 1200, axis_xs[-1] if axis_xs else max_cx + 1200)
    ry0 = min(min_cy - 1200, axis_ys[0] if axis_ys else min_cy - 1200)
    ry1 = max(max_cy + 1200, axis_ys[-1] if axis_ys else max_cy + 1200)

    partition_xs: list[float] = []
    for wx in [ax for ax in axis_xs if min_cx + 1000 < ax < max_cx - 1000]:
        if not any(c["x0"] < wx < c["x1"] for c in raw_cabs):
            left_max = max((c["x1"] for c in raw_cabs if c["x1"] <= wx), default=rx0)
            right_min = min((c["x0"] for c in raw_cabs if c["x0"] >= wx), default=rx1)
            if right_min - left_max >= 1800:
                partition_xs.append(wx)

    ox, oy = round(rx0, 1), round(ry0, 1)
    bounds_x = [rx0] + partition_xs + [rx1]
    room_labels = [t for t in texts if any(k in t["text"] for k in ("机械室", "机房", "电源室", "分线室"))]

    rooms: list[Room] = []
    total_h = round(ry1 - oy, 1)
    total_w = round(rx1 - ox, 1)
    for idx in range(len(bounds_x) - 1):
        a, b = round(bounds_x[idx] - ox, 1), round(bounds_x[idx + 1] - ox, 1)
        rm_name = next((rl["text"] for rl in room_labels if bounds_x[idx] <= rl["x"] <= bounds_x[idx + 1]),
                       f"房间{idx + 1}")
        rooms.append(Room(id=f"R{idx + 1}", name=rm_name,
                          polygon=[(a, 0.0), (b, 0.0), (b, total_h), (a, total_h)],
                          floor="防静电地板"))

    # 6. 构建规范机柜并自动匹配替换系统标准设备模板（device_models.json + type_defaults）
    raw_cabs.sort(key=lambda c: (round(c["x0"] / 300), -c["y0"]))
    pre_cnt: Counter[str] = Counter()
    cabinets: dict[str, Cabinet] = {}
    mapped_pairs: list[str] = []
    catalog = load_device_catalog()
    for c in raw_cabs:
        raw_name = c["raw_name"]
        # 直接匹配并调用 device_models.json 与 type_defaults 中的标准设备模板
        std_name, spec, model_id = spec_from_catalog(raw_name, defaults, catalog)
        if std_name != raw_name and f"{raw_name}→{std_name}" not in mapped_pairs:
            mapped_pairs.append(f"{raw_name}→{std_name}")

        pre = _prefix_for_name(raw_name)
        pre_cnt[pre] += 1
        cid = f"{pre}-{pre_cnt[pre]:02d}"

        cab = Cabinet(
            id=cid,
            code=c["code"],
            name=std_name,
            x=round(c["x0"] - ox, 1),
            y=round(c["y0"] - oy, 1),
            w=round(c["x1"] - c["x0"], 1),
            d=round(c["y1"] - c["y0"], 1),
            h=float(spec.get("height", 2350)),
            facing="E" if (c["y1"] - c["y0"]) >= (c["x1"] - c["x0"]) else "S",
            model_id=model_id,
        )
        cab.boards = build_boards(cab.id, cab.name, spec)
        for b in cab.boards.values():
            cab.terminals.update(b.terminals)
        cabinets[cab.id] = cab

    # 7. 自动补齐 4 层基础走线架与过墙孔洞（确保无走线架底图也能直接预览与布线）
    y_main = round(total_h * 0.52, 1)
    y_pwr = round(max(400.0, y_main - 600.0), 1)
    y_fib = round(min(total_h - 400.0, y_main + 450.0), 1)
    y_gnd = round(max(300.0, y_main - 1000.0), 1)

    pens: list[Penetration] = []
    pid = 1
    for px in partition_xs:
        nx = round(px - ox, 1)
        for py in (y_main, y_pwr, y_fib, y_gnd):
            pens.append(Penetration(id=f"KD-{pid:02d}", x=nx, y=py, w=400.0, h=400.0,
                                    between=["R1", "R2"], sealed=True))
            pid += 1

    trays = [
        Tray("TR-XH-01", "信号/通信主走线架（自动规划）", "tray", 2800.0, 300.0, 100.0,
             ["signal", "comm"], 0.4, [(400.0, y_main), (round(total_w - 400.0, 1), y_main)], "overhead"),
        Tray("TR-DY-01", "电源主走线架（自动规划）", "tray", 2400.0, 200.0, 80.0,
             ["power"], 0.4, [(400.0, y_pwr), (round(total_w - 400.0, 1), y_pwr)], "overhead"),
        Tray("TR-GL-01", "专用光纤槽道（自动规划）", "duct", 3050.0, 120.0, 100.0,
             ["fiber"], 0.35, [(400.0, y_fib), (round(total_w - 400.0, 1), y_fib)], "fiber_duct"),
        Tray("TC-JD-01", "接地主线槽（自动规划）", "tray", 200.0, 200.0, 40.0,
             ["ground"], 0.5, [(400.0, y_gnd), (round(total_w - 400.0, 1), y_gnd)], "floor"),
    ]

    proj = Project(
        meta={
            "project": f"来自设计院图纸 {Path(dxf_path).name}（自动解析并匹配设备模板）",
            "origin_offset": [ox, oy],
            "walls_x": [round(wx - ox, 1) for wx in partition_xs],
        },
        rooms=rooms, penetrations=pens, trays=trays, cabinets=cabinets,
    )
    if mapped_pairs:
        proj.issues.append(f"已自动将设计院设备名映射为标准模板：{', '.join(mapped_pairs)}")
    proj.issues.append("已自动补齐 4 层基础走线架与隔墙预留孔洞。")
    return proj


# ---------------------------------------------------------------- 统一解析入口

def read_layout_dxf(dxf_path: str | Path, type_defaults: dict | None = None) -> Project:
    """从 DXF 还原项目：优先按 RAILWIRE 语义图元解析，否则自动降级为设计院 CAD 图纸智能解析。"""
    import ezdxf

    doc = ezdxf.readfile(str(dxf_path))
    msp = doc.modelspace()
    defaults = type_defaults or {}

    rooms: list[Room] = []
    pens: list[Penetration] = []
    trays: list[Tray] = []
    cabinets: dict[str, Cabinet] = {}
    problems: list[str] = []

    for e in msp.query(f'LWPOLYLINE[layer=="{LAYER_ROOM}"]'):
        xd = _read_xd(e)
        if "ROOM_ID" not in xd:
            continue
        rooms.append(Room(id=xd["ROOM_ID"], name=xd.get("NAME", xd["ROOM_ID"]),
                          polygon=[(p[0], p[1]) for p in e.get_points("xy")],
                          floor=xd.get("FLOOR", "")))

    for e in msp.query(f'CIRCLE[layer=="{LAYER_PEN}"]'):
        xd = _read_xd(e)
        if "PEN_ID" not in xd:
            continue
        pens.append(Penetration(id=xd["PEN_ID"], x=e.dxf.center.x, y=e.dxf.center.y,
                                w=float(xd.get("W", 300)), h=float(xd.get("H", 300)),
                                between=[s for s in xd.get("BETWEEN", "").split(",") if s]))

    for e in msp.query(f'LWPOLYLINE[layer=="{LAYER_TRAY}"]'):
        xd = _read_xd(e)
        if "TRAY_ID" not in xd:
            problems.append(f"走线架图元 {e.dxf.handle} 缺少 TRAY_ID 扩展数据，已跳过")
            continue
        elev = float(xd.get("ELEV", 2600))
        route_type = xd.get("ROUTE") or ("overhead" if elev >= 1500 else ("floor" if elev <= 600 else "wall"))
        trays.append(Tray(
            id=xd["TRAY_ID"], name=xd.get("NAME", xd["TRAY_ID"]), kind=xd.get("KIND", "tray"),
            elevation=elev, width=float(xd.get("W", 300)),
            height=float(xd.get("H", 100)),
            allowed=[s for s in xd.get("ALLOWED", "signal,comm").split(",") if s],
            fill_limit=float(xd.get("FILL", 0.4)),
            points=[(p[0], p[1]) for p in e.get_points("xy")],
            route_type=route_type,
        ))

    for ref in msp.query(f'INSERT[layer=="{LAYER_CAB}"]'):
        attribs = {a.dxf.tag.upper(): a.dxf.text for a in ref.attribs}
        if "ID" not in attribs:
            problems.append(f"柜体块参照 {ref.dxf.handle} 缺少 ID 属性，已跳过")
            continue
        raw_name = attribs.get("NAME", "设备")
        std_name, spec, model_id = spec_from_catalog(raw_name, defaults)
        xd = _read_xd(ref)
        drops = [s for s in xd.get("DROPS", "").split(",") if s] or None
        cab = Cabinet(
            id=attribs["ID"], code=attribs.get("CODE", ""), name=std_name,
            x=ref.dxf.insert.x, y=ref.dxf.insert.y,
            w=float(attribs.get("W", 900)), d=float(attribs.get("D", 600)),
            h=float(spec.get("height", 2350)), facing=attribs.get("FACING", "S"),
            drops=drops, model_id=model_id,
        )
        cab.boards = build_boards(cab.id, cab.name, spec)
        for b in cab.boards.values():
            cab.terminals.update(b.terminals)
        cabinets[cab.id] = cab

    if not rooms and not cabinets:
        return _parse_cad_floorplan(doc, dxf_path, defaults)

    if not rooms:
        raise ValueError("DXF 中未找到房间轮廓（层 ROOM + ROOM_ID），无法计算布线图幅。")
    if not cabinets:
        raise ValueError("DXF 中未找到任何柜体（层 CAB 上的块参照 + ID 属性）。")
    if not trays:
        problems.append("未找到任何走线架（层 SIG-TRAY + TRAY_ID 扩展数据）")

    proj = Project(meta={"project": f"来自图纸 {Path(dxf_path).name}"}, rooms=rooms,
                   penetrations=pens, trays=trays, cabinets=cabinets)
    proj.issues.extend(problems)
    return proj


def load_type_defaults(layout_json: str | Path) -> dict:
    raw = json.loads(Path(layout_json).read_text(encoding="utf-8"))
    return raw.get("type_defaults", {})
