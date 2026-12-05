# 布线完整性：分段、失败清理、进度口径与回滚边界

> v1.4.1 起，自动布线对「这一轮到底布通了什么」负责：分段可以停、可以续，
> 失败/取消/超预算时**不留脏铜**，进度只数布通的网络，统计不出现负数，
> 过孔不会因为反复失败而越积越多。
> 本文取代 `docs/ROUTE-POLICY.md` 第 6 节的进度描述（旧文只列了字段名，没定义
> `done` 到底是「布通」还是「尝试」——这正是事故的根因）。

## 1. 一次真实事故（回归样本）

工程：40 × 60 mm、115 个器件、80 个网络（SC2027 穿针引线板）。

| 现象 | 实测值 |
|---|---|
| `checks/route.json` | `nets_routed: 0`、`nets_failed: 76`、`tracks_added: -17`、`vias_added: 13`、`seconds: 75.97`、`remaining: 8` |
| `board.json` 实际铜 | 158 段走线 / 240 个过孔（上一轮遗留） |
| 连通性检查 | 77/80 网络断开 |
| DRC | `net_not_routed` 77、`hole_to_hole` 10、`inductor_keepout` 6 |
| `checks/route-progress.json` | `done: 80, total: 80, percent: 100`，但 `result.nets_routed: 0` |
| 工具调用 | 445 s 被 abort，`route.json` 已写盘，没有 checkpoint / 回滚 |

三个独立缺陷叠在一起：

1. **进度口径错**：`done` 记的是「尝试过的网络数」。24 次尝试、0 次布通，进度条照样往 100% 走。
2. **统计口径错**：`tracks_added = len(board.tracks) - before`。rip-up 会拆掉**以前成功**的走线，
   `after < before` 就出现 `-17`。负数不是「少布了 17 根」，而是「拆掉的比新加的多」。
3. **失败残留**：rip-up 只摘 `track` 不摘 `via`，失败网络的过孔永远留在板上；
   同时，试布阶段（staged）的过孔不在 `via_index` 里，同一个网络连续两次连接可能把两个孔
   打在几乎同一位置——`hole_to_hole` 的来源。

## 2. 分段（chunk）与续跑（resume）

相关参数（`RouteOptions`）：

| 参数 | 语义 |
|---|---|
| `max_nets` | 单段最多**尝试**多少个网络。按尝试数切段，因为时间预算按尝试消耗，不按成功 |
| `progress_base` / `progress_total` | 续跑时带入的历史完成数 / 整个任务的总网络数（只影响进度显示） |
| `only_nets` | 本轮只布这些网络。**它同时是清理与回滚的 scope**（见 §4） |
| `time_budget` | 秒；0 = 不限。到点在网络边界或 A* 检查点停 |
| `cancel_file` | 文件出现即停（面板「取消布线」写 `<工程>/.pcbforge/route.cancel`） |
| `progress_path` | `checks/route-progress.json`，面板/CLI 读的同一份 |

停止点只有三类：

* **网络边界**：每布完一个网络检查一次 `time_budget` / `cancel_file` / `max_nets`；
* **A* 检查点**：每 2048 次迭代检查一次（长网络不会跑满 300 k 次迭代才响应取消）；
* **线视平滑检查点**：每 64 个折点检查一次；被取消时直接返回原始 A* 路径
  （它本来就是合法路径），不再做 O(路径长²) 的平滑采样。

响应上限是「一条连接 + 一次提交」：大板上允许几十秒的过冲（真实 40×60 板上约 10–20 s），
但不会像旧版那样一条长线的平滑独占好几分钟。rip-up 之后如果已经超预算，
会跳过整板距离场重建直接进收尾（省 2–5 s）。

停止后的落盘结果（`route.py` 写进度，CLI 收尾写 `checks/route.json`）：

