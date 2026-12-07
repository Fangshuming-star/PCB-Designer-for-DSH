"""嘉立创EDA 原生直画（不导入 KiCad）。

背景（2026-12-06 实测，EDA V3.2.186 + Run API Gateway）：

* `pcb_Document.importChanges()` 在这个版本里**返回 true 但什么都不导**（0 器件/0 焊盘），
  所以旧 `draw_pcb` 靠 importChanges 取器件必然空板；而且它把 125 个器件 + 222 段走线
  + 97 个过孔塞进**一次** `/execute`，桥固定 30 s 超时，必然超时丢结果。
* 实测可用、且够用的原生链路是：
  `dmt_Pcb.createPcb` → `dmt_EditorControl.openDocument` →
  `pcb_PrimitiveComponent.create(dev, layer, x, y)` →
  `comp.getAllPins()` + `pcb_PrimitivePad.setState_Net` →
  `pcb_PrimitiveLine.create(net, layer, ...)` / `pcb_PrimitiveVia.create(...)` →
  `pcb_Document.save`。

因此本模块**不再依赖 importChanges**：直接按 board.json 的坐标把库器件摆上去、
逐焊盘挂网络、再画板框/走线/过孔，每一步都分批并在 Python 侧回读核对。

单位：JLC PCB API 用 **mil**；本工程 board.json 用 **mm** 且 **y 向上**，
JLC 画布 y 向下，所以 `y_jlc = -y_mm * 39.3701`。
"""
from __future__ import annotations

import json
import os
from typing import Any

from . import bridge, util
from .model import Board

SCHEMA = "pcbforge/eda/1"
MIL = 39.37007874015748

# EPCB_LayerId：TOP=1 BOTTOM=2 内层 INNER_n = 14+n，板框=11
COPPER_LAYER_ID = {"F.Cu": 1, "B.Cu": 2}
for _n in range(1, 31):
    COPPER_LAYER_ID[f"In{_n}.Cu"] = 14 + _n
BOARD_OUTLINE_LAYER = 11


def mil(mm: float) -> float:
    return round(float(mm) * MIL, 3)


def layer_id(name: str) -> int:
    key = str(name or "").strip()
    if key in COPPER_LAYER_ID:
        return COPPER_LAYER_ID[key]
    up = key.upper()
    if up.startswith(("F", "TOP")):
        return 1
    if up.startswith(("B", "BOTTOM")):
        return 2
    return 1


# --------------------------------------------------------------------------- #
# 纯计算：board.json → 直画计划（可单测，不连 EDA）
# --------------------------------------------------------------------------- #
def plan_build(board: Board) -> dict:
    components: list[dict] = []
    for f in board.footprints:
        pads = {}
        for num, net in (f.pads or {}).items():
            if str(net or "").strip():
                pads[str(num)] = str(net)
        components.append({
            "ref": f.ref,
            "mpn": str(f.mpn or ""),
            "value": str(f.value or ""),
            "footprint": str(f.fp or ""),
            "x": mil(f.x),
            "y": mil(-float(f.y)),
            "rot": round(float(f.angle or 0.0), 2),
            "layer": 1 if str(f.side or "top") != "bottom" else 2,
            "pads": pads,
        })

    outline = [[mil(x), mil(-y)] for x, y in (board.outline or [])]

    tracks: list[dict] = []
    for t in board.tracks:
        pts = list(t.points or [])
        for i in range(len(pts) - 1):
            a, b = pts[i], pts[i + 1]
            if abs(a[0] - b[0]) < 1e-9 and abs(a[1] - b[1]) < 1e-9:
                continue
            tracks.append({
                "net": str(t.net or ""),
                "layer": layer_id(t.layer),
                "x1": mil(a[0]), "y1": mil(-a[1]),
                "x2": mil(b[0]), "y2": mil(-b[1]),
                "width": mil(t.width),
            })

    vias = [{
        "net": str(v.net or ""),
        "x": mil(v.x), "y": mil(-v.y),
        "drill": mil(v.drill), "size": mil(v.size),
    } for v in board.vias]

    return {
        "components": components,
        "outline": outline,
        "tracks": tracks,
        "vias": vias,
        "counts": {"components": len(components), "outline_points": len(outline),
                   "tracks": len(tracks), "vias": len(vias)},
        "units": "mil",
    }


def resolve_context(project_root: str, *, project_uuid: str = "",
                    schematic_uuid: str = "", pcb_uuid: str = "") -> dict:
    """确定要写进的 EDA 工程/原理图/PCB。

    优先用 `checks/eda-schematic.json` 里记录的那次落图（`schematic --yes` 之后
    会把 EDA 焦点还原到原工程，所以“当前工程”经常不是刚落图的那个）。
    """
    rec = {}
    path = os.path.join(project_root, "checks", "eda-schematic.json")
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                rec = json.load(f) or {}
        except (OSError, json.JSONDecodeError):
            rec = {}
    eda_proj = (rec.get("eda_project") or {})
    sch = (rec.get("schematic") or {})
    pcb_rec = {}
    pcb_path = os.path.join(project_root, "checks", "eda-pcb.json")
    if os.path.exists(pcb_path):
        try:
            with open(pcb_path, encoding="utf-8") as f:
                pcb_rec = json.load(f) or {}
        except (OSError, json.JSONDecodeError):
            pcb_rec = {}
    return {
        "project_uuid": project_uuid or eda_proj.get("uuid") or "",
        "project_name": eda_proj.get("friendlyName") or "",
        "schematic_uuid": schematic_uuid or sch.get("uuid") or "",
        "pcb_uuid": pcb_uuid or (pcb_rec.get("pcb") or {}).get("uuid") or "",
        "schematic_record": bool(eda_proj.get("uuid")),
    }


