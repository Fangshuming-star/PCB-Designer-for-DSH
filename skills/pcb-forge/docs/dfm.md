# DFM：嘉立创工艺能力与设计对照

> 口径：能力值取嘉立创 2026 年公开能力页/官方问答，**本仓库默认值取「工程保守值」**，不追极限。
> 代码里的档位在 `pcbforge/stackup.py::FAB_PROFILES`，默认 `jlc-2l`；每条规则的严重级别与
> 手册章号在 `pcbforge/rules.py::RULES`。判据冲突时取更严者：板厂能力 > 器件手册 > 协议 >
> 手册经验值（手册第 17 章，`rules.py` 模块注释）。
>
> 来源缩写：
> **[JLC-CAP]** <https://jlcpcb.com/capabilities/Capabilities>（Rigid PCB Capabilities）；
> **[JLC-TRACE]** <https://jlcpcb.com/blog/optimize-pcb-trace-spacing>（3.5 mil 多层 / 4 mil 量产基线）；
> **[JLC-MASK]** <https://www.jlc.com/portal/q1i43896.html>（官方答复：最小阻焊桥可做 0.1 mm）；
> **[MANUAL]** 《PCB Layout 设计规则手册》章号。

## 1. 能力 → 默认规则总表

| 项目 | 嘉立创能力（2026） | 本仓库默认规则 | 代码/出处 |
|---|---|---|---|
| 层数 | 1–32 层；HDI 1–3 阶 | 默认 2 层；`spec.targets.layers` 可选 1/2/4/6；非 1/2/4/6/8/10/12 报 warn | [JLC-CAP]；`stackup.FAB_PROFILES`；`drc._check_board` |
| 最小线宽 | 2 层 5 mil（0.127 mm）；4/6 层 3.5 mil（0.0889 mm）；HDI 3 mil（0.0762 mm）；2 层极限 4 mil 需确认 | `jlc-2l=0.127`、`jlc-4l/6l=0.0889`、`jlc-hdi=0.0762`、`jlc-1l=0.1524`、`generic=0.2` | [JLC-CAP]/[JLC-TRACE]；`stackup.FabProfile.min_track`；`rules.RuleSet.width` |
| 最小间距 | 同线宽档；多层 3.5 mil 是能力，4 mil 是量产基线 | 同 `min_clearance`；网络类可更大（Default 0.2、Power 0.25） | [JLC-CAP]/[JLC-TRACE]；`stackup.FabProfile.min_clearance`；`rules.DEFAULT_NETCLASSES`；`RuleSet.clearance` |
| 最小机械钻孔 | 2 层 0.3 mm；4/6 层 0.2 mm；HDI 激光盲孔 0.075–0.15 mm、埋孔 0.15–0.55 mm | `jlc-2l=0.3`、`jlc-4l/6l=0.2`、`jlc-hdi=0.1`；过孔钻孔还会被网络类抬高 | [JLC-CAP]；`FabProfile.min_via_drill`；`RuleSet.via_geometry` |
| 孔环 | 常规 0.13–0.15 mm；HDI 0.10 mm | `jlc-2l=0.15`、`jlc-4l/6l=0.13`、`jlc-hdi=0.10`；`via.size ≥ drill + 2×annular` | [MANUAL] 第 40 章；`FabProfile.min_annular`；`RuleSet.via_geometry`；`drc._check_copper` 的 `annular_ring` |
| 孔到孔 | 0.5 mm（HDI 0.4 mm） | `min_hole_to_hole=0.5/0.4`；DRC 报 `hole_to_hole` | [MANUAL] 第 40 章；`FabProfile.min_hole_to_hole`；`drc._check_copper` |
| 阻焊桥 | 官方答复可做 0.1 mm，按油墨颜色/层数定 | 默认 0.12 mm；同封装焊盘不查（见 FAQ） | [JLC-MASK]；`FabProfile.min_mask_bridge`；`drc._check_dfm` |
| 板边到铜 | 能力页不直接给「铜到边」，按铣边公差 ±0.1/±0.2 mm 留量 | `jlc-*=0.3`、`generic=0.5`；走线/焊盘都查 | [MANUAL] 第 45 章；`FabProfile.edge_clearance`；`drc._check_copper`；`Router.board_edge_need` |
| 板厚 | 0.4–4.5 mm；FR4 常用 0.4/0.6/0.8/1.0/1.2/1.6/2.0；2.5 mm 以上仅 12+ 层 | 默认 1.6 mm；档位只列 0.8/1.0/1.2/1.6/2.0，超出报 warn | [JLC-CAP]；`FabProfile.thickness_options`；`drc._check_board` |
| 板框尺寸 | 最小 3×3 mm；最大 2 层 670×600、4 层 663×593、6 层+ 656×586（厚 ≥0.8 mm） | `min_board=(3,3)`、`max_board=(500,500)`；**500 是保守值，不是嘉立创上限** | [JLC-CAP]；`FabProfile.min_board/max_board`；`drc._check_board` |
| 外层铜厚 | 2 层 1/2/2.5/3.5/4.5 oz；多层 1/2 oz | 默认 1 oz；`copper_oz=(1.0, 2.0)` | [JLC-CAP]；`FabProfile.copper_oz` |
| 表面处理 | HASL（有铅/无铅）、ENIG、OSP；6 层+、≤0.4 mm、高频、铜基/FPC 不支持 HASL | **未建模**；作为制造评审必答项 `manufacturing:surface` | [JLC-CAP]；`review.EXTRA_ITEMS["manufacturing"]` |
| 颜色 | 绿/紫/红/黄/蓝/白/黑 | 绿=0；其他 +25；紫/黄 +45（估价用） | [JLC-CAP]；`dfm.PRICE["color_surcharge"]` |
| 阻抗控制 | 4 层及以上；容差 ±10%；官方阻抗计算器 | 单端用 IPC-2141A 初选；4/6 层 `impedance=True`；2 层不承诺 | [JLC-CAP]；`FabProfile.impedance`；`stackup.microstrip_z0/solve_width` |
| 拼板 | 小板建议拼板；V-cut 公差 ±0.4 mm | `panelize(rows=2, cols=3, gap=2.0, rail=5.0)`；工艺边 5 mm、间距 2 mm | [JLC-CAP]；`dfm.panelize` |
| V-CUT | 两侧要留器件/走线空间；V-cut 深度/余厚由板厂定 | 代码注记「两侧 1.5–2 mm 不放器件」；规则标题写 2.5 mm | [MANUAL] 第 45 章；`dfm.panelize` 的 `vcut_note`；`rules.RULES["dfm_vcut_device"]` |
| 邮票孔 | 常见 Φ0.5 mm、孔距 0.8–1.0 mm | 只在 `vcut_note` 里声明；`panelize` 实际生成的是四角 Φ3.0 tooling holes，不含邮票孔几何 | [MANUAL] 第 45 章；`dfm.panelize` |
| Mark 点 | SMT 需要 ≥2 个对角；精细间距建议 3 个全局 | `panelize(mark=True)` 生成 2 个 Φ1.0 mm 对角 Mark | [MANUAL] 第 45 章；`dfm.panelize`；`review.EXTRA_ITEMS["manufacturing"]` 的 `panel` |

