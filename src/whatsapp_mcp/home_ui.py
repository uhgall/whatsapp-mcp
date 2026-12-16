"""Localhost dashboard for HTTP mode (`/`) — status, library overview, AI activity, and cloud-agent setup."""

from __future__ import annotations

import html
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from whatsapp_mcp.audit_ui import LOGOUT_FORM, VIEWER_HTML_HEADERS, ViewerAuthGuard
from whatsapp_mcp.backup import _list_backups, default_backup_dir
from whatsapp_mcp.instructions import load_agent_instructions
from whatsapp_mcp.ui_assets import load_page

if TYPE_CHECKING:
    from whatsapp_mcp.audit import AuditLogger
    from whatsapp_mcp.db import WhatsAppRepository
    from whatsapp_mcp.oauth import LocalOAuthProvider

# Suggested connector name when adding this server in ChatGPT / Claude / Muse.
DEFAULT_MCP_NAME = "whatsapp"

# Cap how long the dashboard waits on opening WhatsApp's SQLite DB so a macOS
# permission popup (which pauses open() in the kernel) never hangs the dashboard.
DB_PROBE_TIMEOUT_SECONDS = 2.5

_db_probe_lock = threading.Lock()
_db_probe_in_flight: dict[str, threading.Event] = {}


@dataclass(frozen=True)
class ComponentStatus:
    name: str
    level: str  # ok | warn | error | idle
    badge: str
    summary: str
    detail: str


def _fmt_int(n: int | None) -> str:
    if n is None:
        return "—"
    return f"{n:,}"


def _fmt_mb(size_bytes: int) -> str:
    if size_bytes >= 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 ** 3):.1f} GB"
    if size_bytes >= 1024 * 1024:
        return f"{size_bytes / (1024 ** 2):.0f} MB"
    if size_bytes >= 1024:
        return f"{size_bytes / 1024:.0f} KB"
    return f"{size_bytes} B"


def _parse_dt(iso_or_epoch: str | float | None) -> datetime | None:
    if iso_or_epoch is None or iso_or_epoch == "":
        return None
    try:
        if isinstance(iso_or_epoch, (int, float)):
            return datetime.fromtimestamp(float(iso_or_epoch), tz=timezone.utc)
        raw = str(iso_or_epoch).replace("Z", "+00:00")
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (TypeError, ValueError, OSError):
        return None


def _rel_age_from_epoch(epoch: float | None) -> str:
    if epoch is None:
        return "never"
    ago = max(0, int(time.time() - epoch))
    if ago < 10:
        return "just now"
    if ago < 60:
        return f"{ago}s ago"
    if ago < 3600:
        return f"{ago // 60}m ago"
    if ago < 86400:
        return f"{ago // 3600}h ago"
    days = ago // 86400
    return "1 day ago" if days == 1 else f"{days} days ago"


def _fmt_local_short(iso_or_epoch: str | float | None) -> str:
    dt = _parse_dt(iso_or_epoch)
    if dt is None:
        return "—"
    local = dt.astimezone()
    now = datetime.now().astimezone()
    if local.date() == now.date():
        return f"Today, {local.strftime('%H:%M')}"
    if local.year == now.year:
        return local.strftime("%b %-d, %H:%M")
    return local.strftime("%b %-d, %Y")


def _fmt_month_year(iso_or_epoch: str | float | None) -> str:
    dt = _parse_dt(iso_or_epoch)
    if dt is None:
        return ""
    return dt.astimezone().strftime("%b %Y")