# --------------------------------------------------------------------------- #
# JS 片段：每个都必须 < 25 s（桥 /execute 固定 30 s）
# --------------------------------------------------------------------------- #
_JS_HEAD = r"""
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const out = {ok: false, err: []};
const num = (v) => Math.round(Number(v) * 1000) / 1000;
"""

JS_BOOT_OPEN = _JS_HEAD + r"""
// 第一步：只做「开工程 + 拿到/新建 PCB」。开大工程可能就要 10 s，不能和画图混在一条调用里。
const PROJ = __PROJECT__, SCH = __SCH__, WANT = __PCB__;
// 切工程前先把当前文档存了，否则 EDA 会弹「文件尚未保存，是否保存？」把脚本卡住
try {
  const d0 = await eda.dmt_SelectControl.getCurrentDocumentInfo();
  if (d0 && d0.documentType === 1) { try { await eda.sch_Document.save(); } catch (e) { } }
  else if (d0 && d0.documentType === 3) { try { await eda.pcb_Document.save(); } catch (e) { } }
} catch (e) { out.err.push('presave: ' + String(e)); }
try {
  if (PROJ) { await eda.dmt_Project.openProject(PROJ); await sleep(2000); }
} catch (e) { out.err.push('openProject: ' + String(e)); }
let pcbs = [];
try { pcbs = (await eda.dmt_Pcb.getAllPcbsInfo()) || []; } catch (e) { out.err.push('getAllPcbs: ' + String(e)); }
out.pcbs = pcbs.map(p => ({uuid: p.uuid, name: p.name, board: p.parentBoardName || ''}));
let pcb = WANT || '';
if (!pcb || !out.pcbs.some(p => p.uuid === pcb)) {
  try { pcb = await eda.dmt_Pcb.createPcb(); out.created = true; } catch (e) { out.err.push('createPcb: ' + String(e)); }
  await sleep(1400);
}
out.pcbUuid = pcb || null;
if (pcb && SCH) {
  try {
    const boards = (await eda.dmt_Board.getAllBoardsInfo()) || [];
    const linked = boards.some(b => b && b.pcb && b.pcb.uuid === pcb);
    if (!linked) { out.boardName = await eda.dmt_Board.createBoard(SCH, pcb); await sleep(900); }
  } catch (e) { out.err.push('board: ' + String(e)); }
}
out.ok = !!pcb;
return out;
"""

JS_BOOT_DOC = _JS_HEAD + r"""
// 第二步：打开 PCB 文档、按叠层开内层、回读计数。
const PCB = __PCB__, N = __COPPER__;
try { await eda.dmt_EditorControl.openDocument(PCB); await sleep(1500); } catch (e) { out.err.push('openDocument: ' + String(e)); }
try { out.doc = await eda.dmt_SelectControl.getCurrentDocumentInfo(); } catch (e) { out.err.push('doc: ' + String(e)); }
if (N && N > 2) {
  try {
    out.layerSet = await eda.pcb_Layer.setTheNumberOfCopperLayers(N);
    await sleep(700);
    out.copperCount = ((await eda.pcb_Layer.getAllLayers()) || [])
      .filter(l => l.type === 'SIGNAL' && l.layerStatus !== 0).length;
  } catch (e) { out.err.push('copperLayers: ' + String(e)); }
}
try {
  out.counts = {
    components: (await eda.pcb_PrimitiveComponent.getAll()).length,
    lines: (await eda.pcb_PrimitiveLine.getAll()).length,
    vias: (await eda.pcb_PrimitiveVia.getAll()).length,
    pads: (await eda.pcb_PrimitivePad.getAll()).length,
  };
} catch (e) { out.err.push('counts: ' + String(e)); }
out.ok = !!out.doc && out.doc.uuid === PCB;
return out;
"""

