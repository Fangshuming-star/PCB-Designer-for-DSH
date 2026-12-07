"""`pcbforge.ir` 单测：设计 IR 的构造 / 校验 / 差异 / 回写。

原则（与全仓一致）
------------------
* 不联网、不依赖真实 EDA；
* 用临时目录造最小工程，断言落盘内容而不是只看返回码；
* 边界要覆盖：空工程、缺板框、模块成员不存在、同一个器件进两个模块。
"""
from __future__ import annotations

import json
import os
import shutil
import unittest

try:  # 既能被 `-m unittest tests.x` 当包导入，也能被 discover 当顶层模块导入
    from . import _tmp
except ImportError:  # pragma: no cover - discover -s tests 时没有父包
    import _tmp

from pcbforge import ir, model, project


def _write(path: str, data) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)


def _board() -> model.Board:
    """最小可测板：1 个连接器 + 1 个 MCU + 2 个电容，两个网络。"""
    b = model.Board(name="t")
    b.outline = [(0.0, 0.0), (40.0, 0.0), (40.0, 30.0), (0.0, 30.0)]
    b.nets = {"3V3": 3, "GND": 4}
    b.footprints = [
        model.Footprint(ref="J1", fp="HDR-2", x=1.0, y=1.0, pads={"1": "3V3", "2": "GND"}),
        model.Footprint(ref="U1", fp="SOT-23-5", x=10.0, y=10.0,
                        pads={"1": "3V3", "2": "GND"}, mpn="MCU-1", value="MCU"),
        model.Footprint(ref="C1", fp="C0603", x=12.0, y=10.0, pads={"1": "3V3", "2": "GND"}),
        model.Footprint(ref="C2", fp="C0603", x=13.0, y=10.0, pads={"1": "3V3", "2": "GND"}),
    ]
    return b


class TestBuilding(unittest.TestCase):
    def setUp(self):
        self.root = _tmp.mkdtemp(prefix="ir-")
        self.p = project.Project(self.root, name="t")
        self.p.ensure()

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _write_board(self):
        self.p.save_board(_board())

    def test_build_from_board(self):
        """板 → IR：器件/网络/板框/层数都对得上，且标记了来源。"""
        self._write_board()
        doc = ir.build(self.p)
        self.assertEqual(doc["version"], ir.IR_VERSION)
        self.assertEqual(doc["schema"], ir.IR_SCHEMA)
        self.assertEqual(len(doc["components"]), 4)
        self.assertEqual(len(doc["board"]["outline"]), 4)
        self.assertEqual(doc["board"]["layers"], 2)
        names = {n["name"] for n in doc["nets"]}
        self.assertEqual(names, {"3V3", "GND"})
        # 电源网络要被打上 power 类
        self.assertEqual({n["class"] for n in doc["nets"]}, {"power"})
        refs = {c["ref"] for c in doc["components"]}
        self.assertIn("U1", refs)
        self.assertTrue(doc["provenance"])

    def test_fallback_modules_are_marked(self):
        """没跑分区时，IR 用位号前缀粗分，并且**明说**这是兜底（不能让人当真）。"""
        self._write_board()
        doc = ir.build(self.p)
        self.assertTrue(doc["modules"])
        for m in doc["modules"]:
            self.assertTrue(m["reasons"])
            self.assertEqual(m["reasons"][0]["kind"], "prefix_fallback")
        # J1 → io，U1 → digital，C1/C2 → misc（_prefix_role 的既定口径）
        by_role = {m["role"]: m["members"] for m in doc["modules"]}
        self.assertIn("J1", by_role.get("io", []))

    def test_modules_json_used_when_present(self):
        """有 modules.json 时以它为准（角色/端口/置信度都保留）。"""
        self._write_board()
        _write(self.p.path("modules.json"), {"version": "0.1", "blocks": [
            {"id": "pwr", "name": "电源", "role": "power", "members": ["J1", "C1"],
             "ports": ["3V3"], "confidence": 0.8,
             "reasons": [{"kind": "shared_net", "detail": "J1,C1 共享 3V3"}]},
            {"id": "mcu", "name": "主控", "role": "digital", "members": ["U1", "C2"],
             "reasons": [{"kind": "prefix", "detail": "C2 为 U1 去耦"}]},
        ]})
        doc = ir.build(self.p)
        self.assertEqual([m["id"] for m in doc["modules"]], ["pwr", "mcu"])
        self.assertEqual(doc["modules"][0]["role"], "power")
        self.assertEqual(doc["components"][0]["module"] in ("pwr", "mcu"), True)

    def test_export_writes_files_and_apply_writes_board_meta(self):
        """export 落盘 design-ir.json / checks / reports；--apply 写 board.meta.ir。"""
        self._write_board()
        args = _args(self.root, sub="export", apply=True)
        code = ir.cmd_ir(args)
        self.assertEqual(code, 0)
        self.assertTrue(os.path.exists(self.p.path("design-ir.json")))
        self.assertTrue(os.path.exists(self.p.path("checks", "ir.json")))
        self.assertTrue(os.path.exists(self.p.path("reports", "ir.md")))
        board = self.p.read_board()
        self.assertIn("ir", board.meta)
        self.assertEqual(len(board.meta["ir"]["modules"]), len(ir.build(self.p)["modules"]))

    def test_validate_subcommand_reports_missing_ir(self):
        """validate 在还没 export 时以 2 退出（参数/前置条件错）。"""
        code = ir.cmd_ir(_args(self.root, sub="validate"))
        self.assertEqual(code, 2)