def _probe_chat_db(chat_db: Path) -> tuple[str, str, str, str, int | None]:
    """Return (level, badge, summary, detail, chat_count)."""
    if not chat_db.exists():
        return (
            "error",
            "Missing",
            "Database not found",
            "Open WhatsApp Desktop, sign in, and refresh.",
            None,
        )
    try:
        conn = sqlite3.connect(f"file:{chat_db}?mode=ro", uri=True, timeout=2.0)
        try:
            conn.execute("PRAGMA query_only = ON")
            count = int(conn.execute("SELECT COUNT(*) FROM ZWACHATSESSION").fetchone()[0])
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        return (
            "error",
            "Permission needed",
            "Cannot read the WhatsApp database",
            "Grant Full Disk Access to whatsapp-mcp-python, then restart.",
            None,
        )
    return (
        "ok",
        "Connected",
        "Connected",
        "Read-only.",
        count,
    )


def _probe_backups() -> ComponentStatus:
    try:
        bdir = default_backup_dir()
        backups = _list_backups(bdir)
    except Exception:
        backups = []
    if not backups:
        return ComponentStatus(
            name="Backups",
            level="idle",
            badge="Scheduled",
            summary="None yet · Sundays 3:15 AM",
            detail="Keeps the 3 newest copies. Skipped if the database shrinks.",
        )
    latest = backups[0]
    try:
        st = latest.stat()
        age = _rel_age_from_epoch(st.st_mtime)
        size = _fmt_mb(st.st_size)
    except OSError:
        age = "recently"
        size = ""
    count = len(backups)
    plural = "snapshot" if count == 1 else "snapshots"
    size_part = f" · {size}" if size else ""
    return ComponentStatus(
        name="Backups",
        level="ok",
        badge="Up to date",
        summary=f"{count} kept · latest {age}{size_part}",
        detail="Sundays at 3:15 AM. Skipped if the database shrinks.",
    )


def _probe_db_and_stats(
    repo: WhatsAppRepository,
    *,
    timeout: float = DB_PROBE_TIMEOUT_SECONDS,
) -> tuple[ComponentStatus, list[dict[str, str]]]:
    """Probe ChatStorage.sqlite + stats with a bounded timeout.

    On macOS Sequoia, opening another app's Group Container can pause in the kernel
    while a TCC permission dialog is waiting on screen. Running the probe on a single
    daemon thread with a short timeout keeps the dashboard instant and explains what
    to click instead of hanging the browser tab.
    """
    chat_db = repo.chat_db_path
    key = str(chat_db)

    with _db_probe_lock:
        existing = _db_probe_in_flight.get(key)
        if existing is not None and not existing.is_set():
            return (
                ComponentStatus(
                    name="WhatsApp",
                    level="warn",
                    badge="Waiting on macOS",
                    summary="Waiting on a macOS permission dialog",
                    detail="Allow access, or grant Full Disk Access to whatsapp-mcp-python.",
                ),
                [],
            )
        done = threading.Event()
        _db_probe_in_flight[key] = done

    box: dict[str, Any] = {}

    def _run() -> None:
        try:
            level, badge, summary, detail, _chat_count = _probe_chat_db(chat_db)
            comp = ComponentStatus(
                name="WhatsApp",
                level=level,
                badge=badge,
                summary=summary,
                detail=detail,
            )
            cards: list[dict[str, str]] = []
            if level == "ok":
                try:
                    st = repo.get_stats(top_chats=0)
                    by_type = st.get("chats_by_type") or {}
                    total_chats = sum(int(v) for v in by_type.values())
                    direct = int(by_type.get("direct") or 0)
                    groups = int(by_type.get("group") or 0)
                    chat_sub_parts = []
                    if direct:
                        chat_sub_parts.append(f"{direct:,} direct")
                    if groups:
                        chat_sub_parts.append(f"{groups:,} groups")
                    chat_sub = " · ".join(chat_sub_parts) or "Active chats"

                    total_msgs = int(st.get("total_messages") or 0)
                    sent_by_me = int(st.get("sent_by_me") or 0)
                    earliest = _fmt_month_year(st.get("earliest_message_date"))
                    msg_sub = f"History since {earliest}" if earliest else "All synced messages"
                    pct = f"{round((sent_by_me / total_msgs) * 100)}% of messages" if total_msgs > 0 else "—"

                    latest_dt = _parse_dt(st.get("latest_message_date"))
                    latest_rel = _rel_age_from_epoch(latest_dt.timestamp()) if latest_dt else "—"
                    latest_exact = _fmt_local_short(st.get("latest_message_date"))

                    cards = [
                        {"label": "Conversations", "value": _fmt_int(total_chats), "sub": chat_sub},
                        {"label": "Messages", "value": _fmt_int(total_msgs), "sub": msg_sub},
                        {"label": "Sent by you", "value": _fmt_int(sent_by_me), "sub": pct},
                        {"label": "Latest message", "value": latest_rel, "sub": latest_exact},
                    ]
                except Exception:
                    pass
            box["result"] = (comp, cards)
        finally:
            done.set()
            with _db_probe_lock:
                if _db_probe_in_flight.get(key) is done:
                    _db_probe_in_flight.pop(key, None)

    t = threading.Thread(target=_run, name="whatsapp-mcp-db-probe", daemon=True)
    t.start()
    if done.wait(timeout=timeout) and "result" in box:
        return box["result"]

    return (
        ComponentStatus(
            name="WhatsApp",
            level="warn",
            badge="Waiting on macOS",
            summary="Waiting on a macOS permission dialog",
            detail="Allow access, or grant Full Disk Access to whatsapp-mcp-python.",
        ),
        [],
    )


