import logging
import re
from pathlib import Path
from typing import Any

import vdf

logger = logging.getLogger(__name__)


def parse_vdf_text(text: str) -> dict[str, Any]:
    """Parse a KeyValues (VDF) text snippet into a nested dict."""
    pattern = re.compile(r'"([^"]*)"|//[^\r\n]*|([{}])')
    tokens: list[str] = []
    for match in pattern.finditer(text):
        if match.group(1) is not None:
            tokens.append(match.group(1))
        elif match.group(2) is not None:
            tokens.append(match.group(2))

    idx = 0

    def parse_object() -> dict[str, Any]:
        nonlocal idx
        obj: dict[str, Any] = {}
        while idx < len(tokens):
            token = tokens[idx]
            if token == "}":
                idx += 1
                return obj
            key = token
            idx += 1
            if idx >= len(tokens):
                break
            val_token = tokens[idx]
            if val_token == "{":
                idx += 1
                obj[key] = parse_object()
            elif val_token == "}":
                obj[key] = ""
                idx += 1
                return obj
            else:
                obj[key] = val_token
                idx += 1
        return obj

    root: dict[str, Any] = {}
    while idx < len(tokens):
        key = tokens[idx]
        idx += 1
        if key == "}":
            continue
        if idx >= len(tokens):
            break
        val_token = tokens[idx]
        if val_token == "{":
            idx += 1
            root[key] = parse_object()
        elif val_token == "}":
            idx += 1
            continue
        else:
            root[key] = val_token
            idx += 1

    return root


def parse_vdf(path: str | Path) -> dict[str, Any]:
    """Parse a Steam VDF or ACF file into a dict using the vdf library."""
    if not Path(path).exists():
        return {}

    try:
        with Path(path).open("r", encoding="utf-8", errors="ignore") as f:
            return vdf.load(f)
    except Exception as e:
        logger.warning(f"Failed to parse VDF {path}: {e}")
        return {}
