"""导出嘉立创EDA专业版原生 PCB 文档（V3 日志格式，`.epcb`）。

**状态：beta（格式按官方 V3 规范生成 + 自带回读校验，但未在桌面版 EDA 内实测）**。
官方格式文档：`资料/02-…/easyeda-api-skill/format/pcb/*.md`
（lceda-pro-file-format-v3_2025.10.21）。关键约定：

* 每行一条记录：``{"type":...,"id":...,"ticket":n}||{...inner...}|``；
* 文档头 ``{"type":"DOCHEAD"}||{"docType":"PCB","uuid":...}|``；
* **坐标单位 0.01 inch**（1 mm = 3.937007874 单位），角度逆时针为正；
* 层号：F.Cu=0、B.Cu=2、B.SilkS=4、F.SilkS=3、F.Mask=5、B.Mask=6、OUTLINE=11；
* 走线 ``LINE`` / 过孔 ``VIA`` / 焊盘 ``PAD`` / 铜皮 ``POUR`` / 文字 ``STRING``；
* 元件实例 ``COMPONENT`` 通过 ATTR ``Footprint`` 指向封装文档 uuid。

为保证「至少铜是完整的」，本导出把**封装文档（docType=FOOTPRINT）与 PCB 文档写在同一个
日志里**；若 EDA 不认这种自包含写法，铜皮/走线/过孔仍然能被解释，元件需要重新关联库。
"""
from __future__ import annotations

import json
import os
import uuid
from typing import Any

from .model import Board, Footprint, Pad, PlacedPad, Track, Via, Zone
from . import geom

MM2U = 1.0 / 0.0254 / 10.0 * 10.0   # 1 mm = 39.3700787 units? 见下
# 单位换算：文档写「坐标以 0.01 inch 为单位」→ 1 mm = 1/25.4*100 = 3.937007874 单位
MM2U = 100.0 / 25.4

LAYER_ID = {"F.Cu": 0, "B.Cu": 2, "F.SilkS": 3, "B.SilkS": 4,
            "F.Mask": 5, "B.Mask": 6, "F.Paste": 7, "B.Paste": 8,
            "OUTLINE": 11, "MULTI": 12}


def _u(name: str) -> str:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"pcbforge:easyeda:{name}").hex[:24]


def _r(v: float) -> float:
    return round(v * MM2U, 4)


def _rec(typ: str, ident: str, payload: Any, ticket: int = 1) -> str:
    outer = {"type": typ, "id": ident, "ticket": ticket}
    return json.dumps(outer, ensure_ascii=False, separators=(",", ":")) + "||" + \
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "|"


def _head(typ: str, ident: str, ticket: int = 1) -> str:
    return json.dumps({"type": typ, "ticket": ticket}, ensure_ascii=False,
                      separators=(",", ":")) + "||" + json.dumps(ident, ensure_ascii=False,
                                                                 separators=(",", ":")) + "|"


def _dochead(doc_type: str, doc_uuid: str) -> str:
    return json.dumps({"type": "DOCHEAD"}, ensure_ascii=False, separators=(",", ":")) + "||" + \
        json.dumps({"docType": doc_type, "uuid": doc_uuid, "client": "pcbforge"},
                   ensure_ascii=False, separators=(",", ":")) + "|"


def _poly_path(ring: list[tuple[float, float]], close: bool = True) -> list:
    if not ring:
        return []
    pts: list = [_r(ring[0][0]), _r(ring[0][1]), "L"]
    for p in ring[1:]:
        pts += [_r(p[0]), _r(p[1])]
    if close:
        pts += [_r(ring[0][0]), _r(ring[0][1])]
    return pts


def _zone_path(rings: list[list[tuple[float, float]]]) -> list:
    """复杂多边形：第一个是外框（顺时针），其后是孔（逆时针）。"""
    out = []
    for i, ring in enumerate(rings):
        r = list(ring)
        area = geom.poly_area(r)
        want_ccw = i == 0
        if (area > 0) != want_ccw:
            r = list(reversed(r))
        out.append(_poly_path(r))
    return out