* `checks/route.json`：`partial: true`、`resumable: true`、`stopped_reason`、`remaining`；
* `checks/route-progress.json`：同样口径，`phase: "paused"`、`percent < 100`；
* `board.json`：**只保留布通的铜**（见 §3），下次 `--resume` 从 `remaining` 继续。

`remaining` 是「还没布通、下一轮应该再试」的清单：**去重**、保持策略顺序，包含
「试过但失败」的网络（否则改完策略也无法重试）。其中一次都没试过的子集另写在
`remaining_untried` 里。

## 3. 失败清理（`clean_failed=True`，默认开）

每次 `route_all()` 结束——成功、失败、取消、超预算、分段到点——都做同一套收尾：

1. **基线快照**：布线开始前记下 `board.tracks` / `board.vias` 的**对象身份**
   （`id()` 集合，列表本身也留一份）。resume 时这些就是「上一次已经成功的旧铜」，
   一根都不许删。
2. **成功集合**：本轮 `route_net()` 返回 `ok=True` 且此后没有被 rip-up 作废的网络。
   rip-up 拆网络时同步把它的「已布通」状态清掉，避免「结果说布通、板上其实没铜」。
3. **清本轮新增的失败铜**：只删同时满足三个条件的对象——
   * 不在基线里（本轮新增）；
   * 所属网络在本轮 scope 内；
   * 所属网络不在成功集合里。
   成功网络、scope 外网络、GND 交铺铜的缝合孔都不动。
   删除按对象身份（`id`）做：`Track`/`Via` 是 `eq=True` 的 dataclass，
   `list.remove()` 会误删**等值的另一根线**（比如几何完全重合的历史铜）。
4. **零成功回滚**（`rollback_failed=True`，默认开，见 §6）。
5. **清孤儿过孔**：失败网络里「没有任何走线支撑」的过孔（含历史遗留）一并删掉。
   一个孔只有在连接两层走线时才有意义；失败网络的孤儿孔除了制造 `hole_to_hole`
   没有任何作用。放在回滚之后跑，回滚恢复的历史孤儿孔也会被收掉。

配套的两处修改：

* **试布阶段全部 staged**：`_route_net_once()` 只把铜临时挂到 board 上供后续连接计算，
  成功才 `_register_track/_register_via` 落进距离场/孔索引；失败、取消、超预算直接摘掉。
  距离场因此不会被失败尝试污染，也不必每个失败网络重建整板。
* **rip-up 整网拆**：先前的实现只删 `track`，被拆网络的过孔留在板上（重新排队后若再失败，
  这些孔就成了永久的孤儿孔）。现在按网络拆 `track + via`，且只拆
  **本轮 scope 内**的非电源网络（最多 6 个），resume 时绝不碰 `only_nets` 之外的旧铜。

如果 `route_all()` 中途抛异常（包括宿主工具超时把异常抛进 Python），路由循环外层的
`except BaseException` 会先跑同一套清理 + 零成功回滚，再原样抛出——不会把「半张网 +
孤儿孔」留给下一次运行。进程被 SIGKILL（没有 Python 栈可跑）时无法收尾，
这时板上会留下本轮已登记的铜，但下一次 `pcbforge route`（不带 `--keep`/`--resume`）
会先 `unroute` 清空，`--resume` 则会从进度文件的 `remaining` 继续。

## 4. scope：`only_nets` / resume 的边界

`scope` 就是本轮 `order`（`only_nets` 过滤、GND 过滤之后的网络列表）。三处用到它：

* rip-up 只拆 scope 内网络；
* 失败清理只删 scope 内、未成功、本轮新增的铜；
* 孤儿孔清理只扫 scope 内的失败网络。

因此 `pcbforge route --resume` 不会把上一段已经成功的 `PWR` / `SIG` 拆掉或清掉，
`pcbforge route --nets UART_TX,UART_RX` 的调试重布也不会误伤其它网络。

## 5. 进度字段语义（唯一口径）

`checks/route-progress.json`：

