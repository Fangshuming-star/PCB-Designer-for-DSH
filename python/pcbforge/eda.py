"""嘉立创EDA专业版（EasyEDA Pro）读写能力：工程只读、原理图落图、KiCad 工程导入、截图。

边界（都以实测为准，不猜）
--------------------------
* 只支持**桌面版**嘉立创EDA专业版 + Run API Gateway 扩展 + `bridge-server.mjs`。
* 原理图坐标单位是 **0.01 inch（10 mil）**；PCB 是 1 mil。混用会让器件偏移 10 倍。
* 当前安装版本（实测 EDA V3.2.186）**没有** `sch_SourcePrimitiveComponent` / 
  `sch_SourcePrimitiveWire`（文档标注 ADD since EDA v4.1.83），也没有
  `dmt_Project.waitForReady`、`dmt_EditorControl.waitForDocumentReady`、
  `LIB_Symbol.getGeometry`、`sch_Document.waitForAllDocsConsistent`。
  所以落图走**画布 API**：`sch_PrimitiveComponent.create` + `sch_PrimitiveWire.create`，
  它要求目标图页已经 `openDocument` 并成为当前图页。若将来的版本提供了 Source API，
  这里会通过 capability probe 明确报告，而不是假装调用过。
* 所有写入默认 dry-run，必须显式 `yes=True`。写入只会创建**新工程**
  （`PCBForge-<工程名>-<时间戳>`），不会往用户已打开的工程里放任何图元；
  创建新工程会切换 EDA 前台工程，结束后会尝试重新打开原工程恢复焦点。

代码约定
--------
* 每个动作返回 dict，`ok` 表示「动作完成且证据成立」，失败带 `error`/`next`，不抛异常；
* 每次 JS 执行都短：桥的 `/execute` 端有 30 s 固定超时，长流程必须分批；
* 任何 API 不确定就返回 `needs_probe`/`unsupported`，绝不编造成功。
"""
from __future__ import annotations

import base64
import json
import os
import re
import socket
import time
import zipfile

from . import bridge, settings, util

SCHEMA = "pcbforge/eda/1"
SCHEMATIC_UNIT = "0.01inch (10mil)"
SCHEMATIC_PAGE_TYPE = 1
PCB_TYPE = 3

DOC_TYPES = {
    -1: "home", 0: "blank", 1: "schematic_page", 2: "symbol_component", 3: "pcb",
    4: "footprint", 5: "project", 8: "sim_schematic_ngspice", 9: "sim_schematic_simulide",
    12: "pcb_2d_preview", 15: "pcb_3d_preview", 17: "symbol_cbb", 18: "symbol_net_flag",
    19: "symbol_net_port", 20: "symbol_drawing", 21: "symbol_non_electrical",
    22: "symbol_short_circuit_flag", 25: "symbol_off_page_connector_flag",
    26: "panel", 27: "panel_3d_preview", 29: "panel_library", 32: "sim_symbol_simulide",
}

WANT = {
    "dmt_Project": ["createProject", "getCurrentProjectInfo", "getProjectInfo",
                    "openProject", "getAllProjectsUuid", "waitForReady"],
    "dmt_Schematic": ["createSchematic", "createSchematicPage", "getAllSchematicsInfo",
                      "getAllSchematicPagesInfo", "getSchematicInfo"],
    "dmt_Board": ["createBoard", "getAllBoardsInfo"],
    "dmt_Pcb": ["getAllPcbsInfo"],
    "dmt_Team": ["getAllTeamsInfo"],
    "dmt_SelectControl": ["getCurrentDocumentInfo"],
    "dmt_EditorControl": ["openDocument", "getCurrentRenderedAreaImage", "waitForDocumentReady"],
    "sch_Document": ["save", "waitForAllDocsConsistent"],
    "sch_Drc": ["check"],
    "sch_ManufactureData": ["getNetlistFile"],
    "sch_Netlist": ["getNetlist"],
    "sys_FileManager": ["importProjectByProjectFile"],
    "lib_Device": ["search"],
    "lib_Symbol": ["getGeometry"],
    "sch_PrimitiveComponent": ["create", "modify", "get", "getAllPinsByPrimitiveId",
                              "getAllPrimitiveId"],
    "sch_PrimitiveWire": ["create", "getAllPrimitiveId"],
    "sch_SourcePrimitiveComponent": ["add"],
    "sch_SourcePrimitiveWire": ["add"],
    "pcb_PrimitiveComponent": ["create", "modify", "getAll", "get"],
    "pcb_PrimitiveLine": ["create", "getAll", "delete"],
    "pcb_PrimitiveVia": ["create"],
    "pcb_Document": ["save", "importChanges", "getAll", "autoLayout", "autoRouting"],
    "dmt_Pcb": ["createPcb", "getPcbInfo"],
    "dmt_Board": ["createBoard"],
}

JS_CAPABILITIES = r"""
const want = __WANT__;
const out = {modules: {}, methods: {}, caps: {}};
for (const m of Object.keys(want)) {
  out.modules[m] = !!(eda && eda[m]);
  out.methods[m] = {};
  for (const fn of want[m]) {
    out.methods[m][fn] = out.modules[m] ? (typeof eda[m][fn]) : "no_module";
  }
}
const has = (m, fn) => !!(eda && eda[m] && typeof eda[m][fn] === "function");
out.caps.canvas_api = has("sch_PrimitiveComponent", "create") && has("sch_PrimitiveWire", "create");
out.caps.pcb_canvas_api = has("pcb_PrimitiveComponent", "create") && has("pcb_PrimitiveLine", "create") && has("pcb_PrimitiveVia", "create") && has("pcb_Document", "save");
out.caps.pcb_import_changes = has("pcb_Document", "importChanges");
out.caps.pcb_create = has("dmt_Pcb", "createPcb");
out.caps.jlc_auto = has("pcb_Document", "autoLayout") && has("pcb_Document", "autoRouting");
out.caps.source_api = has("sch_SourcePrimitiveComponent", "add") && has("sch_SourcePrimitiveWire", "add");
out.caps.component_pins = has("sch_PrimitiveComponent", "getAllPinsByPrimitiveId");
out.caps.save = has("sch_Document", "save");
out.caps.waitForAllDocsConsistent = has("sch_Document", "waitForAllDocsConsistent");
out.caps.netlist = has("sch_ManufactureData", "getNetlistFile");
out.caps.netlist_legacy = has("sch_Netlist", "getNetlist");
out.caps.drc = has("sch_Drc", "check");
out.caps.import = has("sys_FileManager", "importProjectByProjectFile");
out.caps.project_create = has("dmt_Project", "createProject");
out.caps.open_document = has("dmt_EditorControl", "openDocument");
out.caps.waitForReady = has("dmt_Project", "waitForReady");
out.caps.waitForDocumentReady = has("dmt_EditorControl", "waitForDocumentReady");
out.caps.lib_geometry = has("lib_Symbol", "getGeometry");
return out;
"""

JS_PROJECT = r"""
const out = {errors: []};
const grab = async (label, fn) => {
  try { return await fn(); } catch (e) { out.errors.push(label + ": " + String(e)); return null; }
};
out.project = await grab("project", () => eda.dmt_Project.getCurrentProjectInfo());
out.boards = await grab("boards", () => eda.dmt_Board.getAllBoardsInfo());
out.schematics = await grab("schematics", () => eda.dmt_Schematic.getAllSchematicsInfo());
out.pages = await grab("pages", () => eda.dmt_Schematic.getAllSchematicPagesInfo());
out.pcbs = await grab("pcbs", () => eda.dmt_Pcb.getAllPcbsInfo());
out.document = await grab("document", () => eda.dmt_SelectControl.getCurrentDocumentInfo());
return out;
"""

JS_CURRENT_PROJECT = r"""
try {
  const p = await eda.dmt_Project.getCurrentProjectInfo();
  let d = null;
  try { d = await eda.dmt_SelectControl.getCurrentDocumentInfo(); } catch (e) {}
  return {uuid: p ? p.uuid : null, friendlyName: p ? (p.friendlyName || p.name) : null,
          name: p ? p.name : null, teamUuid: p ? p.teamUuid : null,
          document: d ? {uuid: d.uuid, documentType: d.documentType, tabId: d.tabId} : null};
} catch (e) { return {error: String(e)}; }
"""

JS_SEARCH = r"""
const items = __ITEMS__;
const out = {};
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
for (const it of items) {
  const key = norm(it.mpn);
  try {
    const hits = (await eda.lib_Device.search(it.mpn)) || [];
    const ranked = hits.map(h => ({h: h, s: score(h, key)})).filter(x => x.s >= 2)
                       .sort((a, b) => b.s - a.s);
    if (!ranked.length) {
      out[it.ref] = {found: false, error: "device_not_found",
                     candidates: hits.slice(0, 3).map(h => h.name)};
      continue;
    }
    const d = ranked[0].h;
    out[it.ref] = {
      found: true, score: ranked[0].s,
      device: {name: d.name, uuid: d.uuid, libraryUuid: d.libraryUuid,
               symbolUuid: d.symbolUuid || (d.symbol && d.symbol.uuid) || null,
               symbolName: d.symbolName || (d.symbol && d.symbol.name) || null,
               footprintUuid: d.footprintUuid || (d.footprint && d.footprint.uuid) || null,
               footprintName: d.footprintName || (d.footprint && d.footprint.name) || null,
               supplierId: d.supplierId || null,
               manufacturerId: d.manufacturerId || null}
    };
  } catch (e) {
    out[it.ref] = {found: false, error: "search_error: " + String(e)};
  }
}
return out;
"""

JS_CREATE_PROJECT = r"""
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const out = {attempts: []};
const friendly = __FRIENDLY__;
const projectName = __PROJECT_NAME__;
const team = __TEAM__;
const desc = __DESC__;
const tryCreate = async (label, useTeam) => {
  try {
    const uuid = await eda.dmt_Project.createProject(
      friendly, projectName, useTeam ? team : undefined, undefined, desc
    );
    out.attempts.push({label: label, uuid: uuid || null});
    return uuid || null;
  } catch (e) {
    out.attempts.push({label: label, error: String(e)});
    return null;
  }
};
if (team) {
  out.projectUuid = await tryCreate("with_team", true);
}
if (!out.projectUuid) {
  out.projectUuid = await tryCreate("default_team", false);
}
if (!out.projectUuid) {
  try {
    out.projectUuid = await eda.dmt_Project.createProject(friendly);
    out.attempts.push({label: "minimal", uuid: out.projectUuid || null});
  } catch (e) {
    out.attempts.push({label: "minimal", error: String(e)});
  }
}
if (!out.projectUuid) { out.error = "createProject_returned_undefined"; return out; }
try { out.opened = await eda.dmt_Project.openProject(out.projectUuid); }
catch (e) { out.opened_error = String(e); }
await sleep(1500);
try { out.schematicUuid = await eda.dmt_Schematic.createSchematic(); }
catch (e) { out.schematic_error = String(e); }
if (!out.schematicUuid) { out.error = "createSchematic_returned_undefined"; return out; }
await sleep(1500);
try { out.schematic = await eda.dmt_Schematic.getSchematicInfo(out.schematicUuid); }
catch (e) { out.schematic_info_error = String(e); }
out.pages = ((out.schematic && out.schematic.page) || []).map(p => ({uuid: p.uuid, name: p.name}));
try { out.project = await eda.dmt_Project.getCurrentProjectInfo(); }
catch (e) { out.project_error = String(e); }
return out;
"""

JS_CREATE_PAGE = r"""
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const out = {};
try { out.page = await eda.dmt_Schematic.createSchematicPage(__SCH__); }
catch (e) { out.error = String(e); }
await sleep(800);
try { out.schematic = await eda.dmt_Schematic.getSchematicInfo(__SCH__); }
catch (e) { out.info_error = String(e); }
return out;
"""

JS_OPEN_PAGE = r"""
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const out = {};
try { out.tabId = await eda.dmt_EditorControl.openDocument(__PAGE__); }
catch (e) { out.error = String(e); }
await sleep(__WAIT__);
try { out.document = await eda.dmt_SelectControl.getCurrentDocumentInfo(); }
catch (e) { out.doc_error = String(e); }
out.ok = !!(out.document && String(out.document.uuid) === __PAGE__
            && Number(out.document.documentType) === 1);
return out;
"""

