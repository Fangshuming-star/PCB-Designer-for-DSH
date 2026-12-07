---
name: pcb-forge
description: 在嘉立创EDA专业版（EasyEDA Pro）生态里从需求走到可投产 Gerber 的 PCB 自动绘制智能体：需求分块 → 选型契约 → 数据手册 → 原理图/网表 → 封装核对 → 设计 IR → 可解释模块分区 → 两级布局（块间 floorplan + 块内模板）→ 布局复用 → 自动布线（A*+rip-up+细间距降宽）→ GND 铺铜/缝合孔 → DRC/DFM → 量化指标基线对比 → 三评审 → 冻结出图（KiCad / EasyEDA / Gerber / BOM+CPL）。用户要在嘉立创EDA 里画原理图/PCB、把网表落图、做布局布线、查 DRC/DFM、出 Gerber、要求「按规则手册严格检查」，或要求模块化分区/可解释布局/复用历史布局/量化对比时用。含 JLC 原理图落图 + JLC 原生 PCB 直画、官方桌面客户端 CLI 通道（lceda-pro / easyeda-pro）、P0–P9 门控、多子智能体任务树、工程规范审计、28 个 pcb_* 工具、12 个角色提示词与图形化工作台。
whenToUse: 用户要画/改 PCB、做布局布线、出 Gerber/BOM、查 DRC/DFM；或在嘉立创EDA 上把原理图变成板；或要求按《PCB Layout 设计规则手册》逐条检查、要三评审证据、要可复现的冻结包；或要求「模块化分区/可解释布局/两级布局」「复用历史布局/参考设计块」「量化对比 HPWL/面积/布线完成率/DRC」「用官方 CLI 驱动嘉立创EDA专业版」时用。不用于纯 KiCad 原生工程（那走 kicad 技能）；原理图/PCB 都在嘉立创 EDA 时优先用本技能。
---

# pcb-forge —— PCB 自动绘制智能体

本技能是一套**可执行、可验证、可复现**的画板流程，不是建议清单。
所有阶段都有产出物与门控，门控由 `python -m pcbforge` 自动判定（fail-closed）。

## 0. 在 DSH 里怎么用（插件版）

本技能随 **dsh-pcb-forge** 插件一起分发，插件已注册 **28 个** `pcb_*` 工具（1.5.2 的 21 个 + 1.6.0 新增 7 个），
直接调用即可，**不需要**你在终端里敲 `python -m pcbforge`：

| 工具 | 作用 |
|---|---|
| `pcb_status` | 阶段 / P0–P9 门控 / 统计 |
| `pcb_init` | 建工程（spec/parts 模板） |
| `pcb_demo` | 跑通示例（自检环境，约 15–30 秒） |
| `pcb_plan` | P0/P1 需求与分块 |
| `pcb_select` | P2 选型契约 + BOM |
| `pcb_netlist` | 导入网表（KiCad `.net` / 立创 `.enet` / CSV / design.json） |
| `pcb_board` | 生成 board.json（叠层/板框/器件） |
| `pcb_ir` | **设计 IR**：export / validate / diff（可读可 diff 的投影，真源仍是 board.json） |
| `pcb_modules` | **可解释功能分区**：块 + 角色 + 成员 + 端口 + 理由 + 置信度 |
| `pcb_floorplan` | **块间 floorplan**：把功能块当宏单元摆位（板框/禁布/贴边约束） |
| `pcb_intra` | **块内布局**：10 类电路模板优先，模板不命中用 SA 兜底 |
| `pcb_reuse` | **布局复用库**：list / search / save / apply（子图同构 + 属性过滤） |
| `pcb_place` | 自动布局；`hier:true` = modules → floorplan → intra 两级布局（默认仍单步 place） |
| `pcb_metrics` | **量化指标**：HPWL / 面积利用率 / DRC / 布线完成率 + 基线对比 |
| `pcb_route` | 自动布线（A* + rip-up + 细间距降宽） |
| `pcb_pour` | GND 铺铜 + 缝合孔 |
| `pcb_drc` | DRC + DFM + 报告 |
| `pcb_render` | 三视图 SVG/PNG + 有效性检查 |
| `pcb_export` | KiCad / epcb / Gerber / BOM+CPL |
| `pcb_review` | 三评审（init / merge / checklist） |
| `pcb_team` | **多子智能体**：plan 规划审查 / review 三独立评审 / status |
| `pcb_edit` | 人工微调：move/rotate/lock/unlock/list（移动后清旧铜） |
| `pcb_gate` | P0–P9 门控 |
| `pcb_rulebook` | 手册检索 / 整章 / 签收（需 `PCB_FORGE_RULEBOOK`） |
| `pcb_gateway` / `pcb_eda` | 嘉立创EDA **扩展 API / 本机 bridge**：联调 / 原理图落图 / Native PCB 直画 / KiCad 导入 / 截图 |
| `pcb_edacli` | **官方 CLI 通道**：桌面客户端 `lceda-pro` / `easyeda-pro`（doctor / open / sessions / invoke / validate / build-sch / build-pcb / workflow） |