| 字段 | 语义 | 不变式 |
|---|---|---|
| `done` | **已布通**网络数（含 `progress_base` 的历史完成数） | `done == progress_base + done_run`；正常情况 `done ≤ total` |
| `done_run` | 本次运行布通的网络数 | `done_run == result.nets_routed` |
| `attempted` | 本次运行**尝试过**的网络数（成功 + 失败） | `attempted ≥ done_run`，`attempted ≤ total_run` |
| `total` / `total_run` | 整个任务 / 本次运行的网络数 | 派生于 `progress_total` / `scope` |
| `percent` | `done / total × 100`，一位小数 | **`percent < 100` 除非 `phase == "done"`** |
| `phase` | `build` / `routing` / `done` / `paused` / `failed` | `done` 仅当整板可布网络全部布通 |
| `remaining` | 还没布通的续跑清单 | 去重、策略顺序；= `route.json` 的 `remaining` |
| `remaining_untried` | `remaining` 里一次都没试过的子集 | 去重 |
| `partial` | 本轮中途停下（时间/取消/分段到点）且还有未布通网络 | 为真时 `phase == "paused"`；反之不成立（子集跑完也是 paused，但 partial=false） |
| `resumable` | 还能用 `--resume` 继续 | 有 `remaining` 就为真（含纯失败） |
| `stop_reason` | `time_budget` / `cancelled` / `chunk_limit` | 正常跑完为 `null` |
| `result.*` | 收尾统计快照（同 `route.json`） | 见 §7 |

硬规则：

* `done` 只数布通，**不数尝试**。`done=80/80` 而 `nets_routed=0` 在本文口径下不可能出现。
* `percent` 在没全部布通之前最多 `99.9`；`100.0` 是「全部布通」的专用信号。
* `phase=done` ⟺ 本轮 scope 内没有 `remaining` **且** `done >= total`。
* `phase=paused`：要么中途停住（有 `stop_reason` 且有 `remaining`），要么本次只布了子集
  （`--nets` 调试 / 局部重布）且子集内已全部布通——后者 `resumable=false`。
* `phase=failed` ⟺ 没停但也还有失败网络。
* `total` 的分母是**整个任务要布的网络数**，不是本次 scope：`--nets` 调试只布 2 个网络、
  且 2 个都通时，`done=2/total=79`、`percent=2.5`、`phase=paused`（子集跑完，不代表整板布通）。

分段示例（3 个网络、`max_nets=1`，第一段）：

```json
{
  "phase": "paused", "running": false,
  "done": 1, "total": 3, "done_run": 1, "total_run": 3, "attempted": 1,
  "percent": 33.3,
  "remaining": ["SIG", "IO"], "remaining_untried": ["SIG", "IO"],
  "partial": true, "resumable": true, "stop_reason": "chunk_limit",
  "result": {"nets_routed": 1, "nets_attempted": 1, "tracks_added": 1, "vias_added": 0}
}
```

## 6. 回滚边界（`rollback_failed=True`，默认开）

触发条件（同时满足）：

* 本轮 scope 内**一个网络都没布通**；
* 布线开始前板上已有铜（`base_tracks` / `base_vias` 非空）。

动作：把 `board.tracks` / `board.vias` 恢复成开始前的那两个列表（对象身份不变），
再做一次孤儿孔清理。

不触发：只要有一个网络布通，就不整体回滚——失败网络的本轮新铜仍按 §3 清掉，
成功的网络保留。

明确不做的事：

* **不删 scope 外的铜**（resume 的既有成功网络、GND 铺铜、缝合孔）；
* **不清理历史遗留的脏铜**：旧版本失败后留下的半张网，属于「开始前铜」。
  正常 `pcbforge route`（不带 `--keep` / `--resume`）会先 `unroute` 清空整板再布，
  `--keep` / `--resume` 是有意保留现场——这时旧铜的去留由用户/CLI 决定，不由本模块偷偷处理；
* 不回滚已经写出的 `route.json` / 进度文件：它们记录的是「这一轮做了什么」。

