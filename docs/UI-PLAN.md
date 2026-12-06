# PCB Forge 交互面板（UI 方案）

> **状态（v1.4.0）**：左侧导航「PCB Forge」整页已实现，含总览/网络拓扑/器件-网络关系/
> DRC 热力/布线策略/AI 动作六个视图；策略编辑（方法勾选 + 六轴滑条 + 拖拽排序）保存到
> `board.json.route.policy`；布线进度条与取消/续跑。图形化手法见 `docs/GRAPHICS.md`，
> 策略规范见 `docs/ROUTE-POLICY.md`。
>
> 目标：给 PCB 工程一个**实时工作台**——看得到 AI 走到哪一步、画了什么、错在哪，
> 并且能在 AI 画的同时改它画错的地方。

## 一、形态

- **位置**：右侧栏一个独立 tab（`sidebar.right.pane.tab`），和"上下文/PPT"同级；不占用对话区。
- **技术**：`dsh.client` 客户端模块，React 来自宿主模块表（不打包 React），纯 `h()` 手写组件。
- **数据**：Host 插件注册同源 HTTP 路由（`ctx.connection.fetch.register`），前端轮询/按需刷新。
- **离线**：所有渲染在本地；不依赖 CDN、不依赖 Mermaid 运行时（图由 Host 生成 SVG）。

## 二、面板分区（对应你截图里的那些块）

| 区域 | 内容 | 操作 |
|---|---|---|
| ① 工程头 | 工程名、阶段、板尺寸、叠层 | 「切换工程」「刷新」 |
| ② 阶段门控 | P0–P9 十个方块（绿/红/橙/灰）+ 当前卡点 | 点方块 → 看该阶段证据与检查项 |
| ③ 指标 | 器件/网络/走线/过孔/铺铜、DRC error/warn/info、布线成功率 | 点击跳到对应报告 |
| ④ 规划图 | **Mermaid 源码 + 自渲染 SVG**（P0→P9 链路，失败/阻塞高亮） | 「复制 Mermaid」「下载 SVG」「重算」 |
| ⑤ 动作时间线 | 最近 N 次 `pcb_*` 调用：时间、工具、参数摘要、耗时、ok/失败原因 | 展开看完整 JSON；「只看失败」 |
| ⑥ 编辑区 | 器件表（ref/x/y/角度/面）、走线表（net/层/宽） | 改值 → 校验 → 保存（写 board.json）→ 自动重跑 DRC |
| ⑦ 状态条 | 后台任务（route/drc 运行中）、最后更新时间、错误 | 「停止」「重跑」 |

## 三、Host 侧接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/pcb-forge/api/state?project=` | 聚合返回：阶段/门控/统计/DRC/最近动作/规划图（Mermaid + SVG） |
| GET | `/pcb-forge/api/actions?project=&limit=` | 动作时间线（来自 `.pcbforge/actions.jsonl`） |
| GET | `/pcb-forge/api/board?project=` | 器件与走线（可编辑字段） |
| POST | `/pcb-forge/api/board` | `{project, ops:[{ref,x,y,angle}]}` → 校验（板内/不重叠）→ 写 board.json |
| POST | `/pcb-forge/api/run` | `{project, task:"drc"|"place"|"route"|"export"}` → 复用 CLI，返回任务 id |
| GET | `/pcb-forge/api/job?id=` | 任务进度/日志尾 |

**动作来源**：插件在每个 `pcb_*` 工具执行前后记一条 `{ts, tool, args, ok, ms, error}`，
追加到 `<project>/.pcbforge/actions.jsonl`，面板读它——这就是"查看 AI 动作"。
不读模型上下文，不依赖 DSH 内部事件，跨会话也能回看。

## 四、编辑与校验（关键：不能改坏板）

1. 前端只提交**白名单字段**（x/y/angle/面/线宽），Host 端用 Python 引擎的模型加载，逐项校验：
   - 是否在板框内、是否与其它器件 courtyard 重叠、角度是否 90 的倍数；
   - 走线宽度是否 ≥ 板厂最小线宽，改动是否破坏连通性。
2. 校验失败**整批拒绝**并返回具体条目（哪个 ref、哪条规则），不写盘。
3. 保存成功 → 自动触发一次 `drc`，面板刷新指标；**不自动改走线**（避免 AI 与人的改动互相覆盖）。
4. 改动写入 `journal`（`event: "manual-edit"`），可追溯、可回滚。

## 五、AI 协同规则

- 面板只做"提出修改 + 触发检查"，**不自动重布线**；重布线仍由模型/用户显式发起。
- 每个手动改动都会在动作时间线里留痕，AI 下一步能读到"用户刚改了什么"。
- 规划图只在**完整方案已生成**后显示：图的数据源是 `spec.yaml` + 门控，未 plan 的工程显示"尚未规划"。
- 编辑期间如果 AI 正在跑 route，面板进入只读并提示"AI 正在布线，完成后可编辑"。

## 六、分期

| 版本 | 内容 | 依赖 |
|---|---|---|
| **v1** | 右栏 tab：工程头 + 门控 + 指标 + 规划图（SVG/Mermaid）+ 动作时间线 + 刷新/跑 DRC | 已有引擎；新增 Host 路由与 client.js |
| **v2** | 器件/走线编辑器（白名单字段 + 校验 + 自动 DRC）、任务进度条 | v1 |
| **v3** | 图上拖拽、与 AI 对话联动（"帮我把 U1 往左挪 2mm"→ 面板预演 → 确认） | v2 |

## 七、验证方式

- Host 路由：`curl http://127.0.0.1:55494/pcb-forge/api/state?project=...` 返回 JSON；
- 客户端：`/dsh-client/<package>/client.js` 可加载、无 console 错误；
- 面板：在 DSH 右侧栏打开 PCB tab，逐块核对（截图留档）；
- 回归：`node tests/plugin.test.mjs`、`node scripts/check.mjs`、Python 172 项。

## 八、边界

- 不修改宿主页面结构，不读别的插件 DOM；
- 不新增 npm 依赖（避免构建链）；
- 面板不联网，只走本机同源路由；
- 编辑只改 board.json 的白名单字段，不改封装库与规则。
