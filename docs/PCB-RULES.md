# PCB 规范清单（可执行版）

> 来源：用户 2026-12-06 的两份清单（工具/AI 流程 4 条 + PCB 工程规范六大类）。
> 每条都落到「机器判据 → check id → 等级 → 门控」，能自动判的已进代码；
> 判不了的明确写「人工评审」，不假装通过。

---

## A. 工具 / AI 流程层

| # | 要求 | 落点 | 入口 |
|---|---|---|---|
| A1 | 默认嘉立创；要能切到其他 EDA，不强制跳转 | `$DSH_HOME/.pcbforge/config.json` 的 `eda_backend`（`jlc` 默认 / `kicad` 只出 KiCad+Gerber / `none` 禁用联调）；`PCB_FORGE_EDA_BACKEND` 环境变量优先 | `pcb_eda action=config backend=...`；面板「默认 EDA」三个按钮 |
| A2 | AI 布局/布线不能黑盒一次性输出，要能中途干预 | 直画只做「摆器件+挂网络+板框」，铜交给嘉立创原生 45° 布线；`jlc-auto` 启动后可用 `jlc-auto-status` 轮询、随时在 EDA 里拖器件/改线；`--with-copper` 才写本地铜 | `pcb_eda action=draw-pcb` → `action=jlc-auto` → `action=jlc-auto-status` |
| A3 | 工具用完自动回收，不常驻、不串工程 | `auto_close`（默认开）：写入动作结束后关闭本次打开的 EDA 标签页并切回原工程；也可手动 `close` | `pcb_eda action=config auto_close=true`、`action=close`；面板「关 EDA 标签页」 |
| A4 | 手册代理与选型代理拆分 | `pcb_team plan` 已按角色拆：`critic-requirements` / `critic-layout` / `critic-routing`；手册/封装证据在 `pcb_gate P3/P5` | 下一步加 `critic-datasheet`（当前靠 P3/P5 证据门 + 人工） |

**A2 的硬约束**：桥 `/execute` 固定 30 s 超时，`autoRouting` 是长任务（900 s 上限），
所以「启动 + 轮询」是唯一可行链路，不能用一次同步调用。

---

## B. 原理图 / 布局 / 封装 / 布线 / SI-PI / 配套

等级说明：**error** = P6/P8 直接 fail，必须修；**warn** = 进评审清单，人工确认。

| 类别 | 条目 | 机器判据 | check id | 等级 |
|---|---|---|---|---|
| 原理图 | 调试配套：复位、BOOT、测试点 | 有 `SW*/KEY*/BTN*` 或 RESET/BOOT5 上的测试点；TP ≥ 3 | `debug_provision` | error |
| 原理图 | 调试/测试点规划 | 电源轨（VBAT_IN/5V/3V3/SERVO_V）各有点 | `power_test_points` | warn |
| 布局 | 无源同向成排 | 斜放（非 0/90°）≤ max(2, 8%)；水平/垂直占比不得互压过 25% | `passive_alignment` | error |
| 布局 | 焊盘/芯片返修间隙 | 阻容 courtyard 与 IC 本体间距 ≥ 0.2 mm | `repair_clearance` | error |
| 布局 | 功能分区（功率/模拟/数字） | 5 近邻纯度均值 ≥ 60%，混区器件 ≤ max(3, 18%)；接口按规则贴边，不计入纯度 | `functional_zones` | error |
| 布局 | 接口优先集中同侧 | 连接器分布 ≤ 2 个板边（>8 个接口时机械上做不到，降为 warn） | `connector_sides` | warn |
| 布局 | 板框圆角 | R ≥ 0.2 mm（推荐 ≥ 1 mm） | `rounded_outline` | error |
| 布局 | 功率铺铜散热 | 功率件有 ≥ 0.8 mm 宽铜或 GND 铺铜 | `thermal_copper` | error |
| 布局 | 对称电路 | 镜像对偏差 ≤ 2 mm（H 桥 Q1–Q6 / R20–R27） | `symmetric_layout` | warn |
| 封装 | 优先平台标准封装 | 本地标准库解析不到的「自制封装」≤ max(3, 5%) | `footprint_library` | warn |
| 布线 | 优先 45°，禁直角/锐角 | 90° 拐角占比 ≤ 25%，锐角 = 0 | `track_angle_style` | error |
| 布线 | 过孔载流 | 电源/电机网络过孔 drill ≥ 0.4 mm | `power_via_current` | error |
| 布线 | 过孔数量上限 | 每网络过孔数 ≤ netclass 上限 | `via_count`（DRC） | error |
| 布线 | 电源回路/去耦就近 | 旁路电容距 IC ≤ 5 mm | `power_loop` | warn |
| 分区 | GND 铺铜 | 存在 GND 焊盘时必须有 GND zone | `gnd_pour` | error |
| 分区 | 模拟/功率分离 | 模拟 IC 与功率器件中心距达标 | `analog_power_separation` | error |
| 配套 | 丝印避焊盘 | 丝印 bbox 与焊盘 bbox 不相交 | `silk_over_pad` | error |