JS_PLACE = r"""
const items = __ITEMS__;
const results = [];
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
for (const it of items) {
  const key = norm(it.mpn);
  let hits = [];
  try { hits = (await eda.lib_Device.search(it.mpn)) || []; }
  catch (e) { results.push({ref: it.ref, ok: false, error: "search_error: " + String(e)}); continue; }
  const ranked = hits.map(h => ({h: h, s: score(h, key)})).filter(x => x.s >= 2)
                     .sort((a, b) => b.s - a.s);
  if (!ranked.length) {
    results.push({ref: it.ref, ok: false, error: "device_not_found",
                  mpn: it.mpn, value: it.value || "", footprint: it.footprint || "",
                  candidates: hits.slice(0, 3).map(h => h.name)});
    continue;
  }
  const dev = ranked[0].h;
  let comp = null;
  try {
    // 文档层签名是 {libraryUuid, uuid}；实测 V3.2.186 整个 search item 也能跑，
    // 但这里显式只传契约字段，避免版本差异把无关字段当参数解析。
    comp = await eda.sch_PrimitiveComponent.create(
      {libraryUuid: dev.libraryUuid, uuid: dev.uuid},
      it.x, it.y, undefined, 0, false, true, true
    );
  }
  catch (e) {
    results.push({ref: it.ref, ok: false, error: "create_error: " + String(e),
                  device: dev.name});
    continue;
  }
  if (!comp) {
    results.push({ref: it.ref, ok: false, error: "create_returned_undefined",
                  device: dev.name, mpn: it.mpn,
                  candidates: hits.slice(0, 3).map(h => h.name)});
    continue;
  }
  const id = comp.getState_PrimitiveId();
  let modifyError = null;
  try {
    const props = {MPN: it.mpn, Value: it.value || ""};
    if (it.footprint) props["Footprint"] = it.footprint;
    await eda.sch_PrimitiveComponent.modify(id, {
      designator: it.ref, addIntoBom: true, addIntoPcb: true, otherProperty: props
    });
  } catch (e) { modifyError = String(e); }
  let pins = [];
  try {
    const raw = (await eda.sch_PrimitiveComponent.getAllPinsByPrimitiveId(id)) || [];
    pins = raw.map(p => ({number: p.getState_PinNumber(), name: p.getState_PinName(),
                          x: p.getState_X(), y: p.getState_Y()}));
  } catch (e) {
    modifyError = (modifyError ? modifyError + "; " : "") + "pins_error: " + String(e);
  }
  results.push({
    ref: it.ref, ok: true, primitive_id: id, x: it.x, y: it.y,
    designator: comp.getState_Designator(), device: dev.name,
    device_uuid: dev.uuid, library_uuid: dev.libraryUuid,
    symbol_uuid: dev.symbolUuid || (dev.symbol && dev.symbol.uuid) || null,
    footprint_uuid: dev.footprintUuid || (dev.footprint && dev.footprint.uuid) || null,
    pins: pins, modify_error: modifyError
  });
}
return {results: results};
"""

JS_RECONCILE = r"""
const ids = (await eda.sch_PrimitiveComponent.getAllPrimitiveId()) || [];
const out = {components: [], errors: []};
for (const id of ids) {
  try {
    const c = await eda.sch_PrimitiveComponent.get(id);
    if (!c) continue;
    const pins = (await eda.sch_PrimitiveComponent.getAllPinsByPrimitiveId(id)) || [];
    out.components.push({
      ref: c.getState_Designator(), designator: c.getState_Designator(),
      primitive_id: id, x: c.getState_X(), y: c.getState_Y(),
      device: c.getState_Name(),
      pins: pins.map(p => ({number: p.getState_PinNumber(), name: p.getState_PinName(),
                            x: p.getState_X(), y: p.getState_Y()}))
    });
  } catch (e) { out.errors.push(String(e)); }
}
return out;
"""

JS_WIRE = r"""
const items = __ITEMS__;
const out = {created: [], failed: []};
for (const it of items) {
  const len = it.len;
  let line;
  if (it.axis === "y") {
    line = [it.x, it.y, it.x, it.y + (it.dir < 0 ? -len : len)];
  } else {
    line = [it.x, it.y, it.x + (it.dir < 0 ? -len : len), it.y];
  }
  try {
    const wire = await eda.sch_PrimitiveWire.create(line, it.net);
    if (!wire) {
      out.failed.push({net: it.net, x: it.x, y: it.y, error: "create_returned_undefined"});
      continue;
    }
    out.created.push({net: wire.getState_Net(), id: wire.getState_PrimitiveId(),
                      line: wire.getState_Line()});
  } catch (e) {
    out.failed.push({net: it.net, x: it.x, y: it.y, error: String(e)});
  }
}
return out;
"""

JS_OPEN_DOC = r"""
const out = {};
try {
  out.tabId = await eda.dmt_EditorControl.openDocument(__PAGE__);
  await new Promise(r => setTimeout(r, 600));
  out.doc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
  out.ok = !!(out.doc && String(out.doc.uuid) === __PAGE__);
} catch (e) { out.error = String(e); }
return out;
"""

JS_SAVE = r"""
const out = {saved: null};
try { out.saved = await eda.sch_Document.save(); }
catch (e) { out.error = String(e); }
return out;
"""

JS_EVIDENCE = r"""
const out = {netlist: null, netlist_error: null, drc: null, drc_error: null,
             netlist_source: null};
const name = __NAME__;
try {
  const f = await eda.sch_ManufactureData.getNetlistFile(name, undefined);
  if (f) {
    let text = "";
    if (typeof f.text === "function") text = await f.text();
    else if (typeof f.name === "string") text = String(f);
    out.netlist = {name: f.name, size: f.size,
                   text: String(text || "").slice(0, __MAXLEN__)};
    out.netlist_source = "sch_ManufactureData.getNetlistFile";
  }
} catch (e) { out.netlist_error = String(e); }
if (!out.netlist) {
  try {
    const text = await eda.sch_Netlist.getNetlist();
    out.netlist = {name: name + ".net", size: (text || "").length,
                   text: String(text || "").slice(0, __MAXLEN__)};
    out.netlist_source = "sch_Netlist.getNetlist";
  } catch (e) {
    out.netlist_error = (out.netlist_error ? out.netlist_error + "; " : "") + String(e);
  }
}
try { out.drc = await eda.sch_Drc.check(true, false, true); }
catch (e) {
  out.drc_error = String(e);
  try { out.drc_bool = await eda.sch_Drc.check(true, false, false); }
  catch (e2) { out.drc_error += "; " + String(e2); }
}
return out;
"""

JS_IMPORT = r"""
const out = {ok: false, error: null};
try {
  const bin = atob(__B64__);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  const file = new File([bytes], __FILENAME__, {type: "application/zip"});
  const team = __TEAM__ || undefined;
  const saveTo = {
    operation: "New Project",
    newProjectOwnerTeamUuid: team,
    newProjectFriendlyName: __NAME__
  };
  const imported = await eda.sys_FileManager.importProjectByProjectFile(
    file, __TYPE__, undefined, saveTo
  );
  out.project = imported || null;
  if (imported && imported.uuid) {
    out.opened = await eda.dmt_Project.openProject(imported.uuid);
    await new Promise(r => setTimeout(r, 1500));
    out.boards = await eda.dmt_Board.getAllBoardsInfo();
    out.schematics = await eda.dmt_Schematic.getAllSchematicsInfo();
    out.pages = await eda.dmt_Schematic.getAllSchematicPagesInfo();
    out.pcbs = await eda.dmt_Pcb.getAllPcbsInfo();
    out.ok = true;
  } else {
    out.error = "importProjectByProjectFile_returned_undefined";
  }
} catch (e) { out.error = String(e); }
return out;
"""

JS_PROJECT_LIST = r"""
const out = {teams: [], projects: [], errors: []};
try { out.teams = (await eda.dmt_Team.getAllTeamsInfo()) || []; }
catch (e) { out.errors.push("teams: " + String(e)); }
for (const t of out.teams) {
  try {
    const ids = (await eda.dmt_Project.getAllProjectsUuid(t.uuid)) || [];
    for (const id of ids) {
      try {
        const info = await eda.dmt_Project.getProjectInfo(id);
        out.projects.push({uuid: id, name: (info && (info.friendlyName || info.name)) || ""});
      } catch (e) { out.errors.push("project " + id + ": " + String(e)); }
    }
  } catch (e) { out.errors.push("team " + t.uuid + ": " + String(e)); }
}
return out;
"""


# --------------------------------------------------------------------------- #
# 基础
# --------------------------------------------------------------------------- #
def _exec(code: str, timeout: float = 60.0) -> dict:
    h = bridge.find_bridge()
    if not h:
        return {"ok": False, "error": "bridge 未运行",
                "next": bridge.next_steps(bridge_found=False)}
    res = bridge.execute(h["port"], code, timeout=timeout)
    if not res.get("ok"):
        res.setdefault("port", h["port"])
        if "timed out" in str(res.get("error", "")).lower():
            res["timeout"] = True
            res.setdefault("next", [
                "桥的 /execute 固定 30s 超时；把操作拆小（本工具已按批处理）",
                "如果导入耗时超过 30s，EDA 可能仍在后台继续；用 eda project 复核",
            ])
    return res


def _render(tpl: str, **kw) -> str:
    out = tpl
    for k, v in kw.items():
        out = out.replace("__" + k.upper() + "__", json.dumps(v, ensure_ascii=False))
    return out


def _abs_project(project_dir: str | None) -> str:
    return os.path.abspath(project_dir or os.getcwd())


def _read_json_any(path: str, default=None):
    """读 JSON，容忍 PowerShell/Excel 写出的 UTF-8 BOM。"""
    for enc in ("utf-8-sig", "utf-8"):
        try:
            with open(path, encoding=enc) as f:
                return json.load(f)
        except FileNotFoundError:
            return default
        except (OSError, json.JSONDecodeError):
            continue
    return default


def _doc_info(raw) -> dict:
    if not isinstance(raw, dict):
        return {"documentType": None, "type": "none", "uuid": None, "tabId": None}
    try:
        dt = int(raw.get("documentType")) if raw.get("documentType") is not None else None
    except (TypeError, ValueError):
        dt = None
    return {"documentType": dt, "type": DOC_TYPES.get(dt, "unknown"),
            "uuid": raw.get("uuid"), "tabId": raw.get("tabId")}


def _shape_project(payload: dict) -> dict:
    payload = payload if isinstance(payload, dict) else {}
    pr = payload.get("project") or {}
    boards = payload.get("boards") or []
    schematics = payload.get("schematics") or []
    pages = payload.get("pages") or []
    pcbs = payload.get("pcbs") or []
    return {
        "project": {
            "uuid": pr.get("uuid"),
            "friendlyName": pr.get("friendlyName"),
            "name": pr.get("name"),
            "teamUuid": pr.get("teamUuid"),
            "itemType": pr.get("itemType"),
        },
        "boards": [{"name": b.get("name"), "uuid": b.get("uuid"),
                    "zIndex": b.get("zIndex"),
                    "has_schematic": bool(b.get("schematic")),
                    "has_pcb": bool(b.get("pcb"))} for b in boards if isinstance(b, dict)],
        "schematics": [{"name": s.get("name"), "uuid": s.get("uuid"),
                        "board": s.get("parentBoardName"),
                        "pages": [p.get("name") for p in (s.get("page") or [])
                                  if isinstance(p, dict)]}
                       for s in schematics if isinstance(s, dict)],
        "pages": [{"name": p.get("name"), "uuid": p.get("uuid"),
                   "schematicUuid": p.get("parentSchematicUuid")}
                  for p in pages if isinstance(p, dict)],
        "pcbs": [{"name": p.get("name"), "uuid": p.get("uuid"),
                  "board": p.get("parentBoardName")} for p in pcbs if isinstance(p, dict)],
        "currentDocument": _doc_info(payload.get("document")),
        "counts": {"boards": len(boards), "schematics": len(schematics),
                   "pages": len(pages), "pcbs": len(pcbs)},
        "errors": payload.get("errors") or [],
    }


def _capabilities() -> dict:
    res = _exec(_render(JS_CAPABILITIES, want=WANT), timeout=20)
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error"), "caps": {}, "methods": {},
                "next": res.get("next")}
    result = res.get("result") or {}
    caps = result.get("caps") or {}
    caps["backend"] = "canvas" if caps.get("canvas_api") else (
        "source" if caps.get("source_api") else "none")
    return {"ok": True, "caps": caps, "modules": result.get("modules") or {},
            "methods": result.get("methods") or {}}


def _tokens_exec(code: str, timeout: float = 30.0) -> dict:
    """执行并返回 result（失败时带错误）。"""
    res = _exec(code, timeout=timeout)
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error"), "next": res.get("next"),
                "raw": res.get("raw")}
    return {"ok": True, "result": res.get("result")}


