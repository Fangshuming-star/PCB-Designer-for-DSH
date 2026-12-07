"""量化指标（metrics.py）单测：HPWL 口径、面积、DRC/布线数据来源、基线对比、CLI 落盘。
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

from pcbforge import footprints, metrics, model


def make_board(with_lib=True):
    lib = footprints.builtin() if with_lib else None
    b = model.Board(name="metrics-demo")
    b.outline = [(0, 0), (40, 0), (40, 30), (0, 30)]
    for ref, fp in (("U1", "SOIC-8"), ("R1", "R_0603"), ("C1", "C_0603")):
        b.add_footprint(ref, fp, 20, 15, lib=lib)
    b.fp("U1").pads = {"1": "3V3", "2": "GND", "3": "SIG"}
    b.fp("R1").pads = {"1": "SIG", "2": "GND"}
    b.fp("C1").pads = {"1": "3V3", "2": "GND"}
    b.tracks = [model.Track(net="SIG", layer="F.Cu", width=0.2,
                            points=[(0.0, 0.0), (5.0, 0.0)])]
    b.vias = [model.Via(net="GND", x=10.0, y=10.0)]
    return b


class TestComputeMetrics(unittest.TestCase):
    def test_basic_metrics(self):
        m = metrics.compute_metrics(make_board())
        self.assertEqual(m["method"], "pad-center")
        self.assertGreater(m["hpwl"], 0.0)
        self.assertEqual(m["components"], 3)
        self.assertEqual(m["vias"], 1)
        self.assertAlmostEqual(m["track_total_mm"], 5.0, places=3)
        self.assertAlmostEqual(m["area_mm2"], 1200.0, places=3)
        self.assertGreater(m["component_area_mm2"], 0.0)
        self.assertIsNotNone(m["area_util"])
        self.assertGreater(m["area_util"], 0.0)
        self.assertLess(m["area_util"], 1.0)
        # 3 条多焊盘网络（GND/3V3/SIG），只有 SIG 布过 → 1/3
        self.assertEqual(m["multi_pin_nets"], 3)
        self.assertEqual(m["routed_nets"], 1)
        self.assertAlmostEqual(m["route_completion"], round(1 / 3, 4), places=4)
        # 没有 DRC 报告时为 null，不臆造 0
        self.assertIsNone(m["drc_errors"])
        self.assertIsNone(m["drc_warnings"])

    def test_no_lib_falls_back_to_footprint_center(self):
        m = metrics.compute_metrics(make_board(with_lib=False))
        self.assertEqual(m["method"], "footprint-center")
        # 退化口径下所有焊盘坐标 = 封装中心，同板器件都在 (20,15)
        self.assertEqual(m["hpwl"], 0.0)

    def test_compute_metrics_deterministic(self):
        self.assertEqual(metrics.compute_metrics(make_board()),
                         metrics.compute_metrics(make_board()))

    def test_empty_board(self):
        m = metrics.compute_metrics(model.Board())
        self.assertEqual(m["components"], 0)
        self.assertEqual(m["hpwl"], 0.0)
        self.assertIsNone(m["area_util"])
        self.assertIsNone(m["route_completion"])

    def test_compare_baseline(self):
        cmp = metrics.compare_baseline({"hpwl": 100.0, "vias": 10},
                                       {"hpwl": 80.0, "vias": 12})
        self.assertAlmostEqual(cmp["hpwl_ratio_vs_baseline"], 1.25)
        self.assertAlmostEqual(cmp["deltas"]["hpwl"], 20.0)
        self.assertAlmostEqual(cmp["deltas"]["vias"], -2.0)
        cmp2 = metrics.compare_baseline({"hpwl": 100.0}, {"metrics": {"hpwl": 0.0}})
        self.assertIsNone(cmp2["hpwl_ratio_vs_baseline"])


class TestCmdMetrics(unittest.TestCase):
    def _project(self, tmp):
        make_board().save(os.path.join(tmp, "board.json"))
        os.makedirs(os.path.join(tmp, "checks"), exist_ok=True)
        with open(os.path.join(tmp, "checks", "drc.json"), "w", encoding="utf-8") as f:
            json.dump({"counts": {"error": 2, "warn": 3}}, f)
        with open(os.path.join(tmp, "checks", "route.json"), "w", encoding="utf-8") as f:
            json.dump({"nets_total": 5, "nets_routed": 4, "ok": False}, f)

    def test_cmd_writes_metrics_and_reads_reports(self):
        with _tmp.tempdir() as tmp:
            self._project(tmp)
            code = metrics.cmd_metrics(argparse.Namespace(
                project=tmp, baseline="", save_baseline=False))
            self.assertEqual(code, 0)
            path = os.path.join(tmp, "checks", "metrics.json")
            self.assertTrue(os.path.exists(path))
            self.assertTrue(os.path.exists(os.path.join(tmp, "reports", "metrics.md")))
            with open(path, encoding="utf-8") as f:
                rep = json.load(f)
            self.assertEqual(rep["drc_errors"], 2)
            self.assertEqual(rep["drc_warnings"], 3)
            self.assertAlmostEqual(rep["route_completion"], 0.8, places=4)
            self.assertEqual(rep["route_source"], "checks/route.json")
            self.assertEqual(rep["method"], "pad-center")
            self.assertIsNone(rep["hpwl_ratio_vs_baseline"])
            self.assertFalse(rep["baseline"]["loaded"])

    def test_cmd_baseline_roundtrip(self):
        with _tmp.tempdir() as tmp:
            self._project(tmp)
            code = metrics.cmd_metrics(argparse.Namespace(
                project=tmp, baseline="", save_baseline=True))
            self.assertEqual(code, 0)
            base_path = os.path.join(tmp, "checks", "metrics-baseline.json")
            self.assertTrue(os.path.exists(base_path))
            code = metrics.cmd_metrics(argparse.Namespace(
                project=tmp, baseline=base_path, save_baseline=False))
            self.assertEqual(code, 0)
            with open(os.path.join(tmp, "checks", "metrics.json"), encoding="utf-8") as f:
                rep = json.load(f)
            self.assertTrue(rep["baseline"]["loaded"])
            self.assertAlmostEqual(rep["hpwl_ratio_vs_baseline"], 1.0, places=3)
            self.assertAlmostEqual(rep["deltas"]["hpwl"], 0.0, places=3)

    def test_cmd_missing_board(self):
        with _tmp.tempdir() as tmp:
            self.assertEqual(metrics.cmd_metrics(
                argparse.Namespace(project=tmp, baseline="", save_baseline=False)), 2)


if __name__ == "__main__":
    unittest.main()
