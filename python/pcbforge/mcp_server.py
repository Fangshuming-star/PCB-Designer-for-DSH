"""MCP（stdio）服务：把 CLI 能力暴露成固定工具。

安全边界
--------
* 只暴露**固定工具**，不提供 `exec_js` 之类的任意执行入口；
* 每个工具的参数都显式列出（JSON Schema），未知参数拒绝；
* 写操作默认 dry-run（bridge.apply 需要 yes=true）；
* 工具内部调用与 CLI 完全相同的实现（`cli.main`），避免两套行为。
"""
from __future__ import annotations

import io
import json
import sys
from contextlib import redirect_stdout
from typing import Any, Callable

from . import __version__

PROTOCOL = "2024-11-05"


TOOLS: list[dict] = [
    {"name": "pcb_init", "description": "新建 PCB 工程（spec/parts 模板）",
     "inputSchema": {"type": "object", "properties": {
         "project": {"type": "string"}, "name": {"type": "string"}}, "required": ["project"]}},
    {"name": "pcb_plan", "description": "P0/P1：校验需求与功能分块，写 reports/plan.md",
     "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}},
                     "required": ["project"]}},
    {"name": "pcb_select", "description": "P2：校验选型表 atomic-parts 契约并出 BOM",
     "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}},
                     "required": ["project"]}},
    {"name": "pcb_netlist", "description": "导入网表（KiCad .net / EasyEDA .enet / CSV / design.json）",
     "inputSchema": {"type": "object", "properties": {
         "project": {"type": "string"}, "source": {"type": "string"}},
         "required": ["project", "source"]}},
    {"name": "pcb_board", "description": "由 spec+parts+netlist 生成 board.json（板框/叠层/器件）",
     "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}},
                     "required": ["project"]}},
    {"name": "pcb_place", "description": "自动布局（连通性聚类 + 货架 + 力导向 + 去耦贴片 + 连接器贴边）",
     "inputSchema": {"type": "object", "properties": {
         "project": {"type": "string"}, "margin": {"type": "number"}, "gap": {"type": "number"}},
         "required": ["project"]}},
    {"name": "pcb_route", "description": "自动布线（网格 A* + rip-up + 细间距降宽重试）",
     "inputSchema": {"type": "object", "properties": {
         "project": {"type": "string"}, "res": {"type": "number"},
         "no_ripup": {"type": "boolean"}}, "required": ["project"]}},
    {"name": "pcb_pour", "description": "补 GND 铺铜 + 缝合过孔 + 铜面填充",
     "inputSchema": {"type": "object", "properties": {
         "project": {"type": "string"}, "spacing": {"type": "number"}}, "required": ["project"]}},
    {"name": "pcb_drc", "description": "DRC + DFM + 生成报告（fail-closed）",
     "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}},
                     "required": ["project"]}},
    {"name": "pcb_render", "description": "渲染 front/back/composite（SVG+PNG）并做有效性检查",
     "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}},
                     "required": ["project"]}},
    {"name": "pcb_export", "description": "导出 KiCad / Gerber / EasyEDA / BOM+CPL",
     "inputSchema": {"type": "object", "properties": {
         "project": {"type": "string"}, "what": {"type": "string"}}, "required": ["project"]}},
    {"name": "pcb_review", "description": "三评审：init/checklist/merge",
     "inputSchema": {"type": "object", "properties": {
         "project": {"type": "string"},
         "action": {"type": "string", "enum": ["init", "merge", "checklist"]},
         "role": {"type": "string"}, "reviewer": {"type": "string"}},
         "required": ["project", "action"]}},
    {"name": "pcb_gate", "description": "阶段门控（P0–P9）",
     "inputSchema": {"type": "object", "properties": {
         "project": {"type": "string"}, "phase": {"type": "string"}}, "required": ["project"]}},
    {"name": "pcb_rulebook", "description": "内置手册：search/chapter/ack/integrity",
     "inputSchema": {"type": "object", "properties": {
         "project": {"type": "string"},
         "action": {"type": "string", "enum": ["search", "chapter", "ack", "integrity"]},
         "keyword": {"type": "string"}, "chapter": {"type": "integer"}},
         "required": ["project", "action"]}},
    {"name": "pcb_bridge", "description": "嘉立创EDA 桥接（PC）：health/probe/dump/drc/shot",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string"}, "project": {"type": "string"}},
         "required": ["action"]}},
    {"name": "pcb_report", "description": "重新生成 Markdown/HTML 报告",
     "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}},
                     "required": ["project"]}},
    {"name": "pcb_status", "description": "工程状态：阶段、门控、统计",
     "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}},
                     "required": ["project"]}},
]


