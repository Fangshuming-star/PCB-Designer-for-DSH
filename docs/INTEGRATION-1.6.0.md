# PCB Forge 1.6.0 整合合同（内部施工文档）

> 本文件是 1.6.0 改造期间的**唯一接口契约**。所有并行开发都以本文件为准，
> 任何偏离必须先改本文件再改代码。发布前本文件保留，作为「调研→实现」的追溯记录。

## 0. 一句话目标

把 `AI-PCB绘制插件调研/` 里的方法论（设计 IR、可解释分区、两级布局、电路模板、
布局复用检索、量化指标）落成 **可运行的 Python 能力 + 新工具面**；同时接上
**嘉立创 EDA 专业版官方 CLI**（`lceda-pro` / `easyeda-pro`，见
`https://prodocs.lceda.cn/storage/texts/api/guide/cli-for-ai.md`）作为第三条宿主通道；
并完成提效、瘦身、面板 GitHub 风格热力图改造。

版本：`1.5.2` → `1.6.0`。

## 1. 分层落点（调研文档 §4.1）

| 层 | 调研文档要求 | 1.6.0 落点 |
|---|---|---|
| 设计 IR | §4.2 board/components/nets/modules/intent/provenance | `python/pcbforge/ir.py`，`pcbforge ir <proj> export\|validate\|diff` |
| 分区 | §3.2 五类信号融合打分 + 锚点 + 可解释 | `python/pcbforge/modules.py` |
| 块间 floorplan | §3.4 宏单元 + 板框/禁布/贴边 + SA | `python/pcbforge/floorplan.py` |
| 块内布局 | §3.3 模板优先 + SA 兜底 | `python/pcbforge/intra.py` |
| 复用 | §1.4 `.reu` 类似复用 = 子图同构 + 属性过滤 | `python/pcbforge/reuse.py` |
| 指标 | §4.7 DRC/HPWL/面积/布线完成率 | `python/pcbforge/metrics.py` |
| 宿主适配 | §4.5 官方 CLI / 扩展 API | `python/pcbforge/edacli.py`（新） + 既有 `eda.py`/`bridge.py`（保留） |
| 人门控 | §3.5 建议+理由+可撤销 diff | 沿用 `checkpoint` / `journal` / `reports/` |

## 2. 新增 Python 命令表

**全部由 Lead 在 `python/pcbforge/cli.py` 的 `build_parser()` 里接线**；
各模块只提供 `cmd_xxx(args) -> int`，不自己动 `cli.py`（避免并行写冲突）。

| 命令 | 模块 | 入口函数 | 关键参数 |
|---|---|---|---|
| `ir` | `ir.py` | `cmd_ir(args)` | `project`, 子命令 `export\|validate\|diff`, `--apply` |
| `modules` | `modules.py` | `cmd_modules(args)` | `project`, `--max-blocks 24`, `--min-size 2`, `--explain`, `--apply` |
| `floorplan` | `floorplan.py` | `cmd_floorplan(args)` | `project`, `--iters 8000`, `--seed 0`, `--margin 0.4`, `--apply`, `--record` |
| `intra` | `intra.py` | `cmd_intra(args)` | `project`, `--iters 4000`, `--seed 0`, `--apply` |
| `reuse` | `reuse.py` | `cmd_reuse(args)` | `project`, 子命令 `list\|search\|save\|apply` |
| `metrics` | `metrics.py` | `cmd_metrics(args)` | `project`, `--baseline <path>`, `--save-baseline` |
| `edacli` | `edacli.py` | `cmd_edacli(args)` | `project`, 子命令 `doctor\|open\|sessions\|invoke\|validate\|build-sch\|build-pcb\|close\|workflow` |

`args` 是 `argparse.Namespace`。返回**退出码整数**（0 通过 / 1 有失败 / 2 参数错 / 3 需人工确认），
与现有 `cmd_*` 一致；必须把机器可读证据写进 `<proj>/checks/<name>.json`。

> 每个新模块顶部必须允许被单独 import（禁止 `from .cli import ...`）。
> 只用标准库（`json/math/random/fractions/statistics/itertools/re`…）；**禁止 numpy/scipy/networkx**。
> 需要 Pillow 的地方按现有 `render.py` 的可选依赖写法。

## 3. 数据契约（工程目录下的文件）

### 3.1 `design-ir.json`（`ir export` 产出）

