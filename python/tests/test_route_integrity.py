"""布线完整性回归（v1.4.1）：失败清理 / 进度语义 / 分段续跑 / 孔到孔。

真实工程（sc2027 40×60、115 器件、80 网络）的回归事实：

* ``checks/route.json``：``nets_routed=0``、``nets_failed=76``、``tracks_added=-17``、
  ``vias_added=13``；但 ``board.json`` 里留着 158 段走线 / 240 个过孔，连通性 77/80 断开。
* ``checks/route-progress.json``：``done=80,total=80,percent=100``，而
  ``result.nets_routed=0``——进度把「尝试过」当成了「布通」。
* 失败尝试/rip-up 只摘 track 不摘 via，过孔越积越多，DRC ``hole_to_hole`` 10 条。

本文件锁死这些行为：失败网络不留铜、进度只数布通、``tracks_added``/``vias_added``
非负、同一网络连续打的孔满足 ``min_hole_to_hole``。
"""
import json
import os
import shutil
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import footprints, geom, model, route, rules

LIB = footprints.builtin()
# 沙箱里 tempfile 的 ACL 会失败，固定用 tests/_tmp
_TMP_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_tmp")
os.makedirs(_TMP_ROOT, exist_ok=True)


def tmp_dir(name):
    d = os.path.join(_TMP_ROOT, "integrity-" + name)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    return d


def make_rules():
    return rules.RuleSet.default("jlc-2l")


def make_board():
    """30×18 小板，PWR/SIG/IO 三个两焊盘网络（与 test_route 同构）。"""
    b = model.Board(name="integrity", stackup=model.Stackup.simple(2, 1.6),
                    outline=[(0, 0), (30, 0), (30, 18), (0, 18)])
    b.add_footprint("U1", "SOIC-8", 8, 9, value="MCU", lib=LIB)
    b.add_footprint("J1", "PIN-1x4-2.54", 22, 9, value="HDR", lib=LIB)
    b.fp("U1").pads = {"6": "PWR", "7": "SIG", "8": "IO"}
    b.fp("J1").pads = {"2": "PWR", "3": "SIG", "4": "IO"}
    b.nets = {"PWR": 2, "SIG": 2, "IO": 2}
    return b


def trapped_board():
    """把 U1 的 IO 焊盘用 keepout 整圈围死：该网络必然 no_path。"""
    b = make_board()
    pad = next(p for p in b.pads_of("IO") if p.ref == "U1")
    r = max(pad.w, pad.h) / 2 + 0.9
    b.zones.append(model.Zone(
        net="NO_NET", layer="F.Cu", kind="keepout",
        points=[(pad.x - r, pad.y - r), (pad.x + r, pad.y - r),
                (pad.x + r, pad.y + r), (pad.x - r, pad.y + r)]))
    return b, pad


def read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def hole_violations(board, rs):
    vv = sorted(board.vias, key=lambda v: (v.x, v.y))
    out = []
    for i in range(len(vv)):
        for j in range(i + 1, len(vv)):
            d = geom.distance((vv[i].x, vv[i].y), (vv[j].x, vv[j].y)) - \
                (vv[i].drill + vv[j].drill) / 2.0
            if d < rs.fab.min_hole_to_hole - 1e-6:
                out.append((vv[i].net, vv[j].net, round(d, 3)))
    return out


def copper_nets(board):
    return {t.net for t in board.tracks} | {v.net for v in board.vias}


class DirtyRouter(route.Router):
    """模拟「布到一半失败」：先把铜挂到板上，再返回失败（降宽重试也一样失败）。"""

    def _route_net_once(self, net):
        if net == "SIG":
            if not getattr(self, "_dirty_done", False):
                self._dirty_done = True
                self.board.tracks.append(model.Track(
                    net=net, layer="F.Cu", width=0.25, points=[(4.0, 4.0), (10.0, 4.0)]))
                self.board.vias.append(model.Via(net=net, x=10.0, y=4.0, drill=0.3, size=0.6))
            return {"net": net, "ok": False, "reason": "no_path", "tracks": 0, "vias": 0}
        return super()._route_net_once(net)


class AlwaysFailRouter(route.Router):
    """本轮零成功：每根网络都挂一段铜再失败（验证回滚）。"""

    def _route_net_once(self, net):
        self.board.tracks.append(model.Track(
            net=net, layer="F.Cu", width=0.25, points=[(4.0, 4.0), (10.0, 4.0)]))
        return {"net": net, "ok": False, "reason": "no_path", "tracks": 0, "vias": 0}