def gather_dashboard(
    *,
    repo: WhatsAppRepository | None = None,
    audit_logger: AuditLogger | None = None,
    oauth_provider: LocalOAuthProvider | None = None,
    mcp_url: str | None = None,
) -> dict[str, Any]:
    """Collect localhost dashboard fields. Never raises — degraded fields stay graceful."""
    components: list[ComponentStatus] = []
    stats_cards: list[dict[str, str]] = []
    recent_agents: list[dict[str, Any]] = []
    activity_summary = {"total_calls": 0, "error_calls": 0, "active_agents": 0, "last_when": "—", "enabled": False}

    # 1. WhatsApp database (health check, bounded so TCC popups never hang the page)
    if repo is None:
        components.append(
            ComponentStatus(
                name="WhatsApp",
                level="idle",
                badge="Not linked",
                summary="Not linked",
                detail="No WhatsApp database directory.",
            )
        )
    else:
        db_comp, stats_cards = _probe_db_and_stats(repo)
        components.append(db_comp)

    # 2. Fast message search
    index = getattr(repo, "search_index", None) if repo is not None else None
    if index is None:
        components.append(
            ComponentStatus(
                name="Search",
                level="idle",
                badge="Basic mode",
                summary="Off",
                detail="Searches scan WhatsApp directly.",
            )
        )
    else:
        try:
            ist = index.stats()
            doc_count = int(ist.get("document_count") or 0)
            if ist.get("ready"):
                synced = _rel_age_from_epoch(ist.get("synced_at"))
                components.append(
                    ComponentStatus(
                        name="Search",
                        level="ok",
                        badge="Ready",
                        summary=f"{doc_count:,} indexed · {synced}",
                        detail="New messages every 30 seconds.",
                    )
                )
            else:
                components.append(
                    ComponentStatus(
                        name="Search",
                        level="warn",
                        badge="Building",
                        summary=f"Indexing · {doc_count:,} so far",
                        detail="Searches still work while this finishes.",
                    )
                )
        except Exception as exc:
            components.append(
                ComponentStatus(
                    name="Search",
                    level="warn",
                    badge="Notice",
                    summary="Index unreadable",
                    detail=f"Searching WhatsApp directly ({exc}).",
                )
            )

    # 3. Cloud connection & sign-in
    if mcp_url and oauth_provider is not None:
        sess = oauth_provider.session_summary()
        grants = sess["active_grants"]
        grant_text = (
            "No apps signed in"
            if grants == 0
            else ("1 app signed in" if grants == 1 else f"{grants} apps signed in")
        )
        components.append(
            ComponentStatus(
                name="Cloud sign-in",
                level="ok",
                badge="Ready",
                summary=grant_text,
                detail="Each new app needs your passphrase.",
            )
        )
    elif mcp_url:
        components.append(
            ComponentStatus(
                name="Cloud sign-in",
                level="warn",
                badge="Passphrase missing",
                summary="Passphrase missing",
                detail="Set WHATSAPP_MCP_OAUTH_PASSWORD and restart.",
            )
        )
    else:
        components.append(
            ComponentStatus(
                name="Cloud sign-in",
                level="warn",
                badge="Local only",
                summary="Local only",
                detail="Run ./install.sh to connect ChatGPT, Claude, or Muse.",
            )
        )

    # 4. Weekly backups
    components.append(_probe_backups())

    # 5. AI activity (last 24h)
    if audit_logger is not None:
        activity_summary["enabled"] = True
        try:
            astats = audit_logger.get_stats(hours=24)
            ov = astats.get("overview") or {}
            total = int(ov.get("total_calls") or 0)
            errors = int(ov.get("error_calls") or 0)
            active_agents = int(ov.get("active_agents") or 0)
            last_raw = ov.get("last_event") or ov.get("last_ts")
            last_dt = _parse_dt(last_raw)
            activity_summary.update(
                {
                    "total_calls": total,
                    "error_calls": errors,
                    "active_agents": active_agents,
                    "last_when": _rel_age_from_epoch(last_dt.timestamp()) if last_dt else "—",
                }
            )
            for a in (astats.get("agents") or [])[:5]:
                a_dt = _parse_dt(a.get("last_seen") or a.get("last_ts"))
                recent_agents.append(
                    {
                        "name": a.get("agent_name") or a.get("agent_id") or "Unknown client",
                        "calls": int(a.get("calls") or 0),
                        "errors": int(a.get("error_calls") or 0),
                        "when": _rel_age_from_epoch(a_dt.timestamp()) if a_dt else "—",
                    }
                )
        except Exception:
            pass

    # Overall health rollup
    levels = [c.level for c in components]
    if "error" in levels:
        overall = {
            "level": "error",
            "pill": "Action needed",
            "title": "WhatsApp database needs attention",
            "detail": next((c.detail for c in components if c.level == "error"), "Check the component status below."),
        }
    elif "warn" in levels:
        warn_names = [c.name.lower() for c in components if c.level == "warn"]
        overall = {
            "level": "warn",
            "pill": "Running with notice",
            "title": "Bridge is running — one item to check",
            "detail": f"WhatsApp is connected. Check {', '.join(warn_names)} below.",
        }
    else:
        overall = {
            "level": "ok",
            "pill": "Healthy",
            "title": "Everything is running smoothly",
            "detail": "WhatsApp Desktop is connected read-only, instant search is ready, and cloud AI apps can connect through your private tunnel.",
        }

    return {
        "overall": overall,
        "components": components,
        "stats_cards": stats_cards,
        "activity_summary": activity_summary,
        "recent_agents": recent_agents,
    }


