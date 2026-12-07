"""嘉立创 EDA 专业版**官方命令行客户端**适配器（1.6.0 新增的第三条宿主通道）。

依据（唯一权威）
----------------
* 官方文档本地副本：`prodocs.lceda.cn/storage/texts/api/guide/cli-for-ai.md`
  （下称「CLI 文档」，§2/§4.4/§6/§9.5/§9.6/§13 等章节号均指它）。
  **安装后的 `--help` 永远优先于文档**；本模块只把「命令名/信封结构」当契约，
  具体 API 签名一律由生成脚本在运行时 `doc api` 校验或由调用方 probe。
* 与既有通道的分工：
  - `bridge.py`（Run API Gateway）：适合「已经在跑的 GUI 窗口」里做交互式读写；
  - `eda.py`（扩展 API）：既有原理图落图/导入流程，依赖装扩展；
  - **本模块（官方 CLI）**：不装任何扩展，靠 `open/invoke/format validate/doc api`
    从零建工程、批量写 Source 数据、导出制造文件；适合「脚本化重建整套设计」。

产出与安全边界（fail-closed）
-----------------------------
* **默认 dry-run**：只生成 `.js`、写 `checks/edacli.json` 与 `reports/edacli.md`，
  不 spawn 客户端；只有显式 `--yes` 才真正执行（dry-run 退出码 3 = 需人工确认）。
* 只操作**自己的会话**：先 `open` 再用 `session close --destroy` 收尾；用户的会话
  一律不关（CLI 文档 §2.9）。不传 `--headless false` 乱开窗。
* 绝不自动下载/安装客户端（CLI 文档 §4.1）；找不到就返回结构化中文错误。
* **引脚连接点只能来自 `SCH_SourcePin.getGeometry()`**（CLI 文档 §2.4 硬规则）；
  生成的脚本里不出现任何「自己算出来的引脚坐标」，只组合 API 返回的点。
* 所有子进程都带超时，超时/`ENAMETOOLONG`/`versionMatch:false` 等按 CLI 文档 §13
  转成结构化错误 + 中文排障提示。
"""
from __future__ import annotations

import errno
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from string import Template
from typing import Any, Iterable

from . import util

SCHEMA = "pcbforge/edacli/1"

# 可执行文件发现：环境变量优先级最高，其次是国内版/国际版命令名（CLI 文档 §4.1）
EXE_ENV = "PCB_FORGE_EDA_EXE"
EXE_NAMES = ("lceda-pro", "easyeda-pro")

# CLI 文档 §6.3：`--code` 受操作系统命令行长度限制（Windows ~32KB），超了 spawn 阶段
# 直接 ENAMETOOLONG 且没有 JSON 信封。构建器因此一律走 `--code-file`。
MAX_COMMAND_LINE = 32000
MAX_INVOKE_TIMEOUT_MS = 86400000
DEFAULT_INVOKE_TIMEOUT_MS = 60000
DEFAULT_STEP_TIMEOUT_MS = 180000

# CLI 文档 §2.5：大批量器件必须分批 invoke，20–25 颗/批。
BATCH_COMPONENTS = 20
BATCH_NETS = 60
BATCH_TRACKS = 80
BATCH_VIAS = 50

SUBCOMMANDS = ("doctor", "open", "sessions", "invoke", "validate",
               "build-sch", "build-pcb", "close", "workflow")

# mm -> mil（嘉立创 PCB API 单位），与现有 eda.py 的换算保持一致
_MM_TO_MIL = 39.37007874015748


# --------------------------------------------------------------------------- #
# 排障提示（CLI 文档 §13）
# --------------------------------------------------------------------------- #
_HINTS: dict[str, list[str]] = {
    "EXE_MISSING": [
        "装桌面版客户端或设 PCB_FORGE_EDA_EXE 指向 lceda-pro/easyeda-pro",
        "不要自动下载安装：客户端由用户从官网安装（CLI 文档 §4.1）",
        "也可以直接给完整路径，或把安装目录加入 PATH（CLI 文档 §13）",
    ],
    "COMMAND_NOT_FOUND": [
        "命令没找到：用可执行文件的绝对路径，或把安装目录加入 PATH",
        "或设 PCB_FORGE_EDA_EXE 指向客户端可执行文件（CLI 文档 §13）",
    ],
    "NOT_CONNECTED": [
        "没有运行中的编辑器：先启动桌面版嘉立创EDA专业版",
        "或用 `pcbforge edacli open --yes` 建一个自己的会话再重试",
    ],
    "VERSION_MISMATCH": [
        "doctor 报 versionMatch:false：重启编辑器窗口",
        "仍不一致就升级客户端；以安装后 `--help` 首行为准（CLI 文档 §13）",
    ],
    "ENAMETOOLONG": [
        "源码超过命令行长度上限（约 32KB）：改用 --code-file",
        "本模块的 build-sch/build-pcb 默认就走 --code-file（CLI 文档 §6.2）",
    ],
    "TIMEOUT": [
        "提高 --timeout（最大 86400000 ms），并把操作拆成更小批次",
        "超时不会中断编辑器里的代码：它可能仍在继续跑，不要当成没执行（CLI 文档 §6.3）",
    ],
    "PATH_DENIED": [
        "路径不在客户端白名单：用 SYS_FileSystem.getProjectsPaths() 查允许的根目录",
        "把产物写到 projects/<工程名>/ 下最省事（CLI 文档 §4.3）",
    ],
    "NO_JSON": [
        "PowerShell 不捕获该程序 stdout：改用 bash，或 `| Out-String`（CLI 文档 §13）",
        "确认客户端确实带 CLI：`--help` 首行应打印产品名与版本",
    ],
    "USAGE": [],
}

_TRUNC_STRING = 4000