回滚后 `tracks_added == vias_added == 0`（净增量口径，见 §7），
`cleared_*` 仍记录本轮清理过的对象数，`rolled_back: true` 标明发生过回滚。

## 7. 统计口径（`checks/route.json`）

| 字段 | 定义 | 符号 |
|---|---|---|
| `tracks_added` / `vias_added` | 结束时仍在板上、且**不在基线**里的对象数 | 恒 ≥ 0 |
| `tracks_removed` / `vias_removed` | 基线里、结束时不在板上的对象数 | 恒 ≥ 0 |
| `cleared_tracks` / `cleared_vias` | 本轮清理过的失败网络铜（即使随后被零成功回滚恢复也计入） | 恒 ≥ 0 |
| `rolled_back` | 是否发生过零成功回滚 | bool |
| `nets_total` / `nets_total_run` | 全板网络数 / 本轮 scope 网络数 | int |
| `nets_attempted` | 本轮尝试过的网络数（去重） | int |
| `nets_routed` | 本轮布通的网络数（= `done_run`） | int |
| `nets_failed` | scope 内没布通的网络（排序；含没来得及试的） | list |
| `nets_deferred_to_pour` | GND 类，交铺铜 + 缝合孔 | list |
| `remaining` / `remaining_untried` | 同进度文件 | list |
| `length_mm` | 结束时的走线总长 | mm |

旧口径 `len(after) - len(before)` 被判死刑：它把 rip-up 拆掉的历史铜算成负增量。
新口径下「加了多少」和「拆了多少」分开记，两个数都不会为负；
「净变化」 = `tracks_added - tracks_removed`，需要时由调用方自行相减。

## 8. 孔到孔（via integrity）

改动前：`via_ok()` 只查 `via_index`，而试布阶段（staged）的过孔成功前不进索引。
同一个网络连续两次连接可以把两个孔打在相邻格上，落板后才在 DRC 里变成
`hole_to_hole`。真实工程 240 个孔里 10 条孔距不足，就是这么来的。

现在三层防线：

1. **`via_ok()`（A* 内）**：查 `via_index`（已登记）+ `_staged_vias`（本轮已打、未登记）
   的孔壁间距；再查 `_via_banned[net]`（因冲突被禁的落孔格）。
2. **`_via_conflicts()`（提交路径时）**：对一条 A* 路径要打的孔，检查
   同批之间 / 与已登记 / 与 staged 的孔距。冲突的落孔格写进 `_via_banned[net]`，
   让 A* 换路线（而不是硬落孔），重试次数有上限，超了就算该网络失败。
3. **`_register_via()`（落板前）**：用同一口径复查一次，不通过返回 `False`
   → 整网失败并摘掉已登记的铜，下一个网络前重建距离场（防止「鬼铜」）。

再加 §3 的孤儿孔清理，失败尝试不会让 `vias_added` / `hole_to_hole` 随重试次数增长。

边界：这套检查只约束**本布线器新产生的过孔**。`board.json` 里已有的、外部导入的铜与孔
不会被自动挪位（也不会被重复计数），DRC 对它们仍会如实报错。

## 9. 为什么不是所有网络都能布通

`nets_failed` 不是 bug，是布线问题的真实答案。常见来源：

| 原因 | 表现 | 处理 |
|---|---|---|
| 物理无通道 | 焊盘被 keepout/器件围死、网络类间距在拥挤区放不下 | `no_path`，网络进 `nets_failed`，不留铜 |
| 栅格离散误差 | 0.5 mm 间距引脚配 0.2 mm 栅格，按网络类间距永远出不来 | 出线区按板厂最小间距 + `neckdown` 降宽重试 |
| A* 预算 | 单连接上限 = `min(max_iter, max(60k, 跨度×400))`，到上限返回 `None` | 记 `no_path`；调大 `--max-iter` 或缩小网络跨度（改布局） |
| 过孔限制 | 孔距不足时宁可失败也不违规落孔（§8） | 密区会多失败几个网络；这是有意的取舍 |
| rip-up 级联 | 拆 A 布 B，A 重新入队后仍失败 | 被拆网络结果作废、重新计数，最多 4 轮；不假装布通 |
| GND | 默认交铺铜 + 缝合孔，不走线 | 进 `nets_deferred_to_pour`，不算失败 |
| 时间/取消 | 本轮没跑完 | `partial`/`resumable`，`remaining` 下次继续 |

