"""嘉立创EDA专业版桥接（PC 端）：Run API Gateway → `/execute` 执行 JS。

边界说清楚
----------
* 必须同时满足：**Windows/macOS 桌面版嘉立创EDA专业版** + **Run API Gateway 扩展**
  （安装后勾选「允许外部交互」）+ `easyeda-api` skill 的 `bridge-server.mjs` 在跑
  （默认端口 49620–49629）。浏览器版不支持，手机不支持。
* 每个 API 都要**先 probe 再调用**：不同 EDA 版本模块名/字段不同，禁止凭记忆写签名。
* 写操作先 `dry-run`（只打印要执行的 JS），确认后加 `--yes`；
  写完必须读回（`dump` / `get`），「返回 ok」不等于改对了。
* 已知坑（实测）：批量属性读写可能 HTTP 500 且**部分成功**；屏幕休眠截图全黑；
  封装只读；不同网络的走线几何重叠会被静默合并。详见 docs/easyeda-api-map.md。

本模块只提供「最小可验证」的 6 类操作；复杂的放件/布线用 typed ops 模板，
由调用方按 probe 结果填字段，避免把版本差异硬编码进来。
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

PORTS = range(49620, 49630)

JS_HEALTH = "return {ok:true, ua: (typeof navigator!=='undefined'? navigator.userAgent: '')};"

JS_PROBE = r"""
const out = {modules: {}, has: {}};
const names = [];
for (const k of Object.keys(eda)) {
  if (!/^(pcb|sch|dmt|sys|lib)_/i.test(k)) continue;
  names.push(k);
  const m = eda[k];
  if (m && typeof m === 'object') {
    const fns = [];
    for (const n of Object.keys(m)) if (typeof m[n] === 'function') fns.push(n);
    out.modules[k] = fns.slice(0, 120);
  }
}
out.has = names;
return out;
"""

JS_CURRENT = r"""
const p = await eda.dmt_Project.getCurrentProjectInfo();
const d = await eda.dmt_SelectControl.getCurrentDocumentInfo();
return {project: p, document: d};
"""

JS_DUMP_PCB = r"""
const info = await eda.dmt_SelectControl.getCurrentDocumentInfo();
const res = {info, primitives: {}};
const groups = ['pcb_PrimitiveLine','pcb_PrimitiveVia','pcb_PrimitivePad',
                'pcb_PrimitiveComponent','pcb_PrimitivePour','pcb_PrimitiveString'];
for (const g of groups) {
  const m = eda[g];
  if (!m) { res.primitives[g] = {error: 'module_missing'}; continue; }
  let fn = null;
  for (const cand of ['getAll','getAllPrimitives','list']) {
    if (typeof m[cand] === 'function') { fn = cand; break; }
  }
  if (!fn) { res.primitives[g] = {error: 'no_list_api', methods: Object.keys(m)}; continue; }
  try {
    const arr = await m[fn]();
    res.primitives[g] = {count: (arr||[]).length,
                         sample: (arr||[]).slice(0, 3)};
  } catch (e) { res.primitives[g] = {error: String(e)}; }
}
return res;
"""

JS_DRC = r"""
const m = eda.pcb_Drc;
if (!m) return {error: 'pcb_Drc 模块不存在（版本差异）'};
const out = {has: Object.keys(m)};
for (const cand of ['check','runDrc','checkDrc']) {
  if (typeof m[cand] === 'function') {
    try { out[cand] = await m[cand](false, false, true); }
    catch (e) { out[cand+'_error'] = String(e); }
  }
}
return out;
"""

JS_SHOT = r"""
const d = await eda.dmt_SelectControl.getCurrentDocumentInfo();
const blob = await eda.dmt_EditorControl.getCurrentRenderedAreaImage(d.tabId);
if (!blob) return null;
const buf = await blob.arrayBuffer();
const bytes = new Uint8Array(buf);
let bin = '';
for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
return btoa(bin);
"""


def _http(url: str, data: dict | None = None, timeout: float = 60.0):
    body = None if data is None else json.dumps(data).encode("utf-8")
    req = urllib.request.Request(url, data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def find_bridge(timeout: float = 1.2) -> dict | None:
    for port in PORTS:
        try:
            h = _http(f"http://127.0.0.1:{port}/health", timeout=timeout)
            if isinstance(h, dict) and h.get("service") == "easyeda-bridge":
                return {"port": port, **h}
        except (urllib.error.URLError, OSError, json.JSONDecodeError):
            continue
    return None


def execute(port: int, code: str, timeout: float = 90.0) -> dict:
    try:
        res = _http(f"http://127.0.0.1:{port}/execute", {"code": code}, timeout=timeout)
    except urllib.error.HTTPError as e:
        # HTTP 500 可能是「部分成功」，必须读回再判断
        return {"ok": False, "http": e.code, "error": "HTTP 500（可能已部分生效，先 dump 读回）"}
    except (urllib.error.URLError, OSError) as e:
        return {"ok": False, "error": str(e)}
    return res if isinstance(res, dict) else {"ok": True, "result": res}


def health() -> dict:
    h = find_bridge()
    if not h:
        return {"ok": False, "error": "没有找到 easyeda-bridge（检查扩展是否允许外部交互/端口 49620-49629）"}
    return {"ok": True, **h}


def probe() -> dict:
    h = find_bridge()
    if not h:
        return {"ok": False, "error": "bridge 未连接"}
    return execute(h["port"], JS_PROBE)


def current() -> dict:
    h = find_bridge()
    if not h:
        return {"ok": False, "error": "bridge 未连接"}
    return execute(h["port"], JS_CURRENT)


def dump_pcb(out_dir: str) -> dict:
    h = find_bridge()
    if not h:
        return {"ok": False, "error": "bridge 未连接"}
    res = execute(h["port"], JS_DUMP_PCB)
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "easyeda-pcb-dump.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=2)
    return {"ok": bool(res.get("ok")), "path": path, "raw": res.get("result")}


def run_drc() -> dict:
    h = find_bridge()
    if not h:
        return {"ok": False, "error": "bridge 未连接"}
    return execute(h["port"], JS_DRC)


def shot(out_dir: str, name: str = "easyeda-pcb.png") -> dict:
    h = find_bridge()
    if not h:
        return {"ok": False, "error": "bridge 未连接"}
    import base64
    res = execute(h["port"], JS_SHOT)
    b64 = res.get("result") if isinstance(res, dict) else None
    if not b64:
        return {"ok": False, "error": "截图返回空（屏幕休眠时会是全黑）"}
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, name)
    with open(path, "wb") as f:
        f.write(base64.b64decode(b64))
    from .render import check_png
    return {"ok": True, "path": path, "valid": check_png(path)}


def exec_js(code: str, yes: bool = False) -> dict:
    if not yes:
        return {"ok": False, "dry_run": True, "hint": "确认后加 --yes 执行", "code": code}
    h = find_bridge()
    if not h:
        return {"ok": False, "error": "bridge 未连接"}
    return execute(h["port"], code)


# --------------------------------------------------------------------------- #
# typed ops 模板（版本自适应：先 probe，再按存在的 API 选择调用方式）
# --------------------------------------------------------------------------- #
OPS = {
    "add_track": r"""
