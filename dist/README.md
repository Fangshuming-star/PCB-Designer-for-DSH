# dist

> 这个目录**不放源码**，只放打包产物与发布说明；`.tgz` 默认被 `.gitignore` 忽略，作为 GitHub Release 的附件上传。

## 本地打包

```bash
cd dsh-pcb-forge
npm pack --pack-destination dist
# → dist/dsh-pcb-forge-<version>.tgz
```

打包前请先跑：

```bash
cd python && python3 -m unittest discover -s tests    # 296 项
node --test tests/                             # 插件 JS
node scripts/check.mjs                         # 包结构/文案/图标/引擎
```

## 发布到 GitHub Release

```bash
gh release create v1.4.0 dist/dsh-pcb-forge-1.4.0.tgz \
  --title "v1.4.0" --notes-file CHANGELOG.md
```

或在 GitHub 网页端：**Releases → Draft a new release → 选择 tag → 上传 `dist/dsh-pcb-forge-<version>.tgz`**。

## 给 DSH 用户安装

```bash
dsh plugin --profile desktop add ./dsh-pcb-forge-1.4.0.tgz
# 或在 DSH 的 Plugins → Add plugin 里选 tarball / 本地目录
```
