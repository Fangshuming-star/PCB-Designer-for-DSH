"""工程目录、阶段门控（P0–P9）、journal、checkpoint、release/freeze。

纪律（与 fail-closed 一脉相承）
------------------------------
* **没有产出物 = blocked**，不是「差不多可以」；
* 每个 gate 记录输入文件 sha256，任一输入变化 → 该 gate 及之后全部 `stale`；
* 越门只能人工改 `project.json` 并在 `reports/` 留痕，CLI **不提供 --force**；
* `freeze` 生成 `release/SHA256-files.json`，之后任何改动都能被 `verify` 抓到。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
from dataclasses import dataclass, field
from typing import Any, Callable

from . import util
from .yamlish import loads as yaml_loads, load_path as yaml_load_path

PHASES = ["P0", "P1", "P2", "P3", "P4", "P5", "P6", "P7", "P8", "P9"]
PHASE_NAMES = {
    "P0": "需求与设计规则", "P1": "功能分块", "P2": "器件选型", "P3": "数据手册核查",
    "P4": "原理图", "P5": "封装核对", "P6": "布局", "P7": "布线", "P8": "检查与评审",
    "P9": "冻结出图",
}

# 每个阶段门控要看的文件（相对工程根目录）
GATE_INPUTS = {
    "P0": ["spec.yaml"],
    "P1": ["spec.yaml"],
    "P2": ["parts.csv"],
    "P3": ["datasheets/manifest.json"],
    "P4": ["design.json"],
    "P5": ["reports/footprint-audit.md"],
    "P6": ["board.json", "checks/place.json"],
    "P7": ["board.json", "checks/route.json"],
    "P8": ["checks/drc.json", "checks/dfm.json", "reviews/pcb.json",
           "reviews/manufacturing.json", "reviews/project.json"],
    "P9": ["release/SHA256-files.json"],
}


@dataclass
class GateCheck:
    id: str
    ok: bool
    msg: str = ""
    evidence: str = ""

    def as_dict(self) -> dict:
        return {"id": self.id, "ok": self.ok, "msg": self.msg, "evidence": self.evidence}


@dataclass
class GateResult:
    phase: str
    ok: bool
    status: str = "pass"            # pass | fail | blocked | stale
    checks: list[GateCheck] = field(default_factory=list)
    inputs_sha256: dict[str, str] = field(default_factory=dict)
    msg: str = ""

    def as_dict(self) -> dict:
        return {"phase": self.phase, "ok": self.ok, "status": self.status,
                "msg": self.msg, "checks": [c.as_dict() for c in self.checks],
                "inputs_sha256": self.inputs_sha256}


class Project:
    def __init__(self, root: str, name: str = ""):
        self.root = os.path.abspath(root)
        os.makedirs(self.root, exist_ok=True)
        self.meta_path = os.path.join(self.root, "project.json")
        self.meta: dict = util.read_json(self.meta_path, None) or {}
        if not self.meta:
            self.meta = {"schema": "pcbforge/project/1", "name": name or os.path.basename(self.root),
                         "phase": "P0", "created": util.now_iso(), "gates": {},
                         "rulebook_path": ""}
        self.name = self.meta.get("name", os.path.basename(self.root))

    # ---- 目录 -------------------------------------------------------------
    def ensure(self) -> "Project":
        for d in ("", "req", "datasheets", "checks", "reports", "reviews", "renders",
                  "release", "checkpoints", "export", "journal"):
            os.makedirs(os.path.join(self.root, d), exist_ok=True)
        return self

    def path(self, *parts: str) -> str:
        return os.path.join(self.root, *parts)

    def save(self) -> None:
        self.meta["updated"] = util.now_iso()
        util.write_json(self.meta_path, self.meta)

    # ---- 阶段 -------------------------------------------------------------
    @property
    def phase(self) -> str:
        return self.meta.get("phase", "P0")

    def set_phase(self, phase: str, note: str = "", manual: bool = False) -> None:
        if phase not in PHASES:
            raise ValueError(f"未知阶段 {phase}")
        old = self.phase
        self.meta["phase"] = phase
        self.meta.setdefault("phase_history", []).append(
            {"from": old, "to": phase, "at": util.now_iso(), "note": note, "manual": manual})
        self.save()
        self.journal("phase", {"from": old, "to": phase, "note": note, "manual": manual})

    # ---- journal ----------------------------------------------------------
    def journal(self, event: str, data: dict | None = None) -> None:
        path = self.path("journal", "journal.jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        rec = {"at": util.now_iso(), "event": event, "data": data or {}}
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def journal_read(self) -> list[dict]:
        path = self.path("journal", "journal.jsonl")
        if not os.path.exists(path):
            return []
        out = []
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        return out

    # ---- 输入哈希 ---------------------------------------------------------
    def input_hashes(self, phase: str) -> dict[str, str]:
        out = {}
        for rel in GATE_INPUTS.get(phase, []):
            p = self.path(rel)
            if os.path.exists(p):
                out[rel] = util.sha256_file(p)
        return out

    def is_stale(self, phase: str) -> bool:
        rec = (self.meta.get("gates") or {}).get(phase)
        if not rec:
            return True
        return rec.get("inputs_sha256") != self.input_hashes(phase)

    # ---- 门控 -------------------------------------------------------------
    def gate(self, phase: str) -> GateResult:
        phase = phase.upper()
        fn = _GATES.get(phase)
        if fn is None:
            return GateResult(phase, False, "fail", msg=f"没有 {phase} 的门控实现")
        res = fn(self)
        res.inputs_sha256 = self.input_hashes(phase)
        rec = {"status": res.status, "ok": res.ok, "at": util.now_iso(),
               "inputs_sha256": res.inputs_sha256,
               "checks": [c.as_dict() for c in res.checks], "msg": res.msg}
        self.meta.setdefault("gates", {})[phase] = rec
        self.save()
        util.write_json(self.path("checks", f"gate-{phase}.json"), rec)
        self.journal("gate", {"phase": phase, "status": res.status, "ok": res.ok})
        return res

    # ---- checkpoint -------------------------------------------------------
    def checkpoint(self, label: str = "") -> str:
        ts = util.stamp()
        dst = self.path("checkpoints", f"{ts}{('-'+util.slug(label)) if label else ''}")
        os.makedirs(dst, exist_ok=True)
        files = []
        for rel in ("project.json", "spec.yaml", "parts.csv", "design.json", "board.json",
                    "netlist.json", "datasheets/manifest.json"):
            src = self.path(rel)
            if os.path.exists(src):
                target = os.path.join(dst, rel)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                shutil.copy2(src, target)
                files.append(rel)
        util.write_json(os.path.join(dst, "checkpoint.json"),
                        {"at": util.now_iso(), "label": label, "files": files,
                         "phase": self.phase})
        self.journal("checkpoint", {"path": os.path.basename(dst), "files": files})
        return dst

    def checkpoints(self) -> list[str]:
        d = self.path("checkpoints")
        return sorted(os.listdir(d)) if os.path.isdir(d) else []

    def restore(self, ts: str) -> dict:
        d = self.path("checkpoints", ts)
        if not os.path.isdir(d):
            raise FileNotFoundError(f"没有检查点 {ts}")
        cp = util.read_json(os.path.join(d, "checkpoint.json"), {}) or {}
        restored = []
        for rel in cp.get("files", []):
            src = os.path.join(d, rel)
            if os.path.exists(src):
                dst = self.path(rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(src, dst)
                restored.append(rel)
        self.journal("restore", {"from": ts, "files": restored})
        return {"ok": True, "restored": restored, "checkpoint": ts}

    # ---- release / freeze -------------------------------------------------
    def freeze(self, out_dir: str | None = None, extra: list[str] | None = None) -> dict:
        out = out_dir or self.path("release")
        os.makedirs(out, exist_ok=True)
        # project.json / journal 是可变的工程元数据，不进发行清单（否则每次跑门控都会「变更」）
        # checks/gate-*.json 是门控运行记录，也会被反复重写；只冻结**交付物**，不冻结运行日志。
        include = ["spec.yaml", "parts.csv", "design.json", "board.json",
                   "netlist.json", "checks", "reports", "reviews", "renders", "export",
                   "datasheets/manifest.json"]
        manifest_files: dict[str, dict] = {}
        for rel in include:
            p = self.path(rel)
            if not os.path.exists(p):
                continue
            if os.path.isdir(p):
                for fn in util.iter_files(p, (".json", ".md", ".csv", ".svg", ".png", ".gbr",
                                              ".drl", ".kicad_pcb", ".txt")):
                    if os.path.basename(fn).startswith("gate-"):
                        continue          # 门控运行记录会反复重写，不入发行清单
                    r = util.relposix(fn, self.root)
                    manifest_files[r] = {"sha256": util.sha256_file(fn),
                                         "bytes": os.path.getsize(fn)}
            else:
                manifest_files[rel] = {"sha256": util.sha256_file(p),
                                       "bytes": os.path.getsize(p)}
        for rel in (extra or []):
            p = self.path(rel)
            if os.path.exists(p):
                manifest_files[rel] = {"sha256": util.sha256_file(p),
                                       "bytes": os.path.getsize(p)}
        manifest = {"schema": "pcbforge/release/1", "project": self.name,
                    "generated": util.now_iso(), "phase": self.phase,
                    "host": util.host_fingerprint(), "files": manifest_files,
                    "gates": {k: v.get("status") for k, v in (self.meta.get("gates") or {}).items()}}
        util.write_json(self.path("release", "SHA256-files.json"), manifest)
        manifest_files["release/SHA256-files.json"] = {
            "sha256": util.sha256_file(self.path("release", "SHA256-files.json")),
            "bytes": os.path.getsize(self.path("release", "SHA256-files.json"))}
        self.journal("freeze", {"files": len(manifest_files)})
        return manifest

    def verify_freeze(self) -> dict:
        mp = self.path("release", "SHA256-files.json")
        if not os.path.exists(mp):
            return {"ok": False, "error": "没有 release/SHA256-files.json"}
        manifest = util.read_json(mp, {}) or {}
        missing, changed = [], []
        for rel, meta in (manifest.get("files") or {}).items():
            p = self.path(rel)
            if not os.path.exists(p):
                missing.append(rel)
                continue
            if util.sha256_file(p) != meta.get("sha256"):
                changed.append(rel)
        return {"ok": not missing and not changed, "missing": missing, "changed": changed,
                "files": len(manifest.get("files") or {})}

    # ---- 便捷读取 ---------------------------------------------------------
    def read_spec(self) -> dict:
        p = self.path("spec.yaml")
        if not os.path.exists(p):
            return {}
        try:
            return yaml_load_path(p) or {}
        except Exception:  # noqa: BLE001
            return {}

    def read_parts(self):
        from .netlist import load_parts_csv
        p = self.path("parts.csv")
        return load_parts_csv(p) if os.path.exists(p) else {}

    def read_board(self, lib=None):
        from .model import Board
        p = self.path("board.json")
        if not os.path.exists(p):
            return None
        b = Board.load(p, lib=lib)
        return self._repair_outline(b)

    def _repair_outline(self, board):
        """板框退化（bbox 宽或高=0）时按 spec / 器件范围补一个矩形。

        真实事故：`sc2027-threadneedle` 的 board.json 被某次失败流程写成了 x 全 0 的
        outline，面板显示成 `0 × 80 mm`。`parse_outline` 已经能宽容解析，但退化数据
        本身无法用于渲染/布线；这里给出**确定性修复**并在 `problems` 留痕：
        优先 spec.mechanical.size_mm，其次器件 courtyard 并集外扩 1 mm。
        只在内存里修，是否落盘由下一次 save_board 决定。
        """
        try:
            w, h, src = board.outline_size()
        except Exception:  # noqa: BLE001
            w, h, src = 0.0, 0.0, "none"
        if w > 1e-6 and h > 1e-6 and src == "outline":
            return board
        spec = self.read_spec() or {}
        mech = spec.get("mechanical") or {}
        raw = mech.get("size_mm") or mech.get("size") or []
        try:
            if isinstance(raw, dict):
                raw = [raw.get("w") or raw.get("width"), raw.get("h") or raw.get("height")]
            sw, sh = float(raw[0]), float(raw[1])
        except (TypeError, ValueError, IndexError):
            sw, sh = 0.0, 0.0
        if sw > 1e-6 and sh > 1e-6:
            board.outline = [(0.0, 0.0), (sw, 0.0), (sw, sh), (0.0, sh)]
            board.problems.append(
                f"outline 缺失/退化，已按 spec.mechanical.size_mm={sw:g}×{sh:g} 修复")
            return board
        fb = board.footprint_bbox()
        if fb.w > 1e-6 and fb.h > 1e-6:
            board.outline = [(fb.x0 - 1, fb.y0 - 1), (fb.x1 + 1, fb.y0 - 1),
                             (fb.x1 + 1, fb.y1 + 1), (fb.x0 - 1, fb.y1 + 1)]
            board.problems.append("outline 缺失/退化，已按器件范围外扩 1 mm 修复")
        return board

    def save_board(self, board) -> None:
        board.save(self.path("board.json"))

    def read_json(self, rel: str, default=None):
        return util.read_json(self.path(rel), default)


# --------------------------------------------------------------------------- #
# 各阶段门控
# --------------------------------------------------------------------------- #
def _gate_p0(p: Project) -> GateResult:
    checks = []
    spec = p.read_spec()
    need = ["goal", "functions", "electrical", "interfaces", "mechanical",
            "environment", "cost", "acceptance"]
    missing = [k for k in need if not spec.get(k)]
    checks.append(GateCheck("spec_sections", not missing,
                            f"缺章节：{missing}" if missing else "8 节齐全", "spec.yaml"))
    tbd = sum(1 for v in json.dumps(spec, ensure_ascii=False).split('"') if v == "TBD")
    checks.append(GateCheck("tbd_limit", tbd <= 3, f"TBD {tbd} 处（上限 3）", "spec.yaml"))
    rules = spec.get("rules") or []
    src_ok = all(isinstance(r, dict) and r.get("source") for r in rules) if rules else False
    checks.append(GateCheck("rules_have_source", bool(rules) and src_ok,
                            f"{len(rules)} 条规则" + ("" if src_ok else "，有规则缺 source"),
                            "spec.yaml#rules"))
    ok = all(c.ok for c in checks)
    return GateResult("P0", ok, "pass" if ok else "fail", checks)


def _gate_p1(p: Project) -> GateResult:
    from .plan import check_blocks  # 延迟导入避免循环
    spec = p.read_spec()
    res = check_blocks(spec)
    checks = [GateCheck(c["id"], c["ok"], c["msg"], c.get("evidence", ""))
              for c in res["checks"]]
    ok = all(c.ok for c in checks)
    return GateResult("P1", ok, "pass" if ok else "fail", checks)


def _gate_p2(p: Project) -> GateResult:
    from .netlist import parts_contract
    parts = p.read_parts()
    checks = []
    checks.append(GateCheck("parts_present", bool(parts), f"{len(parts)} 行", "parts.csv"))
    probs = parts_contract(parts) if parts else []
    errs = [x for x in probs if x["level"] == "error"]
    checks.append(GateCheck("atomic_parts", not errs,
                            f"{len(errs)} 处缺四件套" if errs else "契约通过", "parts.csv"))
    util.write_json(p.path("checks", "parts.json"),
                    {"parts": len(parts), "problems": probs})
    ok = all(c.ok for c in checks)
    return GateResult("P2", ok, "pass" if ok else "fail", checks)


def _gate_p3(p: Project) -> GateResult:
    man = p.read_json("datasheets/manifest.json", {}) or {}
    entries = man.get("parts") or {}
    checks = []
    need = [r for r, c in p.read_parts().items() if (c.props.get("risk") or "").lower()
            in ("high", "medium", "中", "高")]
    covered = [r for r in need if r in entries and entries[r].get("status") in ("ok", "parsed")]
    checks.append(GateCheck("datasheets", len(covered) == len(need),
                            f"{len(covered)}/{len(need)} 中高风险器件有手册证据",
                            "datasheets/manifest.json"))
    ok = all(c.ok for c in checks)
    declared = [r for r in need if (entries.get(r) or {}).get("status") == "declared"]
    status = "pass" if ok else ("blocked" if declared or not entries else "fail")
    return GateResult("P3", ok, status, checks)


def _gate_p4(p: Project) -> GateResult:
    d = p.read_json("design.json", None)
    checks = [GateCheck("design_present", bool(d), "有 design.json" if d else "缺 design.json",
                        "design.json")]
    if d:
        nets = d.get("nets") or []
        comps = d.get("components") or []
        checks.append(GateCheck("has_components", len(comps) >= 1, f"{len(comps)} 器件", "design.json"))
        checks.append(GateCheck("has_nets", len(nets) >= 1, f"{len(nets)} 网络", "design.json"))
    ok = all(c.ok for c in checks)
    return GateResult("P4", ok, "pass" if ok else "blocked", checks)


def _gate_p5(p: Project) -> GateResult:
    rep = p.read_json("checks", None)
    audit = p.path("reports", "footprint-audit.md")
    ok = os.path.exists(audit)
    checks = [GateCheck("footprint_audit", ok,
                        "有封装核对报告" if ok else "缺 reports/footprint-audit.md",
                        "reports/footprint-audit.md")]
    return GateResult("P5", ok, "pass" if ok else "blocked", checks)


def _gate_p6(p: Project) -> GateResult:
    b = p.read_board()
    place = p.read_json("checks/place.json", None)
    checks = [GateCheck("board_present", b is not None, "board.json", "board.json")]
    if b is not None:
        checks.append(GateCheck("footprints", len(b.footprints) > 0,
                                f"{len(b.footprints)} 器件", "board.json"))
        checks.append(GateCheck("placed", len({(round(f.x, 2), round(f.y, 2))
                                              for f in b.footprints}) > 1
                                or len(b.footprints) == 1, "器件已分散布局", "board.json"))
    if place:
        # v1.4.1 之前 place.json 没有 outside/unplaced/connector_edges；旧报告不能冒充
        # “严格布局通过”，必须重跑 pcb_place 才能拿 P6。
        if "outside" not in place or "unplaced" not in place:
            checks.append(GateCheck("layout_report_v2", False,
                                    "checks/place.json 是旧格式（缺 outside/unplaced），请重跑 pcb_place",
                                    "checks/place.json"))
        checks.append(GateCheck("place_ok", place.get("ok") is not False,
                                "布局报告 ok" if place.get("ok") is not False else
                                f"布局失败：{place.get('error')}", "checks/place.json"))
        checks.append(GateCheck("no_overlap", place.get("overlaps", 1) == 0,
                                f"重叠 {place.get('overlaps')}", "checks/place.json"))
        outside = place.get("outside")
        if outside is not None:
            checks.append(GateCheck("all_inside", not outside,
                                    "全部器件在板框内" if not outside else
                                    f"{len(outside)} 个在板外：{', '.join(str(x.get('ref')) for x in outside[:8])}",
                                    "checks/place.json"))
        unplaced = place.get("unplaced")
        if unplaced is not None:
            checks.append(GateCheck("unplaced", not unplaced,
                                    "无未放置器件" if not unplaced else
                                    f"未放置：{', '.join(map(str, unplaced[:8]))}",
                                    "checks/place.json"))
        edges = place.get("connector_edges")
        if edges is not None:
            bad = [r for r, rec in edges.items() if not rec.get("ok", True)]
            checks.append(GateCheck("connector_edge", not bad,
                                    "连接器全部贴边" if not bad else
                                    f"未贴边：{', '.join(bad[:8])}", "checks/place.json"))
        missing = place.get("inductor_missing_keepout")
        if missing is not None:
            checks.append(GateCheck("inductor_keepout", not missing,
                                    "电感 keepout 已覆盖" if not missing else
                                    f"缺 keepout：{', '.join(str(x.get('ref')) for x in missing[:8])}",
                                    "checks/place.json"))
        conflicts = place.get("keepout_conflicts") or []
        if conflicts:
            # 器件压 keepout 不直接判 fail（J2 模块座可以邻接），但报告必须显式可见。
            checks.append(GateCheck("keepout_conflicts", True,
                                    f"提示：{len(conflicts)} 个器件与 keepout 相交（布线仍禁入）",
                                    "checks/place.json"))
        barriers = place.get("barriers") or []
        if barriers:
            checks.append(GateCheck("barriers", False,
                                    f"大器件把板切成两半：{', '.join(str(x.get('ref')) for x in barriers[:6])}",
                                    "checks/place.json"))
        routing = place.get("routing") or {}
        if routing.get("total") is not None:
            checks.append(GateCheck("routing_crossings", True,
                                    f"提示：网络包络内无关器件 {routing.get('total')} 颗（越少越好）",
                                    "checks/place.json"))
        design = place.get("design") or {}
        bad_design = [c for c in (design.get("checks") or [])
                      if not c.get("ok") and c.get("severity") == "error"]
        if design:
            checks.append(GateCheck("engineering_rules", not bad_design,
                                    "工程规范通过" if not bad_design else
                                    "；".join(str(c.get("msg")) for c in bad_design[:4]),
                                    "checks/place.json"))
    else:
        checks.append(GateCheck("place_report", False, "缺 checks/place.json", ""))
    ok = all(c.ok for c in checks)
    return GateResult("P6", ok, "pass" if ok else "fail", checks)


def _gate_p7(p: Project) -> GateResult:
    b = p.read_board()
    route = p.read_json("checks/route.json", None)
    checks = [GateCheck("route_report", bool(route), "checks/route.json", "checks/route.json")]
    if route:
        checks.append(GateCheck("all_routed", bool(route.get("ok")),
                                f"未布通：{route.get('nets_failed')}", "checks/route.json"))
    if b is not None:
        checks.append(GateCheck("has_tracks", len(b.tracks) > 0, f"{len(b.tracks)} 段走线",
                                "board.json"))
    ok = all(c.ok for c in checks)
    return GateResult("P7", ok, "pass" if ok else "fail", checks)


def _gate_p8(p: Project) -> GateResult:
    from .review import REQUIRED
    checks = []
    drc = p.read_json("checks/drc.json", None)
    checks.append(GateCheck("drc_present", bool(drc), "checks/drc.json", "checks/drc.json"))
    if drc:
        checks.append(GateCheck("drc_clean", (drc.get("counts") or {}).get("error", 1) == 0,
                                drc.get("summary", ""), "checks/drc.json"))
    design = p.read_json("checks/design.json", None)
    checks.append(GateCheck("design_present", bool(design), "checks/design.json", "checks/design.json"))
    if design:
        bad = [c for c in (design.get("checks") or [])
               if not c.get("ok") and c.get("severity") == "error"]
        checks.append(GateCheck("engineering_rules", not bad,
                                "工程规范通过" if not bad else
                                "；".join(str(c.get("msg")) for c in bad[:4]),
                                "checks/design.json"))
    for role in ("pcb", "manufacturing", "project"):
        rv = p.read_json(f"reviews/{role}.json", None)
        ok = bool(rv) and rv.get("verdict") == "pass"
        checks.append(GateCheck(f"review_{role}", ok,
                                (rv or {}).get("verdict", "缺评审"),
                                f"reviews/{role}.json"))
    ok = all(c.ok for c in checks)
    return GateResult("P8", ok, "pass" if ok else "fail", checks)


def _gate_p9(p: Project) -> GateResult:
    ver = p.verify_freeze()
    checks = [GateCheck("release_manifest", os.path.exists(p.path("release", "SHA256-files.json")),
                        "release/SHA256-files.json", "release/SHA256-files.json"),
              GateCheck("release_intact", ver.get("ok", False),
                        f"缺失 {len(ver.get('missing', []))} / 变更 {len(ver.get('changed', []))}",
                        "release/SHA256-files.json")]
    ok = all(c.ok for c in checks)
    return GateResult("P9", ok, "pass" if ok else "blocked", checks)


_GATES: dict[str, Callable[[Project], GateResult]] = {
    "P0": _gate_p0, "P1": _gate_p1, "P2": _gate_p2, "P3": _gate_p3, "P4": _gate_p4,
    "P5": _gate_p5, "P6": _gate_p6, "P7": _gate_p7, "P8": _gate_p8, "P9": _gate_p9,
}


def create_project(root: str, name: str = "", spec: dict | None = None) -> Project:
    p = Project(root, name=name)
    p.ensure()
    if spec:
        from .yamlish import dumps as yaml_dumps
        util.write_text(p.path("spec.yaml"), yaml_dumps(spec) + "\n")
    p.save()
    p.journal("init", {"name": p.name})
    return p
