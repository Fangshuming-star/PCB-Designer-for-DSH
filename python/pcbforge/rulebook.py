"""内置手册检索：把 943 页《PCB Layout 设计规则手册》当「判据字典」用。

手册本体（44 章 markdown + 索引）不重复打包进本仓库，而是：
1. 优先用工程里 `project.json.rulebook_path` 指向的目录；
2. 其次找环境变量 ``PCB_FORGE_RULEBOOK``；
3. 再找工作区里已解压的资源包（`PCB-AI-资源包*/lceda-agent/rulebook`）；
4. 都没有就明确返回 unavailable（**不假装查过**）。

每条设计结论都可以用 `cite(chapter)` 回链到手册章号；检查器报告里的
「依据：第 X 章」就是靠这里的索引建立对应关系的。
"""
from __future__ import annotations

import os
import re
from typing import Any

from . import util

DEFAULT_CANDIDATES = [
    "rulebook",
    "../rulebook",
    "../PCB-AI-资源包-v2-完整高压缩/lceda-agent/rulebook",
    "../PCB-AI-资源包-v1-全量/lceda-agent/rulebook",
    "../../PCB-AI-资源包-v2-完整高压缩/lceda-agent/rulebook",
    "../../PCB-AI-资源包-v1-全量/lceda-agent/rulebook",
    "../../资料/03-PCB-Layout设计规则手册",
]


def _looks_like_rulebook(p: str) -> bool:
    """目录里得有 chapters/ 或 index.json 才算手册目录。"""
    if not os.path.isdir(p):
        return False
    if os.path.isdir(os.path.join(p, "chapters")):
        return True
    return os.path.exists(os.path.join(p, "index.json"))


def _discover_by_glob(start: str) -> str | None:
    """从当前目录向上找 3 层，匹配资源包里解压出来的 rulebook（名字可能带版本号）。"""
    import glob as _glob
    cur = os.path.abspath(start)
    for _ in range(4):
        patterns = [
            os.path.join(cur, "PCB-AI-资源包*", "lceda-agent", "rulebook"),
            os.path.join(cur, "*", "lceda-agent", "rulebook"),
            os.path.join(cur, "rulebook"),
        ]
        for pat in patterns:
            for hit in sorted(_glob.glob(pat)):
                if _looks_like_rulebook(hit):
                    return hit
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return None


class Rulebook:
    def __init__(self, root: str | None = None):
        self.root = root or self._discover()
        self.index = util.read_json(os.path.join(self.root, "index.json"), {}) if self.root else {}

    @staticmethod
    def _discover() -> str | None:
        env = os.environ.get("PCB_FORGE_RULEBOOK")
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cands = ([env] if env else []) + DEFAULT_CANDIDATES
        for c in cands:
            if not c:
                continue
            p = c if os.path.isabs(c) else os.path.normpath(os.path.join(here, c))
            if _looks_like_rulebook(p):
                return p
        return _discover_by_glob(here)

    # ---- 状态 -------------------------------------------------------------
    @property
    def available(self) -> bool:
        return bool(self.root and os.path.isdir(self.root))

    def chapters(self) -> list[str]:
        d = os.path.join(self.root or "", "chapters")
        if not os.path.isdir(d):
            return []
        return sorted(f for f in os.listdir(d) if f.endswith(".md"))

    def chapter_path(self, n: int | str) -> str | None:
        for fn in self.chapters():
            if re.match(rf"ch0*{int(n)}-", fn) or fn.startswith(f"ch{int(n):02d}"):
                return os.path.join(self.root, "chapters", fn)
        return None

    # ---- 查询 -------------------------------------------------------------
    def search(self, keyword: str, limit: int = 8) -> list[dict]:
        if not self.available:
            return []
        out = []
        kw = keyword.strip()
        for fn in self.chapters():
            path = os.path.join(self.root, "chapters", fn)
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    for lineno, line in enumerate(f, start=1):
                        if kw and kw in line:
                            out.append({"file": fn, "line": lineno, "text": line.strip()[:180]})
                            if len(out) >= limit:
                                return out
            except OSError:
                continue
        return out

    def chapter(self, n: int | str) -> dict:
        p = self.chapter_path(n)
        if not p or not os.path.exists(p):
            return {"ok": False, "error": f"第 {n} 章不存在（手册缺 19/34/39 章）"}
        text = util.read_text(p)
        return {"ok": True, "chapter": int(n), "file": os.path.basename(p),
                "chars": len(text), "text": text}

    def integrity(self) -> dict:
        if not self.available:
            return {"ok": False, "error": "手册不可用（未找到 rulebook 目录）"}
        files = self.chapters()
        if not files:
            return {"ok": False, "error": "chapters/ 为空"}
        total = 0
        hashes = {}
        for fn in files:
            p = os.path.join(self.root, "chapters", fn)
            hashes[fn] = util.sha256_file(p)
            total += os.path.getsize(p)
        missing = [n for n in range(1, 48) if n not in (19, 34, 39) and not self.chapter_path(n)]
        return {"ok": not missing, "chapters": len(files), "bytes": total,
                "missing": missing, "hash": util.sha256_text("".join(sorted(hashes.values())))}

    def cite(self, chapter: int | str, note: str = "") -> str:
        base = f"《PCB Layout 设计规则手册》第 {chapter} 章"
        return f"{base}：{note}" if note else base

    # ---- 签收 -------------------------------------------------------------
    def ack(self, project, chapters: list[int] | None = None) -> dict:
        chapters = chapters or [1, 2, 3, 6, 8, 15, 17, 40, 41, 42]
        integ = self.integrity()
        rec = {"at": util.now_iso(), "root": self.root, "chapters": chapters,
               "integrity": {"chapters": integ.get("chapters"), "hash": integ.get("hash")},
               "ok": bool(integ.get("ok"))}
        util.write_json(project.path("checks", "rulebook-ack.json"), rec)
        project.journal("rulebook_ack", rec)
        return rec

    @staticmethod
    def acked(project) -> bool:
        rec = project.read_json("checks/rulebook-ack.json", {}) or {}
        return bool(rec.get("ok")) and bool(rec.get("chapters"))


def get_rulebook(root: str | None = None) -> Rulebook:
    return Rulebook(root)
