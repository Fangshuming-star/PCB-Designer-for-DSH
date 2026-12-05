"""设计规划（P1）：功能分块校验、块间接口闭合、spec 模板、规划报告。

分块的意义不是「列表好看」，而是把后续所有工作（选型、原理图、布局、评审）
都绑定到同一个块结构上。所以这里的判据都是**结构可机检**的：
每块必须有 purpose / inputs / outputs / key_parts、接口两端都存在、
每个器件只能属于一个块、电源域必须覆盖所有块。
"""
from __future__ import annotations

import json
from typing import Any

BLOCK_FIELDS = ["purpose", "inputs", "outputs", "key_parts"]


def spec_template(name: str = "新工程") -> dict:
    return {
        "name": name,
        "goal": "用一句话说清这块板要干什么（场景 + 关键指标）",
        "functions": [
            {"id": "power", "purpose": "电源转换与保护", "inputs": ["VBUS 5V"],
             "outputs": ["3V3 500mA"], "key_parts": ["DC-DC/LDO"], "power": "VBUS"},
            {"id": "mcu", "purpose": "主控与最小系统", "inputs": ["3V3"],
             "outputs": ["UART/I2C/SPI"], "key_parts": ["MCU"], "power": "3V3"},
            {"id": "io", "purpose": "对外接口与防护", "inputs": ["UART"],
             "outputs": ["排针/连接器"], "key_parts": ["连接器", "ESD"], "power": "3V3"},
        ],
        "interfaces": [
            {"from": "power", "from_net": "3V3", "to": "mcu", "to_net": "3V3",
             "signal_class": "power"},
            {"from": "mcu", "from_net": "UART_TX", "to": "io", "to_net": "UART_TX",
             "signal_class": "digital"},
        ],
        "electrical": {"input": "5V/1A", "outputs": ["3V3/0.5A"], "currents": {"3V3": 0.5}},
        "mechanical": {"size_mm": [40, 28], "mounting": "4×M3", "connectors": ["USB-C"]},
        "environment": {"temp": "0~50℃", "humidity": "20~80%RH"},
        "cost": {"qty": 5, "budget_cny": 200},
        "acceptance": ["DRC 0 error", "BOM 可在立创商城配齐", "Gerber 可过嘉立创 CAM"],
        "rules": [
            {"id": "R-1", "rule": "常规线宽/间距 ≥0.15 mm", "source": "手册 第 15 章"},
            {"id": "R-2", "rule": "板边到铜 ≥0.3 mm", "source": "手册 第 45 章"},
        ],
        "targets": {"layers": 2, "thickness_mm": 1.6, "impedance": []},
    }


def check_blocks(spec: dict) -> dict:
    checks: list[dict] = []
    blocks = spec.get("functions") or []
    if not isinstance(blocks, list) or not blocks:
        checks.append({"id": "blocks_present", "ok": False,
                       "msg": "spec.functions 为空或不是列表", "evidence": "spec.yaml#functions"})
        return {"ok": False, "checks": checks}
    checks.append({"id": "blocks_present", "ok": True, "msg": f"{len(blocks)} 个功能块",
                   "evidence": "spec.yaml#functions"})
    bad = []
    ids = []
    for b in blocks:
        if not isinstance(b, dict):
            bad.append("非字典条目")
            continue
        bid = b.get("id") or b.get("name") or ""
        ids.append(bid)
        miss = [k for k in BLOCK_FIELDS if not b.get(k)]
        if miss:
            bad.append(f"{bid or '?'} 缺 {miss}")
    checks.append({"id": "block_fields", "ok": not bad,
                   "msg": "每块字段齐全" if not bad else "；".join(bad[:4]),
                   "evidence": "spec.yaml#functions"})
    dup = {i for i in ids if ids.count(i) > 1}
    checks.append({"id": "block_ids_unique", "ok": not dup,
                   "msg": "块 id 唯一" if not dup else f"重复：{sorted(dup)}",
                   "evidence": "spec.yaml#functions"})
    # 接口闭合：两端都要是已存在的块
    ifaces = spec.get("interfaces") or []
    open_ends = [i for i in ifaces if i.get("from") not in ids or i.get("to") not in ids]
    checks.append({"id": "interface_closed", "ok": not open_ends,
                   "msg": f"{len(ifaces)} 条接口" + ("" if not open_ends else f"，{len(open_ends)} 条端点不存在"),
                   "evidence": "spec.yaml#interfaces"})
    # 电源：每块必须声明供电来源
    no_power = [b.get("id") or "?" for b in blocks if isinstance(b, dict) and not b.get("power")]
    checks.append({"id": "power_domain", "ok": not no_power,
                   "msg": "每块声明供电" if not no_power else f"缺供电：{no_power}",
                   "evidence": "spec.yaml#functions"})
    # 器件归属唯一
    part_owner: dict[str, int] = {}
    for b in blocks:
        for p in (b.get("key_parts") if isinstance(b, dict) else []) or []:
            part_owner[p] = part_owner.get(p, 0) + 1
    shared = [p for p, n in part_owner.items() if n > 1]
    checks.append({"id": "parts_unique", "ok": not shared,
                   "msg": "器件归属唯一" if not shared else f"跨块重复：{shared}",
                   "evidence": "spec.yaml#functions"})
    return {"ok": all(c["ok"] for c in checks), "checks": checks}


def plan_markdown(spec: dict) -> str:
    """把分块写成人类可读的规划页（P1 产出物）。"""
    lines = [f"# 功能分块规划：{spec.get('name', '未命名')}", ""]
    lines.append(f"**目标**：{spec.get('goal', '')}")
    lines.append("")
    lines.append("| 块 | 作用 | 输入 | 输出 | 关键器件 | 供电 |")
    lines.append("|---|---|---|---|---|---|")
    for b in spec.get("functions") or []:
        lines.append("| {id} | {purpose} | {inputs} | {outputs} | {key_parts} | {power} |".format(
            id=b.get("id", ""), purpose=b.get("purpose", ""),
            inputs="、".join(b.get("inputs") or []), outputs="、".join(b.get("outputs") or []),
            key_parts="、".join(b.get("key_parts") or []), power=b.get("power", "")))
    lines += ["", "## 块间接口", "", "| From | Net | To | Net | 类型 |", "|---|---|---|---|---|"]
    for i in spec.get("interfaces") or []:
        lines.append(f"| {i.get('from')} | {i.get('from_net')} | {i.get('to')} | "
                     f"{i.get('to_net')} | {i.get('signal_class', '')} |")
    lines += ["", "## 机械与电气约束", "",
              f"- 尺寸：{spec.get('mechanical', {}).get('size_mm')} mm",
              f"- 输入：{spec.get('electrical', {}).get('input')}",
              f"- 输出：{spec.get('electrical', {}).get('outputs')}",
              f"- 叠层目标：{spec.get('targets', {})}"]
    return "\n".join(lines) + "\n"
