# Changelog

All notable changes to this plugin are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.6.0] — 2026-12-07

### Added — 新工具面（21 → 28，新增 7 个）
- `pcb_ir`：设计 IR（board / components / nets / modules / intent / provenance），
  `export` / `validate` / `diff`；默认只读，`apply` 才把 modules/intent 回写 `board.json`。
- `pcb_modules`：可解释功能分区（共享网络 + 电源域 + 命名先验融合打分，锚点固定），
  每块带 role / members / ports / confidence / reasons，写 `checks/modules.json` + `reports/modules.md`。
- `pcb_floorplan`：块间 floorplan（功能块当宏单元，SA + 板框/禁布/连接器贴边约束），
  输出 HPWL / 面积利用率 / 越界清单；`record` 可进复用库候选。
- `pcb_intra`：块内布局（10 类电路模板优先 + SA 兜底），关键间距与朝向是硬约束。
- `pcb_reuse`：布局复用库（子图同构 + 属性过滤；`list` / `search` / `save` / `apply`，
  apply 只写坐标且要求块内成员一一对应）。
- `pcb_metrics`：量化指标（HPWL / 面积利用率 / DRC / 布线完成率 / 过孔 / 走线总长 + 基线对比），
  取不到的字段返回 `null`（不臆造）。
- `pcb_edacli`：嘉立创EDA专业版**官方 CLI** 通道（`lceda-pro` / `easyeda-pro`：`doctor` / `open` /
  `sessions` / `invoke` / `validate` / `build-sch` / `build-pcb` / `close` / `workflow`），
  默认 headless + dry-run，`yes` 才真正执行；与 `pcb_gateway` / `pcb_eda`（扩展 API / bridge）并列，不互相替代。
- `pcb_place` 增加 `hier:true`（= `modules` → `floorplan` → `intra` 两级布局）；**默认行为不变**，
  任一步失败返回该步 `{ok:false,error}` 并注明 `step`。
- Python 侧新增命令 `ir` / `modules` / `floorplan` / `intra` / `reuse` / `metrics` / `edacli`
  （`python -m pcbforge --help` 可见）。

### Changed — 提效（本机实测 status 537.8 → 251.4 ms，−53.3%）
- `runPcb` 不再注入 `PYTHONDONTWRITEBYTECODE=1`，允许 `.pyc` 缓存；首次调用时后台预热一次
  `compileall`（不 await、失败静默、`PCB_FORGE_NO_WARMUP=1` 可关）。
- `/api/pcb-forge/state` 加 60 s 内存缓存（`?refresh=1` 强刷）；
  `/api/pcb-forge/render` 按 `(project, view, 文件 mtime)` 缓存字节。
- `resolvePython` 增加 30 s 失败负缓存，解释器缺失时不再每次工具调用都探测。
- Python 侧按子命令延迟导入（`import pcbforge.cli` 139.9 → 108.4 ms）。
- 前后对比、归因与复现命令见 `docs/TUNING-1.6.0.md`。

### Changed — 面板
- 首屏改为 **GitHub 贡献样式热力图**（周列 × 星期行、5 级色阶，数据来自 `/api/pcb-forge/state`
  的 `activity` 字段），悬浮显示日期/次数/构成，点击筛最近事件；门控条、指标卡、渲染图、
  动作按钮能力不删。
- 方案与接口见 `docs/UI-PLAN.md`（v1.6.0 章）。

### Removed — 清理
- `pcb_eda` 参数里重复声明的 `name` 键合并成一条（1.5.2 是历史遗留的覆盖写法）。
- `lib/index.js` 的 `execute` 里重复的 `args ?? {}` 收敛为局部变量；文件头工具数与通道说明更新。
- README / README_en 里过时的「21 工具」「18 工具」说明更新为 28 工具。

### Docs
- `skills/pcb-forge/SKILL.md` 升到 1.6.0：工具表补 7 行，新增五节（设计 IR / 模块化两级布局 /
  布局复用库 / 量化指标 / 官方 CLI 通道）与「建议工作流与 P0–P9、JLC 主流程的关系」；
  frontmatter 的 `description` / `whenToUse` 同步 28 工具与模块化/复用/量化/CLI 场景。
