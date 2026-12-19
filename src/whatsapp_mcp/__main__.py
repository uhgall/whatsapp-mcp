"""CLI entrypoint for whatsapp-mcp."""

from __future__ import annotations

import argparse
import os
import sys
import threading
import time
import webbrowser

import uvicorn
from dotenv import load_dotenv

from whatsapp_mcp.audit import DEFAULT_AUDIT_LOG_PATH, AuditLogger
from whatsapp_mcp.audit_ui import build_standalone_viewer_app
from whatsapp_mcp.media_urls import DEFAULT_MEDIA_KEY_PATH, MediaURLSigner
from whatsapp_mcp.oauth import DEFAULT_OAUTH_STATE_PATH, LocalOAuthProvider
from whatsapp_mcp.server import build_http_app, create_server


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="whatsapp-mcp",
        description="Read-only MCP server for local macOS WhatsApp SQLite conversations.",
    )
    parser.add_argument(
        "--db-dir",
        default=os.environ.get("WHATSAPP_DB_DIR"),
        help="Path to WhatsApp container directory containing ChatStorage.sqlite "
        "(default: ~/Library/Group Containers/group.net.whatsapp.WhatsApp.shared).",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http", "sse"],
        default=os.environ.get("WHATSAPP_MCP_TRANSPORT", "stdio"),
        help="MCP transport mode (default: stdio).",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("WHATSAPP_MCP_HOST", "127.0.0.1"),
        help="Bind host for HTTP transports (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("WHATSAPP_MCP_PORT", "8765")),
        help="Bind port for HTTP transports (default: 8765).",
    )
    parser.add_argument(
        "--public-url",
        default=os.environ.get("WHATSAPP_MCP_PUBLIC_URL"),
        help="Public HTTPS base URL (e.g. 'https://wa.example.com'). Required for built-in OAuth 2.1.",
    )
    parser.add_argument(
        "--oauth-password",
        default=os.environ.get("WHATSAPP_MCP_OAUTH_PASSWORD"),
        help="Passphrase (min 8 chars) for the built-in OAuth 2.1 browser approval screen (works with ChatGPT, Muse, Claude.ai, Cursor).",
    )
    parser.add_argument(
        "--oauth-state-db",
        default=os.environ.get("WHATSAPP_MCP_OAUTH_STATE_DB", str(DEFAULT_OAUTH_STATE_PATH)),
        help=f"SQLite file storing registered OAuth clients and hashed tokens (default: {DEFAULT_OAUTH_STATE_PATH}).",
    )
    parser.add_argument(
        "--oauth-reset",
        action="store_true",
        help="Revoke all previously authorized OAuth clients and tokens before starting (or exit if transport=stdio).",
    )
    parser.add_argument(
        "--api-key",
        default=os.environ.get("WHATSAPP_MCP_API_KEY"),
        help="Static Bearer token / API key for HTTP requests (alternative to OAuth for clients that support custom headers).",
    )
    parser.add_argument(
        "--mcp-path",
        default=os.environ.get("WHATSAPP_MCP_PATH", "/mcp"),
        help="HTTP mount path for the MCP endpoint (default: /mcp).",
    )
    parser.add_argument(
        "--allowed-hosts",
        default=os.environ.get("WHATSAPP_MCP_ALLOWED_HOSTS", ""),
        help="Comma-separated Host headers allowed in HTTP mode.",
    )
    parser.add_argument(
        "--allow-any-host",
        action="store_true",
        default=_env_bool("WHATSAPP_MCP_ALLOW_ANY_HOST", False),
        help="Disable DNS rebinding Host header check.",
    )
    parser.add_argument(
        "--stateful-http",
        action="store_true",
        default=_env_bool("WHATSAPP_MCP_STATEFUL_HTTP", False),
        help="Use stateful HTTP sessions instead of stateless Streamable HTTP.",
    )
    parser.add_argument(
        "--audit-log-db",
        default=os.environ.get("WHATSAPP_MCP_AUDIT_LOG_DB", str(DEFAULT_AUDIT_LOG_PATH)),
        help=f"SQLite file recording agent requests, responses, and stats (default: {DEFAULT_AUDIT_LOG_PATH}).",
    )
    parser.add_argument(
        "--no-audit-log",
        action="store_true",
        default=not _env_bool("WHATSAPP_MCP_AUDIT_LOG", True),
        help="Disable persistent audit logging and the /logs HTML viewer.",
    )
    parser.add_argument(
        "--view-logs",
        action="store_true",
        help="Launch the standalone localhost HTML Activity Log Viewer without starting the MCP endpoint.",
    )
    parser.add_argument(
        "--open",
        action="store_true",
        help="When used with --view-logs, automatically open the Activity Log Viewer in your browser.",
    )
    parser.add_argument(
        "--media-key-file",
        default=os.environ.get("WHATSAPP_MCP_MEDIA_KEY_FILE", str(DEFAULT_MEDIA_KEY_PATH)),
        help=f"Persistent 0600 HMAC key file for signed /media/ URLs (default: {DEFAULT_MEDIA_KEY_PATH}).",
    )
    parser.add_argument(
        "--media-url-ttl",
        type=int,
        default=int(os.environ.get("WHATSAPP_MCP_MEDIA_URL_TTL", "0")),
        help="Lifetime in seconds for signed /media/ URLs (default: 0 = permanent so photos stay visible in chats).",
    )
    parser.add_argument(
        "--no-media-urls",
        action="store_true",
        default=not _env_bool("WHATSAPP_MCP_MEDIA_URLS", True),
        help="Disable signed HTTP /media/ URLs in get_media responses.",
    )
    parser.add_argument(
        "--reset-media-key",
        action="store_true",
        help="Rotate the media signing key, immediately invalidating all previously minted /media/ URLs.",
    )
    parser.add_argument(
        "--backup-chat-db",
        action="store_true",
        help="Snapshot ChatStorage.sqlite into local/backups/chatstorage (skip if shrunk; keep last 3) and exit.",
    )
    parser.add_argument(
        "--backup-force",
        action="store_true",
        help="With --backup-chat-db, backup even if the source is smaller than the latest backup.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    # Load local/.env or .env if present (without overriding explicit shell env vars)
    if os.path.exists("local/.env"):
        load_dotenv("local/.env", override=False)
    load_dotenv(override=False)
    args = parse_args(argv)

    if args.backup_chat_db:
        from whatsapp_mcp.backup import backup_chat_storage, default_backup_dir
        from whatsapp_mcp.db import resolve_db_dir

        source = resolve_db_dir(args.db_dir) / "ChatStorage.sqlite"
        result = backup_chat_storage(
            source_db=source,
            backup_dir=default_backup_dir(),
            force=args.backup_force,
        )
        print(result.message, file=sys.stderr)
        if result.backup_path:
            print(result.backup_path)
        raise SystemExit(0 if result.action in {"created", "skipped_shrink"} else 1)

    if args.view_logs:
        audit_logger = AuditLogger(db_path=args.audit_log_db)
        viewer_mcp, repo = create_server(db_dir=args.db_dir, audit_logger=audit_logger)
        if repo.search_index is not None:
            repo.search_index.start_background(repo.chat_db_path)
        viewer_port = args.port
        url = f"http://127.0.0.1:{viewer_port}/logs"
        print(
            f"Starting WhatsApp MCP Activity Log Viewer on {url}\n"
            f"Audit DB: {audit_logger.db_path}",
            file=sys.stderr,
        )
        if args.open:

            def _open_soon() -> None:
                time.sleep(0.5)
                webbrowser.open(url)

            threading.Thread(target=_open_soon, daemon=True).start()
        viewer_app = build_standalone_viewer_app(audit_logger, repo=repo, mcp=viewer_mcp)
        uvicorn.run(viewer_app, host="127.0.0.1", port=viewer_port, log_level="warning")
        return

    mcp_path = args.mcp_path if args.mcp_path.startswith("/") else f"/{args.mcp_path}"
    oauth_provider: LocalOAuthProvider | None = None

    if args.oauth_password or args.public_url:
        if args.transport == "stdio":
            if args.oauth_reset:
                # Allow resetting OAuth state even without launching HTTP
                if not (args.oauth_password and args.public_url):
                    state_path = args.oauth_state_db
                    if os.path.exists(state_path):
                        os.remove(state_path)
                    print(f"Cleared OAuth state at {state_path}", file=sys.stderr)
                    return
            else:
                # Ignore OAuth env vars from .env when running local stdio mode
                pass
        else:
            if not args.public_url or not args.oauth_password:
                print(
                    "ERROR: Built-in OAuth requires BOTH --public-url (WHATSAPP_MCP_PUBLIC_URL) "
                    "and --oauth-password (WHATSAPP_MCP_OAUTH_PASSWORD, min 8 chars).",
                    file=sys.stderr,
                )
                sys.exit(2)
            oauth_provider = LocalOAuthProvider(
                public_url=args.public_url,
                password=args.oauth_password,
                mcp_path=mcp_path,
                state_db_path=args.oauth_state_db,
            )
            if args.oauth_reset:
                oauth_provider.reset_state()
                print("Cleared all existing OAuth clients and tokens.", file=sys.stderr)

    media_signer: MediaURLSigner | None = None
    if args.reset_media_key and args.transport == "stdio":
        if os.path.exists(args.media_key_file):
            os.remove(args.media_key_file)
            print(f"Rotated media signing key (removed {args.media_key_file})", file=sys.stderr)
        return

    if args.transport != "stdio" and args.public_url and not args.no_media_urls:
        media_signer = MediaURLSigner(
            public_url=args.public_url,
            key_path=args.media_key_file,
            secret=os.environ.get("WHATSAPP_MCP_MEDIA_SECRET") or None,
            ttl_seconds=args.media_url_ttl,
        )
        if args.reset_media_key:
            media_signer.reset_key()
            print(f"Rotated media signing key at {media_signer.key_path}", file=sys.stderr)

    mcp, repo = create_server(
        db_dir=args.db_dir,
        oauth_provider=oauth_provider,
        media_signer=media_signer,
        audit_log_path=args.audit_log_db,
        enable_audit_log=not args.no_audit_log,
        viewer_api_key=args.api_key,
    )

    if repo.search_index is not None:
        repo.search_index.start_background(repo.chat_db_path)
    digester = getattr(mcp, "media_digester", None)
    if digester is not None:
        digester.start_background()

    if args.transport == "stdio":
        mcp.run(transport="stdio")
        return

    allowed_hosts = [h.strip() for h in args.allowed_hosts.split(",") if h.strip()]
    allow_any_host = args.allow_any_host or (bool(args.api_key) and not allowed_hosts)

    if oauth_provider is None and not args.api_key:
        print(
            "WARNING: Running HTTP MCP server without OAuth (--oauth-password + --public-url) "
            "or --api-key. Do NOT expose an unauthenticated server to the public internet!",
            file=sys.stderr,
        )

    endpoint = mcp_path if args.transport == "streamable-http" else ("/sse" if mcp_path == "/mcp" else mcp_path)
    if oauth_provider is not None:
        auth_desc = f"OAuth 2.1 (PKCE + Dynamic Client Registration, state={oauth_provider.state_db_path})"
        public_endpoint = f"{oauth_provider.issuer_url}{endpoint}"
    elif args.api_key:
        auth_desc = "Static Bearer token / X-API-Key"
        public_endpoint = f"http://{args.host}:{args.port}{endpoint}"
    else:
        auth_desc = "DISABLED (local only)"
        public_endpoint = f"http://{args.host}:{args.port}{endpoint}"

    log_lines = (
        f"\nHome:      http://127.0.0.1:{args.port}/"
        f"\nBrowse UI: http://127.0.0.1:{args.port}/browse"
        f"\nMedia UI:  http://127.0.0.1:{args.port}/media"
    )
    if mcp.audit_logger is not None:
        log_lines += f"\nLogs UI:   http://127.0.0.1:{args.port}/logs (DB: {mcp.audit_logger.db_path})"
    if media_signer is not None:
        ttl_desc = f"TTL={media_signer.ttl_seconds}s" if media_signer.ttl_seconds > 0 else "permanent (HMAC-signed)"
        log_lines += f"\nMedia:    {media_signer.public_url}/media/... ({ttl_desc}, key={media_signer.key_path})"

    print(
        f"Starting whatsapp-mcp ({args.transport}) on http://{args.host}:{args.port}{endpoint}\n"
        f"MCP URL:  {public_endpoint}\n"
        f"Database: {repo.chat_db_path}\n"
        f"Auth:     {auth_desc}{log_lines}",
        file=sys.stderr,
    )

    app = build_http_app(
        mcp,
        transport=args.transport,
        host=args.host,
        api_key=args.api_key,
        mcp_path=mcp_path,
        public_url=args.public_url,
        stateless_http=not args.stateful_http,
        allowed_hosts=allowed_hosts or None,
        allow_any_host=allow_any_host,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
