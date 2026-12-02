"""一键规范化 data/layout.json 的机柜代号、走线架编号与孔洞编号。

用法（在 proto/ 目录下执行）：
    python update_layout_naming.py

变更内容：
1. 消除重复机柜 code（如 4 台组合柜 6 -> 6-1..6-4，2 台分线柜 3 -> 3-1..3-2，2 台电源屏 2 -> 2-1..2-2，GND -> DLE）。
2. 统一走线架命名（消除中英文混用）：
     T-MAIN -> TR-XH-01    T-LEI  -> TR-XH-02
     T-PWR  -> TR-DY-01    T-PWR3 -> TR-DY-02
     T-GND  -> TC-JD-01    T-GND2 -> TC-JD-02
   并自动同步所有机柜的 drops 引用。
3. 统一穿墙孔洞编号：P1..P6 -> KD-01..KD-06。
4. 自动备份原文件为 data/layout.json.bak。
"""
from __future__ import annotations

import json
import re
import shutil
from collections import Counter
from pathlib import Path

TRAY_MAP = {
    "T-MAIN": "TR-XH-01",
    "T-LEI": "TR-XH-02",
    "T-PWR": "TR-DY-01",
    "T-PWR3": "TR-DY-02",
    "T-GND": "TC-JD-01",
    "T-GND2": "TC-JD-02",
}


def migrate(layout_path: Path) -> None:
    if not layout_path.exists():
        raise SystemExit(f"未找到 {layout_path}，请在 proto/ 目录下运行本脚本。")

    bak = layout_path.with_suffix(".json.bak")
    if not bak.exists():
        shutil.copy2(layout_path, bak)
        print(f"已备份原文件：{bak}")

    raw = json.loads(layout_path.read_text(encoding="utf-8"))

    # 1. 走线架编号规范化
    for t in raw.get("trays", []):
        if t["id"] in TRAY_MAP:
            t["id"] = TRAY_MAP[t["id"]]

    # 2. 穿墙孔洞编号规范化
    for p in raw.get("penetrations", []):
        m = re.match(r"^P(\d+)$", str(p.get("id", "")))
        if m:
            p["id"] = f"KD-{int(m.group(1)):02d}"

    # 3. 机柜代号去重 + 同步 drops 引用
    cabs = raw.get("cabinets", [])
    counts = Counter(str(c.get("code", "")) for c in cabs)
    seen: dict[str, int] = {}
    for c in cabs:
        code = str(c.get("code", ""))
        if code == "GND":
            c["code"] = "DLE"
        elif counts[code] > 1:
            seen[code] = seen.get(code, 0) + 1
            c["code"] = f"{code}-{seen[code]}"
        if c.get("drops"):
            c["drops"] = [TRAY_MAP.get(d, d) for d in c["drops"]]

    layout_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已更新：{layout_path}")
    print("机柜代号：", ", ".join(f"{c['id']}:{c['code']}({c['name']})" for c in cabs))
    print("走线架：", ", ".join(t["id"] for t in raw.get("trays", [])))


if __name__ == "__main__":
    migrate(Path("data/layout.json"))