- `prompts/`：`placement-engineer` / `planner` / `router` / `lead` 同步新工具与两级布局纪律。
- 新增 `docs/TUNING-1.6.0.md`（提效记录）；`docs/UI-PLAN.md` 更新首屏热力图与缓存约定；
  `docs/INTEGRATION-1.6.0.md` 由 Lead 维护。
- `scripts/check.mjs`：工具数断言 28、断言 7 个新工具名与 `pcb_place.hier`、断言契约文档存在、
  断言新命令出现在 `pcbforge --help`；技能长度下限调整到 8000 字符。
- `package.json` 版本 1.6.0；`test` 脚本改为 `node --test tests/*.test.mjs`（Node 24 不再接受目录参数）。

## [1.5.2] — 2026-12-06

### Added — 嘉立创扩展生态接入
- `pcb_eda action=extensions`：读取 `external` API + EDA 本地 `extensionsIndex`，列出
  EDA Agent Connector / 橡皮筋布线器 / 原理图助手 / 电子工具箱 / Run API Gateway 的版本、启用状态、菜单路径。
- `pcb_eda action=extension name=...`：返回某扩展的可调用性/UI 菜单；没有 external API 时明确
  `callable=false`，不伪造程序化调用。
- `pcb_eda action=invoke namespace=... api=...`：只调用扩展已注册的 external API，默认 dry-run。
- `pcb_eda action=cleanup`：只列/删 `PCBForge-*` 测试工程，默认 dry-run。
- `pcb_eda action=draw-pcb`：在当前 JLC 工程内 `dmt_Pcb.createPcb` → 打开 PCB →
  `pcb_Document.importChanges` 取原理图器件/网表 → `pcb_PrimitiveComponent.modify` 改坐标 →
  直接画板框/走线/过孔 → `pcb_Document.save`。**不再以 KiCad 导入为主流程。**
- `pcb_eda action=jlc-auto`：在 JLC 当前 PCB 上 `pcb_Document.autoLayout()` +
  `autoRouting({cornerStyle: 0})`（45°），最后 `save`；本地 A* 降为断网/校验兜底。
- `pcb_eda action=workflow mode=schematic|pcb|both`：面板组合按钮，分别只画原理图、只画 PCB、
  两者一起，全部写当前 JLC 工程；`schematic` 支持 `reuse_current`，不再每次新建工程。
- 面板新增“只原理图 / 只 PCB / 原理图+PCB”和“JLC 自动布局/45°布线”按钮；本地
  `pcb_place/pcb_route` 保留为兜底。
- 测试：Python **176 项**；21 个工具。
- 控制面板新增：嘉立创联调卡（状态/工程/图页/扩展）、任务树（P0–P9 门控 / 规划审查 /
  独立评审 / 证据）、工程规范审计、器件明细表、布线结果页。
- `team.plan`/`team.status` 输出结构化 `tree`；面板按树展开，不再只有扁平任务列表。
- `PCB_FORGE_EDA_BACKEND=auto|jlc|none` 与 SKILL 规则：不自动绑定嘉立创；外部 EDA 走 KiCad/Gerber。
- 实测 EDA V3.2.186 已装 9 个扩展，但 `external` 为空：橡皮筋/原理图助手/电子工具箱/
  EDA Agent Connector 只能按菜单手动操作；升级到支持 external API 的版本后自动可用。
- 测试：Python **176 项**；21 个工具。

## [1.5.1] — 2026-12-06

### Added — 工程规范检查（用户实战清单）
- 新增 `python/pcbforge/design_audit.py`：无源器件同向/对齐、接口集中、复位/BOOT/测试点、
  板框圆角、模拟/功率隔离、Buck 电源回路、大电流过孔、散热铜、H 桥对称、返修间隙。
  结果写 `checks/design.json`，P6/P8 纳入 fail-closed（debug 缺项为 error）。
