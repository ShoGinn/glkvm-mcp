from __future__ import annotations

import base64
import io
import json
import unittest
from unittest.mock import AsyncMock, patch

import httpx
import numpy as np
from fastmcp import Client
from PIL import Image

from glkvm_mcp import kvmd, server


def _frame(width: int = 320, height: int = 200) -> Image.Image:
    return Image.fromarray(np.full((height, width, 3), (48, 52, 60), dtype=np.uint8))


def _json_content(result) -> tuple[dict, str]:
    text_blocks = [item for item in result.content if item.type == "text"]
    if len(text_blocks) != 1:
        raise AssertionError(f"expected one text content block, got {result.content!r}")
    return json.loads(text_blocks[0].text), text_blocks[0].text


def _structured_content(result) -> dict:
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        return structured
    dump = result.model_dump(by_alias=True)
    structured = dump.get("structuredContent")
    if not isinstance(structured, dict):
        raise AssertionError("protocol response has no structured content")
    return structured


class FastMCPProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.original_client = server.client
        self.keymap_patch = patch.object(kvmd, "KEYMAP", "")
        self.keymap_patch.start()
        self.kvm = kvmd.GlkvmClient()
        self.kvm.login = AsyncMock(return_value="opaque-test-token")

        def reject_unexpected_request(request: httpx.Request) -> httpx.Response:
            raise AssertionError(
                f"unexpected HTTP request to {request.url.host}: {request.method}"
            )

        self.kvm._http = httpx.AsyncClient(
            base_url="https://kvm.invalid",
            transport=httpx.MockTransport(reject_unexpected_request),
        )
        server.client = self.kvm
        server._tree_cache.clear()
        server._last_lines_snapshot.clear()

    async def asyncTearDown(self) -> None:
        server.client = self.original_client
        self.keymap_patch.stop()
        server._tree_cache.clear()
        server._last_lines_snapshot.clear()
        if self.kvm._http is not None:
            await self.kvm._http.aclose()

    async def test_tool_registration_and_defaults_include_protocol_image_metadata(
        self,
    ) -> None:
        image = _frame(80, 40)
        detections = [([[10, 5], [50, 5], [50, 25], [10, 25]], "Apply", 0.98)]
        with (
            patch.object(
                server,
                "_snap",
                new=AsyncMock(
                    return_value=(
                        image,
                        {
                            "frame_sha": "protocol-frame",
                            "active_left_px": 0,
                            "active_width_px": 80,
                        },
                    )
                ),
            ),
            patch.object(server.ocr, "run", return_value=(detections, 2.0)),
        ):
            async with Client(server.mcp) as protocol:
                tools = await protocol.list_tools()
                registered = {tool.name: tool for tool in tools}
                self.assertTrue(
                    {"screen_elements", "observe_screen", "key"} <= registered.keys()
                )

                schema = registered["screen_elements"].model_dump(by_alias=True)[
                    "inputSchema"
                ]
                properties = schema["properties"]
                self.assertEqual(properties["mode"]["default"], "tree")
                self.assertIs(properties["include_image"]["default"], True)
                self.assertEqual(properties["max_width"]["default"], 1920)
                key_schema = registered["key"].model_dump(by_alias=True)["inputSchema"]
                self.assertEqual(key_schema["properties"]["repeat"]["default"], 1)
                click_text_schema = registered["click_text"].model_dump(by_alias=True)[
                    "inputSchema"
                ]
                self.assertEqual(
                    click_text_schema["properties"]["clicks"]["default"], 1
                )
                type_text_schema = registered["type_text"].model_dump(by_alias=True)[
                    "inputSchema"
                ]
                self.assertIs(
                    type_text_schema["properties"]["press_enter"]["default"], False
                )

                result = await protocol.call_tool("screen_elements", {})

        structured = _structured_content(result)
        text_payload, _ = _json_content(result)
        self.assertEqual(text_payload, structured)
        self.assertEqual(structured["frame"]["image_w"], 80)
        self.assertEqual(structured["frame"]["image_h"], 40)
        image_blocks = [item for item in result.content if item.type == "image"]
        self.assertEqual(len(image_blocks), 1)
        image_dump = image_blocks[0].model_dump(by_alias=True)
        self.assertEqual(image_dump["mimeType"], "image/jpeg")
        self.assertTrue(image_dump["data"])

    async def test_screenshot_default_is_full_1080p_with_coordinate_metadata(
        self,
    ) -> None:
        image = _frame(1920, 1080)
        info = {
            "frame_sha": "screen-hash",
            "width": 1920,
            "height": 1080,
            "resolution": {"width": 1920, "height": 1080},
            "active_left_px": 96,
            "active_width_px": 1728,
            "active_bounds": {"left_px": 96, "width_px": 1728},
        }
        with patch.object(server, "_snap", new=AsyncMock(return_value=(image, info))):
            async with Client(server.mcp) as protocol:
                tools = {tool.name: tool for tool in await protocol.list_tools()}
                screenshot_schema = tools["screenshot"].model_dump(by_alias=True)[
                    "inputSchema"
                ]
                self.assertEqual(
                    screenshot_schema["properties"]["max_width"]["default"], 1920
                )
                result = await protocol.call_tool("screenshot", {})

        image_blocks = [item for item in result.content if item.type == "image"]
        self.assertEqual(len(image_blocks), 1)
        decoded = Image.open(io.BytesIO(base64.b64decode(image_blocks[0].data)))
        self.assertEqual(decoded.size, (1920, 1080))
        structured = _structured_content(result)
        text_payload, _ = _json_content(result)
        self.assertEqual(text_payload, structured)
        self.assertEqual(structured["resolution"], {"width": 1920, "height": 1080})
        self.assertEqual(
            (structured["image_width"], structured["image_height"]), (1920, 1080)
        )
        self.assertEqual(structured["scale"], 1.0)
        self.assertEqual(structured["image_origin_px"], [0, 0])
        self.assertEqual(structured["active_bounds"], {"left_px": 96, "width_px": 1728})
        self.assertEqual(structured["frame_sha"], "screen-hash")

    async def test_screenshot_crop_scale_and_small_width_report_decoded_dimensions(
        self,
    ) -> None:
        image = _frame(200, 103)
        info = {
            "frame_sha": "odd-aspect-hash",
            "width": 200,
            "height": 103,
            "resolution": {"width": 200, "height": 103},
            "active_left_px": 0,
            "active_width_px": 200,
            "active_bounds": {"left_px": 0, "width_px": 200},
        }
        with patch.object(server, "_snap", new=AsyncMock(return_value=(image, info))):
            async with Client(server.mcp) as protocol:
                scaled = await protocol.call_tool(
                    "screenshot", {"max_width": 100, "region": [20, 10, 160, 82]}
                )
                tiny = await protocol.call_tool("screenshot", {"max_width": 1})
                no_resize = await protocol.call_tool("screenshot", {"max_width": 0})
                negative_width = await protocol.call_tool(
                    "screenshot", {"max_width": -1}
                )

        for response, expected_size in (
            (scaled, (100, 51)),
            (tiny, (1, 1)),
            (no_resize, (200, 103)),
            (negative_width, (200, 103)),
        ):
            with self.subTest(expected_size=expected_size):
                image_block = next(
                    item for item in response.content if item.type == "image"
                )
                decoded = Image.open(io.BytesIO(base64.b64decode(image_block.data)))
                self.assertEqual(decoded.size, expected_size)
                structured = _structured_content(response)
                self.assertEqual(
                    (structured["image_width"], structured["image_height"]),
                    expected_size,
                )

        metadata = _structured_content(scaled)
        self.assertEqual(metadata["resolution"], {"width": 200, "height": 103})
        self.assertEqual(metadata["image_origin_px"], [20, 10])
        self.assertEqual(metadata["region"], [20, 10, 160, 82])
        self.assertEqual(metadata["scale"], 0.625)
        tiny_meta = _structured_content(tiny)
        self.assertEqual(tiny_meta["scale"], 0.005)
        self.assertEqual(_structured_content(no_resize)["scale"], 1.0)
        self.assertEqual(_structured_content(negative_width)["scale"], 1.0)

    async def test_screenshot_region_requires_integer_full_screen_pixels(self) -> None:
        snap = AsyncMock(return_value=(_frame(), {"frame_sha": "x"}))
        with patch.object(server, "_snap", new=snap):
            with self.assertRaises(kvmd.GlkvmError) as caught:
                await server.screenshot(region=[1.5, 0, 20, 20])
            snap.reset_mock()
            async with Client(server.mcp) as protocol:
                result = await protocol.call_tool(
                    "screenshot",
                    {"region": [1.5, 0, 20, 20]},
                    raise_on_error=False,
                )
        self.assertEqual(caught.exception.category, "validation")
        self.assertIn("region values must be integers", str(caught.exception))
        self.assertTrue(result.is_error)
        snap.assert_not_awaited()

    async def test_regional_ocr_text_and_structured_content_match_and_stay_bounded(
        self,
    ) -> None:
        image = _frame()
        detections = [
            (
                [[10, y], [50, y], [50, y + 5], [10, y + 5]],
                f"Apply-{index}-" + ("x" * 600),
                0.98,
            )
            for index in range(110)
            for y in [index % 50 + 5]
        ]
        with (
            patch.object(
                server,
                "_snap",
                new=AsyncMock(
                    return_value=(
                        image,
                        {
                            "frame_sha": "region-frame",
                            "active_left_px": 0,
                            "active_width_px": 320,
                        },
                    )
                ),
            ),
            patch.object(server.ocr, "run", return_value=(detections, 2.0)) as run_ocr,
        ):
            async with Client(server.mcp) as protocol:
                result = await protocol.call_tool(
                    "screen_elements",
                    {
                        "mode": "lines",
                        "region": [100, 50, 80, 60],
                        "include_image": False,
                    },
                )

        structured = _structured_content(result)
        text_payload, serialized = _json_content(result)
        self.assertEqual(text_payload, structured)
        self.assertLessEqual(len(serialized), server._MAX_INSPECTION_CHARS)
        self.assertTrue(structured["truncated"])
        self.assertEqual(structured["lines"][0]["bbox"], [110, 55, 40, 5])
        self.assertEqual(structured["frame"]["region"], [100, 50, 80, 60])
        self.assertFalse(any(item.type == "image" for item in result.content))
        self.assertEqual(run_ocr.call_count, 1)
        self.assertEqual(run_ocr.call_args.args[0].size, (80, 60))

    async def test_uncertain_typing_error_is_sanitized_over_protocol(self) -> None:
        secret_input = "private target text"
        uncertain = kvmd.InputOutcomeUnknown(category="timeout")
        uncertain.args = ("private transport response body",)
        with patch.object(
            self.kvm, "type_text", new=AsyncMock(side_effect=uncertain)
        ) as type_text:
            async with Client(server.mcp) as protocol:
                result = await protocol.call_tool(
                    "type_text",
                    {"text": secret_input, "echo_text": False},
                    raise_on_error=False,
                )

        structured = _structured_content(result)
        text_payload, serialized = _json_content(result)
        self.assertEqual(text_payload, structured)
        self.assertTrue(result.is_error)
        self.assertFalse(structured["ok"])
        self.assertEqual(structured["status"], "uncertain")
        self.assertEqual(structured["failure"], {"category": "timeout"})
        self.assertNotIn(secret_input, serialized)
        self.assertNotIn("private transport response body", serialized)
        type_text.assert_awaited_once_with(secret_input, 0.01)

    async def test_uncertain_key_combo_error_discourages_full_chord_replay(
        self,
    ) -> None:
        uncertain = kvmd.InputOutcomeUnknown(category="timeout")
        uncertain.args = ("private transport response body",)
        keys = ["ControlLeft", "ShiftLeft", "KeyR"]
        with patch.object(
            self.kvm, "key_combo", new=AsyncMock(side_effect=uncertain)
        ) as key_combo:
            async with Client(server.mcp) as protocol:
                result = await protocol.call_tool(
                    "key_combo", {"keys": keys}, raise_on_error=False
                )

        structured = _structured_content(result)
        text_payload, serialized = _json_content(result)
        self.assertEqual(text_payload, structured)
        self.assertTrue(result.is_error)
        self.assertFalse(structured["ok"])
        self.assertEqual(structured["status"], "uncertain")
        self.assertEqual(structured["failure"], {"category": "timeout"})
        self.assertIn("before retrying the full chord", structured["error"])
        self.assertNotIn("private transport response body", serialized)
        key_combo.assert_awaited_once_with(keys)

    async def test_successful_key_combo_keeps_post_action_observation(self) -> None:
        keys = ["ControlLeft", "ShiftLeft", "KeyR"]
        frame = _frame(100, 80)
        tree = {
            "frame": {"w": 100, "h": 80, "sha12": "combo-frame"},
            "blocks": [
                {
                    "lines": [
                        {
                            "id": "line-1",
                            "text": "Reload complete",
                            "score": 0.99,
                            "bbox": [10, 12, 40, 8],
                        }
                    ]
                }
            ],
        }
        with (
            patch.object(self.kvm, "key_combo", new=AsyncMock()) as key_combo,
            patch.object(
                server,
                "_snap",
                new=AsyncMock(
                    return_value=(
                        frame,
                        {"frame_sha": "combo-frame", "active_left_px": 0},
                    )
                ),
            ) as snap,
            patch.object(server, "_tree_for", return_value=(tree, False)),
        ):
            async with Client(server.mcp) as protocol:
                result = await protocol.call_tool(
                    "key_combo",
                    {"keys": keys, "inspect_after": "lines", "settle_ms": 0},
                )

        structured = _structured_content(result)
        self.assertFalse(result.is_error)
        self.assertEqual(structured["ok"], True)
        self.assertEqual(structured["keys"], keys)
        self.assertEqual(
            structured["inspection"]["lines"][0]["text"], "Reload complete"
        )
        key_combo.assert_awaited_once_with(keys)
        snap.assert_awaited_once()

    async def test_key_repeat_reports_completed_and_uncertain_taps(self) -> None:
        key_tap = AsyncMock(side_effect=[None, OSError("private transport detail")])
        with patch.object(self.kvm, "key_tap", new=key_tap):
            async with Client(server.mcp) as protocol:
                result = await protocol.call_tool(
                    "key", {"name": "ArrowDown", "repeat": 4}, raise_on_error=False
                )

        structured = _structured_content(result)
        text_payload, serialized = _json_content(result)
        self.assertEqual(text_payload, structured)
        self.assertTrue(result.is_error)
        self.assertEqual(structured["status"], "partial")
        self.assertEqual(structured["completed_taps"], 1)
        self.assertEqual(structured["requested_taps"], 4)
        self.assertTrue(structured["current_tap_uncertain"])
        self.assertNotIn("private transport detail", serialized)
        self.assertEqual(key_tap.await_count, 2)

    async def test_invalid_key_repeat_is_rejected_before_hid(self) -> None:
        key_tap = AsyncMock()
        key_down = AsyncMock()
        key_up = AsyncMock()
        with (
            patch.object(self.kvm, "key_tap", new=key_tap),
            patch.object(self.kvm, "key_down", new=key_down),
            patch.object(self.kvm, "key_up", new=key_up),
        ):
            async with Client(server.mcp) as protocol:
                too_many = await protocol.call_tool(
                    "key", {"name": "KeyA", "repeat": 51}, raise_on_error=False
                )
                repeated_down = await protocol.call_tool(
                    "key",
                    {"name": "KeyA", "action": "down", "repeat": 2},
                    raise_on_error=False,
                )

        self.assertTrue(too_many.is_error)
        self.assertTrue(repeated_down.is_error)
        key_tap.assert_not_awaited()
        key_down.assert_not_awaited()
        key_up.assert_not_awaited()

    async def test_click_text_returns_alternative_boxes_and_click_count(self) -> None:
        frame = _frame(100, 100)
        matches = [
            {
                "id": "target-1",
                "text": "Open",
                "bbox": [10, 10, 20, 8],
                "center": [20, 14],
                "level": "word",
            },
            {
                "id": "target-2",
                "text": "Open settings",
                "bbox": [10, 30, 40, 8],
                "center": [30, 34],
                "level": "word",
            },
        ]
        mouse_click = AsyncMock()
        with (
            patch.object(
                server,
                "_snap",
                new=AsyncMock(return_value=(frame, {"frame_sha": "click-text"})),
            ),
            patch.object(server, "_tree_for", return_value=({}, False)),
            patch.object(server, "find_text", return_value=matches),
            patch.object(
                self.kvm, "interference_check", new=AsyncMock(return_value={})
            ),
            patch.object(self.kvm, "mouse_click", new=mouse_click),
        ):
            async with Client(server.mcp) as protocol:
                result = await protocol.call_tool(
                    "click_text", {"query": "Open", "clicks": 2}
                )

        structured = _structured_content(result)
        self.assertFalse(result.is_error)
        self.assertEqual(structured["clicks"], 2)
        self.assertEqual(structured["alternatives"][0]["bbox"], [10, 30, 40, 8])
        self.assertEqual(mouse_click.await_count, 2)

    async def test_invalid_click_text_count_is_rejected_before_observation_or_hid(
        self,
    ) -> None:
        snap = AsyncMock()
        mouse_click = AsyncMock()
        with (
            patch.object(server, "_snap", new=snap),
            patch.object(self.kvm, "mouse_click", new=mouse_click),
        ):
            async with Client(server.mcp) as protocol:
                result = await protocol.call_tool(
                    "click_text", {"query": "Open", "clicks": 4}, raise_on_error=False
                )

        self.assertTrue(result.is_error)
        self.assertEqual(_structured_content(result)["status"], "rejected")
        snap.assert_not_awaited()
        mouse_click.assert_not_awaited()

    async def test_click_text_later_failure_reports_partial_input(self) -> None:
        frame = _frame(100, 100)
        match = {
            "id": "target-1",
            "text": "Open",
            "bbox": [10, 10, 20, 8],
            "center": [20, 14],
            "level": "word",
        }
        mouse_click = AsyncMock(side_effect=[None, OSError("private transport detail")])
        with (
            patch.object(
                server,
                "_snap",
                new=AsyncMock(return_value=(frame, {"frame_sha": "click-partial"})),
            ),
            patch.object(server, "_tree_for", return_value=({}, False)),
            patch.object(server, "find_text", return_value=[match]),
            patch.object(
                self.kvm, "interference_check", new=AsyncMock(return_value={})
            ),
            patch.object(self.kvm, "mouse_click", new=mouse_click),
        ):
            async with Client(server.mcp) as protocol:
                result = await protocol.call_tool(
                    "click_text",
                    {"query": "Open", "clicks": 3},
                    raise_on_error=False,
                )

        structured = _structured_content(result)
        text_payload, serialized = _json_content(result)
        self.assertEqual(text_payload, structured)
        self.assertTrue(result.is_error)
        self.assertEqual(structured["status"], "partial")
        self.assertEqual(structured["completed_clicks"], 1)
        self.assertEqual(structured["requested_clicks"], 3)
        self.assertTrue(structured["current_click_uncertain"])
        self.assertNotIn("private transport detail", serialized)
        self.assertEqual(mouse_click.await_count, 2)

    async def test_enter_failure_reports_typing_complete_without_echo_when_suppressed(
        self,
    ) -> None:
        secret_input = "private command"
        key_tap = AsyncMock(side_effect=OSError("private transport detail"))
        with (
            patch.object(self.kvm, "type_text", new=AsyncMock()) as type_text,
            patch.object(self.kvm, "key_tap", new=key_tap),
        ):
            async with Client(server.mcp) as protocol:
                result = await protocol.call_tool(
                    "type_text",
                    {"text": secret_input, "echo_text": False, "press_enter": True},
                    raise_on_error=False,
                )

        structured = _structured_content(result)
        text_payload, serialized = _json_content(result)
        self.assertEqual(text_payload, structured)
        self.assertTrue(result.is_error)
        self.assertEqual(structured["typing_complete"], True)
        self.assertEqual(structured["characters_typed"], len(secret_input))
        self.assertEqual(structured["enter_status"], "uncertain")
        self.assertNotIn("typed", structured)
        self.assertNotIn(secret_input, serialized)
        self.assertNotIn("private transport detail", serialized)
        self.assertIn("without resending the text", structured["error"])
        type_text.assert_awaited_once_with(secret_input, 0.01)
        key_tap.assert_awaited_once_with("Enter")

    async def test_successful_enter_observation_failure_still_reports_input_complete(
        self,
    ) -> None:
        events: list[str] = []

        async def type_text(_text: str, _delay: float) -> None:
            events.append("text")

        async def key_tap(key: str) -> None:
            events.append(f"key:{key}")

        with (
            patch.object(self.kvm, "type_text", new=type_text),
            patch.object(self.kvm, "key_tap", new=key_tap),
            patch.object(
                server,
                "_snap",
                new=AsyncMock(side_effect=OSError("private capture detail")),
            ),
        ):
            async with Client(server.mcp) as protocol:
                result = await protocol.call_tool(
                    "type_text",
                    {"text": "command", "press_enter": True, "inspect_after": "lines"},
                )

        structured = _structured_content(result)
        text_payload, serialized = _json_content(result)
        self.assertEqual(text_payload, structured)
        self.assertFalse(result.is_error)
        self.assertEqual(structured["typed"], "command")
        self.assertTrue(structured["press_enter"])
        self.assertEqual(
            structured["observation_error"]["status"],
            "action_completed_observation_failed",
        )
        self.assertNotIn("private capture detail", serialized)
        self.assertEqual(events, ["text", "key:Enter"])

    async def test_invalid_press_enter_type_is_rejected_before_hid(self) -> None:
        type_text = AsyncMock()
        key_tap = AsyncMock()
        with (
            patch.object(self.kvm, "type_text", new=type_text),
            patch.object(self.kvm, "key_tap", new=key_tap),
        ):
            async with Client(server.mcp) as protocol:
                result = await protocol.call_tool(
                    "type_text",
                    {"text": "command", "press_enter": "true"},
                    raise_on_error=False,
                )

        self.assertTrue(result.is_error)
        type_text.assert_not_awaited()
        key_tap.assert_not_awaited()

    async def test_invalid_native_keymap_rejects_empty_text_before_optional_enter(
        self,
    ) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200,
                json={"ok": True, "result": {"keymaps": {"available": ["en-us"]}}},
                request=request,
            )

        await self.kvm._http.aclose()
        self.kvm._http = httpx.AsyncClient(
            base_url="https://kvm.invalid", transport=httpx.MockTransport(handler)
        )
        prepare = AsyncMock()
        key_tap = AsyncMock()
        with (
            patch.object(kvmd, "KEYMAP", "en-gb"),
            patch.object(server, "_prepare_action", new=prepare),
            patch.object(self.kvm, "key_tap", new=key_tap),
        ):
            async with Client(server.mcp) as protocol:
                result = await protocol.call_tool(
                    "type_text",
                    {"text": "", "press_enter": True},
                    raise_on_error=False,
                )

        structured = _structured_content(result)
        self.assertTrue(result.is_error)
        self.assertEqual(structured["status"], "rejected")
        self.assertFalse(structured["typing_started"])
        self.assertEqual(structured["failure"]["category"], "validation")
        prepare.assert_awaited_once()
        key_tap.assert_not_awaited()
        self.assertEqual([r.url.path for r in requests], ["/api/hid/keymaps"])

    async def test_empty_text_invalid_delay_rejects_before_login_or_enter(self) -> None:
        key_tap = AsyncMock()
        with patch.object(self.kvm, "key_tap", new=key_tap):
            async with Client(server.mcp) as protocol:
                result = await protocol.call_tool(
                    "type_text",
                    {"text": "", "delay_ms": 101, "press_enter": True},
                    raise_on_error=False,
                )

        structured = _structured_content(result)
        self.assertTrue(result.is_error)
        self.assertEqual(structured["status"], "rejected")
        self.assertFalse(structured["typing_started"])
        self.assertEqual(structured["failure"]["category"], "validation")
        self.kvm.login.assert_not_awaited()
        key_tap.assert_not_awaited()

    async def test_uncertain_typing_does_not_send_enter(self) -> None:
        with (
            patch.object(
                self.kvm,
                "type_text",
                new=AsyncMock(side_effect=kvmd.InputOutcomeUnknown(category="timeout")),
            ) as type_text,
            patch.object(self.kvm, "key_tap", new=AsyncMock()) as key_tap,
        ):
            async with Client(server.mcp) as protocol:
                result = await protocol.call_tool(
                    "type_text",
                    {"text": "maybe typed", "press_enter": True},
                    raise_on_error=False,
                )

        self.assertTrue(result.is_error)
        type_text.assert_awaited_once()
        key_tap.assert_not_awaited()

    async def test_invalid_region_is_rejected_before_key_dispatch(self) -> None:
        with (
            patch.object(
                server,
                "_snap",
                new=AsyncMock(
                    return_value=(
                        _frame(100, 100),
                        {
                            "frame_sha": "invalid-region",
                            "active_left_px": 0,
                            "active_width_px": 100,
                        },
                    )
                ),
            ),
            patch.object(self.kvm, "key_tap", new=AsyncMock()) as send_key,
        ):
            async with Client(server.mcp) as protocol:
                result = await protocol.call_tool(
                    "key",
                    {"name": "Enter", "region": [0, 0, 200, 20]},
                    raise_on_error=False,
                )

        self.assertTrue(result.is_error)
        error_content = next(
            item.text for item in result.content if item.type == "text"
        )
        self.assertIn("region must fit within the current screen", error_content)
        send_key.assert_not_awaited()

    async def test_failed_follow_up_observation_does_not_replay_completed_key(
        self,
    ) -> None:
        capture = AsyncMock(side_effect=OSError("private capture transport detail"))
        key_tap = AsyncMock()
        with (
            patch.object(server, "_snap", new=capture),
            patch.object(self.kvm, "key_tap", new=key_tap),
        ):
            async with Client(server.mcp) as protocol:
                result = await protocol.call_tool(
                    "key",
                    {"name": "Enter", "inspect_after": "lines", "settle_ms": 0},
                )

        structured = _structured_content(result)
        text_payload, serialized = _json_content(result)
        self.assertEqual(text_payload, structured)
        self.assertFalse(result.is_error)
        self.assertTrue(structured["ok"])
        self.assertEqual(key_tap.await_count, 1)
        capture.assert_awaited_once()
        self.assertEqual(
            structured["observation_error"]["status"],
            "action_completed_observation_failed",
        )
        self.assertNotIn("private capture transport detail", serialized)


if __name__ == "__main__":
    unittest.main()