# --------------------------------------------------------------------------- #
# 计划（纯 Python，可单测）
# --------------------------------------------------------------------------- #
def _read_components(root: str) -> tuple[list[dict], list[dict], list[str], str]:
    """读 design.json / parts.csv / netlist.json，返回 components、nets、warnings、source。"""
    warnings: list[str] = []
    design = _read_json_any(os.path.join(root, "design.json"), None)
    parts_path = os.path.join(root, "parts.csv")
    parts = {}
    if os.path.exists(parts_path):
        try:
            from .netlist import load_parts_csv
            parts = load_parts_csv(parts_path)
        except Exception as e:  # noqa: BLE001
            warnings.append(f"parts.csv 读取失败：{e}")

    comps: dict[str, dict] = {}
    pin_nets: dict[str, list[tuple[str, str]]] = {}
    sources: list[str] = []
    if isinstance(design, dict):
        sources.append("design.json")
        for c in design.get("components") or []:
            if not isinstance(c, dict):
                continue
            ref = str(c.get("ref") or c.get("designator") or "").strip()
            if not ref:
                continue
            comps[ref] = {
                "ref": ref,
                "value": str(c.get("value") or ""),
                "mpn": str(c.get("mpn") or ""),
                "footprint": str(c.get("footprint") or c.get("package") or ""),
                "datasheet": str(c.get("datasheet") or ""),
            }
            for p in c.get("pins") or []:
                if not isinstance(p, dict):
                    continue
                num = p.get("number", p.get("num"))
                net = p.get("net")
                if num is None or not net:
                    continue
                pin_nets.setdefault(str(net), []).append((ref, str(num)))
    if parts:
        sources.append("parts.csv")
        for ref, c in sorted(parts.items()):
            if ref in comps:
                comps[ref].setdefault("value", getattr(c, "value", ""))
                comps[ref]["value"] = comps[ref]["value"] or getattr(c, "value", "")
                comps[ref]["mpn"] = comps[ref]["mpn"] or getattr(c, "mpn", "")
                comps[ref]["footprint"] = comps[ref]["footprint"] or getattr(c, "footprint", "")
            else:
                comps[ref] = {"ref": ref, "value": getattr(c, "value", ""),
                              "mpn": getattr(c, "mpn", ""),
                              "footprint": getattr(c, "footprint", ""),
                              "datasheet": getattr(c, "datasheet", "")}

    # netlist.json 的网络比 design.json 的 pins 更完整时合并
    nl = _read_json_any(os.path.join(root, "netlist.json"), None)
    net_names: list[str] = []
    if isinstance(nl, dict):
        for name, nodes in (nl.get("nets") or {}).items():
            name = str(name)
            net_names.append(name)
            existing = {(str(r), str(p)) for r, p in pin_nets.get(name, [])}
            for node in nodes or []:
                if isinstance(node, (list, tuple)) and len(node) >= 2:
                    pair = (str(node[0]), str(node[1]))
                    if pair not in existing:
                        pin_nets.setdefault(name, []).append(pair)
                        existing.add(pair)
    if isinstance(design, dict):
        for n in design.get("nets") or []:
            if isinstance(n, dict):
                n = n.get("name")
            if n:
                net_names.append(str(n))

    nets = []
    seen_nets = set()
    for name in net_names:
        if name in seen_nets:
            continue
        seen_nets.add(name)
        nodes = [{"ref": r, "pin": p} for r, p in pin_nets.get(name, [])]
        nets.append({"name": name, "nodes": nodes,
                     "coords": "runtime: 放置后用 getAllPinsByPrimitiveId 读引脚坐标"})
    # design.json 里出现但 nl 没有的网络
    for name, pairs in pin_nets.items():
        if name in seen_nets:
            continue
        seen_nets.add(name)
        nets.append({"name": name,
                     "nodes": [{"ref": r, "pin": p} for r, p in pairs],
                     "coords": "runtime: 放置后用 getAllPinsByPrimitiveId 读引脚坐标"})

    for ref, c in comps.items():
        if not c.get("mpn"):
            warnings.append(f"{ref} 没有 MPN：无法在库里搜索，dry-run 会列为 missing")
    for net in nets:
        refs = {n["ref"] for n in net["nodes"]}
        for r in refs:
            if r not in comps:
                warnings.append(f"网络 {net['name']} 引用了未在 BOM 中的位号 {r}")
        if len(net["nodes"]) < 2:
            warnings.append(f"网络 {net['name']} 只有 {len(net['nodes'])} 个引脚（单点网络）")
    return list(comps.values()), nets, warnings, "+".join(sources) or "none"


def _sort_refs(ref: str):
    m = re.match(r"^([A-Za-z_]+)(\d+)$", ref)
    if m:
        return (m.group(1).upper(), int(m.group(2)), ref)
    return (ref.upper(), 10 ** 9, ref)


def plan_schematic(project_dir: str | None, *, columns: int = 5,
                   page_capacity: int = 20, x0: int = 160, y0: int = 160,
                   dx: int = 200, dy: int = 180,
                   max_components: int = 0) -> dict:
    """生成原理图落图计划（纯计算，不连 EDA）。

    * 坐标单位 0.01inch，全部是 10 的倍数（落在 10mil 栅格）；
    * 每页最多 `page_capacity` 个器件；超出自动分页；
    * 网络只给 nodes，引脚绝对坐标在写入时读（当前版本没有符号几何 API）。
    """
    root = _abs_project(project_dir)
    if not os.path.isdir(root):
        return {"ok": False, "error": f"工程目录不存在：{root}"}
    comps, nets, warnings, source = _read_components(root)
    if not comps:
        return {"ok": False, "schema": SCHEMA,
                "error": "缺 design.json / parts.csv：没有可放置的器件",
                "next": ["先跑 `python -m pcbforge board <proj>` 生成 design.json，"
                         "或填 parts.csv"],
                "project": root}
    comps.sort(key=lambda c: _sort_refs(c["ref"]))
    if max_components and max_components > 0:
        dropped = comps[max_components:]
        comps = comps[:max_components]
        if dropped:
            warnings.append(f"--max-components={max_components}：跳过 "
                            f"{len(dropped)} 个器件（{', '.join(c['ref'] for c in dropped[:8])}）")
    columns = max(1, int(columns or 1))
    page_capacity = max(1, int(page_capacity or 1))
    pages_needed = (len(comps) + page_capacity - 1) // page_capacity
    planned = []
    pages: dict[int, list[str]] = {}
    for i, c in enumerate(comps):
        page = i // page_capacity
        pos = i % page_capacity
        col = pos % columns
        row = pos // columns
        item = dict(c)
        item.update({"page": page, "x": int(x0 + col * dx), "y": int(y0 + row * dy),
                     "columns": columns})
        planned.append(item)
        pages.setdefault(page, []).append(c["ref"])
    # 网络只保留与计划内器件相关的 node
    planned_refs = {c["ref"] for c in planned}
    planned_nets = []
    for net in nets:
        nodes = [n for n in net["nodes"] if n["ref"] in planned_refs]
        planned_nets.append({"name": net["name"], "nodes": nodes,
                             "coords": net["coords"],
                             "wire_count": len(nodes)})
    with_pins = {n["ref"] for net in planned_nets for n in net["nodes"]}
    unresolved = [c["ref"] for c in planned if c["ref"] not in with_pins]
    return {
        "ok": True,
        "schema": SCHEMA,
        "card": "plan",
        "project": root,
        "name": os.path.basename(root.rstrip("\\/")),
        "source": source,
        "units": SCHEMATIC_UNIT,
        "layout": {"columns": columns, "page_capacity": page_capacity,
                   "x0": x0, "y0": y0, "dx": dx, "dy": dy,
                   "pages_needed": pages_needed},
        "counts": {"components": len(planned), "nets": len(planned_nets),
                   "pins": sum(len(n["nodes"]) for n in planned_nets),
                   "pages": pages_needed},
        "pages": [{"index": i, "components": pages.get(i, [])}
                  for i in range(pages_needed)],
        "components": planned,
        "nets": planned_nets,
        "missing_mpn": [c["ref"] for c in planned if not c.get("mpn")],
        "unresolved": unresolved,
        "warnings": warnings,
        "write": "默认 dry-run；确认后加 --yes（会新建 EDA 工程，不写当前工程）",
    }


# --------------------------------------------------------------------------- #
# 库搜索 / 状态 / 工程
# --------------------------------------------------------------------------- #
def _search_batch(items: list[dict]) -> dict:
    res = _tokens_exec(_render(JS_SEARCH, items=items), timeout=25.0)
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error"), "found": {}, "missing": []}
    return {"ok": True, "found": res.get("result") or {}, "missing": []}


def _probe_devices(components: list[dict], chunk: int = 4) -> dict:
    """只读：按 MPN 在库里搜索，列出找到/找不到的器件。"""
    todo = [c for c in components if c.get("mpn")]
    found: dict[str, dict] = {}
    missing: list[dict] = []
    errors: list[str] = []
    for i in range(0, len(todo), chunk):
        batch = todo[i:i + chunk]
        res = _search_batch([{"ref": c["ref"], "mpn": c["mpn"]} for c in batch])
        if not res.get("ok"):
            errors.append(str(res.get("error")))
            missing.extend({"ref": c["ref"], "mpn": c["mpn"],
                            "error": "search_not_run"} for c in batch)
            continue
        payload = res.get("found") or {}
        for c in batch:
            item = payload.get(c["ref"]) or {}
            if item.get("found"):
                found[c["ref"]] = item.get("device") or {}
            else:
                missing.append({"ref": c["ref"], "mpn": c["mpn"],
                                "error": item.get("error") or "device_not_found",
                                "candidates": item.get("candidates") or []})
    return {"ok": not errors, "found": found, "missing": missing,
            "errors": errors, "searched": len(todo)}


def _current_project() -> dict:
    res = _tokens_exec(JS_CURRENT_PROJECT, timeout=20)
    return res.get("result") if res.get("ok") else {"error": res.get("error")}


def project_summary(project_dir: str | None = None) -> dict:
    """只读当前 EDA 工程：工程/Board/Schematic/PCB/Page/当前文档。"""
    ens = bridge.ensure(project=project_dir)
    if not ens.get("ready"):
        return {"ok": False, "bridge": ens.get("bridge"), "error": ens.get("error"),
                "next": ens.get("next")}
    res = _tokens_exec(JS_PROJECT, timeout=30)
    if not res.get("ok"):
        return {"ok": False, "bridge": ens.get("bridge"), "error": res.get("error"),
                "next": res.get("next") or bridge.next_steps(bridge_found=True)}
    shaped = _shape_project(res.get("result") or {})
    shaped.update({"ok": bool(shaped["project"].get("uuid")),
                   "bridge": ens.get("bridge"), "units": SCHEMATIC_UNIT})
    if not shaped["ok"]:
        shaped["error"] = "当前没有打开的 EDA 工程（先打开工程/图页）"
        shaped["next"] = bridge.next_steps(bridge_found=True)
    return shaped


def status(project_dir: str | None = None, launch_eda: bool = False) -> dict:
    """联调状态：bridge + EDA + 能力矩阵 + 当前工程；bridge 没起会自动拉起。"""
    ens = bridge.ensure(project=project_dir, launch_eda=launch_eda)
    out = {
        "ok": bool(ens.get("ready")),
        "ready": bool(ens.get("ready")),
        "bridge": ens.get("bridge"),
        "started": ens.get("started"),
        "server": ens.get("server"),
        "node": ens.get("node"),
        "log": ens.get("log"),
        "windows": ens.get("windows") or [],
        "next": ens.get("next") or [],
    }
    if ens.get("launch_eda"):
        out["launch_eda"] = ens["launch_eda"]
    if not ens.get("ready"):
        out["error"] = ens.get("error") or "EDA 未连接"
        out["hint"] = "bridge 已就绪但 EDA 没连上：打开桌面版 EDA、装 Run API Gateway、勾选允许外部交互"
        return out
    caps = _capabilities()
    out["capabilities"] = caps.get("caps") or {}
    out["capability_error"] = caps.get("error")
    unsupported = []
    caps_map = out["capabilities"]
    if not caps_map.get("source_api"):
        unsupported.append(
            "sch_SourcePrimitiveComponent / sch_SourcePrimitiveWire 不存在于当前版本"
            "（文档标注 ADD since EDA v4.1.83）；落图改用 canvas API，必须打开图页")
    if not caps_map.get("waitForAllDocsConsistent"):
        unsupported.append("sch_Document.waitForAllDocsConsistent 不存在（文档中查无此 API）")
    if not caps_map.get("waitForReady"):
        unsupported.append("dmt_Project.waitForReady 不存在；工程树同步用轮询/固定等待")
    if not caps_map.get("waitForDocumentReady"):
        unsupported.append("dmt_EditorControl.waitForDocumentReady 不存在；打开图页用 poll")
    if not caps_map.get("lib_geometry"):
        unsupported.append("LIB_Symbol.getGeometry 不存在；引脚坐标在放置后读取")
    out["unsupported"] = unsupported
    proj = project_summary(project_dir)
    out["project"] = proj if proj.get("ok") else None
    out["project_error"] = None if proj.get("ok") else proj.get("error")
    if not proj.get("ok"):
        out["next"] = out["next"] + (proj.get("next") or [])
    out["ok"] = bool(out["ready"] and caps_map.get("canvas_api"))
    if not caps_map.get("canvas_api") and not caps_map.get("source_api"):
        out["error"] = "当前 EDA 既没有 canvas 也没有 Source 写入 API，无法落图"
    return out