**门控映射**

- P6（布局）：`place.json#design` 里 **error** 条目全部通过 + 重叠/板外/未放置/屏障为 0。
- P8（出图）：`design.json` error 全部通过 + DRC error=0 + 三份独立评审 pass。
- `pcb_drc` 会把上面 16 条按 `RULE_POLICY` 重定级后写 `checks/design.json`；
  面板「工程规范审计」逐条显示。

---

## C. 还不能自动判的（明确列人工项，不许假通过）

| 条目 | 为什么 | 现在怎么做 |
|---|---|---|
| 「必须真人拖拽微调」的布局审美 | 涉及结构/装配/经验 | 直画后在 EDA 里人工微调；`jlc-auto` 前先看 `checks/place.json` |
| 功率环路面积、地弹 | 需要场求解/实测 | 用 `analog_power_separation` + `power_loop` 近似拦截；关键板建议 SI/PI 仿真 |
| 过孔电流的精确温升 | 需要铜厚/叠层/热模型 | `power_via_current` 只按孔径门槛拦，评审时人工核 |
| datasheet 逐脚核对 | 需读原厂图 | P3/P5 证据门；`critic-datasheet` 子代理为下一步 |
| 结构干涉（外壳/线束） | 无 3D 结构输入 | 评审清单人工项 |

---

## D. 怎么用

```bash
# 1) 开关：默认嘉立创 / 切本地 KiCad / 禁用联调；用完回收标签页
python -m pcbforge eda config --backend jlc --auto-close
python -m pcbforge eda config --backend kicad --no-auto-close

# 2) 规范审计（16 条，按上面的等级）
python -m pcbforge drc <proj>          # 写 checks/design.json + checks/drc.json

# 3) 门控
python -m pcbforge gate <proj> P6
python -m pcbforge gate <proj> P8
```

工具侧（面板/Agent）：

```text
pcb_eda action=config backend=jlc auto_close=true
pcb_eda action=draw-pcb yes=true            # 摆器件+挂网络+板框（铜交给嘉立创）
pcb_eda action=jlc-auto yes=true            # 原生 45° 自动布线（启动）
pcb_eda action=jlc-auto-status              # 轮询 + save
pcb_eda action=drc                          # 嘉立创原生 DRC → checks/eda-drc.json
pcb_eda action=close                        # 关掉本工具打开的标签页
```

---

## E. 回归

- Python `python -m unittest discover -s python/tests`：**196 项**（含 `test_design_audit.py`
  规范条目 6 项、`test_settings.py` 开关/回收 5 项）。
- `node tests/plugin.test.mjs`、`node scripts/check.mjs`。
- 改规范阈值只动两处：`design_audit.RULE_POLICY`（等级）与对应 `_check_*`（判据）。


---

## F. 布局密度实测（2026-12-06，27 车 40×60 / 125 器件）

「整齐对称」不只是算法问题，先把真实数字摆出来：

| 项 | 数值 |
|---|---|
| 板框 | 38×58 = **2204 mm²** |
| 连接器 courtyard 合计 | 420 mm² |
| 安装孔禁布（4×R3.5） | 156 mm² |
| 电感投影禁布 | 44 mm² |
| **真实空格** | **≈1584 mm²（72%）** |
| 各功能块铺阵列需要（courtyard×1.45） | **≈1241 mm²** |
| 占用率 | **≈78%**（阵列式布局一般要 ≤70–75%） |

结论：78% 属于「很紧但理论可行」，失败的主因是**空间碎片化**——连接器贴在四条边上，
把可用面切成了 L 形；`pwr` 先拿走一个大方块后，`mcu/emi/io/usbc` 就找不到完整矩形。
所以需要的是**空格图上的矩形装箱（MAXRECTS/天际线）+ 容量反馈**，不是调间隙参数。

当前实现进度（都在 `grid_layout=True` 实验开关后面，默认关闭）：

- 空格图 `_free_grid()`（连接器/孔/禁布/板框全部标黑）+ 前缀和 O(1) 矩形判空；
- 两种分配器：`_allocate_regions_largest()`（最大空矩形）与
  `_allocate_regions_free()`（按目标尺寸扫描、离锚点最近优先）；
- `_pack_blocks_iterative()`：失败块按原因反馈（阵列放不下→加面积；分不到区域→缩目标），
  最多 3 轮，每轮前恢复现场；
- 第 2 轮实测：`pwr` 30 颗、`mcu` 15 颗或 `mot` 16 颗能整块铺进阵列，但 6 块无法同时成功。

要真做出来，需要工程侧先松一个约束（任选）：

1. **加大板框**到 45×65（面积 +25%，占用率降到 ~63%）；
2. **J4 改侧插/横放**（顶边进深 9.7 → 3.1 mm，少切一条带）；
3. **减件**：去掉备用 IO 测试点，或 0603 阻容换 0402。

在此之前默认仍是「货架 + 收尾 tidy」，`ok=true`、0 重叠、HPWL 不倒退。
