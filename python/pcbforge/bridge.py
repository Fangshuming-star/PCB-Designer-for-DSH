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
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

PORTS = range(49620, 49630)
SERVICE_ID = "easyeda-bridge"
BRIDGE_SERVER_ENVS = ("PCB_FORGE_BRIDGE_SERVER", "EASYEDA_BRIDGE_SERVER")
NODE_ENVS = ("PCB_FORGE_NODE", "NODE_EXE")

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


def find_bridge(timeout: float = 1.2, port: int | None = None) -> dict | None:
    """扫描 49620–49629，返回带 port 的 /health 响应；找不到返回 None。

    只认 `service == "easyeda-bridge"` 的端点，避免把别的开发服务器当桥。
    """
    ports = [port] if port else list(PORTS)
    for p in ports:
        try:
            h = _http(f"http://127.0.0.1:{p}/health", timeout=timeout)
            if isinstance(h, dict) and h.get("service") == SERVICE_ID:
                return {"port": p, **h}
        except (urllib.error.URLError, OSError, json.JSONDecodeError, ValueError):
            continue
    return None


def bridge_dict(h: dict | None) -> dict:
    """把 /health 压成稳定契约：port/status/edaConnected/edaWindowCount。"""
    if not h:
        return {"port": None, "status": "down", "edaConnected": False,
                "edaWindowCount": 0, "activeWindowId": None}
    try:
        count = int(h.get("edaWindowCount") or 0)
    except (TypeError, ValueError):
        count = 0
    return {
        "port": h.get("port"),
        "status": h.get("status") or ("ok" if h.get("service") == SERVICE_ID else "down"),
        "service": h.get("service"),
        "edaConnected": bool(h.get("edaConnected")) or count > 0,
        "edaWindowCount": count,
        "activeWindowId": h.get("activeWindowId"),
        "pendingRequests": h.get("pendingRequests"),
    }


def execute(port: int, code: str, timeout: float = 90.0) -> dict:
    """在 EDA 里执行 JS，返回统一结构 `{ok, result, error?}`。

    桥的 /execute 成功时是 `{success:true, result}`；以前直接把原始响应当结果，
    调用方按 `ok` 判断会永远失败。这里统一归一化，失败时保留 HTTP 状态与回包。
    """
    try:
        raw = _http(f"http://127.0.0.1:{port}/execute", {"code": code}, timeout=timeout)
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "ignore")[:800]
        except Exception:  # noqa: BLE001
            pass
        msg = ""
        try:
            payload = json.loads(body) if body else {}
            msg = str(payload.get("error") or "")
        except json.JSONDecodeError:
            msg = body
        # HTTP 500 可能是「部分成功」，必须读回再判断；不能当成完全没发生
        return {"ok": False, "http": e.code,
                "error": msg or f"HTTP {e.code}（可能已部分生效，先 dump 读回）",
                "raw": body}
    except (urllib.error.URLError, OSError) as e:
        return {"ok": False, "error": str(e)}
    if not isinstance(raw, dict):
        return {"ok": True, "result": raw}
    if raw.get("success") is False:
        return {"ok": False, "error": str(raw.get("error") or "EDA 执行失败"), "raw": raw}
    return {"ok": True, "result": raw.get("result"),
            "windowId": raw.get("windowId"), "raw": raw}


def health() -> dict:
    h = find_bridge()
    if not h:
        return {"ok": False, "ready": False, "bridge": bridge_dict(None),
                "error": "没有找到 easyeda-bridge（检查扩展是否允许外部交互/端口 49620-49629）",
                "next": next_steps(bridge_found=False)}
    b = bridge_dict(h)
    return {"ok": True, "ready": b["edaConnected"], "bridge": b,
            "next": [] if b["edaConnected"] else next_steps(bridge_found=True)}