- `pcb_board` 默认生成 **R=1.0 mm 圆角板框**（spec 可覆盖）；`geom.rounded_rect` 可复用。
- `pcb_team` 增加独立 **datasheet 规划审查角色**；选型仍由总 AI 负责，手册/封装/脚序由独立子代理核对。
- SKILL/`docs/ENGINEERING-RULES.md` 固化：EDA 可切换、浏览器/EDA 页面用后关闭、接口集中、
  阻容同向、45° 走线、过孔载流、标准封装优先、调试/测试点、圆角板框、对称布局。
- 新增 `pcb_edit`：人工 move/rotate/lock/unlock/list，移动后清旧铜并做板内/重叠复核；
  先 `pcb_place` 出草稿，再手动挪关键器件/接口，`pcb_render` 确认后 `pcb_route`。
- 测试：Python **176 项**；21 个工具。

## [1.5.0] — 2026-12-06

### Added — 插件内 PCB 检查 AI / 多子智能体
- 新增 `pcb_team`：Host 侧通过 `ctx.subagents` 真正派子智能体，不是让主 AI 自评。
  - `plan`：确定性审计（板外/重叠/大器件屏障/keepout/DRC/布线/需求冲突）+ 3 个规划审查子智能体
    （requirements / layout / routing），结果写 `reviews/team-plan.json`。
  - `review`：派 PCB / 可制造性 / 项目总体 3 个独立评审子智能体，分别填 40/35/30 项清单，
    再用 `review.merge` fail-closed 合并；不同 reviewer、每项证据、DRC 0 error 缺一不可。
  - `status`：看最近团队结果。
- 新增 `python/pcbforge/team.py` 与 `pcbforge team plan|status|merge` CLI。
- 文档/技能强制：任何画板/改板先 `pcb_team plan`，P6/P8 前必须 `pcb_team review`；
  主 AI 不得代填、不得把子智能体失败写成通过。

### Added — 布局可布线性检查
- `layout_audit` 新增 `barriers`：2×20 排母这类 55% 板长器件若横在板中央直接 error；
  新增 `routing`：网络包络内无关器件计数，给布局提供“可布线”代理指标。
- `pcb_place` 遇到大器件屏障直接 `mechanical_conflict`，不再生成“0 重叠但把板切成两半”的布局。
- P6 增加 `barriers` / `routing_crossings` 检查。

## [1.4.1] — 2026-12-06

### Fixed — 嘉立创 EDA 接入（真实跑板暴露）
- **`pcb_gateway` 永远报错**：源码里调用的是引擎不存在的 `pcbforge gateway`。现在改为
  `bridge ensure`，自动扫描 49620–49629、按环境变量/仓库/`easyeda-api-skill`/DSH 目录找
  `bridge-server.mjs`，用 detached 方式拉起并写 `.pcbforge/bridge.log`；`--launch-eda` 可顺带启动桌面版。
- **新增 `pcb_eda`**：`status/ensure/project/schematic/import/shot`。当前 EDA V3.2.186 没有
  `sch_SourcePrimitiveComponent/Wire`（文档标注 v4.1.83+），落图改走画布 API
  `sch_PrimitiveComponent.create` + `sch_PrimitiveWire.create`；实测新工程 2 器件/5 网络短线/
  7260 字符网表，5 个期望网络全部在网表里。写入默认 dry-run，且只进新工程。
- 补充 KiCad 工程 zip 导入（`sys_FileManager.importProjectByProjectFile`）与 EDA 渲染区截图；
  `docs/EDA.md` 记录当前版本不存在的 API、30 s 桥超时、分批/对账/恢复原工程策略。

### Fixed — 布局与 P6 门控
- **J20 USB-C 在 (0,0)、courtyard 全在板外，P6 仍 pass**：布局严格模式按真实板框判板外；
  P6 新增 `place_ok / all_inside / unplaced / connector_edge / inductor_keepout`，任一失败即 fail。
- **接口摆放**：13 个连接器按类型贴边（Type-C 左/长边、电机/编码器/舵机/IMU/TOF 分边），
  边距 1.0 mm；`PIN-2X40` 核心板座识别为 `module_socket`，不强制贴边，避免 J2 与 J20 互压。
