"""Shared raw holding value rules; missing and invalid quantities never become zero."""
from decimal import Decimal, InvalidOperation
from typing import Any, Optional
import unicodedata


_PAIRED_WRAPPERS = (
    ("(", ")"),
    ("[", "]"),
    ("{", "}"),
    ("【", "】"),
    ("（", "）"),
    ("「", "」"),
    ("『", "』"),
    ("<", ">"),
    ("《", "》"),
)


def strip_paired_outer_wrappers(text: str) -> str:
    """Repeatedly peel enclosing paired brackets/parentheses without breaking inner pairs."""
    current = text
    while len(current) >= 2:
        peeled = False
        for open_ch, close_ch in _PAIRED_WRAPPERS:
            if current[0] != open_ch or current[-1] != close_ch:
                continue
            depth = 0
            encloses_whole = True
            for idx, ch in enumerate(current):
                if ch == open_ch:
                    depth += 1
                elif ch == close_ch:
                    depth -= 1
                    if depth == 0 and idx < len(current) - 1:
                        encloses_whole = False
                        break
            if encloses_whole and depth == 0:
                current = current[1:-1]
                peeled = True
                break
        if not peeled:
            break
    return current


def holding_text(value: Any) -> Optional[str]:
    if value is None or not isinstance(value, (str, int, float, Decimal)):
        return None
    normalized = str(value).strip()
    return normalized or None


def holding_decimal(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        result = Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, AttributeError, TypeError, ValueError):
        return None
    return result if result.is_finite() else None


def canonical_holding_number(value: Decimal) -> str:
    """Format finite values exactly, independently of Decimal context precision."""
    if value == 0:
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def holding_broker_scope(value: Optional[str]) -> str:
    if not isinstance(value, str):
        return "unknown"
    nfkc = unicodedata.normalize("NFKC", value).strip()
    compact = "".join(ch for ch in nfkc if not ch.isspace()).casefold()
    unwrapped = strip_paired_outer_wrappers(compact)
    if (not unwrapped or unwrapped in {"n/a", "na", "none", "null"}
        or unwrapped.startswith(("unknown", "未知", "其他", "其它", "other", "manual", "手动", "未指定", "待确认"))
        or not any(char.isalnum() for char in unwrapped)):
        return "unknown"
    if unwrapped.startswith(("moomoo", "富途", "futu")):
        return "futu"
    return "non_futu"