JS_RESOLVE = _JS_HEAD + r"""
const want = __MPNS__;
const norm = (s) => String(s === undefined || s === null ? "" : s).trim().toUpperCase();
const score = (h, key) => {
  const vals = [h.name, h.manufacturerId, h.supplierId, h.symbolName,
                (h.otherProperty || {})["Manufacturer Part"],
                (h.otherProperty || {})["Supplier Part"]].map(norm);
  if (vals.indexOf(key) >= 0) return 3;
  for (const v of vals) {
    if (v && v.length >= 4 && (v.indexOf(key) === 0 || key.indexOf(v) === 0)) return 2;
  }
  return 1;
};
out.devices = {};
out.missing = [];
for (const mpn of want) {
  const key = norm(mpn);
  let hits = [];
  try { hits = (await eda.lib_Device.search(mpn)) || []; } catch (e) { out.err.push(mpn + ': ' + String(e)); continue; }
  const ranked = hits.map(h => ({h, s: score(h, key)})).filter(x => x.s >= 2).sort((a, b) => b.s - a.s);
  if (!ranked.length) { out.missing.push({mpn, candidates: hits.slice(0, 3).map(h => h.name)}); continue; }
  const d = ranked[0].h;
  out.devices[mpn] = {libraryUuid: d.libraryUuid, uuid: d.uuid, name: d.name,
                      footprint: d.footprintName || d.name};
}
out.ok = true;
return out;
"""

JS_OUTLINE = _JS_HEAD + r"""
const pts = __POINTS__;
try {
  const old = await eda.pcb_PrimitiveLine.getAll(11);
  const ids = (old || []).map(x => x.getState_PrimitiveId());
  if (ids.length) await eda.pcb_PrimitiveLine.delete(ids);
  out.removed_lines = ids.length;
} catch (e) { out.err.push('clearLines: ' + String(e)); }
try {
  if (eda.pcb_PrimitivePolyline && eda.pcb_PrimitivePolyline.getAll) {
    const oldP = await eda.pcb_PrimitivePolyline.getAll(11);
    const idsP = (oldP || []).map(x => x.getState_PrimitiveId());
    if (idsP.length) await eda.pcb_PrimitivePolyline.delete(idsP);
    out.removed_polylines = idsP.length;
  }
} catch (e) { out.err.push('clearPolylines: ' + String(e)); }
try {
  if (!pts || pts.length < 3) { out.error = 'outline_points_too_few'; return out; }
  const flat = [];
  for (let i = 0; i < pts.length; i++) {
    if (i === 0) { flat.push(pts[i][0], pts[i][1]); } else { flat.push('L', pts[i][0], pts[i][1]); }
  }
  if (pts[0][0] !== pts[pts.length - 1][0] || pts[0][1] !== pts[pts.length - 1][1]) {
    flat.push('L', pts[0][0], pts[0][1]);
  }
  const poly = eda.pcb_MathPolygon.createPolygon(flat);
  const pl = await eda.pcb_PrimitivePolyline.create('', 11, poly, 10, false);
  out.polyline = pl ? pl.getState_PrimitiveId() : null;
  out.ok = !!pl;
  if (!pl) out.error = 'polyline_create_null';
} catch (e) { out.err.push('outline: ' + String(e)); }
return out;
"""

JS_PLACE_CREATE = _JS_HEAD + r"""
// 只建器件 + 位号/角度；焊盘网络另开一条调用，避免 48 脚器件把单次调用拖过 25 s。
const items = __ITEMS__;
out.placed = [];
out.failed = [];
for (const it of items) {
  let comp = null;
  try {
    comp = await eda.pcb_PrimitiveComponent.create(it.dev, it.layer, it.x, it.y);
  } catch (e) { out.failed.push({ref: it.ref, error: 'create: ' + String(e)}); continue; }
  if (!comp) { out.failed.push({ref: it.ref, error: 'create_null'}); continue; }
  const id = comp.getState_PrimitiveId();
  try {
    const a = comp.toAsync();
    a.setState_Designator(it.ref);
    if (it.rot) a.setState_Rotation(it.rot);
    await a.done();
  } catch (e) { out.err.push(it.ref + ' props: ' + String(e)); }
  out.placed.push({ref: it.ref, id, angle: it.rot || 0, layer: it.layer});
}
out.ok = out.failed.length === 0;
return out;
"""

JS_NET_PADS = _JS_HEAD + r"""
// 逐焊盘挂网络：items = [{id, pads:{num: net}}]
const items = __ITEMS__;
out.comps = [];
out.netted = 0;
out.padTotal = 0;
out.missed = [];
for (const it of items) {
  let comp = null;
  try {
    const got = await eda.pcb_PrimitiveComponent.get(it.id);
    comp = Array.isArray(got) ? got[0] : got;
  } catch (e) { out.missed.push({id: it.id, error: 'get: ' + String(e)}); continue; }
  if (!comp) { out.missed.push({id: it.id, error: 'not_found'}); continue; }
  let pins = [];
  try { pins = await comp.getAllPins(); } catch (e) { out.missed.push({id: it.id, error: 'pins: ' + String(e)}); continue; }
  out.padTotal += pins.length;
  let n = 0;
  for (const pin of pins) {
    const num = String(pin.getState_PadNumber());
    const net = it.pads[num];
    if (!net) continue;
    try {
      const pa = pin.toAsync();
      pa.setState_Net(net);
      await pa.done();
      n += 1;
      out.netted += 1;
    } catch (e) { out.missed.push({id: it.id, pad: num, error: String(e)}); }
  }
  out.comps.push({id: it.id, ref: it.ref, pads: pins.length, netted: n});
}
out.ok = true;
return out;
"""