def write_easyeda(board: Board, path: str, name: str | None = None) -> str:
    name = name or board.name or "board"
    pcb_uuid = _u("pcb:" + name)
    lines = [_dochead("PCB", pcb_uuid),
             _rec("META", "", {"name": name, "board": "", "description": "pcb-forge export",
                               "parentId": "", "sort": 0.5, "source": "", "version": ""}),
             _rec("CANVAS", "", {"originX": 0, "originY": 0, "unit": "mm",
                                 "gridXSize": 10, "gridYSize": 10, "snapXSize": 1,
                                 "snapYSize": 1, "altSnapXSize": 0.1, "altSnapYSize": 0.1,
                                 "gridType": 1, "multiGridType": 0, "multiGridRatio": 5}),
             _rec("META_CREATE", "", {"creator": {"uuid": "pcbforge", "nickname": "pcb-forge",
                                                  "username": "pcb-forge"},
                                      "createTime": 0}),
             _rec("META_MODIFY", "", {"modifier": {"uuid": "pcbforge", "nickname": "pcb-forge",
                                                   "username": "pcb-forge"},
                                      "updateTime": 0})]
    # 层
    layer_rows = [("F.Cu", "Top Layer", "#FF0000"), ("B.Cu", "Bottom Layer", "#0000FF"),
                  ("F.SilkS", "Top Silkscreen Layer", "#FFCC00"),
                  ("B.SilkS", "Bottom Silkscreen Layer", "#66CC33"),
                  ("F.Mask", "Top Solder Mask Layer", "#800080"),
                  ("B.Mask", "Bottom Solder Mask Layer", "#AA00FF"),
                  ("OUTLINE", "Board Outline Layer", "#FF00FF")]
    for (nm, alias, color) in layer_rows:
        lines.append(_rec("LAYER", str(LAYER_ID[nm]),
                          {"layerType": nm if nm != "OUTLINE" else "OUTLINE",
                           "layerName": alias, "status": 3,
                           "activeColor": color, "activateTransparency": 0.5,
                           "inactiveColor": color, "inactiveTransparency": 0.3}))
    # 网络
    for net in board.net_names():
        lines.append(_rec("NET", net, {"netType": None, "specialColor": None,
                                       "hideRetLine": 0, "differentialName": None,
                                       "isPositiveNet": 0, "equalLengthGroupName": None}))
    # 封装文档（自包含）+ 元件实例
    for f in sorted(board.footprints, key=lambda f: f.ref):
        fp_uuid = _u("fp:" + f.fp + ":" + f.ref)
        lines.append(_dochead("FOOTPRINT", fp_uuid))
        lines.append(_rec("META", "", {"name": f.fp, "description": "pcb-forge footprint",
                                       "type": 4, "tags": "", "source": "", "version": "",
                                       "pcb": ""}))
        for pad in f.definition().pads:
            lines.append(_pad_record(pad, f, "e" + str(abs(hash(pad.num)) % 10 ** 6)))
    # 回到 PCB 文档
    lines.append(_dochead("PCB", pcb_uuid))
    for f in sorted(board.footprints, key=lambda f: f.ref):
        fp_uuid = _u("fp:" + f.fp + ":" + f.ref)
        cid = "e" + str(abs(hash(f.ref)) % 10 ** 6)
        lines.append(_rec("COMPONENT", cid, {
            "partitionId": None, "groupId": 0, "locked": 0, "zIndex": 1,
            "layerId": LAYER_ID["F.Cu"] if f.side == "top" else LAYER_ID["B.Cu"],
            "positionX": _r(f.x), "positionY": _r(f.y), "angle": round(f.angle, 3),
            "attrs": {"Footprint": fp_uuid, "Designator": f.ref, "Value": f.value,
                      "Device": f.mpn}}))
        lines.append(_rec("ATTR", cid + "a1", {
            "partitionId": None, "groupId": 0, "locked": 0, "zIndex": 1, "parentId": cid,
            "layerId": LAYER_ID["F.SilkS"], "positionX": _r(f.x), "positionY": _r(f.y - 1),
            "key": "Designator", "value": f.ref, "keyVisible": 0, "valueVisible": 1,
            "fontFamily": "SimSun", "fontSize": 60, "strokeWidth": 8, "bold": 0, "italic": 0,
            "origin": 4, "angle": 0, "reverse": 0, "reverseExpansion": 0, "mirror": 0,
            "width": None, "height": None, "path": None}))
        for num, net in f.pads.items():
            if net:
                lines.append(_rec("PAD_NET", cid, {"padNum": str(num), "padNet": net,
                                                   "padId": None}, ticket=2))
    # 走线
    for k, t in enumerate(board.tracks):
        tid = f"e{100000 + k}"
        for (a, b) in t.segments():
            lines.append(_rec("LINE", tid + "_" + str(abs(hash((a, b))) % 10 ** 5), {
                "partitionId": None, "groupId": 0, "locked": 0, "zIndex": 1,
                "netName": t.net, "layerId": LAYER_ID.get(t.layer, 0),
                "startX": _r(a[0]), "startY": _r(a[1]),
                "endX": _r(b[0]), "endY": _r(b[1]), "width": t.width}))
    # 过孔
    for k, v in enumerate(board.vias):
        lines.append(_rec("VIA", f"e{200000 + k}", {
            "partitionId": None, "groupId": 0, "locked": 0, "zIndex": 1,
            "netName": v.net, "ruleName": "Via Rule",
            "centerX": _r(v.x), "centerY": _r(v.y),
            "holeDiameter": v.drill, "viaDiameter": v.size, "viaType": 0,
            "topSolderExpansion": None, "bottomSolderExpansion": None}))
    # 铜皮
    for k, z in enumerate(board.zones):
        if z.kind != "pour" or not z.filled:
            continue
        rings = [r for r in z.filled if len(r) >= 3]
        lines.append(_rec("POUR", f"e{300000 + k}", {
            "partitionId": None, "groupId": 0, "locked": 0, "zIndex": 0.5,
            "netName": z.net, "layerId": LAYER_ID.get(z.layer, 0), "width": z.min_width,
            "name": f"{z.net}-{z.layer}", "order": z.priority,
            "path": _zone_path(rings), "pourType": ["SOLID", 0],
            "keepIsland": 1 if z.keep_islands else 0}))
    # 文字
    for k, t in enumerate(board.texts):
        lines.append(_rec("STRING", f"e{400000 + k}", {
            "partitionId": None, "groupId": 0, "locked": 0, "zIndex": 1,
            "layerId": LAYER_ID.get(t.layer, LAYER_ID["F.SilkS"]),
            "positionX": _r(t.x), "positionY": _r(t.y), "text": t.text,
            "fontFamily": "SimSun", "fontSize": t.size * MM2U / 0.6, "strokeWidth": 8,
            "bold": 0, "italic": 0, "origin": 4, "angle": round(t.angle, 2),
            "reverse": 0, "reverseExpansion": 0, "mirror": 1 if t.mirror else 0,
            "width": None, "height": None, "path": None}))
    # 板框：OUTLINE 层线段
    for k in range(len(board.outline)):
        a = board.outline[k]
        b = board.outline[(k + 1) % len(board.outline)]
        lines.append(_rec("LINE", f"e{500000 + k}", {
            "partitionId": None, "groupId": 0, "locked": 0, "zIndex": 1, "netName": "",
            "layerId": LAYER_ID["OUTLINE"], "startX": _r(a[0]), "startY": _r(a[1]),
            "endX": _r(b[0]), "endY": _r(b[1]), "width": 0.1}))
    text = "\n".join(lines) + "\n"
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    return text