def ensure(project_dir: str | None = None, launch_eda: bool = False) -> dict:
    """确保 bridge + EDA 可用，并返回能力矩阵（不写 EDA）。"""
    ens = bridge.ensure(project=project_dir, launch_eda=launch_eda)
    out = dict(ens)
    out["ok"] = bool(ens.get("ready"))
    if out["ok"]:
        caps = _capabilities()
        out["capabilities"] = caps.get("caps") or {}
        out["capability_error"] = caps.get("error")
    return out


# --------------------------------------------------------------------------- #
# 原理图写入
# --------------------------------------------------------------------------- #
def _open_page(page_uuid: str, attempts: int = 10) -> dict:
    last = {}
    for _ in range(max(1, attempts)):
        res = _tokens_exec(_render(JS_OPEN_PAGE, page=page_uuid, wait=700), timeout=30)
        if not res.get("ok"):
            last = res
            time.sleep(0.6)
            continue
        result = res.get("result") or {}
        last = result
        if result.get("ok"):
            return {"ok": True, "result": result}
        time.sleep(0.7)
    return {"ok": False, "error": "openDocument 后当前图页没有切换成功",
            "detail": last, "needs_probe": True}


def _place_batch(items: list[dict]) -> dict:
    res = _tokens_exec(_render(JS_PLACE, items=items), timeout=60)
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error"), "results": [],
                "next": res.get("next")}
    result = res.get("result") or {}
    return {"ok": True, "results": result.get("results") or []}


def _reconcile_page(planned_on_page: list[dict]) -> dict:
    """批次超时/半成功后的对账：读当前页已有器件，按位号或锚点坐标认领。

    这样「create 成功但回包超时」不会当成失败重放，避免重复放件（幂等）。
    """
    res = _tokens_exec(JS_RECONCILE, timeout=40)
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error"), "components": {}}
    comps = (res.get("result") or {}).get("components") or []
    found: dict[str, dict] = {}
    used: set[str] = set()
    for plan in planned_on_page:
        hit = next((c for c in comps if str(c.get("ref")) == plan["ref"]
                    and str(c.get("primitive_id")) not in used), None)
        if hit is None:
            try:
                px, py = float(plan["x"]), float(plan["y"])
            except (TypeError, ValueError):
                px = py = None
            if px is not None:
                cands = []
                for c in comps:
                    if str(c.get("primitive_id")) in used:
                        continue
                    try:
                        d = abs(float(c.get("x")) - px) + abs(float(c.get("y")) - py)
                    except (TypeError, ValueError):
                        continue
                    if d <= 1.0:
                        cands.append((d, c))
                if cands:
                    hit = sorted(cands, key=lambda x: x[0])[0][1]
        if hit is not None:
            found[plan["ref"]] = hit
            used.add(str(hit.get("primitive_id")))
    return {"ok": True, "components": found, "raw_count": len(comps)}


def _wire_batch(items: list[dict]) -> dict:
    res = _tokens_exec(_render(JS_WIRE, items=items), timeout=45)
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error"), "created": [], "failed": []}
    result = res.get("result") or {}
    return {"ok": True, "created": result.get("created") or [],
            "failed": result.get("failed") or []}


def _save_doc() -> dict:
    res = _tokens_exec(JS_SAVE, timeout=30)
    return res.get("result") if res.get("ok") else {"error": res.get("error")}


def _restore_focus(orig: dict | None) -> dict | None:
    """落图后把用户原来的工程/图页重新打开（只打开，不保存、不写）。"""
    if not orig or not orig.get("uuid"):
        return None
    rr = _tokens_exec(_render(JS_OPEN_PROJECT, project=orig["uuid"]), timeout=30)
    out = {"ok": bool(rr.get("ok")) and bool((rr.get("result") or {}).get("opened")),
           "projectUuid": orig["uuid"], "detail": rr.get("result") or rr.get("error")}
    doc_uuid = (orig.get("document") or {}).get("uuid")
    if out["ok"] and doc_uuid and str(doc_uuid) != "0":
        od = _tokens_exec(_render(JS_OPEN_DOC, page=doc_uuid), timeout=30)
        out["document"] = {"uuid": doc_uuid,
                           "reopened": bool((od.get("result") or {}).get("ok")),
                           "error": None if od.get("ok") else od.get("error")}
    return out


def _evidence(name: str, max_len: int = 12000) -> dict:
    res = _tokens_exec(_render(JS_EVIDENCE, name=name, maxlen=max_len), timeout=45)
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error")}
    return {"ok": True, **(res.get("result") or {})}


def _summarize_netlist(netlist: dict | None, expected: list[str],
                       source: str | None = None) -> dict:
    if not netlist:
        return {"ok": False, "error": "没有网表证据"}
    text = str(netlist.get("text") or "")
    found = [n for n in expected if n and n in text]
    missing = [n for n in expected if n and n not in text]
    return {"ok": bool(text), "file": netlist.get("name"),
            "source": source or netlist.get("source") or "unknown",
            "chars": len(text), "head": text[:1200],
            "expected_nets": len(expected), "expected_found": found[:40],
            "expected_missing": missing[:40]}


def _summarize_drc(drc) -> dict:
    if isinstance(drc, list):
        groups = len(drc)
        items = 0
        for g in drc:
            if isinstance(g, list):
                items += len(g)
            elif isinstance(g, dict):
                items += len(g.get("errors") or g.get("items") or []) or 1
            else:
                items += 1
        return {"mode": "verbose", "groups": groups, "items": items, "raw_head": drc[:2]}
    if isinstance(drc, bool):
        return {"mode": "boolean", "passed": drc}
    return {"mode": "unknown", "raw": str(drc)[:400]}