# --------------------------------------------------------------------------- #
# 自动启动 bridge-server.mjs / 定位 EDA
# --------------------------------------------------------------------------- #
_SKIP_DIRS = {
    "node_modules", ".git", "__pycache__", ".venv", "venv", "env", "dist", "build",
    "_tmp", "tests", "tmp",  # 测试夹具里的副本不是正式脚本
    "$recycle.bin", "system volume information", "windows", "winsxs", "cache.x64.3",
    "cache.model.2", "appdata", "programdata", ".cache", ".npm", ".pnpm-store",
}
_BRIDGE_SERVER_CACHE: list[str] | None = None
_BRIDGE_CACHE_KEY: tuple | None = None
_bridge_proc: subprocess.Popen | None = None


def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(os.path.expanduser(str(path))))


def _search_roots() -> list[str]:
    repo = Path(__file__).resolve().parents[2]
    home = Path.home()
    dsh_home = os.environ.get("DSH_HOME") or str(home / ".dsh")
    raw = [
        os.getcwd(),
        str(repo),
        str(repo.parent),
        str(Path(dsh_home)),
        str(home),
        str(home / "Desktop"),
        str(home / "Documents"),
    ]
    out: list[str] = []
    seen: set[str] = set()
    for p in raw:
        try:
            p = os.path.abspath(os.path.expanduser(p))
        except (OSError, ValueError):
            continue
        if not os.path.isdir(p):
            continue
        key = _norm(p)
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


def _walk_for_bridge(root: str, max_depth: int = 8, time_budget: float = 3.0,
                     max_dirs: int = 6000) -> list[str]:
    """有界遍历找 bridge-server.mjs：限深度/目录数/时间，跳过噪声目录。"""
    root = os.path.abspath(root)
    if not os.path.isdir(root):
        return []
    t0 = time.time()
    seen = 0
    hits: list[str] = []
    base = root.rstrip("\\/")
    for dirpath, dirnames, filenames in os.walk(base):
        seen += 1
        if seen > max_dirs or time.time() - t0 > time_budget:
            dirnames[:] = []
            break
        rel = dirpath[len(base):]
        depth = rel.count(os.sep)
        if depth >= max_depth:
            dirnames[:] = []
        else:
            dirnames[:] = [d for d in dirnames
                           if d.lower() not in _SKIP_DIRS and not d.startswith(".")]
        if "bridge-server.mjs" in filenames:
            hits.append(os.path.join(dirpath, "bridge-server.mjs"))
    return hits


def bridge_server_candidates(roots: list[str] | None = None, scan: bool = True,
                             use_cache: bool = True) -> list[str]:
    """按优先级返回存在的 bridge-server.mjs 路径（只返回真实存在的文件）。"""
    global _BRIDGE_SERVER_CACHE, _BRIDGE_CACHE_KEY
    roots = [os.path.abspath(r) for r in (roots if roots is not None else _search_roots())]
    key = (tuple(roots), bool(scan))
    if use_cache and _BRIDGE_SERVER_CACHE is not None and _BRIDGE_CACHE_KEY == key:
        return list(_BRIDGE_SERVER_CACHE)

    out: list[str] = []

    def add(p: str) -> None:
        if not p:
            return
        p = os.path.abspath(os.path.expanduser(str(p).strip().strip('"')))
        if os.path.isfile(p) and _norm(p) not in {_norm(x) for x in out}:
            out.append(p)

    for name in BRIDGE_SERVER_ENVS:
        raw = os.environ.get(name, "").strip()
        if raw:
            add(raw)
            # 允许环境变量指向目录（脚本放在其中）
            if os.path.isdir(raw):
                add(os.path.join(raw, "bridge-server.mjs"))
                add(os.path.join(raw, "scripts", "bridge-server.mjs"))
    for root in roots:
        add(os.path.join(root, "scripts", "bridge-server.mjs"))
        add(os.path.join(root, "skills", "easyeda-api", "scripts", "bridge-server.mjs"))
        add(os.path.join(root, "easyeda-api-skill", "scripts", "bridge-server.mjs"))
        add(os.path.join(root, ".pcbforge", "bridge-server.mjs"))
    if scan:
        for root in roots[:5]:
            for hit in _walk_for_bridge(root):
                add(hit)
    _BRIDGE_SERVER_CACHE = list(out)
    _BRIDGE_CACHE_KEY = key
    return list(out)


