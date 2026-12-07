# Changelog

All notable changes to this plugin are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.7.1] — 2026-12-08

### Fixed — 布局（Python 3.10/3.12 分叉导致的误报）
- `auto_place` 收尾新增 `_resnap_connectors()`：块级阵列 / 精细 pass 可能把已贴边的连接器
  （J1–J4）挤到板内，旧逻辑只按初始化阶段的 `conn_report` 复核，于是同一块板在 3.10 上报
  `connector_edge_unmet`、在 3.12 上通过。现在收尾时对「离边超过 `edge_max`」的连接器按偏好边
  重新 `_scan_edge`，贴不回边才保留原位，并同步刷新 `connector_edge` 报告（`kept=true`）。
  根因：3.10 与 3.12 的浮点分叉先改变阵列形状，再让 J4 被 `_legalize` 推到板内（d=7.696），
  并非连接器算法本身出错。

### Fixed — CI
- `node --test tests/` 在 CI 的 Node 22 上按目录分发会报 `Cannot find module '…/tests'`，
  `.github/workflows/ci.yml` 与 `package.json` 的 `test` 脚本都改成显式文件
  `tests/plugin.test.mjs tests/panel.test.mjs`。

### Verified（本机 · Windows 11 / Python 3.10.11 与 3.12.14 / Node 26.13.1）
- Python 引擎单测两版本各 **323 passed / 0 failed**（3.10：8 skip；3.12：5 skip）。
- `test_place.TestBlockArrayBench.test_all_blocks_pack_into_arrays` 在 3.10 上由 FAIL 转 PASS。
- Node 单测 9 + 12 pass，`node scripts/check.mjs` 12/12（python 子进程在沙箱内 SKIP，另行人工复核）。

## [1.7.0] — 2026-12-08

### Changed — 合并两条并行主线（1.6.0-research × 1.6.5）
- 引擎：1.6.0-research 的 `ir` / `modules` / `floorplan` / `intra` / `reuse` / `metrics` / `edacli`
  与 `activity`，和 1.6.5 的布局收口（阻容成行、块级阵列、线长守卫）、`eda_build` /
  `design_audit` / `settings` 合入同一棵树；`pcb_eda` 参数取并集
  （`backend` / `auto_close` / `from_schematic`，`name` 去重为一条）。
- 面板：1.6.0-research 的 GitHub 贡献热力图首屏与 1.6.5 的常驻动作条、可展开动作记录、
  任务树合入同一份 `client.js`。
- 运行时日志 `.pcbforge/actions.jsonl` 不再入库（`.gitignore` 覆盖）。

### Fixed — Windows
- `pcb_edacli`：`PCB_FORGE_EDA_EXE` 写成「解释器 + 脚本」且路径带空格时，
  `shlex.split(posix=False)` 会把引号留在 token 里，导致候选一律判成「不能调用」。
  现在按平台引号规则解析并剥离引号后再判定。
- `pcb_edacli`：`--code-file` 不再把路径改写成 `/` 分隔，按用户给的写法透传。
- `pcb_edacli`：只写命令名（如 `lceda-pro`）时先按 PATHEXT 解析成绝对路径再起进程；
  `.cmd` / `.bat` 包装脚本改由 `cmd.exe /d /c` 启动，并用 `STARTUPINFO` 隐窗
  （`CREATE_NO_WINDOW` 会让 cmd 初始化失败，报「系统找不到指定的路径」）。
- 单测夹具：受限 ACL 的沙箱里 `tempfile.mkdtemp`（0o700）建出的目录连本进程都不可再进
  （WinError 5），改用 `python/tests/_tmp.py` 的临时目录助手；假 CLI 显式把 stdout
  设成 UTF-8（Windows 控制台默认 cp936 会把中文错误信息写成 U+FFFD）。

### Verified（本机 · Windows 11 / Python 3.12.14 / Node 26.13.1）
- Python 引擎单测：`python -m unittest discover -s tests` → **323 passed / 0 failed**
  （5 skip；受限沙箱里 4 项临时目录相关用例按平台跳过）。
