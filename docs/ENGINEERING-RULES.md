# PCB 工程规范（工具流程 + 设计规则）

> 本文件把用户反馈的两类问题固化成可执行检查；对应 `pcbforge.design_audit`、
> `pcb_team` 规划/评审、P6/P8 门控。不是“建议”，是评审清单。

## 一、工具/AI 流程规则

| # | 规则 | 落地 |
|---|---|---|
| T1 | 默认**不自动打开**嘉立创；只有用户明确选择才走 JLC。可切换 KiCad / Gerber / Altium 工作流 | `PCB_FORGE_EDA_BACKEND=auto|jlc|none`；SKILL 规定未点名 EDA 时只产出 KiCad/Gerber，不调用 `pcb_eda`/`pcb_gateway` |
| T2 | AI 布局/布线不能黑盒一次性输出；要能看中间结果、能手动干预 | 每阶段写 `checks/place.json`/`route-progress.json` + `pcb_render`；用户可随时改坐标后重跑；评审看证据，不看“AI 说好了” |
| T3 | 浏览器/EDA 页面用完自动关闭，不常驻 | SKILL 强制：截图/检查后关闭 tab；不在后台留多个工程页面 |
| T4 | 手册收集/核对独立子代理，总 AI 只做选型 | `pcb_team` 新增 `datasheet` 规划审查角色；`datasheet-analyst.md` 只核 mpn/封装/脚序/推荐布局，不参与选型 |
| T5 | 主 AI 不自评自过；三独立评审必须不同 reviewer | `pcb_team review` + `review.merge` fail-closed |

## 二、原理图规则

| # | 规则 | 检查 |
|---|---|---|
| S1 | 按功能模块划分：电源、模拟采样、数字主控、驱动功率、接口 | `spec.yaml functions` + `interfaces` |
| S2 | 原理图阶段预留复位、BOOT/下载选择、功能测试按键 | `design_audit.debug_provision` |
| S3 | 关键信号/电源轨预留测试点（TP） | `design_audit.debug_provision` 的 TP 计数 |
| S4 | 通用器件优先平台成熟标准封装；异形才自制 | `parts_contract` + `footprint_mismatch`；评审逐项 |
| S5 | 选型四件套：mpn + footprint + datasheet + value | P2 `parts_contract` |

## 三、布局规则

| # | 规则 | 机器检查 |
|---|---|---|
| L1 | 功率区/模拟区/数字区/接口区分开；模拟远离开关电源与数字总线 | `analog_power_separation`；`pcb_team` layout critic |
| L2 | 多路对称电路（H 桥、差分采集）尽量镜像/对称 | `symmetric_layout` |
| L3 | 无源阻容同向、成排对齐 | `passive_alignment` |
| L4 | 焊盘与 IC 本体留返修间隙（烙铁可下、回流不桥连） | `repair_clearance`；P6 gap |
| L5 | 对外接口集中排布、贴边、朝外 | `connector_sides` + `connector_edges` |
| L6 | 板框默认圆角（R≥1 mm） | `rounded_outline`；`pcb_board` 默认 R=1.0 |
| L7 | 功率器件集中，预留铺铜散热 | `thermal_copper` |
| L8 | 丝印不压焊盘、位号清晰 | DRC `silk_over_pad` / `silk_min_width` |
| L9 | 大器件不得横穿板中央形成布线屏障 | `layout_audit.barriers` + P6 fail |
| L10 | 去耦电容贴电源脚（≤2 mm），电源回路短 | `power_loop` + DRC `decoupling_distance` |

## 四、布线/过孔规则

| # | 规则 | 机器检查 |
|---|---|---|
| R1 | 优先 45° 拐角，禁锐角；高速必要时圆弧 | DRC `acute_angle`；router 默认 45° |
| R2 | 优先同层连通，减少不必要过孔 | DRC `via_count`；route 策略 `via_min` |
| R3 | 大电流过孔按载流选孔径/并联数量 | `power_via_current`；DRC `annular_ring` |
| R4 | 电源回路短、粗；去耦地端就近过孔 | `power_loop`/`decoupling_distance` |
| R5 | 模拟/差分远离功率、开关节点 | `analog_power_separation`；DRC clearance |
| R6 | 换层处补回流地孔；参考面连续 | DRC `return_via` / `reference_plane` |

## 五、封装库规则

1. 通用阻容/芯片/连接器优先嘉立创等平台已验证封装。
2. 自制封装只用于异形/非标；必须对照 datasheet 核焊盘、间距、阻焊开窗。
3. 符号脚数 = 封装焊盘数 = 手册脚数；P5 fail-closed。

## 六、可生产/可调试规则

1. 测试点、复位、BOOT、电源轨、时钟、关键采样点。
2. 维修空间：功率/连接器/大器件周围不放密集小件。
3. 功率回路铺铜、散热、载流；Mark 点 ≥2。
4. 丝印、位号、极性、二维码/学校队伍年份。

## 七、AI 评审要求

- `pcb_team action=plan`：4 个规划审查（requirements / layout / routing / datasheet）。
- `pcb_team action=review`：3 个独立评审（PCB / 制造 / 项目），不同 reviewer。
- 任何 `error` 不进下一阶段；warn 必须在报告里解释，不许静默。
- 主 AI 只集成/修复，不代填评审。

## 八、机器证据位置

| 证据 | 文件 |
|---|---|
| 工程规范审计 | `checks/design.json` |
| 布局审计 | `checks/place.json`（`barriers`/`routing`/`design`） |
| DRC/DFM | `checks/drc.json` / `checks/dfm.json` |
| 团队规划 | `reviews/team-plan.json` |
| 三评审 | `reviews/{pcb,manufacturing,project}.json` + `reviews/merged.json` |