def schematic(project_dir: str | None, *, yes: bool = False, name: str = "",
              stub: int = 1, max_components: int = 0,
              launch_eda: bool = False, reuse_current: bool = False) -> dict:
    """原理图落图：默认 dry-run；yes=True 时新建 EDA 工程并真实放置器件/网络短线。"""
    plan = plan_schematic(project_dir, max_components=max_components)
    if not plan.get("ok"):
        return plan
    root = plan["project"]
    checks_dir = os.path.join(root, "checks")
    os.makedirs(checks_dir, exist_ok=True)

    if not yes:
        probe = _probe_devices(plan["components"])
        out = {
            "ok": True,
            "schema": SCHEMA,
            "dry_run": True,
            "yes_required": True,
            "plan": plan,
            "devices": {"ok": probe.get("ok"), "found": probe.get("found"),
                        "missing": probe.get("missing"),
                        "errors": probe.get("errors"),
                        "searched": probe.get("searched")},
            "next": ["核对 missing 列表；确认后加 --yes 写入新 EDA 工程",
                     "写入会用 canvas API 打开新工程图页，不会动当前工程"],
            "unsupported": _unsupported_from_caps(),
        }
        util.write_json(os.path.join(checks_dir, "eda-plan.json"), out)
        return out

    ens = bridge.ensure(project=root, launch_eda=launch_eda)
    if not ens.get("ready"):
        return {"ok": False, "schema": SCHEMA, "error": ens.get("error") or "EDA 未连接",
                "bridge": ens.get("bridge"), "next": ens.get("next"),
                "plan": plan}
    caps = _capabilities()
    caps_map = caps.get("caps") or {}
    if not caps_map.get("canvas_api"):
        return {
            "ok": False, "schema": SCHEMA, "needs_probe": True,
            "error": "当前 EDA 没有 sch_PrimitiveComponent.create / sch_PrimitiveWire.create；"
                     "Source API 也不可用，不能落图",
            "capabilities": caps_map, "next": ["升级嘉立创EDA专业版到支持 Source API 的版本",
                                               "或在支持的版本上用 sch_SourcePrimitiveComponent.add"],
            "plan": plan,
        }
    if not caps_map.get("save"):
        return {"ok": False, "schema": SCHEMA, "needs_probe": True,
                "error": "当前 EDA 没有 sch_Document.save，无法落盘", "capabilities": caps_map}

    orig = _current_project()
    orig_uuid = orig.get("uuid") if isinstance(orig, dict) else None
    team = (orig or {}).get("teamUuid") or ""
    stamp = util.stamp()
    proj_name = plan["name"]
    friendly = (name or f"PCBForge-{proj_name}-{stamp}")[:80]
    ascii_proj = re.sub(r"[^A-Za-z0-9-]+", "-", proj_name).strip("-") or "schematic"
    project_name = f"PCBForge-{ascii_proj}-{stamp}"[:80]

    creation = "createProject"
    fallback = None
    project_uuid = None
    schematic_uuid = None
    pages: list[dict] = []
    c: dict = {}
    created = None
    # 复用当前 JLC 工程：不新建工程、不做 createProject/import 重试，直接往当前原理图写。
    if reuse_current and orig_uuid:
        cur = project_summary(root)
        sch_list = cur.get("schematics") or []
        if cur.get("ok") and sch_list:
            s0 = sch_list[0] or {}
            project_uuid = orig_uuid
            schematic_uuid = s0.get("uuid")
            pages = list(s0.get("pages") or [])
            creation = "reuse_current"
            c = {"projectUuid": project_uuid, "schematicUuid": schematic_uuid,
                 "schematic": {"uuid": schematic_uuid, "name": s0.get("name"), "pages": pages},
                 "reused": True}
            created = {"ok": True, "result": c}
    if not project_uuid or not schematic_uuid:
        created = _tokens_exec(_render(
            JS_CREATE_PROJECT, friendly=friendly, project_name=project_name,
            team=team, desc=f"PCB Forge 落图：{proj_name} {stamp}"), timeout=90)
        if not created.get("ok"):
            return {"ok": False, "schema": SCHEMA, "error": created.get("error"),
                    "needs_probe": True, "next": created.get("next"),
                    "phase": "create_project"}
        c = created.get("result") or {}
        project_uuid = c.get("projectUuid")
        schematic_uuid = c.get("schematicUuid")
        pages = list(c.get("pages") or [])
    if not project_uuid or not schematic_uuid:
        # 全离线模式实测 createProject 返回 undefined（不抛错）；用最小 KiCad 工程导入
        # 新建一个空白工程，这是 EDA 自带的导入路径，不会动任何已有工程。
        if caps_map.get("import"):
            fallback = _import_minimal_project(friendly, project_name, team)
            if fallback.get("ok"):
                project_uuid = (fallback.get("project") or {}).get("uuid")
                schematic_uuid = fallback.get("schematic_uuid")
                pages = fallback.get("pages") or []
                creation = "import_minimal_kicad"
        if not project_uuid or not schematic_uuid:
            return {
                "ok": False, "schema": SCHEMA, "phase": "create_project",
                "error": c.get("error") or "新建工程/原理图失败",
                "detail": {"create_project": c,
                           "fallback_import": fallback,
                           "createProject_returned_undefined":
                               "全离线模式实测：createProject 返回 undefined 且不抛错；"
                               "如果 import 也不可用，需要在客户端里手动新建工程"},
                "needs_probe": True,
                "next": ["确认 EDA 处于允许创建工程的模式（在线/半离线）",
                         "或在 EDA 里手动新建一个空工程后，把 --name 指向它",
                         "查看 EDA 弹出的对话框（如果有）"],
            }
    pages_needed = int(plan["layout"]["pages_needed"] or 1)
    schematic_name = (c.get("schematic") or {}).get("name")
    if not schematic_name and fallback:
        for s in (fallback.get("raw") or {}).get("schematics") or []:
            if isinstance(s, dict) and s.get("name"):
                schematic_name = s["name"]
                break
    page_errors = []
    if len(pages) < pages_needed:
        pages, page_errors = _create_pages(schematic_uuid, pages, pages_needed)
    if len(pages) < pages_needed:
        return {"ok": False, "schema": SCHEMA, "phase": "create_pages",
                "error": f"只创建了 {len(pages)}/{pages_needed} 个图页",
                "detail": {"project": project_uuid, "schematic": schematic_uuid,
                           "pages": pages, "errors": page_errors},
                "needs_probe": True}

    placed: list[dict] = []
    failures: list[dict] = []
    missing_pins: list[dict] = []
    wire_created: list[dict] = []
    wire_failed: list[dict] = []
    page_report = []
    by_ref = {comp["ref"]: comp for comp in plan["components"]}

    for page_idx, page in enumerate(pages[:pages_needed]):
        opened = _open_page(page.get("uuid"))
        if not opened.get("ok"):
            return {"ok": False, "schema": SCHEMA, "phase": "open_page",
                    "error": f"打不开图页 {page.get('uuid')}", "detail": opened,
                    "needs_probe": True,
                    "eda_project": {"uuid": project_uuid, "friendlyName": friendly}}
        comps_on_page = [x for x in plan["components"] if x["page"] == page_idx]
        page_placed, page_failed = [], []
        for i in range(0, len(comps_on_page), 4):
            batch = comps_on_page[i:i + 4]
            res = _place_batch(batch)
            if not res.get("ok"):
                page_failed.extend({"ref": b["ref"], "error": res.get("error"),
                                    "next": res.get("next"),
                                    "timeout": bool(res.get("timeout"))} for b in batch)
                continue
            for item in res.get("results") or []:
                if item.get("ok"):
                    page_placed.append(item)
                else:
                    page_failed.append(item)
        # 对账：批次超时可能「已放置但没回包」，按位号/锚点认领，避免重复放件
        recon = _reconcile_page(comps_on_page)
        if recon.get("ok"):
            have = recon.get("components") or {}
            page_placed = [have[ref] for ref in
                           [x["ref"] for x in comps_on_page] if ref in have]
            page_failed = [f for f in page_failed if f.get("ref") not in have]
            for comp in comps_on_page:
                if comp["ref"] not in have and not any(
                        f.get("ref") == comp["ref"] for f in page_failed):
                    page_failed.append({"ref": comp["ref"],
                                        "error": "not_found_after_reconcile"})
        # 网络短线
        wires: list[dict] = []
        for net in plan["nets"]:
            for node in net["nodes"]:
                comp = by_ref.get(node["ref"])
                if not comp or comp["page"] != page_idx:
                    continue
                placed_item = next((p for p in page_placed if p["ref"] == node["ref"]), None)
                if not placed_item:
                    missing_pins.append({"net": net["name"], **node,
                                         "error": "component_not_placed"})
                    continue
                pin = next((p for p in placed_item.get("pins") or []
                            if str(p.get("number")) == str(node["pin"])), None)
                if not pin:
                    missing_pins.append({"net": net["name"], **node,
                                         "error": "pin_not_found",
                                         "available": [p.get("number") for p in
                                                       (placed_item.get("pins") or [])][:20]})
                    continue
                axis, direction = _wire_direction(pin, placed_item)
                wires.append({"net": net["name"], "x": pin.get("x"), "y": pin.get("y"),
                              "axis": axis, "dir": direction,
                              "len": max(1, int(stub or 1))})
        # 去重（同 net 同坐标）
        seen = set()
        deduped = []
        for w in wires:
            key = (w["net"], round(float(w["x"]), 3), round(float(w["y"]), 3))
            if key in seen:
                continue
            seen.add(key)
            deduped.append(w)
        page_wire_created = 0
        page_wire_created_items: list[dict] = []
        page_wire_failed: list[dict] = []
        for i in range(0, len(deduped), 25):
            wr = _wire_batch(deduped[i:i + 25])
            if not wr.get("ok"):
                page_wire_failed.extend({"error": wr.get("error"),
                                         "items": deduped[i:i + 25]})
                continue
            created_items = wr.get("created") or []
            page_wire_created += len(created_items)
            page_wire_created_items.extend([{**x, "page": page_idx} for x in created_items
                                            if isinstance(x, dict)])
            page_wire_failed.extend(wr.get("failed") or [])
        wire_created.extend(page_wire_created_items)
        wire_failed.extend(page_wire_failed)
        saved = _save_doc()
        placed.extend(page_placed)
        failures.extend(page_failed)
        page_report.append({"index": page_idx, "uuid": page.get("uuid"),
                            "components_requested": len(comps_on_page),
                            "components_placed": len(page_placed),
                            "components_failed": len(page_failed),
                            "wires_requested": len(deduped),
                            "wires_created": page_wire_created,
                            "saved": saved.get("saved"), "save_error": saved.get("error")})

    # 位号/名称回填（对账时 getState_Name 可能返回 "={Value}" 这类表达式）
    for item in placed:
        comp = by_ref.get(item.get("ref"))
        if not comp:
            continue
        item["mpn"] = comp.get("mpn")
        item["value"] = comp.get("value")
        if not item.get("device") or str(item.get("device")).startswith("="):
            item["device"] = comp.get("mpn") or comp.get("value") or ""

    # 网表/DRC 证据
    evidence = _evidence(f"{project_name}-netlist")
    netlist = _summarize_netlist(evidence.get("netlist"),
                                 [n["name"] for n in plan["nets"]],
                                 source=evidence.get("netlist_source"))
    drc_raw = evidence.get("drc")
    if drc_raw is None and "drc_bool" in evidence:
        drc_raw = evidence.get("drc_bool")
    drc = _summarize_drc(drc_raw)
    # 工程快照
    docs_res = _tokens_exec(JS_PROJECT, timeout=30)
    docs = _shape_project(docs_res.get("result") or {}) if docs_res.get("ok") else {}

    # 还原用户原来的工程焦点（只打开，不写）
    restored = _restore_focus(orig) if orig_uuid and orig_uuid != project_uuid else None

    unsupported = _unsupported_from_caps(caps_map)
    place_ok = bool(placed) and not failures
    save_summary = {
        "saved": bool(page_report) and all(bool(p.get("saved")) for p in page_report),
        "pages": [{"index": p.get("index"), "saved": p.get("saved"),
                   "error": p.get("save_error")} for p in page_report],
    }
    fallback_summary = None
    if fallback:
        fallback_summary = {
            "ok": fallback.get("ok"),
            "project_uuid": (fallback.get("project") or {}).get("uuid"),
            "schematic_uuid": fallback.get("schematic_uuid"),
            "pages": len(fallback.get("pages") or []),
            "error": fallback.get("error"),
            "note": "全离线模式 createProject 返回 undefined；改用最小 KiCad 工程导入新工程",
        }
    next_steps = (["在 EDA 里检查器件位号/引脚短线；网表 missing 的网络需要补线",
                   f"用 `python -m pcbforge eda shot <proj>` 截当前渲染区作为证据"]
                  if not place_ok else
                  ["已落图：可在 EDA 里继续画线/导入 PCB",
                   "再用 `python -m pcbforge eda shot <proj>` 留截图证据"])
    result = {
        "ok": bool(placed) and not failures and not wire_failed and bool(netlist.get("ok")),
        "schema": SCHEMA,
        "dry_run": False,
        "partial": bool(placed) and (bool(failures) or bool(wire_failed)
                                     or not netlist.get("ok")),
        "backend": "canvas",
        "units": SCHEMATIC_UNIT,
        "eda_project": {"uuid": project_uuid, "friendlyName": friendly,
                        "projectName": project_name,
                        "creation": creation,
                        "attempts": c.get("attempts"),
                        "creation_detail": fallback_summary},
        # 兼容旧调用方：project 就是新工程 uuid；详细对象在 eda_project。
        "project": project_uuid,
        "schematic": {"uuid": schematic_uuid,
                      "name": schematic_name,
                      "pages": pages[:pages_needed]},
        "pages": page_report,
        "placed": placed,
        "missing_devices": [f for f in failures if f.get("error") == "device_not_found"],
        "failures": failures,
        "missing_pins": missing_pins,
        "wires": {"created": len(wire_created), "failed": wire_failed,
                  "sample": wire_created[:5]},
        "save": save_summary,
        "netlist": netlist,
        "drc": drc,
        "evidence_errors": {"netlist": evidence.get("netlist_error"),
                            "drc": evidence.get("drc_error")},
        "docs": docs,
        "restored_project": restored,
        "unsupported": unsupported,
        "next": next_steps,
    }
    if unsupported:
        result["next"].append("未实现/不可用 API 已列在 unsupported，不做假成功断言")
    util.write_json(os.path.join(checks_dir, "eda-schematic.json"), result)
    return result


JS_OPEN_PROJECT = r"""
const out = {};
try { out.opened = await eda.dmt_Project.openProject(__PROJECT__); }
catch (e) { out.error = String(e); }
return out;
"""


def _minimal_kicad_zip(slug: str) -> bytes:
    """全离线模式 createProject 不可用时的兜底：生成一个最小 KiCad 工程再导入。

    KiCad 导入在新工程里会给出一个原理图图页 + PCB，正好当画布；
    导入过程只读取本地文件，不会改任何已有工程。
    """
    import io
    import uuid
    import zipfile

    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", slug or "pcbforge") or "pcbforge"
    su = str(uuid.uuid4())
    sch = (
        "(kicad_sch (version 20211123) (generator eeschema)\n"
        f"  (uuid {su})\n"
        '  (paper "A4")\n'
        "  (lib_symbols)\n"
        '  (sheet_instances (path "/" (page "1")))\n'
        ")\n"
    )
    pcb = (
        "(kicad_pcb (version 20211014) (generator pcbnew)\n"
        "  (general (thickness 1.6))\n"
        '  (paper "A4")\n'
        "  (layers (0 \"F.Cu\" signal) (31 \"B.Cu\" signal) (32 \"B.Adhes\" user) "
        "(33 \"F.Adhes\" user) (34 \"B.Paste\" user) (35 \"F.Paste\" user) "
        "(36 \"B.SilkS\" user) (37 \"F.SilkS\" user) (38 \"B.Mask\" user) "
        "(39 \"F.Mask\" user) (40 \"Dwgs.User\" user) (41 \"Cmts.User\" user) "
        "(42 \"Eco1.User\" user) (43 \"Eco2.User\" user) (44 \"Edge.Cuts\" user) "
        "(45 \"Margin\" user) (46 \"B.CrtYd\" user) (47 \"F.CrtYd\" user) "
        "(48 \"B.Fab\" user) (49 \"F.Fab\" user))\n"
        ")\n"
    )
    pro = json.dumps({
        "board": {}, "libraries": {},
        "meta": {"filename": f"{slug}.kicad_pro", "version": 1},
        "schematic": {}, "sheets": [],
    }, indent=1)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"{slug}/{slug}.kicad_pro", pro)
        z.writestr(f"{slug}/{slug}.kicad_sch", sch)
        z.writestr(f"{slug}/{slug}.kicad_pcb", pcb)
    return buf.getvalue()


def _import_minimal_project(friendly: str, project_name: str, team: str = "") -> dict:
    raw = _minimal_kicad_zip(project_name)
    b64 = base64.b64encode(raw).decode("ascii")
    res = _tokens_exec(_render(
        JS_IMPORT, b64=b64, filename=f"{project_name}.zip", team=team,
        name=friendly, type="KiCad"), timeout=90)
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error"), "next": res.get("next")}
    result = res.get("result") or {}
    schematics = result.get("schematics") or []
    pages = []
    schematic_uuid = None
    for s in schematics:
        if not isinstance(s, dict):
            continue
        pgs = [p for p in (s.get("page") or []) if isinstance(p, dict)]
        if pgs and not schematic_uuid:
            schematic_uuid = s.get("uuid")
            pages = [{"uuid": p.get("uuid"), "name": p.get("name")} for p in pgs]
    return {"ok": bool(result.get("ok") and schematic_uuid),
            "project": result.get("project"),
            "schematic_uuid": schematic_uuid,
            "pages": pages,
            "raw": result,
            "error": result.get("error") if not result.get("ok") else None}


def _create_pages(schematic_uuid: str, pages: list[dict], needed: int,
                  attempts: int = 12) -> tuple[list[dict], list[str]]:
    errors: list[str] = []
    guard = 0
    while len(pages) < needed and guard < attempts:
        guard += 1
        pr = _tokens_exec(_render(JS_CREATE_PAGE, sch=schematic_uuid), timeout=30)
        if not pr.get("ok"):
            errors.append(str(pr.get("error")))
            break
        info = (pr.get("result") or {}).get("schematic") or {}
        fresh = [{"uuid": p.get("uuid"), "name": p.get("name")}
                 for p in (info.get("page") or []) if isinstance(p, dict)]
        if fresh:
            pages = fresh
        elif not (pr.get("result") or {}).get("page"):
            errors.append("createSchematicPage 返回空")
            break
    return pages, errors


def _wire_direction(pin: dict, placed: dict) -> tuple[str, int]:
    """按器件锚点判断引脚在哪一侧，短线朝外侧伸出，避免压住符号本体。"""
    try:
        px, py = float(pin.get("x")), float(pin.get("y"))
        cx, cy = float(placed.get("x")), float(placed.get("y"))
    except (TypeError, ValueError):
        return "x", 1
    if abs(px - cx) < 1e-6:
        return "y", (1 if py >= cy else -1)
    return "x", (-1 if px < cx else 1)