JS_TRACKS = _JS_HEAD + r"""
const items = __ITEMS__;
out.created = 0;
out.failed = 0;
out.errors = [];
for (const t of items) {
  try {
    const ln = await eda.pcb_PrimitiveLine.create(t.net, t.layer, t.x1, t.y1, t.x2, t.y2, t.width);
    if (!ln) { out.failed += 1; continue; }
    out.created += 1;
    if (t.net && ln.getState_Net() !== t.net) out.errors.push(t.net + ':net_mismatch');
  } catch (e) { out.failed += 1; if (out.errors.length < 5) out.errors.push(String(e)); }
}
out.ok = out.failed === 0;
return out;
"""

JS_VIAS = _JS_HEAD + r"""
const items = __ITEMS__;
out.created = 0;
out.failed = 0;
for (const v of items) {
  try {
    const via = await eda.pcb_PrimitiveVia.create(v.net, v.x, v.y, v.drill, v.size);
    if (!via) { out.failed += 1; continue; }
    out.created += 1;
  } catch (e) { out.failed += 1; }
}
out.ok = out.failed === 0;
return out;
"""

JS_SAVE = _JS_HEAD + r"""
try { out.saved = await eda.pcb_Document.save(); } catch (e) { out.err.push('save: ' + String(e)); }
await sleep(600);
try {
  out.counts = {
    components: (await eda.pcb_PrimitiveComponent.getAll()).length,
    lines: (await eda.pcb_PrimitiveLine.getAll()).length,
    vias: (await eda.pcb_PrimitiveVia.getAll()).length,
    pads: (await eda.pcb_PrimitivePad.getAll()).length,
  };
} catch (e) { out.err.push('counts: ' + String(e)); }
try { if (eda.pcb_Document.zoomToBoardOutline) await eda.pcb_Document.zoomToBoardOutline(); } catch (e) {}
out.ok = out.saved !== false;
return out;
"""

# --- JLC 原生自动布线：启动（不 await）+ 轮询 ------------------------------- #
JS_NETLIST_FILE = _JS_HEAD + r"""
// 网表可能有几百 KB，塞过 30 s 的 /execute 会超时；让 EDA 直接写到本地文件，Python 再读。
const PAGE = __PAGE__, NAME = __NAME__, PATH = __PATH__;
if (PAGE) {
  try { await eda.dmt_EditorControl.openDocument(PAGE); await sleep(1200); } catch (e) { out.err.push('openPage: ' + String(e)); }
}
try {
  const f = await eda.sch_ManufactureData.getNetlistFile(NAME || 'pcbforge_net');
  if (!f) { out.error = 'netlist_file_null'; return out; }
  const saved = await eda.sys_FileSystem.saveFileToFileSystem(PATH, f);
  out.saved = saved;
  out.path = PATH;
  out.size = f.size;
  out.ok = saved !== false;
} catch (e) { out.err.push('netlist: ' + String(e)); }
return out;
"""

JS_LAYOUT_START = _JS_HEAD + r"""
window.__pf = window.__pf || {};
window.__pf.layout = {state: 'starting', started: Date.now()};
try {
  const p = eda.pcb_Document.autoLayout();
  window.__pf.layout.state = 'running';
  p.then(r => { window.__pf.layout = {state: 'done', started: window.__pf.layout.started,
                                        result: r ? {ok: r.success !== false} : null}; })
   .catch(e => { window.__pf.layout = {state: 'error', error: String(e)}; });
  out.started = true;
  out.ok = true;
} catch (e) { out.err.push('layout: ' + String(e)); window.__pf.layout = {state: 'error', error: String(e)}; }
return out;
"""

JS_LAYOUT_POLL = _JS_HEAD + r"""
window.__pf = window.__pf || {};
out.layout = window.__pf.layout || {state: 'none'};
try { out.components = (await eda.pcb_PrimitiveComponent.getAll()).length; } catch (e) { }
out.ok = true;
return out;
"""

JS_ROUTE_START = _JS_HEAD + r"""
const props = __PROPS__;
window.__pf = window.__pf || {};
window.__pf.route = {state: 'starting', started: Date.now()};
try {
  const p = eda.pcb_Document.autoRouting(props);
  window.__pf.route.state = 'running';
  p.then(r => { window.__pf.route = {state: 'done', started: window.__pf.route.started,
      result: {success: r && r.success, successNets: r && r.successNetsCount,
               totalNets: r && r.totalNetsCount, failed: (r && r.failedNets) || [], duration: r && r.duration}}; })
   .catch(e => { window.__pf.route = {state: 'error', error: String(e), started: window.__pf.route.started}; });
  out.started = true;
  out.props = props;
  out.ok = true;
} catch (e) { out.err.push('start: ' + String(e)); window.__pf.route = {state: 'error', error: String(e)}; }
return out;
"""

JS_ROUTE_POLL = _JS_HEAD + r"""
window.__pf = window.__pf || {};
out.route = window.__pf.route || {state: 'none'};
try {
  const lines = await eda.pcb_PrimitiveLine.getAll();
  out.lines = lines.length;
  if (eda.pcb_Document.getRatlines) {
    const rl = await eda.pcb_Document.getRatlines();
    out.ratlines = rl && rl.items ? rl.items.length : (Array.isArray(rl) ? rl.length : null);
  }
} catch (e) { out.err.push('poll: ' + String(e)); }
out.ok = true;
return out;
"""

