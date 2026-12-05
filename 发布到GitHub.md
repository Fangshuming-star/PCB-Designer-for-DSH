# 发布到 GitHub（照着做即可）

> **当前状态（2026-12-05）**：已推送到
> <https://github.com/Fangshuming-star/PCB-Designer-for-DSH>，
> `main` = `bd96a4b`，标签 `v1.0.0` 已推送。
> **还剩两步**：① 建 GitHub Release 并上传 `dist/dsh-pcb-forge-1.0.0.tgz`；
> ② 在 DSH 插件市场提交（填仓库地址 + Release 链接）。

本目录 `pcb-forge-dsh/` 已经是一个**可直接推送的仓库**：`package.json`（含 `dsh.bundle.patch`）、
`cordis.patch.yml`、`lib/`、`plugin/`、`python/`、`skills/`、`locale/`、`icon.svg`、`docs/DETAIL.md`、
README/README_en、LICENSE、CHANGELOG、CONTRIBUTING、CI 全在。

## 1. 先在本地确认能跑

```powershell
cd "C:\Users\方丛治\Desktop\自动绘制PCB\pcb-forge-dsh"
python -m unittest discover -s python/tests    # 103 项
node tests/plugin.test.mjs                     # 插件 JS（直接跑，绕开沙箱 spawn 限制）
node scripts/check.mjs                         # 包结构/文案/图标/引擎
npm pack --pack-destination dist               # 产物 dist/dsh-pcb-forge-1.0.0.tgz
```

## 2. 建仓库并提交

```powershell
cd "C:\Users\方丛治\Desktop\自动绘制PCB\pcb-forge-dsh"
git init -b main
git add -A
git commit -m "feat: dsh-pcb-forge 1.0.0 — PCB layout agent for DeepSeek Harness"
```

> 如果 `git commit` 提示没有身份：`git config user.name "你的名字"; git config user.email "you@example.com"`。

## 3. 推到 GitHub

在 GitHub 网页 **New repository** 建一个空仓库（不要勾 README/gitignore，避免冲突），然后：

```powershell
git remote add origin https://github.com/Fangshuming-star/PCB-Designer-for-DSH.git
git push -u origin main
git push origin v1.0.0
```

> 本机已完成（远端初始只有一个 README，用 `git merge origin/main --allow-unrelated-histories -X ours` 合并后推送）。
> 注意：这台机器的 `curl`/schannel 取不到凭据，Git 需要 `git config http.sslBackend openssl` 才能走 HTTPS；
> 推送时调用的 Windows 凭据管理器（GCM）需要放开沙箱管道限制。

## 4. 发 Release（插件市场一般从这里取包）

```powershell
gh release create v1.0.0 dist/dsh-pcb-forge-1.0.0.tgz --title "v1.0.0" --notes-file CHANGELOG.md
```

没有 `gh` 就在网页端：**Releases → Draft a new release → tag `v1.0.0` → 上传 `dist/dsh-pcb-forge-1.0.0.tgz`**。

## 5. 提交到 DSH 插件市场

市场通常校验这几项（本包已满足）：

| 项 | 本包位置 |
|---|---|
| `package.json` 的 `dsh.bundle.patch` | `./cordis.patch.yml` |
| bundle 行 `id` / `name` | `pcb-forge` / `dsh-pcb-forge` |
| 标题与描述（en/zh） | `locale/en.json`、`locale/zh.json` 的 `meta.title/description` |
| 详情页 | `docs/DETAIL.md`（`meta.detail` 指向它） |
| 图标 | `icon.svg`（≤256 KiB，原创） |
| 运行时依赖 | 无 npm 依赖；Python 引擎已随包分发 |
| 版本 | `1.0.0`，`engines.dsh: >=0.2.2-rc.5` |

按市场页面要求填写仓库地址、tarball 或 Release 链接即可。

## 6. 之后怎么发新版

```powershell
npm version patch --no-git-tag-version     # 改版本号
# 更新 CHANGELOG.md
node scripts/check.mjs
npm pack --pack-destination dist
git add -A; git commit -m "chore: release v1.0.1"; git tag v1.0.1; git push --tags
gh release create v1.0.1 dist/dsh-pcb-forge-1.0.1.tgz --notes-file CHANGELOG.md
```

## 注意

- `dist/*.tgz` 默认在 `.gitignore` 里（作为 Release 附件，不进 git 历史）；`dist/README.md` 会进。
- 不要把 `python/**/__pycache__`、`.npm-cache/`、`node_modules/` 提交上去（`.gitignore` 已排除）。
- 内置的 943 页规则手册**不随包分发**（版权），使用说明见 README「已知边界」。