- Node 单测（直接跑文件，绕开沙箱 spawn）：`node tests/plugin.test.mjs` 9 pass + 1 skip，
  `node tests/panel.test.mjs` 12 pass。
- `node scripts/check.mjs` → **12/12 通过**（python 子进程三项在沙箱内 SKIP，已按上表人工复核：
  `pcbforge version` 报 1.7.0，`--help` 列出 36 个子命令含 1.6.0 的 8 个新命令）。
- `npm pack` → `dsh-pcb-forge-1.7.0.tgz`，150 个文件 / 729.8 kB，内含 `node_modules/ws@8.18.0`。
- 插件面板：热力图首屏（26 周）与动作条/任务树同屏渲染，`/state` 与 `/render` 缓存命中正常。

## [1.6.0-research] — 2026-12-07（调研/IR/CLI 分支，1.7.0 合并入主线）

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

## [1.6.5] — 2026-12-06

### Changed — 动作与任务从「平铺列表」变「可展开的树」

- **AI 动作**：每条记录可点击展开，显示 `args` 全量、`error`、`hint`；
  失败原因不再空白——服务端现在按 `error(字符串/对象) → hint → 明确兜底文案` 三级取值，
  旧记录也会显式提示「旧记录没有错误原因」，不再只有 `失败:`。
- **任务树**：没有 `checks/team.json` 时，也会把 `team.tasks` 按
  `规划审查 / 独立评审 → 角色 → 子任务` 组织成树（状态点 + 角色 + 耗时 + 产出摘要），
  不再是一行行平铺文本。

### Fixed

- `appendAction` 的 end 记录新增 `hint` 字段，面板能直接显示「下一步该怎么办」。

## [1.6.4] — 2026-12-06

### Fixed — 面板按钮「点了没反应」的三个真因

1. **bridge-server.mjs 没随包分发**：`scripts/` 不在 `files` 里，运行时只能向上遍历，
   结果命中了 `python/tests/_tmp/...` 下的测试夹具副本（不存在的路径），bridge 永远起不来。
   → 现在把 `scripts/bridge-server.mjs` 打进包，并加 `_tmp/tests/tmp` 到目录跳过名单。
2. **依赖 `ws` 缺失**：bridge 脚本 `import ws` 直接 ERR_MODULE_NOT_FOUND。
   → 增加 `dependencies.ws` + `bundledDependencies`，`scripts/node_modules/ws` 随包分发。
3. **失败没有可见反馈**：客户端 `getJson` 在 `ok:false` 时抛错，但错误只在「总览」渲染。
   → 面板顶部新增**常驻动作条**：执行中显示任务名，成功后显示结果摘要，失败显示红色错误，
   任何按钮点下去都有反馈；动作期间 `busy` 也会禁用同类按钮。

### Verified

- `python -m pcbforge eda status` → `bridge.port=49620, status=ok`（此前是 `port=null, down`）；
- 自带 bridge 可直接 `node scripts/bridge-server.mjs` 启动（端口 49620–49629 自动探测）；
- 仍是 `ok=false + error=bridge 就绪但没检测到 EDA 客户端连接`（需要在嘉立创里装 Run API Gateway 并允许外部交互）。

## [1.6.3] — 2026-12-06

### Added — 块级阵列基准板（可复现验收）

新增 `tests/test_place.py::TestBlockArrayBench`：60×40 板、6 个功能块 × 17 器件
（SOIC-8 + 16 个 0603）、四角连接器。验收：

- `grid_layout=True` → 6 个块全部铺进阵列（`placed` 非空）、`ok=true`、**0 重叠**、0 未放置；
- `grid_layout=False`（默认）→ 走货架，同样 `ok=true`、0 重叠（保证不倒退）。

这张基准板把「区域分配 → IC 行 → 无源阵列 → 失败回滚」跑成回归用例，不依赖任何真实工程。

### Docs

- 块级阵列的启用条件与实测局限见 `docs/PCB-RULES.md` 第 F 节：密度 ≤ 约 65% 时可用；
  高密度板（27 车 45×65）仍会因碎片回退到货架。

