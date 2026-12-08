"""Load MCP server instructions from an editable Markdown file."""

from __future__ import annotations

import os
from pathlib import Path

# Bundled default next to this package (easy to review in the repo).
_PACKAGE_INSTRUCTIONS = Path(__file__).with_name("agent_instructions.md")

# Checked after cwd-relative local override so operators can customize without editing the package.
_LOCAL_OVERRIDE_CANDIDATES = (
    Path("local/agent_instructions.md"),
    Path(__file__).resolve().parents[2] / "local" / "agent_instructions.md",
)

_FALLBACK_INSTRUCTIONS = """\
Read-only access to the user's local macOS WhatsApp Desktop conversations.
Use list_chats / search_contacts, then get_messages or search_messages.
Use get_media for attachments. Prefer media_url Markdown embeds when present.
Never send or modify WhatsApp messages. Timestamps are ISO-8601 UTC.
"""


def load_agent_instructions() -> str:
    """Return server instructions for the MCP initialize handshake.

    Resolution order:
    1. ``WHATSAPP_MCP_INSTRUCTIONS_FILE`` (absolute or relative path)
    2. ``local/agent_instructions.md`` (cwd or repo ``local/``, gitignored)
    3. Bundled ``agent_instructions.md`` next to this module
    4. Short built-in fallback string
    """
    env_path = os.environ.get("WHATSAPP_MCP_INSTRUCTIONS_FILE", "").strip()
    candidates: list[Path] = []
    if env_path:
        candidates.append(Path(env_path).expanduser())
    candidates.extend(_LOCAL_OVERRIDE_CANDIDATES)
    candidates.append(_PACKAGE_INSTRUCTIONS)

    seen: set[Path] = set()
    for path in candidates:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text:
            return text

    return _FALLBACK_INSTRUCTIONS.strip()
