"""Types of the JSON the bridge reads and sends, and how it is narrowed.

A sensor of Protect stays the object Protect sent: its updates are merged into
it field by field, whatever fields they carry. What the bridge reads from it
goes through the functions here, which refuse another shape.
"""

from __future__ import annotations

type Json = bool | int | float | str | list[Json] | dict[str, Json] | None
type JsonObject = dict[str, Json]


def section(data: JsonObject, field: str) -> JsonObject:
    """The object in a field; empty when the field is missing or null."""
    value = data.get(field) or {}
    if not isinstance(value, dict):
        raise TypeError(f"{field} is no object")
    return value


def number(data: JsonObject, field: str) -> float | None:
    """The number in a field, or None when the field is missing or null."""
    value = data.get(field)
    if value is not None and not isinstance(value, (int, float)):
        raise TypeError(f"{field} is no number")
    return value
