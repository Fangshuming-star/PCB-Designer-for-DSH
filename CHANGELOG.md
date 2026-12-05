# Changelog

All notable changes to this plugin are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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