def _pad_record(pad: Pad, f: Footprint, pid: str) -> str:
    x, y = geom.local_to_global((pad.x, pad.y), (0.0, 0.0), 0.0)   # 封装内坐标
    hole = ["ROUND", pad.drill, pad.drill] if pad.drill else None
    shape = pad.shape
    if shape in ("round", "oval"):
        default_pad = ["ROUND", pad.w, pad.height]
    elif shape == "roundrect":
        default_pad = ["RECT", pad.w, pad.height, min(pad.w, pad.height) * pad.roundrect_ratio]
    else:
        default_pad = ["RECT", pad.w, pad.height, 0]
    return _rec("PAD", pid, {
        "partitionId": None, "groupId": 0, "locked": 0, "zIndex": 1,
        "netName": f.pads.get(str(pad.num), ""),
        "layerId": 12 if pad.pad_type == "thru" else LAYER_ID["F.Cu"],
        "num": str(pad.num), "centerX": _r(x), "centerY": _r(y),
        "padAngle": round(pad.angle, 2), "hole": hole, "defaultPad": default_pad,
        "specialPad": [], "padOffsetX": 0, "padOffsetY": 0, "relativeAngle": 0,
        "plated": 1 if pad.pad_type != "npth" else 0, "padType": None,
        "topSolderExpansion": None, "bottomSolderExpansion": None,
        "topPasteExpansion": None, "bottomPasteExpansion": None,
        "connectMode": None, "spokeSpace": None, "spokeWidth": None, "spokeAngle": None})


def read_epcb(path: str) -> dict:
    """回读：逐行校验 JSON 结构，统计记录类型（导出后自检用）。"""
    stats: dict[str, int] = {}
    docs: list[str] = []
    bad = 0
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            if "||" not in line or not line.endswith("|"):
                bad += 1
                continue
            outer, inner = line[:-1].split("||", 1)
            try:
                o = json.loads(outer)
                json.loads(inner) if inner else None
            except json.JSONDecodeError:
                bad += 1
                continue
            t = o.get("type", "?")
            stats[t] = stats.get(t, 0) + 1
            if t == "DOCHEAD":
                docs.append(json.loads(inner).get("docType", "?"))
    return {"stats": stats, "docs": docs, "bad_lines": bad,
            "ok": bad == 0 and stats.get("DOCHEAD", 0) > 0}


def verify_epcb(board: Board, path: str) -> dict:
    st = read_epcb(path)
    expected = {"LINE": sum(max(0, len(t.points) - 1) for t in board.tracks),
                "VIA": len(board.vias),
                "COMPONENT": len(board.footprints)}
    actual = {k: st["stats"].get(k, 0) for k in expected}
    ok = (st["ok"] and actual["COMPONENT"] == expected["COMPONENT"] and
          actual["VIA"] == expected["VIA"] and actual["LINE"] >= expected["LINE"])
    return {"ok": ok, "expected": expected, "actual": actual, "docs": st["docs"],
            "bad_lines": st["bad_lines"]}
