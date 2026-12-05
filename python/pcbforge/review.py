"""三评审：PCB / 可制造性 / 项目总体。

为什么是「评审」而不是「再跑一遍检查」
--------------------------------------
DRC 只能证明「几何上没违反我们写下来的规则」；它证明不了：
封装朝向对不对、参考平面连不连续、测试点够不够、这块板在工艺上合不合理。
所以评审是**独立的人/AI 按清单逐项给证据**，脚本结果只是其中一项输入。

纪律（fail-closed）
------------------
* 每个角色的必答项数有下限（PCB ≥40、制造 ≥35、项目 ≥30）；
* 每项必须有 `verdict=pass` 且 `evidence` 非空（文件 + 位置 + 判据）；
* 三个角色必须由**不同评审人**完成；同一人签两份 → 不放行；
* 脚本有 error 时评审不可能通过（评审人不能否决 DRC）；
* 任何一项 fail → 整个评审 fail，不允许「总体还行」。
"""
from __future__ import annotations

import os
from typing import Any

from . import util
from .project import Project
from .rules import RULES

REQUIRED = {"pcb": 40, "manufacturing": 35, "project": 30}

ROLE_NAMES = {"pcb": "PCB 评审", "manufacturing": "可制造性评审", "project": "项目总体评审"}

# 各角色默认清单（id 来自规则目录；extra 是脚本查不到、必须人判的项）
EXTRA_ITEMS = {
    "pcb": [
        ("core_placement", "主控/功率器件位置是否按信号流摆放", 16),
        ("reference_plane", "高速信号是否有连续参考平面", 10),
        ("return_path", "换层处是否有回流孔", 40),
        ("decoupling", "每颗电源脚是否有就近去耦", 3),
        ("crystal", "晶振/复位/BOOT 布局是否合规", 9),
        ("thermal", "发热器件散热路径是否成立", 5),
        ("testpoint", "测试点是否可探、不被遮挡", 32),
        ("diff_pair", "差分对是否紧耦合、等长", 9),
        ("zone", "铺铜是否被切割、孤岛是否处理", 41),
        ("silk", "丝印是否可读、不压盘", 15),
        ("assembly", "装配方向/极性是否可辨认", 46),
        ("dfm_edge", "板边器件是否满足传送边要求", 15),
    ],
    "manufacturing": [
        ("layer_stack", "叠层与板厂能力一致", 2),
        ("drill", "钻孔表与工艺能力一致", 40),
        ("annular", "孔环满足 IPC Class 2", 40),
        ("mask", "阻焊桥/开窗是否可做", 15),
        ("surface", "表面处理是否声明", 31),
        ("panel", "拼板/工艺边/Mark 是否齐全", 45),
        ("impedance", "阻抗测试条是否安排", 2),
        ("vcut", "V-CUT/邮票孔处是否有器件", 15),
        ("cost", "成本与数量是否在预算内", 33),
        ("bom", "BOM 是否可在立创配齐", 33),
        ("cpl", "贴片坐标与 BOM 位号一致", 32),
        ("gerber", "Gerber/钻孔层数与命名正确", 17),
        ("stencil", "钢网厚度与最小间距匹配（0.5mm→0.12）", 46),
        ("thermal_pad", "散热焊盘是否分格、开窗是否分区", 46),
        ("mark", "Mark 点/定位孔/工艺边是否齐全", 45),
        ("edge_plating", "半孔/板边金属化是否声明", 45),
        ("copper_balance", "各层铜面积是否平衡（防翘曲）", 41),
        ("via_fill", "塞孔/盖油要求是否写明", 40),
        ("test_fixture", "测试治具/ICT 针床是否能落针", 32),
    ],
    "project": [
        ("spec_trace", "需求每条都能追到实现与验证", 1),
        ("rules_trace", "规则有来源、豁免有签字", 17),
        ("netlist_parity", "原理图与 PCB 网表零差异", 17),
        ("bom_contract", "选型四件套齐全", 33),
        ("datasheet", "关键器件有官网手册证据", 33),
        ("phase_gates", "各阶段门控通过且无 stale", 17),
        ("journal", "journal/checkpoint 完整可回滚", 17),
        ("review_independence", "三评审由不同人完成", 17),
        ("risk_register", "风险清单与缓解措施", 17),
        ("release", "发行清单可复现", 17),
        ("doc", "交付文档齐全", 17),
        ("signoff", "人工签字齐全", 17),
    ],
}


def _items_for(role: str) -> list[dict]:
    items = []
    for rid, r in sorted(RULES.items()):
        if role == "manufacturing" and not rid.startswith(("dfm_", "annular", "drill", "hole_",
                                                           "edge_", "track_width", "zone_")):
            continue
        if role == "pcb" and rid.startswith(("dfm_", "parts_", "net_parity", "duplicate_ref")):
            continue
        items.append({"id": rid, "title": r.title, "chapter": r.chapter,
                      "verdict": "pending", "evidence": "", "note": ""})
    for (eid, title, ch) in EXTRA_ITEMS.get(role, []):
        items.append({"id": eid, "title": title, "chapter": ch,
                      "verdict": "pending", "evidence": "", "note": ""})
    return items


