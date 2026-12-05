"""通用工具：文件、哈希、时间、JSON、路径、进程内日志。"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | os.PathLike) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def read_json(path: str | os.PathLike, default: Any = None) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return default


def write_json(path: str | os.PathLike, data: Any) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def write_text(path: str | os.PathLike, text: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)


def read_text(path: str | os.PathLike) -> str:
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


def ensure_dir(path: str | os.PathLike) -> str:
    os.makedirs(path, exist_ok=True)
    return str(path)


def atomic_replace_dir(src: str, dst: str) -> None:
    if os.path.isdir(dst):
        shutil.rmtree(dst)
    shutil.copytree(src, dst)


def copy_tree_into(src: str, dst: str, skip: Iterable[str] = ()) -> list[str]:
    """把 src 全量复制到 dst（保留相对路径），返回复制出的相对路径列表。"""
    out: list[str] = []
    skip = set(skip)
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if d not in skip and not d.startswith(".git")]
        rel = os.path.relpath(root, src)
        target = dst if rel == "." else os.path.join(dst, rel)
        os.makedirs(target, exist_ok=True)
        for fn in files:
            if fn in skip:
                continue
            shutil.copy2(os.path.join(root, fn), os.path.join(target, fn))
            out.append(os.path.normpath(os.path.join(rel, fn)) if rel != "." else fn)
    return sorted(out)


def iter_files(root: str, patterns: tuple[str, ...] = (".md", ".json", ".yaml", ".yml", ".txt")) -> list[str]:
    out = []
    for dirpath, _dirs, files in os.walk(root):
        for fn in files:
            if fn.lower().endswith(patterns):
                out.append(os.path.join(dirpath, fn))
    return sorted(out)


def new_id(prefix: str = "e") -> str:
    return f"{prefix}{uuid.uuid4().hex[:10]}"


def slug(text: str, maxlen: int = 40) -> str:
    s = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", text.strip()).strip("-")
    return (s or "x")[:maxlen]


def relposix(path: str, root: str) -> str:
    try:
        return os.path.relpath(path, root).replace("\\", "/")
    except ValueError:
        return path.replace("\\", "/")


def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024.0:
            return f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} TB"


def host_fingerprint() -> dict:
    return {"python": platform.python_version(), "platform": platform.platform(),
            "machine": platform.machine(), "node": os.environ.get("NODE_VERSION", "")}


def timing(label: str):
    class _T:
        def __enter__(self):
            self.t0 = time.perf_counter()
            return self

        def __exit__(self, *exc):
            self.dt = time.perf_counter() - self.t0
            return False
    return _T()


def dedupe(items: Iterable[Any]) -> list:
    seen = set()
    out = []
    for it in items:
        k = it if not isinstance(it, (dict, list)) else json.dumps(it, sort_keys=True, ensure_ascii=False)
        if k not in seen:
            seen.add(k)
            out.append(it)
    return out


def to_posix(p: str) -> str:
    return str(p).replace("\\", "/")