## 2. 线宽/间距：先看档位，再看网络类

`RuleSet.width(net)` 取「网络类线宽、IPC-2221 载流反算、板厂下限」三者最大：
`max(nc.track_width, width_for_current_a(...), fab.min_track)`。
`RuleSet.clearance(a,b)` 取两网络类间距较大者，再与 `fab.min_clearance` 取大；
板级 `spec.targets.netclasses` 可覆盖。

默认网络类（`rules.DEFAULT_NETCLASSES`）：

| 类 | 线宽 | 间距 | 过孔 drill/size | 适用 |
|---|---|---|---|---|
| Default | 0.25 | 0.20 | 0.3/0.6 | 普通信号 |
| Power | 0.60 | 0.25 | 0.4/0.8 | GND/VCC/VDD/3V3/5V 等，`current_a=1.5` |
| HighSpeed | 0.20 | 0.20 | 0.3/0.6 | CLK/SPI/I2C/USB 等，`max_vias=2` |
| DiffPair | 0.20 | 0.20 | 0.3/0.6 | `*_P/N`、`D+/D-`，`diff_impedance=100` |

数字例：1 oz 外层、ΔT=10 ℃、1.5 A 按 IPC-2221 反算需要 **0.526 mm**，所以 Power 类 0.6 mm
是够的；1 A 只需 0.300 mm。计算入口 `stackup.width_for_current_a`，公式
`I = k·ΔT^0.44·A^0.725`（k=0.048 外层 / 0.024 内层，A 用 mil²）。

## 3. 孔径/孔环：别只看钻孔，还要看纵横比

- `RuleSet.via_geometry(net)` 返回 `(drill, size)`：`drill=max(nc.via_drill, fab.min_via_drill)`，
  `size=max(nc.via_size, drill+2*fab.min_annular)`。所以改小钻孔不会自动把焊盘改小，孔环有下限。
