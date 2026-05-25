"""Grok image generation via WebSocket (wss://grok.com/ws/imagine/listen).

Protocol:
  1. Connect WS with Cookie: sso={token}; sso-rw={token}
  2. Send reset message
  3. Send request message (prompt, aspect_ratio, n, nsfw, pro)
  4. Receive frames: TEXT json (start_stage/completed/image blobs)
  5. Collect final image blobs (base64) from "image" frames
  6. On "completed" status, the slot's last_blob is the final image

Uses aiohttp + aiohttp_socks for WebSocket (curl_cffi WS recv is broken with grok.com).
Returns results compatible with OpenAI /v1/images/generations response format.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import ssl
import time
import uuid
from dataclasses import dataclass
from typing import Any

import aiohttp
import certifi
from aiohttp_socks import ProxyConnector
from fastapi import HTTPException

from services.account_service import account_service
from services.models import GROK_PROVIDER
from utils.log import logger

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

WS_IMAGINE_URL = "wss://grok.com/ws/imagine/listen"
GROK_PROXY = os.environ.get("GROK_PROXY", "socks5://127.0.0.1:40000")
GROK_IMAGE_MODELS = {"grok-image", "grok-image-2", "grok-imagine-image-lite"}
_URL_PATTERN = re.compile(r"/images/([a-f0-9\-]+)\.(png|jpg|jpeg)", re.IGNORECASE)

# Map OpenAI size strings to aspect ratios
_SIZE_TO_ASPECT = {
    "1024x1024": "1:1",
    "1792x1024": "16:9",
    "1024x1792": "9:16",
    "512x512":   "1:1",
    "256x256":   "1:1",
    "auto":      "2:3",
}


# ---------------------------------------------------------------------------
# Protocol message builders (adapted from grok2api xai_image.py)
# ---------------------------------------------------------------------------

def _build_reset_message() -> dict[str, Any]:
    return {
        "type": "conversation.item.create",
        "timestamp": int(time.time() * 1000),
        "item": {"type": "message", "content": [{"type": "reset"}]},
    }


def _build_request_message(
    request_id: str,
    prompt: str,
    aspect_ratio: str = "2:3",
    enable_nsfw: bool = True,
    enable_pro: bool = False,
) -> dict[str, Any]:
    return {
        "type": "conversation.item.create",
        "timestamp": int(time.time() * 1000),
        "item": {
            "type": "message",
            "content": [{
                "requestId": request_id,
                "text": prompt,
                "type": "input_text",
                "properties": {
                    "section_count": 0,
                    "is_kids_mode": False,
                    "enable_nsfw": enable_nsfw,
                    "skip_upsampler": False,
                    "enable_side_by_side": True,
                    "is_initial": False,
                    "aspect_ratio": aspect_ratio,
                    "enable_pro": enable_pro,
                },
            }],
        },
    }


# ---------------------------------------------------------------------------
# Frame parsers
# ---------------------------------------------------------------------------

def _parse_image_url(url: str) -> tuple[str, str]:
    match = _URL_PATTERN.search(url or "")
    if match:
        return match.group(1), match.group(2).lower()
    return uuid.uuid4().hex, "jpg"


def _parse_json_frame(msg: dict[str, Any]) -> dict[str, Any] | None:
    status = msg.get("current_status")
    if status not in ("start_stage", "completed"):
        return None
    image_id = str(msg.get("image_id") or msg.get("job_id") or "")
    if not image_id:
        return None
    return {
        "status": status,
        "image_id": image_id,
        "order": int(msg.get("order") or 0),
        "width": int(msg.get("width") or 0),
        "height": int(msg.get("height") or 0),
        "moderated": bool(msg.get("moderated")),
        "r_rated": bool(msg.get("r_rated")),
    }


# ---------------------------------------------------------------------------
# Slot tracking
# ---------------------------------------------------------------------------

@dataclass
class _Slot:
    image_id: str
    order: int = 0
    width: int = 0
    height: int = 0
    last_blob: str = ""
    last_url: str = ""
    progress: int = 0
    done: bool = False


# ---------------------------------------------------------------------------
# WebSocket headers
# ---------------------------------------------------------------------------

def _ws_headers(token: str) -> dict[str, str]:
    return {
        "Cookie": f"sso={token}; sso-rw={token}",
        "Origin": "https://grok.com",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/137.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }


# ---------------------------------------------------------------------------
# Async WebSocket image generation (aiohttp + aiohttp_socks)
# ---------------------------------------------------------------------------

async def _generate_images_async(
    token: str,
    prompt: str,
    n: int,
    aspect_ratio: str,
    timeout_s: float = 120.0,
) -> list[dict[str, Any]]:
    """Core async WS logic. Returns list of {b64_json, revised_prompt}."""

    request_id = str(uuid.uuid4())
    headers = _ws_headers(token)
    slots: dict[str, _Slot] = {}
    collected_images: list[dict[str, Any]] = []

    # SSL context
    ssl_ctx = ssl.create_default_context(cafile=certifi.where())

    # SOCKS5 proxy connector with remote DNS resolution
    connector = ProxyConnector.from_url(GROK_PROXY, rdns=True, ssl=ssl_ctx)

    try:
        session = aiohttp.ClientSession(connector=connector)
    except Exception as exc:
        logger.error(f"grok_image: session create failed: {exc}")
        raise HTTPException(status_code=502, detail={"error": f"Session create failed: {exc}"})

    try:
        ws = await session.ws_connect(
            WS_IMAGINE_URL,
            headers=headers,
            ssl=ssl_ctx,
            timeout=aiohttp.ClientWSTimeout(ws_close=10.0),
        )
    except Exception as exc:
        await session.close()
        logger.error(f"grok_image: WebSocket connect failed: {exc}")
        raise HTTPException(status_code=502, detail={"error": f"WebSocket connect failed: {exc}"})

    try:
        # Send reset + request
        await ws.send_str(json.dumps(_build_reset_message()))
        await ws.send_str(json.dumps(_build_request_message(
            request_id=request_id,
            prompt=prompt,
            aspect_ratio=aspect_ratio,
            enable_nsfw=True,
            enable_pro=False,
        )))

        start_time = time.monotonic()

        async for msg in ws:
            elapsed = time.monotonic() - start_time
            if elapsed >= timeout_s:
                logger.warning(f"grok_image: timed out after {elapsed:.1f}s")
                break

            if msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                except (json.JSONDecodeError, TypeError):
                    continue

                msg_type = data.get("type")

                if msg_type == "json":
                    parsed = _parse_json_frame(data)
                    if parsed is None:
                        continue

                    if parsed["status"] == "start_stage":
                        iid = parsed["image_id"]
                        slots[iid] = _Slot(
                            image_id=iid,
                            order=parsed["order"],
                            width=parsed["width"],
                            height=parsed["height"],
                        )
                        logger.debug(f"grok_image: slot started id={iid[:8]} order={parsed['order']}")

                    elif parsed["status"] == "completed":
                        iid = parsed["image_id"]
                        slot = slots.get(iid)
                        if slot is None or slot.done:
                            continue
                        slot.done = True

                        if parsed["moderated"]:
                            logger.warning(f"grok_image: slot moderated id={iid[:8]}")
                        elif slot.last_blob:
                            logger.info(f"grok_image: slot completed id={iid[:8]} order={slot.order}")
                            collected_images.append({
                                "b64_json": slot.last_blob,
                                "revised_prompt": prompt,
                            })

                        if slots and all(s.done for s in slots.values()):
                            break

                elif msg_type == "image":
                    url = data.get("url", "")
                    blob = data.get("blob", "")
                    iid, _ext = _parse_image_url(url)
                    slot = slots.get(iid)
                    if slot and not slot.done and blob:
                        slot.last_blob = blob
                        slot.last_url = url

                elif msg_type == "error":
                    err_code = data.get("err_code") or "upstream_error"
                    err_msg = data.get("err_msg") or str(data)
                    logger.error(f"grok_image: server error code={err_code} msg={err_msg}")
                    raise HTTPException(
                        status_code=502,
                        detail={"error": f"Grok image error: {err_msg}"},
                    )

            elif msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE,
                              aiohttp.WSMsgType.CLOSED):
                logger.warning(f"grok_image: WS closed/error: {msg.type}")
                break

            if len(collected_images) >= n:
                break

    finally:
        if not ws.closed:
            await ws.close()
        await session.close()

    # Fallback: check if any slot has a blob even if not marked completed
    if not collected_images:
        for slot in slots.values():
            if slot.last_blob and len(collected_images) < n:
                collected_images.append({
                    "b64_json": slot.last_blob,
                    "revised_prompt": prompt,
                })

    return collected_images


# ---------------------------------------------------------------------------
# Public synchronous API (called from FastAPI route handler)
# Proxies to grok2api service which has a large token pool (6000+)
# ---------------------------------------------------------------------------

GROK2API_BASE = "http://127.0.0.1:8011"
GROK2API_KEY = "grok2api"
GROK2API_IMAGE_MODEL = "grok-imagine-image-lite"

import re as _re
import urllib.request as _urllib_request


def _extract_image_urls(content: str) -> list[str]:
    """Extract image URLs from markdown content like ![image](url)."""
    return _re.findall(r'!\[.*?\]\((https?://[^)]+)\)', content)


def _download_image_as_b64(url: str) -> str:
    """Download image from URL and return base64-encoded string."""
    req = _urllib_request.Request(url, headers={"User-Agent": "webchat2api/1.0"})
    with _urllib_request.urlopen(req, timeout=30) as resp:
        return base64.b64encode(resp.read()).decode()


def generate_images(
    prompt: str,
    *,
    n: int = 1,
    size: str = "1024x1024",
    response_format: str = "b64_json",
    model: str = "grok-image",
    base_url: str = "",
) -> dict[str, Any]:
    """Generate images by proxying to grok2api service (large token pool).

    Returns an OpenAI-compatible response dict with 'created' and 'data' keys.
    """
    import urllib.request
    import urllib.error

    logger.info(f"grok_image: proxying to grok2api prompt={prompt[:60]!r} n={n} model={GROK2API_IMAGE_MODEL}")

    # Build chat completions request to grok2api
    payload = json.dumps({
        "model": GROK2API_IMAGE_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
    }).encode()

    headers = {
        "Authorization": f"Bearer {GROK2API_KEY}",
        "Content-Type": "application/json",
    }

    req = urllib.request.Request(
        f"{GROK2API_BASE}/v1/chat/completions",
        data=payload,
        headers=headers,
    )

    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            result = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode()[:200] if hasattr(exc, 'read') else str(exc)
        logger.error(f"grok_image: grok2api returned {exc.code}: {body}")
        raise HTTPException(status_code=exc.code, detail={"error": f"grok2api error: {body}"})
    except Exception as exc:
        logger.error(f"grok_image: grok2api request failed: {exc}")
        raise HTTPException(status_code=502, detail={"error": f"grok2api unreachable: {exc}"})

    # Parse response: extract image URLs from markdown content
    content = result.get("choices", [{}])[0].get("message", {}).get("content", "")
    image_urls = _extract_image_urls(content)

    if not image_urls:
        logger.warning(f"grok_image: no image URLs in response: {content[:200]}")
        raise HTTPException(status_code=502, detail={"error": "grok2api returned no image"})

    # Build OpenAI Images API compatible response
    data = []
    for url in image_urls[:n]:
        entry: dict[str, Any] = {"revised_prompt": prompt}
        if response_format == "b64_json":
            try:
                entry["b64_json"] = _download_image_as_b64(url)
            except Exception as exc:
                logger.warning(f"grok_image: failed to download {url}: {exc}")
                # Fallback: return URL instead
                entry["url"] = url
                if "b64_json" in entry:
                    del entry["b64_json"]
        else:
            entry["url"] = url
        data.append(entry)

    logger.info(f"grok_image: success, {len(data)} image(s) generated")
    return {"created": int(time.time()), "data": data}