- **电感 keepout**：L1 投影区自动生成 3 段 keepout zone，最终坐标确定后再刷新；器件压 keepout
  只记 warning（模块座可邻接），走线禁入由 route/DRC 执行。
- **重排留鬼铜**：`pcb_place` 清空旧 `tracks/vias` 和铺铜填充并写 journal；否则器件已挪走、
  铜仍在原地，渲染和 P7 都会误判。
- **密板布局不稳定**：同一输入做 3 个确定性变体，取第一个严格通过的结果；全失败恢复原板并
  返回 `layout_failed`。40×60 / 115 器件实测 J20 回板内、13 接口全部 1.0–1.15 mm、0 重叠、
  P6 全过。

### Fixed — 布线完整性
- 失败/取消/时间预算结束时只清理本轮未成功网络的 track/via；`tracks_added`/`vias_added`
  为非负净增量；零成功时回滚到本轮开始前铜。
- 进度 `done` 只数**布通**，新增 `attempted/remaining_untried`；未全通最多 99.9%，不再出现
  `done=80/80` 而 `nets_routed=0`。
- 修复多焊盘网络假成功：A* 返回 `len(path)<=1` 不再当成连通；提交前再查一次 `_clusters`，
  仍多簇则整网失败并摘铜。实测 3V3（17 焊盘）不再出现「routed=1 但 11 个簇」。
- staged via 纳入孔距检查，避免同一网络连续打孔产生 `hole_to_hole`。

### Tests
- Python：164 项通过，新增 `test_eda.py`、`test_route_integrity.py`、`test_audit.py`、`test_place_strict.py`。
- 新增 `docs/LAYOUT.md`、`docs/ROUTE-INTEGRITY.md`、`docs/EDA.md`。

## [1.4.0] — 2026-12-06

### Fixed
- **Board bbox width could become 0**: `board.json` outline parsing now accepts
  `{"points":[...]}`, bare point lists, `{x,y}` objects and string numbers; invalid points are
  skipped instead of failing the board. `Board.outline_size()` falls back to the footprint
  extents, and the panel falls back to `spec.yaml` `mechanical.size_mm`; it reports the source
  (`outline` / `footprints` / `spec`) instead of silently showing `0 × 80 mm`.
  `pcb_board` also preserves `route.policy` when regenerating the board.
- **`pcb_route` hit the 900 s tool timeout on the 122-device / 85-net project**: the engine now
  uses a time budget, writes `checks/route-progress.json` at every net boundary, checks the
  cancel sentinel inside A* every 2048 iterations, saves a resumable partial board, and supports
  `--resume`. The plugin tool auto-runs up to 3 chunks of 240 s. Neckdown retries no longer
  rebuild the whole distance field (staged tracks are registered only after the net succeeds),
  A* iteration cap defaults to an adaptive 60 k–300 k (span × 400, min 60 k), and `--res`
  auto-selects 0.1–0.25 mm by board area/net count
  area/net count (0.2 mm for the 122×80 mm project).
- **Broken board image in the panel**: when `renders/net-*.png` is missing the panel now shows a
  "先跑 pcb_render" empty state with a render button; a failed image request also shows a
  recoverable empty state instead of a broken image icon.

### Added — routing policy engine
- `board.json → route.policy`: `methods` (astar / ripup / neckdown / diffpair / length_first /
  via_min, combinable), `weights` (via / length / layer / congestion / cross_talk / thermal),
  and `order` (placement: power → high_speed → analog → digital → io; nets: diffpair → clock →
  power → high_current → analog → gpio).
- Per-net `priority = class_base + Σ(weight·feature)` with six normalized features; queue sorted
  by `(category lane, priority, -estimated length, name)`. Full breakdown in
  `checks/policy.json`.
- `python -m pcbforge policy <project> get|set|score`; `pcb_route --policy <json|file>`
  (`--save-policy` to persist), `--time-budget`, `--resume`, `--cancel-file`, `--max-nets`,
  `--nets`, `--max-iter`.
- Placement order is driven by `order.place`; connectors still snap to the edge first
  (chapter 16 hard rule).