> 三条宿主通道别混：`pcb_eda` / `pcb_gateway` 走**扩展 API 与本机 bridge**（端口 49620–49629，需装扩展并勾选「允许外部交互」）；
> `pcb_edacli` 走**桌面客户端内置 CLI**（不需要扩展，推荐半离线 + 本地 `.eprj3` 工程）。两者互不替代。

### 0.0.1 EDA 选择与资源释放

- **默认不自动打开嘉立创**。用户明确说“用嘉立创/立创EDA”才调用 `pcb_gateway` / `pcb_eda`；
  否则只产出 KiCad / Gerber / BOM，不把工作流绑定到 JLC。
- 可用 `PCB_FORGE_EDA_BACKEND=auto|jlc|none` 标记选择；`none` 时禁止调用 EDA 工具。
- 浏览器/EDA 页面用完立即关闭对应 tab；不要长期驻留多个测试工程，避免串工程/占内存。
- 测试工程用一次即删；不要给用户生成一堆 `PCBForge-*` 项目。

### 0.0.2 JLC 主工作流（原理图 + PCB 都在嘉立创）

1. `pcb_eda action=schematic yes=true`：把网表/器件/短线落到 JLC 原理图；`project` 复核图页。
2. 本地 `pcb_board/place/route/pour/drc` 只做**规划与校验**；最终画布是 JLC。
3. `pcb_eda action=draw-pcb yes=true`：在当前 JLC 工程里**新建 PCB**，`importChanges` 从原理图取器件/网表，
   再按 board.json 直接改坐标、画板框、走线、过孔（JLC 原生 PCB 图元，不走 KiCad 导入）。
4. `pcb_eda action=shot` 截图；用户在 JLC 里看/改，改完再 `project` 读回。
5. **禁止**把 `import-board` 当主流程；它只是旧版兜底，不是“在嘉立创里画”。
6. **布局/布线也在 JLC**：`pcb_eda action=jlc-auto yes=true` → `pcb_Document.autoLayout()` +
   `autoRouting({cornerStyle: DEGREE_45})`；本地 `pcb_place/pcb_route` 只做校验/断网兜底。
7. **组合模式**：`pcb_eda action=workflow mode=schematic|pcb|both`；面板同一组按钮。
   只原理图、只 PCB、原理图+PCB 三种都写当前 JLC 工程，不新建测试工程。
8. **要可解释/两级布局时先本地算**：`pcb_modules` → `pcb_floorplan` → `pcb_intra`（或 `pcb_place hier=true`）
   产出本地坐标，再用 `pcb_eda action=draw-pcb` 或 `pcb_edacli action=build-pcb` 写进 JLC（见 §4.5）。
   JLC 的 `jlc-auto` 仍可作对照/兜底，但不要两边各拖一套坐标。

### 0.0.3 嘉立创扩展适配

- `pcb_eda action=extensions`：列出扩展 + external API + 本地 `extensionsIndex` 菜单。
- 有 external API 才允许 `pcb_eda action=invoke`；没有 API 的扩展只返回
  `pcb_eda action=extension name=...` 的 UI 菜单路径，禁止假装调用。