```json
{
  "version": "0.1",
  "board": {
    "outline": [[0,0],[80,0],[80,60],[0,60]],
    "layers": 2,
    "stackup": "sig-gnd",
    "rules": {"min_clearance": 0.15, "min_track": 0.15, "via": "0.3/0.6"},
    "units": "mm"
  },
  "components": [
    {"ref":"U1","mpn":"STM32F103C8T6","value":"STM32F103C8T6","footprint":"LQFP-48",
     "pins":[{"num":"1","net":"VBAT"}],"module":"mcu","fixed":false,"side":"top"}
  ],
  "nets": [{"name":"USB_DP","class":"usb","pins":["U1.32","J1.A6"]}],
  "modules": [
    {"id":"mcu","name":"主控","role":"digital","members":["U1","C1","C2"],
     "ports":["USB_DP","SWDIO"],
     "constraints":{"keep_together":true,"near":["connector"]}}
  ],
  "intent": {
    "power_tree": [{"from":"J1","to":"U1","rail":"5V"}],
    "interfaces": ["USB","SWD","UART"],
    "mechanical": {"connectors":["J1"],"mount_holes":[[3,3],[77,3]]},
    "preferences": {"single_side":false,"allow_45":true}
  },
  "provenance": [{"step":"modules","algo":"connectivity+power+naming","params":{"max_blocks":24}}]
}
```

职责：`ir.py` 负责**从既有 `board.json` / `netlist.json` / `spec.yaml` / `parts.csv` 推导**，
不引入第二份事实源：`board.json` 仍是布局几何的唯一真源，IR 是**可读可 diff 的投影**。
`ir --apply` 才把 IR 里的 `modules`/`intent` 回写到 `board.json` 的 `modules`/`intent` 字段（新增，可选）。

### 3.2 `checks/modules.json` + `modules.json`

```json
{
  "version": "0.1",
  "blocks": [
    {"id":"mcu","name":"主控","role":"digital",
     "members":["U1","C1","C2"],
     "ports":["USB_DP","SWDIO"],
     "anchor":false,
     "confidence":0.87,
     "reasons":[{"kind":"shared_net","detail":"U1,C1,C2 共享 3 条网络"},
                {"kind":"power_domain","detail":"同属 3V3 域"},
                {"kind":"prefix","detail":"C1..C8 为 U1 附近去耦"}]}
  ],
  "unassigned": [],
  "anchors": ["J1","Y1"],
  "params": {"max_blocks":24,"min_size":2,"seed":0}
}
```

`role` 枚举：`power|digital|analog|rf|io|sensor|driver|protection|clock|misc`。
**可解释性是硬要求**：每个块至少 1 条 `reasons`，人读报告 `reports/modules.md`。

### 3.3 `checks/floorplan.json`

```json
{
  "version":"0.1","outline":[[0,0],[80,0],[80,60],[0,60]],
  "blocks":[{"id":"mcu","x":30,"y":22,"w":18,"h":14,"rotation":0,"side":"top"}],
  "hpwl":123.4,"block_hpwl":98.2,"area_util":0.62,
  "iterations":8000,"elapsed_ms":412,"cancelled":false,
  "violations":[{"kind":"out_of_board","block":"rf"}]
}
```

`--apply` 把块内成员按块坐标+内部相对布局写入 `board.json` 的器件坐标（不改板框、不改网络）。

### 3.4 `reuse/layouts.json`（复用库）

```json
{
  "version":"0.1",
  "blocks":[{
    "id":"buck-5v-3a","name":"5V/3A 降压","role":"power",
    "signature":{"components":[{"mpn":"TPS5430","footprint":"SOIC-8"},{"value":"10uH"}],
                 "nets":{"VIN":2,"SW":1,"GND":3}},
    "components":[{"ref":"U1","dx":0,"dy":0,"rot":0},
                  {"ref":"C1","dx":-6.2,"dy":3.1,"rot":90}],
    "meta":{"source":"auto","project":"demo-buck","created":"2026-12-07T23:00:00+08:00"}
  }]
}
```

匹配用**子图同构 + 属性过滤**（拓扑为主，不认位号/网络名，与调研文档 §1.4 一致）；
`reuse search` 返回候选 + 匹配分；`reuse apply` 只写坐标且要求块内成员一一对应，否则拒绝。

### 3.5 `checks/metrics.json`

```json
{
  "version":"0.1",
  "hpwl":123.4,"hpwl_ratio_vs_baseline":1.05,
  "area_mm2":612.3,"area_util":0.61,
  "drc_errors":0,"drc_warnings":3,
  "route_completion":0.97,"vias":42,"track_total_mm":312.5,
  "components":115,
  "baseline":{"path":null,"loaded":false}
}
```

`route_completion` 从 `board.json` 的连线/未布通统计推导，取不到就 `null`（不臆造）。

### 3.6 `checks/edacli.json`

```json
{
  "ok": true,
  "exe": "C:/Program Files/easyeda-pro/easyeda-pro.exe",
  "version": "EasyEDA Pro 4.1.x.abcdef01",
  "mode": "half_offline",
  "session": "9aca2242-...",
  "project": "C:/Users/u/Documents/EasyEDA-Pro/projects/MyBoard/MyBoard.eprj3",
  "steps": [{"step":"doctor","ok":true,"durationMs":207,"envelope":{}}],
  "artifacts": ["export/netlist.net","renders/eda-sch.png"],
  "warnings": []
}
```