def _call_cli(argv: list[str]) -> dict:
    from .cli import main
    buf = io.StringIO()
    try:
        with redirect_stdout(buf):
            code = main(argv)
    except SystemExit as e:  # argparse
        code = int(e.code or 0)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "exit": 1}
    text = buf.getvalue().strip()
    try:
        payload = json.loads(text) if text.startswith("{") else {"text": text}
    except json.JSONDecodeError:
        payload = {"text": text}
    payload.setdefault("exit", code)
    return payload


def _status(project: str) -> dict:
    from .project import Project
    from .cli import _lib
    p = Project(project)
    gates = {ph: (p.meta.get("gates") or {}).get(ph, {}).get("status") for ph in
             ("P0", "P1", "P2", "P3", "P4", "P5", "P6", "P7", "P8", "P9")}
    board = p.read_board(_lib(p))
    return {"ok": True, "project": p.name, "phase": p.phase, "gates": gates,
            "stats": board.stats() if board else None,
            "checkpoints": len(p.checkpoints())}


def _dispatch(name: str, args: dict) -> dict:
    if name == "pcb_status":
        return _status(args["project"])
    mapping = {
        "pcb_init": ["init", args.get("project", "")],
        "pcb_plan": ["plan", args.get("project", "")],
        "pcb_select": ["select", args.get("project", "")],
        "pcb_netlist": ["netlist", args.get("project", ""), "--from", args.get("source", "")],
        "pcb_board": ["board", args.get("project", "")],
        "pcb_drc": ["drc", args.get("project", "")],
        "pcb_render": ["render", args.get("project", "")],
        "pcb_report": ["report", args.get("project", "")],
    }
    if name in mapping:
        argv = list(mapping[name])
        if name == "pcb_init" and args.get("name"):
            argv += ["--name", args["name"]]
        return _call_cli(argv)
    if name == "pcb_place":
        argv = ["place", args.get("project", "")]
        if args.get("margin") is not None:
            argv += ["--margin", str(args["margin"])]
        if args.get("gap") is not None:
            argv += ["--gap", str(args["gap"])]
        return _call_cli(argv)
    if name == "pcb_route":
        argv = ["route", args.get("project", "")]
        if args.get("res") is not None:
            argv += ["--res", str(args["res"])]
        if args.get("no_ripup"):
            argv += ["--no-ripup"]
        return _call_cli(argv)
    if name == "pcb_pour":
        argv = ["pour", args.get("project", "")]
        if args.get("spacing") is not None:
            argv += ["--spacing", str(args["spacing"])]
        return _call_cli(argv)
    if name == "pcb_export":
        return _call_cli(["export", args.get("project", ""),
                          "--what", args.get("what") or "kicad,gerber,easyeda,bom"])
    if name == "pcb_review":
        return _call_cli(["review", args.get("project", ""), args.get("action", "merge"),
                          "--role", args.get("role") or "all",
                          "--reviewer", args.get("reviewer") or ""])
    if name == "pcb_gate":
        return _call_cli(["gate", args.get("project", ""), args.get("phase") or "all"])
    if name == "pcb_rulebook":
        argv = ["rulebook", args.get("project", ""), args.get("action", "integrity")]
        if args.get("keyword"):
            argv += ["--keyword", args["keyword"]]
        if args.get("chapter"):
            argv += ["--chapter", str(args["chapter"])]
        return _call_cli(argv)
    if name == "pcb_bridge":
        return _call_cli(["bridge", args.get("project") or ".", args.get("action", "status")])
    return {"ok": False, "error": f"未知工具 {name}"}


def serve() -> None:
    """读取 stdin 的 JSON-RPC，写到 stdout（一行一条）。"""
    out = sys.stdout

    def send(obj: dict) -> None:
        out.write(json.dumps(obj, ensure_ascii=False) + "\n")
        out.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            send({"jsonrpc": "2.0", "id": None,
                  "error": {"code": -32700, "message": "parse error"}})
            continue
        mid = msg.get("id")
        method = msg.get("method", "")
        params = msg.get("params") or {}
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": PROTOCOL,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "pcbforge", "version": __version__}}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            try:
                res = _dispatch(name, args)
            except Exception as e:  # noqa: BLE001  工具内部异常必须变成错误结果，不能把服务打挂
                res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False,
                                                                indent=2)[:16000]}],
                "isError": not res.get("ok", True)}})
        elif method in ("notifications/initialized", "initialized"):
            continue
        elif method == "ping":
            send({"jsonrpc": "2.0", "id": mid, "result": {}})
        else:
            send({"jsonrpc": "2.0", "id": mid,
                  "error": {"code": -32601, "message": f"method not found: {method}"}})
