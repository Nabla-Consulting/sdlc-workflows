"""The YAML subset used by the project and policy config files (stdlib has no YAML).

Supported: nested maps by indentation, block lists, inline `[a, b]` lists, comments,
strings (plain or quoted), integers, floats, booleans and null.
"""

from __future__ import annotations

import json
import re

PLAIN_RX = re.compile(r"^[A-Za-z_][\w ./\-]*$")
RESERVED = {"true", "false", "null", "yes", "no", "~"}


class YamlError(ValueError):
    pass


def _scalar(raw: str):
    raw = raw.strip()
    if raw.startswith('"'):
        return json.loads(raw)
    if raw.startswith("'"):
        return raw[1:-1].replace("''", "'")
    if raw.startswith("["):
        inner = raw[1:-1].strip()
        return [_scalar(p) for p in re.split(r",(?=(?:[^\"]*\"[^\"]*\")*[^\"]*$)", inner)] if inner else []
    if raw == "{}":
        return {}
    low = raw.lower()
    if low in ("null", "~", ""):
        return None
    if low in ("true", "false"):
        return low == "true"
    for cast in (int, float):
        try:
            return cast(raw)
        except ValueError:
            pass
    return raw


def _strip_comment(line: str) -> str:
    quote = None
    for i, ch in enumerate(line):
        if quote:
            quote = None if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1].isspace()):
            return line[:i]
    return line


def loads(text: str) -> dict:
    lines = []
    for raw in text.lstrip("﻿").splitlines():
        line = _strip_comment(raw).rstrip()
        if line.strip():
            lines.append((len(line) - len(line.lstrip(" ")), line.strip()))
    if not lines:
        return {}
    value, end = _block(lines, 0, lines[0][0])
    if end != len(lines):
        raise YamlError(f"bad indentation near: {lines[end][1]}")
    return value


def _block(lines, i, indent):
    is_list = lines[i][1].startswith("-")
    out = [] if is_list else {}
    while i < len(lines) and lines[i][0] == indent:
        body = lines[i][1]
        if is_list:
            if not body.startswith("-"):
                break
            out.append(_scalar(body[1:]))
            i += 1
            continue
        match = re.match(r'^("(?:[^"\\]|\\.)*"|[^:]+?):(?:\s+(.*))?$', body)
        if not match:
            raise YamlError(f"expected `key: value`, got: {body}")
        key, rest = str(_scalar(match.group(1))), match.group(2)
        i += 1
        if rest is not None and rest.strip():
            out[key] = _scalar(rest)
        elif i < len(lines) and (lines[i][0] > indent or (lines[i][0] == indent and lines[i][1].startswith("- "))):
            out[key], i = _block(lines, i, lines[i][0])
        else:
            out[key] = None
    return out, i


def _dump_scalar(v) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    s = str(v)
    if PLAIN_RX.match(s) and s == s.strip() and s.lower() not in RESERVED:
        return s
    return json.dumps(s, ensure_ascii=False)


def dumps(data: dict, indent: int = 0) -> str:
    pad, out = " " * indent, []
    for key, v in data.items():
        k = _dump_scalar(key)
        if isinstance(v, dict) and v:
            out.append(f"{pad}{k}:\n{dumps(v, indent + 2)}")
        elif isinstance(v, list) and v:
            items = "".join(f"{pad}  - {_dump_scalar(x)}\n" for x in v)
            out.append(f"{pad}{k}:\n{items}")
        else:
            empty = "[]" if isinstance(v, list) else "{}" if isinstance(v, dict) else _dump_scalar(v)
            out.append(f"{pad}{k}: {empty}\n")
    return "".join(out)