所以本模块的目标不是「承诺 100% 布通」，而是：
**失败可解释（`nets_failed`）、脏板可清理（§3）、进度可信（§5）、续跑可继续（§2）。**

## 10. 已知边界

* `cli.py` 在非 partial 收尾时会把进度归一到 `done = nets_total`、`percent = 100`、
  `phase = done`，表示「布线阶段结束」（之后 CLI 还要跑 DRC 自修复与 P7 门控）。
  这个写入不在本模块内；判断「真的全布通了吗」请读 `checks/route.json` 的
  `nets_routed` / `nets_failed`，或进度文件里**不会被覆盖**的
  `percent_routed` / `nets_routed` / `all_routed` 三个字段。
  本模块自己写的每一条进度都满足 §5 不变式。
* `progress_base` 来自上一段的进度文件；如果历史文件被旧版本写脏（例如 `base=127, total=79`），
  `percent` 会被夹到 `99.9`，但那个 base 本身无法回溯校正。
* 清理按 `net` 判定：同一网络上人工画的铜（`--keep` 场景）若该网络没布通，
  **本轮新增**的部分会被清掉，历史部分保留。
* 距离场是近似（误差约 `res/2`），最终判据仍是 DRC；`inductor_keepout` 等规则不归本模块。
* 关掉清理（`clean_failed=False`）只建议在调试定位时用：它会把本次的失败铜留在板上。

## 11. 测试映射

`python/tests/test_route_integrity.py`（12 项）：

| 用例 | 锁死的行为 |
|---|---|
| `test_chunk_progress_counts_only_routed` | 分段后 `done == nets_routed`、`attempted` 独立、`percent < 100`、`remaining` 去重、板上无失败网络铜 |
| `test_resume_finishes_with_honest_percent` | 续跑到 `phase=done`、`percent=100`、`done == total` |
| `test_cancel_after_first_net_keeps_board_clean` | 第一网络后取消：失败网络无铜、`remaining` 不重复、resume 能完成 |
| `test_subset_run_does_not_claim_full_progress` | `--nets` 子集跑通也不报 `phase=done` / `percent=100`，分母是整板网络数 |
| `test_no_path_net_leaves_no_copper` | keepout 围死焊盘 → `nets_failed` 含它、无该网络 track/via、`phase=failed`、`resumable` |
| `test_new_copper_of_failed_net_is_cleaned` | 失败网络本轮已挂上的铜被清掉，`cleared_*` 计数 |
| `test_zero_success_rolls_back_to_pre_run_copper` | 零成功回滚保留开始前铜、`tracks_added=0` 非负 |
| `test_exception_still_cleans_board` | 异常/宿主超时抛进循环：收尾仍执行，不留半张网 |
| `test_staged_via_blocks_neighbouring_hole` | staged 孔参与孔距判定、冲突可禁、摘掉后解除 |
| `test_register_via_refuses_close_hole` | `_register_via` 拒绝孔距不足的孔，不落板 |
| `test_routed_vias_respect_hole_distance` | 被迫换层的网络上所有孔满足 `min_hole_to_hole` |
| `test_failed_net_leaves_no_orphan_vias` | 失败尝试不留孤儿孔、`vias_added ≥ 0` |

运行：

```bash
cd pcb-forge-dsh/python
python -m unittest tests.test_route tests.test_route_integrity -v
python -m unittest discover -s tests -t tests -p "test_*.py"
```