- 已知扩展：EDA Agent Connector（daemon/WS，端口 60832）、橡皮筋布线器、
  原理图助手、电子工具箱、Run API Gateway。
- 测试工程用 `pcb_eda action=cleanup` 清理；只删 `PCBForge-*` 前缀。

### 0.0 强制多子智能体流程（新任务第一步）

**任何画板、改板、检查任务，主 AI 不得先自己动手，也不得自己评审自己。**

1. 先 `pcb_team action=plan`（目标是集成 MCU 时加 `integrated:true`）。它会：
   - 跑确定性审计（板外/重叠/屏障/keepout/DRC/布线/需求冲突）；
   - 生成 `reviews/pcb|manufacturing|project.json` 模板；
   - 派 3 个规划审查子智能体（requirements / layout / routing），结果写 `reviews/team-plan.json`。
2. 按 plan 的 findings 修输入；**有 error 不进入布局/布线**。
3. 布局/布线后调 `pcb_team action=review`：派 3 个 **独立** 评审子智能体，分别填 PCB / 可制造性 / 项目总体评审；子智能体只读工程、只写自己的 review JSON。
4. 再用 `pcb_team action=status` 或 `pcb_review merge` 看合并结果；三份评审必须不同 reviewer、每项有证据、DRC error=0，否则 fail。
5. 主 AI 只能在子智能体返回后做集成/修复；**不得代填评审、不得把子智能体失败写成通过**。

复杂项目可继续按 `plan.tasks` 的 `role` 增加子智能体；子智能体之间不共享结论，必须各自读文件。

调用纪律：
1. **先 `pcb_status`** 看阶段与门控，再决定下一步；不要凭对话记忆假设状态。
2. 工具返回 `ok:false` 时读 `error` / `gates` / `problems`，**不要原样重试**——按提示修输入再跑。
3. `pcb_route` 可能跑几十秒；`pcb_demo` 约 15–30 秒；都自带超时，不要并行调同一个工程。
4. 工程目录参数相对**会话工作目录**解析；用户没指定时用当前目录。
5. 手册未配置时 `pcb_rulebook` 会明确返回不可用——此时按 `docs/` 里的摘要与章号引用继续，
   不要编造手册原文。

> 下面第 1 节起的 CLI 命令（`python -m pcbforge …`）用于**仓库/本机开发**场景；
> 在插件里等价能力已全部由 `pcb_*` 工具提供，命令与工具一一对应。

## 0.1 十条铁律（违反即停）

1. **先规划后画图**：P0 需求 8 节、P1 功能分块没过，不进选型；选型四件套不全，不画原理图。
2. **数据手册只认原厂**：打不开就下载 / 立创 / 截图视觉核对，**不许二手参数**、不许猜。
3. **引脚逐脚核对**：符号脚数 = 封装焊盘数 = 手册脚数；固定脚/屏蔽脚/NC 脚要有处理（P5 门）。
4. **符号与网络标签不重叠**、一根线只有一个网络名；标签不压引脚（原理图阶段）。
5. **写完必读回**：`export` 后必须 `verify`（KiCad 计数 / Gerber bbox / epcb 解析）对不上就是失败。
6. **fail-closed**：有 error 不许进下一阶段；不确定就登记人工确认，不许「大概通过」。
7. **没有证据等于没做**：每条结论要给文件 + 坐标/位号 + 手册章号；报告里「依据」列不能空。
8. **改坏即回滚**：布局/布线的改进门只接受「任一指标不变差」的结果（HPWL/重叠/未布通/过孔数）。
9. **封装只读**：AI 只报告封装问题，不直接改封装；改封装必须人核对 datasheet。
10. **对外动作先问人**：下单、发板、上传、付款、改库，一律先停下来问。

## 1. 环境与安装

```bash
# 需要 Python 3.9+；生成 PNG 预览需要 Pillow（可选）
cd pcb-forge
python -m pcbforge version

# 跑单测（84 项，约 3 秒）
cd python && python3 -m unittest discover -s tests

# 一条命令看完整链路（生成 examples/demo-buck 并跑通 P0→P9）
python -m pcbforge demo examples/demo-buck
```