### Added — graphical panel
- Left-nav **PCB Forge** workbench with six views: overview, network topology, component/net
  relationship matrix, DRC heat map, policy radar/bars, AI actions.
- Self-contained offline SVG generated by the Python engine (`graph.topology_svg`,
  `relationship_svg`, `drc_heatmap_svg`, `policy_radar_svg`, `priority_bars_svg`), following the
  code-as-diagram methods of the visualization handbook (Mermaid task chain, Graphviz dependency
  graph, D2 architecture, TikZ precision, Altair/Plotly data charts, D3 relation graph — see
  `docs/GRAPHICS.md`).
- Policy editor: method checkboxes, six sliders, drag-and-drop net/place order, POST
  `/api/pcb-forge/policy` → `board.json.route.policy`; radar updates live while dragging.
- Route progress bar with cancel / resume; `GET /api/pcb-forge/progress` and
  `POST /api/pcb-forge/cancel`.

### Changed
- Panel routes now include `/api/pcb-forge/{progress,policy,cancel}`; `/api/pcb-forge/run` can
  chunk and resume route tasks.
- Naming unified as **PCB Forge** (README, docs, market entry, panel title); 18 `pcb_*` tools.
- 121 Python tests (new `test_policy.py` covers outline parsing, policy normalization/scoring,
  paired diff-pair detection, chunking, resume and cancellation).

## [1.3.0] — 2026-12-05

### Added
- Left-nav **PCB Forge** page (`sidebar.panellist` + `main` slots) with P0–P9 step descriptions,
  board render, metrics, gate chips, DRC findings, plan graph and AI action timeline.
- `python -m pcbforge panel <project>` aggregate endpoint.

## [1.2.0] — 2026-12-05

### Changed
- **UI naming**: the right-sidebar tab and the new dock button are both labelled **PCB Forge**.
- **Three entry points** for the panel, so it appears even when the right sidebar is replaced by a
  third-party sidebar plugin: `sidebar.right.pane.tab` + `.title`, and a **`conversation.composer.dock`
  button "PCB Forge"** that opens the same panel as a full-height overlay.
- `dsh.client.inject` is now empty: the client module only needs the baseline `slots` service, and a
  missing inject target would have skipped the whole module.

## [1.1.2] — 2026-12-05

### Added
- **`pcb_gateway` tool + `python -m pcbforge gateway`**: checks the EasyEDA Pro prerequisites
  (desktop process, Run API Gateway port 49620–49629, bridge-server extension) and returns the
  exact next steps. On this machine it correctly reports both checks failed, which is why the
  earlier bridge attempt could not connect.
- **In-flight progress**: every tool now writes an `actions.jsonl` entry with `phase: "start"`
  before it runs and `phase: "end"` after it finishes, so the panel can show
  "进行中 · pcb_route · 42s" instead of only the finished history.

### Known issues
- The right-sidebar panel still requires a **DSH restart** (not just a page refresh): client
  modules are enumerated when the host boots.

## [1.1.1] — 2026-12-05

Multi-AI review fixes (two independent reviewers: engine + plugin/UI).

### Fixed (P0/P1)
- **Panel routes were dead**: DSH validates `connection.fetch.register` paths with an `/api` prefix;
  all three routes now use `/api/pcb-forge/{state,render,run}` and declare `requestBody: 'buffered'`
  (a missing mode breaks GET). Client URLs updated to match.
- **`/run` lost the project**: the panel now sends `state.root`, and the host falls back to the
  last-used project instead of the host process cwd.
- **Unfilled pour exported as solid copper** (`emit_gerber`): an unfilled zone now emits no copper
  at all instead of a board-wide GND short; DRC treats only `filled` zones as conductors and only
  checks clearance against filled rings.
- **`board` command crashed on common footprint aliases** (`0805`, `QFN-32`): uses the resolved
  canonical name.
- **DRC crashed on a missing footprint definition** instead of reporting `fp_missing`; via-count
  no longer `break`s the whole via loop (later vias were silently unchecked).
- **`Board.save` is atomic** (tmp + `os.replace`), so a crash cannot leave a half-written board.json.
- **`pour` re-fills existing GND zones** (route clears `filled`), and `--spacing 0` no longer loops forever.
- **`--what` no longer always exports BOM/CPL** (`or True` bug).
- Plugin action logging refuses system directories, and `pcb_review` accepts `submit`.