def _copy_row(*, label: str, value: str, hint: str = "") -> str:
    safe_label = html.escape(label)
    safe_value = html.escape(value)
    safe_hint = html.escape(hint) if hint else ""
    hint_html = f'<div class="hint">{safe_hint}</div>' if safe_hint else ""
    return (
        f'<div class="field">'
        f'<div class="field-label">{safe_label}</div>'
        f'<div class="copy-row">'
        f'<code class="value" data-copy="{safe_value}">{safe_value}</code>'
        f'<button type="button" class="copy-btn" data-copy="{safe_value}" aria-label="Copy {safe_label}">Copy</button>'
        f"</div>"
        f"{hint_html}"
        f"</div>"
    )


def _render_hero(
    overall: dict[str, str],
    components: list[ComponentStatus],
    stats: list[dict[str, str]],
) -> str:
    level = html.escape(overall["level"])
    stat_rows = []
    for card in stats:
        sub = card.get("sub") or ""
        line = html.escape(card["value"])
        if sub:
            line += f' <span class="health-sub">· {html.escape(sub)}</span>'
        stat_rows.append(
            f'<div class="health-item">'
            f'<div class="health-name">{html.escape(card["label"])}</div>'
            f'<div class="health-line">{line}</div>'
            f"</div>"
        )
    health_rows = []
    for c in components:
        c_level = html.escape(c.level)
        line = c.summary if c.level == "ok" else (c.detail or c.summary)
        health_rows.append(
            f'<div class="health-item level-{c_level}">'
            f'<div class="health-name"><span class="dot" aria-hidden="true"></span>{html.escape(c.name)}</div>'
            f'<div class="health-line">{html.escape(line)}</div>'
            f"</div>"
        )
    body_parts = []
    if stat_rows:
        body_parts.append(f'<div class="hero-comps" aria-label="Library">{"".join(stat_rows)}</div>')
    if health_rows:
        body_parts.append(
            f'<div class="hero-comps" aria-label="System health">{"".join(health_rows)}</div>'
        )
    body = f'<div class="hero-body">{"".join(body_parts)}</div>' if body_parts else ""
    note = ""
    if overall["level"] != "ok" and overall.get("detail"):
        note = f'<p>{html.escape(overall["detail"])}</p>'
    return (
        f'<section class="hero level-{level}">'
        f'<div class="hero-top">'
        f'<div class="hero-main">'
        f'<span class="dot" aria-hidden="true"></span>'
        f'<h2>{html.escape(overall["title"])}</h2>'
        f"{note}"
        f"</div>"
        f'<button type="button" class="refresh-btn">Refresh status</button>'
        f"</div>"
        f"{body}"
        f"</section>"
    )


