"""极简 YAML 子集解析器（无第三方依赖）。

支持：嵌套映射、缩进列表、`- key: value`、行内 `[a, b]`、`{k: v}`、引号、
注释、多行 `|`/`>` 文本块、数字/布尔/null。**不支持** anchor、tag、flow 嵌套超过一层。

用途：让工程目录里的 `spec.yaml` / `rules.yaml` 可读可写，又不必安装 PyYAML。
若环境里恰好有 PyYAML，`load()` 会优先用它（行为更全）。
"""
from __future__ import annotations

import json
import re
from typing import Any


def _strip_comment(line: str) -> str:
    out = []
    quote = None
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = None
            out.append(ch)
            continue
        if ch in "'\"":
            quote = ch
            out.append(ch)
            continue
        if ch == "#" and (i == 0 or line[i - 1].isspace()):
            break
        out.append(ch)
    return "".join(out).rstrip()


def _scalar(tok: str) -> Any:
    tok = tok.strip()
    if not tok:
        return ""
    if (tok[0] == tok[-1]) and tok[0] in "'\"" and len(tok) >= 2:
        body = tok[1:-1]
        if tok[0] == '"':
            try:
                return json.loads(tok)
            except json.JSONDecodeError:
                return body
        return body.replace("''", "'")
    low = tok.lower()
    if low in ("null", "none", "~"):
        return None
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if tok.startswith("[") and tok.endswith("]"):
        inner = tok[1:-1].strip()
        if not inner:
            return []
        return [_scalar(x) for x in _split_flow(inner)]
    if tok.startswith("{") and tok.endswith("}"):
        inner = tok[1:-1].strip()
        out: dict[str, Any] = {}
        if inner:
            for part in _split_flow(inner):
                if ":" in part:
                    k, v = part.split(":", 1)
                    out[k.strip().strip("'\"")] = _scalar(v)
        return out
    for conv in (int, float):
        try:
            if conv is int and re.fullmatch(r"[-+]?\d+", tok):
                return int(tok)
            if conv is float:
                return float(tok)
        except ValueError:
            pass
    # 单位后缀的数字（0.2mm / 5mil）保留为字符串，由上层的 to_mm 处理
    return tok


def _split_flow(s: str) -> list[str]:
    out, buf, depth, quote = [], "", 0, None
    for ch in s:
        if quote:
            if ch == quote:
                quote = None
            buf += ch
            continue
        if ch in "'\"":
            quote = ch
            buf += ch
            continue
        if ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(buf)
            buf = ""
        else:
            buf += ch
    if buf.strip():
        out.append(buf)
    return out


def _tokenize(lines: list[str]) -> list[tuple[int, str]]:
    """返回 (indent, content) 列表；跳过空行。"""
    out = []
    for raw in lines:
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if raw.strip() in ("---", "..."):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        out.append((indent, _strip_comment(raw.strip())))
    return out


