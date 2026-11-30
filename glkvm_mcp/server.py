# FastMCP server exposing the GLKVM (PiKVM kvmd fork) interactive session.
#
# Tools cover: screenshot + OCR element tree (blocks/lines/words with pixel
# bboxes), absolute mouse (calibrated from active screen bounds), full keyboard
# (KeyboardEvent.code names, e.g. MetaLeft opens the Start menu), unicode
# typing, human-interference detection, and a raw kvmd API passthrough.

from __future__ import annotations

import asyncio
import copy
import hashlib
import io
import json
import os
import stat
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import anyio
from fastmcp import FastMCP
from fastmcp.tools.base import ToolResult
from fastmcp.utilities.types import Image
from mcp.types import TextContent
from PIL import Image as PILImage
from pydantic import StrictBool, StrictInt

from .kvmd import (
    GlkvmClient,
    GlkvmError,
    InputOutcomeUnknown,
    safe_error_details,
)
from .vision import (
    Engine,
    anchor_point,
    build_tree,
    diff_lines,
    extract_lines,
    extract_text_rows,
    find_text,
)

mcp = FastMCP(
    "glkvm",
    instructions=(
        "Drive and observe the GLKVM target. Captured display resolution can vary. "
        "Input coordinates and OCR boxes use full-screen target pixels; regional crops "
        "include their full-screen origin. screenshot() returns image dimensions, scale, "
        "and crop origin so image pixels can be mapped back to target coordinates. "
        "Prefer observe_screen() for bounded text-only checks, or screen_elements() "
        "with mode='lines'/'text'/'diff' and include_image=False for compact OCR. "
        "Use region=[x,y,width,height] to inspect a bounded area while keeping full-screen "
        "coordinates. Use screenshot() for visual context. For supported input tools, "
        "inspect_after='lines'/'text'/'diff' or return_screenshot=True provides a fresh "
        "post-action observation on click_at, click_text, scroll, key, key_combo, "
        "and type_text. Inspect the target before click_at/click_text/key/key_combo/"
        "type_text actions. "
        "Keyboard keys are KeyboardEvent.code names (MetaLeft/KeyA/Enter/F1/Escape/...). "
        "File transfer needs no target agent: msd_push_files wraps files in a FAT image and "
        "attaches it as a USB drive on the target; msd_pull_files streams that image back "
        "(target writes files onto the mounted drive). "
        "human_activity() warns when a human is interfering with the target machine."
    ),
)

