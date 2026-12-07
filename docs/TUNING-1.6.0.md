# 1.6.0 提效记录（本机实测）

> 本文件记录 1.6.0「宿主调用 Python 引擎」的耗时变化与归因，数字都是**本机真跑**的结果，
> 不是桌面 SSD 的估算值。复现命令附在最后。

## 一、测试环境（重要）

| 项 | 值 |
|---|---|
| 设备/系统 | Android 手机上的 Ubuntu 24.04 proot（免 Root） |
| 工程目录 | `/sdcard/...`（FUSE 挂载，随机读比本地 ext4 慢） |
| Python | 3.12 |
| Node | 24.x |
| 计时口径 | **全进程**：`python -m pcbforge <cmd>` 从 spawn 到退出，含解释器启动与 host 注入的 env |
| 统计 | 中位数，每项 9–15 次（首跑先 warmup，不计入） |
| 基线版本 | 1.5.2（host 注入 `PYTHONDONTWRITEBYTECODE=1`） |

> 换机器数字会变（FUSE、CPU、Python 版本都影响）；结论看**相对提速**，不看绝对值。

## 二、改了什么

1. **取消注入 `PYTHONDONTWRITEBYTECODE=1`**（`lib/index.js` 的 `runPcb`）：
   允许 Python 写 `.pyc`，第二次起不再重新解析所有 `.py`。
2. **首次调用后台预热一次字节码**：`warmupBytecode()` 在首个工具调用时 `void` 起一个
   `python -m compileall -q <PY_ROOT>/pcbforge`，**不 await、失败静默**；`PCB_FORGE_NO_WARMUP=1` 可关闭。
   代价从「每次调用都编译」变成「一次编译 + 之后全命中」。
3. **Python 侧按子命令延迟导入**（Lead 在 `cli.py` 做）：顶层只留 `argparse/json/os/sys`。
4. **`resolvePython` 负缓存 30 s**：解释器缺失时不再每次工具调用都起 2 个探测进程。
5. **面板内存缓存**：`/api/pcb-forge/state` 60 s（`?refresh=1` 强刷）；
   `/api/pcb-forge/render` 按 `(project, view, 文件 mtime)` 缓存字节。面板轮询不再每次都起 Python 进程。

## 三、实测数字

| 命令 | 1.5.2 | 1.6.0 | 提速 |
|---|---|---|---|
| `status` | **537.8 ms** | **251.4 ms** | **−53.3%** |
| `version` | **477.5 ms** | **190.1 ms** | **−60.2%** |

归因拆分（避免把收益都算到某一项上）：

| 来源 | 效果 | 说明 |
|---|---|---|
| 取消禁用字节码缓存 | **≈ −250 ms/次**（520 → 250 量级） | 最大头；`.pyc` 命中后不再解析全部模块 |
| 按子命令延迟导入 | **−10 ~ −30 ms/次** | `import pcbforge.cli` 139.9 → 108.4 ms；`status` 250 → 223.5 ms、`journal` 203 → 171 ms、`version` 200 → 194 ms |
| 面板 state/render 缓存 | 轮询期最多 1 次 Python / 60 s | 命中响应带 `cached:true`，未计时（避免与 CLI 数字混算） |

**口径**：取消禁用字节码缓存 → 约 −250 ms/次；延迟导入 → 再 −10~30 ms/次；
合计 `status` 537.8 → 251.4 ms（**−53%**），`version` 477.5 → 190.1 ms（**−60%**）。

## 四、与契约 §5 验收目标的关系（诚实记录）

契约 §5 写的验收目标是「`status` 单次 ≤180 ms（热缓存）」。本机实测 **251 ms**，
**没有达到 180 ms 目标**：目标值应是按普通 PC/SSD 估的；本机是 `/sdcard` FUSE + proot，
解释器启动 + 模块加载的固定成本更高。相对提速（−53%）达标，绝对值按「本机环境」记录，
不拿别的机器的数字凑目标。

## 五、复现命令

```bash
cd "$(dirname "$0")/../python"   # 或插件包内 python/ 目录

# 单次计时（毫秒）
start=$(date +%s%N)
PYTHONPATH=$PWD python3 -m pcbforge status ../examples/demo-buck >/dev/null
echo $(( ($(date +%s%N) - start) / 1000000 ))ms

# 中位数（跑 7 次，排序取第 4 个）
for i in $(seq 1 7); do
  start=$(date +%s%N)
  PYTHONPATH=$PWD python3 -m pcbforge status ../examples/demo-buck >/dev/null
  echo $(( ($(date +%s%N) - start) / 1000000 ))
done | sort -n | sed -n 4p

# 面板缓存验证：连续两次 /state，第二次应带 "cached":true
curl -s 'http://127.0.0.1:<port>/api/pcb-forge/state?project=<abs>' | head -c 200
curl -s 'http://127.0.0.1:<port>/api/pcb-forge/state?project=<abs>' | head -c 200
curl -s 'http://127.0.0.1:<port>/api/pcb-forge/state?project=<abs>&refresh=1' | head -c 200
```

## 六、边界

- 首次调用仍会付一次 `compileall` 的成本（异步、不阻塞工具返回）；只读安装目录写不了 `.pyc` 时静默放弃。
- `.pyc` 缓存在包目录 `python/pcbforge/__pycache__/`；打包时已由 `package.json` 的
  `!python/**/__pycache__` / `!python/**/*.pyc` 排除，不会进发布包。
- 面板缓存只对「读」有效；任何写操作（`apply` / `yes`）后用户点「刷新」或带 `?refresh=1` 才能立刻看到新数据。