## [1.6.2] — 2026-12-06

### Added — 阻容成行（`_pack_passive_rows`）

用户要求「电阻电容也摆整齐」。新增的行铺函数：

- 统一水平 0°，统一 cell（宽=最宽件+gap、高=最高件+gap），**cell 向上取整到 0.5 mm**
  （否则 0.5 栅格吸附会把行距压到刚好相撞，legalize 一挪整行就散）；
- 行优先铺满换行，每个位置 legalize（允许 0.8 mm 微调），有一颗放不下整组回退；
- `tidy` 收尾里整块无源件优先走行铺，失败再退回逐颗对齐。

单元验收（`tests/test_place.py::TestPassiveRows`）：

- 24 颗 0603 在 56×36 区域铺完 → **同向、行内 x 间距完全一致（极差 < 0.02 mm）、零重叠**；
- 区域过小时返回 False 且不改动原布局。

### Fixed — 线长守卫对所有板型生效

收尾/镜像/去耦之后若线长比「贴边+货架」差 2% 以上，整体回到货架状态
（`test_hpwl_not_worse` 恢复通过）。tidy 的 3% 取舍只作用于「整齐」这一步，不再外溢。

### Test

- Python **201 项**（新增阻容成行 2 项）、node 9 pass / 1 skip。

## [1.6.1] — 2026-12-06

### Changed — 布局质量收口（27 车 45×65）

- **无源件全程水平**：`force_passive_horizontal`（默认开）在布局开始前就把两脚件统一成
  水平（长边水平），并跳过 `_orient_pass` 的旋转优化——实测 `passive_alignment`
  从「水平 51 / 竖直 34」的 error 变为通过。
- **功能块留缝**：块区域各内缩 3.0 mm，减少功能区互相穿插；`functional_zones`
  近邻纯度 50% → **61%**，通过。
- 对称对识别从「两脚件」扩到**多脚对称器件**（H 桥 Q1–Q6 这类），按网络名后缀
  `_L/_R`、`_A/_B` 配对后镜像。
- 规则口径修正：
  - `connector_sides` error → **warn**（用户清单原文是「优先同一侧」，11 个 GH 接口 +
    Type-C 在 45×65 上四边布置是机械必需）；
  - `functional_zones` 纯度**不计接口**（接口按规则贴四边，天然被其它区包住，
    两条规则不该互相否定），混区容差 `max(3, 18%)`。

### Result

- `pcb_place`：`ok=true`、0 重叠、`unplaced=[]`；
- 审计：**1 error / 5 warn**。唯一 error 是 `debug_provision`（缺复位按键 / RESET 测试点 /
  BOOT 选择，属 BOM 设计缺口，不是布局问题）。
- 渲染：`renders/placement-clean.png`（无铺铜，便于目检）。

## [1.6.0] — 2026-12-06

### Changed — 板框 40×60 → 45×65（工程侧，用户决策 A）

密度从 78% 降到 ~63% 后，默认货架布局明显散开（不再是挤成一堆）：连接器四边贴边、
LQFP48/USB-C 各归位、阻容成片。工程侧改动：`spec.yaml mechanical.size_mm: [45, 65]`
+ `pcb_board` + `patch_board.py`（M2 Ø2.2 孔）。

### Added — 对齐语义对齐嘉立创

- `_snap_grid()` 改为吸附 **10 mil（0.254 mm）**，与 EDA 默认栅格一致（实测 98 颗）；
- `_unify_passive_orientation()`：两脚无源件统一水平（0°），合法才转、不受 tidy 回滚影响
  （SMT/AOI/目检友好）；
- `tidy` 允许最多 3% HPWL 代价（视觉整齐优先），超过才回滚。

### Fixed — 贴边连接器

- 安装孔禁布半径改为 `max(2.5, d×1.3)`（原 `max(3, d×1.6)` 把 Type-C 挤出板边 4.8 mm）；
- 新增「沿边推回」收尾：离边超限的连接器按 0.5 mm 步长推回，直到贴边或推不动；
- 边缘扫描兜底：所有边 × 所有朝向 × 从一端排（`step=0.25`），比中心优先更容易塞进空隙。