def _unsupported_from_caps(caps: dict | None = None) -> list[str]:
    caps = caps if caps is not None else {}
    out = []
    if not caps.get("source_api"):
        out.append("sch_SourcePrimitiveComponent.add / sch_SourcePrimitiveWire.add 不存在"
                   "（当前 EDA 版本；文档标注 ADD since v4.1.83）")
    if not caps.get("waitForAllDocsConsistent"):
        out.append("sch_Document.waitForAllDocsConsistent 不存在（未调用，改用 save + 轮询）")
    if not caps.get("waitForReady"):
        out.append("dmt_Project.waitForReady 不存在（改用固定等待/轮询）")
    if not caps.get("lib_geometry"):
        out.append("LIB_Symbol.getGeometry 不存在（引脚坐标改为放置后读取）")
    return out


# --------------------------------------------------------------------------- #
# KiCad 工程导入 / 截图
# --------------------------------------------------------------------------- #
def import_board(project_dir: str | None, *, yes: bool = False, name: str = "",
                 launch_eda: bool = False) -> dict:
    """把本地 board.json 导成 KiCad PCB zip，再导入嘉立创 EDA 的 PCB 编辑器。

    这是“在嘉立创里画 PCB”的落板路径：本地引擎负责布局/布线/DRC，
    JLC 里拿到可编辑的 PCB，后续在 JLC 中检查、微调、出图。
    """
    from . import emit_kicad, footprints
    from .project import Project
    p = Project(project_dir)
    lib = footprints.builtin()
    lib.load_dir(p.path("footprints"))
    b = p.read_board(lib)
    if b is None:
        return {"ok": False, "error": "缺 board.json，先跑 pcb_board/pcb_place"}
    out_dir = p.path("checks", "eda-board")
    os.makedirs(out_dir, exist_ok=True)
    pcb_path = os.path.join(out_dir, f"{p.name}.kicad_pcb")
    emit_kicad.write_kicad(b, pcb_path)
    zip_path = os.path.join(out_dir, f"{p.name}-kicad.zip")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(pcb_path, os.path.basename(pcb_path))
    res = import_project(project_dir, file=zip_path, yes=yes,
                         name=(name or f"PCBForge-{p.name}-PCB")[:80],
                         file_type="KiCad", launch_eda=launch_eda)
    res.setdefault("board_export", {"kicad_pcb": pcb_path, "zip": zip_path})
    res["note"] = ("已把完整 PCB（器件/走线/过孔/板框）导入 JLC；"
                   "后续可在 JLC 中检查、微调、DRC 出图")
    return res


def import_project(project_dir: str | None, *, file: str, yes: bool = False,
                   name: str = "", file_type: str = "KiCad",
                   launch_eda: bool = False) -> dict:
    root = _abs_project(project_dir)
    if not file:
        return {"ok": False, "error": "缺 --file（KiCad 工程 .zip）"}
    path = os.path.abspath(os.path.expanduser(file))
    if not os.path.isfile(path):
        return {"ok": False, "error": f"文件不存在：{path}"}
    size = os.path.getsize(path)
    if size <= 0:
        return {"ok": False, "error": f"文件为空：{path}"}
    is_zip = False
    try:
        is_zip = zipfile.is_zipfile(path)
    except OSError:
        is_zip = False
    stamp = util.stamp()
    friendly = (name or f"PCBForge-Import-{stamp}")[:80]
    dry = {
        "ok": True, "schema": SCHEMA, "dry_run": True, "yes_required": True,
        "file": path, "bytes": size, "is_zip": is_zip, "file_type": file_type,
        "save_to": {"operation": "New Project", "newProjectFriendlyName": friendly},
        "note": "sys_FileManager.importProjectByProjectFile 需要浏览器 File 对象；"
                "写入时把 zip 以 base64 传到 EDA 页面内构造 File",
        "next": ["确认后加 --yes；导入会新建工程，不写当前工程"],
    }
    if not yes:
        return dry
    if not is_zip:
        return {"ok": False, "schema": SCHEMA, "error": "不是有效的 zip（KiCad 工程请打包为 .zip）",
                "file": path}
    ens = bridge.ensure(project=root, launch_eda=launch_eda)
    if not ens.get("ready"):
        return {"ok": False, "schema": SCHEMA, "error": ens.get("error") or "EDA 未连接",
                "bridge": ens.get("bridge"), "next": ens.get("next"), "dry_run": dry}
    caps = _capabilities()
    caps_map = caps.get("caps") or {}
    if not caps_map.get("import"):
        return {"ok": False, "schema": SCHEMA, "needs_probe": True,
                "error": "当前 EDA 没有 sys_FileManager.importProjectByProjectFile",
                "capabilities": caps_map}
    orig = _current_project()
    team = (orig or {}).get("teamUuid") or ""
    try:
        with open(path, "rb") as f:
            raw = f.read()
        b64 = base64.b64encode(raw).decode("ascii")
    except OSError as e:
        return {"ok": False, "schema": SCHEMA, "error": f"读取失败：{e}"}
    if len(b64) > 40 * 1024 * 1024:
        return {"ok": False, "schema": SCHEMA,
                "error": f"zip 太大（{size} bytes）：base64 后 {len(b64)} 字节，超过桥的稳妥上限"}
    res = _tokens_exec(_render(
        JS_IMPORT, b64=b64, filename=os.path.basename(path), team=team,
        name=friendly, type=file_type), timeout=120)
    if not res.get("ok"):
        timeout = bool(res.get("timeout"))
        found = _poll_project(friendly, attempts=6, interval=5.0) if timeout else None
        out = {"ok": False, "schema": SCHEMA, "dry_run": False,
               "error": res.get("error"), "timeout": timeout,
               "next": res.get("next"), "polled": found}
        if found and found.get("found"):
            out["ok"] = True
            out["completed_after_timeout"] = True
        util.write_json(os.path.join(root, "checks", "eda-import.json"), out)
        return out
    result = res.get("result") or {}
    shot_res = None
    if result.get("ok"):
        shot_res = shot(root, name=f"eda-import-{stamp}.png")
    docs = {k: result.get(k) for k in ("project", "boards", "schematics", "pages", "pcbs")}
    out = {
        "ok": bool(result.get("ok")),
        "schema": SCHEMA,
        "dry_run": False,
        "file": path,
        "file_type": file_type,
        "eda_project": {
            "uuid": (result.get("project") or {}).get("uuid"),
            "friendlyName": (result.get("project") or {}).get("friendlyName")
            or (result.get("project") or {}).get("name"),
            "opened": result.get("opened"),
        },
        "docs": {k: (len(v) if isinstance(v, list) else v) for k, v in docs.items()},
        "screenshot": shot_res,
        "error": result.get("error"),
        "restored_project": None,
    }
    if orig.get("uuid"):
        out["restored_project"] = _restore_focus(orig)
    util.write_json(os.path.join(root, "checks", "eda-import.json"), out)
    return out


def _poll_project(friendly: str, attempts: int = 6, interval: float = 5.0) -> dict:
    """导入超时后只读轮询工程列表，确认是否其实已经建好。"""
    last = {}
    for i in range(max(1, attempts)):
        res = _tokens_exec(JS_PROJECT_LIST, timeout=25)
        if res.get("ok"):
            projects = (res.get("result") or {}).get("projects") or []
            last = {"checked": i + 1, "projects": len(projects)}
            hit = next((p for p in projects
                        if str(p.get("name") or "") == friendly), None)
            if hit:
                return {"found": True, "project": hit, **last}
        if i < attempts - 1:
            time.sleep(interval)
    return {"found": False, **last}


def shot(project_dir: str | None = None, *, name: str = "") -> dict:
    """截当前 EDA 渲染区 → renders/eda-*.png，并做 PNG 有效性检查。"""
    root = _abs_project(project_dir)
    ens = bridge.ensure(project=root)
    if not ens.get("ready"):
        return {"ok": False, "error": ens.get("error") or "EDA 未连接",
                "bridge": ens.get("bridge"), "next": ens.get("next")}
    doc_res = _tokens_exec(JS_PROJECT, timeout=25)
    doc = _doc_info((doc_res.get("result") or {}).get("document")) if doc_res.get("ok") else {}
    if not doc.get("uuid") or doc.get("uuid") == "0":
        return {"ok": False, "error": "当前没有打开的文档（先打开原理图/PCB 图页）",
                "currentDocument": doc, "next": ["在 EDA 里打开要截图的图页",
                                                 "再运行 `python -m pcbforge eda shot <proj>`"]}
    res = _exec(bridge.JS_SHOT, timeout=60)
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error"), "currentDocument": doc,
                "next": res.get("next")}
    b64 = res.get("result")
    if not b64:
        return {"ok": False, "error": "截图返回空（屏幕休眠/窗口最小化时会是全黑）",
                "currentDocument": doc}
    out_dir = os.path.join(root, "renders")
    os.makedirs(out_dir, exist_ok=True)
    fname = name or f"eda-{util.stamp()}.png"
    if not re.match(r"^[A-Za-z0-9._-]+$", fname):
        fname = f"eda-{util.stamp()}.png"
    path = os.path.join(out_dir, fname)
    try:
        with open(path, "wb") as f:
            f.write(base64.b64decode(b64))
    except (OSError, ValueError) as e:
        return {"ok": False, "error": f"写 PNG 失败：{e}"}
    from .render import check_png
    valid = check_png(path)
    return {"ok": bool(valid.get("ok")), "path": path, "valid": valid,
            "currentDocument": doc, "bytes": os.path.getsize(path)}


# --------------------------------------------------------------------------- #
# 嘉立创扩展（EDA Agent Connector / 橡皮筋布线器 / 原理图助手 / 电子工具箱）
# --------------------------------------------------------------------------- #
KNOWN_EXTENSIONS = [
    {"id": "eda-agent", "title": "EDA Agent Connector",
     "match": ("easyeda-agent-connector", "eda agent connector", "easyeda-agent"), "mode": "external-api-or-daemon"},
    {"id": "rubberband", "title": "橡皮筋布线器",
     "match": ("rubberband", "橡皮筋"), "mode": "external-api-or-ui"},
    {"id": "schematic-assistant", "title": "原理图助手",
     "match": ("schematic-assistant", "原理图助手"), "mode": "ui-or-external-api"},
    {"id": "electronic-toolbox", "title": "电子工具箱",
     "match": ("electronic-toolbox", "电子工具箱"), "mode": "ui-or-external-api"},
    {"id": "run-api-gateway", "title": "Run API Gateway",
     "match": ("run-api-gateway", "run api gateway"), "mode": "bridge"},
]


def extensions(project_dir: str | None = None) -> dict:
    """探测 EDA 已安装扩展 + external API（只读）。

    两路证据：
    1. `external` 注册表（扩展若注入 API，可直接 invoke）；
    2. IndexedDB `extensionsIndex`（即使没有 external API，也能列出已装扩展和菜单路径）。
    没有 external API 的扩展只给 UI 操作路径，不伪造调用。
    """
    apis = bridge.external_apis()
    idx = bridge.extension_index()
    if not apis.get("ok") and not idx.get("ok"):
        return {"ok": False, "error": apis.get("error") or idx.get("error") or "扩展 API 不可用",
                "next": apis.get("next") or ["先 pcb_gateway / bridge ensure"]}
    raw = apis.get("result") or {}
    namespaces = raw.get("namespaces") or {}
    help_map = raw.get("help") or {}
    items = (idx.get("result") or {}).get("items") or []
    known = []
    for ext in KNOWN_EXTENSIONS:
        hits = []
        for ns, apis_list in namespaces.items():
            text = (ns + " " + " ".join(apis_list) + " " +
                    json.dumps(help_map.get(ns + "." + a, ""), ensure_ascii=False)).lower()
            if any(k in text for k in ext["match"]):
                hits.append({"namespace": ns, "apis": apis_list})
        installed = []
        for it in items:
            text = " ".join(str(it.get(k) or "") for k in
                            ("name", "displayName")).lower()
            if any(k in text for k in ext["match"]) or it.get("name") == ext["id"]:
                installed.append({k: it.get(k) for k in
                                  ("uuid", "name", "displayName", "version", "enabled",
                                   "entry", "menus")})
        extra = {}
        if ext["id"] == "eda-agent":
            extra = {"daemon_port": 60832, "daemon_running": _port_open(60832)}
        known.append({**ext, "matched": hits, "installed": installed,
                      "available": bool(hits) or bool(installed),
                      "callable": bool(hits), **extra})
    return {
        "ok": True,
        "available": bool(raw.get("available")) or bool(items),
        "external_api_available": bool(raw.get("available")),
        "namespaces": namespaces,
        "help": help_map,
        "installed_extensions": items,
        "known": known,
        "next": ["用 pcb_eda action=invoke namespace=... api=... args=[...] 调用已注册 external API",
                 "installed 但 callable=false 的扩展只能在 EDA 头部菜单里手动打开；"
                 "pcb_eda 会返回菜单路径，不伪造程序化调用"],
    }