class ExplodingRouter(route.Router):
    """模拟宿主工具超时把异常抛进布线循环：收尾仍要执行。"""

    def _route_net_once(self, net):
        self.board.tracks.append(model.Track(
            net=net, layer="F.Cu", width=0.25, points=[(4.0, 4.0), (10.0, 4.0)]))
        self.board.vias.append(model.Via(net=net, x=10.0, y=4.0, drill=0.3, size=0.6))
        raise RuntimeError("boom")


class CancelAfterOneRouter(route.Router):
    """第一个网络布完后写 cancel_file，让下一轮循环在边界停下（模拟面板取消）。"""

    def route_net(self, net):
        res = super().route_net(net)
        if self.opts.cancel_file:
            with open(self.opts.cancel_file, "w", encoding="utf-8") as f:
                f.write("stop")
        return res


class TestChunkProgress(unittest.TestCase):
    """分段：进度只数布通，失败网络不留在板上。"""

    def test_chunk_progress_counts_only_routed(self):
        rs = make_rules()
        b = make_board()
        td = tmp_dir("chunk-progress")
        progress = os.path.join(td, "route-progress.json")
        st = route.route_board(b, rs, route.RouteOptions(
            res=0.25, max_nets=1, progress_path=progress))
        self.assertTrue(st["partial"], st)
        self.assertEqual(st["stopped_reason"], "chunk_limit")
        self.assertEqual(st["nets_routed"], 1)
        self.assertEqual(st["nets_attempted"], 1)
        self.assertGreaterEqual(st["tracks_added"], 0)
        self.assertGreaterEqual(st["vias_added"], 0)
        # 板上所有铜的归属必须都是「已布通」的网络
        routed = {n for n in b.net_names() if n not in st["remaining"]}
        self.assertTrue(copper_nets(b) <= routed,
                        f"失败网络残留了铜：{copper_nets(b) - routed}")
        # 进度语义：done 只数布通，attempted 才是尝试数
        pr = read_json(progress)
        self.assertEqual(pr["phase"], "paused")
        self.assertEqual(pr["done"], st["nets_routed"])
        self.assertEqual(pr["attempted"], st["nets_attempted"])
        self.assertLess(pr["percent"], 100.0)
        self.assertTrue(pr["partial"])
        self.assertTrue(pr["resumable"])
        self.assertEqual(len(pr["remaining"]), len(set(pr["remaining"])),
                         "remaining 不能有重复")
        self.assertEqual(pr["result"]["nets_routed"], 1)

    def test_resume_finishes_with_honest_percent(self):
        rs = make_rules()
        b = make_board()
        td = tmp_dir("chunk-resume")
        progress = os.path.join(td, "route-progress.json")
        st1 = route.route_board(b, rs, route.RouteOptions(
            res=0.25, max_nets=1, progress_path=progress))
        pr1 = read_json(progress)
        self.assertLess(pr1["percent"], 100.0)
        base, total = int(pr1["done"]), int(pr1["total"])
        st2 = route.route_board(b, rs, route.RouteOptions(
            res=0.25, only_nets=tuple(st1["remaining"]), progress_path=progress,
            progress_base=base, progress_total=total))
        self.assertTrue(st2["ok"], st2["nets_failed"])
        self.assertFalse(st2["partial"])
        self.assertEqual(st2["nets_routed"], len(st1["remaining"]))
        pr2 = read_json(progress)
        self.assertEqual(pr2["phase"], "done")
        self.assertEqual(pr2["percent"], 100.0)
        self.assertEqual(pr2["done"], total)
        self.assertEqual(pr2["remaining"], [])
        # 全部布通：板上每个网络都在已布通集合里
        self.assertTrue(copper_nets(b) <= set(b.net_names()))
        self.assertEqual({t.net for t in b.tracks}, {"PWR", "SIG", "IO"})

    def test_subset_run_does_not_claim_full_progress(self):
        """--nets 只布 1 个网络：子集通了也不许报 phase=done / percent=100。"""
        rs = make_rules()
        b = make_board()
        td = tmp_dir("subset")
        progress = os.path.join(td, "route-progress.json")
        st = route.route_board(b, rs, route.RouteOptions(
            res=0.25, only_nets=("PWR",), progress_path=progress))
        self.assertTrue(st["ok"])              # 本次 scope 确实布通了
        self.assertEqual(st["nets_routed"], 1)
        pr = read_json(progress)
        self.assertEqual(pr["done"], 1)
        self.assertEqual(pr["total"], 3)       # 分母是整板可布网络数，不是本次 scope
        self.assertNotEqual(pr["phase"], "done")
        self.assertLess(pr["percent"], 100.0)
        self.assertFalse(pr["all_routed"])

    def test_cancel_after_first_net_keeps_board_clean(self):
        rs = make_rules()
        b = make_board()
        td = tmp_dir("cancel")
        cancel = os.path.join(td, "route.cancel")
        progress = os.path.join(td, "route-progress.json")
        r = CancelAfterOneRouter(b, rs, route.RouteOptions(
            res=0.25, cancel_file=cancel, progress_path=progress))
        st = r.route_all()
        self.assertEqual(st["stopped_reason"], "cancelled")
        self.assertTrue(st["partial"])
        self.assertEqual(st["nets_routed"], 1)
        routed = set(b.net_names()) - set(st["remaining"])
        # 失败/未完成网络不能留铜
        self.assertTrue(copper_nets(b) <= routed,
                        f"失败网络残留了铜：{copper_nets(b) - routed}")
        # remaining 去重、顺序稳定
        self.assertEqual(len(st["remaining"]), len(set(st["remaining"])))
        pr = read_json(progress)
        self.assertEqual(pr["remaining"], st["remaining"])
        self.assertLess(pr["percent"], 100.0)
        # 断点续跑能完成
        os.remove(cancel)
        st2 = route.route_board(b, rs, route.RouteOptions(
            res=0.25, only_nets=tuple(st["remaining"]), progress_path=progress,
            progress_base=pr["done"], progress_total=pr["total"]))
        self.assertTrue(st2["ok"], st2["nets_failed"])
        self.assertTrue(copper_nets(b) <= set(b.net_names()))
        self.assertEqual(len({t.net for t in b.tracks}), 3)


