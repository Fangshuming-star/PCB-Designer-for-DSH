"""工程活动热力图数据（GitHub 贡献图风格）。

做什么
------
把 `journal/journal.jsonl`、`.pcbforge/actions.jsonl`、`checks/*.json` 三处**只读**线索
汇总成「按天计数」的活动序列，供插件面板画 GitHub 贡献图（周列 × 星期行 的方格矩阵）。

为什么单独一个模块
------------------
1. 面板首屏是一次性聚合接口（`pcbforge panel`），热力图数据必须**秒出**，
   不能在里面做重活；这里只扫三类小文件，且全部做容错（坏行跳过、文件缺失当空）。
2. 「活动」的口径要能解释：每条日志 1 次、每个检查产物兜底 1 次，
   同一份证据不会被算两遍（日志存在时不再用 mtime 兜底）。口径集中在
   `_kind_of()` / `collect()` 里，改口径只改一处。
3. 只读：本模块**不写任何既有文件**，也不联网。唯一的落盘是 `cmd_activity()`
   里可选的 `checks/activity.json`（给人排查用）。

口径
----
* `journal/journal.jsonl`：每条 `{"at": iso, "event": str, "data": {}}` 计 1 次；
* `.pcbforge/actions.jsonl`：Host 面板/工具调用，只统计 `phase == "start"`（避免 start/end 双计）；
* `checks/*.json` 的 mtime：**某天既没有日志、又有该文件时**补 1 次（兜底，防止日志被清）。
"""
from __future__ import annotations

import datetime as _dt
import glob
import json
import os
from typing import Any, Iterable

from .project import Project
from . import util

# 事件名 → 热力图分类（面板 tooltip 的构成就是这几个 key）。
# 用前缀匹配，未知事件落到 `other`，保证新增事件不会让统计断掉。
_KIND_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("gate", ("gate", "phase", "init")),
    ("drc", ("drc", "dfm", "audit", "verify")),
    ("place", ("place", "board", "netlist", "modules", "floorplan", "intra")),
    ("route", ("route", "unroute", "pour", "policy")),
    ("review", ("review", "team", "critic")),
    ("export", ("export", "freeze", "release", "render")),
    ("checkpoint", ("checkpoint", "restore")),
)

KINDS = ("gate", "drc", "place", "route", "review", "export", "checkpoint", "other")

# GitHub 风格的固定色阶刻度：count >= 阈值就升一级（0..4）。
# 固定刻度而不是按数据分位数，是为了让不同工程/不同周的热力图**可比**。
LEVEL_SCALE = (0, 1, 3, 6, 10)

# 面板一次显示的周数（26 周 ≈ 半年，和 GitHub 首屏一致）。
DEFAULT_WEEKS = 26


def _kind_of(event: str) -> str:
    """把事件名映射成热力图分类（前缀匹配，未知归 other）。"""
    name = str(event or "").strip().lower()
    for kind, prefixes in _KIND_RULES:
        for p in prefixes:
            if name == p or name.startswith(p + "-") or name.startswith(p + "_") or name.startswith(p):
                return kind
    return "other"


def _local_date(value: Any) -> str:
    """把 ISO 时间串转成本机时区的 `YYYY-MM-DD`；解析失败返回空串。"""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        dt = _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        # 兼容纯日期串（journal 被手工编辑过时可能出现）
        try:
            return _dt.date.fromisoformat(text[:10]).isoformat()
        except ValueError:
            return ""
    if dt.tzinfo is None:
        return dt.date().isoformat()
    return dt.astimezone().date().isoformat()


def _local_ts(value: Any) -> float:
    """ISO 时间串 → 本机时间戳；失败返回 0。"""
    text = str(value or "").strip()
    if not text:
        return 0.0
    try:
        dt = _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt.timezone.utc)
    return dt.timestamp()


def level_for(count: int, scale: Iterable[int] = LEVEL_SCALE) -> int:
    """次数 → 色阶 0..4。纯函数，面板与测试都直接用。"""
    n = max(0, int(count or 0))
    lv = 0
    for i, threshold in enumerate(scale):
        if n >= int(threshold) and i > 0:
            lv = i
    return min(4, lv)


def _journal_events(proj: Project) -> list[dict]:
    """读 journal.jsonl；坏行跳过，不抛异常。"""
    out: list[dict] = []
    for rec in proj.journal_read():
        at = rec.get("at") or rec.get("ts")
        day = _local_date(at)
        if not day:
            continue
        event = str(rec.get("event") or "unknown")
        data = rec.get("data") or {}
        out.append({"day": day, "ts": _local_ts(at), "kind": _kind_of(event),
                    "event": event, "data": data if isinstance(data, dict) else {}})
    return out


def _action_events(proj: Project) -> tuple[list[dict], set[str]]:
    """读 .pcbforge/actions.jsonl（Host 侧写入）；只统计 phase=start。

    返回 (事件列表, 已覆盖的日期集合)。已覆盖的日期不再用 checks mtime 兜底，
    避免同一天「一次工具调用 + 一个检查产物」被算成两次。
    """
    path = proj.path(".pcbforge", "actions.jsonl")
    out: list[dict] = []
    if not os.path.exists(path):
        return out, set()
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()[-4000:]
    except OSError:
        return out, set()
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if str(rec.get("phase") or "") not in ("", "start"):
            continue
        day = _local_date(rec.get("ts"))
        if not day:
            continue
        tool = str(rec.get("tool") or "action")
        # 工具名就是最好的分类线索：pcb_route → route，pcb_drc → drc
        out.append({"day": day, "ts": _local_ts(rec.get("ts")),
                    "kind": _kind_of(tool.replace("pcb_", "")), "event": tool,
                    "data": {"ok": rec.get("ok"), "ms": rec.get("ms")}})
    return out, {e["day"] for e in out}


