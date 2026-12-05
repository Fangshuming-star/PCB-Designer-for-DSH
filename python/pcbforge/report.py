"""报告：把「检查结论 + 证据 + 判据来源」写成人能读的 Markdown / HTML。

报告必须回答四个问题：
1. 这块板现在是什么状态（阶段、统计、是否可发板）；
2. 每个问题在哪（文件 + 坐标/位号）、依据哪条规则、手册第几章、怎么修；
3. 哪些是已豁免的、谁批的、为什么；
4. 这次结果能不能复现（输入哈希 + 版本）。
"""
from __future__ import annotations

import html
import os
from typing import Any

from . import util


def build_markdown(project, board, drc: dict, route: dict | None = None,
                   place: dict | None = None, dfm: dict | None = None,
                   reviews: dict | None = None, report: dict | None = None) -> str:
    st = board.stats() if board is not None else {}
    lines = [f"# PCB 检查报告：{getattr(project, 'name', '')}", ""]
    lines.append(f"- 生成时间：{util.now_iso()}")
    lines.append(f"- 当前阶段：{getattr(project, 'phase', '?')}")
    lines.append(f"- 板厂档位：{drc.get('limits', {}).get('fab')}")
    lines.append(f"- 统计：{st}")
    lines.append("")
    verdict = "可以进下一阶段" if drc.get("ok") else "**不可以发板**（有 error）"
    lines.append(f"## 1. 结论：{verdict}")
    lines.append("")
    lines.append(f"- DRC：{drc.get('summary', '')}")
    if route:
        lines.append(f"- 布线：{route.get('nets_routed')}/{route.get('nets_total')} 网络，"
                     f"未布通 {route.get('nets_failed')}，过孔 {route.get('vias_added')}，"
                     f"降宽网络 {route.get('neckdown_nets')}")
    if place:
        lines.append(f"- 布局：HPWL {place.get('hpwl_before')} → {place.get('hpwl_after')}，"
                     f"重叠 {place.get('overlaps')}，贴片去耦 {place.get('decoupled')} 个")
    if dfm:
        lines.append(f"- DFM：最小线宽 {dfm.get('min_track_mm')} / 最小焊盘间距 "
                     f"{dfm.get('min_pad_clearance_mm')}，钻孔 {len(dfm.get('drills') or [])} 种")
    lines.append("")
    lines.append("## 2. 问题清单（按严重级别）")
    lines.append("")
    if not drc.get("findings"):
        lines.append("无。")
    else:
        lines.append("| 级别 | 规则 | 说明 | 位置 | 依据（章） | 修法 |")
        lines.append("|---|---|---|---|---|---|")
        order = {"error": 0, "warn": 1, "info": 2}
        for f in sorted(drc["findings"], key=lambda x: order.get(x["severity"], 3)):
            loc = f.get("location")
            locs = f"({loc[0]:.2f},{loc[1]:.2f})" if loc else ""
            lines.append(f"| {f['severity']} | {f['rule']} | {f['message']} | {locs} | "
                         f"第 {f.get('chapter', '')} 章 | {f.get('fix', '')} |")
    lines.append("")
    if drc.get("waived"):
        lines.append("## 3. 已豁免项（必须有人签字，累计 3 次必须改设计）")
        lines.append("")
        for f in drc["waived"]:
            lines.append(f"- {f['rule']}：{f['message']}")
        lines.append("")
    lines.append("## 4. 连通性")
    lines.append("")
    conn = drc.get("connectivity") or {}
    if conn:
        lines.append("| 网络 | 焊盘 | 连通簇 | 已连通 | 未连焊盘 |")
        lines.append("|---|---|---|---|---|")
        for net, info in sorted(conn.items()):
            lines.append(f"| {net} | {info['pads']} | {info['clusters']} | "
                         f"{'✅' if info['connected'] else '❌'} | "
                         f"{', '.join(info['disconnected_pads'][:5])} |")
    else:
        lines.append("（无多焊盘网络）")
    lines.append("")
    if reviews:
        lines.append("## 5. 评审")
        lines.append("")
        lines.append(f"- 合并结论：{reviews.get('summary')}")
        for role, rv in (reviews.get("reviews") or {}).items():
            lines.append(f"- {role}：{rv.get('verdict')}（{rv.get('items')} 项，"
                         f"评审人 {rv.get('reviewer')}）")
        for p in reviews.get("problems") or []:
            lines.append(f"  - ⚠️ {p}")
        lines.append("")
    lines.append("## 6. 可复现性")
    lines.append("")
    lines.append(f"- 主机：{util.host_fingerprint()}")
    lines.append(f"- board.json：{util.sha256_text(board.dumps()) if board is not None else '-'}")
    if report:
        for k, v in report.items():
            lines.append(f"- {k}：{v}")
    lines.append("")
    lines.append("## 7. 依据说明")
    lines.append("")
    lines.append("规则编号 → 手册章号来自 `pcbforge/rules.py` 的 RULES 目录；"
                 "板厂能力来自 `pcbforge/stackup.py` 的 FAB_PROFILES（嘉立创能力页 2026）。"
                 "判据冲突时取更严者：板厂能力 > 器件手册 > 协议规范 > 手册经验值（手册第 17 章）。")
    return "\n".join(lines) + "\n"