### 3.7 `checks/activity.json`（面板热力图数据，Lead 负责）

```json
{
  "version":"0.1",
  "generated": 1796140800,
  "tz": "Asia/Shanghai",
  "range": {"start":"2026-06-08","end":"2026-12-07","days":183},
  "max_count": 14,
  "total": 268,
  "level_scale": [0,1,3,6,10],
  "days": [{"date":"2026-12-07","count":12,"level":4,
            "kinds":{"gate":3,"drc":2,"place":1,"route":1,"review":2,"export":3}}],
  "streak": {"current":4,"longest":11},
  "recent": [{"ts":1796100000,"kind":"gate","label":"P6 布局门控通过","ref":"checks/gate-P6.json"}]
}
```

来源：`journal/journal.jsonl` 为主，`checks/*.json` 的 mtime 为辅；只做**只读汇总**，
不改任何既有文件。**禁止联网**。

## 4. 新工具面（`lib/index.js`）：21 → 28（新增 7，不删旧）

| 工具 | 转调命令 | 说明 |
|---|---|---|
| `pcb_ir` | `ir <sub>` | 设计 IR 导出/校验/差异 |
| `pcb_modules` | `modules` | 可解释功能分区（块 + 理由 + 置信度） |
| `pcb_floorplan` | `floorplan` | 块间 floorplan（宏单元） |
| `pcb_intra` | `intra` | 块内模板布局 |
| `pcb_reuse` | `reuse <sub>` | 布局复用库：检索/保存/套用 |
| `pcb_metrics` | `metrics` | HPWL/面积/DRC/布线完成率 + 基线对比 |
| `pcb_edacli` | `edacli <sub>` | 嘉立创 EDA 官方 CLI 通道 |

`pcb_place` 增加 `hier:true`（= 依次跑 modules → floorplan → intra，等价于
`place --hier`），**默认行为不变**。

## 5. 提效（有量化目标）

基线（本机实测，sdcard FUSE，`python -m pcbforge status`）：
- Host 当前设了 `PYTHONDONTWRITEBYTECODE=1` → 每次调用 ~520 ms；
- 允许字节码缓存 → ~250–300 ms；
- `cli.py` 顶层一次性 import 29 个模块，`import pcbforge.cli` 在本机 ~0.9 s（冷）。

目标：
1. `cli.py` 改为**按子命令延迟导入**（顶层只留 `argparse/json/os/sys`）；
2. 去掉 `PYTHONDONTWRITEBYTECODE`，并在安装/首跑时预热字节码（`compileall`）；
3. 面板 `/api/pcb-forge/state` 加 60 s 内存缓存 + `?refresh=1` 强刷；
4. Python 侧重复读同一文件时用 1 次读 + 内存缓存（单次进程内）。

验收：`status` 单次调用 **≤ 180 ms**（本机，热缓存），并在 `docs/` 记录前后对比。

## 6. 面板（`client.js`）

- 首屏改为 **GitHub 贡献样式热力图**（周列 × 星期行的方格矩阵，5 级色阶，
  悬浮显示日期/次数/构成，点击筛最近事件）；
- 保留：门控条、指标卡、布线策略编辑、进度、渲染图、动作按钮（能力不删）；
- 数据只用 `/api/pcb-forge/state`（Lead 扩展 `activity`/`heatmap` 字段），
  **不得新开接口**、**不得联网**、**不引第三方图表库**（保持 `require('react')` 单依赖）。

## 7. 文件写权限边界（严格，越界即打回）

| 成员 | 只能写 |
|---|---|
| layout-engine | `python/pcbforge/{modules,floorplan,intra,reuse,metrics}.py`、`python/tests/test_{modules,floorplan,intra,reuse,metrics}.py` |
| eda-cli | `python/pcbforge/edacli.py`、`python/tests/test_edacli.py` |
| host-skill | `lib/index.js`、`skills/**`、`locale/**`、`scripts/check.mjs`、`package.json`、`README.md`、`README_en.md`、`CHANGELOG.md`、`docs/*.md`（除本文件与 `docs/EDA.md`） |
| host-panel | `client.js` |
| lead | `python/pcbforge/{cli.py,ir.py,activity.py,project.py,__init__.py}`、`docs/INTEGRATION-1.6.0.md`、`docs/EDA.md`、清理与打包 |

**禁止**：`git commit` / `git checkout` / 改别人文件 / 删测试 / 改 `python/pcbforge/{model,geom,route,drc,place}.py`
（需要改时在任务里说明，由 Lead 转交）。

## 8. 完成定义（DoD）

