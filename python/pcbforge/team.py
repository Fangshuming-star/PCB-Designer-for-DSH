"""PCB 团队编排：把“一个 AI 全干”改成“规划 + 独立检查”的多子智能体流程。

这里只做**确定性准备与验收**，不伪造子智能体结论：
* `plan` 读工程/门控/布局审计，给出缺什么、该派哪些角色、每个角色的检查清单；
* `reviewers` 只准备 `reviews/<role>.json` 模板和任务包，真正填写由独立子智能体完成；
* `merge` 用既有 `review.merge` 校验：三份评审必须不同评审人、每项有证据、DRC 0 error；
* `status` 只读最近一次团队结果。

原则对齐原始资料：
- 资源包 README 第 66 条：自动布线只能当草稿，必须独立检查；
- circuit-design / schematic-plan 技能：BOM / 原理图计划必须由 reviewer subagent 返回 APPROVED；
- pcb-forge 十条铁律：先规划后画图、fail-closed、没有证据等于没做。
"""
from __future__ import annotations

from typing import Any

from . import audit, design_audit, footprints, review, util
from .project import Project

SCHEMA = "pcbforge/team/1"

ROLES = {
    "pcb": {
        "title": "PCB 评审",
        "prompt": "prompts/reviewer-pcb.md",
        "min_items": review.REQUIRED["pcb"],
    },
    "manufacturing": {
        "title": "可制造性评审",
        "prompt": "prompts/reviewer-manufacturing.md",
        "min_items": review.REQUIRED["manufacturing"],
    },
    "project": {
        "title": "项目总体评审",
        "prompt": "prompts/reviewer-project.md",
        "min_items": review.REQUIRED["project"],
    },
}

CRITICS = {
    "requirements": {
        "title": "需求/规格审查",
        "prompt": "prompts/planner.md",
        "focus": "spec.yaml、parts.csv、datasheets/manifest.json、reports/plan.md；检查硬约束、接口闭合、核心板/集成 MCU 选择是否自洽",
    },
    "layout": {
        "title": "布局可布线性审查",
        "prompt": "prompts/placement-engineer.md",
        "focus": "board.json、checks/place.json；检查大器件屏障、接口贴边、网络包络里的无关器件、keepout、板内/重叠",
    },
    "routing": {
        "title": "布线与 DRC 审查",
        "prompt": "prompts/router.md",
        "focus": "checks/route.json、route-progress.json、drc.json；检查失败网络是否留铜、进度是否真实、DRC error 分类、GND 铺铜",
    },
    # 独立手册代理：不参与选型，只核对 datasheet / 封装 / 引脚 / 推荐布局。
    # 对应原始 resource 的 BOM Reviewer / Schematic Plan Reviewer 职责拆分。
    "datasheet": {
        "title": "器件手册与封装核对",
        "prompt": "prompts/datasheet-analyst.md",
        "focus": "datasheets/manifest.json、parts.csv、footprints/；逐颗核对 mpn、封装、引脚数/脚序、极限参数、推荐布局；缺手册/封装不符必须 error",
    },
}


def _gates(p: Project) -> dict[str, dict]:
    out = {}
    for phase in ("P0", "P1", "P2", "P3", "P4", "P5", "P6", "P7", "P8", "P9"):
        try:
            out[phase] = p.gate(phase).as_dict()
        except Exception as e:  # noqa: BLE001
            out[phase] = {"phase": phase, "status": "blocked", "ok": False, "msg": str(e)}
    return out


def _board(p: Project):
    lib = footprints.builtin()
    lib.load_dir(p.path("footprints"))
    return p.read_board(lib)


def _findings(p: Project, integrated: bool) -> list[dict]:
    b = _board(p)
    finds: list[dict] = []
    if b is None:
        finds.append({"id": "board_missing", "severity": "error",
                      "msg": "缺 board.json，先跑 pcb_board"})
        return finds
    a = audit.layout_audit(b)
    for x in (a.get("barriers") or []):
        finds.append({"id": "barrier", "severity": "error", "ref": x.get("ref"),
                      "msg": x.get("reason"), "evidence": "checks/place.json"})
    for x in (a.get("outside") or [])[:12]:
        finds.append({"id": "outside", "severity": "error", "ref": x.get("ref"),
                      "msg": x.get("reason"), "evidence": "board.json"})
    for x in (a.get("unplaced") or [])[:12]:
        finds.append({"id": "unplaced", "severity": "error", "ref": x.get("ref"),
                      "msg": x.get("reason"), "evidence": "board.json"})
    for x in (a.get("overlaps") or [])[:12]:
        finds.append({"id": "overlap", "severity": "error",
                      "ref": f"{x.get('a')}/{x.get('b')}", "msg": "courtyard 重叠",
                      "evidence": "checks/place.json"})
    for x in (a.get("inductor_missing_keepout") or []):
        finds.append({"id": "inductor_keepout", "severity": "error", "ref": x.get("ref"),
                      "msg": "电感缺 keepout", "evidence": "checks/place.json"})
    rt = a.get("routing") or {}
    if rt.get("total", 0) > 0:
        finds.append({"id": "routing_crossings", "severity": "warn",
                      "msg": f"网络包络内无关器件 {rt['total']} 颗",
                      "evidence": "checks/place.json"})
    # 需求冲突：spec 仍是核心板座，但用户明确要集成 MCU
    refs = {f.ref for f in b.footprints}
    if integrated and "J2" in refs:
        finds.append({"id": "requirement_conflict", "severity": "error", "ref": "J2",
                      "msg": "用户要集成 STC32G（LQFP48），但板上仍是 J2 2×20 核心板座；"
                             "51.4 mm 排母在 40×60 + 四角 M2 孔下必然切板",
                      "evidence": "board.json / spec.yaml"})
    # DRC
    drc = p.read_json("checks/drc.json", None) or {}
    errs = (drc.get("counts") or {}).get("error", 0)
    if errs:
        rules: dict[str, int] = {}
        for f in drc.get("findings") or []:
            if f.get("severity") == "error":
                rules[str(f.get("rule"))] = rules.get(str(f.get("rule")), 0) + 1
        finds.append({"id": "drc_errors", "severity": "error",
                      "msg": f"DRC {errs} 个 error：" + ", ".join(f"{k}×{v}" for k, v in
                                                              sorted(rules.items(), key=lambda kv: -kv[1])[:6]),
                      "evidence": "checks/drc.json"})
    route = p.read_json("checks/route.json", None) or {}
    if route and not route.get("ok"):
        finds.append({"id": "route_incomplete", "severity": "error",
                      "msg": f"布通 {route.get('nets_routed', 0)}/{route.get('nets_total', '?')}，"
                             f"失败 {len(route.get('nets_failed') or [])} 个网络",
                      "evidence": "checks/route.json"})
    datasheets = p.read_json("datasheets/manifest.json", None) or {}
    if not datasheets:
        finds.append({"id": "datasheet_missing", "severity": "error",
                      "msg": "datasheets/manifest.json 为空：关键器件没有手册证据",
                      "evidence": "datasheets/manifest.json"})
    # 工程习惯/可制造性/可调试：无源同向、接口集中、调试点、圆角、功率回路、过孔载流…
    try:
        eng = design_audit.design_audit(b)
        for c in eng.get("checks") or []:
            if c.get("ok"):
                continue
            finds.append({"id": "engineering_" + str(c.get("id")),
                          "severity": c.get("severity") or "warn",
                          "ref": "-", "msg": c.get("msg") or "",
                          "evidence": c.get("evidence") or "checks/design.json"})
    except Exception as e:  # noqa: BLE001
        finds.append({"id": "engineering_audit_error", "severity": "warn",
                      "msg": f"工程规范审计异常：{e}", "evidence": ""})
    return finds