- DRC 的 `annular_ring` 用 `(size-drill)/2` 与 `fab.min_annular` 比；`via_ratio` 用
  `板厚/drill > 8:1` 报错（`drc._check_copper`）。
- 0.3 mm 孔、25 μm 镀铜，按 `stackup.via_current_a` 的孔壁面积公式算约 1.8 A；手册经验值
  0.7–0.9 A 更保守。载流吃紧时按经验值取小，或并孔/铺铜。

## 4. 阻焊桥/开窗：0.12 是默认，不是绝对

`drc._check_dfm` 只对 **不同位号、不同网络** 的 SMD 焊盘查 `min_mask_bridge=0.12`：
间距 <0.12 报 `dfm_mask_bridge`（warn）。同封装内焊盘不查，因为封装焊盘间距由器件手册决定，
板厂是否做得出来要看具体焊盘/油墨；这就是 FAQ 里「同封装豁免」的另一面。
嘉立创官方答复最小可做 0.1 mm，所以 0.12 是留了 0.02 余量的工程值，不是能力上限。

## 5. 板边/板厚/尺寸：默认档比能力页保守

- 板边：走线、焊盘到板框都查 `edge_clearance`；`jlc-*` 0.3 mm，`generic` 0.5 mm。V-CUT
  处还要额外留 1.5–2 mm（见下节）。
- 板厚：`drc._check_board` 用 `thickness_options` 判 warn；默认只有 0.8/1.0/1.2/1.6/2.0，
  嘉立创还有 0.4/0.6，2.5 mm 以上仅 12+ 层。要更薄/更厚就改 `FabProfile` 并在评审说明，
  不要直接改 board.json 绕过。
- 尺寸：`max_board=(500,500)` 是保守值；嘉立创 2 层可到 670×600。超过 500 会被
  `board_size` 拦下，这是有意的「先按保守档画」，不是能力页抄错。

## 6. 拼板 / V-CUT / 邮票孔 / Mark

`dfm.panelize(board, rows=2, cols=3, gap=2.0, rail=5.0, mark=True)` 不修改 board，只返回：

- 拼板外形 `panel_size_mm`：`cols*w + (cols-1)*gap + 2*rail` × `rows*h + (rows-1)*gap + 2*rail`；
- 每块板位置 `positions`、四角 `tooling_holes`（Φ3.0，role=tooling）、对角 `fiducials`（Φ1.0）；
- 利用率 `utilization_pct = 板总面积 / 拼板面积 × 100`。

数字例：46×32 mm、2×3、gap 2、rail 5 → 拼板 152×76 mm，利用率
`6×46×32 / (152×76) = 76.5%`。V-CUT 两侧 1.5–2 mm 不放器件；邮票孔 Φ0.5、孔距 0.8–1.0 mm
（`panelize` 的 `vcut_note`）。Mark 点代码只给 2 个对角；0.4/0.5 mm 间距的板建议加第 3 个
全局 Mark，并在制造评审里写明。

## 7. 阻抗：4 层起步，2 层别承诺

嘉立创阻抗控制从 4 层起，容差 ±10%，正式值以下单时板厂场解算为准。本仓库的
`stackup.microstrip_z0` / `stripline_z0` 是 IPC-2141A 经验式，误差约 ±10%，只用于初选；
`solve_width` 二分求线宽，`impedance_table` 生成「目标阻抗 → 线宽/间距」表。

按 `Stackup.simple(2,1.6)` 算，F.Cu 到参考面 1.53 mm，50 Ω 微带要 **2.85 mm** 线宽——
普通信号根本放不下，所以 2 层板不要承诺 50 Ω 阻抗。4 层 1.6 mm（介质 0.4867 mm）算出来
约 **0.878 mm**，才进入可布范围。**已知缺陷**：`solve_gap` 对「zdiff 随间距递增」的函数
方向写反，差分行会返回 0.05 mm 的假间距（2 层算例 90 Ω 目标实际只到 ~48 Ω，见
`stackup.diff_microstrip_zdiff`）。差分布线前必须人工复核或先修 `solve_gap`；单端 50 Ω
不受影响。

## 8. 表面处理：能力有，模型没有

嘉立创支持 HASL（有铅/无铅）、ENIG、OSP；6 层+、板厚 ≤0.4 mm、高频板、铜基/FPC 不支持
HASL。`dfm.PRICE` 里**没有**表面处理系数，所以 `cost_estimate` 不会把 ENIG 加进去；表面处理
是制造评审的必答项（`review.EXTRA_ITEMS["manufacturing"]` 的 `surface`），要在
`reviews/manufacturing.json` 里写清工艺与理由。