class TestFailedNetCleanup(unittest.TestCase):
    """失败网络：不留 track/via；失败尝试不累积过孔。"""

    def test_no_path_net_leaves_no_copper(self):
        rs = make_rules()
        b, _pad = trapped_board()
        td = tmp_dir("nopath")
        progress = os.path.join(td, "route-progress.json")
        st = route.route_board(b, rs, route.RouteOptions(
            res=0.25, progress_path=progress, ripup=False))
        self.assertFalse(st["ok"])
        self.assertIn("IO", st["nets_failed"])
        self.assertEqual(st["nets_routed"], 2)
        self.assertNotIn("IO", copper_nets(b), "失败网络留下了铜")
        self.assertTrue(copper_nets(b) <= set(b.net_names()))
        self.assertGreaterEqual(st["tracks_added"], 0)
        self.assertGreaterEqual(st["vias_added"], 0)
        self.assertEqual(st["vias_removed"], 0)
        pr = read_json(progress)
        self.assertEqual(pr["phase"], "failed")
        self.assertEqual(pr["done"], st["nets_routed"])
        self.assertLess(pr["percent"], 100.0)
        self.assertTrue(pr["resumable"])
        self.assertIn("IO", pr["remaining"])

    def test_new_copper_of_failed_net_is_cleaned(self):
        rs = make_rules()
        b = make_board()
        router = DirtyRouter(b, rs, route.RouteOptions(res=0.25, ripup=False))
        st = router.route_all()
        self.assertIn("SIG", st["nets_failed"])
        self.assertNotIn("SIG", copper_nets(b), "失败网络本轮新增的铜没被清掉")
        self.assertGreaterEqual(st["cleared_tracks"], 1)
        self.assertGreaterEqual(st["cleared_vias"], 1)
        self.assertGreaterEqual(st["tracks_added"], 0)
        self.assertGreaterEqual(st["vias_added"], 0)
        routed = {n for n in b.net_names() if n not in st["remaining"]}
        self.assertTrue(copper_nets(b) <= routed)

    def test_zero_success_rolls_back_to_pre_run_copper(self):
        rs = make_rules()
        b = make_board()
        keep = model.Track(net="PWR", layer="F.Cu", width=0.25,
                           points=[(2.0, 2.0), (2.0, 3.0)])
        b.tracks.append(keep)
        router = AlwaysFailRouter(b, rs, route.RouteOptions(res=0.25, ripup=False))
        st = router.route_all()
        self.assertEqual(st["nets_routed"], 0)
        self.assertTrue(st["rolled_back"])
        self.assertIn(keep, b.tracks, "回滚不能删掉开始前已有的铜")
        self.assertEqual({t.net for t in b.tracks}, {"PWR"})
        # 净增量必须非负，且等于「板上本轮新铜」的真实数量
        self.assertEqual(st["tracks_added"], 0)
        self.assertEqual(st["vias_added"], 0)
        self.assertGreaterEqual(st["tracks_removed"], 0)
        self.assertGreaterEqual(st["vias_removed"], 0)

    def test_exception_still_cleans_board(self):
        """异常中断（宿主超时）也必须回收本轮铜，而不是留半张网。"""
        rs = make_rules()
        b = make_board()
        router = ExplodingRouter(b, rs, route.RouteOptions(res=0.25, ripup=False))
        with self.assertRaises(RuntimeError):
            router.route_all()
        self.assertEqual(b.tracks, [])
        self.assertEqual(b.vias, [])