Windows 上把 `python` 换成 `py -3` 或实际解释器路径即可；本项目**不依赖 KiCad、不依赖 EasyEDA 客户端**，
只有「在真实 EDA 里操作」那一步才需要 PC + 桌面版 + Run API Gateway（见第 8 节）。

## 2. 工程目录

```
<proj>/
├── project.json          # 阶段、门控记录（含输入 sha256）、rulebook_path
├── spec.yaml             # P0/P1：需求 8 节 + 功能分块 + 接口 + 约束 + 目标叠层
├── parts.csv             # P2：ref,mpn,value,footprint,datasheet,qty,risk
├── netlist.json          # 网表（KiCad .net / EasyEDA .enet / CSV 导入后统一成这个）
├── board.json            # 板级唯一事实来源（叠层/板框/器件/走线/过孔/铺铜/孔）
├── design.json           # P4：原理图阶段的最小证据（组件 + 网络）
├── datasheets/           # P3：PDF + manifest.json（url/sha256/status）
├── checks/               # 机器可读证据：gate-*.json / drc.json / place.json / route.json …
├── reports/              # 人读：plan.md / bom.md / footprint-audit.md / last.md / last.html
├── reviews/              # pcb.json / manufacturing.json / project.json / merged.json
├── renders/              # front/back/composite 的 SVG + PNG（含有效性检查）
├── export/               # <name>.kicad_pcb / <name>.epcb / gerber/ / bom.csv / cpl.csv
├── checkpoints/          # 全量快照，可 restore
├── journal/journal.jsonl # 追加式事件日志（阶段/门控/检查点/评审/冻结）
└── release/SHA256-files.json
```

## 3. 命令总表

```bash
python -m pcbforge init   <proj> [--name 名称]      # 建工程 + spec 模板
python -m pcbforge plan   <proj>                    # P0/P1：写 reports/plan.md，跑 G0/G1
python -m pcbforge select <proj>                    # P2：四件套契约 + reports/bom.md
python -m pcbforge netlist <proj> --from x.net      # .net/.enet/.csv/design.json 自动识别
python -m pcbforge board  <proj>                    # 由 spec+parts+netlist 生成 board.json
python -m pcbforge datasheet <proj> add --part U1 --url https://.../u1.pdf
python -m pcbforge ir     <proj> export|validate|diff [--apply]   # 1.6.0 设计 IR（可 diff 的投影）
python -m pcbforge modules   <proj> [--max-blocks 24] [--min-size 2] [--explain] [--apply]
python -m pcbforge floorplan <proj> [--iters 8000] [--seed 0] [--margin 0.4] [--apply] [--record]
python -m pcbforge intra     <proj> [--iters 4000] [--seed 0] [--apply]
python -m pcbforge reuse     <proj> list|search|save|apply [--name X] [--block ID]
python -m pcbforge place  <proj> [--margin 1.2] [--gap 0.35]
python -m pcbforge metrics <proj> [--baseline <path>] [--save-baseline]   # 1.6.0 量化指标
python -m pcbforge route  <proj> [--res 0.1] [--no-ripup] [--keep]
python -m pcbforge pour   <proj> [--spacing 4.0]
python -m pcbforge drc    <proj>                    # DRC + DFM + reports/last.{md,html}
python -m pcbforge render <proj>                    # SVG/PNG 三视图 + 有效性检查
python -m pcbforge export <proj> [--what kicad,gerber,easyeda,bom]
python -m pcbforge review <proj> init --role all --reviewer ai-1
python -m pcbforge review <proj> merge
python -m pcbforge gate   <proj> P6                 # 或 all
python -m pcbforge phase  <proj> --set P7 --note "布线完成"
python -m pcbforge checkpoint <proj> --label before-ripup
python -m pcbforge checkpoint <proj> --restore 20261205-120000
python -m pcbforge freeze <proj> ; python -m pcbforge verify <proj>
python -m pcbforge rulebook <proj> search --keyword 去耦
python -m pcbforge rulebook <proj> chapter --chapter 17 --full
python -m pcbforge report <proj>
python -m pcbforge bridge health | probe | dump | drc | shot
python -m pcbforge edacli doctor|open|sessions|invoke|validate|build-sch|build-pcb|close|workflow <proj> [--yes]
python -m pcbforge mcp                              # MCP stdio（16 个工具）
```