def reset_candidate_cache() -> None:
    """测试/排查用：清掉候选路径缓存。"""
    global _BRIDGE_SERVER_CACHE, _BRIDGE_CACHE_KEY
    _BRIDGE_SERVER_CACHE = None
    _BRIDGE_CACHE_KEY = None


def find_node() -> str | None:
    for name in NODE_ENVS:
        raw = os.environ.get(name, "").strip().strip('"')
        if raw and os.path.isfile(raw):
            return raw
    which = shutil.which("node")
    if which:
        return which
    if os.name == "nt":
        cands = [
            os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "nodejs", "node.exe"),
            os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                         "nodejs", "node.exe"),
            os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "nodejs", "node.exe"),
        ]
        for c in cands:
            if c and os.path.isfile(c):
                return c
    return None


def bridge_log_path(project: str | None = None) -> str:
    """日志优先写工程 `.pcbforge/bridge.log`，其次 DSH_HOME，最后临时目录。"""
    cands: list[str] = []
    if project:
        cands.append(os.path.join(os.path.abspath(project), ".pcbforge", "bridge.log"))
    home = os.environ.get("DSH_HOME") or os.path.join(os.path.expanduser("~"), ".dsh")
    cands.append(os.path.join(home, ".pcbforge", "bridge.log"))
    cands.append(os.path.join(tempfile.gettempdir(), "pcbforge-bridge.log"))
    for c in cands:
        try:
            os.makedirs(os.path.dirname(c), exist_ok=True)
            with open(c, "a", encoding="utf-8"):
                pass
            return c
        except OSError:
            continue
    return cands[-1]


def _spawn_bridge(node: str, server: str, log_path: str) -> subprocess.Popen:
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    flags = 0
    kwargs: dict = {}
    if os.name == "nt":
        flags = (getattr(subprocess, "DETACHED_PROCESS", 0)
                 | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                 | getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        kwargs["start_new_session"] = True
    with open(log_path, "ab") as log:
        log.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} start "
                  f"{node} {server} ===\n".encode("utf-8", "ignore"))
        log.flush()
        return subprocess.Popen(
            [node, server], cwd=os.path.dirname(server) or None,
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            creationflags=flags, close_fds=True, **kwargs)


def _launch_flags() -> int:
    if os.name != "nt":
        return 0
    return (getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _eda_name_match(name: str) -> bool:
    low = name.lower()
    if not any(k in low for k in ("lceda", "easyeda", "嘉立创", "eda-pro", "eda pro")):
        return False
    return not any(k in low for k in ("unins", "uninstall", "update", "crash", "report",
                                      "helper", "elevate", "vc_redist", "node"))


def eda_launch_candidates(roots: list[str] | None = None) -> list[dict]:
    """在常见安装位置找 EasyEDA Pro 可执行文件或开始菜单快捷方式。"""
    found: list[dict] = []
    env_exe = os.environ.get("PCB_FORGE_EDA_EXE", "").strip().strip('"')
    if env_exe and os.path.isfile(env_exe):
        found.append({"path": env_exe, "kind": "exe", "source": "PCB_FORGE_EDA_EXE"})
    if roots is None:
        roots = []
        for env in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)"):
            p = os.environ.get(env)
            if p and os.path.isdir(p):
                roots.append(p)
        home = os.path.expanduser("~")
        for p in (os.path.join(home, "Desktop"),
                  os.path.join(home, "AppData", "Local", "Programs")):
            if os.path.isdir(p):
                roots.append(p)
    seen: set[str] = set()
    for root in roots:
        if not os.path.isdir(root):
            continue
        t0 = time.time()
        count = 0
        for dirpath, dirnames, filenames in os.walk(root):
            count += 1
            if count > 900 or time.time() - t0 > 3.0:
                dirnames[:] = []
                break
            rel = dirpath[len(root.rstrip("\\/")):]
            if rel.count(os.sep) >= 3:
                dirnames[:] = []
            else:
                dirnames[:] = [d for d in dirnames
                               if d.lower() not in _SKIP_DIRS and not d.startswith(".")]
            for fn in filenames:
                full = os.path.join(dirpath, fn)
                low = fn.lower()
                if low.endswith(".exe") and _eda_name_match(fn) and _norm(full) not in seen:
                    seen.add(_norm(full))
                    found.append({"path": full, "kind": "exe", "source": root})
                elif low.endswith(".lnk") and _eda_name_match(fn) and _norm(full) not in seen:
                    seen.add(_norm(full))
                    found.append({"path": full, "kind": "lnk", "source": root})
    return found


