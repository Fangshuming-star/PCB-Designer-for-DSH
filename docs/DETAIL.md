# PCB Forge

把 DeepSeek Harness 变成一台真正能画板的 PCB 工作站：从网表到可投产 Gerber，
中间每一步都是**可执行、可检查、可复现**的，而不是一段提示词。

## 它解决什么问题

普通代码助手能写「PCB 设计建议」，但画不出一块能发板的板子。PCB Forge 把画板拆成
以下确定性步骤，每一步都有产出物与门控：

1. **需求与分块（P0/P1）**：`spec.yaml` 八节需求 + 功能块（输入/输出/关键器件/供电）+ 接口闭合校验。
2. **选中与手册（P2/P3）**：`parts.csv` 的 atomic-parts 契约（mpn/footprint/datasheet/value），
   数据手册证据清单（离线时如实 blocked，不假装通过）。
3. **网表导入（P4）**：KiCad `.net`、嘉立创 `.enet`、CSV、`design.json` 统一成一份 `netlist.json`，
   校验短路、单引脚网络、封装缺脚。
4. **封装核对（P5）**：网表引脚 ↔ 封装焊盘逐脚核对，pin1 方向与固定脚。
5. **自动布局（P6）**：连通性聚类 → treemap 分区 → 货架 → 力导向（改进门只接受不变差）→
   去耦电容贴电源脚 → 连接器贴边 → 方向/交换优化。
6. **自动布线（P7）**：两趟倒角距离场 + 八方向 A* + 换层代价 + rip-up 拆线重布 + 45° 后处理
   （逐段复核间距）+ 细间距降宽 + 孔到孔检查。v1.4 起由 `board.json.route.policy` 驱动：
   方法组合（astar/ripup/neckdown/diffpair/length_first/via_min）、六轴权重、网络与器件顺序；
   支持时间预算、分段续跑与取消。
7. **铺铜**：GND 铜皮栅格填充（边界跟踪 + Douglas-Peucker + 孤岛删除）+ 缝合过孔。
8. **检查（P8）**：76 条规则（板级/布局/几何/差分/等长/铜面/一致性/DFM），每条带手册章号与修法；
   渲染 front/back/composite 三视图并做图片有效性检查。
9. **三评审（P8）**：PCB / 可制造性 / 项目总体三份清单（40/35/30 项），必须三个不同评审人，
   fail-closed；脚本有 error 时评审不可能通过。
10. **冻结出图（P9）**：KiCad `.kicad_pcb`（嘉立创EDA 可直接导入）、原生 `.epcb`（beta）、
    Gerber RS-274X + Excellon、BOM + 贴片坐标，全部写完回读校验，并生成 SHA-256 发行清单。

## 28 个工具

| 工具 | 作用 |
|---|---|
| `pcb_status` | 阶段、门控、统计 |
| `pcb_init` | 建工程（spec/parts 模板） |
| `pcb_demo` | 跑通示例（自检环境） |
| `pcb_plan` | P0/P1 需求与分块 |
| `pcb_select` | P2 选型契约 + BOM |
| `pcb_netlist` | 导入网表（四种来源） |
| `pcb_board` | 生成 board.json（叠层/板框/器件） |
| `pcb_ir` | 设计 IR（export/validate/diff，可 diff 的投影） |
| `pcb_modules` | 可解释功能分区（块 + role + reasons） |
| `pcb_floorplan` | 块间 floorplan（宏单元 + HPWL/利用率） |
| `pcb_intra` | 块内布局（模板优先 + SA 兜底） |
| `pcb_reuse` | 布局复用库（list/search/save/apply） |
| `pcb_place` | 自动布局（`hier:true` = 两级布局） |
| `pcb_metrics` | HPWL/面积/DRC/布线完成率 + 基线对比 |
| `pcb_route` | 自动布线（策略/分段/可续跑） |
| `pcb_pour` | 铺铜 + 缝合孔 |
| `pcb_drc` | DRC + DFM + 报告 |
| `pcb_render` | 三视图渲染 + 有效性检查 |
| `pcb_export` | KiCad / epcb / Gerber / BOM+CPL |
| `pcb_review` | 三评审（init/merge/checklist） |
| `pcb_team` | 多子智能体：plan / review / status |
| `pcb_edit` | 人工微调（move/rotate/lock/unlock/list） |
| `pcb_gate` | P0–P9 门控 |
| `pcb_report` | 重新生成人读报告 |
| `pcb_gateway` | 嘉立创EDA 扩展 bridge 联调（前提检查） |
| `pcb_eda` | 嘉立创EDA 扩展 API：落图 / 直画 / 截图 |
| `pcb_edacli` | 嘉立创EDA专业版**官方 CLI** 通道（lceda-pro/easyeda-pro） |
| `pcb_rulebook` | 手册检索/整章/签收 |