### Known issues (tracked, not fixed in this release)
- EasyEDA `.epcb` unit mixing (mm vs mil) — beta export, needs a format re-check before publishing.
- `is_stale` is not surfaced by `status`/`panel`/`graph`.
- Router rip-up does not rebuild the distance field.
- Child-process tree kill on timeout, and `exec.signal` cancellation, are not implemented.
- SVG for the panel is injected with `dangerouslySetInnerHTML`; it is generated by our own engine.

## [1.1.0] — 2026-12-05

### Added
- **Right-sidebar panel** (`client.js`, slot `sidebar.right.pane.tab`): board render with 顶面/底面/合成
  switch, live metrics (footprints/nets/tracks/vias/DRC), P0–P9 gate chips, DRC findings with rule
  chapter and fix hint, P0→P9 plan graph (Host-generated SVG + Mermaid source), and an "AI actions"
  timeline. Buttons: refresh and re-run DRC.
- **Panel API** on the host: `GET /pcb-forge/api/state`, `GET /pcb-forge/api/render?view=`,
  `POST /pcb-forge/api/run` (`drc` / `render` / `place` / `route` / `pour` / `export`).
- **Action log**: every `pcb_*` call appends `{ts, tool, args, ok, ms, error}` to
  `<project>/.pcbforge/actions.jsonl`, and the panel follows the most recently used project
  automatically (`$DSH_HOME/pcb-forge/last-project.json`).
- **Plan graph engine**: `python -m pcbforge graph <project>` writes `reports/plan-graph.{svg,mmd}`
  (self-contained SVG, no mermaid/graphviz runtime).
- **Panel aggregate command**: `python -m pcbforge panel <project>` returns status, gates, stats,
  DRC findings, footprints, renders, actions and the plan graph in one call.

### Changed
- `inject` now includes `connection` so the host can register same-origin HTTP routes.

### Known limits
- The panel needs a page refresh (and, when the client manifest is new, a DSH restart) to appear.
- Editing from the panel (v2) is not implemented yet; the API and plan are in `docs/UI-PLAN.md`.

## [1.0.0] — 2026-12-05

### Added
- DSH bundle `dsh-pcb-forge`: Host plugin (`lib/index.js`) registering 17 `pcb_*` tools
  through `ctx.tools.register()` and the `pcb-forge` skill through `ctx.skills.register()`.
- Bundled Python engine (`python/pcbforge`, ~10k lines): board model, stackup/impedance/current
  calculators, parametric footprint library, netlist importers (KiCad `.net`, EasyEDA `.enet`,
  CSV, `design.json`), auto-placement, A* router with rip-up and neckdown, copper pour,
  76-rule DRC/DFM, KiCad/EasyEDA/Gerber writers with read-back verification, SVG/PNG renderer.
- P0–P9 stage gates with input hashing (stale detection), journal, checkpoint/restore,
  SHA-256 release freeze, three-reviewer fail-closed merge.
- Skill content: `SKILL.md`, 12 role prompts, workflow / borrow-deep / DFM / FAQ documents.
- Plugin metadata: `locale/en.json`, `locale/zh.json`, `docs/DETAIL.md`, original `icon.svg`,
  `cordis.patch.yml`, packaging self-check (`scripts/check.mjs`) and JS tests (`tests/`).
- 103 Python unit tests (geometry, model, footprints, stackup, netlist, placement, routing,
  DRC, pour, exporters, render, project gates, review, rulebook).

### Known limits
- P3 datasheet evidence requires network access; stays `blocked` offline by design.
- Native `.epcb` export is beta (spec-generated and self-checked, not verified in the desktop EDA).
- The 943-page rulebook is not redistributed; set `PCB_FORGE_RULEBOOK` to enable `pcb_rulebook`.
- 0.5 mm pitch parts get neckdown escapes only; no fanout or via-in-pad.
- Auto-routing is sequential with limited rip-up; dense boards may need manual ordering or edits.