class TestViaHoleIntegrity(unittest.TestCase):
    """孔到孔：staged 孔（未登记）也必须参与判定，失败尝试不留孤儿孔。"""

    @classmethod
    def setUpClass(cls):
        cls.rs = make_rules()

    def _router(self):
        b = make_board()
        r = route.Router(b, self.rs, route.RouteOptions(res=0.25))
        r.build()
        return b, r

    @staticmethod
    def _free_cells(router, net, far=6):
        g = router.grid
        for j in range(8, g.ny - 8):
            for i in range(8, g.nx - 8):
                if router.via_ok(net, i, j) and router.via_ok(net, i, j + 2) and \
                        router.via_ok(net, i, j + far):
                    return i, j
        return None

    def test_staged_via_blocks_neighbouring_hole(self):
        b, r = self._router()
        cells = self._free_cells(r, "SIG")
        self.assertIsNotNone(cells, "找不到可落孔的空白区，测试板设置有问题")
        i, j = cells
        g = r.grid
        drill, size = self.rs.via_geometry("SIG")
        x, y = g.xy(i, j)
        via = model.Via(net="SIG", x=x, y=y, drill=drill, size=size)
        # 模拟一条路径已经打好的孔：挂到板上 + 记进 staged 列表（不进 via_index）
        b.vias.append(via)
        r._staged_vias.append(via)
        r._via_cache.clear()
        self.assertFalse(r.via_ok("SIG", i, j + 2),
                         "相邻 2 格（远小于 min_hole_to_hole）还能落孔")
        self.assertTrue(r.via_ok("SIG", i, j + 6), "远处空格被误判为不能落孔")
        near = model.Via(net="SIG", x=g.xy(i, j + 2)[0], y=g.xy(i, j + 2)[1],
                         drill=drill, size=size)
        self.assertTrue(r._via_conflicts([near]), "同批两个近孔没有被判为冲突")
        # 失败清理：暂存孔被摘掉后，孔距限制随之解除
        r._drop_staged([], r._staged_vias)
        r._via_cache.clear()
        self.assertEqual(len(b.vias), 0)
        self.assertTrue(r.via_ok("SIG", i, j + 2))

    def test_register_via_refuses_close_hole(self):
        b, r = self._router()
        cells = self._free_cells(r, "SIG")
        self.assertIsNotNone(cells)
        i, j = cells
        g = r.grid
        drill, size = self.rs.via_geometry("SIG")
        first = model.Via(net="SIG", x=g.xy(i, j)[0], y=g.xy(i, j)[1], drill=drill, size=size)
        second = model.Via(net="SIG", x=g.xy(i, j + 2)[0], y=g.xy(i, j + 2)[1],
                           drill=drill, size=size)
        self.assertTrue(r._register_via(first))
        self.assertFalse(r._register_via(second),
                         "孔壁间距不足的过孔被登记进板/孔索引")
        self.assertEqual(len(b.vias), 1)
        self.assertEqual(len(r.via_list), 1)

    def test_routed_vias_respect_hole_distance(self):
        # F.Cu 上有一堵贯穿整板的墙：SIG 必须下 B.Cu 再上来，天然打两个孔
        b = model.Board(name="via-wall", stackup=model.Stackup.simple(2, 1.6),
                        outline=[(0, 0), (40, 0), (40, 20), (0, 20)])
        b.add_footprint("U1", "SOIC-8", 6, 10, value="MCU", lib=LIB)
        b.add_footprint("U2", "SOIC-8", 34, 10, value="MCU", lib=LIB)
        b.fp("U1").pads = {"1": "SIG"}
        b.fp("U2").pads = {"1": "SIG"}
        b.nets = {"SIG": 2, "BAR": 1}
        b.tracks.append(model.Track(net="BAR", layer="F.Cu", width=0.5,
                                    points=[(20.0, -3.0), (20.0, 23.0)]))
        st = route.route_board(b, self.rs, route.RouteOptions(res=0.2))
        self.assertTrue(st["ok"], st["nets_failed"])
        self.assertGreaterEqual(len(b.vias), 2, "这堵墙应当逼出至少两个过孔")
        self.assertEqual(hole_violations(b, self.rs), [])
        self.assertTrue({v.net for v in b.vias} <= {"SIG", "BAR"})

    def test_failed_net_leaves_no_orphan_vias(self):
        b = make_board()
        router = DirtyRouter(b, self.rs, route.RouteOptions(res=0.25, ripup=False))
        st = router.route_all()
        self.assertNotIn("SIG", copper_nets(b))
        self.assertEqual([v for v in b.vias if v.net == "SIG"], [])
        self.assertEqual(hole_violations(b, self.rs), [])
        self.assertGreaterEqual(st["vias_added"], 0)


if __name__ == "__main__":
    unittest.main()