def launch_eda_app(wait: float = 0.0) -> dict:
    """启动 EasyEDA Pro；找不到安装位置就明确返回 next steps，不假装成功。"""
    cands = eda_launch_candidates()
    if not cands:
        return {"ok": False, "started": False,
                "error": "没有找到嘉立创EDA专业版可执行文件/快捷方式",
                "searched": ["%LOCALAPPDATA%", "%ProgramFiles%", "%ProgramFiles(x86)%",
                             "~/Desktop", "~/AppData/Local/Programs"],
                "next": ["手动启动桌面版嘉立创EDA专业版",
                         "或设置环境变量 PCB_FORGE_EDA_EXE 指向可执行文件"]}
    chosen = cands[0]
    try:
        if chosen["kind"] == "lnk":
            if os.name != "nt" or not hasattr(os, "startfile"):
                return {"ok": False, "started": False, "candidate": chosen,
                        "error": "当前平台不支持通过快捷方式启动"}
            os.startfile(chosen["path"])  # type: ignore[attr-defined]  # noqa: S606
        else:
            subprocess.Popen([chosen["path"]], cwd=os.path.dirname(chosen["path"]),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, creationflags=_launch_flags(),
                             close_fds=True)
    except OSError as e:
        return {"ok": False, "started": False, "candidate": chosen, "error": str(e),
                "next": ["手动启动嘉立创EDA专业版"]}
    result = {"ok": True, "started": True, "candidate": chosen,
              "candidates": cands[:5]}
    if wait and wait > 0:
        deadline = time.time() + float(wait)
        while time.time() < deadline:
            h = find_bridge(timeout=0.8)
            if h and h.get("edaConnected"):
                result["edaConnected"] = True
                break
            time.sleep(0.5)
        result.setdefault("edaConnected", bool(
            (find_bridge(timeout=0.8) or {}).get("edaConnected")))
    return result


def eda_windows(port: int | None = None) -> dict:
    h = find_bridge(port=port) if port is None else {"port": port}
    if not h:
        return {"ok": False, "windows": [], "count": 0,
                "error": "bridge 未运行（先 `python -m pcbforge bridge ensure`）"}
    try:
        raw = _http(f"http://127.0.0.1:{h['port']}/eda-windows", timeout=4.0)
    except (urllib.error.HTTPError, urllib.error.URLError, OSError,
            json.JSONDecodeError) as e:
        return {"ok": False, "port": h["port"], "windows": [], "count": 0,
                "error": str(e)}
    windows = raw.get("windows") if isinstance(raw, dict) else []
    return {"ok": True, "port": h["port"], "windows": windows or [],
            "count": int((raw or {}).get("count") or len(windows or [])),
            "activeWindowId": (raw or {}).get("activeWindowId")}


def select_window(window_id: str, port: int | None = None) -> dict:
    if not window_id:
        return {"ok": False, "error": "缺 window_id"}
    h = find_bridge(port=port) if port is None else {"port": port}
    if not h:
        return {"ok": False, "error": "bridge 未运行"}
    try:
        raw = _http(f"http://127.0.0.1:{h['port']}/eda-windows/select",
                    {"windowId": window_id}, timeout=5.0)
    except (urllib.error.HTTPError, urllib.error.URLError, OSError,
            json.JSONDecodeError) as e:
        return {"ok": False, "error": str(e)}
    return {"ok": bool((raw or {}).get("success")), "port": h["port"],
            "windowId": window_id, "raw": raw}