class TestValidate(unittest.TestCase):
    def _good(self) -> dict:
        return {
            "version": "0.1", "schema": ir.IR_SCHEMA,
            "board": {"outline": [[0, 0], [1, 0], [1, 1]], "layers": 2},
            "components": [{"ref": "U1"}, {"ref": "C1"}],
            "nets": [{"name": "3V3", "pins": ["U1.1", "C1.1"]}],
            "modules": [{"id": "m", "role": "digital", "members": ["U1", "C1"],
                         "reasons": [{"kind": "shared_net", "detail": "共享 3V3"}]}],
        }

    def test_ok(self):
        res = ir.validate(self._good())
        self.assertTrue(res["ok"], res["problems"])
        self.assertEqual(res["counts"]["components"], 2)

    def test_unknown_member_and_pin(self):
        doc = self._good()
        doc["modules"][0]["members"].append("X9")
        doc["nets"][0]["pins"].append("Q7.1")
        res = ir.validate(doc)
        self.assertFalse(res["ok"])
        codes = {p["code"] for p in res["problems"]}
        self.assertIn("unknown_member", codes)
        self.assertIn("unknown_net_pin", codes)

    def test_member_in_two_modules(self):
        doc = self._good()
        doc["modules"].append({"id": "m2", "role": "power", "members": ["C1"],
                               "reasons": [{"kind": "x", "detail": "y"}]})
        codes = {p["code"] for p in ir.validate(doc)["problems"]}
        self.assertIn("member_in_two_modules", codes)

    def test_no_reason_is_warning_not_error(self):
        """不可解释只是警告——分区算法允许先出结构，但报告必须标注。"""
        doc = self._good()
        doc["modules"][0].pop("reasons")
        res = ir.validate(doc)
        self.assertTrue(res["ok"])
        self.assertIn("no_reason", {w["code"] for w in res["warnings"]})

    def test_empty(self):
        res = ir.validate({})
        self.assertFalse(res["ok"])
        self.assertIn("no_components", {p["code"] for p in res["problems"]})


class TestDiff(unittest.TestCase):
    def test_added_removed_changed(self):
        old = {"components": [{"ref": "U1", "value": "A"}, {"ref": "C1", "value": "1u"}],
               "nets": [{"name": "3V3", "pins": ["U1.1"]}], "modules": [], "board": {}}
        new = {"components": [{"ref": "U1", "value": "B"}, {"ref": "R1", "value": "1k"}],
               "nets": [{"name": "3V3", "pins": ["U1.1"]}], "modules": [], "board": {}}
        d = ir.diff(old, new)
        self.assertEqual(d["components"]["added"], ["R1"])
        self.assertEqual(d["components"]["removed"], ["C1"])
        self.assertEqual(d["components"]["changed"], ["U1"])
        self.assertFalse(d["ok"])

    def test_identical_is_ok(self):
        doc = {"components": [{"ref": "U1"}], "nets": [], "modules": [], "board": {}}
        self.assertTrue(ir.diff(doc, json.loads(json.dumps(doc)))["ok"])


def _args(project_dir: str, **kw):
    """构造 argparse.Namespace（只带 cmd_* 真正读的属性）。"""
    import argparse

    base = dict(project=project_dir, sub="export", apply=False, old="", new="")
    base.update(kw)
    return argparse.Namespace(**base)


if __name__ == "__main__":
    unittest.main()