### Known gaps（未完成，目标继续）

- `passive_alignment` 仍是 error（水平 51 / 竖直 34）：部分位置转不过来；
- `functional_zones` 近邻纯度 53%（仍未达 60%），块阵列 `grid_layout` 仍为实验开关。

## [1.5.9] — 2026-12-06

### Added — MAXRECTS 矩形装箱（实验，默认关闭）

- `_maxrects_free_split()` / `_maxrects_alloc()`：标准 MAXRECTS 最佳适配，
  先把连接器/安装孔/禁布当障碍切掉，再按 BSSF（短边剩余最少）给每个功能块找矩形；
- 修正「0.5 mm 吸附后越界」的判定 bug（吸附失败时回退原角，贴边优先）；
- 块内阵列允许**越出块矩形继续往下排**（rect 只是起始区），避免整块因差几毫米直接失败；
- 实测：6 个块在 attempt 1 全部拿到区域并铺进阵列（pwr 30 / mcu 15 / emi 30 /
  mot 16 / io 14 / usbc 7），但整板视觉仍是散开的，且分区纯度从 49% 降到 38%。
  **因此 `grid_layout` 仍默认关闭**，默认路径保持「货架 + tidy + 0.5 mm 栅格吸附」。

### Changed — 默认收尾

- `tidy` 允许最多 2% HPWL 变差（整齐优先），超过才回滚；
- 新增 `_snap_grid()`：整板坐标吸附到 0.5 mm 栅格（合法才动，实测 62 颗）。

## [1.5.8] — 2026-12-06

### Added — 空格图矩形装箱（实验，默认关闭）

- `_free_grid()`：把板面栅格化（0.5 mm），标黑连接器 courtyard、安装孔禁布、电感投影、
  板框外区域；`_prefix_sum()` 让「矩形是否全空」变成 O(1)。
- `_allocate_regions_largest()`（最大空矩形）与 `_allocate_regions_free()`（按目标尺寸
  扫描、离块锚点最近优先）两套分配器，配合 `_pack_blocks_iterative()` 的原因反馈：
  阵列放不下 → 加面积；分不到区域 → 缩目标；最多 3 轮，每轮前恢复现场。
- 实测：`pwr`(30) / `mcu`(15) / `mot`(16) 能整块铺进阵列，但 6 块无法同时成功；
  `grid_layout` 仍默认关闭，默认路径零回归（`ok=true`、0 重叠、HPWL −3.1%）。

### Fixed — 密度评估口径

上一版用「整条边带」估可用面积（得出 102% 不可行）过于悲观：连接器并不占满整条边。
按 courtyard 实际面积算：空格 **1584 mm²（72%）**，阵列需要 **1241 mm²**，
真实占用率 **78%**。瓶颈是**碎片化**（L 形空格），docs/PCB-RULES.md 第 F 节已更正。

### Changed

- 试过「两段式货架（IC 行 + 无源阵列）」：在 27 车板上会导致 2–6 个器件放不下，已回退，
  不留在默认路径。

## [1.5.7] — 2026-12-06

### Changed — 块级阵列布局：可跑通部分块，但整板仍做不到「全阵列」

- `_block_grid_pack()` 重写为**确定性栅格扫描**（IC 从顶往下扫、无源统一 cell、
  大件先扫位、格子用尽退化为块内扫空位），不再用「目标点螺旋」；
- 新增 `_pack_blocks_iterative()`：整板按块阵列，失败块**加面积重分**（每轮 ×1.35，最多 3 轮），
  任何一轮开始前恢复坐标/占位表，不留半成品；
- 实测（27 车 40×60 / 125 器件）：`emi` 30 颗、`mot` 16 颗能整块铺进阵列；
  `pwr/mcu/io/usbc` 仍失败（`passive_no_room` / `ic_no_room`），整板判定失败后回退货架。