def _render_activity(summary: dict[str, Any], agents: list[dict[str, Any]]) -> str:
    if not summary.get("enabled"):
        body = '<p class="empty">Activity logging is turned off.</p>'
    elif summary["total_calls"] == 0:
        body = (
            '<p class="empty">No AI apps have read messages in the last 24 hours. '
            "Once you connect ChatGPT, Claude, Muse, or Cursor, their activity appears here.</p>"
        )
    else:
        total = summary["total_calls"]
        errs = summary["error_calls"]
        err_part = f" · {errs} error(s)" if errs else " · no errors"
        rows = []
        for a in agents:
            call_word = "call" if a["calls"] == 1 else "calls"
            err_badge = f' <span class="mini-err">{a["errors"]} err</span>' if a["errors"] else ""
            rows.append(
                f'<div class="agent-row">'
                f'<span class="agent-name">{html.escape(str(a["name"]))}</span>'
                f'<span class="agent-meta">{a["calls"]:,} {call_word}{err_badge} · {html.escape(str(a["when"]))}</span>'
                f"</div>"
            )
        body = (
            f'<div class="act-summary">'
            f'<strong>{total:,}</strong> requests in the last 24 hours{err_part} · latest {html.escape(str(summary["last_when"]))}'
            f"</div>"
            f'<div class="agent-list">{"".join(rows)}</div>'
        )

    return (
        '<div class="card">'
        '<div class="card-head">'
        "<h3>Recent AI activity</h3>"
        '<a class="card-link" href="/logs">Open Activity log →</a>'
        "</div>"
        f"{body}"
        "</div>"
    )


