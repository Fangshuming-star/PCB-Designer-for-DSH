"""功能分区（modules.py）单测：覆盖正常路径、边界（空板/单器件/无板框/块数上限）、确定性。
"""
import argparse
import json
import os
import sys
import unittest

try:  # 既能被 `-m unittest tests.x` 当包导入，也能被 discover 当顶层模块导入
    from . import _tmp
except ImportError:  # pragma: no cover - discover -s tests 时没有父包
    import _tmp

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import footprints, model, modules

NETS = {
    "5V": [("J1", "1"), ("U2", "3"), ("C1", "1")],
    "GND": [("J1", "2"), ("U2", "1"), ("C1", "2"), ("C2", "2"), ("C3", "2"),
            ("U1", "2"), ("R2", "2"), ("LED1", "2"), ("J2", "2"), ("J3", "2")],
    "3V3": [("U2", "2"), ("U2", "4"), ("C2", "1"), ("C3", "1"), ("U1", "1"),
            ("R1", "1"), ("R3", "1"), ("J2", "1"), ("J3", "1"), ("TP1", "1")],
    "EN": [("U1", "3"), ("R1", "2")],
    "BOOT": [("U1", "4"), ("R2", "1")],
    "TX": [("U1", "5"), ("J2", "3")],
    "RX": [("U1", "6"), ("J2", "4")],
    "SDA": [("U1", "7"), ("J3", "3")],
    "SCL": [("U1", "8"), ("J3", "4")],
    "LED": [("U1", "9"), ("R3", "2"), ("LED1", "1")],
}
DEVICES = [("J1", "PIN-1x2-2.54", "5V-IN"), ("U1", "SOIC-16", "ESP32-C3"),
           ("U2", "SOT-223", "AMS1117-3.3"), ("C1", "C_0805", "10uF"),
           ("C2", "C_0603", "100nF"), ("C3", "C_0603", "10uF"),
           ("R1", "R_0603", "10k"), ("R2", "R_0603", "10k"),
           ("R3", "R_0603", "1k"), ("Y1", "XTAL-3225", "8M"),
           ("LED1", "LED-0603", "RED"), ("TP1", "TP-1.5", "3V3"),
           ("J2", "PIN-1x4-2.54", "UART"), ("J3", "PIN-1x4-2.54", "I2C")]


def make_board(outline=True):
    lib = footprints.builtin()
    b = model.Board(name="modules-demo")
    if outline:
        b.outline = [(0, 0), (50, 0), (50, 35), (0, 35)]
    for ref, fp, value in DEVICES:
        b.add_footprint(ref, fp, 25, 17, value=value, lib=lib)
    for ref, _fp, _value in DEVICES:
        f = b.fp(ref)
        f.pads = {pin: net for net, nodes in NETS.items()
                  for (r, pin) in nodes if r == ref}
    b.nets = {name: len(nodes) for name, nodes in NETS.items()}
    return b