退出码：`0` 通过 / `1` 有失败 / `2` 参数或前置条件错 / `3` 需要人工确认。

## 4. 流程 P0–P9（每阶段先跑命令，门控不过不许前进）

| 阶段 | 做什么 | 产出物 | 门控判据（可机检） |
|---|---|---|---|
| **P0 需求与规则** | 8 节需求（目标/功能/电气/接口/机械/环境/成本/验收）+ 设计规则与来源 | `spec.yaml` | 8 节齐全；TBD ≤3；每条规则有 `source` |
| **P1 功能分块** | 每块 purpose/输入/输出/关键件/供电；块间接口表 | `reports/plan.md`、`checks/plan.json` | 块字段齐全、id 唯一、接口两端存在、器件归属唯一 |
| **P2 器件选型** | 每颗料 mpn+footprint+datasheet+value；高风险件给替代 | `parts.csv`、`reports/bom.md` | `parts_contract` 无 error |
| **P3 数据手册核查** | 官网 PDF + sha256 + 引脚表/极限/推荐条件（带页码） | `datasheets/manifest.json` | 中高风险器件全部有证据 |
| **P4 原理图** | 分模块画图、整合、单线单标签 | `design.json`、`netlist.json` | 有组件、有网络、引脚数对账 |
| **P5 封装核对** | 网表引脚 ↔ 封装焊盘逐脚；pin1、固定脚、NC | `reports/footprint-audit.md` | 报告存在且无缺失引脚 |
| **P6 布局** | 可解释分区 → 块间 floorplan → 块内模板布局（`hier`）；或原单步严格 place；去耦贴片、连接器贴边 | `board.json`、`checks/{modules,floorplan,intra,place}.json`、`reports/modules.md` | 器件在板内、courtyard 零重叠、已分散；每个块有 `reasons` |
| **P7 布线** | 电源→差分→时钟→单端；A*+rip-up；细间距降宽 | `checks/route.json` | 非 GND 网络全部布通（GND 由铺铜承担） |
| **P8 检查与评审** | DRC + DFM + 渲染 + 三评审（不同人） | `checks/drc.json`、`checks/dfm.json`、`reviews/*.json` | DRC error=0；三份评审 pass 且评审人不同 |
| **P9 冻结出图** | KiCad/epcb/Gerber/BOM+CPL + SHA-256 清单 | `export/`、`release/SHA256-files.json` | 清单完整、`verify` 无缺失/变更 |

## 4.5 1.6.0 新能力（先看这一节，再决定用不用）

1.6.0 把调研里的方法论落成 7 个新工具。它们**不替代**既有 P0–P9，而是在 P6（布局）前后加了一层
「先想清楚块，再摆几何」，并把「为什么这样摆」与「有没有变好」变成可检查的证据。

### 4.5.1 设计 IR（`pcb_ir`）
- 是什么：`design-ir.json`，把 `board.json` / `netlist.json` / `spec.yaml` / `parts.csv` 投影成
  `board / components / nets / modules / intent / provenance` 六段，**可读、可 diff、可回放**。
- 不引入第二份事实源：`board.json` 仍是几何唯一真源，IR 只是视图；`ir --apply` 才把
  `modules` / `intent` 回写 `board.json`（可选字段）。
- 用法：
  - `pcb_ir action=export`：导出，供人看、评审、跨版本 diff；
  - `pcb_ir action=validate`：校验 schema 与引用闭合（网络两端存在、块成员都在 components 里）；
  - `pcb_ir action=diff`：与上一次快照比，看这次到底改了哪些模块/网络/约束；
  - `apply:true` 才回写（默认只读）。
- 纪律：**IR 不一致时改输入，不要手改 `design-ir.json`**（下次 export 会覆盖）。