JS_ROUTE_CANCEL = _JS_HEAD + r"""
window.__pf = window.__pf || {};
if (eda.pcb_Document.cancelAutoJob && window.__pf.route && window.__pf.route.jobId) {
  try { out.cancel = await eda.pcb_Document.cancelAutoJob(window.__pf.route.jobId); } catch (e) { out.err.push(String(e)); }
}
out.route = window.__pf.route || {state: 'none'};
out.ok = true;
return out;
"""


def _exec(code: str, timeout: float = 25.0) -> dict:
    h = bridge.find_bridge()
    if not h:
        return {"ok": False, "error": "bridge 未运行"}
    res = bridge.execute(h["port"], code, timeout=timeout)
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error"), "raw": res.get("raw"),
                "timeout": "timed out" in str(res.get("error", "")).lower()}
    return {"ok": True, "result": res.get("result") or {}}


def _render(tpl: str, **kw) -> str:
    out = tpl
    for k, v in kw.items():
        out = out.replace("__" + k.upper() + "__", json.dumps(v, ensure_ascii=False))
    return out


def _chunks(seq: list, n: int):
    n = max(1, int(n))
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def boot(ctx: dict) -> dict:
    """两条调用：开工程/建 PCB（可能很慢）+ 打开文档/开内层/回读。"""
    sel = bridge.select_for_project(ctx.get("project_uuid") or "")
    opened = _exec(_render(JS_BOOT_OPEN, project=ctx.get("project_uuid") or "",
                           sch=ctx.get("schematic_uuid") or "",
                           pcb=ctx.get("pcb_uuid") or ""), timeout=28)
    if not opened.get("ok"):
        return opened
    pcb = (opened.get("result") or {}).get("pcbUuid")
    if not pcb:
        return {"ok": False, "error": "createPcb 未返回 uuid", "open": opened.get("result")}
    doc = _exec(_render(JS_BOOT_DOC, pcb=pcb,
                        copper=int(ctx.get("copper_layers") or 2)), timeout=28)
    if not doc.get("ok"):
        return {"ok": False, "error": doc.get("error"), "pcbUuid": pcb,
                "open": opened.get("result"), "doc": doc.get("result")}
    merged = dict(doc.get("result") or {})
    merged["pcbs"] = (opened.get("result") or {}).get("pcbs")
    merged["created"] = (opened.get("result") or {}).get("created")
    merged["pcbUuid"] = pcb
    merged["window"] = sel
    merged["err"] = ((opened.get("result") or {}).get("err") or []) + (merged.get("err") or [])
    return {"ok": True, "result": merged}


def resolve_devices(mpns: list[str], *, batch: int = 12) -> dict:
    found: dict[str, dict] = {}
    missing: list[dict] = []
    errors: list[str] = []
    for part in _chunks(list(dict.fromkeys(mpns)), batch):
        res = _exec(_render(JS_RESOLVE, mpns=part), timeout=25)
        if not res.get("ok"):
            errors.append(str(res.get("error")))
            continue
        r = res.get("result") or {}
        found.update(r.get("devices") or {})
        missing.extend(r.get("missing") or [])
        errors.extend(r.get("err") or [])
    return {"ok": not errors, "devices": found, "missing": missing, "errors": errors}


def draw_outline(points: list[list[float]]) -> dict:
    return _exec(_render(JS_OUTLINE, points=points), timeout=25)


def place(components: list[dict], devices: dict[str, dict], *, batch: int = 5) -> dict:
    """建器件（位号/角度），不挂网络。"""
    placed: list[dict] = []
    failed: list[dict] = []
    errors: list[str] = []
    todo = [c for c in components if c.get("mpn") in devices]
    skipped = [c["ref"] for c in components if c.get("mpn") not in devices]
    for chunk in _chunks(todo, batch):
        items = []
        for c in chunk:
            dev = devices[c["mpn"]]
            items.append({**c, "dev": {"libraryUuid": dev["libraryUuid"], "uuid": dev["uuid"]}})
        res = _exec(_render(JS_PLACE_CREATE, items=items), timeout=26)
        if not res.get("ok"):
            failed.extend({"ref": c["ref"], "error": res.get("error")} for c in chunk)
            errors.append(str(res.get("error")))
            continue
        r = res.get("result") or {}
        placed.extend(r.get("placed") or [])
        failed.extend(r.get("failed") or [])
        errors.extend(r.get("err") or [])
    return {"ok": not failed, "placed": placed, "failed": failed,
            "skipped_no_device": skipped, "errors": errors}


