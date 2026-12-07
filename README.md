# PCB Forge for DeepSeek Harness

> 在 DSH 里真正画 PCB 的插件：网表 → 设计 IR → 可解释模块分区 → 两级布局（块间 floorplan + 块内模板）→ A* 布线（策略可编排）→ 铺铜 → DRC/DFM → 量化指标基线 → Gerber/KiCad/嘉立创导出 → 三评审 → 冻结出图。
> **28 个** `pcb_*` 工具 + `pcb-forge` 技能 + 随包分发的 Python 引擎，**本地运行、不联网、不依赖 KiCad/嘉立创客户端**；
> 需要驱动嘉立创EDA专业版时有两条官方通道（扩展 bridge / 桌面客户端内置 CLI）。
> 图形化工作台：首屏 GitHub 风格动作热力图 + 门控图 / 网络拓扑 / 器件-网络关系 / DRC 热力 / 策略雷达 / 优先级条形图（全部离线 SVG）。

[![CI](https://github.com/Fangshuming-star/PCB-Designer-for-DSH/actions/workflows/ci.yml/badge.svg)](https://github.com/Fangshuming-star/PCB-Designer-for-DSH/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![DSH](https://img.shields.io/badge/DSH-%E2%89%A5%200.2.2--rc.5-blue)](https://github.com/deepseek-ai/deepseek-harness)

---

## 它是什么

一个 **DSH 插件包（bundle）**：

- **Host 插件**：`lib/index.js` 用 `ctx.tools.register()` 注册 28 个工具，用 `ctx.skills.register()` 注册技能；
- **技能**：`skills/pcb-forge/SKILL.md` + 12 个角色提示词 + 4 篇流程文档；
- **引擎**：`python/pcbforge/`（约 1 万行纯 Python），工具调用 `python -m pcbforge <cmd>` 拿 JSON。

它不是「让模型写画板建议」，而是把画板拆成可执行、可检查、可复现的步骤：

| 阶段 | 做什么 | 产出 |
|---|---|---|
| P0/P1 | 需求 8 节 + 功能分块 + 接口闭合 | `spec.yaml`、`reports/plan.md` |
| P2/P3 | 选型契约 + 数据手册证据 | `parts.csv`、`datasheets/manifest.json` |
| P4/P5 | 网表导入 + 封装逐脚核对 | `netlist.json`、`reports/footprint-audit.md` |
| P6 | 可解释分区 → 块间 floorplan → 块内模板布局（或单步严格 place）；去耦贴片、连接器贴边 | `board.json`、`checks/{modules,floorplan,intra,place}.json`、`reports/modules.md` |
| P7 | 距离场 + A* + rip-up + 降宽 + 孔距 | `checks/route.json` |
| — | GND 铺铜 + 缝合孔 | `checks/pour.json` |
| P8 | 76 条 DRC/DFM + 三视图 + 三评审 | `checks/drc.json`、`renders/`、`reviews/` |
| P9 | KiCad / epcb / Gerber / BOM+CPL + SHA-256 | `export/`、`release/SHA256-files.json` |

## 安装

### 方式 A：插件市场 / 本地目录

在 DSH 的 **Plugins → Add plugin** 里选择本目录（或安装打包好的 tarball）。
`plugin_manager` 的 `install_bundle` 也接受这个目录的绝对路径。

### 方式 B：命令行

```bash
dsh plugin --profile desktop add ./dsh-pcb-forge        # 本地目录
dsh plugin --profile desktop add ./dsh-pcb-forge-1.4.0.tgz
```

装完在 **Plugins** 里应看到 **PCB Forge**；新会话里工具列表出现 `pcb_*`，技能列表出现 `pcb-forge`。

## 快速验证

对模型说：

> 跑一下 pcb_demo

它会在 `examples/demo-buck/` 生成一块 50×35 mm 双面板并跑通 P0→P9：10 个网络全部布通、
DRC 0 error、导出 KiCad + Gerber + BOM/CPL、渲染三视图、生成 SHA-256 发行清单。

想自己核对引擎（不经过模型）：

```bash
cd python && python3 -m unittest discover -s tests    # Python 单测（296 项）
node --test tests/*.test.mjs                           # 插件 JS 侧
node scripts/check.mjs                                 # 打包自检
```

> Node 24 起 `node --test tests/` 不再接受目录参数，用 `tests/*.test.mjs` 或 `npm test`。

## 工具

`pcb_status` `pcb_init` `pcb_demo` `pcb_plan` `pcb_select` `pcb_netlist` `pcb_board`
`pcb_ir` `pcb_modules` `pcb_floorplan` `pcb_intra` `pcb_reuse` `pcb_place` `pcb_metrics`
`pcb_route` `pcb_pour` `pcb_drc` `pcb_render` `pcb_export` `pcb_review` `pcb_gate`
`pcb_report` `pcb_team` `pcb_edit` `pcb_rulebook` `pcb_gateway` `pcb_eda` `pcb_edacli`

每个工具都是**固定动作**，不提供任意 shell / 任意 Python 执行入口；超时与输出上限内建；
失败返回 `{ ok:false, error }`，不会把异常抛给会话。

### 1.6.0 新增的 7 个工具

| 工具 | 作用 | 默认是否写盘 |
|---|---|---|
| `pcb_ir` | 设计 IR：`export` / `validate` / `diff`（`design-ir.json`，可读可 diff 的投影） | 只读（`apply` 才回写） |
| `pcb_modules` | 可解释功能分区：块 + role + members + ports + reasons + confidence | 只读（`apply`） |
| `pcb_floorplan` | 块间 floorplan：功能块当宏单元，输出 HPWL / 利用率 / 越界 | 只读（`apply` / `record`） |
| `pcb_intra` | 块内布局：10 类电路模板优先 + SA 兜底 | 只读（`apply`） |
| `pcb_reuse` | 布局复用库：`list` / `search` / `save` / `apply`（子图同构 + 属性过滤） | 只读（`save` / `apply`） |
| `pcb_metrics` | 量化指标：HPWL / 面积 / DRC / 布线完成率 + 基线对比 | 只读（`save_baseline`） |
| `pcb_edacli` | 嘉立创EDA专业版官方 CLI 通道（`lceda-pro` / `easyeda-pro`） | headless + dry-run（`yes`） |

- `pcb_place hier=true` 等价于 `pcb_modules → pcb_floorplan → pcb_intra` 串行两级布局；**不传 `hier` 时行为与 1.5.2 完全一致**。
- 三条宿主通道别混：`pcb_eda` / `pcb_gateway` = EDA 内扩展 + 本机 bridge；`pcb_edacli` = 桌面客户端内置 CLI（不需要扩展）。
- 调用提速：取消禁用 `.pyc` + 首次调用后台预热 `compileall`，本机 `status` 537.8 → 251.4 ms（−53%），
  详见 [docs/TUNING-1.6.0.md](docs/TUNING-1.6.0.md)。

## 依赖

- **Python 3.10+**（随包分发引擎；Pillow 可选，只影响 PNG 渲染）
- 解释器查找：`PCB_FORGE_PYTHON` → `python` → `py -3` → `python3`
- 不需要 KiCad / 嘉立创客户端；只有真实 EDA 操作（`pcb_gateway` / `pcb_eda`）才需要桌面版 + Run API Gateway。
  `pcb_gateway` 会自动查找并拉起 `bridge-server.mjs`；`pcb_eda` 默认只读/dry-run，写入只进新工程。
  细节、失败诊断与当前版本缺失的 API 见 [docs/EDA.md](docs/EDA.md)；布局判据见 [docs/LAYOUT.md](docs/LAYOUT.md)；工程规范见 [docs/ENGINEERING-RULES.md](docs/ENGINEERING-RULES.md)。

## 目录

```
dsh-pcb-forge/
├── plugin/index.mjs        # cordis 入口（薄壳）
├── lib/index.js            # Host 插件：28 工具 + 技能 + 面板路由
├── client.js               # 左侧导航「PCB Forge」图形化工作台
├── python/pcbforge/        # 引擎（布局/布线/策略/DRC/铺铜/导出/门控/评审）
├── python/tests/           # 196 项 Python 单测
├── skills/pcb-forge/       # SKILL.md + prompts/ + docs/
├── locale/{en,zh}.json     # 插件标题/描述
├── docs/DETAIL.md          # 插件详情页
├── docs/ROUTE-POLICY.md    # 布线策略规范（v1.4）
├── docs/GRAPHICS.md        # 面板图形化手法与 PDF 对应关系
├── icon.svg                # 原始图标
├── cordis.patch.yml        # bundle 行
└── scripts/ tests/         # JS 自检与测试
```

## 发布

- GitHub：<https://github.com/Fangshuming-star/PCB-Designer-for-DSH>
- 插件市场：dshmarket 的目录来自 [awesome-dsh-plugin](https://github.com/awesome-dsh-plugin/awesome-dsh-plugin)，
  提交只需在那边加一个 YAML；完整步骤与已备好的条目见 [提交插件市场.md](提交插件市场.md)。
- 自托管索引（不用审核，立刻可搜）：`market/index.json`，在 Plugins → Discover → Index sources 添加其 raw 地址。

## 左侧导航「PCB Forge」工作台（v1.4）

装好插件并重启 DSH 后，左侧导航出现 **PCB Forge**，点进去是整页工作台：

- **总览**：板图三视图（顶/底/合成）、指标卡、P0–P9 门控图、阶段规划图；
  没有 `renders/` 时显示「先跑 pcb_render」空态，不再出现 broken image。
- **网络拓扑**：器件按真实坐标落位，前 30 条网络按策略优先级连线，颜色=布线类别。
- **关系**：器件-网络邻接矩阵，看连接枢纽与跨器件网络。
- **DRC 热力**：4 mm 网格热力 + 问题点，未跑 DRC 有独立空态。
- **布线策略**：方法勾选（astar/ripup/neckdown/diffpair/length_first/via_min）、
  六轴滑条（via/length/layer/congestion/cross_talk/thermal）、网络顺序与器件摆放顺序
  拖拽；保存后写回 `board.json.route.policy`，下一次 `pcb_route` 生效。
- **AI 动作**：每次 `pcb_*` 调用的时间/耗时/成败，来自 `<工程>/.pcbforge/actions.jsonl`。
- **布线进度**：`checks/route-progress.json` 实时显示 done/total、当前网络、ETA；
  运行中可取消，暂停后可续跑；`pcb_route` 工具默认分段自动续跑。

图全部由 Host 侧 Python 生成自包含 SVG，离线、可复现。设计细节见
[docs/ROUTE-POLICY.md](docs/ROUTE-POLICY.md) 与 [docs/GRAPHICS.md](docs/GRAPHICS.md)。

## 布线策略（v1.4 重点）

`board.json` 里新增 `route.policy`：

```json
{
  "methods": ["astar", "ripup", "neckdown", "via_min"],
  "weights": {"via": 4, "length": 3, "layer": 2, "congestion": 2, "cross_talk": 1, "thermal": 1},
  "order": {
    "place": ["power", "high_speed", "analog", "digital", "io"],
    "nets": ["diffpair", "clock", "power", "high_current", "analog", "gpio"]
  }
}
```

每个网络按 `priority = class_base + Σ(weight·feature)` 排队，类别车道决定先后；
面板可编辑，CLI 可覆盖：

```bash
python -m pcbforge policy <工程> get|score
python -m pcbforge policy <工程> set --file policy.json
python -m pcbforge route <工程> --policy policy.json
python -m pcbforge route <工程> --time-budget 240 --resume
```

## 已知边界（诚实清单）

1. **P3 需要联网**抓原厂数据手册；离线时该门保持 blocked（fail-closed）。
2. **原生 `.epcb` 是 beta**：按官方 V3 规范生成并自检，未在桌面版 EDA 实测；发板用 KiCad/Gerber。
3. **内置手册不随包分发**（版权/体积）：解压 943 页手册后设 `PCB_FORGE_RULEBOOK` 指向它。
4. **0.5 mm 间距**只做降宽逃逸，无 fanout/盘中孔；盲埋孔只建模不自动布。
5. **自动布线**是顺序布线 + 有限 rip-up；策略能调顺序/权重/方法，但不保证最优，也不做 BGA fanout。
6. **三评审**由人签字，插件只生成清单与合并判定。
7. **策略雷达/优先级**是决策辅助，不替代 DRC/DFM 的硬判据；分数可核，但权重仍需按板级经验调。

## 贡献

见 `CONTRIBUTING.md`（开发环境、跑测试、打包、发版）。提交前请跑：
`cd python && python3 -m unittest discover -s tests`、`node --test tests/*.test.mjs`、`node scripts/check.mjs`。

## 许可

MIT，见 [LICENSE](LICENSE)。