### 4.5.2 模块化两级布局（`pcb_modules` / `pcb_floorplan` / `pcb_intra`）
- 顺序固定：分区 → 块间 → 块内，每步独立证据文件；**任一步不过不进下一步**。
- `pcb_modules`：共享网络 + 电源域 + 命名先验融合打分，锚点（连接器/晶振/天线）固定；
  每块至少 1 条 `reasons`（可解释性是硬要求），输出 `checks/modules.json` + `reports/modules.md`。
  参数：`max_blocks`（默认 24）、`min_size`（默认 2）、`explain`（逐块理由）、`apply`（默认 false）。
- `pcb_floorplan`：块当宏单元，模拟退火摆块，受板框 / 禁布 / 连接器贴边 / keepout 约束；
  看 `hpwl`、`area_util`、`violations`；`apply` 才写坐标，`record` 才把结果记进复用库候选。
- `pcb_intra`：块内先套模板（Buck / LDO / 去耦 / 晶振 / USB / 运放 / 驱动 / H 桥 / 保护 / 连接器），
  不命中再用 SA 兜底；关键间距与朝向是硬约束；`apply` 才写坐标。
- 一键：`pcb_place hier=true`（= `modules` → `floorplan --apply` → `intra --apply` 串行）。
  **默认行为不变**：不传 `hier` 仍是原来的单步严格 place。
- 什么时候值得用：器件 >30 颗、有明确功能块、要交付可解释布局、或布局结果要复现时。
  小板（<20 颗）直接用 `pcb_place` 更省时间。布局优先级仍按手册第 16 章（P0 连接器 → … → P5 调试）。

### 4.5.3 布局复用库（`pcb_reuse`）
- 对标 `.reu` 物理设计复用：把「已验证的块布局」存下来，下次近似电路直接套。
- 存什么：块签名（器件类 + 网络拓扑）、块内相对坐标/角度、来源工程与时间；落 `reuse/layouts.json`。
- 匹配：**子图同构 + 属性过滤**（拓扑为主，不认位号/网络名），返回候选 + 匹配分。
- 纪律：`reuse apply` 只写坐标且要求块内成员**一一对应**，对不上必须拒绝；套用后**必须重跑 DRC**，
  并重新量关键分支距离（板边/禁布/热约束变了就不适用）。
- 建议流程：`pcb_modules` → `pcb_reuse action=search` → 命中则 `reuse apply` → 不命中回 `pcb_intra` → `pcb_drc`。

### 4.5.4 量化指标（`pcb_metrics`）
- 一次拿到：`hpwl`、`area_util`、`drc_errors/warnings`、`route_completion`、`vias`、`track_total_mm`、
  `hpwl_ratio_vs_baseline`；取不到的字段是 `null`，**不臆造**。
- 基线：`save_baseline:true` 存当前值，之后每次对比。目标（调研 §4.7）：DRC 严重违规 0、
  HPWL ≤ 人工基线 1.1–1.2×、简单板布线完成率 ≥90%、每条建议可解释 100%。
- 纪律：**「改坏要回滚」用指标判定**（任一指标不变差才接受），不靠观感。
- 交付：`checks/metrics.json` 随报告给出；评审对照「首版基线 vs 当前」。

### 4.5.5 官方 CLI 通道（`pcb_edacli`）
- 依据：`https://prodocs.lceda.cn/storage/texts/api/guide/cli-for-ai.md`；**以已装客户端的 `--help` 为准**
  （官方明确说文档可能滞后）。可执行文件：`easyeda-pro`，国内版 `lceda-pro`。
- 与另两条通道的分工：
  - `pcb_eda` / `pcb_gateway`：EDA 内扩展 + 本机 bridge（端口 49620–49629），操作**当前打开的工程**；
  - `pcb_edacli`：客户端**内置 CLI**，`open` 一个会话后 `invoke` 在里面跑 JS，或 `build-sch`/`build-pcb`
    直接生成工程；**不需要装扩展**，推荐「半离线 + 本地 `.eprj3` 工程」。
- 常用：`doctor`（探测可执行文件/版本/模式）→ `open`（默认 headless，返回 session）→ `invoke`
  （`code` / `code_file`，源码里读 `__CLI__.args`）→ `validate`（校验 `.eprj3`）→ `build-sch` / `build-pcb`
  → `close`（`--destroy` 关掉自己开的窗口）。
