#!/usr/bin/env python3
"""Probe Google / Gemini models through OpenRouter (text and optional vision).

Loads ``local/.env`` when present. Does not print API keys or full error bodies
that may contain account ids.

Examples:
  uv run python scripts/openrouter_google_probe.py
  uv run python scripts/openrouter_google_probe.py --vision
  uv run python scripts/openrouter_google_probe.py --model google/gemini-2.5-flash
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

# Repo root on PYTHONPATH when run via ``uv run`` from project root.
from dotenv import load_dotenv

from whatsapp_mcp.openrouter import OpenRouterClient, OpenRouterError

# Slugs that are commonly used for digest / routing checks (override with --model).
DEFAULT_GOOGLE_MODELS = (
    "google/gemini-3-flash-preview",
    "google/gemini-3.8-flash",
    "google/gemini-4-hydrogen",
)

# 1×1 PNG (stdlib fixture, same as tests).
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)

_REDACT = re.compile(
    r"(user_[A-Za-z0-9]+|sk-or-[A-Za-z0-9-]+)",
    re.I,
)


def list_google_models(client: OpenRouterClient) -> list[str]:
    req = urllib.request.Request(
        f"{client.base_url}/models",
        headers={"Authorization": f"Bearer {client.api_key}", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.load(resp)
    ids: list[str] = []
    for row in data.get("data") or []:
        if isinstance(row, dict):
            mid = str(row.get("id") or "")
            if mid.startswith("google/"):
                ids.append(mid)
    return sorted(ids)


def _load_env() -> None:
    root = Path(__file__).resolve().parents[1]
    env_file = root / "local" / ".env"
    if env_file.is_file():
        load_dotenv(env_file, override=False)


def _sanitize(err: str, *, max_len: int = 420) -> str:
    text = _REDACT.sub("<redacted>", err)
    if len(text) <= max_len:
        return text
    return text[: max_len - 3] + "..."


def _hint_from_error(err: str) -> str | None:
    lower = err.lower()
    if "403" in lower or "forbidden" in lower:
        return "likely blocked (region, provider policy, or account)"
    if "geo" in lower or "location" in lower or "not available in your country" in lower:
        return "likely geo-blocked for this provider route"
    if "404" in lower:
        return "model slug may be wrong or retired on OpenRouter"
    if "429" in lower:
        return "rate limited"
    return None


def _extract_provider_meta(exc: OpenRouterError) -> str | None:
    msg = str(exc)
    if "{" not in msg:
        return None
    try:
        start = msg.index("{")
        blob = json.loads(msg[start:])
    except (ValueError, json.JSONDecodeError):
        return None
    error = blob.get("error") if isinstance(blob, dict) else None
    if not isinstance(error, dict):
        return None
    meta = error.get("metadata")
    if not isinstance(meta, dict):
        return None
    bits: list[str] = []
    for key in ("provider_name", "provider_error_code"):
        val = meta.get(key)
        if val:
            bits.append(f"{key}={val}")
    raw = meta.get("raw")
    if isinstance(raw, str) and raw.strip():
        bits.append(f"raw={_sanitize(raw, max_len=120)}")
    return "; ".join(bits) if bits else None


def probe_text(client: OpenRouterClient, model: str, *, timeout_s: float) -> dict[str, Any]:
    messages = [
        {
            "role": "user",
            "content": 'Reply with exactly one JSON object: {"ok": true, "model_probe": "text"}',
        }
    ]
    t0 = time.perf_counter()
    try:
        result = client.chat(
            model=model,
            messages=messages,
            max_tokens=64,
            temperature=0,
            json_mode=True,
            timeout_s=timeout_s,
            reasoning_effort=None,
        )
        elapsed = (time.perf_counter() - t0) * 1000.0
        preview = (result.text or "").strip().replace("\n", " ")[:80]
        return {
            "model": model,
            "mode": "text",
            "status": "ok",
            "latency_ms": round(elapsed, 1),
            "resolved_model": result.model,
            "tokens_in": result.tokens_in,
            "tokens_out": result.tokens_out,
            "cost_usd": result.cost_usd,
            "finish_reason": result.finish_reason,
            "preview": preview,
        }
    except OpenRouterError as exc:
        elapsed = (time.perf_counter() - t0) * 1000.0
        err = _sanitize(str(exc))
        return {
            "model": model,
            "mode": "text",
            "status": "error",
            "latency_ms": round(elapsed, 1),
            "error": err,
            "hint": _hint_from_error(err),
            "provider": _extract_provider_meta(exc),
        }


def probe_vision(client: OpenRouterClient, model: str, *, timeout_s: float) -> dict[str, Any]:
    data_url = "data:image/png;base64," + base64.b64encode(_TINY_PNG).decode("ascii")
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "What is one word that describes this image? Reply JSON: {\"color\": \"...\"}"},
                {"type": "image_url", "image_url": {"url": data_url}},
            ],
        }
    ]
    t0 = time.perf_counter()
    try:
        result = client.chat(
            model=model,
            messages=messages,
            max_tokens=64,
            temperature=0,
            json_mode=True,
            timeout_s=timeout_s,
            reasoning_effort=None,
        )
        elapsed = (time.perf_counter() - t0) * 1000.0
        preview = (result.text or "").strip().replace("\n", " ")[:80]
        return {
            "model": model,
            "mode": "vision",
            "status": "ok",
            "latency_ms": round(elapsed, 1),
            "resolved_model": result.model,
            "tokens_in": result.tokens_in,
            "tokens_out": result.tokens_out,
            "cost_usd": result.cost_usd,
            "finish_reason": result.finish_reason,
            "preview": preview,
        }
    except OpenRouterError as exc:
        elapsed = (time.perf_counter() - t0) * 1000.0
        err = _sanitize(str(exc))
        return {
            "model": model,
            "mode": "vision",
            "status": "error",
            "latency_ms": round(elapsed, 1),
            "error": err,
            "hint": _hint_from_error(err),
            "provider": _extract_provider_meta(exc),
        }


def _print_row(row: dict[str, Any]) -> None:
    mode = row["mode"]
    model = row["model"]
    if row["status"] == "ok":
        print(
            f"OK   {mode:6} {model}\n"
            f"     {row['latency_ms']} ms · in={row['tokens_in']} out={row['tokens_out']} "
            f"cost=${row['cost_usd']:.6f} · finish={row.get('finish_reason')}\n"
            f"     resolved={row.get('resolved_model')}\n"
            f"     preview={row.get('preview')!r}"
        )
    else:
        print(f"FAIL {mode:6} {model} · {row['latency_ms']} ms")
        if row.get("hint"):
            print(f"     hint: {row['hint']}")
        if row.get("provider"):
            print(f"     provider: {row['provider']}")
        print(f"     error: {row.get('error')}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--model",
        action="append",
        dest="models",
        metavar="SLUG",
        help="OpenRouter model slug (repeatable). Default: a few google/gemini-* slugs.",
    )
    parser.add_argument("--vision", action="store_true", help="Also send a 1×1 PNG image_url request.")
    parser.add_argument("--timeout", type=float, default=90.0, help="Per-request timeout in seconds.")
    parser.add_argument("--json", action="store_true", help="Print one JSON object with all results.")
    parser.add_argument(
        "--list-models",
        action="store_true",
        help="Print google/* slugs from OpenRouter /models and exit (no chat calls).",
    )
    args = parser.parse_args(argv)

    _load_env()
    client = OpenRouterClient()
    if not client.configured:
        print("OPENROUTER_API_KEY is not set. Add it to local/.env", file=sys.stderr)
        return 2

    if args.list_models:
        for slug in list_google_models(client):
            print(slug)
        return 0

    models = tuple(args.models) if args.models else DEFAULT_GOOGLE_MODELS
    rows: list[dict[str, Any]] = []

    print(f"OpenRouter base: {client.base_url}")
    print(f"Probing {len(models)} model(s)" + (" + vision" if args.vision else "") + "\n")

    for model in models:
        text_row = probe_text(client, model, timeout_s=args.timeout)
        rows.append(text_row)
        if not args.json:
            _print_row(text_row)
            print()
        if args.vision:
            vis_row = probe_vision(client, model, timeout_s=args.timeout)
            rows.append(vis_row)
            if not args.json:
                _print_row(vis_row)
                print()

    ok = sum(1 for r in rows if r["status"] == "ok")
    fail = len(rows) - ok
    summary = {"ok": ok, "fail": fail, "results": rows}

    if args.json:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    else:
        print(f"Summary: {ok} ok, {fail} failed (of {len(rows)} checks)")

    return 1 if fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