def next_steps(bridge_found: bool = False) -> list[str]:
    """把「接不上」拆成可执行步骤，错误信息里直接带出来。"""
    if not bridge_found:
        return [
            "确认已安装 Node.js 18+（`node --version`）",
            "指定 bridge-server.mjs：设置 PCB_FORGE_BRIDGE_SERVER，或把脚本放到 "
            "<repo>/scripts/bridge-server.mjs，或放在 easyeda-api-skill/scripts/ 下",
            "运行 `python -m pcbforge bridge ensure`（自动启动并等待 /health）",
            "安装嘉立创EDA 的 Run API Gateway 扩展（run-api-gateway.eext）",
        ]
    return [
        "打开桌面版嘉立创EDA专业版（浏览器版不支持 Run API）",
        "安装并启用 run-api-gateway.eext 扩展",
        "扩展设置里勾选「允许外部交互」并保持 EDA 窗口打开",
        "运行 `python -m pcbforge eda status` 复核",
    ]


def ensure(project: str | None = None, launch_eda: bool = False,
           wait: float = 15.0) -> dict:
    """确保 bridge 可用：先找，找不到就自动启动 bridge-server.mjs 并等 /health。

    返回真实状态，不抛异常：
      {ok, ready, bridge:{port,status,edaConnected,edaWindowCount}, next:[...]}
    """
    from . import settings as _settings
    backend = _settings.backend()   # env 优先，其次 $DSH_HOME/.pcbforge/config.json
    if backend in ("none", "off", "disabled", "kicad", "altium"):
        return {"ok": False, "ready": False, "bridge": bridge_dict(None),
                "started": False, "server": None, "node": None, "log": None,
                "error": f"PCB_FORGE_EDA_BACKEND={backend}：已禁用嘉立创 EDA 联调",
                "next": ["需要嘉立创 EDA 时设 PCB_FORGE_EDA_BACKEND=auto 或 jlc",
                         "本地布局/布线/KiCad/Gerber 导出不依赖 EDA"]}
    global _bridge_proc  # 保留句柄，避免子进程对象被回收
    wait = max(1.0, float(wait or 15.0))
    h = find_bridge()
    started = False
    server = None
    node = None
    log_path = None
    pid = None
    if not h:
        cands = bridge_server_candidates()
        node = find_node()
        if not cands:
            return {"ok": False, "ready": False, "bridge": bridge_dict(None),
                    "started": False, "node": node,
                    "searched_roots": _search_roots(),
                    "error": "没有找到 bridge-server.mjs；设置 PCB_FORGE_BRIDGE_SERVER "
                             "或放到 <repo>/scripts/bridge-server.mjs",
                    "next": next_steps(bridge_found=False)}
        server = cands[0]
        if not node:
            return {"ok": False, "ready": False, "bridge": bridge_dict(None),
                    "started": False, "server": server,
                    "error": "找到了 bridge-server.mjs，但没有找到 node（Node.js 18+）",
                    "next": next_steps(bridge_found=False)}
        log_path = bridge_log_path(project)
        try:
            proc = _spawn_bridge(node, server, log_path)
            _bridge_proc = proc
            pid = getattr(proc, "pid", None)
            started = True
        except OSError as e:
            return {"ok": False, "ready": False, "bridge": bridge_dict(None),
                    "started": False, "server": server, "node": node,
                    "log": log_path, "error": f"启动 bridge 失败：{e}",
                    "next": next_steps(bridge_found=False)}
        deadline = time.time() + wait
        while time.time() < deadline:
            h = find_bridge(timeout=0.6)
            if h:
                break
            time.sleep(0.35)
    b = bridge_dict(h)
    ready = b["edaConnected"]
    launch_result = None
    if launch_eda_app and not ready:
        launch_result = launch_eda_app(wait=20.0)
        h2 = find_bridge(timeout=1.0)
        if h2:
            h = h2
            b = bridge_dict(h)
            ready = b["edaConnected"]
    result = {
        "ok": bool(h) and ready,
        "ready": ready,
        "bridge": b,
        "started": started,
        "server": server,
        "node": node or find_node(),
        "log": log_path,
        "pid": pid,
        "next": [] if ready else next_steps(bridge_found=bool(h)),
    }
    if h and not ready:
        result["error"] = "bridge 在跑，但没有 EDA 窗口连接"
    if launch_result is not None:
        result["launch_eda"] = launch_result
    if h:
        w = eda_windows(h["port"])
        result["windows"] = w.get("windows") or []
        result["eda_window_count"] = w.get("count", b["edaWindowCount"])
    return result


