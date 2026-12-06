"""人工微调：把 AI 摆好的板子交还给人。

不是“黑盒重排”，而是：
* `move` / `rotate` 改一颗器件的坐标/角度，立刻做板内/重叠检查；
* 改动会清空旧走线/过孔（布局变了，旧铜全部失效），并写 journal；
* `lock` 锁住关键器件，后续 `pcb_place` 不再动它；
* `list` 给面板/人读当前坐标。

这样用户可以先 `pcb_place` 出草稿，再手动挪关键器件/接口，渲染确认后再 `pcb_route`。
"""
from __future__ import annotations

from typing import Any

from . import footprints, geom, util
from .project import Project


def _lib(p: Project):
    lib = footprints.builtin()
    lib.load_dir(p.path("footprints"))
    return lib


def _inside(board, b) -> bool:
    if len(board.outline) < 3:
        return False
    try:
        poly = geom.Poly(tuple(board.outline))
        return all(poly.contains_point(c) for c in
                   ((b.x0, b.y0), (b.x1, b.y0), (b.x1, b.y1), (b.x0, b.y1)))
    except Exception:  # noqa: BLE001
        return False


def _overlaps(board, ref, b) -> list[str]:
    out = []
    for f in board.footprints:
        if f.ref == ref:
            continue
        try:
            if b.intersects(f.courtyard_bbox(), 0.02):
                out.append(f.ref)
        except Exception:  # noqa: BLE001
            continue
    return out


def edit(project_dir: str | None, action: str, *, ref: str = "",
         x: float | None = None, y: float | None = None,
         angle: float | None = None, locked: bool | None = None,
         clear_routing: bool = True) -> dict[str, Any]:
    p = Project(project_dir)
    b = p.read_board(_lib(p))
    if b is None:
        return {"ok": False, "error": "缺 board.json"}
    action = (action or "list").lower()
    if action == "list":
        return {"ok": True, "action": "list",
                "footprints": [{"ref": f.ref, "x": round(f.x, 3), "y": round(f.y, 3),
                                "angle": round(f.angle, 2), "locked": bool(f.locked)}
                               for f in sorted(b.footprints, key=lambda q: q.ref)]}
    f = b.fp(ref) if ref else None
    if f is None:
        return {"ok": False, "error": f"找不到器件 {ref}"}
    old = {"x": f.x, "y": f.y, "angle": f.angle, "locked": bool(f.locked)}
    if action == "lock":
        f.locked = True if locked is None else bool(locked)
    elif action == "unlock":
        f.locked = False
    elif action == "move":
        if x is None or y is None:
            return {"ok": False, "error": "move 需要 x/y"}
        f.x, f.y = float(x), float(y)
    elif action == "rotate":
        if angle is None:
            return {"ok": False, "error": "rotate 需要 angle"}
        f.angle = float(angle)
    else:
        return {"ok": False, "error": f"未知 edit 动作：{action}"}
    # 几何复核：越界/重叠就不落盘
    try:
        bbox = f.courtyard_bbox()
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"courtyard 不可读：{e}"}
    if not _inside(b, bbox):
        f.x, f.y, f.angle, f.locked = old["x"], old["y"], old["angle"], old["locked"]
        return {"ok": False, "error": "移动后 courtyard 超出板框", "ref": ref,
                "bbox": [round(bbox.x0, 2), round(bbox.y0, 2),
                         round(bbox.x1, 2), round(bbox.y1, 2)]}
    bad = _overlaps(b, ref, bbox)
    if bad:
        f.x, f.y, f.angle, f.locked = old["x"], old["y"], old["angle"], old["locked"]
        return {"ok": False, "error": "移动后 courtyard 与其他器件重叠",
                "ref": ref, "overlaps": bad[:12]}
    cleared = 0
    if clear_routing and (b.tracks or b.vias) and action in ("move", "rotate"):
        cleared = len(b.tracks) + len(b.vias)
        b.tracks.clear()
        b.vias.clear()
        for z in b.zones:
            z.filled = []
        p.journal("manual-edit-cleared-routing", {"ref": ref, "cleared": cleared})
    p.save_board(b)
    p.journal("manual-edit", {"action": action, "ref": ref, "old": old,
                              "new": {"x": f.x, "y": f.y, "angle": f.angle,
                                      "locked": bool(f.locked)}, "cleared": cleared})
    return {"ok": True, "action": action, "ref": ref,
            "x": round(f.x, 3), "y": round(f.y, 3),
            "angle": round(f.angle, 2), "locked": bool(f.locked),
            "cleared_routing": cleared,
            "next": ["pcb_render 看效果", "确认后 pcb_route；旧走线已清空"]}