## 9. 估价模型：只是量级，不是报价

`dfm.cost_estimate(board, rules, qty, color, impedance)` 的公式（`pcbforge/dfm.py`）：

```
area        = bbox.w × bbox.h
key         = 2 / 4 / 6（按层数向上取档）
unit        = base_key + max(0, area-2500) × area_rate_key
              + layer_surcharge[min(layers,8)]
              + max(0, 钻孔种类-4) × 8
              + (impedance ? 120 : 0)
              + color_surcharge[color]
total       = unit × qty × qty_discount + (8 + 0.6×SMD数) × qty
```

`PRICE` 系数（人民币，2026 打样档位，含税、不含运费/SMT）：

| 键 | 值 |
|---|---|
| `base_2l / base_4l / base_6l` | 25 / 120 / 320 |
| `area_rate_2l / 4l / 6l` | 0.012 / 0.05 / 0.12 元/mm²（仅超过 2500 mm² 的部分） |
| `layer_surcharge` | 2 层 0、4 层 80、6 层 220、8 层 420 |
| `impedance` | 120 |
| `color_surcharge` | 绿 0；黑/白/蓝/红 25；紫/黄 45 |
| `qty_discount` | 1 片 1.0、5 片 0.7、10 片 0.55、30 片 0.42、100 片 0.3 |
| 钻孔附加 | 超过 4 种，每多 1 种 +8 |
| SMT | 每板 8 + 0.6×SMD 点数（量级） |

数字例：50×40 mm、2 层、绿、无阻抗、4 种钻孔、10 个 SMD、5 片：
`unit = 25`（面积 2000<2500，无附加），`总价 = 25×5×0.7 + (8+6)×5 = 87.5 + 70 = 157.5 元`。

**必须声明的偏差**：
1. 嘉立创 5 片打样价通常是「5 片一口价」，不是「单片价 ×5」；本模型乘了数量，5 片档会明显
   偏高（本例 87.5 元 vs 实际常见十几到几十元）。
2. 不含运费、税费、钢网、首件、测试架、阻抗测试条、ENIG 等表面处理。
3. 层数附加和 base 价可能重复计算（4 层 base 120 又加 80），是保守叠加。
4. 只用于方案比较/预算量级，**不构成报价**；下单以嘉立创报价页为准（`cost_estimate` 返回的
   `note` 也这么写）。

## 10. DFM 检查落点与已知偏差

| 检查 | 落点 | 说明 |
|---|---|---|
| 最小线宽/间距 | `drc._check_copper`、`dfm.dfm_summary` | DRC 逐条报 `track_width_min` / `clearance_*`；`dfm_summary.ok` 只看最小线宽与最小焊盘间距 |
| 孔/孔环/纵横比 | `drc._check_copper` | `annular_ring`、`drill_min`、`via_ratio`、`hole_to_hole` |
| 阻焊桥 | `drc._check_dfm` | 只查不同位号、不同网络的 SMD 焊盘 |
| 板边/V-CUT | `drc._check_copper`、`drc._check_dfm` | 铜到边用 `edge_clearance`；器件到边用 1.0 mm 报 `dfm_vcut_device` |
| 钻孔种类/成本 | `dfm.drill_table`、`dfm.cost_estimate` | 超过 4 种开始加 8 元/种；`dfm_drill_fraction` 在 DRC 里是 info |
| 丝印 | `drc._check_dfm` | 字高 <0.8 mm 报 `dfm_silk`；`min_silk_width=0.15` 目前只在 FabProfile 里，未单独查 |

**三个已知不一致，发板前要人看**：
1. `RULES["dfm_vcut_device"]` 标题写「距 V-CUT 不足 2.5 mm」，`drc._check_dfm` 实际按
   `<1.0 mm` 报 warn。设计按 2.5 mm 留，代码的 1.0 只是最低报警线，不能当标准。
2. `FabProfile.max_board=(500,500)` 小于嘉立创 2 层能力 670×600；大板会被误拦，属保守档，
   要放宽就改 profile 并在评审说明。
3. `dfm_summary["ok"]` 只判最小线宽和最小焊盘间距，不判阻焊桥/板边/孔环/钻孔种类；G8 也
   没有把 `dfm.ok` 当硬门。DFM 结论要评审人逐条读 `checks/dfm.json`，不能只看一个 `ok`。
