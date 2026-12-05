"""设计规则：网络类、DRC 判据目录、封装/叠层约束。

规则来源优先级（手册第 17 章：「判据优先级：板厂能力表 > 器件手册 > 协议规范 > 本书经验值，冲突取更严」）：
    板级覆盖 > 网络类 > 板厂能力档 > 内置默认

每条规则都在 `RULES` 里带四样东西：`id / title / severity / chapter / fix`。
* `chapter` 指向《PCB Layout 设计规则手册》章号，检查报告里必须回链；
* 阈值不写死在检查器里，由 `RuleSet` 按「最严者胜」合成后传给检查器。
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from .stackup import FabProfile, fab_profile


# --------------------------------------------------------------------------- #
# 网络类
# --------------------------------------------------------------------------- #
@dataclass
class NetClass:
    name: str
    track_width: float = 0.25          # mm
    clearance: float = 0.2
    via_drill: float = 0.3
    via_size: float = 0.6
    diff_width: float | None = None
    diff_gap: float | None = None
    impedance: float | None = None     # 单端目标阻抗 Ω
    diff_impedance: float | None = None
    max_vias: int | None = None
    length_tolerance: float | None = None   # 组内等长容差 mm
    priority: int = 50                 # 布线顺序，越小越先
    allow_via: bool = True
    current_a: float | None = None     # 若给出，按 IPC-2221 反算最小线宽
    pattern: str = ""                  # 网络名匹配正则

    def as_dict(self) -> dict:
        return dict(self.__dict__)

    @staticmethod
    def from_dict(d: dict) -> "NetClass":
        return NetClass(**{k: v for k, v in d.items() if k in NetClass.__dataclass_fields__})


DEFAULT_NETCLASSES: list[NetClass] = [
    NetClass("Default", 0.25, 0.2, 0.3, 0.6, priority=50, pattern=""),
    NetClass("Power", 0.5, 0.25, 0.4, 0.8, priority=10, current_a=1.0,
             pattern=r"(?i)^(GND|AGND|PGND|DGND|VSS|VCC|VDD|VBAT|VBUS|VIN|VOUT|AVDD|DVDD|VREF|3V3|5V|\+?\d+V\d*)$"),
    NetClass("HighSpeed", 0.2, 0.2, 0.3, 0.6, impedance=50, max_vias=2, priority=20,
             pattern=r"(?i)(CLK|SCK|SDA|SCL|MISO|MOSI|TX|RX|USB|D\+|D-|SDIO|SPI|I2S|MIPI)"),
    NetClass("DiffPair", 0.2, 0.2, 0.3, 0.6, diff_width=0.2, diff_gap=0.2, diff_impedance=100,
             priority=15, pattern=r"(?i).*([_+\-])(P|N|DP|DN|D\+|D-)$"),
]


@dataclass
class Rule:
    id: str
    title: str
    severity: str = "error"        # error | warn | info
    chapter: int | str = 1
    fix: str = ""
    check: str = ""                 # 由哪个检查器实现（drc/dfm/place/...）
    auto: bool = True               # 是否可自动判定
    note: str = ""

    def as_dict(self) -> dict:
        return dict(self.__dict__)


# --------------------------------------------------------------------------- #
# 规则目录（检查器与报告共用）
# --------------------------------------------------------------------------- #
def _r(id_, title, sev, ch, fix, check="drc", auto=True, note=""):
    return Rule(id_, title, sev, ch, fix, check, auto, note)


RULES: dict[str, Rule] = {r.id: r for r in [
    # ---- 板框 / 叠层 ----
    _r("outline_missing", "缺少板框或板框少于 3 点", "error", 15, "在 Edge.Cuts 画闭合板框"),
    _r("outline_not_closed", "板框未闭合（首尾点距离 > 0.05 mm）", "error", 45, "闭合外形线"),
    _r("outline_self_intersect", "板框自交", "error", 45, "重画外形，去掉交叉/重叠段"),
    _r("board_size", "板框尺寸超出板厂能力", "error", 45, "缩小到能力表范围内或换板厂"),
    _r("board_thickness", "板厚不在板厂常用档位", "warn", 45, "选 0.8/1.0/1.2/1.6/2.0 mm"),
    _r("layer_count", "层数不合法（<1 或不是偶数）", "error", 2, "改为 1/2/4/6/8 层"),
    _r("stackup_symmetry", "叠层不对称或介质厚度异常", "warn", 2, "改为关于板厚中心对称"),
    _r("impedance_table_missing", "有阻抗控制网络但没有阻抗-线宽表", "error", 2, "生成阻抗表并写入下游文件"),
    _r("copper_balance", "各层铜面积差异过大（>20%）", "warn", 2, "在空白区补平衡铜或调整铺铜"),
    # ---- 布局 ----
    _r("fp_missing", "器件封装定义缺失", "error", 32, "补封装库或改封装名"),
    _r("fp_outside_board", "器件在板框外或压板边", "error", 15, "移入板内并留 ≥1 mm"),
    _r("fp_overlap", "器件 courtyard 重叠", "error", 16, "重新摆放，按优先级 P0→P5"),
    _r("fp_edge_clearance", "器件距板边不足 0.5 mm（建议 ≥1 mm）", "warn", 15, "内移器件"),
    _r("fp_connector_edge", "连接器不在板边（插拔/走线不便）", "warn", 16, "贴边放置并留插拔空间"),
    _r("fp_mount_keepout", "器件侵入安装孔禁布区", "error", 15, "让出安装孔周围 2 mm"),
    _r("decoupling_distance", "去耦电容距其供电引脚过远", "warn", 3, "移到 ≤2 mm，地端就近打孔"),
    _r("crystal_distance", "晶振距主控过远（>10 mm）", "warn", 9, "靠近 OSC 引脚，包地"),
    _r("inductor_keepout", "电感投影区下方有走线/器件", "error", 4, "投影区全层禁布"),
    _r("thermal_spacing", "发热器件与温度敏感器件过近", "warn", 5, "拉开 ≥5 mm 或加散热"),
    _r("mounting_holes", "安装孔少于 4 个", "warn", 15, "四角补安装孔"),
    _r("fiducials", "缺 Mark 点（贴片需要 ≥2 个）", "warn", 45, "对角补 FIDUCIAL"),
    _r("testpoint_coverage", "电源/关键信号缺测试点", "info", 32, "布局阶段规划测试点"),
    _r("silk_over_pad", "丝印压焊盘/开窗", "warn", 15, "移丝印或缩短线"),
    _r("silk_min_width", "丝印线宽低于工艺下限", "warn", 15, "加粗到 ≥0.15 mm"),
    _r("designator_missing", "器件缺位号丝印", "info", 15, "补 REF 位号"),
    _r("unplaced", "仍有器件未摆放（坐标为空/重叠于原点）", "error", 16, "执行 place"),
    # ---- 布线基本 ----
    _r("track_width_min", "线宽低于板厂/网络类下限", "error", 15, "加宽或改网络类"),
    _r("track_width_current", "电源线宽不足以承载设计电流", "error", 47, "按 IPC-2221 加宽或多层并联"),
    _r("clearance_track_track", "不同网络走线间距不足", "error", 42, "拉开间距或改层"),
    _r("clearance_below_class", "间距低于网络类目标但仍在板厂能力内", "warn", 42,
       "确认是 pin field 逃逸；批量出现要改网络类或布局"),
    _r("clearance_track_pad", "走线与异网焊盘间距不足", "error", 42, "绕开焊盘"),
    _r("clearance_track_via", "走线与异网过孔间距不足", "error", 40, "绕开或移孔"),
    _r("clearance_pad_pad", "异网焊盘间距不足（含短路）", "error", 15, "改封装/布局，禁负间距"),
    _r("clearance_via_via", "过孔间距不足", "error", 40, "移孔或减孔"),
    _r("edge_clearance_copper", "铜距板边不足", "error", 15, "内移或缩铜"),
    _r("annular_ring", "过孔/插件孔环宽不足", "error", 40, "加大焊盘或减小孔"),
    _r("drill_min", "钻孔小于板厂最小孔径", "error", 40, "改钻孔或换工艺"),
    _r("hole_to_hole", "孔到孔间距不足（CAF/断钻风险）", "error", 40, "移孔，≥0.5 mm"),
    _r("hole_to_pad", "孔到焊盘边缘不足 0.15 mm", "warn", 40, "移孔"),
    _r("via_in_pad", "非 POFV 工艺在焊盘上打孔", "error", 40, "移出焊盘或改盘中孔工艺"),
    _r("via_count", "关键网络过孔数超限", "warn", 8, "减少换层"),
    _r("via_ratio", "过孔纵横比超限（>8:1）", "error", 40, "加大孔径或减小板厚"),
    # ---- 布线进阶 ----
    _r("net_not_routed", "仍有网络未布通（存在未连接焊盘）", "error", 17, "补布线或调整布局"),
    _r("dangling_track", "走线有悬空端点（未落在焊盘/过孔/同网铜上）", "warn", 17, "删除或补连接"),
    _r("acute_angle", "走线出现锐角（酸角，蚀刻易残留）", "warn", 45, "改 45°/圆弧拐角"),
    _r("diff_pair_gap", "差分对间距偏离设计值", "error", 9, "按阻抗表调间距"),
    _r("diff_pair_length", "差分对长度差超限", "error", 9, "等长绕线"),
    _r("diff_pair_coupling", "差分对未紧耦合（分离段过长）", "warn", 9, "贴行走线"),
    _r("equal_length", "等长组内长度差超限", "error", 11, "绕线补偿"),
    _r("max_length", "走线长度超限", "warn", 8, "缩短或改拓扑"),
    _r("cross_split", "信号跨越地/电源分割", "error", 6, "改参考层或加缝合电容"),
    _r("reference_plane", "高速信号缺少连续参考平面", "error", 10, "调整叠层/走线层"),
    _r("return_via", "换层处缺回流地孔", "warn", 40, "在信号孔旁 0.5 mm 补地孔"),
    _r("stub_length", "过孔残桩超标", "warn", 10, "背钻或改叠层"),
    # ---- 铜面 ----
    _r("zone_island", "铺铜存在孤岛/死铜", "warn", 41, "删除孤岛或 ≥2 孔接地"),
    _r("zone_clearance", "铺铜与异网铜间距不足", "error", 41, "调铺铜间距"),
    _r("zone_missing_gnd", "没有 GND 铺铜", "warn", 41, "至少外层补 GND 铺铜"),
    _r("zone_thermal", "热焊盘辐条不足（难焊/散热差）", "info", 41, "改为 4 辐条 0.2–0.5 mm"),
    _r("copper_sliver", "存在细长铜条/铜须", "warn", 45, "删除或合并到主铜"),
    _r("isolated_copper", "存在与网络不连通的铜", "warn", 41, "删除或接地"),
    # ---- 一致性与数据 ----
    _r("net_parity", "原理图与 PCB 网络/器件不一致", "error", 17, "重新导入网表并核对"),
    _r("duplicate_ref", "位号重复", "error", 17, "重新标注位号"),
    _r("pad_no_net", "焊盘没有网络（NO_NET）", "warn", 17, "检查网表/封装焊盘号"),
    _r("single_pin_net", "单引脚网络（可能是漏连）", "warn", 17, "确认是否 NC 或漏连"),
    _r("shorted_nets", "同一引脚属于多个网络（短路）", "error", 17, "修网表"),
    _r("pin_not_in_footprint", "网表引脚在封装里不存在", "error", 32, "核对封装焊盘号/引脚映射"),
    _r("footprint_mismatch", "选型表封装与网表封装不一致", "error", 32, "统一封装来源"),
    _r("parts_contract", "选型缺 mpn/footprint/datasheet（atomic-parts）", "error", 33, "补全四件套"),
    # ---- DFM ----
    _r("dfm_min_feature", "超出板厂最小线宽/间距", "error", 15, "改设计或换工艺档"),
    _r("dfm_mask_bridge", "阻焊桥不足 0.12 mm", "warn", 15, "改焊盘间距或盖油"),
    _r("dfm_drill_fraction", "钻孔种类过多（推高成本）", "info", 45, "合并孔径"),
    _r("dfm_vcut_device", "器件距 V-CUT 不足 2.5 mm", "warn", 15, "内移或改拼板"),
    _r("dfm_panel", "拼板工艺边/间距不合规", "warn", 15, "工艺边 ≥5 mm、间距 2 mm"),
    _r("dfm_edge_plating", "板边金属化/半孔未声明", "info", 45, "在说明里标注"),
    _r("dfm_min_hole", "成品孔径低于工艺下限", "error", 40, "改孔径"),
    _r("dfm_silk", "丝印字符过小/过密", "warn", 15, "字号 ≥0.8 mm"),
]}


# --------------------------------------------------------------------------- #
# 规则集
# --------------------------------------------------------------------------- #
@dataclass
class RuleSet:
    fab: FabProfile
    netclasses: dict[str, NetClass] = field(default_factory=dict)
    board_overrides: dict[str, Any] = field(default_factory=dict)
    rules: dict[str, Rule] = field(default_factory=lambda: dict(RULES))

    # ---- 构造 -------------------------------------------------------------
    @staticmethod
    def default(fab_key: str = "jlc-2l") -> "RuleSet":
        nc = {c.name: c for c in DEFAULT_NETCLASSES}
        return RuleSet(fab=fab_profile(fab_key), netclasses=nc)

    @staticmethod
    def from_dict(d: dict | None) -> "RuleSet":
        d = d or {}
        fab = fab_profile(d.get("fab") or d.get("profile") or "jlc-2l")
        rs = RuleSet(fab=fab)
        ncs = d.get("netclasses") or {}
        for name, val in ncs.items():
            if isinstance(val, dict):
                val.setdefault("name", name)
                rs.netclasses[name] = NetClass.from_dict(val)
        for k, v in (d.get("overrides") or {}).items():
            rs.board_overrides[str(k)] = v
        return rs

    def to_dict(self) -> dict:
        return {"fab": self.fab.key,
                "netclasses": {k: v.as_dict() for k, v in self.netclasses.items()},
                "overrides": self.board_overrides}

    # ---- 查询 -------------------------------------------------------------
    def class_of(self, net: str) -> NetClass:
        # 板级显式指定优先
        explicit = (self.board_overrides.get("netclass_map") or {})
        if net in explicit:
            return self.netclasses.get(explicit[net], self._fallback())
        best: tuple[int, NetClass] | None = None
        for nc in self.netclasses.values():
            if not nc.pattern:
                continue
            try:
                if re.search(nc.pattern, net):
                    score = len(nc.pattern)
                    if best is None or score > best[0]:
                        best = (score, nc)
            except re.error:
                continue
        return best[1] if best else self._fallback()

    def _fallback(self) -> NetClass:
        return self.netclasses.get("Default") or NetClass("Default")

    def width(self, net: str) -> float:
        nc = self.class_of(net)
        if nc.current_a:
            from .stackup import width_for_current_a
            need = width_for_current_a(nc.current_a, self.fab.copper_oz[0], 10.0)
            return max(nc.track_width, need, self.fab.min_track)
        return max(nc.track_width, self.fab.min_track)

    def clearance(self, net_a: str, net_b: str) -> float:
        """两网之间的最小间距：取两网网络类中较大者，再与板厂下限取大。"""
        a, b = self.class_of(net_a), self.class_of(net_b)
        base = max(a.clearance, b.clearance)
        ov = (self.board_overrides.get("clearance") or {})
        if isinstance(ov, dict):
            for key in (f"{net_a}|{net_b}", f"{net_b}|{net_a}", net_a, net_b):
                if key in ov:
                    base = max(base, float(ov[key]))
        elif isinstance(ov, (int, float)):
            base = max(base, float(ov))
        return max(base, self.fab.min_clearance)

    def clearance_between_classes(self, cls_a: str, cls_b: str) -> float:
        """按网络类名取间距（布线器内部用类，不再反查网络名）。"""
        a = self.netclasses.get(cls_a) or self._fallback()
        b = self.netclasses.get(cls_b) or self._fallback()
        return max(a.clearance, b.clearance, self.fab.min_clearance)

    def via_geometry(self, net: str) -> tuple[float, float]:
        nc = self.class_of(net)
        drill = max(nc.via_drill, self.fab.min_via_drill)
        size = max(nc.via_size, drill + 2 * self.fab.min_annular)
        return drill, size

    def diff_geometry(self, net: str) -> tuple[float, float]:
        nc = self.class_of(net)
        return (nc.diff_width or self.width(net), nc.diff_gap or max(0.2, self.fab.min_clearance * 1.5))

    def severity(self, rule_id: str) -> str:
        ov = (self.board_overrides.get("severity") or {})
        if rule_id in ov:
            return str(ov[rule_id])
        r = self.rules.get(rule_id)
        return r.severity if r else "error"

    def chapter(self, rule_id: str) -> str:
        r = self.rules.get(rule_id)
        return str(r.chapter) if r else ""

    def fix(self, rule_id: str) -> str:
        r = self.rules.get(rule_id)
        return r.fix if r else ""

    def title(self, rule_id: str) -> str:
        r = self.rules.get(rule_id)
        return r.title if r else rule_id

    def routing_order(self, nets: Iterable[str]) -> list[str]:
        """布线顺序：网络类优先级 → 同优先级内**短线优先** → 名称。

        短线优先是顺序布线器的经典改进：先把局部连接做掉，长线最后走，
        被堵的概率明显下降（Freerouting 也按宽度/长度排序，思路一致）。
        """
        self._bbox_of_net = getattr(self, "_bbox_of_net", {})
        bb = self._bbox_of_net

        def span(n: str) -> float:
            b = bb.get(n)
            if b is None:
                return 0.0
            return (b[2] - b[0]) + (b[3] - b[1])

        def key(n: str):
            nc = self.class_of(n)
            return (nc.priority, -nc.track_width, round(span(n), 1), n)
        return sorted(nets, key=key)

    def set_net_bboxes(self, boxes: dict[str, tuple[float, float, float, float]]) -> None:
        self._bbox_of_net = dict(boxes)

    # ---- 规则文件 ---------------------------------------------------------
    @staticmethod
    def load(path: str) -> "RuleSet":
        with open(path, encoding="utf-8") as f:
            return RuleSet.from_dict(json.load(f))

    def save_rules_json(self, path: str) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        data = {"schema": "pcbforge/rules/1", "fab_profiles": {k: v.as_dict() for k, v in
                                                              __import__("pcbforge.stackup", fromlist=["FAB_PROFILES"]).FAB_PROFILES.items()},
                "rules": {k: v.as_dict() for k, v in self.rules.items()}}
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)


def effective_limits(rs: RuleSet) -> dict:
    """把所有会落到 DRC 的阈值集中算一次，报告里直接引用（避免多处口径不一）。"""
    nc = rs.netclasses
    return {
        "fab": rs.fab.key,
        "min_track": rs.fab.min_track,
        "min_clearance": rs.fab.min_clearance,
        "min_via_drill": rs.fab.min_via_drill,
        "min_annular": rs.fab.min_annular,
        "min_hole_to_hole": rs.fab.min_hole_to_hole,
        "edge_clearance": rs.fab.edge_clearance,
        "netclasses": {k: v.as_dict() for k, v in nc.items()},
    }