// 参数：layer,netName,points(mm 数组 [[x,y],...]),width
// 说明：不同版本 API 名不同，这里按 probe 结果挑一个存在的模块
function pick(names){ for (const n of names) if (eda[n]) return eda[n]; return null; }
const mod = pick(['pcb_SourcePrimitiveLine','pcb_PrimitiveLine']);
if (!mod) return {error:'没有找到走线 API，请先 probe'};
const out = [];
for (let i=0;i<POINTS.length-1;i++){
  const a=POINTS[i], b=POINTS[i+1];
  const r = await mod.add({ layer: LAYER, net: NET, width: WIDTH,
      startX: a[0]*10000, startY: a[1]*10000, endX: b[0]*10000, endY: b[1]*10000 });
  out.push(r);
}
return {ok:true, created: out.length, results: out};
""",
    "add_via": r"""
function pick(names){ for (const n of names) if (eda[n]) return eda[n]; return null; }
const mod = pick(['pcb_SourcePrimitiveVia','pcb_PrimitiveVia']);
if (!mod) return {error:'没有找到过孔 API，请先 probe'};
const r = await mod.add({ net: NET, x: X*10000, y: Y*10000,
    holeDiameter: DRILL, viaDiameter: SIZE });
return {ok:true, result:r};
""",
}


def render_op(name: str, params: dict) -> str:
    tpl = OPS.get(name)
    if not tpl:
        raise KeyError(f"未知 op：{name}（可用：{list(OPS)}）")
    code = tpl
    for k, v in params.items():
        code = code.replace(k.upper(), json.dumps(v, ensure_ascii=False))
    return code


def apply_ops(ops: list[dict], yes: bool = False) -> dict:
    """按顺序执行 typed ops（默认 dry-run），每步前检查 API 是否存在。"""
    results = []
    for op in ops:
        name = op.get("op")
        params = op.get("params") or {}
        try:
            code = render_op(name, params)
        except KeyError as e:
            results.append({"op": name, "ok": False, "error": str(e)})
            continue
        if not yes:
            results.append({"op": name, "ok": True, "dry_run": True, "code": code})
            continue
        h = find_bridge()
        if not h:
            results.append({"op": name, "ok": False, "error": "bridge 未连接"})
            continue
        r = execute(h["port"], "(async function(eda){\n" + code + "\n})")
        results.append({"op": name, "ok": bool(r.get("ok")), "result": r})
    return {"ok": all(x.get("ok") for x in results), "results": results}


def status() -> dict:
    h = find_bridge()
    return {"bridge": h, "hint": "PC: 装 Run API Gateway 扩展并勾选允许外部交互；"
                                 "node scripts/bridge-server.mjs；python -m pcbforge bridge health"}