- **量化结论（写进 evidence，不遮掩）**：连接器贴边后，顶部被 J4 竖放占掉 9.7 mm、
  左侧被 Type-C 占 8.0 mm；按「整条边带」估算的可用面积只有 1217 mm²，
  而各功能块铺阵列需要约 1241 mm²（≈102%）。也就是说**这块板在现有器件/封装/板框下，
  全阵列式整齐布局在几何上不成立**，不是算法调参能解决的。
- 因此 `grid_layout` 保持**实验开关、默认关闭**；默认仍是「货架 + 收尾 tidy」，
  实测 `ok=true`、0 重叠、HPWL 不倒退。

### Added — 连接器朝向修正

贴着板边的连接器若「长边朝板内」，会白吃掉一条可用带（实测 J4 在顶边竖放，进深 9.7 mm）。
现在保留（kept）分支也会沿同一条边重新找浅槽位（进深 3.1 mm），找不到才保持原样。

## [1.5.6] — 2026-12-06

### Added — 布局「整齐 / 对称」的实验路径（默认关闭，先不发布默认行为）

- `_allocate_regions()`：按面积给功能块分**宽高比合理**的矩形（列式分配 + 宽高比打分），
  替代原来会切出 5×2 窄条的递归二分。
- `_block_grid_pack()`：块内「IC 栅格扫描 + 无源统一 cell 阵列 + 大件先扫位」，
  确定性扫描，撞障碍跳下一格；整块失败自动回滚。
- `place.PlaceOptions.grid_layout / grid_repack`：实验开关，**默认 False**；
  开启后每块的成败与原因写进 `checks/place.json#blocks.*.grid`（`grid_overflow`、
  `ic_no_room`、`passive_no_room`）与 `tidy.grid_failed`。
- 当前实测（27 车 40×60 / 125 器件）：6 个块仍全部回退到货架——区域被连接器/电感
  投影区吃掉、块内面积不够铺阵列。**所以这一版不把 grid_layout 设为默认**，
  继续迭代中；其余修复不受影响。

### Fixed

- 收尾 `tidy/mirror` 若让 HPWL 变差 > 0.5% 会整段回滚（保证整齐不拿线长换）。
- 双窗口 EDA：`bridge.select_for_project()` 按工程选窗口。
- 切工程前 `save()`，避免「文件尚未保存」模态框卡死脚本。
- `draw-pcb --from-schematic`：网表从嘉立创原理图 `.enet` 导出并由 EDA 写盘
  （不再走 30 s 的 `/execute`），解析后用于 PCB 焊盘网络；导完自动切回 PCB 文档。

### Tests

- Python **199 项**通过；`node tests/plugin.test.mjs` 9 pass/1 skip；`check.mjs` 10/10。

## [1.5.5] — 2026-12-06

### Fixed — 嘉立创 autoLayout 不可用（实测）

V3.2.186 上 `pcb_Document.autoLayout()` 会把整板器件摆成一坨，并在结束后把当前文档
搞成 `documentType=0`（后续 `pcb_Primitive*` 全部返回 null），紧接着的 `autoRouting`
报 **0/83 布通**。现在：

- `jlc-auto` 的 `layout` **默认关闭**，传 `layout=true` 会被拒绝并说明原因；
  真要试必须显式 `--force-layout`。
- 布局仍由 `pcb_place` 计算（坐标写在 board.json），嘉立创只负责 45° 布线。

### Fixed — 多开 EDA 窗口时选错窗口

新增 `bridge.select_for_project(project_uuid)`：按「窗口里打开的工程 uuid」选窗口，
不再依赖 bridge 的 active。症状是双窗口时所有 PCB 图元 API 返回 null
（`Cannot read properties of null (reading 'map')`），现在 boot 前会先切对窗口。

### Fixed — 切文档前的「文件尚未保存」弹窗

`boot` 在 `openProject` 前先按当前文档类型 `save()`，避免 EDA 弹模态框把脚本卡死
（该弹窗会让后续 API 全部停在旧文档上）。

### Added — `draw-pcb --from-schematic`：网表以嘉立创原理图为准