- 纪律：**先 `doctor` 再干活**；一律默认 dry-run / 不弹窗，`yes:true` 才真正执行；写工程前先 checkpoint；
  不自己算引脚坐标（用 `SCH_SourcePin.getGeometry()` 读回）；不直接读写 `.eprj3` 文件。

### 4.5.6 建议工作流：新能力与 P0–P9 / JLC 主流程的关系
- **不新增阶段编号**，仍是 P0–P9；新能力只强化 P6（布局）与 P8（检查/评审）的证据链：
  1. P0–P5 不变（需求/分块/选型/手册/原理图/封装）。
  2. P6 起：`pcb_ir action=export`（把事实固化成可 diff 的 IR）→ `pcb_modules`（分区 + reasons）
     → `pcb_floorplan` → `pcb_intra`（或 `pcb_place hier=true` 一次跑完）→ `pcb_metrics save_baseline`
     记录首版基线。
  3. P7 布线不变；布完 `pcb_metrics` 与首版基线比（HPWL / DRC / 完成率不能变差）。
  4. P8 三评审与 `pcb_team review` 不变；清单里加一条「分区理由与指标基线是否随交付」。
  5. P9 冻结不变。
- 与 **JLC 主流程**（§0.0.2）的关系：**本地算坐标，JLC 里画**。分区/floorplan/intra 先产出本地
  `board.json`，再用 `pcb_eda action=draw-pcb` 或 `pcb_edacli` 写进 JLC；不要两边各拖一套坐标。
- 与「先规划后画图」铁律一致：`pcb_modules` 的分区理由是 P1 功能分块在 PCB 上的落地证据，
  不替代 P1；`pcb_team plan` 仍是任何画板/改板的第一步。

## 5. 多角色分工（提示词在 `prompts/`）

| 角色 | 文件 | 阶段 | 边界 |
|---|---|---|---|
| lead | `prompts/lead.md` | 全流程 | 调度与签字；不亲手改图 |
| planner | `prompts/planner.md` | P0–P1 | 只写需求与分块，不选型 |
| selector | `prompts/selector.md` | P2 | 只写 parts.csv，保四件套 |
| datasheet-analyst | `prompts/datasheet-analyst.md` | P3 | 只产出证据，打不开标 needs_vision |
| schematic-drafter | `prompts/schematic-drafter.md` | P4 | 按块施工，每块自检 |
| footprint-auditor | `prompts/footprint-auditor.md` | P5 | 逐脚核对，只报告不改封装 |
| placement-engineer | `prompts/placement-engineer.md` | P6 | 按 P0→P5 优先级摆放 |
| router | `prompts/router.md` | P7 | 布线与铺铜；失败按纪律降宽/拆线 |
| verifier | `prompts/verifier.md` | P8 | 只读、独立、给证据，否决权 |
| reviewer-pcb / -manufacturing / -project | `prompts/reviewer-*.md` | P8 | 三评审，必须不同人 |

纪律：**drafter 与 verifier 不能是同一个上下文**；verifier 「顺手改图」视为违规。

## 6. 检查与规则（`pcbforge/drc.py` + `rules.py`）

- 规则目录 `rules.RULES` 共 70+ 条，每条带 `severity/chapter/fix`；报告里每条结论回链「依据：手册第 X 章」。
- DRC 分七组：板级 / 布局 / 布线几何 / 差分与等长 / 铜面 / 一致性 / DFM。
- 关键判据示例：
  - 异网铜间距 < 网络类间距 → `clearance_*`（同封装焊盘豁免，由封装定义）；
  - 未布通 → `net_not_routed`（连通簇 >1，逐个列出未连焊盘）；
  - 孔环 <0.15 mm、钻孔 <0.3 mm、纵横比 >8:1 → `annular_ring`/`drill_min`/`via_ratio`；
  - 板边铜 <0.3 mm → `edge_clearance_copper`；
  - 去耦电容距电源脚 >5 mm → `decoupling_distance`；
  - 铜皮孤岛 <1 mm² 且无接地 → 删除（`pour.py`），并报 `zone_island`。