def _render_setup(*, mcp_name: str, mcp_url: str | None, oauth_passphrase: str | None) -> str:
    if mcp_url and oauth_passphrase:
        return (
            '<div class="card setup-card" id="connect">'
            '<div class="card-head">'
            "<h3>Connect a cloud AI app</h3>"
            '<span class="card-sub">ChatGPT · Claude · Muse</span>'
            "</div>"
            '<ol class="steps">'
            "<li>In your AI app, add a custom connector (<strong>MCP</strong>) and choose <strong>OAuth</strong> sign-in. Leave Client ID and Secret blank.</li>"
            "<li>Paste the <strong>Name</strong> and <strong>Server address</strong> below.</li>"
            "<li>When a browser approval window opens, paste your <strong>Approval passphrase</strong> and click Approve.</li>"
            "</ol>"
            '<div class="fields">'
            f"{_copy_row(label='Connector name', value=mcp_name, hint='Label shown inside your AI app — any name works.')}"
            f"{_copy_row(label='Server address (MCP URL)', value=mcp_url, hint='The private web address your AI app connects to.')}"
            f"{_copy_row(label='Approval passphrase', value=oauth_passphrase, hint='Requested once per AI app on the browser approval screen.')}"
            "</div>"
            '<p class="setup-foot">This dashboard only opens on your Mac — your passphrase is never shown on the public tunnel.</p>'
            "</div>"
        )
    if mcp_url:
        return (
            '<div class="card setup-card" id="connect">'
            '<div class="card-head">'
            "<h3>Connect a cloud AI app</h3>"
            '<span class="card-sub">Almost ready</span>'
            "</div>"
            f'<p class="empty">Your server address is <code>{html.escape(mcp_url)}</code>, '
            "but no approval passphrase is set yet. Add <code>WHATSAPP_MCP_OAUTH_PASSWORD</code> "
            "in <code>local/.env</code> and restart.</p>"
            "</div>"
        )
    return (
        '<div class="card setup-card" id="connect">'
        '<div class="card-head">'
        "<h3>Connect a cloud AI app</h3>"
        '<span class="card-sub">Not set up yet</span>'
        "</div>"
        '<p class="empty">To connect ChatGPT, Claude, or Muse from the web, run <code>./install.sh</code> '
        "(or set <code>WHATSAPP_MCP_PUBLIC_URL</code> and <code>WHATSAPP_MCP_OAUTH_PASSWORD</code> "
        "in <code>local/.env</code>) and restart. Your copyable details will appear right here.</p>"
        "</div>"
    )


def _render_how_it_works() -> str:
    steps = [
        (
            "1",
            "WhatsApp Desktop",
            "Runs normally on your Mac and keeps a local copy of your chats and downloaded media.",
        ),
        (
            "2",
            "This local bridge",
            "Reads that local copy strictly read-only and maintains a fast search index. It can never send, edit, or delete messages.",
        ),
        (
            "3",
            "Your private tunnel",
            "Opens a narrow doorway on the internet solely for the AI connector address. This dashboard, Browse, and Activity log stay strictly on your Mac.",
        ),
        (
            "4",
            "Your AI apps",
            "After you approve an app once with your passphrase, it can search and read chats you ask about — and every lookup is recorded in the Activity log.",
        ),
    ]
    cols = []
    for num, title, desc in steps:
        cols.append(
            f'<div class="how-step">'
            f'<div class="how-num">{num}</div>'
            f'<h4>{html.escape(title)}</h4>'
            f'<p>{html.escape(desc)}</p>'
            f"</div>"
        )
    return (
        '<section class="card how-card" id="how">'
        '<div class="card-head">'
        "<h3>How it works</h3>"
        '<span class="card-sub">What runs where, and how your chats stay private</span>'
        "</div>"
        f'<div class="how-grid">{"".join(cols)}</div>'
        "</section>"
    )