def _checks_events(proj: Project, covered: set[str]) -> list[dict]:
    """兜底：日志没覆盖到的那天，按 checks/*.json 的 mtime 补 1 次/文件。"""
    out: list[dict] = []
    for path in sorted(glob.glob(proj.path("checks", "*.json"))):
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        day = _dt.datetime.fromtimestamp(mtime).date().isoformat()
        if day in covered:
            continue
        stem = os.path.splitext(os.path.basename(path))[0]
        out.append({"day": day, "ts": mtime, "kind": _kind_of(stem),
                    "event": f"checks/{stem}.json", "data": {"source": "mtime"}})
    return out


def _empty_day(day: str) -> dict:
    return {"date": day, "count": 0, "level": 0,
            "kinds": {k: 0 for k in KINDS}}


def _window(weeks: int, today: _dt.date) -> tuple[_dt.date, _dt.date]:
    """返回热力图的时间窗 [start, end]，start 对齐到周一（GitHub 就是周一起列）。"""
    end = today
    # 最后一列是本周：从本周周一往回数 (weeks-1) 周
    monday = end - _dt.timedelta(days=end.weekday())
    start = monday - _dt.timedelta(days=(max(1, int(weeks)) - 1) * 7)
    return start, end


def collect(project: Project, weeks: int = DEFAULT_WEEKS,
            today: _dt.date | None = None) -> dict:
    """汇总工程活动，返回契约 §3.7 的 `activity` 结构（不写文件）。

    `today` 只为测试可注入；正常调用用本机日期。
    """
    p = project
    today = today or _dt.date.today()
    weeks = max(1, min(60, int(weeks or DEFAULT_WEEKS)))
    start, end = _window(weeks, today)

    journal_events = _journal_events(p)
    act_events, covered = _action_events(p)
    # 日志（journal 或 actions）已经覆盖的日期，不再用 checks mtime 兜底，
    # 否则「跑一次 drc + 写一个 checks/drc.json」会被算成两次活动。
    covered |= {e["day"] for e in journal_events}
    events = journal_events + act_events + _checks_events(p, covered)
    events = [e for e in events if start.isoformat() <= e["day"] <= end.isoformat()]

    # 按天聚合
    days: dict[str, dict] = {}
    for offset in range((end - start).days + 1):
        d = (start + _dt.timedelta(days=offset)).isoformat()
        days[d] = _empty_day(d)
    for e in events:
        slot = days.get(e["day"])
        if slot is None:
            continue
        slot["count"] += 1
        kind = e["kind"] if e["kind"] in KINDS else "other"
        slot["kinds"][kind] = slot["kinds"].get(kind, 0) + 1

    max_count = max([d["count"] for d in days.values()] or [0])
    for d in days.values():
        d["level"] = level_for(d["count"])

    # 连续天数：从今天（或昨天，允许今天还没干活）往回数
    ordered = [days[(start + _dt.timedelta(days=i)).isoformat()]
               for i in range((end - start).days + 1)]
    longest = current = 0
    run = 0
    for d in ordered:
        if d["count"] > 0:
            run += 1
            longest = max(longest, run)
        else:
            run = 0
    tail = ordered[::-1]
    for i, d in enumerate(tail):
        if d["count"] > 0:
            current += 1
        elif i == 0:
            continue          # 今天还没活动，不算断签
        else:
            break

    total = sum(d["count"] for d in ordered)
    active_days = sum(1 for d in ordered if d["count"] > 0)

    # 最近事件（面板点击某天后的列表 + 默认最近 40 条）
    recent = []
    for e in sorted([x for x in events if x.get("ts")], key=lambda x: x["ts"], reverse=True)[:40]:
        recent.append({
            "ts": int(e["ts"]),
            "date": e["day"],
            "kind": e["kind"],
            "event": e["event"],
            "label": _label_of(e),
        })

    return {
        "version": "0.1",
        "generated": int(_dt.datetime.now().timestamp()),
        "tz": str(_dt.datetime.now().astimezone().tzinfo),
        "range": {"start": start.isoformat(), "end": end.isoformat(),
                  "days": len(ordered), "weeks": weeks},
        "max_count": max_count,
        "total": total,
        "active_days": active_days,
        "level_scale": list(LEVEL_SCALE),
        "days": ordered,
        "streak": {"current": current, "longest": longest},
        "recent": recent,
    }


_LABELS = {
    "gate": "门控检查", "phase": "阶段推进", "init": "建工程",
    "drc": "DRC/DFM 检查", "dfm": "DFM 检查", "audit": "工程审计",
    "place": "自动布局", "route": "自动布线", "unroute": "清空铜",
    "pour": "铺铜/缝合孔", "review": "评审", "team_plan": "多智能体规划",
    "team_merge": "评审合并", "export": "导出制造文件", "freeze": "冻结发行",
    "render": "渲染预览", "checkpoint": "存检查点", "restore": "回滚检查点",
}


def _label_of(event: dict) -> str:
    """给事件一句人话（面板「最近事件」直接显示）。"""
    name = str(event.get("event") or "")
    if name in _LABELS:
        return _LABELS[name]
    kind = event.get("kind") or "other"
    if kind in _LABELS:
        return _LABELS[kind]
    return name or "操作"
