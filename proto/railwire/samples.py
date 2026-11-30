"""示例数据生成：Excel 配线表、电路图 DXF（用来演示两条输入通道）。"""
from __future__ import annotations

from pathlib import Path

from .model import Project
from .netlist import generate_sample


def write_sample_xlsx(project: Project, path: str | Path) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    wb = Workbook()
    ws = wb.active
    ws.title = "配线表"
    headers = ["序号", "线号", "起点设备", "起点设备名称", "起点端子", "终点设备", "终点设备名称",
               "终点端子", "线类", "线径", "芯数", "屏蔽", "用途", "备注"]
    ws.append(headers)
    nets = generate_sample(project)
    for i, n in enumerate(nets, start=1):
        ws.append([
            i, n.id, n.src_cab, project.cabinets[n.src_cab].name, n.src_term,
            n.dst_cab, project.cabinets[n.dst_cab].name, n.dst_term,
            {"power": "电源", "signal": "信号", "comm": "通信", "ground": "接地"}[n.cls],
            n.core_mm2, n.cores, "是" if n.shielded else "否",
            {"normal": "普通", "ring": "电源环连", "drain": "排流线"}.get(n.kind, "普通"),
            n.note,
        ])
    fill = PatternFill("solid", fgColor="F1F3F5")
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = fill
    ws.freeze_panes = "A2"
    for col, w in zip("ABCDEFGHIJKLMN", [6, 9, 11, 16, 9, 11, 16, 9, 7, 7, 6, 6, 10, 24]):
        ws.column_dimensions[col].width = w
    note = wb.create_sheet("填写说明")
    for row in [
        ["列名", "说明"],
        ["起点设备 / 终点设备", "柜体编号（本示例用 C-01…C-23）；也可填设备代号（如 6），但代号重复时必须在「设备名称」列区分"],
        ["起点端子 / 终点端子", "零层端子写 Z1…Zn；侧面端子写 A01…、B01…（字母=层，数字=位）"],
        ["线类", "电源 / 信号 / 通信 / 接地"],
        ["线径", "单芯截面 mm²，如 1.0 / 2.5 / 16"],
        ["芯数", "整数；信号电缆一般 4 芯以上并预留备用芯"],
        ["屏蔽", "是 / 否"],
    ]:
        note.append(row)
    note.column_dimensions["A"].width = 26
    note.column_dimensions["B"].width = 70
    wb.save(path)
    return Path(path)


def write_sample_circuit(project: Project, path: str | Path, limit: int = 12) -> Path:
    """生成"电路图 DWG"样例：连线层 SIG-WIRE + XDATA FROM/TO。"""
    import ezdxf

    doc = ezdxf.new("R2010", setup=True)
    doc.appids.new("RAILWIRE")
    doc.layers.add("SIG-WIRE", color=5)
    doc.layers.add("SIG-WIRE-TXT", color=3)
    msp = doc.modelspace()

    nets = [n for n in generate_sample(project) if n.cls == "signal"][:limit]
    for i, n in enumerate(nets):
        a = project.cabinets[n.src_cab].drop_point
        b = project.cabinets[n.dst_cab].drop_point
        # 画成折线，模拟电路图里的走线；坐标只是示意，真实电路图里有自己的图面
        mid = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2 + 400 + i * 60)
        pl = msp.add_lwpolyline([a, mid, b], dxfattribs={"layer": "SIG-WIRE"})
        pl.set_xdata("RAILWIRE", [(1000, f"FROM:{n.src_cab}/{n.src_term}"),
                                  (1000, f"TO:{n.dst_cab}/{n.dst_term}")])
        msp.add_text(f"{n.src_cab}/{n.src_term}>{n.dst_cab}/{n.dst_term}",
                     height=100, dxfattribs={"layer": "SIG-WIRE-TXT"}).set_placement(mid)
    doc.saveas(str(path))
    return Path(path)
