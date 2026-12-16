"""Read literal evidence paths without losing present null, false or zero."""
from copy import deepcopy
from typing import Any


def literal_occurrences(text: str, literal: str) -> int:
    """Count distinct source offsets, including overlaps such as 11 in 111."""
    if not literal:
        return 0
    count = 0
    start = 0
    while (position := text.find(literal, start)) != -1:
        count += 1
        start = position + 1
    return count


def literal_value(value: Any, tokens: list[str]) -> Any:
    for token in tokens:
        if isinstance(value, dict) and token in value:
            value = value[token]
        elif isinstance(value, list):
            try:
                value = value[int(token)]
            except (ValueError, IndexError):
                raise ValueError("执行证据的数组位置不存在") from None
        else:
            raise ValueError("执行证据或固定预期的位置不存在")
    return deepcopy(value)
