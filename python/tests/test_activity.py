"""`pcbforge.activity` 单测：热力图口径 / 色阶 / 缺签 / 容错。

这些断言是面板热力图的**契约**：哪天算几次、色阶怎么分、缺字段怎么降级，
都锁在测试里，避免以后改统计口径把面板画歪。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import unittest

try:  # 既能被 `-m unittest tests.x` 当包导入，也能被 discover 当顶层模块导入
    from . import _tmp
except ImportError:  # pragma: no cover - discover -s tests 时没有父包
    import _tmp

from pcbforge import activity, project


def _write_jsonl(path: str, rows: list[dict]) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _iso(days_ago: int, hour: int = 12) -> str:
    """本机时区的 ISO 时间串（`days_ago` 天前的 hour 点）。"""
    d = dt.datetime.now().astimezone() - dt.timedelta(days=days_ago)
    return d.replace(hour=hour, minute=0, second=0, microsecond=0).isoformat()


class TestPureFunctions(unittest.TestCase):
    def test_level_for_fixed_scale(self):
        """固定刻度 [0,1,3,6,10]：0→0、1→1、2→1、3→2、6→3、10→4，封顶 4。"""
        cases = {0: 0, 1: 1, 2: 1, 3: 2, 5: 2, 6: 3, 9: 3, 10: 4, 999: 4, -3: 0}
        for count, want in cases.items():
            self.assertEqual(activity.level_for(count), want, f"count={count}")

    def test_kind_mapping(self):
        """事件名 → 分类；带 `_`/`-` 后缀也要认，未知落 other。"""
        cases = {
            "gate": "gate", "phase": "gate", "init": "gate",
            "drc": "drc", "drc_repair": "drc", "dfm": "drc",
            "place": "place", "place-cleared-routing": "place", "modules": "place",
            "route": "route", "unroute": "route", "pour": "route",
            "review": "review", "team_plan": "review",
            "export": "export", "freeze": "export", "render": "export",
            "checkpoint": "checkpoint", "restore": "checkpoint",
            "something_new": "other", "": "other",
        }
        for event, want in cases.items():
            self.assertEqual(activity._kind_of(event), want, f"event={event}")

    def test_window_is_monday_aligned(self):
        """窗口起点必须是周一（GitHub 就是周一起列），终点是今天。"""
        today = dt.date(2026, 12, 7)      # 2026-12-07 是周一
        start, end = activity._window(26, today)
        self.assertEqual(start.weekday(), 0)
        self.assertEqual(end, today)
        self.assertEqual((end - start).days, 25 * 7)   # 26 周：首列到本周


class TestCollect(unittest.TestCase):
    def setUp(self):
        self.root = _tmp.mkdtemp(prefix="act-")
        self.p = project.Project(self.root, name="t")
        self.p.ensure()

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_journal_aggregation(self):
        """同一天 3 条日志 → count=3、level 按固定刻度、kinds 分类计数。"""
        _write_jsonl(self.p.path("journal", "journal.jsonl"), [
            {"at": _iso(0), "event": "gate", "data": {}},
            {"at": _iso(0), "event": "drc", "data": {}},
            {"at": _iso(0), "event": "route", "data": {}},
        ])
        data = activity.collect(self.p, weeks=4, today=dt.date.today())
        today = dt.date.today().isoformat()
        slot = [d for d in data["days"] if d["date"] == today][0]
        self.assertEqual(slot["count"], 3)
        self.assertEqual(slot["level"], 2)          # 3 >= 3
        self.assertEqual(slot["kinds"]["gate"], 1)
        self.assertEqual(slot["kinds"]["drc"], 1)
        self.assertEqual(slot["kinds"]["route"], 1)
        self.assertEqual(data["total"], 3)
        self.assertEqual(data["active_days"], 1)

    def test_actions_log_only_counts_start(self):
        """actions.jsonl 的 start/end 成对出现，只算 1 次（否则每次工具调用算两次）。"""
        _write_jsonl(self.p.path(".pcbforge", "actions.jsonl"), [
            {"ts": _iso(1), "tool": "pcb_route", "phase": "start"},
            {"ts": _iso(1), "tool": "pcb_route", "phase": "end", "ok": True},
        ])
        data = activity.collect(self.p, weeks=4)
        self.assertEqual(data["total"], 1)

    def test_checks_mtime_not_double_counted(self):
        """当天已有日志时，不再按 checks/*.json 的 mtime 二次记账。"""
        _write_jsonl(self.p.path("journal", "journal.jsonl"),
                     [{"at": _iso(0), "event": "gate", "data": {}}])
        os.makedirs(self.p.path("checks"), exist_ok=True)
        with open(self.p.path("checks", "drc.json"), "w", encoding="utf-8") as f:
            f.write("{}")
        data = activity.collect(self.p, weeks=4)
        self.assertEqual(data["total"], 1, "同一天被重复计数了")

    def test_empty_project_degrades(self):
        """全新工程：不抛异常，返回 0 总量与空 recent。"""
        data = activity.collect(self.p, weeks=4)
        self.assertEqual(data["total"], 0)
        self.assertEqual(data["max_count"], 0)
        self.assertEqual(data["recent"], [])
        self.assertEqual(len(data["days"]), len(data["days"]))  # 结构存在
        self.assertTrue(all(d["level"] == 0 for d in data["days"]))

    def test_bad_lines_are_skipped(self):
        """坏 JSON 行不能把整份统计带崩。"""
        os.makedirs(self.p.path("journal"), exist_ok=True)
        with open(self.p.path("journal", "journal.jsonl"), "w", encoding="utf-8") as f:
            f.write('{"at": "not-a-date", "event": "gate"}\n')
            f.write("这不是 JSON\n")
            f.write(json.dumps({"at": _iso(0), "event": "drc"}) + "\n")
        data = activity.collect(self.p, weeks=4)
        self.assertEqual(data["total"], 1)

    def test_streak(self):
        """连续三天干活 → current=3、longest=3；中间断一天就从头数。"""
        _write_jsonl(self.p.path("journal", "journal.jsonl"),
                     [{"at": _iso(i), "event": "gate", "data": {}} for i in range(3)])
        data = activity.collect(self.p, weeks=4)
        self.assertEqual(data["streak"]["current"], 3)
        self.assertEqual(data["streak"]["longest"], 3)
        # 再补一条 5 天前的（中间断 1 天），longest 仍是 3
        _write_jsonl(self.p.path("journal", "journal.jsonl"),
                     [{"at": _iso(i), "event": "gate", "data": {}} for i in (0, 1, 2, 5)])
        data = activity.collect(self.p, weeks=4)
        self.assertEqual(data["streak"]["longest"], 3)

    def test_days_are_inside_window_and_sorted(self):
        """窗口外的旧日志不计；days 按日期升序（面板直接按序铺格子）。"""
        _write_jsonl(self.p.path("journal", "journal.jsonl"),
                     [{"at": _iso(300), "event": "gate", "data": {}},
                      {"at": _iso(0), "event": "gate", "data": {}}])
        data = activity.collect(self.p, weeks=4)
        self.assertEqual(data["total"], 1)
        dates = [d["date"] for d in data["days"]]
        self.assertEqual(dates, sorted(dates))
        self.assertEqual(data["range"]["days"], len(dates))
        self.assertEqual(dates[0], data["range"]["start"])
        self.assertEqual(dates[-1], data["range"]["end"])

    def test_recent_labels(self):
        """recent 要有 label（面板要直接显示人话，不能给 event 原始名）。"""
        _write_jsonl(self.p.path("journal", "journal.jsonl"), [
            {"at": _iso(0), "event": "gate", "data": {}},
            {"at": _iso(1), "event": "unknown_thing", "data": {}},
        ])
        data = activity.collect(self.p, weeks=4)
        self.assertTrue(data["recent"])
        for item in data["recent"]:
            self.assertTrue(item["label"])
            self.assertIn("kind", item)
            self.assertIsInstance(item["ts"], int)

    def test_level_scale_exposed(self):
        """level_scale 必须原样暴露给前端（前端按固定刻度分档，可比性靠它）。"""
        data = activity.collect(self.p, weeks=2)
        self.assertEqual(data["level_scale"], list(activity.LEVEL_SCALE))


class TestPanelHelper(unittest.TestCase):
    def test_panel_activity_never_raises(self):
        """`_panel_activity` 遇到坏工程只能降级成空态，绝不让面板 500。"""
        from pcbforge.cli import _panel_activity

        root = _tmp.mkdtemp(prefix="act-bad-")
        try:
            p = project.Project(root, name="t")
            os.makedirs(p.path("journal"), exist_ok=True)
            with open(p.path("journal", "journal.jsonl"), "w", encoding="utf-8") as f:
                f.write("坏行\n")
            data = _panel_activity(p)
            self.assertIn("days", data)
            self.assertIn("total", data)
        finally:
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
