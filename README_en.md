# PCB Forge for DeepSeek Harness

> A DSH plugin that actually draws PCBs: netlist → auto-placement → A* routing → copper pour →
> DRC/DFM → Gerber/KiCad/EasyEDA export → three-reviewer sign-off → frozen release.
> 17 `pcb_*` tools + the `pcb-forge` skill + a vendored Python engine. Runs locally, no KiCad or
> EasyEDA client required.

## What it is

A **DSH bundle**:

- **Host plugin** (`lib/index.js`): registers 17 tools via `ctx.tools.register()` and the skill via
  `ctx.skills.register()`;
- **Skill** (`skills/pcb-forge/`): `SKILL.md`, 12 role prompts, 4 process documents;
- **Engine** (`python/pcbforge/`, ~10k lines of pure Python): tools shell out to
  `python -m pcbforge <cmd>` and consume JSON.

## Install

```bash
dsh plugin --profile desktop add ./dsh-pcb-forge        # local directory
dsh plugin --profile desktop add ./dsh-pcb-forge-1.0.0.tgz
```

Or use **Plugins → Add plugin** and pick this directory. After installation, the Plugins page
shows **PCB Forge**; new sessions get the `pcb_*` tools and the `pcb-forge` skill.

## Quick check

Ask the model to run `pcb_demo`. It builds a 50×35 mm two-layer demo board end to end:
10/10 nets routed, DRC 0 errors, KiCad + Gerber + BOM/CPL exported, three render views,
SHA-256 release manifest.

Engine-only verification:

```bash
python -m unittest discover -s python/tests    # 103 tests
node --test tests/
node scripts/check.mjs
```

## Tools

`pcb_status` `pcb_init` `pcb_demo` `pcb_plan` `pcb_select` `pcb_netlist` `pcb_board`
`pcb_place` `pcb_route` `pcb_pour` `pcb_drc` `pcb_render` `pcb_export` `pcb_review`
`pcb_gate` `pcb_report` `pcb_rulebook`

Fixed actions only — no arbitrary shell or Python execution surface. Timeouts and output caps are
built in; failures come back as `{ ok:false, error }` instead of throwing.

## Requirements

- **Python 3.10+** (vendored engine; Pillow optional for PNG rendering)
- Interpreter resolution: `PCB_FORGE_PYTHON` → `python` → `py -3` → `python3`

## Known limits

1. P3 (datasheet evidence) needs network access to vendor sites; offline it stays blocked by design.
2. Native `.epcb` export is beta (spec-generated and self-checked, not verified in the desktop EDA).
3. The 943-page rulebook is not redistributed; point `PCB_FORGE_RULEBOOK` at it to enable `pcb_rulebook`.
4. 0.5 mm pitch parts get neckdown escapes only — no fanout or via-in-pad.
5. Auto-routing is sequential with limited rip-up; dense boards may need manual ordering or edits.
6. Reviews are signed by humans; the plugin only prepares checklists and merges verdicts.

## License

MIT — see [LICENSE](LICENSE).