所有工具只做**固定动作**，不提供任意 shell 或任意 Python 执行入口。

## 使用方式

插件装好后，直接对模型说：

> 帮我画一块 5V 输入、LDO 转 3V3、ESP32-C3 主控、I2C/UART 排针的板，50×35 mm，双面板。

模型会按技能里的 P0–P9 流程依次调用 `pcb_init → pcb_plan → pcb_select → pcb_netlist →
pcb_board → pcb_place → pcb_route → pcb_pour → pcb_drc → pcb_render → pcb_export`，
并在 P8 停下来让你安排评审；最后 `freeze` 出 SHA-256 清单。

想先验证环境是否可用：让它调用 `pcb_demo`（约 15–30 秒，产出示例板 + Gerber + 报告）。

## 图形化工作台

插件在 DSH 左侧导航注册 **PCB Forge** 整页：

- 总览：板图三视图、指标卡、P0–P9 门控图、阶段规划图（无 renders 时显示「先跑 pcb_render」空态）；
- 网络拓扑：器件按真实坐标落位，前 30 条网络按策略优先级连线；
- 关系：器件-网络邻接矩阵；
- DRC 热力：4 mm 网格热力 + 问题点；
- 布线策略：方法勾选、六轴滑条、网络/器件顺序拖拽，保存到 `board.json.route.policy`；
- AI 动作：`pcb_*` 调用时间线；
- 布线进度：done/total、当前网络、ETA，可取消/续跑。

所有图都是 Host 侧 Python 生成的自包含 SVG，离线可复现；图形化手法与手册的对应关系见
`docs/GRAPHICS.md`，策略规范见 `docs/ROUTE-POLICY.md`。

## 依赖

- **Python 3.10+**（引擎随包分发，不需要 `pip install` 任何东西；渲染 PNG 需要 Pillow，可选）。
- 解释器查找顺序：环境变量 `PCB_FORGE_PYTHON` → `python` → `py -3` → `python3`。
- 不需要 KiCad、不需要嘉立创客户端；只有在真实 EDA 里操作（bridge）才需要桌面版 + Run API Gateway。

## 已知边界（不粉饰）

1. **P3 数据手册**需要联网访问原厂站点；离线时该门保持 blocked，这是 fail-closed 的本意。
2. **原生 `.epcb` 是 beta**：按官方 V3 规范生成并自检，未在桌面版 EDA 实测；发板请用 KiCad 文件或 Gerber。
3. **内置手册不随包分发**（版权与体积原因）：把 943 页手册解压到任意目录，设置
   `PCB_FORGE_RULEBOOK` 指向它即可启用 `pcb_rulebook`。
4. **0.5 mm 间距器件**支持降宽逃逸，但没有 fanout/盘中孔；盲埋孔只建模不自动布。
5. **自动布线**是顺序 + 有限 rip-up，不保证最优；稠密板可能需要人调顺序或手动改线。
6. **三评审**由人来签字；插件只负责生成清单与合并判定。

## 数据与隐私

- 引擎完全在本地运行，不联网、不上传工程；
- 所有产物写在工程目录（`checks/`、`reports/`、`renders/`、`export/`、`release/`）；
- 插件不写入 DSH profile 以外的任何位置。

## 许可

MIT。内置 Python 引擎与文档同源，见仓库根目录 `LICENSE`。
