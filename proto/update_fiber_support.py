"""一键为 data/layout.json 和 data/rules.json 增加光缆（fiber）专用槽道与弯曲半径校验规则。

用法（放到 proto/ 目录下，任意目录直接运行均可）：
    python update_fiber_support.py

变更内容：
1. data/layout.json（自动备份为 layout.json.fiber.bak）：
   - 新增专用光纤槽道 TR-GL-01（标高 3050mm，宽 120mm × 高 100mm，route_type="fiber_duct"，allowed=["fiber"]）。
   - 新增光纤槽道跨墙孔洞 KD-07（x=3000, y=4400）与 KD-08（x=8500, y=4400）。
   - 若机柜显式配置了 drops，为联锁/列控/接口/监测/CTC 等机柜追加允许接入 TR-GL-01。
2. data/rules.json（自动备份为 rules.json.fiber.bak）：
   - 新增规则 R17「光缆专用槽道与最小弯曲半径校验」（硬性，min_radius_mm=60, radius_od_factor=20, max_turn_deg=90）。
   - 在 R07 绕行比规则的 classes 中补充 "fiber"。
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"

FIBER_TRAY = {
    "id": "TR-GL-01",
    "name": "专用光纤槽道",
    "kind": "duct",
    "elevation": 3050,
    "width": 120,
    "height": 100,
    "allowed": ["fiber"],
    "fill_limit": 0.35,
    "route_type": "fiber_duct",
    "points": [[400, 4400], [3000, 4400], [8500, 4400], [11500, 4400]],
}

FIBER_PENS = [
    {"id": "KD-07", "x": 3000, "y": 4400, "w": 300, "h": 300, "between": ["R1", "R2"]},
    {"id": "KD-08", "x": 8500, "y": 4400, "w": 300, "h": 300, "between": ["R2", "R3"]},
]

FIBER_CABS = {"计算机联锁柜", "车站列控中心", "微机监测柜", "TDCS/CTC柜", "接口柜"}

R17_RULE = {
    "id": "R17",
    "title": "光缆专用槽道与最小弯曲半径校验",
    "clause": "TB 10007 / YD 5040（动态弯曲半径 ≥ 20D 且 ≥ 60mm）",
    "severity": "hard",
    "params": {
        "min_radius_mm": 60,
        "radius_od_factor": 20,
        "max_turn_deg": 90,
        "require_fiber_duct": True,
    },
    "enabled": True,
}


def update_layout() -> None:
    p = DATA / "layout.json"
    if not p.exists():
        raise SystemExit(f"未找到 {p}，请确认脚本放在 proto/ 目录下。")
    bak = DATA / "layout.json.fiber.bak"
    if not bak.exists():
        shutil.copy2(p, bak)

    raw = json.loads(p.read_text(encoding="utf-8"))
    trays = raw.setdefault("trays", [])
    if not any(t.get("id") == FIBER_TRAY["id"] or t.get("route_type") == "fiber_duct" for t in trays):
        trays.append(FIBER_TRAY)
        print(f"已添加专用光纤槽道：{FIBER_TRAY['id']}（标高 {FIBER_TRAY['elevation']}mm）")
    else:
        print("专用光纤槽道已存在，跳过添加。")

    pens = raw.setdefault("penetrations", [])
    existing_pen_pos = {(round(x["x"]), round(x["y"])) for x in pens}
    for fp in FIBER_PENS:
        if (fp["x"], fp["y"]) not in existing_pen_pos:
            pens.append(fp)
            print(f"已添加光纤穿墙孔洞：{fp['id']} ({fp['x']}, {fp['y']})")

    for c in raw.get("cabinets", []):
        if c.get("drops") is not None and c.get("name") in FIBER_CABS:
            if FIBER_TRAY["id"] not in c["drops"]:
                c["drops"].append(FIBER_TRAY["id"])

    p.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")


def update_rules() -> None:
    p = DATA / "rules.json"
    if not p.exists():
        raise SystemExit(f"未找到 {p}")
    bak = DATA / "rules.json.fiber.bak"
    if not bak.exists():
        shutil.copy2(p, bak)

    raw = json.loads(p.read_text(encoding="utf-8"))
    rules = raw.setdefault("rules", [])
    for r in rules:
        if r.get("id") == "R07":
            cls_list = r.setdefault("params", {}).setdefault("classes", ["signal", "comm"])
            if "fiber" not in cls_list:
                cls_list.append("fiber")
    if not any(r.get("id") == "R17" for r in rules):
        rules.append(R17_RULE)
        print("已添加校验规则：R17 光缆专用槽道与最小弯曲半径校验")
    else:
        print("规则 R17 已存在，跳过添加。")

    p.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    update_layout()
    update_rules()
    print("完成！请运行：python -m railwire demo")
