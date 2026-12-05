# Changelog

All notable changes to this plugin are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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
