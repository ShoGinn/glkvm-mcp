from __future__ import annotations

import asyncio
import base64
import io
import json
import unittest
from unittest.mock import AsyncMock, call, patch

import anyio
import httpx
import numpy as np
from PIL import Image

from glkvm_mcp import kvmd, server


def _frame(width: int, height: int, bars: int = 0) -> Image.Image:
    pixels = np.full((height, width, 3), (48, 52, 60), dtype=np.uint8)
    if bars:
        pixels[:, :bars] = (16, 16, 16)
        pixels[:, width - bars :] = (16, 16, 16)
    return Image.fromarray(pixels)


def _decoded_dimensions(content_item) -> tuple[int, int]:
    data = content_item.data
    if isinstance(data, str):
        data = base64.b64decode(data)
    return Image.open(io.BytesIO(bytes(data))).size


class GeometryTests(unittest.TestCase):
    def test_detects_pillarbox_and_uses_full_width_for_ambiguous_frames(self) -> None:
        self.assertEqual(
            kvmd.detect_horizontal_pillarbox(_frame(1920, 1080, 96)), (96, 1728)
        )
        self.assertEqual(
            kvmd.detect_horizontal_pillarbox(Image.new("RGB", (1920, 1080))), (0, 1920)
        )
        # If the scan reaches its cap, the real edge is unknown; do not infer a
        # cropped desktop from a wide dark margin.
        self.assertEqual(
            kvmd.detect_horizontal_pillarbox(_frame(1920, 1080, 400)), (0, 1920)
        )

    def test_new_resolution_replaces_previous_active_bounds(self) -> None:
        client = kvmd.GlkvmClient()
        client._update_frame_geometry(_frame(1920, 1080, 96))
        self.assertEqual(client.active_bounds, (96, 1728))
        client._update_frame_geometry(_frame(1280, 720))
        self.assertEqual(client.resolution, (1280, 720))
        self.assertEqual(client.active_bounds, (0, 1280))
        self.assertTrue(client.geometry_initialized)

    def test_geometry_hysteresis_ignores_jpeg_ringing_and_accepts_real_change(
        self,
    ) -> None:
        client = kvmd.GlkvmClient()
        client._update_frame_geometry(_frame(1920, 1080, 96))
        self.assertEqual(client.active_bounds, (96, 1728))

        client._update_frame_geometry(_frame(1920, 1080, 95))
        self.assertEqual(client.active_bounds, (96, 1728))

        client._update_frame_geometry(_frame(1920, 1080))
        self.assertEqual(client.active_bounds, (0, 1920))

    def test_native_and_pillarboxed_coordinate_endpoints(self) -> None:
        cases = (
            (1920, 1080, 0, (0, 1920)),
            (1920, 1080, 96, (96, 1728)),
        )
        for width, height, bars, bounds in cases:
            with self.subTest(bars=bars):
                client = kvmd.GlkvmClient()
                client._update_frame_geometry(_frame(width, height, bars))
                left, active_width = client.active_bounds
                self.assertEqual(client.active_bounds, bounds)
                self.assertEqual(
                    kvmd.v_from_px_x(left, width, left, active_width), -32768
                )
                self.assertEqual(
                    kvmd.v_from_px_x(left + active_width, width, left, active_width),
                    32767,
                )
                self.assertEqual(
                    kvmd.px_from_v(-32768, -32768, width, height, left, active_width),
                    (float(left), 0.0),
                )
                x_right, y_bottom = kvmd.px_from_v(
                    32767, 32767, width, height, left, active_width
                )
                self.assertAlmostEqual(x_right, left + active_width, delta=0.001)
                self.assertAlmostEqual(y_bottom, height, delta=0.001)


class ClientApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.client = kvmd.GlkvmClient()
        self.client.login = AsyncMock(return_value="opaque-token")

    async def asyncTearDown(self) -> None:
        if self.client._http is not None:
            await self.client._http.aclose()

    async def test_json_body_is_sent_as_json_and_read_retries_remain_get_only(
        self,
    ) -> None:
        captured: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(200, json={"ok": True}, request=request)

        self.client._http = httpx.AsyncClient(
            base_url="https://kvm.invalid", transport=httpx.MockTransport(handler)
        )
        await self.client.request("POST", "/api/example", json_body={"periods": []})
        self.assertEqual(captured[0].headers["content-type"], "application/json")
        self.assertEqual(json.loads(captured[0].content), {"periods": []})

    async def test_video_state_returns_only_read_only_capture_fields(self) -> None:
        self.client.get_json = AsyncMock(
            return_value={
                "result": {
                    "streamer": {
                        "hdmi": {"signal": True},
                        "source": {"real_resolution": "1920x1080", "captured_fps": 60},
                    }
                }
            }
        )
        self.assertEqual(
            await self.client.video_state(),
            {"signal": True, "resolution": "1920x1080", "fps": 60},
        )
        self.client.get_json.assert_awaited_once_with("/api/streamer")


class ObservationIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        server._tree_cache.clear()
        server._last_lines_snapshot.clear()

    async def test_region_ocr_keeps_full_screen_coordinates_and_text_only_mode(
        self,
    ) -> None:
        image = _frame(320, 200)
        result = [[[[10, 5], [50, 5], [50, 25], [10, 25]], "Apply", 0.98]]
        with (
            patch.object(
                server,
                "_snap",
                new=AsyncMock(
                    return_value=(
                        image,
                        {
                            "frame_sha": "frame-one",
                            "active_left_px": 0,
                            "active_width_px": 320,
                        },
                    )
                ),
            ),
            patch.object(server.ocr, "run", return_value=(result, 4.0)),
        ):
            observed = await server.screen_elements(
                mode="lines", region=[100, 50, 80, 60], include_image=False
            )
        self.assertEqual(len(observed.content), 1)
        self.assertEqual(observed.content[0].type, "text")
        self.assertLessEqual(
            len(observed.content[0].text), server._MAX_INSPECTION_CHARS
        )
        self.assertEqual(
            observed.structured_content["lines"][0]["bbox"], [110, 55, 40, 20]
        )
        self.assertEqual(
            observed.structured_content["frame"]["region"], [100, 50, 80, 60]
        )

    async def test_invalid_region_is_rejected_before_key_input(self) -> None:
        image = _frame(100, 100)
        with (
            patch.object(
                server,
                "_snap",
                new=AsyncMock(
                    return_value=(
                        image,
                        {
                            "frame_sha": "frame",
                            "active_left_px": 0,
                            "active_width_px": 100,
                        },
                    )
                ),
            ),
            patch.object(server.client, "key_tap", new=AsyncMock()) as send_key,
        ):
            with self.assertRaises(kvmd.GlkvmError):
                await server.key("Enter", region=[0, 0, 200, 20])
        send_key.assert_not_awaited()

    async def test_post_action_capture_failure_reports_completed_input(self) -> None:
        with (
            patch.object(server.client, "key_tap", new=AsyncMock()) as send_key,
            patch.object(
                server, "_snap", new=AsyncMock(side_effect=OSError("capture failed"))
            ),
        ):
            result = await server.key("Enter", inspect_after="lines", settle_ms=0)
        send_key.assert_awaited_once_with("Enter")
        self.assertEqual(
            result.structured_content["observation_error"]["status"],
            "action_completed_observation_failed",
        )
        self.assertEqual(result.content[0].type, "text")
        self.assertLessEqual(len(result.content[0].text), server._MAX_INSPECTION_CHARS)

    async def test_return_screenshot_includes_region_origin_for_coordinate_mapping(
        self,
    ) -> None:
        image = _frame(160, 100)
        with (
            patch.object(
                server,
                "_snap",
                new=AsyncMock(
                    return_value=(
                        image,
                        {
                            "frame_sha": "frame",
                            "width": 160,
                            "height": 100,
                            "active_left_px": 0,
                            "active_width_px": 160,
                        },
                    )
                ),
            ),
            patch.object(server.client, "key_tap", new=AsyncMock()),
        ):
            result = await server.key(
                "Enter", return_screenshot=True, region=[20, 10, 80, 40], settle_ms=0
            )
        self.assertEqual(result.content[0].type, "image")
        self.assertEqual(result.content[1].type, "text")
        self.assertLessEqual(len(result.content[1].text), server._MAX_INSPECTION_CHARS)
        self.assertEqual(
            result.structured_content["screenshot"]["image_origin_px"], [20, 10]
        )
        self.assertEqual(
            result.structured_content["screenshot"]["region"], [20, 10, 80, 40]
        )

    async def test_snapshot_info_reports_fresh_active_bounds_and_keeps_old_fields(
        self,
    ) -> None:
        with patch.object(
            server,
            "_snap",
            new=AsyncMock(
                return_value=(
                    _frame(1920, 1080),
                    {
                        "frame_sha": "fresh-hash",
                        "resolution": {"width": 1920, "height": 1080},
                        "active_left_px": 96,
                        "active_width_px": 1728,
                        "active_bounds": {"left_px": 96, "width_px": 1728},
                    },
                )
            ),
        ):
            info = await server.snapshot_info()

        self.assertTrue(info["ok"])
        self.assertEqual(info["frame_sha"], "fresh-hash")
        self.assertEqual(info["resolution"], {"width": 1920, "height": 1080})
        self.assertEqual(info["active_left_px"], 96)
        self.assertEqual(info["active_width_px"], 1728)
        self.assertEqual(info["active_bounds"], {"left_px": 96, "width_px": 1728})

    async def test_screen_elements_image_dimensions_match_encoded_odd_aspect_frame(
        self,
    ) -> None:
        image = _frame(200, 103)
        info = {
            "frame_sha": "odd-aspect",
            "active_left_px": 0,
            "active_width_px": 200,
            "active_bounds": {"left_px": 0, "width_px": 200},
        }
        with (
            patch.object(server, "_snap", new=AsyncMock(return_value=(image, info))),
            patch.object(server.ocr, "run", return_value=([], 1.0)),
        ):
            result = await server.screen_elements(max_width=100)

        self.assertEqual(_decoded_dimensions(result.content[0]), (100, 52))
        self.assertEqual(result.structured_content["frame"]["image_w"], 100)
        self.assertEqual(result.structured_content["frame"]["image_h"], 52)
        self.assertEqual(result.structured_content["frame"]["image_origin_px"], [0, 0])

    async def test_post_action_image_dimensions_match_encoded_odd_aspect_frame(
        self,
    ) -> None:
        image = _frame(200, 103)
        info = {
            "frame_sha": "post-action-odd-aspect",
            "active_left_px": 0,
            "active_width_px": 200,
            "active_bounds": {"left_px": 0, "width_px": 200},
        }
        with patch.object(server, "_snap", new=AsyncMock(return_value=(image, info))):
            result = await server._with_post_action(
                {"ok": True}, return_screenshot=True, max_width=100, settle_ms=0
            )

        self.assertEqual(_decoded_dimensions(result.content[0]), (100, 52))
        screenshot_meta = result.structured_content["screenshot"]
        self.assertEqual(
            (screenshot_meta["image_width"], screenshot_meta["image_height"]),
            (100, 52),
        )
        self.assertEqual(screenshot_meta["image_origin_px"], [0, 0])

    async def test_diff_limits_output_but_compares_all_lines(self) -> None:
        image = _frame(200, 4000)
        detections = [
            (
                [[5, y], [100, y], [100, y + 16], [5, y + 16]],
                f"row-{index}",
                0.95,
            )
            for index, y in enumerate(range(5, 5 + 105 * 30, 30))
        ]
        with (
            patch.object(
                server,
                "_snap",
                new=AsyncMock(
                    return_value=(
                        image,
                        {
                            "frame_sha": "same-frame",
                            "active_left_px": 0,
                            "active_width_px": 200,
                        },
                    )
                ),
            ),
            patch.object(server.ocr, "run", return_value=(detections, 3.0)),
        ):
            first = await server.screen_elements(mode="diff", include_image=False)
            second = await server.screen_elements(mode="diff", include_image=False)
        self.assertEqual(first.structured_content["has_baseline"], False)
        self.assertEqual(len(first.structured_content["added_lines"]), 100)
        self.assertTrue(first.structured_content["truncated"])
        self.assertFalse(second.structured_content["changed"])

    async def test_diff_detects_a_change_after_the_first_hundred_lines(self) -> None:
        image = _frame(200, 4000)
        detections = [
            (
                [[5, y], [100, y], [100, y + 16], [5, y + 16]],
                f"row-{index}",
                0.95,
            )
            for index, y in enumerate(range(5, 5 + 105 * 30, 30))
        ]
        changed = list(detections)
        changed[100] = (detections[100][0], "changed-row-101", 0.95)
        with (
            patch.object(
                server,
                "_snap",
                new=AsyncMock(
                    side_effect=[
                        (
                            image,
                            {
                                "frame_sha": "before",
                                "active_left_px": 0,
                                "active_width_px": 200,
                            },
                        ),
                        (
                            image,
                            {
                                "frame_sha": "after",
                                "active_left_px": 0,
                                "active_width_px": 200,
                            },
                        ),
                    ]
                ),
            ),
            patch.object(
                server.ocr, "run", side_effect=[(detections, 3.0), (changed, 3.0)]
            ),
        ):
            await server.screen_elements(mode="lines", include_image=False)
            result = await server.screen_elements(mode="diff", include_image=False)
        self.assertTrue(result.structured_content["changed"])
        self.assertEqual(
            [line["text"] for line in result.structured_content["added_lines"]],
            ["changed-row-101"],
        )
        self.assertEqual(
            [line["text"] for line in result.structured_content["removed_lines"]],
            ["row-100"],
        )

    async def test_diff_baseline_is_separate_for_ocr_filters(self) -> None:
        image = _frame(200, 100)
        detections = [
            ([[5, 5], [70, 5], [70, 20], [5, 20]], "first", 0.5),
            ([[5, 40], [70, 40], [70, 55], [5, 55]], "second", 0.95),
        ]
        with (
            patch.object(
                server,
                "_snap",
                new=AsyncMock(
                    return_value=(
                        image,
                        {
                            "frame_sha": "same-frame",
                            "active_left_px": 0,
                            "active_width_px": 200,
                        },
                    )
                ),
            ),
            patch.object(server.ocr, "run", return_value=(detections, 3.0)),
        ):
            await server.screen_elements(
                mode="lines", min_score=0.45, include_image=False
            )
            result = await server.screen_elements(
                mode="diff", min_score=0.9, include_image=False
            )
        self.assertFalse(result.structured_content["has_baseline"])
        self.assertEqual(len(result.structured_content["added_lines"]), 1)

    async def test_nested_inspection_output_is_capped_without_mutating_source(
        self,
    ) -> None:
        original = {"inspection": {"lines": ["x" * 60_000]}}
        bounded = server._bound_inspection(original)
        self.assertLessEqual(
            server._compact_size(bounded), server._MAX_INSPECTION_CHARS
        )
        self.assertTrue(bounded["truncated"])
        self.assertEqual(len(original["inspection"]["lines"][0]), 60_000)

    async def test_many_empty_tree_blocks_are_pruned_and_counted(self) -> None:
        source = {
            "frame": {"w": 1920, "h": 1080},
            "counts": {"blocks": 2000, "lines": 0},
            "blocks": [{"id": f"b{index}", "lines": []} for index in range(2000)],
        }
        bounded = server._bound_inspection(source)
        self.assertLessEqual(
            server._compact_size(bounded), server._MAX_INSPECTION_CHARS
        )
        self.assertEqual(bounded["blocks"], [])
        self.assertEqual(bounded["counts"], {"blocks": 0, "lines": 0})
        self.assertTrue(bounded["truncated"])
        self.assertEqual(bounded["truncation"]["blocks_omitted"], 2000)

    async def test_emitted_screen_text_stays_below_cap_for_many_long_lines(
        self,
    ) -> None:
        image = _frame(400, 3000)
        detections = [
            (
                [[5, y], [395, y], [395, y + 16], [5, y + 16]],
                "x" * 300,
                0.95,
            )
            for y in range(5, 5 + 99 * 30, 30)
        ]
        with (
            patch.object(
                server,
                "_snap",
                new=AsyncMock(
                    return_value=(
                        image,
                        {
                            "frame_sha": "many-lines",
                            "active_left_px": 0,
                            "active_width_px": 400,
                        },
                    )
                ),
            ),
            patch.object(server.ocr, "run", return_value=(detections, 3.0)),
        ):
            result = await server.screen_elements(mode="lines", include_image=False)
        self.assertEqual(result.content[0].type, "text")
        self.assertLessEqual(len(result.content[0].text), server._MAX_INSPECTION_CHARS)
        self.assertTrue(json.loads(result.content[0].text)["truncated"])

    async def test_kvmd_api_selects_json_body_without_form_body(self) -> None:
        response = httpx.Response(
            200, json={"ok": True}, request=httpx.Request("POST", "https://kvm.invalid")
        )
        with patch.object(
            server.client, "request", new=AsyncMock(return_value=response)
        ) as request:
            await server.kvmd_api(
                "POST", "/api/example", data={"value": 1}, as_json=True
            )
        request.assert_awaited_once_with(
            "POST", "/api/example", query=None, json_body={"value": 1}, data=None
        )


class DragCleanupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.snap = patch.object(
            server, "_snap", new=AsyncMock(return_value=(_frame(320, 200), {}))
        )
        self.interference = patch.object(
            server.client, "interference_check", new=AsyncMock(return_value={})
        )
        self.snap.start()
        self.interference.start()

    def tearDown(self) -> None:
        self.interference.stop()
        self.snap.stop()

    async def test_normal_drag_releases_once_after_movement(self) -> None:
        move = AsyncMock()
        button = AsyncMock()
        with (
            patch.object(server.client, "mouse_move", new=move),
            patch.object(server.client, "mouse_button", new=button),
        ):
            result = await server.drag(1, 2, 9, 10, steps=2, settle_ms=0)

        self.assertTrue(result["ok"])
        self.assertEqual(
            button.await_args_list, [call("left", True), call("left", False)]
        )
        self.assertEqual(move.await_count, 3)

    async def test_movement_error_attempts_release_and_preserves_original_error(
        self,
    ) -> None:
        move = AsyncMock(side_effect=[None, RuntimeError("movement failed")])
        button = AsyncMock(side_effect=[None, OSError("release failed")])
        with (
            patch.object(server.client, "mouse_move", new=move),
            patch.object(server.client, "mouse_button", new=button),
        ):
            with self.assertRaisesRegex(RuntimeError, "movement failed"):
                await server.drag(1, 2, 9, 10, steps=2, settle_ms=0)

        self.assertEqual(
            button.await_args_list, [call("left", True), call("left", False)]
        )
        self.assertEqual(move.await_count, 2)

    async def test_cancellation_after_press_attempts_release(self) -> None:
        move = AsyncMock(side_effect=[None, asyncio.CancelledError()])
        button = AsyncMock()
        with (
            patch.object(server.client, "mouse_move", new=move),
            patch.object(server.client, "mouse_button", new=button),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await server.drag(1, 2, 9, 10, steps=2, settle_ms=0)

        self.assertEqual(
            button.await_args_list, [call("left", True), call("left", False)]
        )

    async def test_anyio_cancellation_is_shielded_until_release_yields_and_finishes(
        self,
    ) -> None:
        events: list[str] = []
        movement_count = 0

        async def move(x: float, y: float) -> None:
            nonlocal movement_count
            movement_count += 1
            if movement_count == 2:
                scope.cancel()
                await anyio.sleep(0)

        async def button(_button: str, pressed: bool) -> None:
            events.append(f"start:{pressed}")
            await anyio.sleep(0)
            events.append(f"done:{pressed}")

        with anyio.CancelScope() as scope:
            with (
                patch.object(server.client, "mouse_move", new=move),
                patch.object(server.client, "mouse_button", new=button),
            ):
                await server.drag(1, 2, 9, 10, steps=2, settle_ms=0)

        self.assertTrue(scope.cancel_called)
        self.assertEqual(
            events, ["start:True", "done:True", "start:False", "done:False"]
        )

    async def test_anyio_cancellation_during_release_propagates_after_cleanup(
        self,
    ) -> None:
        events: list[str] = []

        async def button(_button: str, pressed: bool) -> None:
            events.append(f"start:{pressed}")
            await anyio.sleep(0)
            if not pressed:
                scope.cancel()
                await anyio.sleep(0)
            events.append(f"done:{pressed}")

        results: list[dict] = []
        with anyio.CancelScope() as scope:
            with (
                patch.object(server.client, "mouse_move", new=AsyncMock()),
                patch.object(server.client, "mouse_button", new=button),
            ):
                results.append(await server.drag(1, 2, 9, 10, steps=1, settle_ms=0))

        self.assertTrue(scope.cancel_called)
        self.assertEqual(results, [])
        self.assertEqual(
            events, ["start:True", "done:True", "start:False", "done:False"]
        )

    async def test_release_cleanup_has_a_finite_deadline(self) -> None:
        states: list[bool] = []

        async def button(_button: str, pressed: bool) -> None:
            states.append(pressed)
            if not pressed:
                await anyio.sleep_forever()

        with (
            patch.object(server.client, "mouse_move", new=AsyncMock()),
            patch.object(server.client, "mouse_button", new=button),
            patch.object(server, "_DRAG_RELEASE_TIMEOUT_S", 0.001),
        ):
            with self.assertRaisesRegex(TimeoutError, "drag release request timed out"):
                await server.drag(1, 2, 9, 10, steps=1, settle_ms=0)

        self.assertEqual(states, [True, False])

    async def test_ambiguous_press_attempts_release_without_replaying_press(
        self,
    ) -> None:
        move = AsyncMock()
        button = AsyncMock(
            side_effect=[
                kvmd.GlkvmError("press timed out", category="timeout"),
                OSError("release failed"),
            ]
        )
        with (
            patch.object(server.client, "mouse_move", new=move),
            patch.object(server.client, "mouse_button", new=button),
        ):
            with self.assertRaisesRegex(kvmd.GlkvmError, "press timed out"):
                await server.drag(1, 2, 9, 10, steps=2, settle_ms=0)

        self.assertEqual(
            button.await_args_list, [call("left", True), call("left", False)]
        )
        move.assert_awaited_once_with(1, 2)


if __name__ == "__main__":
    unittest.main()