def _markdown_lite(text: str) -> str:
    """Tiny Markdown subset → HTML for the tool-instructions panel (no extra dependency)."""
    import re

    raw_lines = text.splitlines()
    # Fold Markdown soft-wrap continuations (indented non-list lines) into the previous line.
    lines: list[str] = []
    for raw in raw_lines:
        if (
            lines
            and raw.startswith((" ", "\t"))
            and raw.strip()
            and not re.match(r"^\s*([-*]|\d+\.)\s+", raw)
            and not raw.lstrip().startswith(("#", ">"))
        ):
            lines[-1] = lines[-1].rstrip() + " " + raw.strip()
            continue
        lines.append(raw)
    out: list[str] = []
    in_ul = False
    in_ol = False
    saw_content = False

    def close_lists() -> None:
        nonlocal in_ul, in_ol
        if in_ul:
            out.append("</ul>")
            in_ul = False
        if in_ol:
            out.append("</ol>")
            in_ol = False

    def inline(s: str) -> str:
        s = html.escape(s)
        s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
        s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
        return s

    for raw in lines:
        line = raw.rstrip()
        # Skip editor notes (blockquotes) and HTML comments entirely.
        if line.lstrip().startswith(">"):
            continue
        if "<!--" in line:
            continue
        if not line.strip():
            if saw_content:
                close_lists()
            continue
        saw_content = True
        if line.startswith("## "):
            close_lists()
            out.append(f"<h4>{inline(line[3:].strip())}</h4>")
            continue
        if line.startswith("# "):
            close_lists()
            out.append(f"<h4>{inline(line[2:].strip())}</h4>")
            continue
        m_ul = re.match(r"^[-*]\s+(.*)$", line)
        if m_ul:
            if in_ol:
                out.append("</ol>")
                in_ol = False
            if not in_ul:
                out.append("<ul>")
                in_ul = True
            out.append(f"<li>{inline(m_ul.group(1))}</li>")
            continue
        m_ol = re.match(r"^(\d+)\.\s+(.*)$", line)
        if m_ol:
            if in_ul:
                out.append("</ul>")
                in_ul = False
            if not in_ol:
                out.append("<ol>")
                in_ol = True
            out.append(f"<li>{inline(m_ol.group(2))}</li>")
            continue
        close_lists()
        out.append(f"<p>{inline(line)}</p>")
    close_lists()
    return "\n".join(out)


def _render_tool_instructions() -> str:
    body = _markdown_lite(load_agent_instructions())
    return (
        '<section class="card instructions-card" id="tool-instructions">'
        '<div class="card-head">'
        "<h3>Tool instructions</h3>"
        '<span class="card-sub">What connected AI apps are told at handshake '
        "(from <code>agent_instructions.md</code>)</span>"
        "</div>"
        f'<div class="instructions-body">{body}</div>'
        "</section>"
    )


def _render_client_tools(mcp: Any | None) -> str:
    """Second panel: each tools/list entry, with the description string unescaped."""
    import json

    from mcp_types import Tool as MCPTool

    manager = getattr(mcp, "_tool_manager", None) if mcp is not None else None
    tools = manager.list_tools() if manager is not None else []
    blocks: list[str] = []
    for info in tools:
        tool = MCPTool(
            name=info.name,
            title=info.title,
            description=info.description,
            input_schema=info.parameters,
            output_schema=info.output_schema,
            annotations=info.annotations,
            icons=info.icons,
        )
        payload = tool.model_dump(mode="json", by_alias=True, exclude_none=True)
        description = str(payload.get("description") or "")
        rest = {key: value for key, value in payload.items() if key not in {"name", "description"}}
        blocks.append(
            '<article class="tool-wire">'
            f"<h4>{html.escape(str(payload.get('name') or info.name))}</h4>"
            '<div class="field-label">description</div>'
            f"<pre>{html.escape(description)}</pre>"
            '<div class="field-label">inputSchema and other fields</div>'
            f"<pre>{html.escape(json.dumps(rest, indent=2, ensure_ascii=False))}</pre>"
            "</article>"
        )
    if not blocks:
        body = '<p class="instructions-body">No tools are registered.</p>'
    else:
        body = f'<div class="tool-wire-list">{"".join(blocks)}</div>'
    return (
        '<section class="card instructions-card" id="tool-descriptions">'
        '<div class="card-head">'
        "<h3>Tool descriptions</h3>"
        '<span class="card-sub">What connected AI apps receive from <code>tools/list</code> '
        "(docstring as <code>description</code>, parameters as <code>inputSchema</code>)</span>"
        "</div>"
        f"{body}"
        "</section>"
    )