class TestPartition(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.board = make_board()
        cls.result = modules.partition(cls.board, max_blocks=24, min_size=2, seed=0)

    def test_every_component_assigned_once(self):
        seen = []
        for b in self.result["blocks"]:
            self.assertIsInstance(b["id"], str)
            self.assertTrue(b["members"])
            self.assertIn(b["role"], modules.ROLES)
            seen.extend(b["members"])
        self.assertEqual(sorted(seen), sorted(f.ref for f in self.board.footprints))
        self.assertEqual(len(seen), len(set(seen)), "同一个器件被分到多个块")
        self.assertEqual(self.result["unassigned"], [])

    def test_reasons_explainable(self):
        kind_names = {"anchor", "shared_net", "power_domain", "prefix",
                      "same_page", "cluster", "single", "role", "misc"}
        for b in self.result["blocks"]:
            self.assertGreaterEqual(len(b["reasons"]), 1, f"{b['id']} 没有理由")
            for reason in b["reasons"]:
                self.assertIn(reason["kind"], kind_names)
                self.assertTrue(str(reason["detail"]).strip())
            self.assertGreaterEqual(b["confidence"], 0.0)
            self.assertLessEqual(b["confidence"], 1.0)
        kinds = {r["kind"] for b in self.result["blocks"] for r in b["reasons"]}
        self.assertIn("shared_net", kinds)

    def test_anchors_pick_connector_and_crystal(self):
        self.assertIn("J1", self.result["anchors"])
        self.assertIn("J2", self.result["anchors"])
        # 晶振 Y1 是时钟锚点
        self.assertIn("Y1", self.result["anchors"])
        j1_block = next(b for b in self.result["blocks"] if "J1" in b["members"])
        self.assertTrue(j1_block["anchor"])

    def test_affinity_prefers_signal_over_ground(self):
        comp_nets = {"A": {"SIG", "GND"}, "B": {"SIG", "GND"}, "C": {"GND"}}
        net_comps = {"SIG": {"A", "B"}, "GND": {"A", "B", "C"}}
        roles = {"A": "digital", "B": "digital", "C": "digital"}
        ab = modules.pair_affinity("A", "B", comp_nets, net_comps, roles, {}, {})
        ac = modules.pair_affinity("A", "C", comp_nets, net_comps, roles, {}, {})
        self.assertGreater(ab, ac)
        self.assertGreater(ab, modules.MIN_MERGE_AFFINITY)

    def test_deterministic(self):
        r2 = modules.partition(make_board(), max_blocks=24, min_size=2, seed=0)
        self.assertEqual(
            [(b["id"], b["members"], b["role"]) for b in self.result["blocks"]],
            [(b["id"], b["members"], b["role"]) for b in r2["blocks"]])
        self.assertEqual(self.result["anchors"], r2["anchors"])

    def test_no_outline(self):
        # 分区只用网表，不读板框：没有板框也能分区
        r = modules.partition(make_board(outline=False))
        self.assertGreater(len(r["blocks"]), 0)
        self.assertEqual(sum(len(b["members"]) for b in r["blocks"]), len(DEVICES))


class TestBoundaries(unittest.TestCase):
    def test_empty_board(self):
        r = modules.partition(model.Board())
        self.assertEqual(r["blocks"], [])
        self.assertEqual(r["unassigned"], [])
        self.assertEqual(r["anchors"], [])

    def test_single_component(self):
        lib = footprints.builtin()
        b = model.Board()
        b.add_footprint("R1", "R_0603", 5, 5, lib=lib)
        r = modules.partition(b)
        self.assertEqual(len(r["blocks"]), 1)
        self.assertEqual(r["blocks"][0]["members"], ["R1"])
        self.assertGreaterEqual(len(r["blocks"][0]["reasons"]), 1)
        self.assertGreaterEqual(r["blocks"][0]["confidence"], 0.0)

    def test_max_blocks_cap(self):
        lib = footprints.builtin()
        b = model.Board()
        b.add_footprint("U1", "SOIC-8", 20, 20, lib=lib)
        for i in range(1, 41):
            ref = f"C{i}"
            b.add_footprint(ref, "C_0603", 10, 10, lib=lib)
            b.fp(ref).pads = {"1": "3V3", "2": "GND"}
        b.fp("U1").pads = {"1": "3V3", "2": "GND"}
        r = modules.partition(b, max_blocks=8)
        self.assertLessEqual(len(r["blocks"]), 8)
        self.assertEqual(sum(len(x["members"]) for x in r["blocks"]), 41)


class TestCmdModules(unittest.TestCase):
    def test_cmd_modules_apply(self):
        with _tmp.tempdir() as tmp:
            board = make_board()
            board.save(os.path.join(tmp, "board.json"))
            args = argparse.Namespace(project=tmp, max_blocks=24, min_size=2,
                                      seed=0, explain=False, apply=True)
            code = modules.cmd_modules(args)
            self.assertEqual(code, 0)
            self.assertTrue(os.path.exists(os.path.join(tmp, "modules.json")))
            self.assertTrue(os.path.exists(os.path.join(tmp, "checks", "modules.json")))
            self.assertTrue(os.path.exists(os.path.join(tmp, "reports", "modules.md")))
            with open(os.path.join(tmp, "checks", "modules.json"), encoding="utf-8") as f:
                checks = json.load(f)
            self.assertGreater(len(checks["blocks"]), 0)
            with open(os.path.join(tmp, "board.json"), encoding="utf-8") as f:
                saved = json.load(f)
            self.assertIn("modules", saved)
            self.assertEqual(len(saved["modules"]), len(checks["blocks"]))
            # --apply 不能动几何：器件坐标必须原样保留
            self.assertEqual(saved["footprints"][0]["x"], 25.0)

    def test_cmd_modules_missing_board(self):
        with _tmp.tempdir() as tmp:
            code = modules.cmd_modules(argparse.Namespace(project=tmp))
            self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