- `sch_ManufactureData.getNetlistFile()` 把 `.enet` 写到 `checks/eda-netlist.enet`
  （几百 KB 不能走 30 s 的 `/execute`，改由 EDA 直接写盘、Python 读文件）；
- 新增 `parse_enet()`：兼容 `pins` 字典 / `pins` 数组 / `nets[]` 三种形状，
  产出 `ref → {pin: net}`，PCB 焊盘网络直接用它（实测 119 器件、311 个焊盘网络）；
- 导完网表会把原理图页切到前台，因此**必须切回 PCB 文档**再画图元，
  新增 `reopen_pcb` 步骤（否则 `pcb_Primitive*` 全部报错）。

### Added — 布局收尾：整齐 / 对称（部分落地）

- `place` 新增 `tidy` / `mirror` / `grid_repack` 三个收尾开关：
  无源件成行等间距 + 锁 0.5 mm 栅格；按网络名后缀（`_L/_R`、`_A/_B`）找对称对并镜像；
  整块「IC 一排 + 无源阵列」重排（任何一颗放不下就整块回滚）。
- **诚实状态**：整块重排目前在这块 40×60/125 器件板上全部因「区域装不下阵列」失败，
  只有行对齐生效（31 行 / 18 位移）；`grid_failed` 会写进 `checks/place.json`，不遮掩。
- 收尾若让 HPWL 变差超过 0.5% 会整段回滚，保证「整齐不拿布线长度换」。

### Tests

- Python **199 项**通过；`node tests/plugin.test.mjs`、`node scripts/check.mjs`。

## [1.5.4] — 2026-12-06

### Added — 规范清单可执行化（用户 2026-12-06 清单）

`python/pcbforge/design_audit.py` 从 11 条扩到 **16 条**，并按清单重定级（见
[docs/PCB-RULES.md](./docs/PCB-RULES.md)）：

- 新增 `functional_zones`（功率/模拟/数字/接口分区，5 近邻纯度 ≥60%）、
  `power_test_points`（电源轨测试点）、`silk_over_pad`（丝印压焊盘）、
  `footprint_library`（自制封装占比）、`track_angle_style`（90° 占比 ≤25%、锐角=0）。
- 新增 `RULE_POLICY`：清单里要求的条目**没达标就是 error**，直接进 P6/P8 门控——
  `passive_alignment`、`repair_clearance`、`connector_sides`、`rounded_outline`、
  `power_via_current`、`thermal_copper`、`track_angle_style` 等从 warn 升为 error。

### Added — 工具流程开关

- `python/pcbforge/settings.py` + `$DSH_HOME/.pcbforge/config.json`：
  `eda_backend = jlc（默认）/ kicad / none`、`auto_close`（默认开）。
  `PCB_FORGE_EDA_BACKEND` 环境变量优先。
- `pcb_eda action=config backend=... auto_close=...`：读写开关；
  面板「默认 EDA：嘉立创 / 本地 KiCad / 禁用联调 / 用完回收 / 不回收」。
- `pcb_eda action=close`：关闭本工具打开的 EDA 标签页（`dmt_EditorControl.closeDocument`）
  并可切回指定工程；`draw-pcb` 结束在 `auto_close` 开启时自动回收，避免标签页越堆越多。
- 面板新增「关 EDA 标签页」按钮。

### Docs

- 新增 [docs/PCB-RULES.md](./docs/PCB-RULES.md)：把两份清单逐条映射到
  「机器判据 → check id → 等级 → 门控」，并明确列出**还不能自动判、必须人工**的条目
  （功率环路、温升、datasheet 逐脚、结构干涉），不假装通过。

### Tests

- Python **196 项**：`test_design_audit.py` 新增 6 项（规则等级、直角走线、丝印压盘、
  电源测试点、自制封装、策略覆盖）；`test_settings.py` 新增 5 项（默认值、读写、
  env 覆盖、非法值、关闭标签页）。

## [1.5.3] — 2026-12-06

### Fixed — 原生直画真的能画完（实测 EDA V3.2.186）