def net_pads(components: list[dict], placed: list[dict], *,
             pad_batch: int = 24, comp_batch: int = 3) -> dict:
    """按 ref 把 board.json 的焊盘网络写到 EDA 焊盘上（分批，单次 < 25 s）。"""
    by_ref = {c["ref"]: c for c in components}
    id_by_ref = {p["ref"]: p["id"] for p in placed if p.get("id")}
    jobs: list[dict] = []
    for ref, cid in id_by_ref.items():
        pads = (by_ref.get(ref) or {}).get("pads") or {}
        items = list(pads.items())
        for chunk in _chunks(items, pad_batch):
            jobs.append({"ref": ref, "id": cid, "pads": dict(chunk)})
    netted = 0
    total_pads = 0
    missed: list = []
    done_calls = 0
    for chunk in _chunks(jobs, comp_batch):
        res = _exec(_render(JS_NET_PADS, items=chunk), timeout=26)
        if not res.get("ok"):
            missed.append({"error": res.get("error"), "refs": [c["ref"] for c in chunk]})
            continue
        r = res.get("result") or {}
        netted += int(r.get("netted") or 0)
        total_pads += int(r.get("padTotal") or 0)
        missed.extend(r.get("missed") or [])
        done_calls += 1
    return {"ok": not missed, "netted": netted, "pad_total": total_pads,
            "missed": missed[:10], "calls": done_calls}


