"""封装库测试：LQFP-48 / SOIC-8 / PIN-1x4 引脚序、别名解析、未知封装 generic 兜底。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import footprints


class TestPackagePinOrder(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lib = footprints.builtin()

    def test_lqfp48_pin1_topleft(self):
        d = self.lib.get("LQFP-48")
        # LQFP 无外露散热焊盘：48 个信号脚；若库改为带 EP(49) 也接受（"48+1"口径）
        self.assertIn(len(d.pads), (48, 49))
        nums = {p.num for p in d.pads}
        self.assertTrue({str(i) for i in range(1, 49)}.issubset(nums))
        pad1 = d.pad_by_num("1")
        self.assertIsNotNone(pad1)
        self.assertLess(pad1.x, 0)          # 左侧引脚
        self.assertGreater(pad1.y, 0)       # 左上角
        left = [p for p in d.pads if abs(p.x - pad1.x) < 1e-6]
        self.assertAlmostEqual(pad1.y, max(p.y for p in left))
        # 引脚 48 在上边（右 -> 左），与引脚 1 同侧上方
        pad48 = d.pad_by_num("48")
        self.assertLess(pad48.x, 0)
        self.assertGreater(pad48.y, 3.0)

    def test_qfn48_has_48_plus_thermal_pad(self):
        d = self.lib.get("QFN-48-7x7")
        self.assertEqual(len(d.pads), 49)
        self.assertIsNotNone(d.pad_by_num("0"))
        self.assertEqual(d.pad_by_num("0").x, 0.0)
        self.assertEqual(d.pad_by_num("0").y, 0.0)

    def test_soic8_pin_order(self):
        d = self.lib.get("SOIC-8")
        self.assertEqual(len(d.pads), 8)
        p1, p5 = d.pad_by_num("1"), d.pad_by_num("5")
        # 1 左上、5 右下（俯视逆时针）
        self.assertLess(p1.x, 0)
        self.assertGreater(p1.y, 0)
        self.assertGreater(p5.x, 0)
        self.assertLess(p5.y, 0)
        self.assertAlmostEqual(p1.y, max(p.y for p in d.pads))
        self.assertAlmostEqual(p5.y, min(p.y for p in d.pads))
        # 左侧 1..4 自上而下，右侧 5..8 自下而上
        for i in range(1, 4):
            self.assertGreater(d.pad_by_num(str(i)).y, d.pad_by_num(str(i + 1)).y)
        for i in range(5, 8):
            self.assertLess(d.pad_by_num(str(i)).y, d.pad_by_num(str(i + 1)).y)

    def test_pin_header_1x4_bottom_up(self):
        d = self.lib.resolve("PIN-1x4")
        self.assertEqual(len(d.pads), 4)
        ys = [d.pad_by_num(str(i)).y for i in range(1, 5)]
        self.assertEqual(ys, sorted(ys))
        self.assertEqual(d.pad_by_num("1").y, min(ys))       # 1 号在下
        self.assertEqual(d.pad_by_num("4").y, max(ys))       # 向上递增
        self.assertEqual({p.num for p in d.pads}, {"1", "2", "3", "4"})


class TestLibraryResolve(unittest.TestCase):
    def setUp(self):
        self.lib = footprints.builtin()

    def test_aliases(self):
        cases = {"SOT23": "SOT-23-3", "SOT-23": "SOT-23-3",
                 "TESTPOINT": "TP-1.5", "USB-C": "USB-C-16P",
                 "XTAL_3225": "XTAL-3225"}
        for name, expect in cases.items():
            self.assertEqual(self.lib.resolve(name).name, expect, name)

    def test_parametric_names(self):
        self.assertEqual(self.lib.resolve("1210").name, "C_1210")
        self.assertEqual(self.lib.resolve("QFN-32").name, "QFN-32-5x5")
        self.assertEqual(len(self.lib.resolve("SOIC-14").pads), 14)

    def test_unknown_generic_fallback(self):
        d = self.lib.resolve("MYSTERY-5", pin_count=5)
        self.assertEqual(d.name, "MYSTERY-5")
        self.assertEqual(len(d.pads), 5)
        self.assertTrue(any("MYSTERY-5" in p for p in self.lib.problems))
        # 无引脚数且无法参数化时必须显式报错，不能静默兜底
        with self.assertRaises(KeyError):
            self.lib.resolve("TOTALLY-UNKNOWN")

    def test_generic_pin_counts(self):
        self.assertEqual(len(footprints.generic(3).pads), 3)
        self.assertEqual(len(footprints.generic(8).pads), 8)
        self.assertEqual(len(footprints.generic(30).pads), 30)
        self.assertEqual({p.num for p in footprints.generic(1).pads}, {"1"})


if __name__ == "__main__":
    unittest.main()