def build_html(markdown_text: str, title: str = "PCB 检查报告") -> str:
    """极简 Markdown → HTML（够看即可，不引第三方库）。"""
    out = []
    in_table = False
    for line in markdown_text.splitlines():
        if line.startswith("| "):
            cells = [c.strip() for c in line.strip("|").split("|")]
            if set("".join(cells)) <= set("-: "):
                continue
            tag = "th" if not in_table else "td"
            if not in_table:
                out.append("<table><thead><tr>" +
                           "".join(f"<th>{html.escape(c)}</th>" for c in cells) + "</tr></thead><tbody>")
                in_table = True
            else:
                out.append("<tr>" + "".join(f"<td>{html.escape(c)}</td>" for c in cells) + "</tr>")
            continue
        if in_table:
            out.append("</tbody></table>")
            in_table = False
        if line.startswith("# "):
            out.append(f"<h1>{html.escape(line[2:])}</h1>")
        elif line.startswith("## "):
            out.append(f"<h2>{html.escape(line[3:])}</h2>")
        elif line.startswith("- "):
            out.append(f"<p class='item'>• {html.escape(line[2:])}</p>")
        elif line.strip():
            out.append(f"<p>{html.escape(line)}</p>")
    if in_table:
        out.append("</tbody></table>")
    body = "\n".join(out)
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>{html.escape(title)}</title>
<style>
body{{font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;max-width:1100px;
margin:24px auto;padding:0 18px;color:#1c2430;line-height:1.65;background:#fbfcfd}}
h1{{border-bottom:3px solid #2a6ebb;padding-bottom:8px}}
h2{{margin-top:28px;color:#2a6ebb}}
table{{border-collapse:collapse;width:100%;margin:10px 0;font-size:13px}}
th,td{{border:1px solid #cfd8e3;padding:5px 8px;text-align:left;vertical-align:top}}
th{{background:#eef3f9}}
.item{{margin:2px 0}}
tr:nth-child(even) td{{background:#f7fafd}}
</style></head><body>{body}</body></html>"""


def write_reports(project, board, drc: dict, **kwargs) -> dict:
    md = build_markdown(project, board, drc, **kwargs)
    util.write_text(project.path("reports", "last.md"), md)
    util.write_text(project.path("reports", "last.html"),
                    build_html(md, f"PCB 检查报告：{project.name}"))
    return {"markdown": project.path("reports", "last.md"),
            "html": project.path("reports", "last.html"), "chars": len(md)}