def select_for_project(project_uuid: str) -> dict:
    """多开 EDA 时按「当前打开的工程 uuid」选窗口，而不是用 bridge 的 active。

    实测：一个客户端开两个窗口时，/execute 走的是 active 窗口；如果那不是目标工程，
    所有 PCB 图元 API 会返回 null（报 "Cannot read properties of null"）。
    """
    h = find_bridge()
    if not h:
        return {"ok": False, "error": "bridge 未运行"}
    port = h["port"]
    if not project_uuid:
        return {"ok": True, "windowId": h.get("activeWindowId"), "switched": False}
    try:
        ws = (eda_windows(port).get("windows") or [])
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"读窗口失败：{e}"}
    if len(ws) <= 1:
        return {"ok": True, "windowId": (ws[0] or {}).get("windowId") if ws else None,
                "switched": False}
    probe_code = ("const p = await eda.dmt_Project.getCurrentProjectInfo();"
                  "return {uuid: p && p.uuid};")
    for w in ws:
        wid = w.get("windowId")
        if not wid:
            continue
        try:
            select_window(wid, port)
            res = execute(port, probe_code, timeout=15)
        except Exception:  # noqa: BLE001
            continue
        cur = (res.get("result") or {}).get("uuid") if res.get("ok") else None
        if cur == project_uuid:
            return {"ok": True, "windowId": wid, "switched": True}
    return {"ok": False, "error": "没有窗口打开目标工程",
            "windows": [w.get("windowId") for w in ws],
            "next": ["在 EDA 里打开目标工程，或关掉多余窗口"]}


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


def status(project: str | None = None) -> dict:
    """旧入口：只读状态（不自动启动）。补上稳定契约与下一步。"""
    h = find_bridge()
    b = bridge_dict(h)
    windows = eda_windows(h["port"]).get("windows") if h else []
    return {
        "ok": bool(h),
        "ready": b["edaConnected"],
        "bridge": b,
        "windows": windows or [],
        "node": find_node(),
        "bridge_server_candidates": bridge_server_candidates(scan=False),
        "next": [] if b["edaConnected"] else next_steps(bridge_found=bool(h)),
        "hint": "自动启动：`python -m pcbforge bridge ensure`；只读检查：`python -m pcbforge eda status`",
    }


# --------------------------------------------------------------------------- #
# 嘉立创扩展注入的 external API（EDA Agent Connector / 橡皮筋 / 工具箱…）
# --------------------------------------------------------------------------- #
JS_EXTERNAL = r"""
const out = {available: false, namespaces: {}, help: {}};
try {
  if (typeof external === 'undefined' || !external) return out;
  out.available = true;
  for (const ns of Object.keys(external)) {
    try {
      const api = external[ns];
      out.namespaces[ns] = Object.keys(api || {});
    } catch (e) { out.namespaces[ns] = []; }
  }
  for (const ns of Object.keys(out.namespaces)) {
    for (const api of out.namespaces[ns]) {
      try {
        if (eda && eda.sys_Help && typeof eda.sys_Help.help === 'function') {
          const h = await eda.sys_Help.help('external', ns, api);
          if (h) out.help[ns + '.' + api] = h;
        }
      } catch (e) { /* 无 help 元数据不影响调用 */ }
    }
  }
} catch (e) { out.error = String(e); }
return out;
"""


def external_apis() -> dict:
    """列出当前 EDA 页面上扩展注册的 external API（只读）。"""
    h = find_bridge()
    if not h:
        return {"ok": False, "error": "bridge 未连接", "next": next_steps(bridge_found=False)}
    res = execute(h["port"], JS_EXTERNAL)
    return res


