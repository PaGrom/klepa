"""The part of JSON Schema a tool may use (#635): one object of named fields, each a text, a number, a yes or no, a
choice, or a list of these. Core's own tools and the modules' share the checks."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from typing import Any

MAX_FIELDS = 10
MAX_CHOICES = 20
CHOICE_CHARS = 40
DESCRIPTION_CHARS = 160
NAME = re.compile(r"[a-z][a-z0-9_]{0,23}")
WORDS = {"string": "text", "integer": "number", "boolean": "true|false"}
NOTES = {"title", "description", "default"}  # said to a reader, never checked


REFUSAL_CHARS = 200


class SchemaRefused(ValueError):
    """Its text may quote what a module's author or its server wrote: it is made one short plain line here, once."""

    def __init__(self, text: str) -> None:
        super().__init__("".join(char if plain(char) else "?" for char in text[:REFUSAL_CHARS]))


def yes_or_no(value: Any, schema: Mapping[str, Any]) -> Any:
    """A yes or no the model wrote as a word is taken as one (the owner's test, 2026-12-04: "true" was refused and the
    model gave up)."""
    if schema["type"] == "boolean" and isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    return value


def is_typed(value: Any, schema: Mapping[str, Any]) -> bool:
    kind = schema["type"]
    if "enum" in schema and value not in schema["enum"]:
        return False
    if kind == "string":
        return isinstance(value, str)
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "array":
        return isinstance(value, list) and all(is_typed(item, schema["items"]) for item in value)
    if kind == "object":  # its own content is checked by the tool (a reminder's repeat: recurrence.Rule.parse)
        return isinstance(value, dict)
    return False


def wanted(schema: Mapping[str, Any]) -> str:
    """What a value must be, in words for the model."""
    if "enum" in schema:
        return "one of " + ", ".join(str(choice) for choice in schema["enum"])
    kind = schema["type"]
    return f"a list of {schema['items']['type']}s" if kind == "array" else f"a {kind}"


def plain(text: str) -> bool:
    """One line with nothing hidden in it: no line break, control character, change of direction, half a character or
    one without a meaning. An emoji's joiner and its two usual variants stay."""
    return not any(
        (unicodedata.category(char) in ("Cc", "Cf", "Cn", "Co", "Cs", "Zl", "Zp") and char != "\u200d")
        or "\ufe00" <= char <= "\ufe0d"
        or "\U000e0100" <= char <= "\U000e01ef"
        for char in text
    )


def check_schema(tool: str, schema: object) -> None:
    """Refuses a tool whose arguments Core could not check or show on one line."""
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise SchemaRefused(f"{tool}: its arguments must be an object")
    for key in schema:
        if key not in {"$schema", "type", "properties", "required", "additionalProperties", *NOTES}:
            raise SchemaRefused(f"{tool}: {key} is not supported")
    if schema.get("additionalProperties", False) is not False:
        raise SchemaRefused(f"{tool}: additionalProperties must be false")
    fields = schema.get("properties", {})
    if not isinstance(fields, dict) or len(fields) > MAX_FIELDS:
        raise SchemaRefused(f"{tool}: properties must be an object of at most {MAX_FIELDS} fields")
    for name, field in fields.items():
        if not NAME.fullmatch(name):
            raise SchemaRefused(f"{tool}: {name} is no name for a field")
        _check_field(f"{tool}: {name}", field, lists=True)
    required = schema.get("required", [])
    if not isinstance(required, list):
        raise SchemaRefused(f"{tool}: required must be a list")
    for name in required:
        if not isinstance(name, str) or name not in fields:
            raise SchemaRefused(f"{tool}: required names {name}, which is no field")


def _check_field(where: str, field: object, *, lists: bool) -> None:
    kind = field.get("type") if isinstance(field, dict) else None
    if not isinstance(field, dict) or not isinstance(kind, str) or not (kind in WORDS or (lists and kind == "array")):
        raise SchemaRefused(f"{where} must be a string, an integer, a boolean{' or a list of these' if lists else ''}")
    own = {"array": {"items"}, "string": {"enum"}}.get(kind, set())
    for key in field:
        if key not in {"type", *own, *NOTES}:
            raise SchemaRefused(f"{where}: {key} is not supported")
    if kind == "array":
        _check_field(f"{where}: items", field.get("items"), lists=False)
    if "enum" in field:
        choices = field["enum"]
        if not isinstance(choices, list) or not 0 < len(choices) <= MAX_CHOICES:
            raise SchemaRefused(f"{where}: enum must be a list of at most {MAX_CHOICES} texts")
        for choice in choices:
            if not isinstance(choice, str) or not 0 < len(choice) <= CHOICE_CHARS or not plain(choice):
                raise SchemaRefused(f"{where}: enum holds something else than a short text")


def check_args(schema: Mapping[str, Any], args: object) -> dict[str, Any]:
    """The arguments of a call, exactly those the schema names and of their types."""
    if not isinstance(args, dict):
        raise SchemaRefused("the arguments must be an object")
    fields = schema.get("properties", {})
    if unknown := sorted(str(name) for name in args if name not in fields):
        raise SchemaRefused(f"unknown parameters: {', '.join(unknown)}")
    if missing := [name for name in schema.get("required", []) if name not in args]:
        raise SchemaRefused(f"missing parameters: {', '.join(missing)}")
    taken = {name: yes_or_no(value, fields[name]) for name, value in args.items()}
    for name, value in taken.items():
        if not is_typed(value, fields[name]):
            raise SchemaRefused(f"{name} must be {wanted(fields[name])}")
    return taken


def one_line(name: str, schema: Mapping[str, Any], description: str) -> str:
    """A tool as the model's instruction shows it."""
    required = schema.get("required", [])
    fields = ", ".join(
        f"{field}{'' if field in required else '?'}: {_word(kind)}"
        for field, kind in schema.get("properties", {}).items()
    )
    text = " ".join("".join(char if plain(char) else " " for char in description).split())
    if len(text) > DESCRIPTION_CHARS:
        text = text[: DESCRIPTION_CHARS - 1] + "…"
    return f"{name}({fields})" + (f": {text}" if text else "")


def _word(field: Mapping[str, Any]) -> str:
    if "enum" in field:
        return "|".join(field["enum"])
    if field["type"] == "array":
        return f"list of {_word(field['items'])}"
    return WORDS[field["type"]]