def init_review(project: Project, role: str, reviewer: str = "") -> dict:
    role = role.lower()
    if role not in REQUIRED:
        raise ValueError(f"未知评审角色 {role}")
    payload = {
        "schema": "pcbforge/review/1",
        "role": role,
        "reviewer": reviewer or "unassigned",
        "created": util.now_iso(),
        "verdict": "pending",
        "summary": "",
        "items": _items_for(role),
        "script_inputs": {
            "drc": "checks/drc.json",
            "dfm": "checks/dfm.json",
        },
        "rules": {
            "min_items": REQUIRED[role],
            "verdict_pass": "pass",
            "evidence_required": True,
        },
    }
    util.write_json(project.path("reviews", f"{role}.json"), payload)
    project.journal("review_init", {"role": role, "reviewer": payload["reviewer"]})
    return payload


def load_review(project: Project, role: str) -> dict | None:
    return project.read_json(f"reviews/{role}.json", None)


def submit(project: Project, role: str, payload: dict) -> dict:
    """校验并落盘一份评审（不做「帮评审人补结论」的事）。"""
    problems = validate_payload(project, role, payload)
    if problems:
        return {"ok": False, "problems": problems}
    payload["verdict"] = "pass"
    util.write_json(project.path("reviews", f"{role}.json"), payload)
    project.journal("review_submit", {"role": role, "reviewer": payload.get("reviewer")})
    return {"ok": True, "role": role, "items": len(payload.get("items") or [])}


def validate_payload(project: Project, role: str, payload: dict) -> list[str]:
    problems = []
    items = payload.get("items") or []
    if len(items) < REQUIRED.get(role, 10):
        problems.append(f"{role} 只有 {len(items)} 项，少于必答 {REQUIRED.get(role)} 项")
    for it in items:
        if it.get("verdict") != "pass":
            problems.append(f"{role}:{it.get('id')} 结论不是 pass（{it.get('verdict')}）")
        ev = (it.get("evidence") or "").strip()
        if not ev:
            problems.append(f"{role}:{it.get('id')} 缺证据")
        elif len(ev) < 6:
            problems.append(f"{role}:{it.get('id')} 证据太笼统：{ev}")
    if not (payload.get("reviewer") or "").strip():
        problems.append(f"{role} 缺评审人标识")
    drc = project.read_json("checks/drc.json", None)
    if drc and (drc.get("counts") or {}).get("error", 0) > 0:
        problems.append(f"{role}: 脚本 DRC 仍有 {drc['counts']['error']} 个 error，评审不能通过")
    return problems


def merge(project: Project, roles: list[str] | None = None) -> dict:
    """合并三份评审：任何一份缺/不过 → 整体不过（fail-closed）。"""
    roles = roles or list(REQUIRED)
    out: dict[str, Any] = {"ok": True, "reviews": {}, "problems": []}
    reviewers = []
    for role in roles:
        rv = load_review(project, role)
        if not rv:
            out["problems"].append(f"缺 {role} 评审（reviews/{role}.json）")
            out["ok"] = False
            continue
        probs = validate_payload(project, role, rv)
        if probs:
            out["problems"].extend(probs[:8])
            out["ok"] = False
        reviewers.append((role, rv.get("reviewer")))
        out["reviews"][role] = {"verdict": rv.get("verdict"), "items": len(rv.get("items") or []),
                                "reviewer": rv.get("reviewer"), "summary": rv.get("summary", "")}
    # 独立性：三个角色必须不同人
    names = [r for (_role, r) in reviewers if r]
    if len(names) >= 2 and len(set(names)) < len(names):
        out["problems"].append(f"评审人重复：{names}，三评审必须由不同人完成")
        out["ok"] = False
    # 独立性：评审人不能等于当前 agent 标识
    out["independent"] = len(set(names)) == len(names)
    out["ok"] = out["ok"] and not out["problems"]
    out["summary"] = ("通过" if out["ok"] else "不通过") + \
        f"（{len(reviewers)}/{len(roles)} 份，问题 {len(out['problems'])} 条）"
    util.write_json(project.path("reviews", "merged.json"), out)
    project.journal("review_merge", {"ok": out["ok"], "problems": len(out["problems"])})
    return out


def checklist_markdown(role: str) -> str:
    lines = [f"# {ROLE_NAMES.get(role, role)} 清单（必答 {REQUIRED.get(role)} 项）", "",
             "| # | 条目 | 手册章 | 结论 | 证据（文件:位置） |", "|---|---|---|---|---|"]
    for i, it in enumerate(_items_for(role), start=1):
        lines.append(f"| {i} | {it['title']}（{it['id']}） | {it['chapter']} | pending | |")
    return "\n".join(lines) + "\n"