def _dedupe(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for it in items:
        it = str(it or "").strip()
        if it and it not in seen:
            seen.add(it)
            out.append(it)
    return out


def _diagnose(code: str, message: str = "") -> list[str]:
    """把错误码/错误文本翻成 CLI 文档 §13 的中文排障步骤。"""
    key = str(code or "").upper()
    msg = str(message or "")
    hints = list(_HINTS.get(key, []))
    upper = msg.upper()
    if "ENAMETOOLONG" in upper:
        hints += _HINTS["ENAMETOOLONG"]
    if "PERSIST_TIMEOUT" in upper:
        hints += ["PERSIST_TIMEOUT 可重试：把 waitForPersistReady 的 timeoutMs 提到 120000",
                  "PERSIST_FAILED 才是真失败（CLI 文档 §1.3）"]
    if any(k in msg for k in ("白名单", "not allowed", "whitelist")):
        hints += _HINTS["PATH_DENIED"]
    if "VERSIONMATCH" in upper and "FALSE" in upper:
        hints += _HINTS["VERSION_MISMATCH"]
    if key in ("EXECUTION_ERROR", "CLI_ERROR") and not hints:
        hints += ["看 steps[].envelope.error 与 logs；invoke 的 ok:true 只代表代码跑了，"
                  "还要读 value（CLI 文档 §4.4）"]
    return _dedupe(hints)


# --------------------------------------------------------------------------- #
# 进程与 JSON 信封（CLI 文档 §4.4）
# --------------------------------------------------------------------------- #
def _duration_ms(t0: float) -> int:
    return int(round((time.perf_counter() - t0) * 1000))


def _tail(text: str, limit: int = 1200) -> str:
    text = str(text or "")
    return text if len(text) <= limit else "..." + text[-limit:]


def parse_envelope(text: str) -> dict | None:
    """从 stdout 里找 CLI 的 JSON 信封；找不到返回 None。

    正常情况 stdout 只有一行 JSON；这里仍容忍日志前缀/后缀（取最后一个能解析的
    带 ``ok`` 的对象），避免客户端未来把诊断信息打到 stdout 时全线失败。
    """
    if not text:
        return None
    raw = text.strip()
    candidates: list[str] = [raw]
    for obj in _parse_dict(raw):
        if obj is not None:
            return obj
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    for ln in reversed(lines):
        if ln.startswith("{"):
            for obj in _parse_dict(ln):
                if obj is not None:
                    return obj
    start, end = raw.find("{"), raw.rfind("}")
    if 0 <= start < end:
        for obj in _parse_dict(raw[start:end + 1]):
            if obj is not None:
                return obj
    return None


def _parse_dict(chunk: str) -> Iterable[dict | None]:
    try:
        obj = json.loads(chunk)
    except (json.JSONDecodeError, TypeError, ValueError):
        return (None, )
    if isinstance(obj, dict) and "ok" in obj:
        return (obj, )
    return (None, )


def _spawn(argv: list[str], timeout_ms: int = DEFAULT_INVOKE_TIMEOUT_MS,
           input_text: str | None = None) -> dict:
    """跑一次子进程，只负责「拿到原始输出」，不解释 JSON。

    所有失败都转成结构化结果（不抛异常）：命令行超长、找不到、超时、OSError。
    """
    argv = [str(a) for a in argv]
    kwargs: dict[str, Any] = {}
    if os.name == "nt" and argv:
        if argv[0].lower().endswith((".cmd", ".bat")):
            # 批处理得由 cmd.exe 起；而且不能用 CREATE_NO_WINDOW——那样 cmd 的
            # 初始化会失败（报「系统找不到指定的路径」）。用 STARTUPINFO 隐藏窗口。
            comspec = os.environ.get("COMSPEC") or "cmd.exe"
            argv = [comspec, "/d", "/c"] + argv
            si = subprocess.STARTUPINFO()
            si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
            si.wShowWindow = 0  # SW_HIDE
            kwargs["startupinfo"] = si
        else:
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    t0 = time.perf_counter()
    total = sum(len(a) + 1 for a in argv)
    if total > MAX_COMMAND_LINE:
        return {"ok": False, "argv": argv, "rc": None, "stdout": "", "stderr": "",
                "durationMs": _duration_ms(t0), "error_code": "ENAMETOOLONG",
                "error": f"命令行长度 {total} 超过 ~{MAX_COMMAND_LINE} 上限：请改用 --code-file",
                "hint": _diagnose("ENAMETOOLONG")}
    run_kwargs: dict[str, Any] = dict(capture_output=True, text=True, encoding="utf-8",
                                      errors="replace",
                                      timeout=max(0.001, float(timeout_ms) / 1000.0), **kwargs)
    if input_text is None:
        run_kwargs["stdin"] = subprocess.DEVNULL
    else:
        run_kwargs["input"] = input_text
    try:
        proc = subprocess.run(argv, **run_kwargs)
    except subprocess.TimeoutExpired as exc:
        return {"ok": False, "argv": argv, "rc": None,
                "stdout": _tail(getattr(exc, "stdout", "") or ""),
                "stderr": _tail(getattr(exc, "stderr", "") or ""),
                "durationMs": _duration_ms(t0), "error_code": "TIMEOUT",
                "error": f"CLI 调用超时（{timeout_ms} ms）：进程已终止，"
                         f"但编辑器里的代码可能仍在继续跑",
                "hint": _diagnose("TIMEOUT")}
    except FileNotFoundError as exc:
        return {"ok": False, "argv": argv, "rc": None, "stdout": "", "stderr": "",
                "durationMs": _duration_ms(t0), "error_code": "COMMAND_NOT_FOUND",
                "error": f"找不到可执行文件：{exc}",
                "hint": _diagnose("COMMAND_NOT_FOUND")}
    except OSError as exc:
        code = "ENAMETOOLONG" if getattr(exc, "errno", None) == getattr(
            errno, "ENAMETOOLONG", 36) else "SPAWN_FAILED"
        return {"ok": False, "argv": argv, "rc": None, "stdout": "", "stderr": "",
                "durationMs": _duration_ms(t0), "error_code": code,
                "error": f"启动失败：{exc}", "hint": _diagnose(code, str(exc))}
    return {"ok": True, "argv": argv, "rc": int(proc.returncode),
            "stdout": proc.stdout or "", "stderr": proc.stderr or "",
            "durationMs": _duration_ms(t0)}


def call_cli(cand: dict, cli_args: list[str],
             timeout_ms: int = DEFAULT_INVOKE_TIMEOUT_MS,
             input_text: str | None = None) -> dict:
    """执行一次 CLI 子命令并解析信封。

    返回统一结构：
      ``{ok, transport_ok, argv, rc, envelope, value, durationMs, error?,
         error_code?, hint?, stdout_tail, stderr_tail}``
    其中 ``ok`` 只看**顶层** ``ok``；``invoke`` 的业务结果要读 ``value``。
    """
    argv = list(cand.get("argv") or []) + [str(a) for a in cli_args]
    spawned = _spawn(argv, timeout_ms=timeout_ms, input_text=input_text)
    out: dict[str, Any] = {
        "ok": False, "transport_ok": bool(spawned.get("ok")), "argv": argv,
        "rc": spawned.get("rc"), "envelope": None, "value": None,
        "durationMs": int(spawned.get("durationMs") or 0),
        "stdout_tail": _tail(spawned.get("stdout") or ""),
        "stderr_tail": _tail(spawned.get("stderr") or ""),
    }
    if not spawned.get("ok"):
        out["error_code"] = spawned.get("error_code")
        out["error"] = spawned.get("error")
        out["hint"] = spawned.get("hint") or _diagnose(str(out["error_code"]),
                                                       str(out.get("error") or ""))
        return out
    env = parse_envelope(spawned.get("stdout") or "")
    if env is None:
        detail = (spawned.get("stderr") or spawned.get("stdout") or "").strip()
        out["error_code"] = "NO_JSON"
        out["error"] = (f"客户端没有返回 JSON 信封（rc={out['rc']}）"
                        + (f"：{_tail(detail, 300)}" if detail else ""))
        out["hint"] = _diagnose("NO_JSON", detail)
        return out
    out["envelope"] = env
    out["value"] = env.get("value")
    ok = env.get("ok") is True
    out["ok"] = ok
    if not ok:
        err = env.get("error")
        if isinstance(err, dict):
            code = str(err.get("code") or "CLI_ERROR")
            msg = str(err.get("message") or "")
        else:
            code, msg = "CLI_ERROR", str(err or "客户端返回 ok:false")
        out["error_code"] = code
        out["error"] = msg or "客户端返回 ok:false"
        out["hint"] = _diagnose(code, out["error"])
    return out


def _business_ok(res: dict | None) -> tuple[bool, str | None]:
    """invoke 的业务判定：顶层 ``ok:true`` 只代表代码跑了，必须读 ``value.ok``。"""
    res = res or {}
    if not res.get("ok"):
        return False, str(res.get("error") or "CLI 调用失败")
    value = res.get("value")
    if isinstance(value, dict) and value.get("ok") is False:
        detail = value.get("error") or value.get("message")
        return False, str(detail or "脚本返回 value.ok=false")
    return True, None


# --------------------------------------------------------------------------- #
# 可执行文件发现（CLI 文档 §4.1）
# --------------------------------------------------------------------------- #
def _argv_exists(argv: list[str]) -> bool:
    """候选命令是否可执行：既认**路径**，也认 PATH 里的**命令名**。

    真实场景：Windows 用户把安装目录加进 PATH 后设
    `PCB_FORGE_EDA_EXE=lceda-pro`；不能因为 argv[0] 不是文件就判定不可用。
    """
    if not argv or not argv[0]:
        return False
    head = os.path.expanduser(argv[0])
    return os.path.isfile(head) or shutil.which(argv[0]) is not None


def _split_command_line(text: str) -> list[str]:
    """把「命令 + 参数」拆成 argv，按平台的引号规则处理空格路径。

    Windows 上不能用 ``shlex.split(posix=True)``：它会把反斜杠当转义符吃掉
    （``C:\\Users\\...`` 变成 ``C:Users...``）。但 ``posix=False`` 又会把引号
    原样留在 token 里（``'C:\\a b\\python.exe'``），拿去做路径判断必然失败。
    所以这里用 posix=False 拆分，再成对剥掉首尾引号。
    """
    if os.name != "nt":
        try:
            return shlex.split(text)
        except ValueError:
            return text.split()
    try:
        raw = shlex.split(text, posix=False)
    except ValueError:
        raw = text.split()
    out: list[str] = []
    for tok in raw:
        if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in "\"'":
            tok = tok[1:-1]
        if tok:
            out.append(tok)
    return out


def _exe_argv(raw: str) -> list[str]:
    """把 ``PCB_FORGE_EDA_EXE`` 解析成 argv。

    支持两种写法：
    * 可执行文件路径：``C:/Program Files/easyeda-pro/easyeda-pro.exe``；
    * 「解释器/命令 + 参数」：``lceda-pro``、``python3 /tmp/fake-eda.py``
      （测试/wrapper 用，也方便把远程调用包一层本地脚本）。
    """
    text = str(raw or "").strip().strip('"')
    if not text:
        return []
    if os.path.isfile(text):
        return [os.path.abspath(os.path.expanduser(text))]
    parts = _split_command_line(text)
    if parts and _argv_exists(parts):
        # 不把 PATH 命令名替换成绝对路径：让 subprocess 按客户端机器的 PATH 解析，
        # 也避免测试环境与真实环境不一致。Windows 例外：CreateProcess 不查
        # PATHEXT，光写 `lceda-pro` 会找不到 `lceda-pro.cmd`，必须先解析成路径。
        if os.name == "nt" and not os.path.dirname(parts[0]):
            found = shutil.which(parts[0])
            if found:
                parts = [found] + parts[1:]
        return parts
    return [text]


def _install_candidates() -> list[str]:
    """常见安装位置（只列路径，是否能用交给 probe 判断）。"""
    out: list[str] = []
    home = os.path.expanduser("~")
    if os.name == "nt":
        for env in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            base = os.environ.get(env) or ""
            if not base:
                continue
            for product in ("easyeda-pro", "lceda-pro", "EasyEDA Pro", "LCEDA Pro"):
                for exe in ("easyeda-pro.exe", "lceda-pro.exe"):
                    out.append(os.path.join(base, product, exe))
        out.append(os.path.join(home, "AppData", "Local", "Programs", "easyeda-pro",
                                "easyeda-pro.exe"))
    else:
        out += [
            "/Applications/EasyEDA Pro.app/Contents/MacOS/easyeda-pro",
            "/Applications/LCEDA Pro.app/Contents/MacOS/lceda-pro",
            os.path.join(home, "Applications", "EasyEDA Pro.app", "Contents", "MacOS",
                         "easyeda-pro"),
            "/opt/easyeda-pro/easyeda-pro",
            "/opt/lceda-pro/lceda-pro",
            "/usr/local/bin/easyeda-pro",
            "/usr/local/bin/lceda-pro",
            os.path.join(home, ".local", "bin", "easyeda-pro"),
            os.path.join(home, ".local", "bin", "lceda-pro"),
        ]
    return out


def _candidate_specs(explicit: str = "") -> list[dict]:
    """按优先级给出候选：显式参数 > PCB_FORGE_EDA_EXE > lceda-pro > easyeda-pro。"""
    out: list[dict] = []
    seen: set[str] = set()

    def add(raw: str, source: str) -> None:
        argv = _exe_argv(raw)
        if not argv:
            return
        key = os.path.normcase(" ".join(argv))
        if key in seen:
            return
        seen.add(key)
        out.append({"argv": argv, "display": raw.strip().strip('"'),
                    "source": source, "exists": _argv_exists(argv)})

    add(explicit or "", "explicit")
    add(os.environ.get(EXE_ENV, ""), EXE_ENV)
    for name in EXE_NAMES:
        found = shutil.which(name)
        if found:
            add(found, f"PATH:{name}")
    for path in _install_candidates():
        if os.path.isfile(path):
            add(path, "install_path")
    return out


def _probe_version(cand: dict, timeout_ms: int = 15000) -> dict:
    """``<exe> --help`` 的首行就是产品名 + 版本（CLI 文档 §4.1）。"""
    argv = list(cand.get("argv") or []) + ["--help"]
    spawned = _spawn(argv, timeout_ms=timeout_ms)
    if not spawned.get("ok"):
        return {"ok": False, "version": None, "error_code": spawned.get("error_code"),
                "error": spawned.get("error"), "hint": spawned.get("hint")}
    text = spawned.get("stdout") or spawned.get("stderr") or ""
    first = ""
    for line in text.splitlines():
        line = line.strip()
        if line:
            first = line
            break
    if not first:
        return {"ok": False, "version": None, "error_code": "NO_OUTPUT",
                "error": "`--help` 没有任何输出", "hint": _diagnose("NO_JSON")}
    return {"ok": True, "version": first, "argv": argv,
            "durationMs": spawned.get("durationMs")}


def discover_exe(explicit: str = "", probe: bool = True) -> dict:
    """发现客户端可执行文件。

    ``probe=False``（dry-run）只看「文件在不在」，不 spawn；``probe=True`` 时对每个
    候选跑一次 ``--help`` 取首行版本。全部失败返回中文结构化错误，**绝不自动安装**。
    """
    specs = _candidate_specs(explicit)
    tried: list[dict] = []
    warnings: list[str] = []
    if not specs:
        return {"ok": False, "exe": None, "display": None, "version": None, "argv": [],
                "candidates": [], "warnings": warnings,
                "error": "没有找到嘉立创 EDA 专业版命令行客户端：请装桌面版客户端或设 "
                         f"{EXE_ENV} 指向 lceda-pro/easyeda-pro",
                "hint": _diagnose("EXE_MISSING")}
    for cand in specs:
        if not cand["exists"]:
            tried.append({"display": cand["display"], "source": cand["source"],
                          "exists": False,
                          "error": "既不是存在的文件，也不是 PATH 里的命令"})
            continue
        if not probe:
            return {"ok": True, "exe": cand["argv"][0], "display": cand["display"],
                    "version": None, "argv": cand["argv"], "source": cand["source"],
                    "candidates": tried, "warnings": warnings,
                    "probe": "skipped", "hint": []}
        probed = _probe_version(cand)
        tried.append({"display": cand["display"], "source": cand["source"], "exists": True,
                      "ok": bool(probed.get("ok")), "version": probed.get("version"),
                      "error": probed.get("error")})
        if probed.get("ok"):
            if "EasyEDA" not in str(probed.get("version")) and \
                    "嘉立创" not in str(probed.get("version")):
                warnings.append(f"`--help` 首行不像嘉立创 EDA 客户端：{probed.get('version')}"
                                "（仍按 --help 优先继续）")
            return {"ok": True, "exe": cand["argv"][0], "display": cand["display"],
                    "version": probed.get("version"), "argv": cand["argv"],
                    "source": cand["source"], "candidates": tried,
                    "warnings": warnings, "probe": "ok", "hint": []}
    env_tried = [t for t in tried if t.get("source") == EXE_ENV]
    detail = ""
    if env_tried:
        detail = f"；{EXE_ENV} 指向的 {env_tried[0]['display']} 不可用：" \
                 f"{env_tried[0].get('error') or '未通过 --help 探测'}"
    return {"ok": False, "exe": None, "display": None, "version": None, "argv": [],
            "candidates": tried, "warnings": warnings,
            "error": "找到了候选但都不能用" + detail + "；请装桌面版客户端或设 "
                     f"{EXE_ENV} 指向 lceda-pro/easyeda-pro",
            "hint": _diagnose("EXE_MISSING") + _diagnose("COMMAND_NOT_FOUND")}


# --------------------------------------------------------------------------- #
# 状态 / 证据 / 报告（数据契约 §3.6）
# --------------------------------------------------------------------------- #
_STATE_KEYS = ("ok", "exe", "version", "mode", "session", "project", "steps",
               "artifacts", "warnings")


def _new_state() -> dict:
    return {"ok": False, "exe": None, "version": None, "mode": None, "session": None,
            "project": None, "steps": [], "artifacts": [], "warnings": [],
            "errors": [], "hints": [], "dry_run": True, "sub": None, "schema": SCHEMA}


def _steps_dir(project: str | None) -> str | None:
    if not project:
        return None
    return os.path.join(project, "checks", "edacli")


def _state_path(project: str) -> str:
    return os.path.join(project, "checks", "edacli.json")


def _report_path(project: str) -> str:
    return os.path.join(project, "reports", "edacli.md")


def _load_state(project: str | None) -> dict:
    if not project:
        return {}
    data = util.read_json(_state_path(project), {})
    return data if isinstance(data, dict) else {}


def _truncate(obj: Any, max_str: int = _TRUNC_STRING) -> Any:
    """把信封里过长的字符串截断（证据文件仍存全文）。"""
    if isinstance(obj, str):
        return obj if len(obj) <= max_str else obj[:max_str] + f"...(截断 {len(obj)} 字符)"
    if isinstance(obj, list):
        return [_truncate(x, max_str) for x in obj]
    if isinstance(obj, dict):
        return {k: _truncate(v, max_str) for k, v in obj.items()}
    return obj


def _slim_step(step: dict) -> dict:
    """steps[] 里存截断后的信封，避免 checks/edacli.json 被 netlist 文本撑爆。"""
    out = dict(step)
    if isinstance(out.get("envelope"), dict):
        out["envelope"] = _truncate(out["envelope"])
    return out


def _public_state(state: dict) -> dict:
    out: dict[str, Any] = {}
    for key in _STATE_KEYS:
        out[key] = state.get(key)
    for key, value in state.items():
        if key.startswith("_") or key in out:
            continue
        out[key] = _truncate(value)
    out["ok"] = bool(state.get("ok"))
    out["steps"] = [_slim_step(s) for s in state.get("steps") or []]
    out["warnings"] = _dedupe(state.get("warnings") or [])
    out["artifacts"] = _dedupe(state.get("artifacts") or [])
    out["errors"] = _dedupe(state.get("errors") or [])
    out["hints"] = _dedupe(state.get("hints") or [])
    return out


def _add_step(state: dict, name: str, res: dict | None = None, *,
              argv: Any = None, js: str | None = None, dry_run: bool = False,
              planned_argv: Any = None, extra: dict | None = None) -> dict:
    """记录一步证据：``{step, ok, durationMs, envelope}`` + 便于排查的附加字段。"""
    step: dict[str, Any] = {
        "step": name,
        "ok": False,
        "durationMs": int((res or {}).get("durationMs") or 0),
        "envelope": (res or {}).get("envelope") or {},
    }
    if res is not None:
        ok, err = _business_ok(res)
        step["ok"] = ok
        if not ok:
            step["error"] = err
            step["error_code"] = res.get("error_code")
            if res.get("hint"):
                step["hint"] = list(res["hint"])
    if argv is None:
        argv = (res or {}).get("argv")
    if argv:
        step["argv"] = argv
    if planned_argv:
        step["planned_argv"] = planned_argv
    if js:
        step["js"] = js
    if dry_run:
        step["ok"] = False
        step["dry_run"] = True
        step["status"] = "dry-run：未执行"
    if extra:
        step.update(extra)
    state.setdefault("steps", []).append(step)
    return step


def _save_evidence(project: str | None, index: int, name: str, res: dict) -> str | None:
    directory = _steps_dir(project)
    if not directory or not isinstance(res.get("envelope"), dict):
        return None
    os.makedirs(directory, exist_ok=True)
    slug = re.sub(r"[^\w.-]+", "_", str(name)) or "step"
    path = os.path.join(directory, f"step{index:02d}_{slug}.result.json")
    util.write_json(path, {"step": name, "argv": res.get("argv"),
                           "envelope": res.get("envelope"),
                           "error": res.get("error"), "error_code": res.get("error_code")})
    return util.relposix(path, project or directory)


def _collect_artifacts(state: dict, res: dict) -> None:
    value = res.get("value")
    if not isinstance(value, dict):
        return
    items: list[str] = []
    one = value.get("artifact")
    if isinstance(one, str) and one:
        items.append(one)
    many = value.get("artifacts")
    if isinstance(many, list):
        items += [str(x) for x in many if isinstance(x, (str, int))]
    for item in items:
        state.setdefault("artifacts", []).append(item)


def _write_report(project: str, state: dict) -> None:
    """人读报告：`reports/edacli.md`。"""
    dry = bool(state.get("dry_run"))
    lines = [
        "# 嘉立创 EDA 官方 CLI 通道（edacli）",
        "",
        f"- 生成时间：{state.get('generated') or util.now_iso()}",
        f"- 子命令：`{state.get('sub') or '-'}`"
        f"（{'dry-run：未真正执行' if dry else '真实执行'}）",
        f"- 可执行文件：`{state.get('exe') or '未找到'}`",
        f"- 版本：`{state.get('version') or '未探测'}`",
        f"- 运行模式：`{state.get('mode') or '未探测（建议 half_offline）'}`",
        f"- 会话：`{state.get('session') or '-'}`",
        f"- EDA 工程：`{state.get('project') or '-'}`",
        f"- 结论：{'通过' if state.get('ok') else '未通过'}",
        "",
        "## 步骤",
        "",
        "| # | 步骤 | 结果 | 耗时(ms) | 证据 |",
        "|---|---|---|---|---|",
    ]
    for i, step in enumerate(state.get("steps") or [], 1):
        if step.get("dry_run"):
            verdict = "dry-run"
        elif step.get("ok"):
            verdict = "ok"
        else:
            verdict = "失败"
        evidence = step.get("js") or step.get("error") or ""
        lines.append(f"| {i} | {step.get('step')} | {verdict} | "
                     f"{step.get('durationMs') or 0} | {str(evidence)[:160]} |")
    for title, key in (("警告", "warnings"), ("错误", "errors"), ("排障提示", "hints"),
                       ("产物", "artifacts")):
        values = state.get(key) or []
        if not values:
            continue
        lines += ["", f"## {title}", ""] + [f"- {v}" for v in values]
    verify = state.get("verify")
    if isinstance(verify, dict) and verify:
        lines += ["", "## 核对", ""] + [f"- {k}: {v}" for k, v in verify.items()]
    if dry:
        lines += ["", "> dry-run：只生成了脚本与证据，没有调用客户端。",
                  "> 确认无误后加 `--yes` 真正执行（会 open 会话并在结束时 close --destroy）。"]
    util.write_text(_report_path(project), "\n".join(lines) + "\n")


def _finalize(project: str | None, state: dict) -> None:
    """落盘 `checks/edacli.json` + `reports/edacli.md`（失败也不能让命令崩）。"""
    if not project or not os.path.isdir(project):
        return
    try:
        os.makedirs(os.path.join(project, "checks"), exist_ok=True)
        os.makedirs(os.path.join(project, "reports"), exist_ok=True)
        state["generated"] = state.get("generated") or util.now_iso()
        util.write_json(_state_path(project), _public_state(state))
        _write_report(project, state)
    except OSError as exc:                       # noqa: BLE001 落盘失败不能掩盖主结论
        state.setdefault("warnings", []).append(f"证据落盘失败：{exc}")


# --------------------------------------------------------------------------- #
# 子命令实现
# --------------------------------------------------------------------------- #
class _Usage(Exception):
    """参数/前置条件错误（退出码 2）。"""

    def __init__(self, message: str, hints: list[str] | None = None):
        super().__init__(message)
        self.hints = hints or []


def _project_arg(args) -> str | None:
    raw = getattr(args, "project", None)
    if raw is None or str(raw).strip() == "":
        return None
    text = str(raw).strip()
    # 兼容 Host 侧位置参数归一化：`edacli doctor` 若把 project 填成了子命令名，当没给工程
    if text == str(getattr(args, "sub", "") or "").strip() or text in SUBCOMMANDS:
        return None
    project = os.path.abspath(text)
    if not os.path.isdir(project):
        raise _Usage(f"工程目录不存在：{project}",
                     ["先用 `pcbforge init <目录>` 建工程"])
    return project


def _attach_discovery(args, state: dict, *, required: bool = True) -> dict | None:
    """发现 exe 并写入 state；dry-run 不 probe（不 spawn）。

    优先级：`--exe`（args.exe）> `PCB_FORGE_EDA_EXE` > `lceda-pro` > `easyeda-pro`。
    ``required=False`` 且当前是 dry-run 时，找不到客户端**不算错误**：build-* 的
    价值就是「先把脚本生成出来给人/AI 审」，生成 .js 根本不需要客户端。
    """
    dry = bool(state.get("dry_run"))
    explicit = str(getattr(args, "exe", "") or "").strip()
    probe = bool(getattr(args, "yes", False))
    found = discover_exe(explicit=explicit, probe=probe)
    state["exe"] = found.get("display") or found.get("exe")
    state["version"] = found.get("version")
    state["warnings"].extend(found.get("warnings") or [])
    state["candidates"] = found.get("candidates") or []
    if not found.get("ok"):
        if dry and not required:
            state["warnings"].append(
                "客户端未安装或不在 PATH：脚本已生成，装好客户端后加 --yes 执行")
            state["_exe_missing"] = True
            return {"argv": ["<exe>"], "display": None, "version": None,
                    "source": "placeholder",
                    "candidates": found.get("candidates") or []}
        state["ok"] = False
        state["errors"].append(str(found.get("error") or "没有找到客户端"))
        state["hints"].extend(found.get("hint") or [])
        return None
    if not probe:
        state["warnings"].append("dry-run：未探测版本（probe 会 spawn 客户端）")
    return found


def _resolve_session(project: str | None, args) -> str | None:
    session = str(getattr(args, "session", "") or "").strip()
    if session:
        return session
    previous = _load_state(project)
    session = previous.get("session")
    return str(session) if session else None


def _cmd_doctor(args, state: dict, project: str | None) -> None:
    """``doctor``：探测端点身份与连接状态（CLI 文档 §4.2）。"""
    cand = _attach_discovery(args, state)
    if cand is None:
        return
    if not getattr(args, "yes", False):
        _add_step(state, "doctor", None, dry_run=True,
                  planned_argv=list(cand["argv"]) + ["doctor"],
                  extra={"status": "会探测 endpoint / connected / versionMatch"})
        # exe 已解析成功：dry-run 的 doctor 目标是「确认客户端可用」，不必真探测
        state["ok"] = cand.get("source") != "placeholder"
        state["warnings"].append("dry-run：未真正执行 doctor")
        state["hints"].append("确认脚本/通道后加 --yes 真正探测 endpoint 与 connected")
        return
    res = call_cli(cand, ["doctor"], timeout_ms=30000)
    _add_step(state, "doctor", res)
    _save_evidence(project, len(state["steps"]), "doctor", res)
    if not res.get("ok"):
        state["errors"].append(str(res.get("error") or "doctor 失败"))
        state["hints"].extend(res.get("hint") or [])
        return
    value = res.get("value") if isinstance(res.get("value"), dict) else {}
    connected = bool(value.get("connected"))
    version_match = value.get("versionMatch")
    state["mode"] = value.get("mode") or state.get("mode")
    state["doctor"] = {"endpoint": value.get("endpoint"), "connected": connected,
                       "bridgeVersion": value.get("bridgeVersion"),
                       "versionMatch": version_match}
    if not connected:
        state["warnings"].append("doctor connected:false：没有运行中的编辑器窗口")
        state["hints"].extend(_diagnose("NOT_CONNECTED"))
        state["ok"] = False
        return
    if version_match is False:
        state["warnings"].append("doctor versionMatch:false：客户端与桥接版本不一致")
        state["hints"].extend(_diagnose("VERSION_MISMATCH"))
        state["ok"] = False
        return
    # 运行模式（half_offline 是文档推荐的工作模式）；失败只提醒，不算 doctor 失败
    mode_res = call_cli(cand, ["mode", "query"], timeout_ms=20000)
    _add_step(state, "mode-query", mode_res)
    if mode_res.get("ok"):
        mode = (mode_res.get("value") if isinstance(mode_res.get("value"), dict) else {})
        state["mode"] = (mode or {}).get("mode") or state.get("mode")
    else:
        state["warnings"].append("mode query 失败：运行模式未知，建议用 half_offline"
                                 "（CLI 文档 §4）")
    state["ok"] = True


def _open_editor(cand: dict, path: str, headless: bool,
                 timeout_ms: int = 90000) -> dict:
    cli = ["open"]
    if path:
        cli += ["--path", util.to_posix(path)]
    if headless:
        # 只在明确 headless 时传 --headless true，绝不传 false 乱开窗
        cli += ["--headless", "true"]
    return call_cli(cand, cli, timeout_ms=timeout_ms)


def _session_from(res: dict) -> str | None:
    value = res.get("value")
    if isinstance(value, dict):
        session = value.get("sessionId") or value.get("session")
        if session:
            return str(session)
    return None


def _cmd_open(args, state: dict, project: str | None) -> None:
    """``open``：开一个自己的编辑器窗口/会话（CLI 文档 §5.4）。"""
    cand = _attach_discovery(args, state)
    if cand is None:
        return
    path = str(getattr(args, "path", "") or "").strip()
    headless = bool(getattr(args, "headless", False))
    if path and not os.path.exists(path):
        state["warnings"].append(
            f"路径在本机不存在：{path}（若客户端在另一台机器可忽略；"
            "支持 .eprj/.eprj2/.eprj3/.elib，见 CLI 文档 §5.4）")
    cli = ["open"]
    if path:
        cli += ["--path", util.to_posix(path)]
    if headless:
        cli += ["--headless", "true"]
    if not getattr(args, "yes", False):
        _add_step(state, "open", None, dry_run=True,
                  planned_argv=list(cand["argv"]) + cli)
        state["warnings"].append("dry-run：未真正执行 open")
        return
    res = call_cli(cand, cli, timeout_ms=90000)
    _add_step(state, "open", res)
    _save_evidence(project, len(state["steps"]), "open", res)
    if not res.get("ok"):
        state["errors"].append(str(res.get("error") or "open 失败"))
        state["hints"].extend(res.get("hint") or [])
        return
    session = _session_from(res)
    if not session:
        state["errors"].append("open 成功但没返回 sessionId（信封缺少 value.sessionId）")
        state["hints"].append("确认客户端版本支持 CLI：`--help` 应列出 open/session 命令")
        return
    state["session"] = session
    state["_opened_session"] = True
    state["ok"] = True


def _cmd_sessions(args, state: dict, project: str | None) -> None:
    """``sessions``：列出会话（origin cli/user、工程路径、标题）。"""
    cand = _attach_discovery(args, state)
    if cand is None:
        return
    if not getattr(args, "yes", False):
        _add_step(state, "sessions", None, dry_run=True,
                  planned_argv=list(cand["argv"]) + ["session", "list"])
        state["warnings"].append("dry-run：未真正执行 session list")
        return
    res = call_cli(cand, ["session", "list"], timeout_ms=30000)
    _add_step(state, "sessions", res)
    _save_evidence(project, len(state["steps"]), "sessions", res)
    if not res.get("ok"):
        state["errors"].append(str(res.get("error") or "session list 失败"))
        state["hints"].extend(res.get("hint") or [])
        return
    value = res.get("value")
    items = value if isinstance(value, list) else []
    state["sessions"] = [
        {"sessionId": (it or {}).get("sessionId"), "status": (it or {}).get("status"),
         "origin": (it or {}).get("origin"), "path": (it or {}).get("path"),
         "title": (it or {}).get("title")}
        for it in items if isinstance(it, dict)
    ]
    state["ok"] = True


def _parse_json_args(raw: str | None) -> dict | None:
    """``--args`` 必须是 JSON 对象（CLI 文档 §6.4：非对象会被拒绝）。"""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        value = json.loads(text)
    except (json.JSONDecodeError, ValueError) as exc:
        raise _Usage(f"非法 --args：{exc}",
                     ['--args 要给 JSON 对象，例如 --args \'{"a":1}\'（CLI 文档 §6.4）'])
    if not isinstance(value, dict):
        raise _Usage("--args 必须是 JSON 对象（数组/字符串会被客户端拒绝）",
                     ['例如 --args \'{"designator":"R1"}\''])
    return value


def _check_timeout(raw: Any) -> int:
    if raw is None or str(raw).strip() == "":
        return DEFAULT_INVOKE_TIMEOUT_MS
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise _Usage(f"--timeout 必须是整数毫秒：{raw}",
                     [f"范围 1–{MAX_INVOKE_TIMEOUT_MS}（CLI 文档 §6.3）"])
    if not 1 <= value <= MAX_INVOKE_TIMEOUT_MS:
        raise _Usage(f"--timeout 越界：{value}（允许 1–{MAX_INVOKE_TIMEOUT_MS}）")
    return value


def _cmd_invoke(args, state: dict, project: str | None) -> None:
    """``invoke``：在会话里跑一段 JS（CLI 文档 §6）。

    ``ok:true`` 只代表代码跑了，**业务结果要读 value**；这里把 value 原样带回。
    """
    cand = _attach_discovery(args, state)
    if cand is None:
        return
    code = getattr(args, "code", None)
    code_file = getattr(args, "code_file", None)
    fn = str(getattr(args, "fn", "") or "").strip()
    use_stdin = bool(getattr(args, "stdin", False))
    sources = [bool(code), bool(code_file), use_stdin, bool(fn)]
    if sum(sources) != 1:
        raise _Usage("invoke 需要且只能用一种调用来源：--code / --code-file / --stdin / --fn",
                     ["大段源码用 --code-file（命令行上限约 32KB，CLI 文档 §6.2）",
                      "--fn 是调用会话里已注册的函数（CLI 文档 §5.1），不传源码"])
    json_args = _parse_json_args(getattr(args, "json_args", None))
    timeout_ms = _check_timeout(getattr(args, "timeout", None))
    session = _resolve_session(project, args)
    if not session and getattr(args, "yes", False):
        raise _Usage("invoke 缺少会话：先 `pcbforge edacli open --yes` 建一个",
                     ["或显式传 --session <id>"])
    stdin_text = ""
    if use_stdin:
        stdin_text = sys.stdin.read() if not sys.stdin.isatty() else ""
        if getattr(args, "yes", False) and not stdin_text.strip():
            raise _Usage("--stdin 没有读到内容（把 JS 从标准输入喂进来）")
        if len(stdin_text.encode("utf-8")) > MAX_COMMAND_LINE * 8:
            state["warnings"].append("--stdin 内容很大：确认客户端支持 stdin 源码")
    cli = ["invoke", "--session", session or "<session>"]
    if fn:
        cli += ["--fn", fn]
    elif code:
        cli += ["--code", str(code)]
    elif code_file:
        # 路径原样透传：Windows 上反斜杠路径 CLI 本来就认（_execute_steps 也这么传），
        # 强行转成 `/` 反而会让回显/比对与用户给的不一致。
        cli += ["--code-file", str(code_file)]
    else:
        cli += ["--code-file", "-"]
    if json_args is not None:
        cli += ["--args", json.dumps(json_args, ensure_ascii=False,
                                     separators=(",", ":"))]
    cli += ["--timeout", str(timeout_ms)]
    if not getattr(args, "yes", False):
        _add_step(state, "invoke", None, dry_run=True,
                  planned_argv=list(cand["argv"]) + cli,
                  extra={"timeout_ms": timeout_ms, "args": json_args})
        state["warnings"].append("dry-run：未真正执行 invoke")
        return
    res = call_cli(cand, cli, timeout_ms=timeout_ms + 10000,
                   input_text=stdin_text if use_stdin else None)
    _add_step(state, "invoke", res, extra={"timeout_ms": timeout_ms})
    _save_evidence(project, len(state["steps"]), "invoke", res)
    if not res.get("ok"):
        state["errors"].append(str(res.get("error") or "invoke 失败"))
        state["hints"].extend(res.get("hint") or [])
        return
    value = res.get("value")
    state["invoke"] = {"value": value, "durationMs": res.get("durationMs")}
    if value is None:
        state["warnings"].append(
            "invoke ok:true 但 value 为空：ok 只代表代码跑了，确认会话/工程/文档是否就绪"
            "（CLI 文档 §13）")
    state["ok"] = True


def _cmd_validate(args, state: dict, project: str | None) -> None:
    """``format validate``：校验生成的 .esch2/.epcb2 记录（CLI 文档 §9.5.4）。

    注意 §4.4 的例外：顶层 ``ok:true`` 可以和 ``value.ok:false`` 同时出现。
    """
    cand = _attach_discovery(args, state)
    if cand is None:
        return
    path = str(getattr(args, "file", "") or getattr(args, "path", "") or "").strip()
    if not path:
        raise _Usage("validate 需要 --file <eprj3 源文件>",
                     ["例：--file build/P1.esch2（CLI 文档 §9.5.4）"])
    if not os.path.isfile(path):
        raise _Usage(f"--file 指向的文件不存在：{path}")
    cli = ["format", "validate", "--file", util.to_posix(path)]
    if not getattr(args, "yes", False):
        _add_step(state, "validate", None, dry_run=True,
                  planned_argv=list(cand["argv"]) + cli)
        state["warnings"].append("dry-run：未真正执行 format validate")
        return
    res = call_cli(cand, cli, timeout_ms=120000)
    _add_step(state, "validate", res)
    _save_evidence(project, len(state["steps"]), "validate", res)
    if not res.get("ok"):
        state["errors"].append(str(res.get("error") or "format validate 失败"))
        state["hints"].extend(res.get("hint") or [])
        return
    value = res.get("value") if isinstance(res.get("value"), dict) else {}
    problems = value.get("problems") or []
    summary = value.get("summary") or ""
    value_ok = value.get("ok") is not False
    state["validation"] = {"file": path, "summary": summary,
                           "ok": value_ok,
                           "problems": problems[:50],
                           "problem_count": len(problems)}
    state["ok"] = value_ok
    if not value_ok:
        state["warnings"].append(
            f"format validate 顶层 ok:true，但 value.ok=false：{len(problems)} 个问题"
            + (f"（{summary}）" if summary else ""))
        state["hints"].append("按每条 problem 的「记录/行/字段/修复提示」逐条修，"
                              "别用 --lenient 掩盖 required 字段缺失")


def _cmd_close(args, state: dict, project: str | None) -> None:
    """``session close``：收尾自己的会话；``--destroy`` 连窗口一起关。"""
    cand = _attach_discovery(args, state)
    if cand is None:
        return
    # 同一进程内 open 过的会话优先（workflow 链路）；其次 --session / 上次状态
    session = str(state.get("session") or "").strip() or _resolve_session(project, args)
    if not session:
        raise _Usage("close 缺少会话：传 --session <id>（或先 open 一次）")
    destroy = bool(getattr(args, "destroy", False)) or bool(state.get("_opened_session"))
    cli = ["session", "close", "--session", session]
    if destroy:
        cli += ["--destroy"]
    if not getattr(args, "yes", False):
        _add_step(state, "close", None, dry_run=True,
                  planned_argv=list(cand["argv"]) + cli)
        state["warnings"].append("dry-run：未真正执行 session close")
        return
    res = call_cli(cand, cli, timeout_ms=60000)
    _add_step(state, "close", res)
    _save_evidence(project, len(state["steps"]), "close", res)
    if not res.get("ok"):
        state["errors"].append(str(res.get("error") or "session close 失败"))
        state["hints"].extend(res.get("hint") or [])
        return
    if session == state.get("session"):
        state["_closed_session"] = True
    state["ok"] = True


def _cmd_workflow(args, state: dict, project: str | None) -> None:
    """``workflow``：通道端到端自检 doctor → open → sessions → close --destroy。"""
    if not getattr(args, "yes", False):
        cand_found = discover_exe(explicit=str(getattr(args, "exe", "") or ""),
                                  probe=False)
        argv_head = list(cand_found.get("argv") or ["<exe>"])
        for step, tail in (("doctor", ["doctor"]), ("open", ["open", "--headless", "true"]),
                           ("sessions", ["session", "list"]),
                           ("close", ["session", "close", "--session", "<session>",
                                      "--destroy"])):
            _add_step(state, step, None, dry_run=True,
                      planned_argv=argv_head + tail)
        state["exe"] = cand_found.get("display") or cand_found.get("exe")
        state["warnings"].append("dry-run：未真正执行 workflow（会开一个 headless 会话再关掉）")
        return
    _cmd_doctor(args, state, project)
    state["ok"] = False
    if state.get("errors"):
        return
    _cmd_open(args, state, project)
    if not state.get("session"):
        return
    _cmd_sessions(args, state, project)
    sessions_ok = state.get("ok") is True
    _cmd_close(args, state, project)
    close_ok = not state.get("errors")
    state["ok"] = bool(sessions_ok and close_ok)


# --------------------------------------------------------------------------- #
# 设计数据读取（build-sch / build-pcb 的输入）
# --------------------------------------------------------------------------- #
_REF_RE = re.compile(r"^([A-Za-z_]+)(\d+)$")


def _ref_key(ref: str) -> tuple:
    match = _REF_RE.match(str(ref or ""))
    if match:
        return (match.group(1).upper(), int(match.group(2)), str(ref))
    return (str(ref).upper(), 10 ** 9, str(ref))


def _load_design(project: str) -> dict:
    """读 design.json / netlist.json / board.json / parts.csv，推导「器件 + 网络」。

    与 `eda._read_components` 同源但独立实现（本模块不 import eda，避免把 bridge
    依赖带进来）；多份文件互为补充，冲突时以 design.json 的字段为准并留 warning。
    """
    warnings: list[str] = []
    sources: list[str] = []
    comps: dict[str, dict] = {}
    pin_nets: dict[str, list[tuple[str, str]]] = {}
    design = util.read_json(os.path.join(project, "design.json"), None)
    if isinstance(design, dict):
        sources.append("design.json")
        for item in design.get("components") or []:
            if not isinstance(item, dict):
                continue
            ref = str(item.get("ref") or item.get("designator") or "").strip()
            if not ref:
                continue
            comps[ref] = {"ref": ref, "mpn": str(item.get("mpn") or ""),
                          "value": str(item.get("value") or ""),
                          "footprint": str(item.get("footprint") or item.get("package") or ""),
                          "datasheet": str(item.get("datasheet") or "")}
            for pin in item.get("pins") or []:
                if not isinstance(pin, dict):
                    continue
                num = pin.get("number", pin.get("num"))
                net = pin.get("net")
                if num is None or not net:
                    continue
                pin_nets.setdefault(str(net), []).append((ref, str(num)))
    parts = {}
    parts_path = os.path.join(project, "parts.csv")
    if os.path.isfile(parts_path):
        try:
            from .netlist import load_parts_csv   # 延迟导入：模块可单独 import
            parts = load_parts_csv(parts_path) or {}
            sources.append("parts.csv")
        except Exception as exc:                  # noqa: BLE001 读不动不影响其它来源
            warnings.append(f"parts.csv 读取失败：{exc}")
    for ref, part in sorted(parts.items(), key=lambda kv: _ref_key(kv[0])):
        entry = comps.setdefault(ref, {"ref": ref, "mpn": "", "value": "",
                                       "footprint": "", "datasheet": ""})
        entry["mpn"] = entry.get("mpn") or str(getattr(part, "mpn", "") or "")
        entry["value"] = entry.get("value") or str(getattr(part, "value", "") or "")
        entry["footprint"] = entry.get("footprint") or str(
            getattr(part, "footprint", "") or "")
        entry["datasheet"] = entry.get("datasheet") or str(
            getattr(part, "datasheet", "") or "")
    netlist = util.read_json(os.path.join(project, "netlist.json"), None)
    net_names: list[str] = []
    if isinstance(netlist, dict):
        sources.append("netlist.json")
        for name, nodes in (netlist.get("nets") or {}).items():
            name = str(name)
            if name not in net_names:
                net_names.append(name)
            existing = {(r, p) for r, p in pin_nets.get(name, [])}
            for node in nodes or []:
                if isinstance(node, (list, tuple)) and len(node) >= 2:
                    pair = (str(node[0]), str(node[1]))
                    if pair not in existing:
                        pin_nets.setdefault(name, []).append(pair)
                        existing.add(pair)
    if isinstance(design, dict):
        for net in design.get("nets") or []:
            name = net.get("name") if isinstance(net, dict) else net
            if name and str(name) not in net_names:
                net_names.append(str(name))
    for name in pin_nets:
        if name not in net_names:
            net_names.append(name)
    nets: list[dict] = []
    for name in net_names:
        nodes = pin_nets.get(name) or []
        nets.append({"name": name,
                     "pins": [{"ref": ref, "pin": pin} for ref, pin in nodes]})
    for ref in comps:
        if not comps[ref].get("mpn"):
            warnings.append(f"{ref} 没有 MPN：客户端器件搜索只能用 value，可能命中近似料")
    for net in nets:
        if len(net["pins"]) < 2:
            continue
        for node in net["pins"]:
            if node["ref"] not in comps:
                warnings.append(f"网络 {net['name']} 引用了 BOM 里没有的位号 {node['ref']}")
    board = util.read_json(os.path.join(project, "board.json"), None)
    if isinstance(board, dict):
        sources.append("board.json")
    components = [comps[ref] for ref in sorted(comps, key=_ref_key)]
    return {"components": components, "nets": nets, "warnings": warnings,
            "sources": "+".join(sources) or "none", "board": board,
            "design": design if isinstance(design, dict) else {}}


def _project_meta(project: str) -> dict:
    meta = util.read_json(os.path.join(project, "project.json"), {}) or {}
    return meta if isinstance(meta, dict) else {}


def _safe_name(text: str, fallback: str = "pcbforge") -> str:
    """客户端要求工程名只能是字母/数字/连字符（CLI 文档 §7.3）。"""
    name = re.sub(r"[^A-Za-z0-9-]+", "-", str(text or "")).strip("-").lower()
    return name or fallback


def _sch_grid(count: int) -> list[tuple[float, float]]:
    """原理图栅格（单位 10mil；A4 = 1170×825，Y 向上）。只决定「器件锚点」。"""
    columns, dx, dy, x0, y0 = 10, 100, 95, 100, 100
    return [(x0 + (i % columns) * dx, y0 + (i // columns) * dy) for i in range(count)]


def _pcb_mil(value: Any) -> float:
    return round(float(value) * _MM_TO_MIL, 3)


def _pcb_layer(name: str) -> int:
    text = str(name or "").upper()
    return 1 if text.startswith(("F", "TOP", "TOP.")) else 2


def _batches(items: list, size: int) -> list[list]:
    return [items[i:i + size] for i in range(0, len(items), size)] if items else []


# --------------------------------------------------------------------------- #
# build-sch：生成 .js 步骤并逐步 invoke（CLI 文档 §8.2–8.11 / §9.5）
# --------------------------------------------------------------------------- #
_JS_HEADER = """// 由 PCB Forge edacli build-sch 自动生成，重跑命令会覆盖：请勿手改。
// 依据 EasyEDA Pro 官方 CLI 文档 §8.2-8.11 / §9.5。hard rule（§2.4）：
// 引脚连接点一律由 SCH_SourcePin.getGeometry() 读取，本文件不推导任何引脚坐标。
"""

_JS_CREATE_PROJECT = _JS_HEADER + """
const A = (typeof __CLI__ !== 'undefined' && __CLI__.args) || {};
const FRIENDLY = $FRIENDLY;
const NAME = $NAME;
const DESC = $DESC;
const uuid = await eda.dmt_Project.createProject(
  FRIENDLY, NAME, undefined, undefined, DESC, undefined, EDMT_ProjectFileFormat.EPRJ3);
if (!uuid) throw new Error('createProject 返回 undefined：工程没有建出来');
await eda.dmt_Project.openProject(uuid);
await eda.dmt_Project.waitForReady();
const schUuid = await eda.dmt_Schematic.createSchematic();
const pageUuid = await eda.dmt_Schematic.createSchematicPage(schUuid);
const pcbUuid = await eda.dmt_Pcb.createPcb();
const boardName = await eda.dmt_Board.createBoard(schUuid, pcbUuid);
await eda.dmt_Project.waitForReady();
const info = await eda.dmt_Project.getCurrentProjectInfo();
return { ok: true, uuid, board: boardName, schematic: schUuid, page: pageUuid,
         pcb: pcbUuid, projectPath: (info && (info.path || info.projectPath)) || null };
"""

_JS_PLACE = _JS_HEADER + """
const A = (typeof __CLI__ !== 'undefined' && __CLI__.args) || {};
const COMPONENTS = $COMPONENTS;   // [{ref,mpn,value,footprint,x,y,rotation}] 坐标是器件锚点
const p = await eda.dmt_Project.getCurrentProjectInfo();
if (!p || !p.data || !p.data[0] || !p.data[0].schematic) {
  throw new Error('没有可写的原理图：先跑 create-project 步骤');
}
const ctx = { projectId: p.uuid,
              schematicName: p.data[0].schematic.name,
              pageName: p.data[0].schematic.page[0].name };
const sysLib = await eda.lib_LibrariesList.getSystemLibraryUuid();
async function resolveDevice(c) {
  const key = c.mpn || c.value || '';
  if (!key) return null;
  const hits = await eda.lib_Device.search(key);
  if (!hits || !hits.length) return null;
  const up = String(key).toUpperCase();
  const exact = hits.find((h) => String((h && h.name) || '').toUpperCase() === up);
  const hit = exact || hits[0];
  return { libraryUuid: (hit && hit.libraryUuid) || sysLib, name: hit && hit.name,
           uuid: hit && hit.uuid, matched: exact ? 'exact' : 'fuzzy' };
}
const placed = [], missing = [], fuzzy = [], pinGeom = {};
for (const c of COMPONENTS) {
  let dev = (A.devices || {})[c.ref] || null;
  if (!dev) dev = await resolveDevice(c);
  if (!dev || !dev.name) { missing.push({ ref: c.ref, key: c.mpn || c.value || '' }); continue; }
  if (dev.matched === 'fuzzy') fuzzy.push({ ref: c.ref, device: dev.name });
  const r = await eda.sch_SourcePrimitiveComponent.add({
    ...ctx, libraryUuid: dev.libraryUuid, name: dev.name,
    x: c.x, y: c.y, designator: c.ref, rotation: c.rotation || 0, mirror: false
  });
  if (!r || !r.ok) throw new Error(c.ref + ' 落位失败：' + JSON.stringify(r && r.error));
  const id = r.value && (r.value.primitiveId || r.value.id);
  const got = await eda.sch_SourcePrimitiveComponent.get({ ...ctx, primitiveId: id });
  if (!got || !got.ok) throw new Error(c.ref + ' 读回失败：' + JSON.stringify(got && got.error));
  const g = await eda.sch_SourcePin.getGeometry({ ...ctx, primitiveId: id });
  if (!g || !g.ok) throw new Error(c.ref + ' 读引脚几何失败：' + JSON.stringify(g && g.error));
  pinGeom[c.ref] = g.value;
  placed.push({ ref: c.ref, primitiveId: id, device: dev.name,
                pins: ((g.value || []).length) });
}
return { ok: missing.length === 0, placed, missing, fuzzy, pinGeom };
"""

_JS_WIRE = _JS_HEADER + """
const NET_PINS = $NETS;   // [{net, pins:[[ref, pinNumber], ...]}] 只含位号+引脚号
const p = await eda.dmt_Project.getCurrentProjectInfo();
if (!p || !p.data || !p.data[0] || !p.data[0].schematic) {
  throw new Error('没有可写的原理图：先跑落位步骤');
}
const ctx = { projectId: p.uuid,
              schematicName: p.data[0].schematic.name,
              pageName: p.data[0].schematic.page[0].name };
const all = await eda.sch_PrimitiveComponent.getAll();
const byRef = new Map();
for (const c of (all || [])) {
  let des = '', id = '';
  try { des = c.getState_Designator ? c.getState_Designator() : (c.designator || ''); } catch (e) {}
  try { id = c.getState_PrimitiveId ? c.getState_PrimitiveId() : (c.primitiveId || c.id || ''); } catch (e) {}
  if (des && id) byRef.set(String(des), id);
}
const geoCache = {};
async function pinsOf(ref) {
  if (geoCache[ref]) return geoCache[ref];
  const pid = byRef.get(String(ref));
  if (!pid) throw new Error('找不到器件 ' + ref + ' 的 primitiveId（先跑落位步骤）');
  const g = await eda.sch_SourcePin.getGeometry({ ...ctx, primitiveId: pid });
  if (!g || !g.ok) throw new Error(ref + ' getGeometry 失败：' + JSON.stringify(g && g.error));
  geoCache[ref] = g.value || [];
  return geoCache[ref];
}
function bboxOf(pin) {
  const bb = pin && (pin.bodyBBox || pin.bbox || pin.bodyBbox);
  if (!bb) return null;
  const x0 = (bb.x0 !== undefined) ? bb.x0 : ((bb.x !== undefined) ? bb.x : bb.left);
  const y0 = (bb.y0 !== undefined) ? bb.y0 : ((bb.y !== undefined) ? bb.y : bb.top);
  const x1 = (bb.x1 !== undefined) ? bb.x1 : ((bb.x !== undefined) ? bb.x + (bb.width || 0) : bb.right);
  const y1 = (bb.y1 !== undefined) ? bb.y1 : ((bb.y !== undefined) ? bb.y + (bb.height || 0) : bb.bottom);
  if ([x0, y0, x1, y1].some((v) => typeof v !== 'number')) return null;
  return { x0, y0, x1, y1 };
}
function connectPoint(pin) {
  // 连接点：优先用 getGeometry 直接给出的点；只有缺字段时才用 side/length/bodyBBox 拼
  if (pin && typeof pin.x === 'number' && typeof pin.y === 'number')
    return { x: pin.x, y: pin.y, source: 'point' };
  if (pin && pin.point && typeof pin.point.x === 'number')
    return { x: pin.point.x, y: pin.point.y, source: 'point' };
  if (pin && pin.connectionPoint && typeof pin.connectionPoint.x === 'number')
    return { x: pin.connectionPoint.x, y: pin.connectionPoint.y, source: 'point' };
  const bb = bboxOf(pin || {});
  if (!bb) return null;
  let x = (bb.x0 + bb.x1) / 2, y = (bb.y0 + bb.y1) / 2;
  const side = String((pin && pin.side) || '').toLowerCase();
  const len = Number((pin && pin.length) || 0);
  const dir = pin && pin.direction;
  if (side.indexOf('top') >= 0) y = bb.y1;
  else if (side.indexOf('bottom') >= 0) y = bb.y0;
  else if (side.indexOf('left') >= 0) x = bb.x0;
  else if (side.indexOf('right') >= 0) x = bb.x1;
  if (typeof dir === 'number') {
    x += Math.cos(dir * Math.PI / 180) * len;
    y += Math.sin(dir * Math.PI / 180) * len;
  } else if (typeof dir === 'string') {
    const d = dir.toLowerCase();
    if (d.indexOf('up') >= 0) y += len;
    else if (d.indexOf('down') >= 0) y -= len;
    else if (d.indexOf('left') >= 0) x -= len;
    else if (d.indexOf('right') >= 0) x += len;
  }
  return { x, y, source: 'geometry:', side: side || null, length: len };
}
const PIN_KEYS = ['pinNumber', 'number', 'num', 'pin', 'pinName', 'name', 'id'];
function pickPin(pins, num) {
  for (const k of PIN_KEYS) {
    for (const pin of (pins || [])) {
      if (pin && pin[k] !== undefined && String(pin[k]) === String(num)) return pin;
    }
  }
  const idx = Number(num) - 1;
  if (Number.isFinite(idx) && idx >= 0 && idx < (pins || []).length) return pins[idx];
  return null;
}
const wires = [], labels = [], problems = [];
for (const item of NET_PINS) {
  const pts = [];
  for (const pair of item.pins) {
    const ref = pair[0], num = pair[1];
    let pin = null;
    try { pin = pickPin(await pinsOf(ref), num); }
    catch (e) { problems.push({ net: item.net, ref, pin: num, error: String(e) }); continue; }
    if (!pin) { problems.push({ net: item.net, ref, pin: num, error: '引脚几何里没有该引脚号' }); continue; }
    const pt = connectPoint(pin);
    if (!pt || typeof pt.x !== 'number' || typeof pt.y !== 'number') {
      problems.push({ net: item.net, ref, pin: num, error: '引脚几何缺连接点' }); continue;
    }
    pts.push({ ref, pin: num, x: pt.x, y: pt.y, source: pt.source });
  }
  if (pts.length < 2) continue;
  // 同网引脚按 L 形两段相连：顶点只由两个 API 返回的点组合而成，不引入新坐标
  for (let i = 0; i < pts.length - 1; i++) {
    const a = pts[i], b = pts[i + 1];
    const line = (a.y === b.y || a.x === b.x) ? [a.x, a.y, b.x, b.y]
                                              : [a.x, a.y, b.x, a.y, b.x, b.y];
    const r = await eda.sch_SourcePrimitiveWire.add({ ...ctx, net: item.net, line });
    if (!r || !r.ok) {
      problems.push({ net: item.net, error: 'wire: ' + JSON.stringify(r && r.error) });
      continue;
    }
    wires.push({ net: item.net, line });
  }
  // 网络标签与走线互为双保险（Source 属性 API，§1.3）
  for (const pt of pts) {
    try {
      const r = await eda.sch_SourcePrimitiveAttribute.addNetLabel(
        { ...ctx, net: item.net, x: pt.x, y: pt.y, rotation: 0 });
      if (r && r.ok) labels.push({ net: item.net, ref: pt.ref, pin: pt.pin });
      else problems.push({ net: item.net, ref: pt.ref,
                           warning: 'addNetLabel 未生效：' + JSON.stringify(r && r.error) });
    } catch (e) {
      problems.push({ net: item.net, ref: pt.ref, warning: 'addNetLabel 异常：' + String(e) });
    }
  }
}
return { ok: problems.filter((x) => !x.warning).length === 0,
         wires: wires.length, labels: labels.length, problems: problems.slice(0, 40) };
"""

_JS_PERSIST = _JS_HEADER + """
const p = await eda.dmt_Project.getCurrentProjectInfo();
const projectId = p.uuid;
let ready = await eda.sch_SourceDocument.waitForPersistReady({ projectId, timeoutMs: 60000 });
if (!ready || !ready.ok) {
  const code = ready && ready.error && ready.error.code;
  if (code === 'PERSIST_TIMEOUT') {
    ready = await eda.sch_SourceDocument.waitForPersistReady({ projectId, timeoutMs: 120000 });
  }
}
if (!ready || !ready.ok) throw new Error('persist 失败：' + JSON.stringify(ready && ready.error));
return { ok: true, notApplicable: !!(ready.value && ready.value.notApplicable),
         value: ready.value };
"""

_JS_CONSISTENT = _JS_HEADER + """
await eda.sch_Document.save();
const r = await eda.sch_Document.waitForAllDocsConsistent();
if (r && r.ok === false && r.timeout !== true) {
  throw new Error('waitForAllDocsConsistent 失败：' + JSON.stringify(r));
}
return { ok: true, result: r || null };
"""

_JS_SCH_DRC = _JS_HEADER + """
await eda.sch_Document.save();
await eda.sch_Document.waitForAllDocsConsistent();
const verbose = await eda.sch_Drc.check(true, false, true);
const passed = await eda.sch_Drc.check(true, false, false);
const violations = (verbose || []).map((v) => {
  const prims = (v && v.primitives) || [];
  return String((v && (v.rule || v.type)) || '') + ':' +
         prims.map((x) => (x && x.name) || '').join('|');
});
return { ok: passed === true, passed: passed === true,
         violationCount: (verbose || []).length, violations: violations.slice(0, 50) };
"""

_JS_PROJECT_DIR = """
const info = await eda.dmt_Project.getCurrentProjectInfo();
let dir = (info && (info.path || info.projectPath || info.folderPath)) || '';
if (!dir) {
  try {
    const roots = await eda.sys_FileSystem.getProjectsPaths();
    const base = (roots && roots.length) ? roots[0] : '';
    dir = base ? (base + '/' + NAME + '/') : '';
  } catch (e) { dir = ''; }
}
dir = String(dir || '');
if (dir && dir.charAt(dir.length - 1) !== '/') dir = dir + '/';
"""

_JS_NETLIST = _JS_HEADER + """
const NAME = $NAME;
""" + _JS_PROJECT_DIR + """
const f = await eda.sch_ManufactureData.getNetlistFile(NAME + '_NET', 'Protel2');
const txt = await f.text();
const saved = await eda.sys_FileSystem.saveFileToFileSystem(
  dir + 'netlist.net', new Blob([String(txt || '')], { type: 'text/plain' }), undefined);
return { ok: saved !== false, name: f.name, size: f.size, chars: String(txt || '').length,
         text: String(txt || '').slice(0, 60000), dir,
         artifact: saved === false ? null : 'netlist.net' };
"""

_JS_BOM = _JS_HEADER + """
const NAME = $NAME;
""" + _JS_PROJECT_DIR + """
const csv = await eda.sch_ManufactureData.getBomFile('BOM', 'csv');
const csvText = await csv.text();
const saved = await eda.sys_FileSystem.saveFileToFileSystem(
  dir + 'BOM.csv', new Blob([String(csvText || '')], { type: 'text/csv' }), undefined);
return { ok: saved !== false, rows: Math.max(0, String(csvText || '').split('\\n').length - 1),
         dir, artifact: saved === false ? null : 'BOM.csv' };
"""

_JS_PNG = _JS_HEADER + """
const NAME = $NAME;
""" + _JS_PROJECT_DIR + """
const png = await eda.sch_ManufactureData.getPngFile(NAME, { width: 1400 });
const saved = await eda.sys_FileSystem.saveFileToFileSystem(dir + 'eda-sch.png', png, undefined);
return { ok: saved !== false, size: png && png.size, dir,
         artifact: saved === false ? null : 'eda-sch.png' };
"""


def _js(template: str, **values: Any) -> str:
    """把 Python 数据渲染进 JS 模板：一律 `json.dumps`，保证字符串带引号、对象合法。"""
    mapping = {k: json.dumps(v, ensure_ascii=False, indent=2) for k, v in values.items()}
    return Template(template).substitute(**mapping)


def _sch_steps(project: str, design: dict, args, state: dict) -> list[dict]:
    """把 design 编译成一组可审查的 .js 步骤（dry-run 与真跑用同一份输入）。"""
    steps: list[dict] = []
    directory = _steps_dir(project) or project
    os.makedirs(directory, exist_ok=True)
    meta = _project_meta(project)
    friendly = str(meta.get("name") or os.path.basename(os.path.abspath(project)))
    safe = _safe_name(friendly)
    timeout_default = int(getattr(args, "timeout", None) or DEFAULT_STEP_TIMEOUT_MS)

    def add(name: str, slug: str, js: str, timeout_ms: int) -> None:
        index = len(steps)
        path = os.path.join(directory, f"step{index:02d}_{slug}.js")
        steps.append({"name": name, "slug": slug, "path": path, "js": js,
                      "timeout_ms": timeout_ms})

    add("create-project", "create_project",
        _js(_JS_CREATE_PROJECT, FRIENDLY=friendly, NAME=safe,
            DESC=f"PCB Forge 1.7.0 edacli 生成：{friendly}"),
        min(timeout_default, 180000))
    components = design["components"]
    grid = _sch_grid(len(components))
    for batch_index, batch in enumerate(_batches(components, BATCH_COMPONENTS), 1):
        payload = []
        for offset, comp in enumerate(batch):
            x, y = grid[(batch_index - 1) * BATCH_COMPONENTS + offset]
            payload.append({"ref": comp["ref"], "mpn": comp.get("mpn") or "",
                            "value": comp.get("value") or "",
                            "footprint": comp.get("footprint") or "",
                            "x": x, "y": y, "rotation": 0})
        add(f"place-{batch_index:02d}", f"place_{batch_index:02d}",
            _js(_JS_PLACE, COMPONENTS=payload), timeout_default)
    wire_nets = [{"net": net["name"],
                  "pins": [[p["ref"], p["pin"]] for p in net["pins"]]}
                 for net in design["nets"] if len(net["pins"]) >= 2]
    for batch_index, batch in enumerate(_batches(wire_nets, BATCH_NETS), 1):
        add(f"wire-{batch_index:02d}", f"wire_{batch_index:02d}",
            _js(_JS_WIRE, NETS=batch), timeout_default)
    add("persist", "persist", _JS_PERSIST, 180000)
    add("consistent", "consistent", _JS_CONSISTENT, 120000)
    add("sch-drc", "sch_drc", _JS_SCH_DRC, 180000)
    add("netlist", "netlist", _js(_JS_NETLIST, NAME=safe), 120000)
    add("bom", "bom", _js(_JS_BOM, NAME=safe), 120000)
    add("png", "png", _js(_JS_PNG, NAME=safe), 120000)
    if len(components) > 90:
        state["warnings"].append(
            f"器件 {len(components)} 颗超过单页 A4 栅格容量：生成的落位坐标会超出图框，"
            "建议先按 modules 分区再分页落图")
    if not wire_nets:
        state["warnings"].append("没有 ≥2 引脚的网络：只落器件不画线（检查 netlist.json）")
    return steps


def _ensure_session(project: str | None, args, state: dict, cand: dict, *,
                    path: str = "", headless: bool = True) -> bool:
    """确保有可用会话：优先复用 --session / 上次状态里的；否则自己 open 一个。"""
    session = _resolve_session(project, args)
    if session:
        state["session"] = session
        return True
    cli = ["open"]
    if path:
        cli += ["--path", util.to_posix(path)]
    if headless:
        cli += ["--headless", "true"]
    if not getattr(args, "yes", False):
        _add_step(state, "open", None, dry_run=True,
                  planned_argv=list(cand["argv"]) + cli)
        return True
    res = call_cli(cand, cli, timeout_ms=90000)
    _add_step(state, "open", res)
    _save_evidence(project, len(state["steps"]), "open", res)
    session = _session_from(res) if res.get("ok") else None
    if not session:
        state["errors"].append(str(res.get("error") or "自动 open 失败：没有拿到 sessionId"))
        state["hints"].extend(res.get("hint") or _diagnose("NOT_CONNECTED"))
        return False
    state["session"] = session
    state["_opened_session"] = True
    return True


def _execute_steps(project: str, args, state: dict, cand: dict,
                   steps: list[dict]) -> bool:
    """顺序执行（或 dry-run 只落盘）步骤；任一步失败即停（fail-closed）。"""
    dry = not bool(getattr(args, "yes", False))
    session = state.get("session")
    for item in steps:
        util.write_text(item["path"], item["js"])
        rel = util.relposix(item["path"], project)
        if dry:
            _add_step(state, item["name"], None, js=rel, dry_run=True,
                      planned_argv=(list(cand["argv"]) + [
                          "invoke", "--session", session or "<session>",
                          "--code-file", rel, "--timeout", str(item["timeout_ms"])]))
            continue
        if not session:
            state["errors"].append(f"{item['name']}：没有会话（先 open）")
            return False
        cli = ["invoke", "--session", session, "--code-file", item["path"],
               "--timeout", str(item["timeout_ms"])]
        res = call_cli(cand, cli, timeout_ms=int(item["timeout_ms"]) + 10000)
        ok, err = _business_ok(res)
        _add_step(state, item["name"], res, js=rel,
                  extra={"timeout_ms": item["timeout_ms"]})
        _save_evidence(project, len(state["steps"]), item["name"], res)
        _collect_artifacts(state, res)
        if not ok:
            if err:
                state["errors"].append(f"{item['name']}：{err}")
            state["hints"].extend(res.get("hint") or [])
            return False
    return True


def _finish_session(project: str, args, state: dict, cand: dict) -> bool:
    """只关自己 open 的会话；用户的会话一律不动（CLI 文档 §2.9）。"""
    if not state.get("_opened_session") or not state.get("session"):
        return True
    cli = ["session", "close", "--session", state["session"], "--destroy"]
    res = call_cli(cand, cli, timeout_ms=60000)
    _add_step(state, "close", res)
    _save_evidence(project, len(state["steps"]), "close", res)
    if not res.get("ok"):
        state["warnings"].append("收尾 session close 失败：窗口可能还在，"
                                 "手动关掉或重跑 `edacli close --session ... --destroy --yes`")
        return False
    state["_closed_session"] = True
    return True


def _netlist_net_names(text: str) -> set[str]:
    """从 Protel2 网表里抠网络名：``(`` 之后第一行是网络名（CLI 文档 §8.8）。"""
    names: set[str] = set()
    lines = [ln.rstrip() for ln in str(text or "").splitlines()]
    for i, line in enumerate(lines):
        if line.strip() != "(":
            continue
        for j in range(i + 1, min(i + 4, len(lines))):
            token = lines[j].strip()
            if not token or token == "(":
                continue
            names.add(token.split()[0])
            break
    return names


def _verify_sch_netlist(state: dict, design: dict) -> None:
    """把导出的网表与设计意图对齐：缺网络就是接线错了（不是「差一点」）。"""
    expected = [net["name"] for net in design["nets"] if len(net["pins"]) >= 2]
    step = next((s for s in state.get("steps") or []
                 if s.get("step") == "netlist" and not s.get("dry_run")), None)
    value = ((step or {}).get("envelope") or {}).get("value")
    text = value.get("text") if isinstance(value, dict) else None
    if not text:
        state["warnings"].append("没拿到 netlist 文本：跳过网络核对"
                                 "（检查 export 步骤的 value.text）")
        return
    found = _netlist_net_names(text)
    missing = [name for name in expected if name not in found]
    state["verify"] = {"expected_nets": len(expected), "netlist_nets": len(found),
                       "missing": missing[:20]}
    if missing:
        state["warnings"].append(
            f"netlist 里缺 {len(missing)} 个网络的连接：{', '.join(missing[:8])}"
            "（走线端点/网络标签没对上，先看 DRC 与引脚几何）")
        state["ok"] = False


def _build_sch(project: str, args, state: dict, cand: dict) -> None:
    design = _load_design(project)
    state["design"] = {"components": len(design["components"]),
                       "nets": len(design["nets"]), "sources": design["sources"]}
    state["warnings"].extend(design["warnings"])
    if not design["components"]:
        state["errors"].append("工程里没有器件：先跑 `pcbforge netlist` 生成 design.json/"
                               "parts.csv/netlist.json")
        return
    steps = _sch_steps(project, design, args, state)
    if str(getattr(args, "path", "") or "").strip():
        state["warnings"].append(
            "build-sch 会按 CLI 文档 §9.5.1 用 createProject 新建工程，--path 不参与打开；"
            "要写已有工程请用 build-pcb --path（或先自己 open 再 invoke）")
    if not _ensure_session(project, args, state, cand, path="", headless=True):
        return
    ok = _execute_steps(project, args, state, cand, steps)
    state["ok"] = ok and not state.get("errors")
    if not getattr(args, "yes", False):
        state["warnings"].append(
            f"dry-run：已生成 {len(steps)} 个 .js（{util.relposix(_steps_dir(project) or project, project)}/），"
            "加 --yes 才会真正 open 会话并逐步 invoke")
        return
    if ok:
        _verify_sch_netlist(state, design)
    _finish_session(project, args, state, cand)


# --------------------------------------------------------------------------- #
# build-pcb：api 模式（Source/Primitive API）与 file 模式（记录 + format validate）
# --------------------------------------------------------------------------- #
_JS_PCB_OUTLINE = _JS_HEADER + """
const OUTLINE = $OUTLINE;   // 板框顶点 [[x,y], ...]，单位 mil，闭环由脚本补
const info = await eda.dmt_Project.getCurrentProjectInfo();
if (!info || !info.data || !info.data[0] || !info.data[0].pcb) {
  throw new Error('当前没有带 PCB 的工程：用 --path 指向 .eprj3（§8.12）');
}
const pcbUuid = info.data[0].pcb.uuid;
const tabId = await eda.dmt_EditorControl.openDocument(pcbUuid);
await eda.dmt_EditorControl.waitForDocumentReady(tabId);
if (OUTLINE.length < 3) throw new Error('板框顶点少于 3 个：board.json outline 不合法');
const path = [];
for (let i = 0; i < OUTLINE.length; i++) {
  if (i === 1) path.push('L');
  path.push(OUTLINE[i][0], OUTLINE[i][1]);
}
path.push(OUTLINE[0][0], OUTLINE[0][1]);
const errors = [];
let method = 'polyline';
try {
  // 板框：POLY + layerId=11（BOARD_OUTLINE），§8.12
  const poly = eda.pcb_MathPolygon.createPolygon(path);
  await eda.pcb_PrimitivePolyline.create('', 11, poly, 10, false);
} catch (e) {
  errors.push('polyline: ' + String(e));
  method = 'lines';
  // 回退：BOARD_OUTLINE 线段（pcb_PrimitiveLine.create 的签名已被现有实现实测）
  for (let i = 0; i < OUTLINE.length; i++) {
    const a = OUTLINE[i], b = OUTLINE[(i + 1) % OUTLINE.length];
    try { await eda.pcb_PrimitiveLine.create('', 11, a[0], a[1], b[0], b[1], 10); }
    catch (e2) { errors.push('line: ' + String(e2)); }
  }
}
return { ok: errors.length === 0, pcbUuid, tabId, method, errors };
"""

_JS_PCB_IMPORT = _JS_HEADER + """
await eda.pcb_Document.importChanges(undefined, true);   // force=true，§8.12
return { ok: true };
"""

_JS_PCB_PLACE = _JS_HEADER + """
const COMPONENTS = $COMPONENTS;   // [{ref,x,y,angle,top}] 单位 mil
const all = await eda.pcb_PrimitiveComponent.getAll();
const byRef = {};
for (const c of (all || [])) {
  try { byRef[String(c.getState_Designator())] = c; } catch (e) {}
}
const placed = [], missing = [], errors = [];
for (const t of COMPONENTS) {
  const c = byRef[String(t.ref)];
  if (!c) { missing.push(t.ref); continue; }
  try {
    await eda.pcb_PrimitiveComponent.modify(c, {
      x: t.x, y: t.y, rotation: t.angle || 0, layer: t.top === false ? 2 : 1,
      designator: t.ref
    });
    placed.push(t.ref);
  } catch (e) { errors.push(t.ref + ': ' + String(e)); }
}
return { ok: missing.length === 0 && errors.length === 0,
         placed: placed.length, missing, errors: errors.slice(0, 20) };
"""

_JS_PCB_TRACKS = _JS_HEADER + """
const TRACKS = $TRACKS;   // [{net, layer, x1,y1,x2,y2, width}] 单位 mil
const errors = [];
let count = 0;
for (const t of TRACKS) {
  try {
    await eda.pcb_PrimitiveLine.create(t.net || '', t.layer,
      t.x1, t.y1, t.x2, t.y2, t.width);
    count += 1;
  } catch (e) { errors.push((t.net || '') + ': ' + String(e)); }
}
return { ok: errors.length === 0, tracks: count, errors: errors.slice(0, 20) };
"""

_JS_PCB_VIAS = _JS_HEADER + """
const VIAS = $VIAS;   // [{net,x,y,drill,size}] 单位 mil
const errors = [];
let count = 0;
for (const v of VIAS) {
  try {
    await eda.pcb_PrimitiveVia.create(v.net || '', v.x, v.y, v.drill, v.size);
    count += 1;
  } catch (e) { errors.push((v.net || '') + ': ' + String(e)); }
}
return { ok: errors.length === 0, vias: count, errors: errors.slice(0, 20) };
"""

_JS_PCB_SAVE_DRC = _JS_HEADER + """
const saved = await eda.pcb_Document.save();
const passed = await eda.pcb_Drc.check(true, false, false);
let detail = null;
if (passed !== true) {
  try { detail = await eda.pcb_Drc.checkDetailed(); }
  catch (e) { detail = String(e); }
}
const detailText = detail ? JSON.stringify(detail) : null;
return { ok: passed === true && saved !== false, saved, passed: passed === true,
         detail: detailText ? detailText.slice(0, 4000) : null };
"""


def _pcb_payload(board: dict, state: dict) -> dict:
    """把 board.json 转成客户端单位（mil / layerId）的业务数据。"""
    outline = []
    raw_outline = board.get("outline") or {}
    points = raw_outline.get("points") if isinstance(raw_outline, dict) else raw_outline
    for point in points or []:
        if isinstance(point, (list, tuple)) and len(point) >= 2:
            outline.append([_pcb_mil(point[0]), _pcb_mil(point[1])])
    components = []
    for fp in board.get("footprints") or []:
        if not isinstance(fp, dict) or not fp.get("ref"):
            continue
        components.append({"ref": str(fp.get("ref")),
                           "x": _pcb_mil(fp.get("x") or 0),
                           "y": _pcb_mil(fp.get("y") or 0),
                           "angle": round(float(fp.get("angle") or 0), 3),
                           "top": str(fp.get("side") or "top") != "bottom"})
    tracks = []
    for track in board.get("tracks") or []:
        if not isinstance(track, dict):
            continue
        layer = _pcb_layer(track.get("layer"))
        pts = track.get("points") or []
        for i in range(len(pts) - 1):
            a, b = pts[i], pts[i + 1]
            if abs(float(a[0]) - float(b[0])) < 1e-9 and \
                    abs(float(a[1]) - float(b[1])) < 1e-9:
                continue
            tracks.append({"net": str(track.get("net") or ""), "layer": layer,
                           "x1": _pcb_mil(a[0]), "y1": _pcb_mil(a[1]),
                           "x2": _pcb_mil(b[0]), "y2": _pcb_mil(b[1]),
                           "width": _pcb_mil(track.get("width") or 0.25)})
    vias = []
    for via in board.get("vias") or []:
        if not isinstance(via, dict):
            continue
        vias.append({"net": str(via.get("net") or ""), "x": _pcb_mil(via.get("x") or 0),
                     "y": _pcb_mil(via.get("y") or 0),
                     "drill": _pcb_mil(via.get("drill") or 0.3),
                     "size": _pcb_mil(via.get("size") or 0.6)})
    if not outline:
        state["errors"].append("board.json 缺 outline：先跑 `pcbforge board`")
    if not components:
        state["warnings"].append("board.json 没有 footprints：只画板框/走线，不放器件")
    return {"outline": outline, "components": components, "tracks": tracks, "vias": vias}


def _pcb_api_steps(project: str, payload: dict, args, state: dict) -> list[dict]:
    steps: list[dict] = []
    directory = _steps_dir(project) or project
    os.makedirs(directory, exist_ok=True)
    timeout_default = int(getattr(args, "timeout", None) or DEFAULT_STEP_TIMEOUT_MS)

    def add(name: str, slug: str, js: str, timeout_ms: int) -> None:
        index = len(steps)
        steps.append({"name": name, "slug": slug,
                      "path": os.path.join(directory, f"step{index:02d}_{slug}.js"),
                      "js": js, "timeout_ms": timeout_ms})

    add("pcb-outline", "pcb_outline", _js(_JS_PCB_OUTLINE, OUTLINE=payload["outline"]),
        min(timeout_default, 180000))
    add("pcb-import-changes", "pcb_import", _JS_PCB_IMPORT, 240000)
    for index, batch in enumerate(_batches(payload["components"], BATCH_COMPONENTS), 1):
        add(f"pcb-place-{index:02d}", f"pcb_place_{index:02d}",
            _js(_JS_PCB_PLACE, COMPONENTS=batch), timeout_default)
    for index, batch in enumerate(_batches(payload["tracks"], BATCH_TRACKS), 1):
        add(f"pcb-tracks-{index:02d}", f"pcb_tracks_{index:02d}",
            _js(_JS_PCB_TRACKS, TRACKS=batch), timeout_default)
    for index, batch in enumerate(_batches(payload["vias"], BATCH_VIAS), 1):
        add(f"pcb-vias-{index:02d}", f"pcb_vias_{index:02d}",
            _js(_JS_PCB_VIAS, VIAS=batch), 120000)
    add("pcb-save-drc", "pcb_save_drc", _JS_PCB_SAVE_DRC, 240000)
    if not payload["tracks"]:
        state["warnings"].append("board.json 没有 tracks：PCB 只放器件不布线（先跑 pcb_route）")
    return steps


# ------------------------------ file 模式 --------------------------------- #
def _record_line(type_: str, ticket: int, rid: str, body: dict) -> str:
    """``{"type","ticket","id"}||{payload}|`` + LF（CLI 文档 §9.2）。"""
    shell = json.dumps({"type": type_, "ticket": ticket, "id": rid},
                       ensure_ascii=False, separators=(",", ":"))
    payload = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    return shell + "||" + payload + "|"


def _rand_id() -> str:
    return uuid.uuid4().hex[:16]


def _pcb_records(board: dict, name: str, state: dict) -> str:
    """生成 .epcb2 的**业务记录**（POLY/NET/LINE）。

    文档 §9.6 明确：模板记录（DOCHEAD/LAYER/RULE/PREFERENCE…）与库文档
    （SYMBOL/FOOTPRINT/DEVICE）必须从编辑器导出文件里复制，不要手写。所以这里只写
    能独立表达的业务记录，并把 `format validate` 当门：不通过就不落盘。
    """
    payload = _pcb_payload(board, state)
    lines: list[str] = []
    ticket = 0

    def emit(type_: str, body: dict) -> str:
        nonlocal ticket
        ticket += 1
        rid = _rand_id()
        lines.append(_record_line(type_, ticket, rid, body))
        return rid

    # DOCHEAD：文档头（字段以编辑器导出为准；validate 会指出缺什么）
    emit("DOCHEAD", {"docType": "PCB", "uuid": _rand_id(), "name": name})
    nets: set[str] = set()
    for footprint in board.get("footprints") or []:
        if not isinstance(footprint, dict):
            continue
        pads = footprint.get("pads")
        if isinstance(pads, dict):
            for net in pads.values():
                if net:
                    nets.add(str(net))
    for track in payload["tracks"]:
        if track["net"]:
            nets.add(track["net"])
    for via in payload["vias"]:
        if via["net"]:
            nets.add(via["net"])
    for net in sorted(nets):
        emit("NET", {"netType": None, "specialColor": None, "retLine": True,
                     "differentialName": None, "isPositiveNet": False,
                     "equalLengthGroupName": None})
    outline = payload["outline"]
    if len(outline) >= 3:
        path: list[Any] = []
        for index, point in enumerate(outline):
            if index == 1:
                path.append("L")
            path += [point[0], point[1]]
        path += [outline[0][0], outline[0][1]]
        emit("POLY", {"partitionId": "", "groupId": 0, "netName": "",
                      "layerId": 11, "width": 10, "path": path,
                      "locked": False, "zIndex": -1, "polyType": "NORMAL"})
    for track in payload["tracks"]:
        emit("LINE", {"partitionId": "", "groupId": 0, "netName": track["net"],
                      "layerId": track["layer"], "startX": track["x1"],
                      "startY": track["y1"], "endX": track["x2"],
                      "endY": track["y2"], "width": track["width"],
                      "locked": False, "zIndex": -1})
    state["records"] = {"count": len(lines), "nets": len(nets),
                        "outline_points": len(outline),
                        "tracks": len(payload["tracks"]),
                        "note": "只写业务记录；模板/库文档必须从编辑器导出文件复制（§9.6）"}
    return "\n".join(lines) + ("\n" if lines else "")


def _validate_records(text: str) -> list[dict]:
    """本地结构校验（format validate 之前的 pre-write gate，CLI 文档 §9.5.4）。"""
    problems: list[dict] = []
    ids: set[str] = set()
    for number, line in enumerate(str(text or "").splitlines(), 1):
        if not line.strip():
            continue
        if not line.endswith("|"):
            problems.append({"line": number, "message": "行尾缺 '|'（CLI 文档 §9.2）"})
            continue
        shell_text, _, payload_text = line[:-1].partition("||")
        try:
            shell = json.loads(shell_text)
            payload = json.loads(payload_text)
        except json.JSONDecodeError as exc:
            problems.append({"line": number, "message": f"JSON 解析失败：{exc}"})
            continue
        if not isinstance(shell, dict) or not isinstance(payload, dict):
            problems.append({"line": number, "message": "外壳/负载必须是 JSON 对象"})
            continue
        for key in ("type", "ticket", "id"):
            if key not in shell:
                problems.append({"line": number, "message": f"外壳缺字段 {key}"})
        rid = str(shell.get("id") or "")
        if rid:
            if rid in ids:
                problems.append({"line": number, "message": f"id 重复：{rid}"})
            ids.add(rid)
        if shell.get("type") == "LINE":
            try:
                sx, sy = float(payload["startX"]), float(payload["startY"])
                ex, ey = float(payload["endX"]), float(payload["endY"])
                if abs(sx - ex) > 1e-9 and abs(sy - ey) > 1e-9:
                    problems.append({"line": number,
                                     "message": "LINE 不是正交线段（§9.6 走线必须正交）"})
            except (KeyError, TypeError, ValueError):
                problems.append({"line": number, "message": "LINE 缺坐标字段"})
        if shell.get("type") == "POLY" and payload.get("layerId") != 11:
            problems.append({"line": number, "message": "POLY 板框必须用 layerId=11"})
    return problems


def _build_pcb_file(project: str, args, state: dict, cand: dict, board: dict) -> None:
    name = _safe_name(str(board.get("name") or os.path.basename(project)))
    build_dir = os.path.join(_steps_dir(project) or project, "build")
    os.makedirs(build_dir, exist_ok=True)
    record_path = os.path.join(build_dir, f"{name}.epcb2")
    text = _pcb_records(board, name, state)
    util.write_text(record_path, text)
    rel = util.relposix(record_path, project)
    state["artifacts"].append(rel)
    local = _validate_records(text)
    state["validation"] = {"file": rel, "local_ok": not local, "problems": local[:50],
                           "problem_count": len(local), "stage": "local"}
    if local:
        state["warnings"].append(f"本地结构校验发现 {len(local)} 个问题，仍交给 format validate 复核")
    if not getattr(args, "yes", False):
        _add_step(state, "pcb-records", None, dry_run=True, js=rel,
                  planned_argv=list(cand["argv"]) + ["format", "validate", "--file", rel])
        state["warnings"].append("dry-run：已生成业务记录，未执行 format validate、未落盘")
        state["ok"] = not state.get("errors")       # 记录已生成 = dry-run 目标达成
        return
    res = call_cli(cand, ["format", "validate", "--file", util.to_posix(record_path)],
                   timeout_ms=120000)
    _add_step(state, "pcb-records", res, js=rel)
    _save_evidence(project, len(state["steps"]), "pcb-records", res)
    if not res.get("ok"):
        state["errors"].append(str(res.get("error") or "format validate 失败"))
        state["hints"].extend(res.get("hint") or [])
        return
    value = res.get("value") if isinstance(res.get("value"), dict) else {}
    problems = value.get("problems") or []
    value_ok = value.get("ok") is not False
    state["validation"] = {"file": rel, "summary": value.get("summary") or "",
                           "ok": value_ok, "problems": problems[:50],
                           "problem_count": len(problems), "stage": "client"}
    if not value_ok:
        state["errors"].append(
            f"format validate 未通过（{len(problems)} 个问题）：不落盘，先补 DOCHEAD/模板记录"
            "（§9.6 建议 1：模板与库文档必须从编辑器导出文件复制）")
        return
    target = str(getattr(args, "path", "") or "").strip()
    if not target:
        state["warnings"].append("没有 --path：只验证不落盘（落盘需要目标 .eprj3 目录）")
        state["ok"] = True
        return
    if not os.path.isdir(target):
        state["errors"].append(f"--path 不是目录：{target}（file 模式要 .eprj3 工程目录）")
        return
    pcb_dir = os.path.join(target, "pcb")
    os.makedirs(pcb_dir, exist_ok=True)
    dst = os.path.join(pcb_dir, f"{name}.epcb2")
    util.write_text(dst, text)
    state["artifacts"].append(util.to_posix(dst))
    state["warnings"].append("已把 .epcb2 写进工程目录：编辑器会立刻重读（两向同步，§4.3），"
                             "请在客户端里复核对象数与 DRC")
    state["ok"] = True


def _pcb_mode(args) -> str:
    """解析 build-pcb 的写入方式：``--mode`` 与 ``--io-mode`` 都接受，非默认值优先。

    Host 侧的 ``--io-mode`` 是 ``--mode`` 的显式别名；两者 argparse 默认都是 ``api``，
    所以规则是：``--mode`` 非默认就用它，否则用非默认的 ``--io-mode``。
    ``pcb`` 是 ``api`` 的等价写法。
    """
    mode = str(getattr(args, "mode", "") or "").strip().lower()
    io_mode = str(getattr(args, "io_mode", "") or "").strip().lower()
    chosen = mode if mode and mode != "api" else (io_mode if io_mode and io_mode != "api"
                                                  else (mode or io_mode or "api"))
    chosen = {"pcb": "api"}.get(chosen, chosen)
    return chosen


def _build_pcb(project: str, args, state: dict, cand: dict) -> None:
    board = util.read_json(os.path.join(project, "board.json"), None)
    if not isinstance(board, dict):
        raise _Usage("缺 board.json：先跑 `pcbforge board`（build-pcb 不能凭空生成板）")
    mode = _pcb_mode(args)
    if mode not in ("api", "file"):
        raise _Usage(f"--mode 只能是 api 或 file：{mode}",
                     ["api = 走 Source/Primitive API 写当前工程；"
                      "file = 生成 .epcb2 记录后 format validate 再落盘"])
    if mode == "file":
        _build_pcb_file(project, args, state, cand, board)
        return
    payload = _pcb_payload(board, state)
    if not payload["outline"]:
        return
    if not getattr(args, "yes", False):
        steps = _pcb_api_steps(project, payload, args, state)
        _ensure_session(project, args, state, cand,
                        path=str(getattr(args, "path", "") or ""), headless=True)
        _execute_steps(project, args, state, cand, steps)
        state["warnings"].append(
            f"dry-run：已生成 {len(steps)} 个 PCB 写入脚本，加 --yes 才会真正执行")
        state["ok"] = not state.get("errors")       # 脚本已生成 = dry-run 目标达成
        return
    path = str(getattr(args, "path", "") or "")
    if not path and not _resolve_session(project, args):
        raise _Usage("build-pcb 需要一个已打开的工程：传 --path 指向 .eprj3，"
                     "或先 `edacli open --path ... --yes`",
                     ["PCB 写入必须在具体工程里做，不能写到别人的窗口（CLI 文档 §2.3）"])
    steps = _pcb_api_steps(project, payload, args, state)
    if not _ensure_session(project, args, state, cand, path=path, headless=True):
        return
    ok = _execute_steps(project, args, state, cand, steps)
    state["ok"] = ok and not state.get("errors")
    _finish_session(project, args, state, cand)


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
_HANDLERS = {
    "doctor": _cmd_doctor,
    "open": _cmd_open,
    "sessions": _cmd_sessions,
    "invoke": _cmd_invoke,
    "validate": _cmd_validate,
    "close": _cmd_close,
    "workflow": _cmd_workflow,
}


def _exit_code(state: dict) -> int:
    """退出码契约（Host 侧按它判成败，ok:false 绝不能映射成 0）。

    * 0 = 真执行成功；
    * 1 = 真执行失败 / 前置条件不满足（ok:false）；
    * 2 = 参数、用法或工程目录错；
    * 3 = dry-run（需人工确认，未被 `--yes` 授权）。
    """
    if state.get("usage_error"):
        return 2
    if state.get("dry_run"):
        return 3
    return 0 if state.get("ok") is True else 1


def cmd_edacli(args) -> int:
    """``pcbforge edacli <sub>`` 入口（由 ``cli.py`` 接线，本函数不动 cli.py）。

    约定：只 ``return`` 退出码，不 ``sys.exit``；输出一份 JSON 到 stdout，
    并把机器可读证据写到 ``<proj>/checks/edacli.json``（契约 §3.6）。
    """
    sub = str(getattr(args, "sub", None) or "doctor").strip().replace("_", "-")
    state = _new_state()
    state["sub"] = sub
    state["dry_run"] = not bool(getattr(args, "yes", False))
    project: str | None = None
    try:
        project = _project_arg(args)
        state["project"] = project
        if sub in ("build-sch", "build-pcb"):
            if not project:
                raise _Usage(f"{sub} 需要工程目录：`pcbforge edacli {sub} <工程目录>`")
            handler = _build_sch if sub == "build-sch" else _build_pcb
            # dry-run 不要求客户端存在：生成 .js 本身不需要 exe（BUG 2）
            cand = _attach_discovery(args, state, required=not state["dry_run"])
            if cand is not None:
                handler(project, args, state, cand)
            else:
                state["ok"] = False
        elif sub in _HANDLERS:
            _HANDLERS[sub](args, state, project)
        else:
            raise _Usage(f"未知子命令：{sub}",
                         [f"可用：{', '.join(SUBCOMMANDS)}"])
    except _Usage as exc:
        state["ok"] = False
        state["usage_error"] = True
        state["errors"].append(str(exc))
        state["hints"].extend(exc.hints or _diagnose("USAGE", str(exc)))
    except Exception as exc:                      # noqa: BLE001 工具入口不能抛给会话
        state["ok"] = False
        state["errors"].append(f"edacli {sub} 异常：{exc}")
        state["hints"].append("这是适配器内部异常：把完整输出贴给维护者（不要重试写操作）")
    if state["dry_run"]:
        # 一律写清「没执行」的边界；ok 由各子命令按 dry-run 目标是否达成本身判定：
        #   * doctor：exe 解析成功即真（BUG 4）；
        #   * build-sch/build-pcb：脚本已落盘即真（BUG 2）；
        #   * 其它（invoke/validate/open/close/sessions/workflow）：fail-closed，ok:false。
        state["warnings"].append("dry-run：未真正执行")
        if sub not in ("build-sch", "build-pcb", "doctor"):
            state["ok"] = False
    _finalize(project, state)
    print(json.dumps(_public_state(state), ensure_ascii=False, indent=2))
    return _exit_code(state)