def _port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def extension_info(project_dir: str | None = None, name: str = "") -> dict:
    """查一个已装扩展的菜单路径/是否可程序化调用；不伪造调用。"""
    data = extensions(project_dir)
    if not data.get("ok"):
        return data
    key = (name or "").strip().lower()
    for ext in data.get("known") or []:
        if key and key not in (" ".join([ext["id"], ext["title"], ext.get("mode", "")]) +
                                " ".join(str(x.get("name", "")) + " " + str(x.get("displayName", ""))
                                         for x in ext.get("installed") or [])).lower():
            continue
        return {"ok": True, "extension": ext,
                "callable": bool(ext.get("callable")),
                "ui_path": [m for it in (ext.get("installed") or [])
                            for m in (it.get("menus") or [])],
                "next": (["用 pcb_eda action=invoke namespace=... api=... 调用"]
                         if ext.get("callable") else
                         ["该扩展没有注册 external API；只能在 EDA 顶部菜单按 ui_path 手动打开",
                          "不要伪造程序化调用；需要自动化就改用有 external API 的扩展或本插件本地引擎"])}
    return {"ok": False, "error": f"未找到扩展 {name}", "known": [k["id"] for k in data.get("known") or []]}


def cleanup_test_projects(*, yes: bool = False, prefix: str = "PCBForge-") -> dict:
    """列出/删除插件自动生成的测试工程（默认只列，yes 才删）。

    只允许删除文件名以 prefix 开头的 .eprj2/.eprj3；不碰用户工程。
    EDA 工程目录按环境变量 / 常见路径探测；删除失败明确返回原因。
    """
    roots = []
    env = os.environ.get("PCB_FORGE_EDA_PROJECTS") or ""
    if env:
        roots = [env]
    else:
        home = os.path.expanduser("~")
        roots = [
            os.path.join(home, "Documents", "LCEDA-Pro", "projects"),
            os.path.join(home, "Desktop", "LCEDA-Pro", "projects"),
            "E:/嘉立创文件夹/Documents/LCEDA-Pro/projects",
            "D:/嘉立创文件夹/Documents/LCEDA-Pro/projects",
        ]
    found = []
    for root in roots:
        if not os.path.isdir(root):
            continue
        try:
            names = os.listdir(root)
        except OSError:
            continue
        for name in names:
            if not name.startswith(prefix):
                continue
            if not (name.endswith(".eprj2") or name.endswith(".eprj3")):
                continue
            path = os.path.join(root, name)
            size = 0
            try:
                size = os.path.getsize(path) if os.path.isfile(path) else 0
            except OSError:
                pass
            found.append({"name": name, "path": path, "bytes": size})
    found.sort(key=lambda x: x["name"])
    deleted, errors = [], []
    if yes:
        for item in found:
            try:
                if os.path.isdir(item["path"]):
                    import shutil
                    shutil.rmtree(item["path"])
                else:
                    os.remove(item["path"])
                deleted.append(item["name"])
            except OSError as e:
                errors.append({"name": item["name"], "error": str(e)})
    return {"ok": not errors, "prefix": prefix, "yes": yes,
            "found": found, "deleted": deleted, "errors": errors,
            "next": ([] if not found else
                     (["已删除测试工程"] if yes else
                      ["确认后加 yes 删除；只删 PCBForge-* 测试工程"]))}


def invoke_external(namespace: str, api: str, args: list | None = None,
                    yes: bool = False) -> dict:
    res = bridge.call_external(namespace, api, args or [], yes=yes)
    return res


# --------------------------------------------------------------------------- #
# 直接在 JLC PCB 编辑器里落板：建 PCB → 从原理图导入网表/器件 → 改坐标 → 画板框/走线/过孔
# --------------------------------------------------------------------------- #
JS_DRAW_PCB = r"""
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const out = {ok: false, steps: [], missing: [], errors: []};
try {
  if (__PROJECT__) {
    try { await eda.dmt_Project.openProject(__PROJECT__); await sleep(1500); }
    catch (e) { out.errors.push('openProject: ' + String(e)); }
  }
  const pcbUuid = await eda.dmt_Pcb.createPcb();
  out.pcbUuid = pcbUuid || null;
  if (!pcbUuid) { out.error = 'createPcb_returned_undefined'; return out; }
  await sleep(1500);
  // 不强行 dmt_Board.createBoard：free PCB + importChanges(schUuid) 已可用，
  // 避免在用户工程里留下多余 Board。
  try { await eda.dmt_EditorControl.openDocument(pcbUuid); } catch (e) { out.errors.push('openDocument: ' + String(e)); }
  await sleep(1500);
  try {
    out.imported = await eda.pcb_Document.importChanges(__SCH__);
  } catch (e) { out.errors.push('importChanges: ' + String(e)); }
  await sleep(1200);

  // 1) 器件坐标/角度
  let comps = [];
  try { comps = await eda.pcb_PrimitiveComponent.getAll(); } catch (e) { out.errors.push('getAllComponents: ' + String(e)); }
  const byRef = {};
  for (const c of (comps || [])) {
    try { byRef[c.getState_Designator()] = c; } catch (e) {}
  }
  out.components = Object.keys(byRef).length;
  out.placed = 0;
  for (const t of __COMPONENTS__) {
    const c = byRef[t.ref];
    if (!c) { out.missing.push(t.ref); continue; }
    try {
      await eda.pcb_PrimitiveComponent.modify(c, {
        x: t.x, y: t.y, rotation: t.angle || 0,
        layer: t.top === false ? 2 : 1, designator: t.ref,
      });
      out.placed += 1;
    } catch (e) { out.errors.push(t.ref + ': ' + String(e)); }
  }

  // 2) 板框：先清掉已有 BoardOutline 线，再画闭合多段线
  try {
    const old = await eda.pcb_PrimitiveLine.getAll(undefined, 11);
    const ids = (old || []).map(x => x.getState_PrimitiveId());
    if (ids.length) await eda.pcb_PrimitiveLine.delete(ids);
  } catch (e) { out.errors.push('clearOutline: ' + String(e)); }
  let outlineN = 0;
  for (const s of __OUTLINE__) {
    try {
      await eda.pcb_PrimitiveLine.create('', 11, s[0], s[1], s[2], s[3], s[4] || 6);
      outlineN += 1;
    } catch (e) { out.errors.push('outline: ' + String(e)); }
  }
  out.outlineSegments = outlineN;

  // 3) 走线（net 名必须与原理图导入的网表一致）
  let trackN = 0;
  for (const t of __TRACKS__) {
    try {
      await eda.pcb_PrimitiveLine.create(t.net || '', t.layer, t.x1, t.y1, t.x2, t.y2, t.width);
      trackN += 1;
    } catch (e) { out.errors.push('track ' + (t.net || '') + ': ' + String(e)); }
  }
  out.tracks = trackN;

  // 4) 过孔
  let viaN = 0;
  for (const v of __VIAS__) {
    try {
      await eda.pcb_PrimitiveVia.create(v.net || '', v.x, v.y, v.drill, v.size);
      viaN += 1;
    } catch (e) { out.errors.push('via ' + (v.net || '') + ': ' + String(e)); }
  }
  out.vias = viaN;

  try { out.saved = await eda.pcb_Document.save(); } catch (e) { out.errors.push('save: ' + String(e)); }
  out.ok = (out.placed > 0) && (out.saved !== false);
} catch (e) {
  out.error = String(e);
}
return out;
"""


def _mm_to_pcb(v: float) -> float:
    """JLC PCB API 的坐标/线宽单位是 mil。"""
    return round(float(v) * 39.37007874015748, 3)


def draw_pcb(project_dir: str | None, *, yes: bool = False, schematic_uuid: str = "",
             launch_eda: bool = False, pcb_uuid: str = "", with_copper: bool = False,
             from_schematic: bool = False) -> dict:
    """在嘉立创 PCB 编辑器里**原生直画**整块板（不走 KiCad 导入、不依赖 importChanges）。

    实测链路（EDA V3.2.186）：打开/新建 PCB → 画板框 → 按 MPN 从元件库取器件摆到
    board.json 坐标 → 逐焊盘挂网络 → 画走线/过孔 → save → 回读核对。
    每个 /execute 都拆到 25 s 以内（桥固定 30 s 超时）。
    """
    from . import eda_build, footprints
    from .project import Project
    p = Project(project_dir)
    lib = footprints.builtin()
    lib.load_dir(p.path("footprints"))
    b = p.read_board(lib)
    if b is None:
        return {"ok": False, "error": "缺 board.json，先跑 pcb_board"}
    plan = eda_build.plan_build(b)
    root = _abs_project(project_dir)
    ctx = eda_build.resolve_context(root, schematic_uuid=schematic_uuid, pcb_uuid=pcb_uuid)
    if not ctx.get("project_uuid"):
        cur = project_summary(project_dir)
        if cur.get("ok"):
            ctx["project_uuid"] = (cur.get("project") or {}).get("uuid") or ""
            schs = cur.get("schematics") or []
            ctx["schematic_uuid"] = ctx.get("schematic_uuid") or (
                (schs[0] or {}).get("uuid") if schs else "")
            ctx["schematic_record"] = False
    base = {"schema": SCHEMA, "method": "direct", "units": "mil",
            "with_copper": bool(with_copper), "from_schematic": bool(from_schematic),
            "context": ctx, "counts": plan["counts"],
            # 兼容面板/旧调用方读的扁平字段
            "project_uuid": ctx.get("project_uuid") or "",
            "schematic_uuid": ctx.get("schematic_uuid") or "",
            "components": plan["counts"]["components"],
            "outline_segments": plan["counts"]["outline_points"],
            "tracks": plan["counts"]["tracks"], "vias": plan["counts"]["vias"],
            "note": "原生直画：库器件 + 焊盘挂网 + 板框/走线/过孔；不导入 KiCad，不依赖 importChanges"}
    if not yes:
        return {"ok": True, "dry_run": True, "yes_required": True, **base,
                "next": ["确认后加 yes：在嘉立创里新建 PCB 并按 board.json 直画",
                         "画完再跑 action=jlc-auto（原生 45° 自动布线）"]}
    ens = bridge.ensure(project=root, launch_eda=launch_eda)
    if not ens.get("ready"):
        return {"ok": False, "error": ens.get("error") or "EDA 未连接", **base}
    caps_map = (_capabilities().get("caps") or {})
    if not caps_map.get("pcb_canvas_api"):
        return {"ok": False, "needs_probe": True, "capabilities": caps_map,
                "error": "当前 EDA 缺少 PCB 原生写入 API（pcb_PrimitiveComponent/Line/Via + save）",
                **base}
    if not ctx.get("project_uuid"):
        return {"ok": False, "error": "没有可写的 JLC 工程：先 pcb_eda schematic yes=true",
                "next": ["pcb_eda action=schematic yes=true（会记录 eda_project.uuid）"], **base}

    prev_proj = (_current_project() or {}).get("uuid") or ""
    result = eda_build.build(root, b, project_uuid=ctx["project_uuid"],
                             schematic_uuid=ctx.get("schematic_uuid") or "",
                             pcb_uuid=ctx.get("pcb_uuid") or "",
                             with_copper=with_copper, from_schematic=from_schematic,
                             write_json=False)
    result.update({"method": "direct", "units": "mil", "context": ctx,
                   "with_copper": bool(with_copper),
                   "from_schematic": bool(from_schematic)})
    result["shot"] = shot(root, name="eda-draw-pcb.png")
    util.write_json(p.path("checks", "eda-pcb.json"), result)
    if settings.auto_close():
        # 用完回收：关掉本次打开的 PCB 标签页，并回到原来的工程，避免标签页越堆越多
        tab = ((result.get("shot") or {}).get("currentDocument") or {}).get("tabId") or ""
        result["auto_close"] = close_documents(
            root, tabs=[tab] if tab else [],
            restore_project="" if prev_proj == ctx.get("project_uuid") else prev_proj)
    return result