def _ensure_templates(p: Project) -> dict[str, str]:
    created = {}
    for role in ROLES:
        path = p.path("reviews", f"{role}.json")
        if not p.read_json(f"reviews/{role}.json", None):
            review.init_review(p, role, reviewer="")
            created[role] = "created"
        else:
            created[role] = "existing"
    return created


def plan(project_dir: str | None, *, integrated: bool = False) -> dict:
    p = Project(project_dir)
    finds = _findings(p, integrated)
    errors = [x for x in finds if x.get("severity") == "error"]
    gates = _gates(p)
    templates = _ensure_templates(p)
    tasks = []
    for role, meta in ROLES.items():
        tasks.append({
            "kind": "reviewer",
            "name": f"review-{role}",
            "role": role,
            "title": meta["title"],
            "prompt_file": f"skills/pcb-forge/{meta['prompt']}",
            "min_items": meta["min_items"],
            "output": f"reviews/{role}.json",
            "instruction": ("独立评审，只读工程；逐项填 reviews/<role>.json，"
                            "每项必须有文件+位置+判据证据；不通过就写 fail，禁止伪造 pass。"),
        })
    for role, meta in CRITICS.items():
        tasks.append({
            "kind": "critic",
            "name": f"critic-{role}",
            "role": role,
            "title": meta["title"],
            "prompt_file": f"skills/pcb-forge/{meta['prompt']}",
            "focus": meta["focus"],
            "output": f"reviews/team-plan-{role}.json",
            "instruction": ("只做规划审查，不改 board/parts；输出 findings（id/severity/ref/msg/evidence）"
                            "与建议；无证据的结论不要写。"),
        })
    ok = not errors
    board = _board(p)
    refs = {f.ref for f in (board.footprints if board else [])}
    result = {
        "ok": ok,
        "schema": SCHEMA,
        "project": p.name,
        "root": p.root,
        "phase": p.phase,
        "integrated": bool(integrated),
        "gates": gates,
        "findings": finds,
        "errors": errors,
        "needs": ("集成 STC32G LQFP48、删 J2" if integrated and "J2" in refs
                  else "按 findings 逐条修"),
        "templates": templates,
        "tasks": tasks,
        "next": [
            "先处理 severity=error 的 findings；不要直接进入 P7/P8。",
            "把 tasks 里的 reviewer 任务分别派给独立子智能体；每个子智能体只读工程、只写自己的 reviews/<role>.json。",
            "子智能体返回后调 pcb_team action=merge；三份评审必须不同 reviewer 且每项有证据。",
        ],
    }
    util.write_json(p.path("checks", "team-plan.json"), result)
    p.journal("team_plan", {"ok": ok, "errors": len(errors),
                            "tasks": len(tasks), "integrated": integrated})
    return result


def status(project_dir: str | None) -> dict:
    p = Project(project_dir)
    return {
        "ok": True,
        "schema": SCHEMA,
        "project": p.name,
        "phase": p.phase,
        "plan": p.read_json("checks/team-plan.json", None),
        "merged": p.read_json("reviews/merged.json", None),
        "reviews": {role: bool(p.read_json(f"reviews/{role}.json", None)) for role in ROLES},
    }


def merge(project_dir: str | None) -> dict:
    p = Project(project_dir)
    merged = review.merge(p)
    team = {
        "ok": bool(merged.get("ok")),
        "schema": SCHEMA,
        "project": p.name,
        "merged": merged,
        "reviewers": {role: (p.read_json(f"reviews/{role}.json", None) or {}).get("reviewer")
                      for role in ROLES},
    }
    util.write_json(p.path("reviews", "team.json"), team)
    p.journal("team_merge", {"ok": team["ok"]})
    return team
