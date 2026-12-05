# PCB Forge for DeepSeek Harness

> 在 DSH 里真正画 PCB 的插件：网表 → 自动布局 → A* 布线 → 铺铜 → DRC/DFM → Gerber/KiCad/嘉立创导出 → 三评审 → 冻结出图。
> 17 个 `pcb_*` 工具 + `pcb-forge` 技能 + 随包分发的 Python 引擎，**本地运行、不联网、不依赖 KiCad/嘉立创客户端**。

[![CI](https://github.com/Fangshuming-star/PCB-Designer-for-DSH/actions/workflows/ci.yml/badge.svg)](https://github.com/Fangshuming-star/PCB-Designer-for-DSH/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![DSH](https://img.shields.io/badge/DSH-%E2%89%A5%200.2.2--rc.5-blue)](https://github.com/deepseek-ai/deepseek-harness)

---

## 它是什么

一个 **DSH 插件包（bundle）**：

- **Host 插件**：`lib/index.js` 用 `ctx.tools.register()` 注册 17 个工具，用 `ctx.skills.register()` 注册技能；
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
dsh plugin --profile desktop add ./dsh-pcb-forge-1.0.0.tgz
```

装完在 **Plugins** 里应看到 **PCB Forge**；新会话里工具列表出现 `pcb_*`，技能列表出现 `pcb-forge`。

## 快速验证

对模型说：

> 跑一下 pcb_demo

它会在 `examples/demo-buck/` 生成一块 50×35 mm 双面板并跑通 P0→P9：10 个网络全部布通、
DRC 0 error、导出 KiCad + Gerber + BOM/CPL、渲染三视图、生成 SHA-256 发行清单。

想自己核对引擎（不经过模型）：

```bash
python -m unittest discover -s python/tests    # 103 项
node --test tests/                             # 插件 JS 侧
node scripts/check.mjs                         # 打包自检
```

## 工具

`pcb_status` `pcb_init` `pcb_demo` `pcb_plan` `pcb_select` `pcb_netlist` `pcb_board`
`pcb_place` `pcb_route` `pcb_pour` `pcb_drc` `pcb_render` `pcb_export` `pcb_review`
`pcb_gate` `pcb_report` `pcb_rulebook`

每个工具都是**固定动作**，不提供任意 shell / 任意 Python 执行入口；超时与输出上限内建；
失败返回 `{ ok:false, error }`，不会把异常抛给会话。

## 依赖

- **Python 3.10+**（随包分发引擎；Pillow 可选，只影响 PNG 渲染）
- 解释器查找：`PCB_FORGE_PYTHON` → `python` → `py -3` → `python3`
- 不需要 KiCad / 嘉立创客户端；只有真实 EDA 操作（bridge）才需要桌面版 + Run API Gateway

## 目录

```
dsh-pcb-forge/
├── plugin/index.mjs        # cordis 入口（薄壳）
├── lib/index.js            # Host 插件：17 工具 + 技能注册
├── python/pcbforge/        # 引擎（布局/布线/DRC/铺铜/导出/门控/评审）
├── python/tests/           # 103 项 Python 单测
├── skills/pcb-forge/       # SKILL.md + prompts/ + docs/
├── locale/{en,zh}.json     # 插件标题/描述
├── docs/DETAIL.md          # 插件详情页
├── icon.svg                # 原始图标
├── cordis.patch.yml        # bundle 行
└── scripts/ tests/         # JS 自检与测试
```

## 发布

- GitHub：<https://github.com/Fangshuming-star/PCB-Designer-for-DSH>
- 插件市场：dshmarket 的目录来自 [awesome-dsh-plugin](https://github.com/awesome-dsh-plugin/awesome-dsh-plugin)，
  提交只需在那边加一个 YAML；完整步骤与已备好的条目见 [提交插件市场.md](提交插件市场.md)。
- 自托管索引（不用审核，立刻可搜）：`market/index.json`，在 Plugins → Discover → Index sources 添加其 raw 地址。

## 右侧栏面板（v1.1）

装好插件并刷新页面后，**右侧栏**会出现一个 **PCB** tab：

- 板子渲染图（顶面 / 底面 / 合成）
- 指标卡：器件、网络、走线、过孔、DRC error/warn
- P0–P9 门控色块（绿=过、红=失败、橙=阻塞、灰=未跑）
- DRC 问题列表（规则名 + 手册章号 + 修法）
- P0→P9 规划图（Host 生成的 SVG；也可 `python -m pcbforge graph <工程>` 单独出图）
- AI 最近动作（每次 `pcb_*` 调用的时间/耗时/成败）——来自 `<工程>/.pcbforge/actions.jsonl`
- 按钮：刷新、跑 DRC

面板会自动跟随**最近一次** `pcb_*` 操作过的工程，不用手填路径。
设计细节见 [docs/UI-PLAN.md](docs/UI-PLAN.md)。

## 已知边界（诚实清单）

1. **P3 需要联网**抓原厂数据手册；离线时该门保持 blocked（fail-closed）。
2. **原生 `.epcb` 是 beta**：按官方 V3 规范生成并自检，未在桌面版 EDA 实测；发板用 KiCad/Gerber。
3. **内置手册不随包分发**（版权/体积）：解压 943 页手册后设 `PCB_FORGE_RULEBOOK` 指向它。
4. **0.5 mm 间距**只做降宽逃逸，无 fanout/盘中孔；盲埋孔只建模不自动布。
5. **自动布线**顺序 + 有限 rip-up，不保证最优。
6. **三评审**由人签字，插件只生成清单与合并判定。

## 贡献

见 `CONTRIBUTING.md`（开发环境、跑测试、打包、发版）。提交前请跑：
`python -m unittest discover -s python/tests`、`node --test tests/`、`node scripts/check.mjs`。

## 许可

MIT，见 [LICENSE](LICENSE)。