def render_home_html(
    *,
    mcp_name: str = DEFAULT_MCP_NAME,
    mcp_url: str | None = None,
    oauth_passphrase: str | None = None,
    show_logout: bool = False,
    dashboard: dict[str, Any] | None = None,
    mcp: Any | None = None,
) -> str:
    """Render the wide desktop localhost dashboard."""
    dash = dashboard or gather_dashboard(mcp_url=mcp_url)
    overall = dash["overall"]
    components: list[ComponentStatus] = list(dash.get("components") or [])
    stats_cards: list[dict[str, str]] = list(dash.get("stats_cards") or [])
    activity_summary: dict[str, Any] = dash.get("activity_summary") or {}
    recent_agents: list[dict[str, Any]] = list(dash.get("recent_agents") or [])

    top_pill = (
        f'<span class="top-status level-{html.escape(overall["level"])}">'
        f'<span class="dot" aria-hidden="true"></span>'
        f'{html.escape(overall["pill"])}'
        f"</span>"
    )
    hero = _render_hero(overall, components, stats_cards)
    stats = ""
    act_html = _render_activity(activity_summary, recent_agents)
    setup_html = _render_setup(mcp_name=mcp_name, mcp_url=mcp_url, oauth_passphrase=oauth_passphrase)
    how_html = _render_how_it_works()
    instructions_html = _render_tool_instructions()
    tool_descriptions_html = _render_client_tools(mcp)
    logout = LOGOUT_FORM if show_logout else ""

    return load_page(
        "home.html",
        top_status=top_pill,
        hero=hero,
        stats=stats,
        activity=act_html,
        setup=setup_html,
        how=how_html,
        instructions=instructions_html,
        tool_descriptions=tool_descriptions_html,
        logout=logout,
    )


def register_home_route(
    mcp,
    *,
    guard: ViewerAuthGuard,
    oauth_provider: LocalOAuthProvider | None = None,
    repo: WhatsAppRepository | None = None,
    mcp_path: str = "/mcp",
) -> None:
    """Mount the localhost dashboard at ``/`` (404 on the public tunnel)."""

    norm_path = mcp_path if mcp_path.startswith("/") else f"/{mcp_path}"

    def _unauthorized() -> Response:
        return HTMLResponse("Not Found", status_code=404, headers=VIEWER_HTML_HEADERS)

    async def home_page(request: Request) -> Response:
        ok, is_remote = guard.is_authorized(request)
        if not ok:
            return _unauthorized()

        mcp_url: str | None = None
        passphrase: str | None = None
        if oauth_provider is not None:
            mcp_url = oauth_provider.resource_server_url
            passphrase = oauth_provider.passphrase
        elif getattr(mcp, "_public_url", None):
            base = str(mcp._public_url).rstrip("/")
            mcp_url = f"{base}{norm_path}"

        audit = getattr(mcp, "audit_logger", None)
        dashboard = await anyio.to_thread.run_sync(
            lambda: gather_dashboard(
                repo=repo,
                audit_logger=audit,
                oauth_provider=oauth_provider,
                mcp_url=mcp_url,
            )
        )

        return HTMLResponse(
            render_home_html(
                mcp_name=DEFAULT_MCP_NAME,
                mcp_url=mcp_url,
                oauth_passphrase=passphrase,
                show_logout=is_remote,
                dashboard=dashboard,
                mcp=mcp,
            ),
            headers=VIEWER_HTML_HEADERS,
        )

    mcp.custom_route("/", methods=["GET"])(home_page)


# Kept for the standalone localhost-only viewer app.
async def home_page(_request: Request) -> Response:
    return HTMLResponse(render_home_html(), headers=VIEWER_HTML_HEADERS)
