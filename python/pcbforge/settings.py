"""插件级配置（持久化），给「默认用哪套 EDA」和「用完是否回收」做开关。

位置：`$DSH_HOME/.pcbforge/config.json`，没有 DSH_HOME 时退到 `~/.dsh/.pcbforge/config.json`。

字段：
* `eda_backend`：`jlc`（默认，首选嘉立创 EDA）/ `kicad`（本地导出 KiCad/Gerber，不碰嘉立创）/
  `none`（完全禁用嘉立创联调，纯离线流程）；
* `auto_close`：True/False。写入类动作结束后关闭自己打开的 EDA 标签页并回到原工程，
  避免标签页/文档常驻、多工程串数据。

环境变量 `PCB_FORGE_EDA_BACKEND` 优先级高于配置文件（方便 CI/临时覆盖）。
"""
from __future__ import annotations

import json
import os

DEFAULTS = {"eda_backend": "jlc", "auto_close": True}
_BACKENDS = ("jlc", "kicad", "none")


def home() -> str:
    dsh = os.environ.get("DSH_HOME") or ""
    if not dsh:
        dsh = os.path.join(os.path.expanduser("~"), ".dsh")
    return os.path.join(dsh, ".pcbforge")


def path() -> str:
    return os.path.join(home(), "config.json")


def load() -> dict:
    data = dict(DEFAULTS)
    try:
        with open(path(), encoding="utf-8") as f:
            raw = json.load(f) or {}
        if isinstance(raw, dict):
            for k, v in raw.items():
                if k in DEFAULTS:
                    data[k] = v
    except (OSError, json.JSONDecodeError):
        pass
    env = (os.environ.get("PCB_FORGE_EDA_BACKEND") or "").strip().lower()
    if env in _BACKENDS:
        data["eda_backend"] = env
    if str(data.get("eda_backend")).lower() not in _BACKENDS:
        data["eda_backend"] = DEFAULTS["eda_backend"]
    data["auto_close"] = bool(data.get("auto_close", True))
    return data


def save(**changes) -> dict:
    data = load()
    for k, v in changes.items():
        if k not in DEFAULTS or v is None:
            continue
        if k == "eda_backend":
            v = str(v).strip().lower()
            if v not in _BACKENDS:
                raise ValueError(f"eda_backend 只支持 {_BACKENDS}")
        if k == "auto_close":
            v = bool(v)
        data[k] = v
    os.makedirs(home(), exist_ok=True)
    with open(path(), "w", encoding="utf-8") as f:
        json.dump({k: data[k] for k in DEFAULTS}, f, ensure_ascii=False, indent=2)
    return data


def backend() -> str:
    return load()["eda_backend"]


def auto_close() -> bool:
    return bool(load().get("auto_close", True))


def describe() -> dict:
    cfg = load()
    return {
        "ok": True,
        "path": path(),
        "config": cfg,
        "env_override": (os.environ.get("PCB_FORGE_EDA_BACKEND") or "").strip().lower() or None,
        "meaning": {
            "jlc": "首选嘉立创 EDA（原理图/PCB/45° 布线都在嘉立创里做）",
            "kicad": "不碰嘉立创：只产出 KiCad/Gerber/BOM，本地校验",
            "none": "禁用嘉立创联调（纯离线/CI）",
        },
        "auto_close": "写入动作结束后关闭自己打开的 EDA 标签页并回到原工程",
    }
