"""The discovery schema shared by tools/list and the local Home viewer."""

from typing import Any

from whatsapp_mcp.db import CHAT_TYPE_TO_SESSION_TYPES, MESSAGE_TYPE_TO_CODES

_CHOICES = {
    "chat_type": ["all", *CHAT_TYPE_TO_SESSION_TYPES],
    "message_type": [*MESSAGE_TYPE_TO_CODES, None],
    "mode": ["auto", "fts", "like"],
    "sort": ["recent", "relevance"],
}


def public_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Trim generated labels while preserving required arguments, defaults and nullability."""
    properties = {}
    for key, spec in schema["properties"].items():
        if key == "original_resolution":  # Accepted from older clients. max_dimension=0 is equivalent.
            continue
        field = {k: v for k, v in spec.items() if k != "title" and not (k == "default" and v is None)}
        variants = field.get("anyOf")
        if variants and all(set(v) == {"type"} for v in variants):
            field["type"] = [v["type"] for v in field.pop("anyOf")]
        if key in _CHOICES:
            field["enum"] = _CHOICES[key]
        properties[key] = field
    return {**{k: v for k, v in schema.items() if k != "title"}, "properties": properties}