def call_external(namespace: str, api: str, args: list | None = None,
                  yes: bool = False) -> dict:
    """调用扩展注入的 external.<namespace>.<api>(...args)。

    默认 dry-run；只允许调用已注册的 API，不拼接任意 JS。参数必须是 JSON 数组。
    """
    args = list(args or [])
    code = ("const out={ok:false};\n"
            "try {\n"
            f"  const ns=external[{json.dumps(namespace)}];\n"
            f"  if(!ns) return {{ok:false,error:'namespace 未注册'}};\n"
            f"  const fn=ns[{json.dumps(api)}];\n"
            f"  if(typeof fn!=='function') return {{ok:false,error:'api 未注册'}};\n"
            f"  const r=await fn(...{json.dumps(args, ensure_ascii=False)});\n"
            "  return {ok:true,result:r};\n"
            "} catch(e){ return {ok:false,error:String(e)}; }\n")
    if not yes:
        return {"ok": False, "dry_run": True, "hint": "确认后加 --yes 调用扩展 API",
                "namespace": namespace, "api": api, "args": args, "code": code}
    h = find_bridge()
    if not h:
        return {"ok": False, "error": "bridge 未连接", "next": next_steps(bridge_found=False)}
    return execute(h["port"], "(async function(eda){\n" + code + "\n})")


JS_EXTENSIONS_INDEX = r"""
const out = {items: [], error: null};
try {
  const dbs = await indexedDB.databases();
  const dbInfo = (dbs || []).find(d => (d.name || '').indexOf('User_') === 0);
  if (!dbInfo) return {items: [], error: '没有找到 EDA 扩展数据库'};
  const req = indexedDB.open(dbInfo.name);
  const db = await new Promise((res, rej) => { req.onsuccess = () => res(req.result); req.onerror = () => rej(req.error); });
  if (!db.objectStoreNames.contains('extensionsIndex')) return {items: [], error: 'extensionsIndex 不存在'};
  const tx = db.transaction('extensionsIndex', 'readonly');
  const st = tx.objectStore('extensionsIndex');
  const all = await new Promise((res, rej) => { const r = st.getAll(); r.onsuccess = () => res(r.result); r.onerror = () => rej(r.error); });
  let cfg = {};
  try {
    const tx2 = db.transaction('extensionsUserConfig', 'readonly');
    const st2 = tx2.objectStore('extensionsUserConfig');
    const all2 = await new Promise((res, rej) => { const r = st2.getAll(); r.onsuccess = () => res(r.result); r.onerror = () => rej(r.error); });
    for (const c of all2 || []) cfg[c.uuid || c.key || c.name] = c;
  } catch (e) { /* 配置读不到不影响列出扩展 */ }
  out.items = (all || []).map((r) => {
    const c = r.config || r;
    const h = c.headerMenus || r.headerMenus || {};
    const menus = [];
    for (const env of Object.keys(h)) {
      for (const top of (h[env] || [])) {
        menus.push({env, title: top.title, items: (top.menuItems || []).map(x => ({id: x.id, title: x.title, registerFn: x.registerFn}))});
      }
    }
    const cu = cfg[c.uuid] || cfg[r.uuid] || {};
    return {
      uuid: c.uuid || r.uuid, name: c.name || r.name, displayName: c.displayName || r.displayName,
      version: c.version || r.version, publisher: c.publisher || r.publisher,
      description: c.description || r.description, entry: c.entry || r.entry,
      enabled: cu.enabled !== false && cu.disabled !== true,
      menus,
    };
  });
  db.close();
} catch (e) { out.error = String(e); }
return out;
"""


def extension_index() -> dict:
    """读取 EDA 本地扩展索引（只读，不依赖 external API 是否注册）。"""
    h = find_bridge()
    if not h:
        return {"ok": False, "error": "bridge 未连接", "next": next_steps(bridge_found=False)}
    return execute(h["port"], JS_EXTENSIONS_INDEX)