# --------------------------------------------------------------------------- #
# JLC 原生自动布局 / 45° 自动布线（最终布线在 JLC 里完成，不再用本地 A*）
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
def jlc_auto(project_dir: str | None, *, yes: bool = False, layout: bool = False,
             route: bool = True, layers: list[int] | None = None,
             timeout: float = 900.0, poll: float = 5.0) -> dict:
    """在嘉立创里跑原生 autoRouting(45°)。

    `autoRouting` 是长任务（文档写死 900 s 上限），桥的 /execute 固定 30 s，
    所以这里必须「启动不 await + 轮询 window.__pf.route」，否则一定超时丢结果。
    autoLayout 默认关闭：直画已经把 board.json 的布局摆好了，再自动布局会打乱。
    """
    from . import eda_build, footprints
    from .project import Project
    p = Project(project_dir)
    root = _abs_project(project_dir)
    lib = footprints.builtin()
    lib.load_dir(p.path("footprints"))
    b = p.read_board(lib)
    if b is None:
        return {"ok": False, "error": "缺 board.json"}
    ctx = eda_build.resolve_context(root)
    copper_layers = [lam.name for lam in (b.stackup.layers if b.stackup else []) if lam.kind == "copper"]
    ids = [eda_build.layer_id(n) for n in copper_layers] or [1, 2]
    if layers:
        ids = list(layers)
    plan = {"ok": True, "dry_run": True, "yes_required": True,
            "project": ctx.get("project_name") or "",
            "pcb": ctx.get("pcb_uuid") or "", "layout": bool(layout), "route": bool(route),
            "corner_style": "45", "layers": ids,
            "note": "在 JLC 内 autoRouting(DEGREE_45)；桥 30 s 超时，用启动+轮询收集结果"}
    if not yes:
        return plan
    ens = bridge.ensure(project=root)
    if not ens.get("ready"):
        return {"ok": False, "error": ens.get("error") or "EDA 未连接", **plan}
    caps_map = (_capabilities().get("caps") or {})
    if not caps_map.get("jlc_auto"):
        return {"ok": False, "needs_probe": True, "capabilities": caps_map,
                "error": "当前 EDA 没有 pcb_Document.autoLayout/autoRouting", **plan}

    boot = eda_build.boot(ctx)
    if not boot.get("ok") or not (boot.get("result") or {}).get("pcbUuid"):
        return {"ok": False, "error": "打不开目标 PCB", "boot": boot, **plan}
    before = (boot.get("result") or {}).get("counts") or {}

    steps = [{"step": "boot", "ok": True, "counts": before}]
    if layout:
        ls = eda_build.start_autolayout()
        steps.append({"step": "start_autolayout", "ok": bool(ls.get("ok")),
                      "result": ls.get("result") or ls.get("error")})
        ldead = time.time() + 300
        lstate = {}
        while time.time() < ldead:
            time.sleep(max(1.0, float(poll)))
            lp = eda_build.poll_autolayout()
            lstate = (lp.get("result") or {}).get("layout") or lstate
            if lstate.get("state") in ("done", "error"):
                break
        steps.append({"step": "autolayout", "state": lstate.get("state")})
    started = eda_build.start_autoroute(layers=ids) if route else {"ok": True, "result": {"started": False}}
    steps.append({"step": "start_autoroute", "ok": bool(started.get("ok")),
                  "result": started.get("result") or started.get("error")})
    if not started.get("ok"):
        return {"ok": False, "error": started.get("error"), "steps": steps, **plan}

    deadline = time.time() + float(timeout)
    state = (started.get("result") or {}).get("route") or {}
    polls = 0
    while time.time() < deadline:
        time.sleep(max(1.0, float(poll)))
        polls += 1
        st = eda_build.poll_autoroute()
        state = (st.get("result") or {}).get("route") or state
        if state.get("state") in ("done", "error"):
            break
    after = eda_build.save_and_count() if state.get("state") == "done" else {}
    saved_counts = after.get("counts") or {}
    result = {
        "schema": SCHEMA, "dry_run": False, "planned": plan,
        "route_state": state.get("state"),
        "route": state.get("result") or None,
        "route_error": state.get("error") or None,
        "polls": polls,
        "before": before,
        "after": saved_counts,
        "lines_added": (saved_counts.get("lines") or 0) - (before.get("lines") or 0),
        "steps": steps,
    }
    ok_state = state.get("state") == "done"
    route_ok = bool((state.get("result") or {}).get("success", False))
    result["ok"] = bool(ok_state and route_ok and (saved_counts.get("lines") or 0) > (before.get("lines") or 0))
    if state.get("state") == "running":
        result["next"] = ["布线还在 EDA 里跑：pcb_eda action=jlc-auto-status 继续收结果（不要重复发起）"]
    util.write_json(p.path("checks", "eda-auto.json"), result)
    return result


JS_EDA_DRC = r"""
const out = {ok: false, groups: [], passed: null};
try {
  const t0 = Date.now();
  const det = await eda.pcb_Drc.check(true, false, true);
  out.ms = Date.now() - t0;
  out.groups = (det || []).map(g => {
    if (typeof g === 'string') return {name: g, count: 1, items: [g]};
    const items = (g.list || []).map(x => {
      if (typeof x === 'string') return x;
      try { return x.title || x.name || JSON.stringify(x).slice(0, 160); } catch (e) { return String(x); }
    });
    return {name: g.name || '', count: g.count || items.length,
            title: g.title, items: items.slice(0, 40)};
  });
  out.passed = await eda.pcb_Drc.check(true, false, false);
  out.ok = true;
} catch (e) { out.error = String(e); }
return out;
"""


def drc_check(project_dir: str | None, *, write: bool = True) -> dict:
    """跑嘉立创原生 DRC（pcb_Drc.check），把分组结果落到 checks/eda-drc.json。

    这是 EDA 自己的规则判定，比本地几何 DRC 更接近“能不能投板”；
    只读，不 save、不改图元。
    """
    from .project import Project
    root = _abs_project(project_dir)
    cur = project_summary(project_dir)
    if not cur.get("ok"):
        return {"ok": False, "error": "当前 JLC 没有打开工程", "next": ["先在 JLC 打开工程/PCB"]}
    res = _tokens_exec(JS_EDA_DRC, timeout=25)
    result = res.get("result") or {}
    result.update({"schema": SCHEMA, "source": "jlc-pcb_Drc.check"})
    counts = {}
    for g in result.get("groups") or []:
        counts[g.get("name") or "?"] = int(g.get("count") or 0)
    result["counts"] = counts
    result["errors_total"] = sum(v for k, v in counts.items()
                                 if k and not k.lower().startswith(("info", "information")))
    if write:
        util.write_json(Project(root).path("checks", "eda-drc.json"), result)
    return result


def config_action(project_dir: str | None = None, *, backend: str = "",
                 auto_close: bool | None = None) -> dict:
    """查看/设置插件级开关（默认 EDA 后端、用完是否回收标签页）。"""
    if backend or auto_close is not None:
        try:
            settings.save(**{k: v for k, v in
                             {"eda_backend": backend, "auto_close": auto_close}.items()
                             if v not in (None, "")})
        except ValueError as e:
            return {"ok": False, "error": str(e)}
    return settings.describe()


JS_OPEN_PROJECT_ONLY = r"""
const out = {ok: false};
try { out.opened = await eda.dmt_Project.openProject(__PROJECT__); out.ok = true; }
catch (e) { out.error = String(e); }
return out;
"""


JS_CLOSE_TABS = r"""
const out = {ok: true, closed: [], errors: []};
for (const tabId of __TABS__) {
  try {
    const ok = await eda.dmt_EditorControl.closeDocument(tabId);
    out.closed.push({tabId, ok: !!ok});
  } catch (e) { out.errors.push(tabId + ': ' + String(e)); }
}
out.tabs = (await eda.dmt_EditorControl.getTabsBySplitScreenId
  ? null : null);
return out;
"""


def close_documents(project_dir: str | None, *, tabs: list[str] | None = None,
                    restore_project: str = "") -> dict:
    """关掉本工具打开的 EDA 标签页（默认读 checks/eda-*.json 里记录的 tabId）。"""
    from .project import Project
    root = _abs_project(project_dir)
    ids = list(tabs or [])
    for name in ("eda-pcb.json", "eda-schematic.json"):
        try:
            with open(os.path.join(root, "checks", name), encoding="utf-8") as f:
                rec = json.load(f) or {}
        except (OSError, json.JSONDecodeError):
            continue
        for key in ("tabId",):
            if isinstance(rec.get(key), str) and rec[key]:
                ids.append(rec[key])
        shot = rec.get("shot") or {}
        doc = (shot.get("currentDocument") or {})
        if doc.get("tabId"):
            ids.append(doc["tabId"])
        for page in (rec.get("pages") or []):
            if isinstance(page, dict) and page.get("tabId"):
                ids.append(page["tabId"])
    ids = list(dict.fromkeys(ids))
    result: dict = {"ok": True, "closed": [], "tabs": ids}
    if ids:
        res = _tokens_exec(_render(JS_CLOSE_TABS, tabs=ids), timeout=20)
        result = dict(res.get("result") or {"ok": False, "error": res.get("error")})
        result["tabs"] = ids
    if restore_project:
        try:
            _tokens_exec(_render(JS_OPEN_PROJECT_ONLY, project=restore_project), timeout=25)
            result["restored"] = restore_project
        except Exception as e:  # noqa: BLE001
            result["restore_error"] = str(e)
    util.write_json(Project(root).path("checks", "eda-close.json"), result)
    return result


def jlc_auto_status(project_dir: str | None, *, timeout: float = 120.0,
                    poll: float = 5.0) -> dict:
    """轮询上一次 jlc-auto 启动的 autoRouting；done 时 save 并落盘计数。

    桥 /execute 固定 30 s，autoRouting 可能跑十几分钟。`jlc-auto` 超时返回
    `route_state=running` 之后，用这个动作继续收结果，不要重复发起布线。
    """
    from . import eda_build
    from .project import Project
    root = _abs_project(project_dir)
    deadline = time.time() + float(timeout)
    last: dict = {}
    while time.time() < deadline:
        st = eda_build.poll_autoroute()
        if not st.get("ok"):
            return {"ok": False, "schema": SCHEMA, "state": "poll_failed",
                    "error": st.get("error")}
        res = st.get("result") or {}
        route = res.get("route") or {}
        last = {"state": route.get("state"), "lines": res.get("lines"),
                "ratlines": res.get("ratlines")}
        if route.get("state") in ("done", "error"):
            break
        time.sleep(max(1.0, float(poll)))
    saved = eda_build.save_and_count() if last.get("state") == "done" else {}
    result = {"schema": SCHEMA, "state": last.get("state"), "last": last,
              "route": None, "saved": saved.get("ok"),
              "counts": saved.get("counts") or {},
              "ok": last.get("state") == "done" and bool(saved.get("ok"))}
    if last.get("state") == "running":
        result["next"] = ["还在布线：等一会儿再跑一次 jlc-auto-status"]
    util.write_json(Project(root).path("checks", "eda-auto.json"), result)
    return result


def workflow(project_dir: str | None, *, mode: str = "both", yes: bool = False,
             name: str = "", launch_eda: bool = False) -> dict:
    """组合动作：只原理图 / 只 PCB / 原理图+PCB，全部写入 JLC 当前工程。"""
    mode = (mode or "both").lower()
    if mode not in ("schematic", "pcb", "both"):
        return {"ok": False, "error": f"未知 mode：{mode}",
                "next": ["mode=schematic|pcb|both"]}
    steps = []
    if mode in ("schematic", "both"):
        # 不能复用用户当前打开的工程：实测会把 7 页原理图写进用户工程“穿针引线组”。
        # 固定新建 PCBForge-<工程>-<stamp>，并把 uuid 记进 checks/eda-schematic.json，
        # 后面的 draw-pcb / jlc-auto 都按这条记录找工程。
        s = schematic(project_dir, yes=yes, name=name, launch_eda=launch_eda,
                      reuse_current=False)
        steps.append({"step": "schematic", "ok": s.get("ok"), "dry_run": s.get("dry_run"),
                      "result": s})
        if not s.get("ok"):
            return {"ok": False, "mode": mode, "steps": steps,
                    "error": s.get("error") or "原理图落图失败"}
    if mode in ("pcb", "both"):
        d = draw_pcb(project_dir, yes=yes, launch_eda=launch_eda)
        steps.append({"step": "draw-pcb", "ok": d.get("ok"), "dry_run": d.get("dry_run"),
                      "result": d})
        if not d.get("ok"):
            return {"ok": False, "mode": mode, "steps": steps,
                    "error": d.get("error") or "JLC PCB 直画失败"}
        if yes:
            a = jlc_auto(project_dir, yes=True, layout=False, route=True)
            steps.append({"step": "jlc-auto", "ok": a.get("ok"), "result": a})
            if not a.get("ok"):
                return {"ok": False, "mode": mode, "steps": steps,
                        "error": a.get("error") or "JLC 自动布局/布线失败"}
    return {"ok": all(x.get("ok") for x in steps), "mode": mode,
            "dry_run": not yes, "steps": steps,
            "note": "全部在嘉立创：原理图落图 → PCB 直画 → 原生 autoLayout/45° autoRouting"}
