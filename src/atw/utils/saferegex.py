"""Controlled regex compilation with ReDoS guardrails (prefers google-re2 if installed)."""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any

MAX_REGEX_LENGTH = 512
MAX_QUANTIFIER_UPPER = 1000

try:
    import re2 as _re2  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - optional dependency
    _re2 = None


def _reject_unsafe_pattern(pattern: str) -> None:
    """Reject ReDoS-prone regex constructs before compiling with Python's backtracking engine."""
    if not pattern:
        raise ValueError("正则表达式不能为空")
    if len(pattern) > MAX_REGEX_LENGTH:
        raise ValueError(f"正则表达式长度超出上限 ({len(pattern)} > {MAX_REGEX_LENGTH})")
    if "\x00" in pattern:
        raise ValueError("正则表达式不能包含空字节")

    # Parse via Python's internal regex parser when available to inspect AST safely.
    try:
        import re._parser as sre_parse  # type: ignore[attr-defined]
    except ImportError:  # pragma: no cover - older Python fallback
        import sre_parse  # type: ignore[no-redef]

    try:
        parsed = sre_parse.parse(pattern)
    except re.error as exc:
        raise ValueError(f"非法正则表达式: {exc}") from exc

    _walk_ast(parsed, in_quantified_group=False, sre_parse=sre_parse)


def _walk_ast(nodes: Any, *, in_quantified_group: bool, sre_parse: Any) -> bool:
    """Return True if subtree contains any unbounded/variable quantifier."""
    has_quantifier = False
    for op, av in nodes:
        op_name = str(op)
        if op_name in {"GROUPREF", "GROUPREF_EXISTS", "GROUPREF_IGNORE"}:
            raise ValueError("受控正则不支持反向引用")
        if op_name in {"ASSERT", "ASSERT_NOT"}:
            raise ValueError("受控正则不支持环视断言（lookaround）")
        if op_name in {"MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"}:
            min_rep, max_rep, sub = av
            if max_rep != sre_parse.MAXREPEAT and max_rep > MAX_QUANTIFIER_UPPER:
                raise ValueError(f"受控正则重复次数过大 ({max_rep} > {MAX_QUANTIFIER_UPPER})")
            is_variable = max_rep == sre_parse.MAXREPEAT or max_rep > min_rep
            if in_quantified_group and is_variable:
                raise ValueError("受控正则禁止嵌套量词（防 ReDoS）")
            child_has_quant = _walk_ast(
                sub,
                in_quantified_group=in_quantified_group or is_variable,
                sre_parse=sre_parse,
            )
            if is_variable and child_has_quant:
                raise ValueError("受控正则禁止嵌套量词（防 ReDoS）")
            if is_variable:
                has_quantifier = True
        elif op_name == "SUBPATTERN":
            _, _, _, sub = av
            if _walk_ast(sub, in_quantified_group=in_quantified_group, sre_parse=sre_parse):
                has_quantifier = True
        elif op_name == "BRANCH":
            _, branches = av
            for branch in branches:
                if _walk_ast(branch, in_quantified_group=in_quantified_group, sre_parse=sre_parse):
                    has_quantifier = True
    return has_quantifier


def validate_safe_regex(pattern: str) -> str:
    """Validate that ``pattern`` is safe and compilable; returns ``pattern``."""
    _reject_unsafe_pattern(pattern)
    compile_safe_regex(pattern)
    return pattern


@lru_cache(maxsize=256)
def compile_safe_regex(pattern: str) -> Any:
    """Compile a validated regex, preferring linear-time google-re2 when available."""
    _reject_unsafe_pattern(pattern)
    if _re2 is not None:  # pragma: no cover - optional dependency
        try:
            return _re2.compile(pattern)
        except Exception as exc:
            raise ValueError(f"re2 编译失败: {exc}") from exc
    try:
        return re.compile(pattern, re.MULTILINE)
    except re.error as exc:
        raise ValueError(f"非法正则表达式: {exc}") from exc
