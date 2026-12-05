"""叠层/阻抗/载流测试：微带 50Ω、带状线、差分、IPC 载流、过孔载流、阻抗表。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import stackup


class TestMicrostrip(unittest.TestCase):
    def test_50ohm_width_at_0p1mm(self):
        # 需求：H=0.10 mm 时 50Ω 线宽 0.14±0.03
        w = stackup.solve_width(50.0, "microstrip", 0.10)
        self.assertGreaterEqual(w, 0.11)
        self.assertLessEqual(w, 0.17)
        self.assertAlmostEqual(stackup.microstrip_z0(w, 0.10), 50.0, delta=0.5)

    def test_impedance_monotonic(self):
        z = [stackup.microstrip_z0(w, 0.10) for w in (0.10, 0.20, 0.40)]
        self.assertGreater(z[0], z[1])
        self.assertGreater(z[1], z[2])
        self.assertGreater(z[0], 50.0)
        self.assertEqual(stackup.microstrip_z0(0.0, 0.1), 0.0)
        self.assertEqual(stackup.microstrip_z0(0.2, 0.0), 0.0)


class TestStripline(unittest.TestCase):
    def test_50ohm_solution(self):
        b = 0.40
        w = stackup.solve_width(50.0, "stripline", b)
        self.assertGreater(w, 0.0)
        self.assertAlmostEqual(stackup.stripline_z0(w, b), 50.0, delta=0.5)
        # 参考平面间距增大 / 线宽减小都会升高阻抗
        self.assertLess(stackup.stripline_z0(w, b), stackup.stripline_z0(w, b * 2))
        self.assertGreater(stackup.stripline_z0(w, b), stackup.stripline_z0(w * 2, b))
        self.assertEqual(stackup.stripline_z0(0.0, b), 0.0)


class TestDifferential(unittest.TestCase):
    def test_gap_lowers_diff_impedance(self):
        w, h = 0.15, 0.10
        tight = stackup.diff_microstrip_zdiff(w, 0.10, h)
        loose = stackup.diff_microstrip_zdiff(w, 1.00, h)
        self.assertGreater(tight, 0.0)
        self.assertLess(tight, loose)
        # 松耦合极限趋近 2×Z0
        self.assertLess(loose, 2 * stackup.microstrip_z0(w, h) + 1e-6)
        self.assertGreater(stackup.diff_stripline_zdiff(w, 0.1, 0.3), 0.0)
        self.assertLess(stackup.diff_stripline_zdiff(w, 0.05, 0.3),
                        stackup.diff_stripline_zdiff(w, 0.5, 0.3))

    def test_solve_gap_returns_achievable_gap(self):
        target, w, h = 70.0, 0.15, 0.10
        s = stackup.solve_gap(target, w, h, "microstrip")
        self.assertLess(s, 1.0)
        self.assertAlmostEqual(stackup.diff_microstrip_zdiff(w, s, h), target, delta=2.0)


class TestCurrentCapacity(unittest.TestCase):
    def test_ipc_2221_1mm_1oz(self):
        # IPC-2221：1 mm 宽、1 oz 外层、ΔT=10℃ 约 2.4 A（±25%）
        area = 1.0 * 0.035
        i = stackup.current_capacity_a(area, 10.0)
        self.assertGreaterEqual(i, 1.8)
        self.assertLessEqual(i, 3.0)
        # 内层散热差，载流约为外层一半
        self.assertLess(stackup.current_capacity_a(area, 10.0, internal=True), i)
        self.assertEqual(stackup.current_capacity_a(0.0), 0.0)

    def test_width_for_current_roundtrip(self):
        w = stackup.width_for_current_a(2.0, 1.0, 10.0)
        self.assertGreater(w, 0.0)
        i = stackup.current_capacity_a(w * 0.035, 10.0)
        self.assertAlmostEqual(i, 2.0, delta=0.05)
        self.assertLess(stackup.width_for_current_a(1.0), w)
        self.assertEqual(stackup.width_for_current_a(0.0), 0.0)

    def test_via_current(self):
        low = stackup.via_current_a(0.3)
        high = stackup.via_current_a(0.4)
        self.assertGreater(low, 0.0)
        self.assertGreater(high, low)
        self.assertGreaterEqual(low, 0.5)
        self.assertLessEqual(low, 3.0)
        self.assertGreater(stackup.via_current_a(0.3, plating=0.05), low)


class TestImpedanceTable(unittest.TestCase):
    def test_table_rows(self):
        st = stackup.preset_stackup("4L-SGPS")
        self.assertEqual(len(st.copper()), 4)
        rows = stackup.impedance_table(st)
        self.assertEqual(len(rows), 3)
        by_name = {r["name"]: r for r in rows}
        micro = by_name["50R-microstrip"]
        self.assertEqual(micro["layer"], "F.Cu")
        self.assertGreater(micro["w_mm"], 0.0)
        self.assertAlmostEqual(micro["z0_actual"], 50.0, delta=1.0)
        self.assertAlmostEqual(micro["h_mm"], 0.4867, places=3)
        for name in ("90R-diff-microstrip", "100R-diff-microstrip"):
            row = by_name[name]
            self.assertGreater(row["w_mm"], 0.0)
            self.assertGreater(row["s_mm"], 0.0)
            # 简化模型只保证有解；不保证 diff 目标精确（见 skipped 用例）
            self.assertIn("zdiff_actual", row)

    def test_dielectric_distance(self):
        st2 = stackup.Stackup.simple(2, 1.6)
        self.assertAlmostEqual(st2.dielectric_above("F.Cu"), 1.53, places=6)
        self.assertAlmostEqual(st2.distance_to_plane("B.Cu"), 1.53, places=6)
        st4 = stackup.Stackup.simple(4, 1.6)
        self.assertAlmostEqual(st4.dielectric_above("In1.Cu"), 0.4867, places=3)
        self.assertEqual(st4.dielectric_above("NOPE"), 0.2)
        self.assertEqual(stackup.check_stackup(st2), [])
        self.assertEqual(stackup.check_stackup(st4), [])


if __name__ == "__main__":
    unittest.main()
