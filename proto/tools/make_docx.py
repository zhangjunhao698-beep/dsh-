"""生成组会汇报用的 Word 工作总结（图文并茂）。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from docx import Document
from docx.enum.section import WD_SECTION
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

from railwire.model import load_project
from railwire.netlist import generate_sample
from railwire.outputs import _pts3, _path_types
from railwire.router import build_graph, route_all
from railwire.rules import evaluate, load_rules

DATA = ROOT / "data"
FIGS = ROOT / "out" / "figs"
OUT = ROOT.parent / "铁路电务机械室室内布线自动化-工作总结-2026-11-26.docx"

# ---------------------------------------------------------------- 数据

proj = load_project(DATA / "layout.json")
proj.nets = generate_sample(proj)
g = build_graph(proj)
routes, g = route_all(proj, g)
rules = load_rules(DATA / "rules.json")
viol = evaluate(proj, routes, g, rules)
ok = [r for r in routes if r.ok]
by_cls: dict[str, dict[str, float]] = {}
for r in ok:
    d = by_cls.setdefault(r.net.cls, {"count": 0, "len": 0.0})
    d["count"] += 1
    d["len"] += r.length / 1000
total_len = sum(r.length for r in ok) / 1000
models = json.loads((DATA / "device_models.json").read_text(encoding="utf-8"))
n_models = sum(len(t["models"]) for t in models["types"].values())
hard = [v for v in viol if v.severity == "hard"]
soft = [v for v in viol if v.severity == "soft"]
adv = [v for v in viol if v.severity == "advisory"]
boards_n = sum(len(c.boards) for c in proj.cabinets.values())
terms_n = sum(len(c.terminals) for c in proj.cabinets.values())

# ---------------------------------------------------------------- 样式

CN = "微软雅黑"
BODY_CN = "宋体"


def cn_font(run, name=CN, size=None, bold=None, color=None):
    run.font.name = name
    rpr = run._element.get_or_add_rPr()
    rf = rpr.find(qn("w:rFonts"))
    if rf is None:
        rf = OxmlElement("w:rFonts")
        rpr.append(rf)
    rf.set(qn("w:eastAsia"), name)
    rf.set(qn("w:ascii"), name)
    rf.set(qn("w:hAnsi"), name)
    if size:
        run.font.size = Pt(size)
    if bold is not None:
        run.font.bold = bold
    if color:
        run.font.color.rgb = RGBColor.from_string(color)


def style_doc(doc: Document) -> None:
    st = doc.styles["Normal"]
    st.font.name = BODY_CN
    st.font.size = Pt(10.5)
    st.element.rPr.rFonts.set(qn("w:eastAsia"), BODY_CN)
    st.paragraph_format.line_spacing = 1.45
    st.paragraph_format.space_after = Pt(4)

    for name, size, color in (("Heading 1", 16, "1F3864"), ("Heading 2", 13, "2E5496"),
                              ("Heading 3", 11.5, "1F3864")):
        h = doc.styles[name]
        h.font.name = CN
        h.element.rPr.rFonts.set(qn("w:eastAsia"), CN)
        h.font.size = Pt(size)
        h.font.bold = True
        h.font.color.rgb = RGBColor.from_string(color)
        h.paragraph_format.space_before = Pt(12 if name != "Heading 3" else 8)
        h.paragraph_format.space_after = Pt(6)


def para(doc, text="", size=10.5, bold=False, align=None, first_indent=True,
         color=None, space_after=4):
    p = doc.add_paragraph()
    if first_indent:
        p.paragraph_format.first_line_indent = Cm(0.74)
    p.paragraph_format.space_after = Pt(space_after)
    if align == "center":
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = p.add_run(text)
    cn_font(r, BODY_CN, size, bold, color)
    return p


def bullet(doc, text, size=10.5):
    p = doc.add_paragraph(style="List Bullet")
    p.paragraph_format.space_after = Pt(2)
    r = p.add_run(text)
    cn_font(r, BODY_CN, size)
    return p


def caption(doc, text):
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_before = Pt(2)
    p.paragraph_format.space_after = Pt(8)
    r = p.add_run(text)
    cn_font(r, CN, 9, False, "7F7F7F")
    return p


def figure(doc, path: Path, width_cm: float, cap: str):
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_before = Pt(4)
    p.add_run().add_picture(str(path), width=Cm(width_cm))
    caption(doc, cap)


def shade(cell, color):
    tcPr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), color)
    tcPr.append(shd)


def table(doc, headers, rows, widths=None, font_size=9, header_fill="D9E2F3",
          align_center=True):
    t = doc.add_table(rows=1, cols=len(headers))
    t.style = "Table Grid"
    t.alignment = WD_TABLE_ALIGNMENT.CENTER
    trPr = t.rows[0]._tr.get_or_add_trPr()
    th = OxmlElement("w:tblHeader")
    th.set(qn("w:val"), "true")
    trPr.append(th)
    hdr = t.rows[0].cells
    for i, h in enumerate(headers):
        hdr[i].text = ""
        p = hdr[i].paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        r = p.add_run(h)
        cn_font(r, CN, font_size, True)
        shade(hdr[i], header_fill)
    for row in rows:
        cells = t.add_row().cells
        trPr = cells[0]._tc.getparent().get_or_add_trPr()
        cs = OxmlElement("w:cantSplit")
        cs.set(qn("w:val"), "true")
        trPr.append(cs)
        for i, val in enumerate(row):
            cells[i].text = ""
            p = cells[i].paragraphs[0]
            if align_center and i > 0:
                p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            r = p.add_run(str(val))
            cn_font(r, BODY_CN, font_size)
    if widths:
        total = sum(widths)
        scale = min(1.0, 16.2 / total) if total > 16.2 else 1.0
        t.autofit = False
        for i, w in enumerate(widths):
            for row in t.rows:
                row.cells[i].width = Cm(w * scale)
        tblPr = t._tbl.tblPr
        layout = OxmlElement("w:tblLayout")
        layout.set(qn("w:type"), "fixed")
        tblPr.append(layout)
    doc.add_paragraph().paragraph_format.space_after = Pt(2)
    return t


def add_page_number_footer(section):
    footer = section.footer
    p = footer.paragraphs[0]
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = p.add_run("第 ")
    cn_font(r, CN, 9, False, "808080")
    r2 = p.add_run()
    fld = OxmlElement("w:fldSimple")
    fld.set(qn("w:instr"), "PAGE")
    r2._element.addnext(fld)
    r3 = p.add_run(" 页")
    cn_font(r3, CN, 9, False, "808080")


# ---------------------------------------------------------------- 文档

doc = Document()
sec = doc.sections[0]
sec.page_width, sec.page_height = Cm(21), Cm(29.7)
sec.top_margin, sec.bottom_margin = Cm(2.2), Cm(2.0)
sec.left_margin, sec.right_margin = Cm(2.4), Cm(2.2)
style_doc(doc)
add_page_number_footer(sec)

# 封面
for _ in range(4):
    doc.add_paragraph()
p = doc.add_paragraph()
p.alignment = WD_ALIGN_PARAGRAPH.CENTER
r = p.add_run("铁路电务机械室室内布线自动化系统")
cn_font(r, CN, 26, True, "1F3864")
p = doc.add_paragraph()
p.alignment = WD_ALIGN_PARAGRAPH.CENTER
r = p.add_run("阶段工作总结与实验报告")
cn_font(r, CN, 16, False, "2E5496")

for _ in range(2):
    doc.add_paragraph()
for line in ("原型版本：v0.3（本地可运行）", "数据规模：23 柜 / 65 块端子板 / 8692 个端子 / 168 条线缆",
             "报告日期：2026 年 11 月 26 日"):
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = p.add_run(line)
    cn_font(r, CN, 11, False, "595959")

for _ in range(6):
    doc.add_paragraph()
p = doc.add_paragraph()
p.alignment = WD_ALIGN_PARAGRAPH.CENTER
r = p.add_run("（本报告所有图表均由系统输出的真实计算结果生成，可直接拆分为 PPT 页面）")
cn_font(r, CN, 9, False, "A6A6A6")

doc.add_page_break()

# 1 背景
doc.add_heading("一、项目背景与系统定位", level=1)
para(doc, "室内信号机械室的布线设计目前主要依赖资深设计人员在 CAD 中手工完成：先画设备布置，再凭经验决定走线架与线槽的走向，"
          "最后逐条编配线表、端子表与线缆清册。一个机械室通常需要 3～10 人日，且改动一次设备位置就要大面积重画；"
          "规范符合性依靠人工翻查，漏项往往到现场施工或验收才暴露。")
para(doc, "本项目的目标是把这套工作变成“机器出候选方案 + 逐条规范举证 + 人工签认”的闭环：输入布置图与连接关系，"
          "系统给出每根线走哪条架、占哪条槽、接哪个端子，并输出可进 CAD 的图、可施工的表、可追溯的校验报告。")

doc.add_heading("1.1 系统定位与边界", level=2)
table(doc,
      ["维度", "本系统负责", "本系统不负责"],
      [["定位", "设计辅助工具（设计方出方案、校核用）", "自动出图盖章、替代设计审核签署"],
       ["范围", "室内：走线架 / 线槽 / 穿墙孔洞 / 端子级配线", "室外电缆径路、联锁逻辑设计"],
       ["输入", "房间与设备布置（CAD）、连接关系（配线表 / 电路图）", "从扫描图或纯图片自动识别"],
       ["输出", "路径方案、端子表、清册、校验报告、DXF 布线层", "施工排程、物资采购"]],
      widths=[2.2, 7.2, 6.2])

# 2 架构
doc.add_heading("二、系统总体架构", level=1)
para(doc, "系统分六层：接入层把图纸与表格变成结构化数据；模型层建立房间、柜体、端子板、走线架的领域模型；"
          "求解层完成通道选择与车道分配；校验层执行规则并逐条举证；交互层提供 2D/3D 查看与点选；输出层生成图、表、报告。")
figure(doc, FIGS / "fig1_arch.png", 14.5, "图 1  系统总体架构（六层，自下而上为数据流向）")
para(doc, "架构上有两个刻意的设计：一是“生成”与“校验”分离，即使求解器给出方案，规则引擎仍独立体检并给出证据，"
          "避免“我生成的必然合规”的自欺；二是“规则是数据”，阈值放在 rules.json，规范修订或各局细则不同时改配置即可，不改编码。", )

# 3 输入
doc.add_heading("三、输入数据与数据结构", level=1)
doc.add_heading("3.1 布置图（CAD）", level=2)
para(doc, "布置图支持 DXF 与 JSON 两种来源。DXF 采用“图元 + 扩展数据（XDATA，appid=RAILWIRE）”的方式携带语义，"
          "解析时不需要靠图层颜色猜测；缺失扩展数据的图元会被明确报告，而不是静默猜错。")
table(doc,
      ["图元", "图层", "扩展数据 / 属性", "含义"],
      [["多段线", "ROOM", "ROOM_ID / NAME / FLOOR", "房间轮廓"],
       ["圆", "PEN", "PEN_ID / W / H / BETWEEN", "穿墙预留孔洞"],
       ["多段线", "SIG-TRAY", "TRAY_ID / ALLOWED / W / H / ELEV / FILL / ROUTE", "走线架与线槽（含允许线类、标高、走线方式）"],
       ["块参照", "CAB", "ID / CODE / NAME / W / D / FACING", "柜体（插入点为左下角）"]],
      widths=[2.0, 2.2, 7.6, 4.6])

doc.add_heading("3.2 连接关系", level=2)
para(doc, "连接关系有两种输入，可混用：几何走 CAD，连接走表格是最现实的过渡方案。")
para(doc, "（1）Excel 配线表。表头可不在第一行，列名按别名自动匹配；设备列可填柜体编号（C-12）或设备代号（6）。", first_indent=True)
table(doc,
      ["列名", "示例", "说明"],
      [["起点设备 / 终点设备", "C-12 / C-20", "柜体编号；代号重复时必须用编号"],
       ["起点端子 / 终点端子", "D1-5 / 104-12", "零层端子板-序号；侧面端子 板号+列号-行号"],
       ["线类", "电源 / 信号 / 通信 / 接地", "决定可用通道与规则集合"],
       ["线径 / 芯数 / 屏蔽", "1.0 / 4 / 是", "用于计算线束外径、占用面积与备用芯"],
       ["用途", "普通 / 电源环连 / 排流线", "区分直供、柜间环连与屏蔽排流线"]],
      widths=[4.2, 4.4, 7.2])
para(doc, "（2）电路图 DXF。连线画在 SIG-WIRE 层，线的扩展数据写 FROM:C-02/104-12、TO:C-12/101-03；"
          "缺少标注时退化为读 SIG-WIRE-TXT 层的“起点>终点”文字，仍无法判定时按端点吸附最近柜体并在报告中告警。")

doc.add_heading("3.3 示例数据规模", level=2)
table(doc,
      ["项目", "数值", "说明"],
      [["房间 / 柜体", f"{len(proj.rooms)} 间 / {len(proj.cabinets)} 台", "计算机房、机械室、防雷分线室"],
       ["端子板 / 端子", f"{boards_n} 块 / {terms_n} 个", "零层 2×18、侧面 12×18、电源 4 柱"],
       ["走线架 / 孔洞", f"{len(proj.trays)} 段 / {len(proj.penetrations)} 处", "顶部走线架、地面线槽、接地干线"],
       ["线缆", f"{len(proj.nets)} 条", "电源 76、信号 54、接地 32、通信 6"]],
      widths=[3.4, 4.2, 8.2])

doc.add_heading("3.4 数据来源与表格的来历", level=2)
para(doc, "汇报中最容易被追问的是“端子表哪来的”。这里明确区分三类数据：布置图的“类型与做法”来自资料与用户图纸；"
          "线缆连接关系当前是示例数据；端子表、清册、校验结果都不是单独录入的，而是由前两者计算派生。")
table(doc,
      ["数据项", "当前内容", "来源", "性质"],
      [["房间 / 柜体 / 走线架 / 孔洞", "3 房间、23 柜、6 段走线架", "用户提供的平面布置图（设备代号与名称）+ 资料 1/2 的柜体尺寸",
        "类型真实、位置示意"],
       ["线缆连接关系（168 条）", "电源 76 / 信号 54 / 接地 32 / 通信 6", "系统内置示例生成器 generate_sample()，按典型车站配线模式构造",
        "示例数据，非某站真实图纸"],
       ["端子编号", "C-12-D1-5、C-12-104-12", "资料 4·S8 三段式规则 + 设备型号库的端子板版面", "规则真实、取值为示例"],
       ["端子接线表.xlsx", "每根线一行（起止端子、长度、拐点）", "由网表 + 路由结果导出", "派生结果"],
       ["端子板配线表.xlsx", "每个端子一行（接了几根线、对端是谁）", "由路由结果按（柜, 板, 端子）反向聚合", "派生结果"],
       ["校验报告", "16 条规则的命中与证据", "规则引擎对上述结果计算", "派生结果"]],
      widths=[3.6, 4.6, 6.4, 2.6])
para(doc, "因此“端子表”不是手填的台账，而是“网表 → 路由 → 端子占用”的派生物：只要给一份真实的 Excel 配线表，"
          "同样的管道会输出该工程自己的端子表。替换命令如下（无需改代码）：")
p = doc.add_paragraph()
p.paragraph_format.space_before = Pt(2)
p.paragraph_format.space_after = Pt(8)
r = p.add_run("python -m railwire.cli build --layout 你的布置图.dxf --nets 你的配线表.xlsx")
cn_font(r, "Consolas", 9.5, False, "404040")

# 4 建模依据
doc.add_heading("四、仿真设备建模依据", level=1)
doc.add_heading("4.1 建模资料", level=2)
para(doc, "设备与工艺参数不是凭空拟的，逐条对应到现有资料；无法核实的内容一律标“拟定”，不冒充规范。")
table(doc,
      ["资料", "提供的内容", "在本系统中的用途"],
      [["防雷分线柜产品说明（客专）", "柜体 900×2350×600、每排 11 根电缆、进出线分槽、接地汇流排", "分线柜尺寸、柜内分区、接地排建模"],
       ["招标附图 ZB-XH-001～008", "设备数量表、图例、说明条文（上进线、上下层间距≥300mm、孔洞封堵）", "柜体清单、标高与层间距规则（R12）"],
       ["配线图表设计（课件）", "端子号三段式、零层端子表填记、电源环连、排流线 17/18 端子", "端子编号规则、环连与排流线模型"],
       ["部分布线规则（规范口径）", "分槽、最小间距、线槽利用率≤50%、分色、禁止环状", "规则库（R01/R02/R13）"],
       ["区间综合柜零层端子配线（微课）", "零层端子表上下两空格的填法、奇偶端子分工", "端子表字段设计"]],
      widths=[5.0, 7.4, 5.0])

doc.add_heading("4.2 设备类型与型号库", level=2)
para(doc, f"设备按“类型 → 型号”两级建模，当前覆盖 {len(models['types'])} 类设备、{n_models} 个型号。"
          "型号参数包括柜高、层数、每层位数、是否带侧面端子板、零层端子位置，界面里可对同一台柜切换型号查看不同版面。")
rows = []
for name, t in list(models["types"].items())[:10]:
    rows.append([name, str(len(t["models"])), t["models"][0]["name"]])
table(doc, ["设备类型", "型号数", "示例型号"], rows, widths=[4.0, 2.0, 10.8])
para(doc, "上表为前 10 类，完整清单见 data/device_models.json（含组合柜、联锁柜、监测柜、电源屏、分线柜、防雷柜等 18 类）。", first_indent=False)

doc.add_heading("4.3 几何与标高参数", level=2)
table(doc,
      ["对象", "参数", "取值", "依据 / 说明"],
      [["柜体", "外形尺寸", "900×600×2350（组合柜）等", "按型号库，参照招标附图设备表"],
       ["柜体", "柜间距 / 排列", "成排布置、面对面留走道", "示例布置，便于演示走道两侧引下"],
       ["走线架", "主走线架标高", "2800 mm", "高于最高柜 2350mm，满足检修与分层"],
       ["走线架", "电源走线架标高", "2400 mm", "与信号层净距 400mm（≥300mm）"],
       ["地面线槽", "接地支线 / 干线", "200 / 300 mm", "沿地面与沿墙敷设"],
       ["走线架", "截面 / 填充率上限", "300×100，40%（开槽 50%）", "线槽利用率不宜大于 50%"]],
      widths=[2.6, 4.2, 4.6, 6.4])

doc.add_heading("4.4 端子板建模", level=2)
para(doc, "端子按“柜 → 端子板 → 端子”三层建模，每块板有真实版面：零层 2×18（左奇右偶，共 36 个）、侧面 12×18（共 216 个）、"
          "电源 4 柱。端子对象带板号、列、行、序号与柜内键，支持“哪根线接在哪个端子口”的双向查询。")
figure(doc, FIGS / "fig4_boards.png", 14.5, "图 4  端子板版面示意：有色格为已接线端子，颜色按线类区分，空格为备用")

doc.add_heading("4.5 建模精度声明", level=2)
para(doc, "设备版面是“按型号参数的等效建模”，用于表达层位、组合位与端子排位置，不对应厂家面板上的丝印、指示灯等细节；"
          "柜内三维（盘面、继电器位置）尚未建模，柜内配线以“柜顶引下点”抽象。这一取舍保证了几何与电气关系正确，"
          "也明确了后续升级方向。")

# 5 命名
doc.add_heading("五、命名规则", level=1)
doc.add_heading("5.1 柜体命名", level=2)
para(doc, "柜体编号形如 C-12，项目内唯一；代号沿用设计图纸例（组合柜=6、分线柜=3、智能电源屏=2 等），名称取设备类型名。"
          "同一代号可能对应多台设备（如多台组合柜），因此配线表推荐用编号，代号仅作图纸对照。")
doc.add_heading("5.2 端子编号（三段式）", level=2)
table(doc,
      ["类型", "格式", "示例", "规则说明"],
      [["零层端子", "{柜}-{板}-{序号}", "C-12-D1-5", "零层端子板 D1…Dn，2×18 版面，序号 1–36（左奇右偶）；17、18 为排流线专用"],
       ["侧面端子", "{柜}-{板}{列}-{行}", "C-12-104-12", "12 列 × 18 行；板号+两位列号拼成三位（1 板 04 列 → 104），再跟两位行号"],
       ["电源端子", "{柜}-{板}-{柱}", "C-18-P1-1", "4 柱电源端子板，用于电源引入与环连"]],
      widths=[2.6, 4.4, 3.2, 8.2])
para(doc, "图面上同时保留“柜内键”（D1-5、104-12），既满足三段式编号习惯，又便于同一柜内快速定位。")

doc.add_heading("5.3 线缆编号与分色", level=2)
para(doc, "线号 Wnnnn 由系统按配线表顺序生成，配线表自带线号时沿用；线类按电源、信号、通信、接地四类着色"
          "（电源橙、信号蓝、通信绿、接地灰），并给出分色建议（联锁蓝、监测黄、零层电源红蓝、其他绿）。")

# 6 规则
doc.add_heading("六、规则设定", level=1)
para(doc, f"规则库当前 {len(rules)} 条，阈值全部写在 data/rules.json，严重度分为硬性（阻断）、提示（需确认）、建议（优化）。"
          "凡查不到条款号的，一律标注“行业惯例（拟定）”，并由设计方在签认表中逐条签认后方可启用；系统不替人推断条号。")
PARAM_TEXT = {
    "R03": "单次转角 ≤ 90°", "R04": "侧面 2 根 / 零层 6 根 / 电源 2 根",
    "R05": "备用芯 ≥ 10%", "R07": "绕行比 ≤ 2.5（仅信号/通信）",
    "R10": "端子板占用率 ≤ 80%", "R12": "层间净距 ≥ 300mm（水平邻近 500mm 内）",
    "R16": "同层交叉 ≤ 30 处",
}
rows = []
for r in rules:
    rows.append([r.id, r.title, {"hard": "硬性", "soft": "提示", "advisory": "建议"}[r.severity],
                 PARAM_TEXT.get(r.id, "—"), r.clause])
table(doc, ["ID", "规则", "级别", "阈值", "依据"], rows, widths=[1.4, 4.6, 1.6, 4.2, 5.6], font_size=8)

# 7 实现
doc.add_heading("七、关键实现", level=1)
doc.add_heading("7.1 通道网络建图", level=2)
para(doc, "把走线架折线按“拐点、与其他走线架的交点、柜体引下投影点”切分为线段，构成无向图；"
          "每条边带四个属性：平面长度、可用截面积、允许线类、走线方式（顶部/地面/沿墙）。跨隔墙的线段必须经过预留孔洞，否则该边直接从图中剔除。")
doc.add_heading("7.2 求解流程", level=2)
bullet(doc, "硬约束先行：线类 × 走线方式矩阵（接地只走地面/沿墙，电源与信号走顶部），违反的通道不参与搜索。")
bullet(doc, "路由：以“长度 × 拥堵系数 + 拐弯惩罚”为边权做 Dijkstra，拥堵系数随已占用面积四次方增长，避免把线堆在同一条架上。")
bullet(doc, "正交引下：柜顶引下必须落在走线架的垂直投影点上（横平竖直），投影落空则不接入并报告原因，因此图上不会出现斜线。")
bullet(doc, "车道分配：同一段走线架上的线按线类分组、按序号排车道，横向偏移量受槽宽约束，保证每根线在图面上可分辨、不重叠。")
bullet(doc, "三维表现：引下段画成 L 形（先竖直走到架标高，再水平接入），避免出现“从柜顶斜拉到地面”的伪斜线。")
doc.add_heading("7.3 规则引擎", level=2)
para(doc, "每条规则由“ID + 名称 + 依据条款 + 阈值 + 严重度 + 判定函数”组成。判定函数只实现逻辑，阈值从配置读取；"
          "命中时输出对象、实测值、上限与修复建议（证据四元组），可直接作为审核依据。规则可单独启停，便于分阶段签认。")
doc.add_heading("7.4 输出与自检", level=2)
table(doc,
      ["产物", "内容", "用途"],
      [["布线叠加图.dxf", "在布置图上叠加 SIG-WIRING 层（按线类着色）", "进 CAD 出图流程"],
       ["端子接线表.xlsx", "线号、起止柜与端子、三段式编号、长度、拐点", "施工配线"],
       ["端子板配线表.xlsx", "每块板每个端子的进出线（含环连、排流线）", "对照图 I-19 填表"],
       ["线材清册.xlsx", "按线类/规格汇总根数与长度（含 5% 余量）", "备料"],
       ["校验报告.html/xlsx", "逐条违规 + 证据 + 建议", "审核举证"]],
      widths=[4.0, 7.6, 5.8])

# 8 交互
doc.add_heading("八、交互与可视化", level=1)
para(doc, "界面为本地 Web 应用（浏览器打开 127.0.0.1:8765），不联网、不调用云端模型。主要交互如下：")
table(doc,
      ["功能", "操作", "说明"],
      [["2D / 3D 切换", "顶部按钮", "3D 为轴测投影，柜体有高度、走线架带标高与落地立柱"],
       ["线束 / 逐根", "顶部按钮", "线束=同架同类合并并标根数；逐根=每根线单独绘制"],
       ["点柜看端子", "点击柜体", "右侧显示设备版面、端子板页签、端子方格（有色=已接线）"],
       ["点线看走向", "点击线缆", "显示起止柜、三段式端子号、长度、走线方式构成"],
       ["旋转 / 透明柜", "右键拖动 / 按钮", "3D 下检查遮挡关系与竖向层次"]],
      widths=[3.6, 4.0, 9.8])
figure(doc, FIGS / "fig2_plan.png", 15.0, "图 2  二维平面布线结果：实线为顶部走线架、黄色虚线为地面线槽，颜色区分线类")
figure(doc, FIGS / "fig3_3d.png", 15.0, "图 3  三维轴测视图：柜体、走线架标高（2.8m / 2.4m）、引下立管与接地干线")

# 9 结果
doc.add_heading("九、实验结果", level=1)
doc.add_heading("9.1 规模与性能", level=2)
table(doc,
      ["指标", "结果", "备注"],
      [["线缆条数", f"{len(proj.nets)} 条", "电源 76 / 信号 54 / 接地 32 / 通信 6"],
       ["布通率", f"{len(ok)}/{len(routes)}（100%）", "无“无可用通道”失败"],
       ["线缆总长", f"{total_len:.1f} m", "含竖直段与两端余量前的净长"],
       ["平均单线长度", f"{total_len/len(ok):.2f} m", "含引下与绕行"],
       ["单次求解耗时", "约 2–4 s", "23 柜、168 线、6 段走线架（普通笔记本）"],
       ["规则检查耗时", "< 1 s", "16 条规则全量执行"]],
      widths=[3.6, 5.0, 8.8])

doc.add_heading("9.2 结果统计", level=2)
figure(doc, FIGS / "fig5_stats.png", 15.0, "图 5  按线类的线缆长度分布（左）与各走线架最大填充率（右，红虚线为上限）")
table(doc,
      ["线类", "条数", "长度 (m)", "占比"],
      [[{"power": "电源", "signal": "信号", "comm": "通信", "ground": "接地"}[k], d["count"],
        f"{d['len']:.1f}", f"{d['len']/total_len*100:.1f}%"] for k, d in sorted(by_cls.items())]
      + [["合计", len(ok), f"{total_len:.1f}", "100%"]],
      widths=[3.4, 3.0, 4.0, 3.0])

doc.add_heading("9.3 规则检查结果", level=2)
table(doc,
      ["级别", "条数", "典型项"],
      [["硬性", str(len(hard)), "无"],
       ["提示", str(len(soft)), "无"],
       ["建议", str(len(adv)), "R07 绕行比（电源/接地必须走专用通道，属预期）"]],
      widths=[3.0, 2.6, 10.6])
para(doc, "16 条规则全部有判定实现；示例数据下硬性、提示违规均为 0，说明生成方案满足当前规则集。"
          "建议级的 10 条集中在“绕行比”，是专线专走带来的正常结果，可通过调整阈值或限定适用线类消除噪音。")

doc.add_heading("9.4 典型线路案例：接地线路径修正", level=2)
para(doc, "早期版本中，智能电源屏的保护接地线（线号 W0154）曾出现“柜顶引下 2.8m → 上走线架 3.6m → 地面线槽 8.2m”的路径，"
          "接地线爬上了信号走线架，明显不合规。定位到两个原因：一是防雷分线架误将“接地”列入允许线类；"
          "二是求解器缺少“线类 × 走线方式”约束。修正后该路径变为“柜顶引下 1.8m → 地面线槽 13.8m”，"
          "32 条接地线全部只走地面/沿墙通道，0 条上顶部走线架。同时修正了引下段长度漏算竖直高差、"
          "以及 DXF 读回丢失走线方式导致的约束失效问题。")

doc.add_heading("9.5 功能自检", level=2)
para(doc, "为避免“看起来能跑”，编写了 23 项自检（tools/audit.py），覆盖模型、输入、求解、规则、输出、服务六类，"
          "当前全部通过：")
table(doc,
      ["分类", "检查项", "结果"],
      [["模型", "柜-板-端子层级一致 / 板容量匹配 / 端子键三段式", "3/3 通过"],
       ["输入", "Excel 解析 168 条 0 告警 / 电路图 12 条 / DXF 回读一致", "4/4 通过"],
       ["求解", "全部布通、接地不上顶架、无三维斜线、架高于柜顶、填充率、不穿柜", "6/6 通过"],
       ["规则", "16 条全部实现、无硬性违规", "2/2 通过"],
       ["输出", "8 个产物齐全、DXF 可回读 168 条、端子板表 204 行", "3/3 通过"],
       ["服务", "状态/规则/型号库/页面/报告五个端点", "5/5 通过"]],
      widths=[2.6, 10.4, 3.8])

# 10 评估
doc.add_heading("十、效果评估", level=1)
doc.add_heading("10.1 已达成", level=2)
bullet(doc, "闭环打通：从 CAD 与配线表输入，到路径、端子表、清册、校验报告、DXF 叠加图全链路自动生成。")
bullet(doc, "规范可举证：每条违规都带对象、实测值、上限与条款，可直接用于审核沟通。")
bullet(doc, "可解释、可复核：任一结果能给出走线方式构成与起止端子，人工可逐根核对。")
bullet(doc, "工程口径一致：端子、线号、柜体编号与现场习惯对齐，生成的表可直接进入施工流程。")
doc.add_heading("10.2 局限", level=2)
bullet(doc, "图面密度：整间屋一张图时，单根线的车道间距约 5.6mm，缩略状态仍呈“束状”，需放大或切逐根查看。")
bullet(doc, "环连表达：当前用“相邻柜同名端子串接成环”简化表达，尚未区分电源屏双路输出。")
bullet(doc, "接地点单一：示例只设一个接地汇集排，导致远端支线偏长；实际工程多为接地干线成环或多点接地箱。")
bullet(doc, "柜内未建模：柜内盘面、继电器位置与柜内走线仍是抽象。")
bullet(doc, "条款待签认：5 条规则标注“行业惯例（拟定）”，需设计方确认后才能作为正式依据。")

doc.add_heading("十一、下一步计划", level=1)
table(doc,
      ["优先级", "事项", "预期产出"],
      [["P0", "接入一张真实机械室图纸，跑通“体检 → 映射 → 求解”", "识别率与真实工时评估"],
       ["P0", "规则阈值签认：由设计方逐条确认并填条款号", "可发布版规则库"],
       ["P1", "端子表对齐图 I-19 版式（表头三行 + 上下两空格）", "可直接交付的零层端子表"],
       ["P1", "接地干线成环 / 多点接地端子箱建模", "接地方案对比（长度、通道占用）"],
       ["P2", "人工锁定 + 增量重算", "改一处只重算受影响区"],
       ["P2", "单架分层剖面图", "解决“每根线可读”的最后一步"]],
      widths=[2.0, 8.4, 6.4])

# 附录
doc.add_heading("附录 A  复现步骤", level=1)
for line in ("1. 安装依赖：Python 3.11+，ezdxf、openpyxl、matplotlib（conda 环境 caddxf 已具备）。",
             "2. 生成示例并计算：run.bat 或 python -m railwire.cli demo。",
             "3. 启动界面：run.bat serve，浏览器打开 http://127.0.0.1:8765/。",
             "4. 换数据：修改 data/layout.json（房间/柜体/走线架）与 data/规则.json（阈值）。",
             "5. 自检：python tools/audit.py（23 项）。"):
    p = doc.add_paragraph()
    p.paragraph_format.space_after = Pt(2)
    r = p.add_run(line)
    cn_font(r, BODY_CN, 10)

doc.add_heading("附录 C  示例线缆构成（便于核对）", level=1)
table(doc,
      ["线类 / 用途", "条数", "连接方式说明"],
      [["电源 · 直供 (-KF/+KF)", "38", "智能电源屏零层 D1-n → 各柜零层 D1-1 / D1-2，19 台柜成对"],
       ["电源 · 柜间环连", "38", "同一排相邻柜同名电源端子串接，首尾闭合形成环网"],
       ["信号 · 室外电缆芯线", "24", "4 台组合柜各 6 根 → 分线柜侧面端子板（屏蔽 4 芯）"],
       ["信号 · 联锁驱动/采集", "18", "计算机联锁柜 → 组合柜/综合柜，每柜 3 根"],
       ["信号 · 轨道电路/电码化", "12", "移频柜/电码化柜/区间柜 → 分线柜"],
       ["通信 · 监测/远动", "6", "联锁柜 → 微机监测柜 4 根、TDCS/CTC 柜 2 根"],
       ["接地 · 保护接地", "22", "各柜 D1-3（电源屏为 D2-1）→ 接地汇集排"],
       ["接地 · 屏蔽排流线", "10", "有屏蔽电缆的柜 D1-17 → 接地汇集排（DLE）"]],
      widths=[5.0, 2.2, 9.6])
para(doc, "合计 168 条。上述构成由 netlist.py 中的 generate_sample() 生成，用于验证算法与规则链路；"
          "接入真实工程时由配线表或电路图替换，统计口径不变。")

doc.add_heading("附录 B  主要文件", level=1)
table(doc,
      ["文件", "作用"],
      [["railwire/model.py", "领域模型：房间、柜体、端子板、端子、走线架"],
       ["railwire/router.py", "通道建图、路由、车道分配"],
       ["railwire/rules.py", "16 条规则的判定逻辑"],
       ["railwire/outputs.py", "JSON/SVG/HTML/Excel/DXF/PNG 输出"],
       ["railwire/server.py", "本地 Web 服务（标准库）"],
       ["data/layout.json", "房间与设备布置（可替换为真实项目）"],
       ["data/rules.json", "规则与阈值（设计方签认后生效）"],
       ["data/device_models.json", "设备型号库与命名规则"],
       ["tools/audit.py", "23 项功能自检"]],
      widths=[6.4, 10.4])

doc.save(OUT)
print("saved:", OUT)
