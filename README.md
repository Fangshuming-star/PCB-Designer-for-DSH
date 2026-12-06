# PCB Forge for DeepSeek Harness

> 在 DSH 里真正画 PCB 的插件：网表 → 自动布局 → A* 布线（策略可编排）→ 铺铜 → DRC/DFM → Gerber/KiCad/嘉立创导出 → 三评审 → 冻结出图。
> 21 个 `pcb_*` 工具 + `pcb-forge` 技能 + 随包分发的 Python 引擎，**本地运行、不联网、不依赖 KiCad/嘉立创客户端**。
> 图形化工作台：门控图 / 网络拓扑 / 器件-网络关系 / DRC 热力 / 策略雷达 / 优先级条形图（全部离线 SVG）。

[![CI](https://github.com/Fangshuming-star/PCB-Designer-for-DSH/actions/workflows/ci.yml/badge.svg)](https://github.com/Fangshuming-star/PCB-Designer-for-DSH/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![DSH](https://img.shields.io/badge/DSH-%E2%89%A5%200.2.2--rc.5-blue)](https://github.com/deepseek-ai/deepseek-harness)

---

## 它是什么

一个 **DSH 插件包（bundle）**：

- **Host 插件**：`lib/index.js` 用 `ctx.tools.register()` 注册 21 个工具，用 `ctx.skills.register()` 注册技能；
- **技能**：`skills/pcb-forge/SKILL.md` + 12 个角色提示词 + 4 篇流程文档；
- **引擎**：`python/pcbforge/`（约 1 万行纯 Python），工具调用 `python -m pcbforge <cmd>` 拿 JSON。

它不是「让模型写画板建议」，而是把画板拆成可执行、可检查、可复现的步骤：

| 阶段 | 做什么 | 产出 |
|---|---|---|
| P0/P1 | 需求 8 节 + 功能分块 + 接口闭合 | `spec.yaml`、`reports/plan.md` |
| P2/P3 | 选型契约 + 数据手册证据 | `parts.csv`、`datasheets/manifest.json` |
| P4/P5 | 网表导入 + 封装逐脚核对 | `netlist.json`、`reports/footprint-audit.md` |
| P6 | 聚类→分区→货架→力导向→去耦贴片→连接器贴边 | `board.json`、`checks/place.json` |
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
python -m unittest discover -s python/tests    # 175 项
node --test tests/                             # 插件 JS 侧
node scripts/check.mjs                         # 打包自检
```

## 工具

`pcb_status` `pcb_init` `pcb_demo` `pcb_plan` `pcb_select` `pcb_netlist` `pcb_board`
`pcb_place` `pcb_route` `pcb_pour` `pcb_drc` `pcb_render` `pcb_export` `pcb_review`
`pcb_gate` `pcb_report` `pcb_gateway` `pcb_eda` `pcb_team` `pcb_rulebook`

每个工具都是**固定动作**，不提供任意 shell / 任意 Python 执行入口；超时与输出上限内建；
失败返回 `{ ok:false, error }`，不会把异常抛给会话。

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
├── lib/index.js            # Host 插件：18 工具 + 技能 + 面板路由
├── client.js               # 左侧导航「PCB Forge」图形化工作台
├── python/pcbforge/        # 引擎（布局/布线/策略/DRC/铺铜/导出/门控/评审）
├── python/tests/           # 175 项 Python 单测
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
`python -m unittest discover -s python/tests`、`node --test tests/`、`node scripts/check.mjs`。

## 许可

MIT，见 [LICENSE](LICENSE)。