client = GlkvmClient()
ocr = Engine()
_tree_cache: dict[tuple[Any, ...], dict[str, Any]] = {}
_last_lines_snapshot: dict[
    tuple[tuple[int, int, int, int], bool, float], list[dict[str, Any]]
] = {}
_MAX_INSPECTION_LINES = 100
_MAX_INSPECTION_CHARS = 32_768
_DRAG_RELEASE_TIMEOUT_S = 5.0


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _tree_for(
    img: PILImage.Image,
    sha: str,
    *,
    letters: bool,
    min_score: float,
    force_refresh: bool = False,
    pixel_sha256: str | None = None,
    region: list[int] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Return OCR for this frame and the exact options used to build its tree."""
    pixel_identity = pixel_sha256 or _pixel_sha256(img)
    normalized_region = _norm_region(region, img.width, img.height)
    region_key = normalized_region or (0, 0, img.width, img.height)
    cache_key = (sha, pixel_identity, letters, float(min_score), region_key)
    if not force_refresh and cache_key in _tree_cache:
        return _tree_cache[cache_key], True
    crop = (
        img.crop(
            (
                normalized_region[0],
                normalized_region[1],
                normalized_region[0] + normalized_region[2],
                normalized_region[1] + normalized_region[3],
            )
        )
        if normalized_region
        else img
    )
    res, ocr_ms = ocr.run(crop, 1.0)
    tree = build_tree(
        res,
        img.width,
        img.height,
        sha,
        time.time(),
        ocr_ms,
        letters=letters,
        min_score=min_score,
        offset_x=normalized_region[0] if normalized_region else 0,
        offset_y=normalized_region[1] if normalized_region else 0,
        region=list(normalized_region) if normalized_region else None,
    )
    _tree_cache[cache_key] = tree
    while len(_tree_cache) > 16:
        _tree_cache.pop(next(iter(_tree_cache)))
    return tree, False


def _pixel_sha256(img: PILImage.Image) -> str:
    """Hash decoded pixels so the observation identity is not a short JPEG digest."""
    digest = hashlib.sha256()
    digest.update(img.width.to_bytes(8, "big"))
    digest.update(img.height.to_bytes(8, "big"))
    digest.update(img.convert("RGB").tobytes())
    return digest.hexdigest()


def _artifact_directory() -> Path:
    configured = os.environ.get("GLKVM_ARTIFACT_DIR")
    path = (
        Path(configured).expanduser()
        if configured
        else Path.home() / ".local/share/glkvm-mcp/artifacts"
    )
    # Make returned paths portable across agent working directories without
    # resolving away a final symlink before the ownership/type check below.
    path = path.absolute()
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or info.st_uid != os.getuid()
    ):
        raise OSError(
            "artifact directory is not a private directory owned by this server user"
        )
    permissions = stat.S_IMODE(info.st_mode)
    if permissions & 0o077 or not permissions & 0o200:
        raise OSError("artifact directory must be owner-only and writable")
    return path


def _save_frame(
    img: PILImage.Image,
    observation_id: str,
    captured_at: str,
    frame_sha256: str,
    artifact_dir: Path,
) -> dict[str, Any]:
    """Save a fresh frame with exclusive creation and private, read-only permissions."""
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    data = buf.getvalue()
    digest = hashlib.sha256(data).hexdigest()
    path = artifact_dir / f"{observation_id}.png"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(path, 0o400)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            path.unlink()
        except OSError:
            pass
        raise
    return {
        "path": str(path),
        "bytes": len(data),
        "sha256": digest,
        "format": "png",
        "provenance": {
            "observation_id": observation_id,
            "capture_received_at_utc": captured_at,
            "frame_sha256": frame_sha256,
            "source": "fresh screen capture received by this local MCP server",
        },
    }


def _text_result(payload: dict[str, Any], *, is_error: bool = False) -> ToolResult:
    """Return one client-visible JSON text block without a duplicate structured echo."""
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return ToolResult(content=[TextContent(text=text)], is_error=is_error)


def _structured_error(payload: dict[str, Any]) -> ToolResult:
    """Return a structured MCP error while keeping its text block readable."""
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return ToolResult(
        content=[TextContent(text=text)], structured_content=payload, is_error=True
    )


def _repeated_input_failure(
    kind: str,
    completed: int,
    requested: int,
    exc: Exception,
) -> dict[str, Any]:
    """Describe a failed repeated input without implying it had no effect."""
    plural = {"tap": "taps", "click": "clicks"}[kind]
    return {
        "ok": False,
        "status": "partial" if completed else "uncertain",
        "error": (
            f"{kind} {completed + 1} may have reached the target; "
            f"{completed} of {requested} completed. Inspect before retrying."
        ),
        f"completed_{plural}": completed,
        f"requested_{plural}": requested,
        f"current_{kind}_uncertain": True,
        "failure": safe_error_details(exc),
    }


def _observation_payload(
    base: dict[str, Any],
    lines: list[dict[str, Any]],
    *,
    max_lines: int,
    max_chars: int,
    total_text_chars: int,
    total_line_count: int | None = None,
    preserve_tail: bool = False,
) -> dict[str, Any]:
    """Apply line and serialized-JSON character limits with explicit truncation."""
    included = [dict(line) for line in lines[:max_lines]]
    payload = {**base, "lines": included}

    def update_truncation() -> None:
        included_chars = sum(len(line["text"]) for line in included)
        total_lines = len(lines) if total_line_count is None else total_line_count
        payload["truncated"] = (
            total_lines > len(included) or included_chars < total_text_chars
        )
        payload["truncation"] = {
            "lines_omitted": max(0, total_lines - len(included)),
            "text_characters_omitted": max(0, total_text_chars - included_chars),
        }

    def encoded_length() -> int:
        return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))

    update_truncation()
    while encoded_length() > max_chars:
        candidates = included if preserve_tail else reversed(included)
        last_text = next((line for line in candidates if line["text"]), None)
        if last_text is not None:
            original = last_text["text"]
            low, high, best = 0, len(original) - 1, None
            while low <= high:
                middle = (low + high) // 2
                last_text["text"] = original[:middle]
                last_text["text_truncated"] = True
                update_truncation()
                if encoded_length() <= max_chars:
                    best = middle
                    low = middle + 1
                else:
                    high = middle - 1
            last_text["text"] = original[:best] if best is not None else ""
            last_text["text_truncated"] = True
        elif included:
            included.pop(0 if preserve_tail else -1)
        else:
            # The public minimum is chosen to fit the fixed provenance fields.
            raise ValueError("max_chars is too small for observation metadata")
        update_truncation()
    included[:] = [
        line
        for line in included
        if line["text"] or not line.get("text_truncated", False)
    ]
    update_truncation()
    return payload


async def _snap() -> tuple[PILImage.Image, dict[str, Any]]:
    img, sha = await client.snapshot()
    pixel_identity = _pixel_sha256(img)
    active_left, active_width = getattr(client, "active_bounds", (0, img.width))
    info = {
        "frame_sha": sha,
        "width": img.width,
        "height": img.height,
        "resolution": {"width": img.width, "height": img.height},
        "active_left_px": active_left,
        "active_width_px": active_width,
        "active_bounds": {"left_px": active_left, "width_px": active_width},
        "ms_since_frame_capture": None,
        "cached_element_tree": any(
            key[:2] == (sha, pixel_identity) for key in _tree_cache
        ),
    }
    return img, info


def _scale_img(
    img: PILImage.Image, max_w: int, quality: int
) -> tuple[bytes, float, int, int]:
    if max_w > 0 and img.width > max_w:
        r = max_w / img.width
        img = img.resize((max_w, max(1, round(img.height * r))))
        scale = r
    else:
        scale = 1.0
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality)
    return buf.getvalue(), scale, img.width, img.height


def _norm_region(
    region: list[int] | None, width: int, height: int
) -> tuple[int, int, int, int] | None:
    if region is None:
        return None
    if not isinstance(region, list) or len(region) != 4:
        raise GlkvmError("region must be [x, y, width, height]", category="validation")
    if any(type(value) is not int for value in region):
        raise GlkvmError("region values must be integers", category="validation")
    x, y, w, h = region
    if x < 0 or y < 0 or w < 4 or h < 4 or x + w > width or y + h > height:
        raise GlkvmError(
            "region must fit within the current screen", category="validation"
        )
    return (x, y, w, h)


def _compact_size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _bound_inspection(payload: dict[str, Any]) -> dict[str, Any]:
    """Cap OCR lines and serialized size without mutating cached OCR trees."""
    payload = copy.deepcopy(payload)
    line_keys = {"lines", "matches", "added_lines", "removed_lines"}
    omitted = 0
    blocks_omitted = 0
    remaining = _MAX_INSPECTION_LINES

    def cap_lines(value: Any) -> None:
        nonlocal omitted, remaining
        if isinstance(value, dict):
            for key, child in value.items():
                if key in line_keys and isinstance(child, list):
                    omitted += max(0, len(child) - remaining)
                    value[key] = child[:remaining]
                    remaining = max(0, remaining - len(child))
                    cap_lines(value[key])
                else:
                    cap_lines(child)
        elif isinstance(value, list):
            for child in value:
                cap_lines(child)

    def refresh_counts(value: Any) -> None:
        if isinstance(value, dict):
            blocks = value.get("blocks")
            if isinstance(blocks, list):
                value["counts"] = {
                    "blocks": len(blocks),
                    "lines": sum(len(block.get("lines", [])) for block in blocks),
                }
            for child in value.values():
                refresh_counts(child)
        elif isinstance(value, list):
            for child in value:
                refresh_counts(child)

    def prune_empty_blocks(value: Any) -> None:
        nonlocal blocks_omitted
        if isinstance(value, dict):
            blocks = value.get("blocks")
            if isinstance(blocks, list):
                kept = [
                    block
                    for block in blocks
                    if isinstance(block, dict)
                    and isinstance(block.get("lines"), list)
                    and block["lines"]
                ]
                blocks_omitted += len(blocks) - len(kept)
                value["blocks"] = kept
                for block in kept:
                    prune_empty_blocks(block)
            else:
                for child in value.values():
                    prune_empty_blocks(child)
        elif isinstance(value, list):
            for child in value:
                prune_empty_blocks(child)

    cap_lines(payload)
    prune_empty_blocks(payload)
    refresh_counts(payload)
    truncated = omitted > 0 or blocks_omitted > 0

    def text_refs(value: Any, key: str | None = None) -> list[tuple[Any, Any, str]]:
        refs: list[tuple[Any, Any, str]] = []
        if isinstance(value, dict):
            if isinstance(value.get("text"), str):
                refs.append((value, "text", value["text"]))
            for child_key, child in value.items():
                if child_key != "text":
                    refs.extend(text_refs(child, child_key))
        elif isinstance(value, list):
            for index, child in enumerate(value):
                if isinstance(child, str) and key in line_keys:
                    refs.append((value, index, child))
                else:
                    refs.extend(text_refs(child, key))
        return refs

    def drop_words(value: Any) -> None:
        if isinstance(value, dict):
            value.pop("words", None)
            for child in value.values():
                drop_words(child)
        elif isinstance(value, list):
            for child in value:
                drop_words(child)

    def remove_last_line(value: Any) -> bool:
        if isinstance(value, dict):
            for key in reversed(list(value)):
                child = value[key]
                if key in line_keys and isinstance(child, list) and child:
                    child.pop()
                    return True
            for child in reversed(list(value.values())):
                if remove_last_line(child):
                    return True
        elif isinstance(value, list):
            for child in reversed(value):
                if remove_last_line(child):
                    return True
        return False

    def update_truncation() -> None:
        if not truncated:
            return
        details = {
            "lines_omitted": omitted,
            "characters_limit": _MAX_INSPECTION_CHARS,
        }
        if blocks_omitted:
            details["blocks_omitted"] = blocks_omitted
        payload["truncated"] = True
        payload["truncation"] = details

    while True:
        update_truncation()
        if _compact_size(payload) <= _MAX_INSPECTION_CHARS:
            break
        truncated = True
        update_truncation()
        drop_words(payload)
        refs = text_refs(payload)
        largest = max(refs, key=lambda ref: len(ref[2]), default=None)
        if largest and largest[2]:
            container, key, text = largest
            container[key] = text[: max(0, len(text) - max(1, len(text) // 4))]
        elif remove_last_line(payload):
            omitted += 1
            refresh_counts(payload)
        else:
            old_blocks_omitted = blocks_omitted
            prune_empty_blocks(payload)
            if blocks_omitted == old_blocks_omitted:
                break
            refresh_counts(payload)

    update_truncation()
    if _compact_size(payload) > _MAX_INSPECTION_CHARS:
        # Retain the action result and frame identity if an unexpected payload
        # cannot be reduced through the OCR fields above.
        keys = (
            "ok",
            "frame",
            "mode",
            "clicked",
            "key",
            "action",
            "keys",
            "notches",
            "direction",
            "px",
            "button",
            "clicks",
            "characters_typed",
            "observation_error",
        )
        payload = {key: payload[key] for key in keys if key in payload}
        payload["truncated"] = True
        payload["error"] = "inspection output exceeded the configured size limit"
        payload["truncation"] = {"characters_limit": _MAX_INSPECTION_CHARS}
        if _compact_size(payload) > _MAX_INSPECTION_CHARS:
            payload = {
                "ok": payload.get("ok", False),
                "truncated": True,
                "error": "inspection output exceeded the configured size limit",
            }
    return payload


def _json_tool_result(
    payload: dict[str, Any], image: Image | None = None
) -> ToolResult:
    """Return compact JSON text whose visible text block obeys the output cap."""
    bounded = _bound_inspection(payload)
    serialized = json.dumps(bounded, ensure_ascii=False, separators=(",", ":"))
    content: list[Any] = []
    if image is not None:
        content.append(image)
    content.append(TextContent(text=serialized))
    return ToolResult(content=content, structured_content=bounded)


async def _prepare_action(
    inspect_after: str,
    region: list[int] | None,
    *,
    require_geometry: bool = False,
    frame: PILImage.Image | None = None,
) -> PILImage.Image | None:
    """Validate any ROI before input and save a diff baseline when requested."""
    need_frame = require_geometry or region is not None or inspect_after == "diff"
    if need_frame and frame is None:
        frame, info = await _snap()
    elif frame is not None:
        info = {"frame_sha": _pixel_sha256(frame)}
    else:
        info = {}
    normalized_region = (
        _norm_region(region, frame.width, frame.height) if frame is not None else None
    )
    if inspect_after == "diff" and frame is not None:
        tree, _ = _tree_for(
            frame,
            info["frame_sha"],
            letters=False,
            min_score=0.45,
            region=list(normalized_region) if normalized_region else None,
        )
        region_key = normalized_region or (0, 0, frame.width, frame.height)
        _remember_lines(region_key, extract_lines(tree), False, 0.45)
    return frame


def _remember_lines(
    region: tuple[int, int, int, int],
    lines: list[dict[str, Any]],
    letters: bool,
    min_score: float,
) -> None:
    key = (region, letters, round(float(min_score), 3))
    _last_lines_snapshot[key] = lines
    while len(_last_lines_snapshot) > 32:
        _last_lines_snapshot.pop(next(iter(_last_lines_snapshot)))


async def _with_post_action(
    payload: dict[str, Any],
    *,
    inspect_after: str = "none",
    return_screenshot: bool = False,
    settle_ms: int = 250,
    region: list[int] | None = None,
    max_width: int = 1920,
) -> Any:
    """Return bounded OCR and/or a screenshot after an input action."""
    if inspect_after == "none" and not return_screenshot:
        return payload
    try:
        await asyncio.sleep(max(0, min(5000, int(settle_ms))) / 1000)
        img, info = await _snap()
        normalized_region = _norm_region(region, img.width, img.height)
        tree: dict[str, Any] | None = None
        if inspect_after != "none":
            tree, _ = _tree_for(
                img,
                info["frame_sha"],
                letters=False,
                min_score=0.45,
                force_refresh=True,
                region=list(normalized_region) if normalized_region else None,
            )
            region_key = normalized_region or (0, 0, img.width, img.height)
            key = (region_key, False, 0.45)
            current = extract_lines(tree)
            previous = _last_lines_snapshot.get(key)
            _remember_lines(region_key, current, False, 0.45)
            if inspect_after == "lines":
                payload["inspection"] = {
                    "frame": tree["frame"],
                    "lines": current,
                }
            elif inspect_after == "text":
                payload["inspection"] = {
                    "frame": tree["frame"],
                    "lines": extract_text_rows(tree),
                }
            elif inspect_after == "diff":
                payload["inspection"] = {
                    "frame": tree["frame"],
                    **diff_lines(previous, current),
                }
            elif inspect_after == "tree":
                payload["inspection"] = tree
        if not return_screenshot:
            return _json_tool_result(payload)
        view = (
            img.crop(
                (
                    normalized_region[0],
                    normalized_region[1],
                    normalized_region[0] + normalized_region[2],
                    normalized_region[1] + normalized_region[3],
                )
            )
            if normalized_region
            else img
        )
        data, scale, image_width, image_height = _scale_img(view, max_width, 80)
        payload["screenshot"] = {
            **info,
            "image_width": image_width,
            "image_height": image_height,
            "scale": round(scale, 6),
            "image_origin_px": [
                normalized_region[0] if normalized_region else 0,
                normalized_region[1] if normalized_region else 0,
            ],
            "region": list(normalized_region) if normalized_region else None,
        }
        return _json_tool_result(payload, Image(data=data, format="jpeg"))
    except Exception as exc:
        # The input action already completed. Return that fact explicitly so
        # clients do not repeat the action just because observation failed.
        payload["observation_error"] = {
            "status": "action_completed_observation_failed",
            "error": "input completed, but the follow-up observation failed; inspect before retrying",
            "failure": safe_error_details(exc),
        }
        return _json_tool_result(payload)


# ---------------------------------------------------------------- screenshot


@mcp.tool()
async def screenshot(
    max_width: int = 1920,
    quality: int = 80,
    region: list[StrictInt] | None = None,
) -> ToolResult:
    """Return a fresh JPEG and compact metadata for full-screen coordinate mapping.

    max_width defaults to 1920. A regional crop uses full-screen pixels and
    returns its origin, actual encoded dimensions, and scale.
    """
    img, info = await _snap()
    normalized_region = _norm_region(region, img.width, img.height)
    view = (
        img.crop(
            (
                normalized_region[0],
                normalized_region[1],
                normalized_region[0] + normalized_region[2],
                normalized_region[1] + normalized_region[3],
            )
        )
        if normalized_region
        else img
    )
    data, scale, image_width, image_height = _scale_img(view, max_width, quality)
    metadata = {
        **info,
        "image_width": image_width,
        "image_height": image_height,
        "scale": round(scale, 6),
        "image_origin_px": [
            normalized_region[0] if normalized_region else 0,
            normalized_region[1] if normalized_region else 0,
        ],
        "region": list(normalized_region) if normalized_region else None,
    }
    serialized = json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))
    return ToolResult(
        content=[Image(data=data, format="jpeg"), TextContent(text=serialized)],
        structured_content=metadata,
    )


@mcp.tool()
async def observe_screen(
    max_lines: int = 40,
    max_chars: int = 12000,
    save_frame: bool = False,
    line_selection: Literal["top", "bottom"] = "top",
) -> ToolResult:
    """Capture a fresh screen and return compact OCR text without image content.

    Bboxes are native target-screen pixels. Confidence is a model estimate, not
    proof that text is correct; low-confidence lines need visual verification.
    line_selection chooses the first or last lines in screen reading order;
    returned lines remain top-to-bottom. max_chars limits the serialized
    observation JSON. The timestamp is when this server received the capture;
    device capture time and physical target identity are unavailable. save_frame writes a private, unique PNG to this server's
    local artifact directory and returns its path, size, hash, and provenance.
    """
    if not 1 <= max_lines <= 100:
        return _text_result(
            {
                "ok": False,
                "error": "max_lines must be between 1 and 100",
            },
            is_error=True,
        )
    if not 1024 <= max_chars <= 32768:
        return _text_result(
            {
                "ok": False,
                "error": "max_chars must be between 1024 and 32768",
            },
            is_error=True,
        )
    if line_selection not in ("top", "bottom"):
        return _text_result(
            {
                "ok": False,
                "error": "line_selection must be 'top' or 'bottom'",
            },
            is_error=True,
        )

    try:
        # Always acquire a new frame, even when OCR for identical pixels is cached.
        img, source_sha = await client.snapshot()
    except Exception as exc:
        return _text_result(
            {
                "ok": False,
                "error": "fresh KVM capture failed; no previous capture was returned",
                "failure": {"stage": "capture", **safe_error_details(exc)},
            },
            is_error=True,
        )

    captured_at = _utc_now()
    observation_id = str(uuid.uuid4())
    frame_sha256 = _pixel_sha256(img)
    try:
        tree, cached = _tree_for(
            img, source_sha, letters=False, min_score=0.0, pixel_sha256=frame_sha256
        )
    except Exception as exc:
        return _text_result(
            {
                "ok": False,
                "error": "OCR failed for the fresh capture; no cached observation was returned",
                "failure": {"stage": "ocr", **safe_error_details(exc)},
            },
            is_error=True,
        )

    ocr_ts = float(tree["frame"].get("ocr_ts", time.time()))
    lines: list[dict[str, Any]] = []
    for block in tree.get("blocks", []):
        for line in block.get("lines", []):
            score = float(line.get("score", 0.0))
            lines.append(
                {
                    "text": str(line.get("text", "")),
                    "bbox_xywh_px": line.get("bbox", [0, 0, 0, 0]),
                    "confidence": round(score, 3),
                    "confidence_quality": "low" if score < 0.60 else "estimated",
                }
            )

    all_lines = lines
    selected_lines = (
        all_lines[-max_lines:] if line_selection == "bottom" else all_lines[:max_lines]
    )
    artifact_dir = None
    saved_frame = None
    if save_frame:
        try:
            artifact_dir = _artifact_directory()
            saved_frame = {
                "path": str(artifact_dir / f"{observation_id}.png"),
                "bytes": 18446744073709551615,
                "sha256": "0" * 64,
                "format": "png",
                "provenance": {
                    "observation_id": observation_id,
                    "capture_received_at_utc": captured_at,
                    "frame_sha256": frame_sha256,
                    "source": "fresh screen capture received by this local MCP server",
                },
            }
        except Exception as exc:
            return _text_result(
                {
                    "ok": False,
                    "error": "fresh capture could not be saved; no previous artifact was returned",
                    "failure": {
                        "stage": "artifact_directory",
                        **safe_error_details(exc),
                    },
                },
                is_error=True,
            )

    base = {
        "ok": True,
        "observation_id": observation_id,
        "capture_received_at_utc": captured_at,
        "capture_time_source": "local MCP server receipt time",
        "device_capture_timestamp_utc": None,
        "device_capture_timestamp_available": False,
        "target_identity": {"value": None, "status": "unknown"},
        "frame_sha256": frame_sha256,
        "frame_hash_basis": "SHA-256 of decoded RGB pixels and dimensions",
        "snapshot_response_sha256_prefix12": source_sha,
        "resolution_px": {"width": img.width, "height": img.height},
        "ocr": {
            "timestamp_utc": datetime.fromtimestamp(ocr_ts, UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "cached": cached,
            "cache_age_ms": max(0, round((time.time() - ocr_ts) * 1000))
            if cached
            else 0,
        },
        "interpretation": "OCR is approximate; low-confidence lines may be wrong.",
        "saved_frame": saved_frame,
        "limits": {
            "max_lines": max_lines,
            "max_chars": max_chars,
            "line_selection": line_selection,
        },
    }
    total_text_chars = sum(len(line["text"]) for line in lines)
    try:
        payload = _observation_payload(
            base,
            selected_lines,
            max_lines=max_lines,
            max_chars=max_chars,
            total_text_chars=total_text_chars,
            total_line_count=len(all_lines),
            preserve_tail=line_selection == "bottom",
        )
    except Exception:
        return _text_result(
            {
                "ok": False,
                "error": "observation could not fit the requested output limit",
            },
            is_error=True,
        )
    if save_frame:
        saved_path = None
        try:
            assert artifact_dir is not None
            saved_frame = _save_frame(
                img, observation_id, captured_at, frame_sha256, artifact_dir
            )
            saved_path = Path(saved_frame["path"])
            base["saved_frame"] = saved_frame
            payload = _observation_payload(
                base,
                selected_lines,
                max_lines=max_lines,
                max_chars=max_chars,
                total_text_chars=total_text_chars,
                total_line_count=len(all_lines),
                preserve_tail=line_selection == "bottom",
            )
        except Exception:
            if saved_path is not None:
                try:
                    saved_path.unlink()
                except OSError:
                    pass
            return _text_result(
                {
                    "ok": False,
                    "error": "fresh capture could not be saved; no previous artifact was returned",
                    "failure": {"stage": "save_frame", "category": "local_storage"},
                },
                is_error=True,
            )
    # A single JSON text block is visible to ordinary MCP clients and avoids a
    # duplicate structured-content copy of the same JSON. No image/resource blocks.
    return _text_result(payload)


# ---------------------------------------------------------------- element tree


@mcp.tool()
async def screen_elements(
    letters: bool = False,
    min_score: float = 0.45,
    max_width: int = 1920,
    force_refresh: bool = False,
    mode: Literal["tree", "lines", "text", "find", "diff"] = "tree",
    region: list[int] | None = None,
    include_image: bool = True,
    query: str | None = None,
    exact: bool = False,
    near: list[int] | None = None,
) -> ToolResult:
    """OCR the live screen into a tree or compact, regional text observation.

    Modes: tree (default), lines, text, find, and diff. Regions are cropped for
    OCR while returned boxes remain in full-screen pixels. Set include_image=False
    when you only need OCR. Results are bounded to 100 lines and 32,768 characters.

    Use force_refresh to re-OCR even if the frame hasn't changed."""
    if query is not None and len(query) > 512:
        return _structured_error(
            {"ok": False, "error": "query exceeds the 512 character limit"}
        )
    if near is not None and len(near) != 2:
        return _structured_error({"ok": False, "error": "near must be [x, y]"})
    img, info = await _snap()
    normalized_region = _norm_region(region, img.width, img.height)
    tree, cached = _tree_for(
        img,
        info["frame_sha"],
        letters=letters,
        min_score=min_score,
        force_refresh=force_refresh,
        region=list(normalized_region) if normalized_region else None,
    )
    current_lines = extract_lines(tree)
    region_key = normalized_region or (0, 0, img.width, img.height)
    baseline_key = (region_key, letters, round(float(min_score), 3))
    previous_lines = _last_lines_snapshot.get(baseline_key)
    _remember_lines(region_key, current_lines, letters, min_score)
    resolved_mode = "find" if mode == "tree" and query else mode
    frame_meta = {
        **tree["frame"],
        "active_left_px": info["active_left_px"],
        "active_width_px": info["active_width_px"],
        "active_bounds": info.get(
            "active_bounds",
            {
                "left_px": info["active_left_px"],
                "width_px": info["active_width_px"],
            },
        ),
        "cached": cached,
    }
    if resolved_mode == "lines":
        result: dict[str, Any] = {
            "frame": frame_meta,
            "mode": "lines",
            "lines": current_lines,
        }
    elif resolved_mode == "text":
        rows = extract_text_rows(tree)
        result = {
            "frame": frame_meta,
            "mode": "text",
            "line_count": len(rows),
            "lines": rows,
        }
    elif resolved_mode == "find":
        matches = find_text(tree, query or "", exact=exact, near=near)
        result = {
            "frame": frame_meta,
            "mode": "find",
            "query": query or "",
            "match_count": len(matches),
            "matches": matches,
        }
    elif resolved_mode == "diff":
        result = {
            "frame": frame_meta,
            "mode": "diff",
            **diff_lines(previous_lines, current_lines),
        }
    elif resolved_mode == "tree":
        result = {**tree, "frame": frame_meta}
    else:
        return _structured_error(
            {"ok": False, "error": "unsupported screen_elements mode"}
        )
    image_content: Image | None = None
    if include_image:
        view = (
            img.crop(
                (
                    normalized_region[0],
                    normalized_region[1],
                    normalized_region[0] + normalized_region[2],
                    normalized_region[1] + normalized_region[3],
                )
            )
            if normalized_region
            else img
        )
        data, scale, image_width, image_height = _scale_img(view, max_width, 80)
        result["frame"]["image_w"] = image_width
        result["frame"]["image_h"] = image_height
        result["frame"]["scale"] = round(scale, 6)
        result["frame"]["image_origin_px"] = [
            normalized_region[0] if normalized_region else 0,
            normalized_region[1] if normalized_region else 0,
        ]
        image_content = Image(data=data, format="jpeg")
    return _json_tool_result(result, image_content)


# ---------------------------------------------------------------- click helpers


@mcp.tool()
async def click_at(
    x: int,
    y: int,
    button: Literal["left", "right", "middle"] = "left",
    clicks: int = 1,
    gap_ms: int = 90,
    inspect_after: Literal["none", "lines", "diff", "text", "tree"] = "none",
    return_screenshot: bool = False,
    settle_ms: int = 250,
    region: list[int] | None = None,
) -> Any:
    """Move the target's mouse to (x, y) in screen pixels and click.

    clicks=2 for double-click. `inspect_after` or `return_screenshot` captures
    the resulting screen in this same call. Coordinates use calibration from a
    fresh frame captured before input."""
    await _prepare_action(inspect_after, region, require_geometry=True)
    foreign = await client.interference_check()
    for i in range(max(1, clicks)):
        if i:
            await asyncio.sleep(gap_ms / 1000)
        await client.mouse_click(x, y, button)
    result = {
        "ok": True,
        "clicked": [x, y],
        "button": button,
        "clicks": clicks,
        "note": "cursor tip lands at the given px",
        "interference": foreign,
    }
    return await _with_post_action(
        result,
        inspect_after=inspect_after,
        return_screenshot=return_screenshot,
        settle_ms=settle_ms,
        region=region,
    )


@mcp.tool()
async def click_text(
    query: str,
    nth: int = 0,
    button: Literal["left", "right", "middle"] = "left",
    exact: bool = False,
    letters: bool = False,
    region: list[int] | None = None,
    near: list[int] | None = None,
    anchor: Literal["center", "left", "right", "top", "bottom"] = "center",
    dx: int = 0,
    dy: int = 0,
    inspect_after: Literal["none", "lines", "diff", "text", "tree"] = "none",
    return_screenshot: bool = False,
    settle_ms: int = 250,
    clicks: StrictInt = 1,
) -> Any:
    """OCR the live screen and click the text matching query.

    Matches words and lines (case-insensitive substring unless exact=True);
    nth picks among multiple matches (default first at top-left). Returns the
    matched text and bbox. Set clicks=2 or 3 for repeated clicks; alternatives
    include their boxes for inspection. Requires a positive match to move -
    never guesses coordinates."""
    if type(clicks) is not int or not 1 <= clicks <= 3:
        return _structured_error(
            {"ok": False, "status": "rejected", "error": "clicks must be 1..3"}
        )
    if len(query) > 512:
        return _structured_error(
            {"ok": False, "error": "query exceeds the 512 character limit"}
        )
    if near is not None and len(near) != 2:
        return _structured_error({"ok": False, "error": "near must be [x, y]"})
    img, info = await _snap()
    normalized_region = _norm_region(region, img.width, img.height)
    tree, _ = _tree_for(
        img,
        info["frame_sha"],
        letters=letters,
        min_score=0.45,
        region=list(normalized_region) if normalized_region else None,
    )
    if inspect_after == "diff":
        await _prepare_action(inspect_after, region, frame=img)
    matches = find_text(tree, query, nth, exact, near=near)
    if not matches:
        return {
            "ok": False,
            "error": f"no text matching {query!r}",
            "hint": "call screen_elements() to see what is on screen",
            "matches": [],
        }
    m = matches[0]
    cx, cy = anchor_point(
        m["bbox"], anchor, dx, dy, frame_w=img.width, frame_h=img.height
    )
    foreign = await client.interference_check()
    completed = 0
    for i in range(clicks):
        if i:
            await asyncio.sleep(0.06)
        try:
            await client.mouse_click(cx, cy, button)
        except Exception as exc:
            failure = _repeated_input_failure("click", completed, clicks, exc)
            failure.update(
                {
                    "clicked": [round(cx), round(cy)],
                    "target": m,
                    "alternatives": [
                        {"id": n["id"], "text": n["text"], "bbox": n["bbox"]}
                        for n in matches[1:8]
                    ],
                    "button": button,
                }
            )
            return _structured_error(failure)
        completed += 1
    result = {
        "ok": True,
        "clicked": [round(cx), round(cy)],
        "target": m,
        "alternatives": [
            {"id": n["id"], "text": n["text"], "bbox": n["bbox"]} for n in matches[1:8]
        ],
        "clicks": clicks,
        "anchor": anchor,
        "interference": foreign,
    }
    return await _with_post_action(
        result,
        inspect_after=inspect_after,
        return_screenshot=return_screenshot,
        settle_ms=settle_ms,
        region=region,
    )


# ---------------------------------------------------------------- mouse


@mcp.tool()
async def move_mouse(x: int, y: int) -> dict:
    """Move the target's cursor to (x, y) in screen pixels (no click)."""
    await _snap()
    v = await client.mouse_move(x, y)
    active_left, active_width = client.active_bounds
    return {
        "ok": True,
        "px": [x, y],
        "device_int16": v,
        "active_bounds": {"left_px": active_left, "width_px": active_width},
    }


@mcp.tool()
async def mouse_relative(
    dx: int = 0,
    dy: int = 0,
) -> dict:
    """Nudge the cursor by a relative delta, clamped to the device's range."""
    await client.request(
        "POST",
        "/api/hid/events/send_mouse_relative",
        query={"delta_x": max(-127, min(127, dx)), "delta_y": max(-127, min(127, dy))},
    )
    return {"ok": True, "delta": [dx, dy]}


@mcp.tool()
async def drag(
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    button: Literal["left", "right", "middle"] = "left",
    steps: int = 14,
    settle_ms: int = 120,
) -> dict:
    """Press, move, and release in screen pixels, attempting release after errors.

    If the press or movement outcome is uncertain, cleanup sends one release
    request. A failed release request cannot guarantee the device released.
    """
    if not (1 <= steps <= 60):
        return {"ok": False, "error": "steps must be 1..60"}
    await _snap()
    await client.interference_check()
    await client.mouse_move(x1, y1)
    await asyncio.sleep(settle_ms / 1000)
    press_attempted = False
    primary_error: BaseException | None = None
    try:
        # Mark before the request: a timeout/cancellation can happen after the
        # target received the press but before its response reaches this client.
        press_attempted = True
        await client.mouse_button(button, True)
        for i in range(1, steps + 1):
            xi = x1 + (x2 - x1) * i / steps
            yi = y1 + (y2 - y1) * i / steps
            await client.mouse_move(xi, yi)
            await asyncio.sleep(0.016)
        await asyncio.sleep(settle_ms / 1000)
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        if press_attempted:
            with anyio.move_on_after(_DRAG_RELEASE_TIMEOUT_S, shield=True) as cleanup:
                try:
                    # One intentional cleanup attempt only; never replay a press
                    # or movement request after an uncertain HID outcome. Shield
                    # the bounded release await from the caller's cancel scope.
                    await client.mouse_button(button, False)
                except BaseException:
                    if primary_error is None:
                        raise
            if cleanup.cancel_called and primary_error is None:
                raise TimeoutError("drag release request timed out")
    # A cancellation raised during the shielded release remains pending until
    # cleanup finishes; deliver it before reporting a successful drag.
    await anyio.lowlevel.checkpoint_if_cancelled()
    return {"ok": True, "drag": [[x1, y1], [x2, y2]], "button": button}


@mcp.tool()
async def scroll(
    notches: int = 3,
    direction: Literal["down", "up", "left", "right"] = "down",
    x: int | None = None,
    y: int | None = None,
    inspect_after: Literal["none", "lines", "diff", "text", "tree"] = "none",
    return_screenshot: bool = False,
    settle_ms: int = 250,
    region: list[int] | None = None,
) -> Any:
    """Scroll the wheel (optionally after moving to x,y). notches = wheel detents."""
    if (x is None) != (y is None):
        return _structured_error(
            {"ok": False, "error": "x and y must be provided together"}
        )
    await _prepare_action(
        inspect_after,
        region,
        require_geometry=x is not None,
    )
    if x is not None and y is not None:
        await client.mouse_move(x, y)
    await client.scroll(notches, direction)
    result = {"ok": True, "notches": notches, "direction": direction}
    if x is not None and y is not None:
        result["px"] = [x, y]
    return await _with_post_action(
        result,
        inspect_after=inspect_after,
        return_screenshot=return_screenshot,
        settle_ms=settle_ms,
        region=region,
    )


# ---------------------------------------------------------------- keyboard


@mcp.tool()
async def key(
    name: str,
    action: Literal["tap", "down", "up"] = "tap",
    inspect_after: Literal["none", "lines", "diff", "text", "tree"] = "none",
    return_screenshot: bool = False,
    settle_ms: int = 250,
    region: list[int] | None = None,
    repeat: StrictInt = 1,
) -> Any:
    """Send a keyboard key by KeyboardEvent.code name (MetaLeft, KeyA, Enter, F5,
    Escape, Numpad1, Space, ArrowLeft, ControlLeft, ShiftLeft, AltLeft, ...).

    MetaLeft tap opens the Start menu. Set repeat=2..50 to send repeated taps;
    down/up actions require repeat=1. Use key_combo for chorded shortcuts."""
    if action not in ("tap", "down", "up"):
        return _structured_error(
            {"ok": False, "status": "rejected", "error": "unsupported key action"}
        )
    if type(repeat) is not int or not 1 <= repeat <= 50:
        return _structured_error(
            {"ok": False, "status": "rejected", "error": "repeat must be 1..50"}
        )
    if action != "tap" and repeat != 1:
        return _structured_error(
            {
                "ok": False,
                "status": "rejected",
                "error": "repeat must be 1 for down/up actions",
            }
        )
    await _prepare_action(inspect_after, region)
    if action == "tap":
        completed = 0
        for i in range(repeat):
            if i:
                await asyncio.sleep(0.02)
            try:
                await client.key_tap(name)
            except Exception as exc:
                failure = _repeated_input_failure("tap", completed, repeat, exc)
                failure["key"] = name
                failure["action"] = action
                return _structured_error(failure)
            completed += 1
    elif action == "down":
        await client.key_down(name)
    else:
        await client.key_up(name)
    result = {"ok": True, "key": name, "action": action}
    if action == "tap" and repeat > 1:
        result["repeat"] = repeat
    return await _with_post_action(
        result,
        inspect_after=inspect_after,
        return_screenshot=return_screenshot,
        settle_ms=settle_ms,
        region=region,
    )


@mcp.tool()
async def key_combo(
    keys: list[str],
    inspect_after: Literal["none", "lines", "diff", "text", "tree"] = "none",
    return_screenshot: bool = False,
    settle_ms: int = 250,
    region: list[int] | None = None,
) -> Any:
    """Send a chorded shortcut, e.g. ["MetaLeft", "KeyE"] (Win+E File Explorer),
    ["ControlLeft", "ShiftLeft", "KeyR"], ["AltLeft", "Tab"]. Pressed in order,
    released in reverse. If its outcome is uncertain, inspect the target and
    keyboard state before retrying the full chord."""
    await _prepare_action(inspect_after, region)
    try:
        await client.key_combo(keys)
    except InputOutcomeUnknown as exc:
        return _structured_error(
            {
                "ok": False,
                "status": "uncertain",
                "error": (
                    "shortcut may have partially taken effect; inspect the target "
                    "and keyboard state before retrying the full chord"
                ),
                "failure": safe_error_details(exc),
            }
        )
    except GlkvmError as exc:
        if exc.category == "validation":
            return _structured_error(
                {
                    "ok": False,
                    "status": "rejected",
                    "error": "shortcut rejected before input",
                    "failure": safe_error_details(exc),
                }
            )
        return _structured_error(
            {
                "ok": False,
                "status": "uncertain",
                "error": (
                    "shortcut outcome is uncertain; inspect the target and keyboard "
                    "state before retrying the full chord"
                ),
                "failure": safe_error_details(exc),
            }
        )
    return await _with_post_action(
        {"ok": True, "keys": keys},
        inspect_after=inspect_after,
        return_screenshot=return_screenshot,
        settle_ms=settle_ms,
        region=region,
    )


@mcp.tool()
async def type_text(
    text: str,
    delay_ms: int = 10,
    echo_text: bool = True,
    inspect_after: Literal["none", "lines", "diff", "text", "tree"] = "none",
    return_screenshot: bool = False,
    settle_ms: int = 250,
    region: list[int] | None = None,
    press_enter: StrictBool = False,
) -> Any:
    """Type text through kvmd's Unicode printer with an optional native keymap.

    Click a text field first. Set echo_text=False to omit the typed value from
    the result; tool arguments may still be logged, so this is not a secret-safe
    input channel. Set press_enter=True to tap Enter after typing has completed.
    """
    if type(press_enter) is not bool:
        return _structured_error(
            {
                "ok": False,
                "status": "rejected",
                "error": "press_enter must be a boolean",
            }
        )
    try:
        await _prepare_action(inspect_after, region)
    except Exception as exc:
        return _structured_error(
            {
                "ok": False,
                "status": "rejected",
                "typing_started": False,
                "characters_requested": len(text),
                "error": "typing request rejected before input",
                "failure": safe_error_details(exc),
            }
        )
    try:
        await client.type_text(text, delay_ms / 1000)
    except InputOutcomeUnknown as exc:
        return _structured_error(
            {
                "ok": False,
                "status": "uncertain",
                "error": "text may be partially entered; inspect the target before retrying",
                "characters_requested": len(text),
                "failure": safe_error_details(exc),
            }
        )
    except GlkvmError as exc:
        if exc.category == "validation":
            return _structured_error(
                {
                    "ok": False,
                    "status": "rejected",
                    "typing_started": False,
                    "characters_requested": len(text),
                    "error": "typing request rejected before input",
                    "failure": safe_error_details(exc),
                }
            )
        return _structured_error(
            {
                "ok": False,
                "status": "failed",
                "typing_started": False,
                "characters_requested": len(text),
                "error": "typing request could not start",
                "failure": safe_error_details(exc),
            }
        )
    if press_enter:
        try:
            await client.key_tap("Enter")
        except Exception as exc:
            result = {
                "ok": False,
                "status": "partial",
                "typing_complete": True,
                "characters_typed": len(text),
                "press_enter": True,
                "enter_status": "uncertain",
                "error": (
                    "text was typed successfully, but Enter may or may not have "
                    "been pressed; inspect the target and send Enter separately "
                    "if needed, without resending the text"
                ),
                "failure": safe_error_details(exc),
            }
            if echo_text:
                result["typed"] = text
            return _structured_error(result)
    if echo_text:
        result = {"ok": True, "typed": text}
    else:
        result = {"ok": True, "characters_typed": len(text)}
    if press_enter:
        result["press_enter"] = True
    return await _with_post_action(
        result,
        inspect_after=inspect_after,
        return_screenshot=return_screenshot,
        settle_ms=settle_ms,
        region=region,
    )


# ---------------------------------------------------------------- file transfer


# MSD attaches a USB drive on the target - visible to target-side security
# tooling (PnP audit, removable-storage DLP). Off unless GLKVM_ALLOW_MSD=1.
def _msd_guard() -> dict | None:
    if os.environ.get("GLKVM_ALLOW_MSD", "").strip() not in ("1", "true", "yes"):
        return {
            "ok": False,
            "disabled": True,
            "error": (
                "MSD file-transfer tools are disabled by default: attaching a USB "
                "drive on the target is visible to target-side security tooling "
                "(device-install audit, removable-storage rules). Set "
                "GLKVM_ALLOW_MSD=1 in the glkvm server env in .mcp.json to enable."
            ),
        }
    return None


@mcp.tool()
async def msd_state() -> dict:
    """Virtual mass-storage state: drives (cdrom / rw partition), connected,
    stored images, storage free space."""
    _g = _msd_guard()
    if _g:
        return _g
    return await client.msd_state()


@mcp.tool()
async def msd_push_files(
    paths: list[str],
    image_name: str = "glkvm-mcp-files.img",
    size_mb: int = 0,
    connect_target: bool = False,
    rw: bool = True,
) -> dict:
    """Push files (workstation -> target machine).

    Builds a FAT image containing the files/dirs (basenames preserved, dirs
    recursive), uploads it to the KVM's MSD storage over streaming HTTP. With
    connect_target=True the image is also attached as a USB drive on the target
    (Windows shows it immediately; disconnect later with msd_disconnect).
    Without connecting, files only reach the KVM's storage."""
    _g = _msd_guard()
    if _g:
        return _g
    from .msdfat import build_fat_image

    os.makedirs("/tmp/glkvm-mcp-msd", exist_ok=True)
    tmp = os.path.join(
        "/tmp/glkvm-mcp-msd", os.path.basename(image_name) or "glkvm-mcp-files.img"
    )
    sz, files = await build_fat_image(paths, tmp, size_mb)
    written = await client.msd_write_image(tmp, os.path.basename(image_name))
    res = {
        "ok": True,
        "image": os.path.basename(image_name),
        "image_bytes": sz,
        "uploaded": written,
        "files": files,
        "connected": None,
    }
    if connect_target:
        res["connected"] = await client.msd_connect(
            os.path.basename(image_name), cdrom=False, rw=rw
        )
    return res


@mcp.tool()
async def msd_pull_files(
    image_name: str,
    out_dir: str,
    compress: Literal["lzma", "zstd", ""] = "lzma",
) -> dict:
    """Pull files (target machine -> workstation, "reversed" transfer).

    Requires the image to have been attached read-write (msd_push_files ...
    connect_target=True or msd_connect) and copied onto INSIDE the target
    (it appears as a USB drive there); then msd_disconnect() first, then this
    streams the image back (lzma by default; FAT images compress hugely),
    unpacks it with 7z into out_dir, and removes the image from KVM storage."""
    _g = _msd_guard()
    if _g:
        return _g
    from .msdfat import unpack_fat_image

    image_name = os.path.basename(image_name)
    zpath = os.path.join(
        out_dir,
        f"{image_name}.{'xz' if compress == 'lzma' else 'zst' if compress == 'zstd' else 'raw'}",
    )
    total = await client.msd_download_image(image_name, zpath, compress=compress)
    out_path = zpath.replace(".xz", "").replace(".zst", "").replace(".raw", "")
    if compress == "lzma":
        import lzma

        with open(zpath, "rb") as f:
            with open(out_path, "wb") as g:
                g.write(lzma.decompress(f.read()))
        os.remove(zpath)
    elif compress == "zstd":
        return {
            "ok": True,
            "downloaded": total,
            "downloaded_to": zpath,
            "note": "zstd: run `zstd -d` yourself or pass compress='lzma'",
        }
    files = await unpack_fat_image(out_path, os.path.join(out_dir, "extracted"))
    sizes = {f: os.path.getsize(f) for f in files}
    return {
        "ok": True,
        "image_bytes": os.path.getsize(out_path),
        "downloaded": total,
        "out_dir": os.path.join(out_dir, "extracted"),
        "files": files,
        "sizes": sizes,
    }


@mcp.tool()
async def msd_connect(image_name: str, cdrom: bool = False, rw: bool = True) -> dict:
    """Attach a stored MSD image to the target as a USB disk (default rw flash)
    or CD-ROM (cdrom=True, always read-only). The target OS sees it immediately."""
    _g = _msd_guard()
    if _g:
        return _g
    return await client.msd_connect(os.path.basename(image_name), cdrom=cdrom, rw=rw)


@mcp.tool()
async def msd_disconnect() -> dict:
    """Detach the virtual drive from the target (eject first on the target if
    it is rw-mounted; kvmd busy flag guards some cases)."""
    _g = _msd_guard()
    if _g:
        return _g
    return await client.msd_connect(connected=False)


@mcp.tool()
async def msd_remove_image(image_name: str) -> dict:
    """Delete an image from the KVM's MSD storage."""
    _g = _msd_guard()
    if _g:
        return _g
    await client.msd_remove(os.path.basename(image_name))
    await asyncio.sleep(1.2)
    st = await client.msd_state()
    return {"ok": True, "images_now": list(st.get("storage", {}).get("images", {}))}


# ---------------------------------------------------------------- state / helpers


@mcp.tool()
async def refresh_auth() -> dict[str, Any] | ToolResult:
    """Force a fresh KVM login and report status without returning credentials."""
    try:
        await client.login(force=True)
    except Exception as exc:
        return _structured_error(
            {
                "ok": False,
                "error": "KVM authentication refresh failed",
                "failure": {"stage": "authentication", **safe_error_details(exc)},
            }
        )
    return {"ok": True}


@mcp.tool()
async def human_activity(motion: bool = True) -> dict:
    """Detect concurrent human interference: compares the HID inactivity counter
    (any input into the target - ours or a human's) against this tool's last send
    time, plus an optional screen-motion probe. Returns verdict + warning flag."""
    out = await client.interference_check()
    if not motion and "screen" not in out:
        for k in ("screen",):
            out.pop(k, None)
    return out


@mcp.tool()
async def snapshot_info() -> dict:
    """Fresh frame dimensions, active bounds, and hash (no input or EDID writes)."""
    _, info = await _snap()
    return {
        "ok": True,
        "frame_sha": info["frame_sha"],
        "resolution": info["resolution"],
        "active_left_px": info["active_left_px"],
        "active_width_px": info["active_width_px"],
        "active_bounds": info["active_bounds"],
    }


@mcp.tool()
async def kvmd_api(
    method: Literal["GET", "POST"],
    path: str,
    query: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    as_json: bool = False,
) -> Any:
    """Raw passthrough to the kvmd HTTP API (auth handled), e.g.
    GET /api/hid (LEDs), GET /api/hid/inactivity, GET /api/msd, /api/log ...

    path is the kvmd path under /api (e.g. "/api/hid"). Returns parsed JSON.
    Set as_json=True for endpoints that require a JSON request body."""
    if not path.startswith("/api"):
        return {"error": "path must start with /api"}
    r = await client.request(
        method,
        path,
        query=query,
        json_body=data if as_json else None,
        data=None if as_json else data,
    )
    try:
        return r.json()
    except Exception:
        return {"status": r.status_code, "text": r.text[:500]}


@mcp.tool()
async def video_state() -> dict[str, Any]:
    """Read HDMI signal, source resolution, and capture rate without changing state."""
    return {"ok": True, **await client.video_state()}


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