- 豁免：`spec.yaml` 的 `waivers` 支持逐条豁免，但报告单列；同一判据累计 3 次必须改设计（手册第 17 章）。

## 7. 输出与验证

| 输出 | 文件 | 怎么验证 |
|---|---|---|
| KiCad 板 | `export/<name>.kicad_pcb` | `verify_export`：网络/封装/焊盘/线段/过孔/铺铜计数与模型一致；嘉立创EDA 直接导入（官方支持 KiCad v4.06+，PCB 打 zip 导入） |
| 嘉立创原生 | `export/<name>.epcb` | `verify_epcb`：逐行解析、DOCHEAD 存在、COMPONENT/VIA/LINE 数量对账（**beta**：按官方 V3 规范生成，未在桌面版实测） |
| Gerber | `export/gerber/*.gbr` | `verify_gerber`：每个文件有图形、有 bbox；铺铜外轮廓 LPD + 孔 LPC |
| 钻孔 | `export/gerber/<name>-NPTH.drl` | Excellon，`gerber.json` 里有钻孔表 |
| BOM/CPL | `export/bom.csv`、`cpl.csv` | 位号与 board 一致；CPL 只含 SMD |
| 视觉 | `renders/net-{front,back,composite}.png` | `check_png`：尺寸、颜色数、内容占比；全黑/纯白判不可用 |
| 报告 | `reports/last.md` / `.html` | 含结论/问题表/连通性/评审/可复现性 |

## 8. 在真实嘉立创EDA 上操作（PC）

1. 桌面版嘉立创EDA专业版 + 装 **Run API Gateway** 扩展并勾选「允许外部交互」；
2. `easyeda-api` 的 `node scripts/bridge-server.mjs` 在跑（端口 49620–49629）；
3. `python -m pcbforge bridge health` 看到 `edaConnected=true`；
4. `python -m pcbforge bridge probe` 先探当前版本的模块/方法，**不要凭记忆写 API 名字**；
5. `dump` 导出当前 PCB 结构做基线；改动走 typed ops（默认 dry-run，确认后 `--yes`）；
6. 改完必须 `dump` 读回 + `bridge drc`，返回 ok 不等于改对。
7. **不想装扩展时走官方 CLI**：`pcb_edacli action=doctor` → `open`（headless）→ `invoke` / `build-sch` /
   `build-pcb` → `close`；这是与本节 bridge 并列的第二条官方通道，见 §4.5.5。

已知坑：批量属性读写可能 HTTP 500 且**部分成功**；屏幕休眠截图全黑；封装只读；
不同网络走线几何重叠会被静默合并（所以自动布线绝不为了好看把线折来折去）。

## 9. 边界（不粉饰）

1. **不替代人做电气判断**：DRC 只证明「没违反写下来的规则」，热/时序/EMC 要人判。
2. **原生 .epcb 是 beta**：格式按官方 V3 规范生成并自检，但没有桌面版实测；发板优先用 KiCad 文件或 Gerber。
3. **盲埋孔/盘中孔/背钻**：能建模、能出图，但不自动布孔；高密度 BGA 逃逸未做自动扇出。
4. **阻抗**：给出线宽/间距建议（IPC-2141 近似），最终以板厂场解算为准，必须放阻抗测试条。
5. **GND 走线可能布不通**：默认交给铺铜 + 缝合孔（真实板通常如此），DRC 连通性把铜皮算作导体。
6. **渲染不是实物**：3D/装配干涉要结构件核对；渲染图只用于「有没有画错」。

## 10. 交付清单（每次结束都要能回答）

- 这一步的证据文件在哪？（`checks/*.json` / `reports/*.md` / `renders/*.png`）
- 分区与指标有没有随交付？（`checks/modules.json` + `checks/metrics.json` + `reports/modules.md`；
  两级布局另外看 `checks/floorplan.json`、`checks/intra.json`）
- 门控过了吗？没过卡在哪一条？（`python -m pcbforge gate <proj> <phase>`）
- 改过的东西能回滚吗？（`checkpoint` / `journal` / `release` 哈希）
- 这块板能不能发？谁签的字？（`reviews/merged.json` + `release/SHA256-files.json`）