def _run_batched(items: list[dict], render, *, batch: int, min_batch: int = 1,
                 timeout: float = 26.0) -> dict:
    """分批发 JS；某批失败（多半是桥 30 s 超时）就折半重试，直到 min_batch。

    桥 /execute 固定 30 s 超时：一批画太多必然超时，整批被当成全失败。
    折半重试把「超时」和「真失败」区分开，也让大板能跑完。
    """
    ok_count = 0
    failed = 0
    errors: list[str] = []
    results: list[dict] = []

    def run(chunk: list[dict], size: int) -> None:
        nonlocal ok_count, failed
        res = _exec(render(chunk), timeout=timeout)
        if res.get("ok"):
            r = res.get("result") or {}
            ok_count += int(r.get("created") or r.get("netted") or len(r.get("placed") or []))
            failed += int(r.get("failed") or 0)
            errors.extend((r.get("errors") or r.get("err") or [])[:3])
            results.append(r)
            return
        err = str(res.get("error"))
        if size > min_batch and len(chunk) > min_batch:
            half = max(min_batch, size // 2)
            for i in range(0, len(chunk), half):
                run(chunk[i:i + half], half)
            return
        failed += len(chunk)
        errors.append(err)

    for i in range(0, len(items), max(1, batch)):
        run(items[i:i + batch], batch)
    return {"ok": failed == 0, "ok_count": ok_count, "failed": failed,
            "errors": errors, "results": results}


def draw_tracks(tracks: list[dict], *, batch: int = 20) -> dict:
    r = _run_batched(tracks, lambda items: _render(JS_TRACKS, items=items),
                     batch=batch, min_batch=4)
    return {"ok": r["failed"] == 0, "created": r["ok_count"], "failed": r["failed"],
            "errors": r["errors"]}


def draw_vias(vias: list[dict], *, batch: int = 25) -> dict:
    r = _run_batched(vias, lambda items: _render(JS_VIAS, items=items),
                     batch=batch, min_batch=4)
    return {"ok": r["failed"] == 0, "created": r["ok_count"], "failed": r["failed"],
            "errors": r["errors"]}


def save_and_count() -> dict:
    res = _exec(JS_SAVE, timeout=25)
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error")}
    return res.get("result") or {}


def export_netlist_file(project_root: str, page_uuid: str = "",
                        name: str = "pcbforge_net") -> dict:
    """让 EDA 把 .enet 网表写到 checks/eda-netlist.enet，再本地解析（避免 30 s 超时）。"""
    out_path = os.path.join(project_root, "checks", "eda-netlist.enet")
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    try:
        if os.path.exists(out_path):
            os.remove(out_path)
    except OSError:
        pass
    res = _exec(_render(JS_NETLIST_FILE, page=page_uuid or "", name=name,
                        path=out_path.replace("\\", "/")), timeout=28)
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error"), "path": out_path}
    r = res.get("result") or {}
    ok = bool(r.get("ok")) and os.path.exists(out_path)
    return {"ok": ok, "path": out_path, "size": os.path.getsize(out_path) if ok else 0,
            "errors": r.get("err") or [], "raw": r}


def parse_enet(text: str) -> dict:
    """解析嘉立创 .enet 网表 → {ref: {pin: net}} + 网络清单。

    兼容两种字段形状：
      * pins 里直接给 net；
      * nets[] 里按 "REF.PIN" 列出成员。
    """
    try:
        data = json.loads(text or "{}")
    except json.JSONDecodeError:
        return {"ok": False, "error": "netlist_not_json", "components": {}, "nets": {}}
    comps: dict[str, dict] = {}
    raw_comps = data.get("components") or {}
    if isinstance(raw_comps, dict):
        iterable = list(raw_comps.items())
    elif isinstance(raw_comps, list):
        iterable = [(str(i), c) for i, c in enumerate(raw_comps)]
    else:
        iterable = []
    for _uid, c in iterable:
        if not isinstance(c, dict):
            continue
        props = c.get("props") or c.get("properties") or {}
        ref = str(props.get("Designator") or c.get("designator") or "").strip()
        if not ref:
            continue
        pins = c.get("pins") or c.get("pinInfoMap") or {}
        mapping: dict[str, str] = {}
        if isinstance(pins, dict):
            for num, info in pins.items():
                net = ""
                if isinstance(info, dict):
                    net = str(info.get("net") or info.get("netName") or "")
                elif isinstance(info, str):
                    net = info
                if net:
                    mapping[str(num)] = net
        elif isinstance(pins, list):
            for info in pins:
                if isinstance(info, dict):
                    num = str(info.get("pinNumber") or info.get("number") or "")
                    net = str(info.get("net") or info.get("netName") or "")
                    if num and net:
                        mapping[num] = net
        comps[ref] = mapping
    nets: dict[str, list[str]] = {}
    for n in (data.get("nets") or []):
        if not isinstance(n, dict):
            continue
        name = str(n.get("name") or n.get("net") or "").strip()
        if not name:
            continue
        members = []
        for p in (n.get("pins") or n.get("nodes") or []):
            if isinstance(p, dict):
                ref = str(p.get("designator") or p.get("ref") or "")
                pin = str(p.get("pinNumber") or p.get("pin") or p.get("number") or "")
                if ref and pin:
                    members.append(f"{ref}.{pin}")
                    comps.setdefault(ref, {})[pin] = name
            elif isinstance(p, str):
                members.append(p)
                if "." in p:
                    ref, pin = p.rsplit(".", 1)
                    comps.setdefault(ref, {})[pin] = name
        nets[name] = members
    all_nets = {n for pins in comps.values() for n in pins.values() if n}
    return {"ok": bool(comps), "components": comps, "nets": nets,
            "counts": {"components": len(comps), "nets": len(all_nets),
                       "pins": sum(len(v) for v in comps.values())}}


def start_autolayout() -> dict:
    return _exec(JS_LAYOUT_START, timeout=25)


def poll_autolayout() -> dict:
    return _exec(JS_LAYOUT_POLL, timeout=20)


# --------------------------------------------------------------------------- #
# 编排
# --------------------------------------------------------------------------- #
def build(project_root: str, board: Board, *, project_uuid: str = "",
          schematic_uuid: str = "", pcb_uuid: str = "", resume: bool = True,
          with_copper: bool = False, from_schematic: bool = False,
          component_batch: int = 5, track_batch: int = 20, via_batch: int = 25,
          write_json: bool = True) -> dict:
    plan = plan_build(board)
    ctx = resolve_context(project_root, project_uuid=project_uuid,
                          schematic_uuid=schematic_uuid, pcb_uuid=pcb_uuid)
    ctx["copper_layers"] = sum(1 for lam in (board.stackup.layers if board.stackup else [])
                               if lam.kind == "copper") or 2
    steps: list[dict] = []

    b = boot(ctx)
    if not b.get("ok") or not (b.get("result") or {}).get("pcbUuid"):
        return {"ok": False, "schema": SCHEMA, "phase": "boot",
                "error": (b.get("error") or (b.get("result") or {}).get("err") or "打开/新建 PCB 失败"),
                "context": ctx, "steps": steps, "planned": plan["counts"]}
    boot_res = b["result"]
    pcb = boot_res["pcbUuid"]
    steps.append({"step": "boot", "ok": True, "pcb": pcb,
                  "counts": boot_res.get("counts"), "err": boot_res.get("err")})

    existing = boot_res.get("counts") or {}
    if existing.get("components"):
        # 记录里的旧 PCB 已经有铜/器件：再画一遍会重复。改用一块新 PCB（旧板保留可回看）。
        steps.append({"step": "boot", "ok": True, "note": "旧 PCB 非空，改新建",
                      "replaced": pcb, "counts": existing})
        b2 = boot({**ctx, "pcb_uuid": ""})
        if not b2.get("ok") or not (b2.get("result") or {}).get("pcbUuid"):
            return {"ok": False, "schema": SCHEMA, "phase": "boot",
                    "error": "新建 PCB 失败", "context": ctx, "steps": steps}
        boot_res = b2["result"]
        pcb = boot_res["pcbUuid"]
        steps.append({"step": "boot", "ok": True, "pcb": pcb,
                      "counts": boot_res.get("counts"), "err": boot_res.get("err")})

    netlist_ev = None
    if from_schematic:
        page = ""
        try:
            with open(os.path.join(project_root, "checks", "eda-schematic.json"),
                      encoding="utf-8") as f:
                rec = json.load(f) or {}
            pages = rec.get("pages") or []
            page = (pages[0] or {}).get("uuid") if pages else ""
        except (OSError, json.JSONDecodeError):
            page = ""
        nl = export_netlist_file(project_root, page)
        text = ""
        if nl.get("ok"):
            try:
                with open(nl["path"], encoding="utf-8-sig") as f:
                    text = f.read()
            except OSError as e:
                nl["error"] = str(e)
        parsed = parse_enet(text) if text else {"ok": False}
        netlist_ev = {"ok": bool(parsed.get("ok")), "size": nl.get("size"),
                      "counts": parsed.get("counts") or {}, "error": nl.get("error")}
        if parsed.get("ok"):
            # 网络以原理图网表为准：覆盖 board.json 里按设计文件推出来的 pad 网络
            for c in plan["components"]:
                pinmap = parsed["components"].get(c["ref"]) or {}
                if pinmap:
                    c["pads"] = {str(k): str(v) for k, v in pinmap.items() if v}
        steps.append({"step": "schematic_netlist", "ok": netlist_ev["ok"], **netlist_ev})
        # 导网表会把原理图页切到前台；必须切回 PCB，否则 pcb_Primitive* 全部报错
        reopen = _exec(_render(JS_BOOT_DOC, pcb=pcb,
                               copper=int(ctx.get("copper_layers") or 2)), timeout=28)
        steps.append({"step": "reopen_pcb", "ok": bool(reopen.get("ok")),
                      "error": reopen.get("error")})
        if not reopen.get("ok"):
            return {"ok": False, "schema": SCHEMA, "phase": "reopen_pcb",
                    "error": reopen.get("error"), "context": ctx, "steps": steps}

    outline = draw_outline(plan["outline"])
    steps.append({"step": "outline", "ok": bool(outline.get("ok")),
                  "result": outline.get("result") or outline.get("error")})

    devs = resolve_devices([c["mpn"] for c in plan["components"] if c["mpn"]])
    steps.append({"step": "devices", "ok": devs["ok"],
                  "found": len(devs["devices"]), "missing": devs["missing"]})

    placed = place(plan["components"], devs["devices"], batch=component_batch)
    steps.append({"step": "components", "ok": placed["ok"],
                  "placed": len(placed["placed"]), "failed": placed["failed"][:10],
                  "skipped": placed["skipped_no_device"]})

    nets = net_pads(plan["components"], placed["placed"])
    steps.append({"step": "pad_nets", "ok": nets["ok"], "netted": nets["netted"],
                  "pad_total": nets["pad_total"], "missed": nets["missed"]})

    if with_copper:
        tracks = draw_tracks(plan["tracks"], batch=track_batch)
        steps.append({"step": "tracks", "ok": tracks["ok"],
                      "created": tracks["created"], "failed": tracks["failed"]})
        vias = draw_vias(plan["vias"], batch=via_batch)
        steps.append({"step": "vias", "ok": vias["ok"],
                      "created": vias["created"], "failed": vias["failed"]})
    else:
        tracks = {"ok": True, "created": 0, "failed": 0, "skipped": True}
        vias = {"ok": True, "created": 0, "failed": 0, "skipped": True}
        steps.append({"step": "tracks", "ok": True, "skipped": True,
                      "note": "本地铜不画：器件用嘉立创库封装，焊盘位置与本地封装差 0.1–0.2 mm，本地铜对不上；交给 jlc-auto 原生布线"})
        steps.append({"step": "vias", "ok": True, "skipped": True})

    saved = save_and_count()
    actual = saved.get("counts") or {}
    expect = plan["counts"]
    verified = {
        "components": {"plan": expect["components"], "actual": actual.get("components"),
                       "ok": actual.get("components") == expect["components"] - len(placed["skipped_no_device"])},
    }
    if with_copper:
        verified["tracks"] = {"plan": expect["tracks"], "actual_lines": actual.get("lines"),
                              "ok": (actual.get("lines") or 0) >= expect["tracks"]}
        verified["vias"] = {"plan": expect["vias"], "actual": actual.get("vias"),
                            "ok": (actual.get("vias") or 0) == expect["vias"]}
    ok = bool(saved.get("ok")) and all(v["ok"] for v in verified.values()) and not placed["failed"]
    result = {
        "ok": ok, "schema": SCHEMA, "backend": "canvas-direct", "dry_run": False,
        "method": "direct", "units": "mil",
        "pcb": {"uuid": pcb, "project_uuid": ctx.get("project_uuid"),
                "schematic_uuid": ctx.get("schematic_uuid")},
        "context": ctx, "planned": expect, "verified": verified,
        "steps": steps, "saved": saved.get("ok"),
        "missing_devices": devs["missing"], "skipped_no_device": placed["skipped_no_device"],
        "from_schematic": bool(from_schematic), "schematic_netlist": netlist_ev,
    }
    if write_json:
        out_dir = os.path.join(project_root, "checks")
        os.makedirs(out_dir, exist_ok=True)
        util.write_json(os.path.join(out_dir, "eda-pcb.json"), result)
    return result


# --------------------------------------------------------------------------- #
# 原生 45° 自动布线（启动 + 轮询；跳过 30 s 桥超时）
# --------------------------------------------------------------------------- #
def start_autoroute(*, layers: list[int], corner_style: int = 0,
                    optimization: int | None = None) -> dict:
    props: dict[str, Any] = {"cornerStyle": int(corner_style), "layers": list(layers or [1, 2])}
    if optimization is not None:
        props["optimization"] = int(optimization)
    return _exec(_render(JS_ROUTE_START, props=props), timeout=25)


def poll_autoroute() -> dict:
    return _exec(JS_ROUTE_POLL, timeout=20)


def cancel_autoroute() -> dict:
    return _exec(JS_ROUTE_CANCEL, timeout=20)