class _Parser:
    def __init__(self, tokens: list[tuple[int, str]]):
        self.t = tokens
        self.i = 0

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else None

    def parse_block(self, indent: int) -> Any:
        tok = self.peek()
        if tok is None or tok[0] < indent:
            return None
        if tok[1].startswith("- "):
            return self.parse_list(tok[0])
        return self.parse_map(tok[0])

    def parse_map(self, indent: int) -> dict:
        out: dict[str, Any] = {}
        while True:
            tok = self.peek()
            if tok is None or tok[0] < indent:
                break
            ind, content = tok
            if ind > indent:
                # 上一行的多行值延伸
                self.i += 1
                continue
            if content.startswith("- "):
                break
            if ":" not in content:
                self.i += 1
                continue
            key, rest = content.split(":", 1)
            key = key.strip().strip("'\"")
            rest = rest.strip()
            self.i += 1
            if rest in ("|", ">", "|-", ">-"):
                block = []
                while True:
                    nxt = self.peek()
                    if nxt is None or nxt[0] <= ind:
                        break
                    block.append(nxt[1])
                    self.i += 1
                sep = "\n" if rest.startswith("|") else " "
                text = sep.join(block)
                if rest.endswith("-"):
                    text = text.rstrip("\n")
                out[key] = text
            elif rest == "":
                nxt = self.peek()
                if nxt is None or nxt[0] <= ind:
                    out[key] = None
                elif nxt[1].startswith("- ") and nxt[0] >= ind:
                    out[key] = self.parse_list(nxt[0])
                else:
                    out[key] = self.parse_map(nxt[0])
            else:
                out[key] = _scalar(rest)
        return out

    def parse_list(self, indent: int) -> list:
        out: list = []
        while True:
            tok = self.peek()
            if tok is None or tok[0] < indent or not tok[1].startswith("- "):
                break
            ind, content = tok
            item = content[2:].strip()
            self.i += 1
            if not item:
                nxt = self.peek()
                out.append(self.parse_block(nxt[0]) if nxt and nxt[0] > ind else None)
                continue
            if ":" in item and not item.startswith(("{", "[")) and \
                    re.match(r"^[\w\u4e00-\u9fff_.-]+\s*:", item):
                key, rest = item.split(":", 1)
                d: dict[str, Any] = {}
                key = key.strip().strip("'\"")
                rest = rest.strip()
                if rest == "":
                    nxt = self.peek()
                    if nxt and nxt[0] > ind:
                        d[key] = self.parse_block(nxt[0])
                    else:
                        d[key] = None
                else:
                    d[key] = _scalar(rest)
                # 同级的后续 key
                while True:
                    nxt = self.peek()
                    if nxt is None or nxt[0] <= ind or nxt[1].startswith("- "):
                        break
                    if ":" not in nxt[1]:
                        break
                    k2, r2 = nxt[1].split(":", 1)
                    k2 = k2.strip().strip("'\""); r2 = r2.strip()
                    self.i += 1
                    if r2 == "":
                        n3 = self.peek()
                        if n3 and n3[0] > nxt[0]:
                            d[k2] = self.parse_block(n3[0])
                        else:
                            d[k2] = None
                    else:
                        d[k2] = _scalar(r2)
                out.append(d)
            else:
                out.append(_scalar(item))
        return out


def loads(text: str) -> Any:
    toks = _tokenize(text.splitlines())
    if not toks:
        return {}
    p = _Parser(toks)
    return p.parse_block(toks[0][0])


def load_path(path: str) -> Any:
    with open(path, encoding="utf-8") as f:
        return loads(f.read())


def dumps(obj: Any, indent: int = 0) -> str:
    """把 dict/list 写成 YAML（只覆盖本工程用到的子集：map/list/标量）。"""
    pad = "  " * indent
    lines: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = str(k)
            if isinstance(v, dict):
                lines.append(f"{pad}{key}:")
                lines.append(dumps(v, indent + 1))
            elif isinstance(v, list):
                if not v:
                    lines.append(f"{pad}{key}: []")
                else:
                    lines.append(f"{pad}{key}:")
                    lines.append(dumps(v, indent + 1))
            else:
                lines.append(f"{pad}{key}: {_scalar_str(v)}")
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, dict):
                body = dumps(item, indent + 1).splitlines()
                if body:
                    lines.append(f"{pad}- {body[0].strip()}")
                    lines.extend(body[1:])
                else:
                    lines.append(f"{pad}- {{}}")
            elif isinstance(item, list):
                lines.append(f"{pad}- {_scalar_str(item)}")
            else:
                lines.append(f"{pad}- {_scalar_str(item)}")
    else:
        lines.append(f"{pad}{_scalar_str(obj)}")
    return "\n".join(lines)


def _scalar_str(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    s = str(v)
    if s == "" or any(ch in s for ch in ":#[]{}\n\"'") or s.strip() != s:
        return json.dumps(s, ensure_ascii=False)
    return s


def try_yaml():
    try:  # pragma: no cover - 可选依赖
        import yaml  # type: ignore
        return yaml
    except Exception:  # noqa: BLE001
        return None


def to_mm(value: Any, default: float | None = None) -> float | None:
    """把 '0.2mm' / '8mil' / 0.2 统一成 mm。"""
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip().lower()
    m = re.fullmatch(r"([-+]?\d*\.?\d+)\s*(mm|mil|um|μm|mils|inch|in)?", s)
    if not m:
        return default
    v = float(m.group(1))
    unit = m.group(2) or "mm"
    if unit in ("mil", "mils"):
        return v * 0.0254
    if unit in ("um", "μm"):
        return v / 1000.0
    if unit in ("inch", "in"):
        return v * 25.4
    return v