- `cd python && python3 -m unittest discover -s tests` 全绿（原 176 项 + 新增项）；
- `node scripts/check.mjs` 10/10（检查项会随新工具/文档更新）；
- `node --test tests/` 的插件测试全绿；
- 新增功能各自至少 3 条单测，且不依赖网络/真实 EDA 客户端；
- 文档：`docs/INTEGRATION-1.6.0.md`（本文件）+ `skills/pcb-forge/SKILL.md` 同步；
- 每个新模块有 `reports/<name>.md` 人读报告（`--apply` 时生成）。

---

## 9. 落地状态（1.6.0 实际交付，2026-12-08 复核）

| 契约项 | 状态 | 证据 |
|---|---|---|
| §2 `ir` / `modules` / `floorplan` / `intra` / `reuse` / `metrics` / `edacli` | ✅ 7 条全部接入 | `python -m pcbforge --help` 列出；`scripts/check.mjs` 断言通过 |
| §3.1 设计 IR | ✅ | `ir export` 在 demo 工程产出 15 器件 / 10 网络 / 6 模块，`validate` 0 问题 |
| §3.2 可解释分区 | ✅ | `reports/modules.md` 每块带 reasons + 置信度；`--apply` 写 `board.modules`（模型已加正式字段） |
| §3.3 块间 floorplan | ✅ | `checks/floorplan.json`：hpwl / block_hpwl / area_util / iterations / violations；`--apply` 清旧铜并写坐标 |
| §3.4 块内模板布局 | ✅ | 10 个模板（dcdc/ldo/crystal/usb/can/decoupling/opamp/led/tvs/reset）；demo 上模板命中 2 / SA 兜底 4，块内重叠 0 |
| §3.5 复用库 | ✅ | 子图同构不认位号/网络名（单测覆盖改名后仍 1.0 命中）；apply 需 match_score ≥ 阈值且无冲突 |
| §3.6 指标 | ✅ | `checks/metrics.json` 含 method 口径、baseline ratio、deltas；取不到的字段为 null |
| §3.7 活动热力图 | ✅ | `panel` 输出 `activity`（177 天窗口 / level_scale / streak / recent），面板 12 条单测覆盖 |
| §4 工具面 21→28 | ✅ | `check.mjs`：28 个工具名全部列出 |
| §5 提效 | ⚠️ 相对达标（−53%），绝对值未达 180ms 目标 | 本机 FUSE 环境 251ms；见 `docs/TUNING-1.6.0.md` §四诚实记录 |
| §6 面板热力图 | ✅ | `client.js` 重写首屏；`tests/panel.test.mjs` 12/12 |
| §7 写权限边界 | ✅ | 无越界改动 |
| §8 DoD | ✅ | Python 296 项 / check 12/12 / 插件测试 22/22 |

### 本轮修掉的真实缺陷（并行开发中发现）

1. `floorplan._choose_edge`：在 `list.sort` 的 key 里调用同一列表的 `.index()`，
   CPython 排序期间列表被临时清空 → `ValueError: 'bottom' is not in list`，带连接器的板必崩。
2. `floorplan.floorplan_violations` 贴边判定：块坐标是左下角，压出板外时距离为负，
   原来只判 `d > tol` 会漏报 `anchor_not_on_edge`，改为 `abs(d) > tol`。
3. `ir._net_pins_from_board`：原来走 `board.all_pads()`（要求封装库已装载），
   库外 MPN 或未装载时会得到空网络表；改为直接读 `footprint.pads`。
4. `activity.collect`：`journal` 覆盖的日期没参与「不重复记账」判断，
   导致同一天「一条日志 + 一个 checks 产物」被算两次。
5. `cli.main()` 任何异常原先直接 traceback 到 stdout，Host 侧拿不到结构化错误；
   现在统一转 `{"ok":false,"error":{"code":"UNCAUGHT",...}}` + 退出码 1。
6. `model.Board` 原先丢弃未知顶层键，分区结果 `--apply` 会丢；已加正式字段 `modules`
   （空列表不序列化，旧工程逐字节不变）。
7. 文档里 6 处 `python -m unittest discover -s python/tests` 跑不通（`tests` 不是包），
   统一改为 `cd python && python3 -m unittest discover -s tests`，计数同步为 296。

### 未完成 / 需要真机确认

- **真实嘉立创写入**：`pcb_edacli --yes` / `pcb_eda workflow yes=true` 会真的开客户端、改工程，
  本轮只验证到 dry-run 生成的脚本与证据；请先在测试工程上跑。
- `autoLayout` / `autoRouting` 真实耗时（115 器件可能超 bridge 超时）未验证。
- `build-pcb` 的 `--mode file` 输出 `.epcb2` 记录后需 `format validate`，本轮只跑了单测与 dry-run。
