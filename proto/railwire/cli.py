"""命令行入口：demo / build / serve（支持单份与多份配线表合并输入）。"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Sequence

from .dxfio import export_layout_dxf, load_type_defaults, read_layout_dxf
from .model import Project, load_project
from .netlist import NetlistResult, load_netlists, write_netlist_audit_xlsx
from .outputs import (state_dict, write_dxf_overlay, write_html, write_png, write_rules_sheet,
                      write_svg, write_xlsx_boards, write_xlsx_bom, write_xlsx_terminal_table,
                      write_xlsx_violations)
from .router import Graph, Route, build_graph, route_all, route_summary
from .rules import Violation, evaluate, load_rules, summarize

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"


@dataclass
class BuildResult:
    project: Project
    graph: Graph
    routes: list[Route]
    violations: list[Violation]
    stats: dict
    netlist: NetlistResult
    out_dir: Path
    files: dict[str, Path] = field(default_factory=dict)


def load_project_any(source: str | Path, layout_json: str | Path | None = None) -> Project:
    source = Path(source)
    if source.suffix.lower() == ".dxf":
        defaults = load_type_defaults(layout_json or (DATA / "layout.json"))
        return read_layout_dxf(source, defaults)
    return load_project(source)


def build(
    layout: str | Path,
    nets_source: str | Path | Sequence[str | Path],
    rules_path: str | Path,
    out_dir: str | Path,
    png: bool = True,
) -> BuildResult:
    """执行完整布线构建流程；nets_source 兼容单文件路径、'sample' 或多文件列表。"""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    project = load_project_any(layout)

    # 统一加载与合并去重（自动过滤同柜跳线、跨表重复连线与重号冲突）
    netlist = load_netlists(nets_source, project)
    project.nets = netlist.nets

    graph = build_graph(project)
    routes, graph = route_all(project, graph)
    rules = load_rules(rules_path)
    violations = evaluate(project, routes, graph, rules)

    summary = route_summary(routes, graph)
    stats = {**project.stats(), **summary, "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
             "hard": sum(1 for v in violations if v.severity == "hard"),
             "violations": len(violations), "severity": summarize(violations)}

    files: dict[str, Path] = {}
    st_payload = state_dict(project, routes, graph, violations, netlist.issues)
    st_payload["reconciliation"] = netlist.reconciliation
    files["state"] = out / "state.json"
    files["state"].write_text(json.dumps(st_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    files["audit_xlsx"] = write_netlist_audit_xlsx(netlist, out / "配线解析对账报告.xlsx")
    files["svg"] = write_svg(project, routes, out / "布线平面图.svg")
    files["html"] = write_html(project, routes, violations, stats, out / "校验报告.html", files["svg"])
    files["terminal_xlsx"] = write_xlsx_terminal_table(project, routes, out / "端子接线表.xlsx")
    files["board_xlsx"] = write_xlsx_boards(project, routes, out / "端子板配线表.xlsx")
    files["bom_xlsx"] = write_xlsx_bom(project, routes, out / "线材清册.xlsx")
    files["violation_xlsx"] = write_xlsx_violations(violations, out / "校验报告.xlsx")
    src_dxf = Path(layout) if Path(layout).suffix.lower() == ".dxf" else None
    files["dxf"] = write_dxf_overlay(project, routes, src_dxf, out / "布线叠加图.dxf")
    if png:
        try:
            files["png"] = write_png(project, routes, out / "布线预览.png")
        except Exception as e:  # matplotlib 缺失时不影响主流程
            print(f"[warn] PNG 预览生成失败：{e}", file=sys.stderr)

    return BuildResult(project=project, graph=graph, routes=routes, violations=violations,
                       stats=stats, netlist=netlist, out_dir=out, files=files)


def print_report(res: BuildResult) -> None:
    s = res.stats
    print("=" * 66)
    print(f"房间 {s['rooms']} · 柜体 {s['cabinets']} · 端子 {s['terminals']} · 走线架 {s['trays']}")
    print(f"线缆 {s['nets']} 条，已布线 {s['routed']} 条，失败 {s['failed']} 条，总长 {s['length_m']} m")
    for cls, d in sorted(s.get("by_class", {}).items()):
        print(f"  - {cls:7s} {d['count']:3d} 条  {d['length_m']:8.1f} m")
    sev = s.get("severity", {})
    print(f"校验：硬性 {sev.get('hard', 0)} · 提示 {sev.get('soft', 0)} · 建议 {sev.get('advisory', 0)}")
    for v in res.violations[:8]:
        print(f"  [{v.severity:8s}] {v.rule_id} {v.title} :: {v.detail}")
    rec = getattr(res.netlist, "reconciliation", None) or {}
    if rec:
        bal_tag = "守恒" if rec.get("all_balanced") else "存在差额"
        print(f"对账：{rec.get('formula', '')} | 完整率 {rec.get('coverage_pct', 100)}%（{bal_tag}）")
    if res.netlist.issues:
        print(f"网表告警 {len(res.netlist.issues)} 条：")
        for m in res.netlist.issues[:5]:
            print("  -", m)
    hottest = s.get("hottest_edges", [])
    if hottest:
        print("最拥挤通道：")
        for e in hottest[:3]:
            print(f"  - {e['tray']}: {e['fill']:.1%} (上限 {e['limit']:.0%})")
    print("输出：")
    for k, p in res.files.items():
        print(f"  - {k:15s} {p}")
    print("=" * 66)


def make_demo(layout_json: Path, workdir: Path) -> dict[str, Path]:
    """生成一套完整示例：布置图 DXF + 配线表 XLSX + 电路图 DXF。"""
    from .samples import write_sample_circuit, write_sample_xlsx

    workdir.mkdir(parents=True, exist_ok=True)
    proj = load_project(layout_json)
    files = {
        "layout_dxf": export_layout_dxf(layout_json, workdir / "室内信号设备平面布置图.dxf"),
        "netlist_xlsx": write_sample_xlsx(proj, workdir / "配线表-示例.xlsx"),
        "circuit_dxf": write_sample_circuit(proj, workdir / "电路图-示例.dxf"),
    }
    return files


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="railwire", description="铁路电务机械室室内布线自动化（原型）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("demo", help="生成示例数据并跑完整流程")
    d.add_argument("--out", default=str(ROOT / "out"))
    d.add_argument("--samples", default=str(ROOT / "data" / "samples"))

    b = sub.add_parser("build", help="用指定输入跑一遍")
    b.add_argument("--layout", default=str(ROOT / "data" / "layout.json"),
                   help="布置图：data/layout.json 或 .dxf")
    b.add_argument("--nets", nargs="+", default=["sample"],
                   help="网表：sample 或一个/多个 .xlsx/.dxf 配线文件")
    b.add_argument("--rules", default=str(ROOT / "data" / "rules.json"))
    b.add_argument("--out", default=str(ROOT / "out"))

    rs = sub.add_parser("rules-sheet", help="导出规则签认表（设计方填条款与阈值）")
    rs.add_argument("--rules", default=str(ROOT / "data" / "rules.json"))
    rs.add_argument("--out", default=str(ROOT / "out" / "规则签认表.xlsx"))

    s = sub.add_parser("serve", help="启动本地 Web 界面")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--layout", default=str(ROOT / "data" / "layout.json"))
    s.add_argument("--nets", nargs="+", default=[str(ROOT / "data" / "samples" / "配线表-示例.xlsx")],
                   help="一个或多个配线表路径（.xlsx / .dxf）")
    s.add_argument("--rules", default=str(ROOT / "data" / "rules.json"))
    s.add_argument("--out", default=str(ROOT / "out"))

    args = ap.parse_args(argv)

    if args.cmd == "demo":
        samples = Path(args.samples)
        made = make_demo(DATA / "layout.json", samples)
        print("示例数据：")
        for k, p in made.items():
            print(f"  - {k:14s} {p}")
        res = build(made["layout_dxf"], str(made["netlist_xlsx"]), DATA / "rules.json", args.out)
        print_report(res)
        return 0

    if args.cmd == "build":
        nets_arg = args.nets[0] if len(args.nets) == 1 else args.nets
        res = build(args.layout, nets_arg, args.rules, args.out)
        print_report(res)
        return 0

    if args.cmd == "rules-sheet":
        path = write_rules_sheet(load_rules(args.rules), args.out)
        print(f"规则签认表已输出：{path}")
        return 0

    if args.cmd == "serve":
        from .server import serve

        nets_list = list(args.nets)
        if len(nets_list) == 1 and nets_list[0].lower() != "sample" and not Path(nets_list[0]).exists():
            made = make_demo(DATA / "layout.json", Path(args.out).parent / "data" / "samples")
            nets_list = [str(made["netlist_xlsx"])]
        nets_arg = nets_list[0] if len(nets_list) == 1 else nets_list
        serve(layout=args.layout, nets=nets_arg, rules=args.rules, out=args.out, port=args.port)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
