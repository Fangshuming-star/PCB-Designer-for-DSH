"""几何内核测试：点线距离、线段相交、多边形包含、Shape 距离、BBox、GridIndex、外扩方向。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import geom


class TestPointSegment(unittest.TestCase):
    def test_dist_point_seg(self):
        self.assertAlmostEqual(geom.dist_point_seg((0.0, 5.0), (-10, 0), (10, 0)), 5.0)
        self.assertAlmostEqual(geom.dist_point_seg((0.0, 0.0), (-10, 0), (10, 0)), 0.0)
        # 投影落在端点外时取端点距离
        self.assertAlmostEqual(geom.dist_point_seg((15.0, 0.0), (0, 0), (10, 0)), 5.0)
        self.assertAlmostEqual(geom.dist_point_seg((-5.0, 0.0), (0, 0), (10, 0)), 5.0)
        # 退化线段按点-点距离
        self.assertAlmostEqual(geom.dist_point_seg((3.0, 4.0), (0, 0), (0, 0)), 5.0)

    def test_seg_intersect(self):
        self.assertTrue(geom.seg_intersect((0, 0), (2, 2), (0, 2), (2, 0)))
        # 共享端点 / 共线重叠 / 平行都不算严格相交
        self.assertFalse(geom.seg_intersect((0, 0), (1, 0), (1, 0), (2, 0)))
        self.assertFalse(geom.seg_intersect((0, 0), (2, 0), (0, 0), (2, 0)))
        self.assertFalse(geom.seg_intersect((0, 0), (2, 0), (1, 1), (1, 3)))
        self.assertFalse(geom.seg_intersect((0, 0), (1, 0), (0, 1), (1, 1)))

    def test_dist_seg_seg(self):
        self.assertAlmostEqual(geom.dist_seg_seg((0, 0), (2, 2), (0, 2), (2, 0)), 0.0)
        self.assertAlmostEqual(geom.dist_seg_seg((0, 0), (10, 0), (0, 5), (10, 5)), 5.0)


class TestPolygon(unittest.TestCase):
    SQUARE = [(0, 0), (10, 0), (10, 10), (0, 10)]

    def test_contains(self):
        self.assertTrue(geom.poly_contains(self.SQUARE, (5, 5)))
        self.assertFalse(geom.poly_contains(self.SQUARE, (15, 5)))
        self.assertFalse(geom.poly_contains(self.SQUARE, (5, -1)))
        # 边界视为内部
        self.assertTrue(geom.poly_contains(self.SQUARE, (0, 5)))
        self.assertTrue(geom.poly_contains(self.SQUARE, (10, 10)))
        # 顺/逆时针不影响包含判断
        self.assertTrue(geom.poly_contains(list(reversed(self.SQUARE)), (5, 5)))

    def test_area_sign(self):
        self.assertAlmostEqual(geom.poly_area(self.SQUARE), 100.0)
        self.assertAlmostEqual(geom.poly_area(list(reversed(self.SQUARE))), -100.0)

    def test_offset_poly_outward_direction(self):
        # 逆时针 + 正 d：向外扩，面积 10x10 -> 12x12
        ccw = geom.offset_poly_outward(self.SQUARE, 1.0)
        self.assertAlmostEqual(geom.poly_area(ccw), 144.0, places=6)
        b = geom.poly_bbox(ccw)
        self.assertAlmostEqual(b.x0, -1.0)
        self.assertAlmostEqual(b.y0, -1.0)
        self.assertAlmostEqual(b.x1, 11.0)
        self.assertAlmostEqual(b.y1, 11.0)
        # 顺时针也必须朝同样方向（外）扩
        cw = geom.offset_poly_outward(list(reversed(self.SQUARE)), 1.0)
        self.assertAlmostEqual(abs(geom.poly_area(cw)), 144.0, places=6)
        self.assertEqual(geom.poly_bbox(cw), b)
        # 负 d 向内收缩
        inward = geom.offset_poly_outward(self.SQUARE, -1.0)
        self.assertAlmostEqual(geom.poly_area(inward), 64.0, places=6)


class TestShapeDistance(unittest.TestCase):
    def test_disk(self):
        d1 = geom.Disk(0, 0, 1)
        self.assertAlmostEqual(d1.distance(geom.Disk(5, 0, 1)), 3.0)
        self.assertAlmostEqual(geom.Disk(0, 0, 4).distance(geom.Disk(5, 0, 1)), 0.0)
        self.assertTrue(d1.contains_point((0.5, 0.5)))
        self.assertFalse(d1.contains_point((1.5, 0.0)))
        self.assertEqual(d1.bbox(), geom.BBox(-1, -1, 1, 1))

    def test_capsule(self):
        cap = geom.Capsule((0, 0), (10, 0), 0.5)
        self.assertEqual(cap.bbox(), geom.BBox(-0.5, -0.5, 10.5, 0.5))
        self.assertTrue(cap.contains_point((5.0, 0.4)))
        self.assertFalse(cap.contains_point((5.0, 0.6)))
        self.assertAlmostEqual(cap.distance(geom.Disk(15, 0, 1)), 3.5)
        self.assertAlmostEqual(
            geom.Capsule((0, 0), (10, 0), 0.5).distance(geom.Capsule((0, 5), (10, 5), 0.5)), 4.0)

    def test_poly(self):
        sq = geom.Poly(tuple(TestPolygon.SQUARE))
        self.assertAlmostEqual(sq.distance(geom.Disk(15, 5, 1)), 4.0)
        self.assertAlmostEqual(sq.distance(geom.Disk(5, 5, 1)), 0.0)
        self.assertAlmostEqual(sq.distance(geom.Capsule((2, 15), (8, 15), 0.5)), 4.5)
        far = geom.Poly(tuple([(12, 0), (14, 0), (14, 2), (12, 2)]))
        self.assertAlmostEqual(sq.distance(far), 2.0)
        # 带孔多边形：孔内不算内部
        holed = geom.Poly(tuple(TestPolygon.SQUARE),
                          (tuple([(4, 4), (6, 4), (6, 6), (4, 6)]),))
        self.assertTrue(holed.contains_point((1, 1)))
        self.assertFalse(holed.contains_point((5, 5)))


class TestBBox(unittest.TestCase):
    def test_props_and_ops(self):
        b = geom.BBox(0, 0, 10, 20)
        self.assertEqual((b.w, b.h, b.cx, b.cy), (10, 20, 5.0, 10.0))
        self.assertEqual(b.inflate(1), geom.BBox(-1, -1, 11, 21))
        self.assertEqual(b.union(geom.BBox(-5, 5, 5, 30)), geom.BBox(-5, 0, 10, 30))
        self.assertEqual(b.as_dict(), {"x0": 0, "y0": 0, "x1": 10, "y1": 20})

    def test_contains_and_intersects(self):
        b = geom.BBox(0, 0, 10, 20)
        self.assertTrue(b.contains_point((0, 0)))
        self.assertTrue(b.contains_point((-0.5, 0), margin=0.6))
        self.assertFalse(b.contains_point((11, 0)))
        self.assertTrue(b.intersects(geom.BBox(9, 19, 20, 30)))
        # 仅边界接触不算相交
        self.assertFalse(b.intersects(geom.BBox(10, 20, 20, 30)))
        self.assertTrue(b.intersects(geom.BBox(10.5, 20.5, 20, 30), margin=1.0))

    def test_from_points(self):
        self.assertEqual(geom.BBox.from_points([(1, 2), (3, -4)]), geom.BBox(1, -4, 3, 2))
        self.assertEqual(geom.BBox.from_points([]), geom.BBox(0, 0, 0, 0))


class TestGridIndex(unittest.TestCase):
    def test_pairs_and_query(self):
        idx = geom.GridIndex(2.0)
        boxes = [geom.BBox(0, 0, 2, 2), geom.BBox(1, 1, 3, 3),
                 geom.BBox(10, 10, 12, 12), geom.BBox(10.5, 10.5, 11.5, 11.5)]
        for i, b in enumerate(boxes):
            idx.insert(i, b)
        self.assertEqual(set(idx.pairs()), {(0, 1), (2, 3)})
        self.assertEqual(idx.query(geom.BBox(0.5, 0.5, 1.5, 1.5)), {0, 1})

    def test_far_boxes_not_paired(self):
        idx = geom.GridIndex(1.0)
        idx.insert(0, geom.BBox(0, 0, 1, 1))
        idx.insert(1, geom.BBox(100, 100, 101, 101))
        self.assertEqual(list(idx.pairs()), [])


if __name__ == "__main__":
    unittest.main()