上一版 `draw-pcb` 报“125 器件 / 222 走线 / 97 过孔”，回读却是 0 图元。复现后确认是两件事：

- `pcb_Document.importChanges()` 在这个版本**返回 true 但不导任何器件**（4 种调用姿势都试过，
  回读 `pcb_PrimitiveComponent.getAll()` 恒为 0）；旧实现靠它取器件，所以整块板是空的；
- 旧实现把 125 器件 + 222 走线 + 97 过孔塞进**一次** `/execute`，而 Run API Gateway 的
  `/execute` **固定 30 s 超时**，必然超时丢结果。

现在 `draw-pcb` 改成**完全原生直画**（新模块 `python/pcbforge/eda_build.py`）：

- 工程上下文来自 `checks/eda-schematic.json`（`schematic --yes` 落图时记录的 `eda_project.uuid`），
  不再用“当前打开的工程”——旧实现会把板画进用户工程；
- `dmt_Pcb.createPcb` → `openDocument` → `pcb_Layer.setTheNumberOfCopperLayers(N)`（4 层板开内层）；
- 板框：`pcb_MathPolygon.createPolygon` + `pcb_PrimitivePolyline.create('', 11, ...)`；
- 器件：`lib_Device.search(mpn)` → `pcb_PrimitiveComponent.create(dev, layer, x, y)` →
  `toAsync().setState_Designator/Rotation.done()`；
- 焊盘网络：`comp.getAllPins()` → `pin.toAsync().setState_Net(net).done()`；
- 走线/过孔：`pcb_PrimitiveLine.create(net, layer, …)` / `pcb_PrimitiveVia.create(net, …)`；
- 全部**分批**（器件 5、焊盘 24、走线 20、过孔 25、库搜索 12 MPN），失败自动折半重试，
  单次调用压在 25 s 以内；`save` 后**回读计数**并写 `checks/eda-pcb.json#verified`。

### Fixed — 层号与坐标

- 层号按 `EPCB_LayerId`：`TOP=1 / BOTTOM=2 / INNER_n=14+n`（In1=15、In2=16）/ `BOARD_OUTLINE=11`；
  旧实现把所有非顶层走线都画到 2 层，4 层板的内层走线全丢。
- 坐标单位 mil，且 JLC 画布 y 向下：`y_jlc = -y_mm × 39.3701`（用导入板 C1 的
  `(762, −799)` mil ↔ `board.json` `(19.36, 20.29)` mm 校验）。

### Fixed — `jlc-auto` 不再被 30 s 超时截断

`autoRouting` 是长任务（文档写死 900 s 上限）。现在改成「启动不 await + 轮询
`window.__pf.route`」，按 `startAutoRouting` 不可用时的兜底方案实现；层表按 `board.stackup`
的铜层给（4 层 = `[1, 15, 16, 2]`），默认不再自动布局（直画已经按 board.json 摆好）。

### Changed

- `workflow mode=both` 固定新建 `PCBForge-<工程>-<stamp>`，不再复用用户当前工程
  （实测 1.5.2 会把 7 页原理图写进用户工程“穿针引线组”）。
- 面板新增「直接画到 JLC」按钮（确认后 `yes=true` 写入）；`lib/index.js` 的
  `eda-draw-pcb` 任务透传 `--yes`。
- 文档 `docs/EDA.md` 重写「JLC 主工作流」：写清 importChanges 实测不可用、
  直画调用链、层号/单位、分批与超时。
- 测试：Python **185 项**（新增 `tests/test_eda_build.py` 9 项：层号、y 取反、
  走线拆分、焊盘网络、上下文解析）。

### 实测结果（`02-项目/27智能车/sc2027-integrated`）

- 新工程 `PCBForge-sc2027-integrated-20261206-175230`，PCB `28ef4188a5e161dd`；
- 器件 **119/125**（6 颗 MPN 库内没有：C5、J20、R36–R39）、走线 **317/317**、过孔 **116/116**、
  焊盘挂网 **320** 个；器件坐标/角度/层与 board.json 逐颗比对 **0 偏差**。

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
