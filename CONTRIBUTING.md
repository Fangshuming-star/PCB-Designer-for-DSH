# 贡献指南

## 开发环境

- Node.js ≥ 22（插件侧只需要标准库，没有构建步骤）
- Python ≥ 3.10（引擎是纯标准库；PNG 渲染需要 Pillow，可选）

```bash
git clone <repo> && cd dsh-pcb-forge
cd python && python3 -m unittest discover -s tests    # 296 项
node --test tests/                             # 插件 JS（用假 ctx，不需要 DSH）
node scripts/check.mjs                         # 打包自检（含引擎与图标/文案）
```

## 目录约定

| 目录 | 规则 |
|---|---|
| `python/pcbforge/` | 引擎唯一实现；不依赖 DSH、不联网 |
| `python/tests/` | 与引擎同源的单元测试，必须能在无网络、无 KiCad 环境下跑 |
| `skills/pcb-forge/` | 技能正文与提示词；改流程先改这里 |
| `lib/index.js` | Host 插件；只做「参数 → 命令」的映射，不在 JS 里做几何计算 |
| `scripts/check.mjs` | 发版前必跑；新增文件要同步进 `package.json#files` |

## 加一个工具

1. 在 `lib/index.js` 的 `TOOL_DEFS` 里加一项：`name`（`pcb_` 前缀）、`description`、
   `parameters`（JSON Schema，参数说明写在参数上）、`build(args, cwd) → argv`、`summary(result)`。
2. 若引擎没有对应子命令，先在 `python/pcbforge/cli.py` 加，再写单测。
3. 跑 `node --test tests/` 与 `node scripts/check.mjs`；工具数变了要同步 `docs/DETAIL.md` 与 README。

## 发版

```bash
# 1) 版本号与 CHANGELOG 同步
npm version patch --no-git-tag-version
# 2) 自检
node scripts/check.mjs
# 3) 打包（会按 package.json#files 过滤）
npm pack
# 4) 产物：dsh-pcb-forge-<version>.tgz，交给插件市场或本地 dsh plugin add
```

发版检查清单：
- [ ] `locale/{en,zh}.json` 的标题/描述仍然准确
- [ ] `docs/DETAIL.md` 的工具表与实际工具一致
- [ ] `icon.svg` 是自己画的或有明确许可（≤256 KiB）
- [ ] `python/tests` 全过，`scripts/check.mjs` 全过
- [ ] tarball 解包后 `lib/`、`python/pcbforge/`、`skills/`、`locale/`、`icon.svg` 都在

## 许可

提交即表示同意以 MIT 许可发布。
