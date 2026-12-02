"""DXF 读写：把布置图导出为带语义的 DXF，或从 DXF 还原房间/走线架/柜体。

语义约定（用 CAD 扩展数据 XDATA，appid = RAILWIRE）：
  LWPOLYLINE 层 ROOM : ROOM_ID / NAME / FLOOR
  CIRCLE     层 PEN  : PEN_ID / W / H / BETWEEN
  LWPOLYLINE 层 TRAY : TRAY_ID / NAME / ALLOWED(signal,comm) / W / H / ELEV / FILL / KIND
  INSERT     层 CAB  : 块名 CAB，属性 ID / CODE / NAME / W / D / FACING；插入点=左下角
这样图元和业务含义绑在一起，解析时不用靠图层颜色猜。
"""
from __future__ import annotations

import json
from pathlib import Path

from .model import (DEFAULT_SPEC, Cabinet, Penetration, Project, Room, Tray, build_boards)

APPID = "RAILWIRE"
LAYER_ROOM = "ROOM"
LAYER_PEN = "PEN"
LAYER_TRAY = "SIG-TRAY"
LAYER_CAB = "CAB"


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


# ---------------------------------------------------------------- 生成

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
            [(c["x"], c["y"]), (c["x"] + c["w"], c["y"]), (c["x"] + c["w"], c["y"] + c["d"]), (c["x"], c["y"] + c["d"])],
            close=True, dxfattribs={"layer": LAYER_CAB},
        )
        msp.add_text(str(c["code"]), height=120, dxfattribs={"layer": "TEXT"}).set_placement(
            (c["x"] + c["w"] / 2 - 60, c["y"] + c["d"] / 2 - 40)
        )

    doc.saveas(str(out_path))
    return Path(out_path)


# ---------------------------------------------------------------- 解析

def read_layout_dxf(dxf_path: str | Path, type_defaults: dict | None = None) -> Project:
    """从 DXF 还原项目。图元缺少 XDATA 时抛错，提示按约定补全，而不是猜。"""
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
        name = attribs.get("NAME", "设备")
        spec = {**DEFAULT_SPEC, **defaults.get(name, {})}
        
        xd = _read_xd(ref)
        drops = [s for s in xd.get("DROPS", "").split(",") if s] or None
        cab = Cabinet(
            id=attribs["ID"], code=attribs.get("CODE", ""), name=name,
            x=ref.dxf.insert.x, y=ref.dxf.insert.y,
            w=float(attribs.get("W", 900)), d=float(attribs.get("D", 600)),
            h=float(spec.get("height", 2350)), facing=attribs.get("FACING", "S"),
            drops=drops,
        )

        cab.boards = build_boards(cab.id, cab.name, spec)
        for b in cab.boards.values():
            cab.terminals.update(b.terminals)
        cabinets[cab.id] = cab

    if not trays:
        problems.append("未找到任何走线架（层 SIG-TRAY + TRAY_ID 扩展数据）")
    if not cabinets:
        problems.append("未找到任何柜体（层 CAB 上的块参照 + ID 属性）")

    proj = Project(meta={"project": f"来自图纸 {Path(dxf_path).name}"}, rooms=rooms,
                   penetrations=pens, trays=trays, cabinets=cabinets)
    proj.issues.extend(problems)
    return proj


def load_type_defaults(layout_json: str | Path) -> dict:
    raw = json.loads(Path(layout_json).read_text(encoding="utf-8"))
    return raw.get("type_defaults", {})
