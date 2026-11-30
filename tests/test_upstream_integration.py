from __future__ import annotations

import json
import unittest
from unittest.mock import AsyncMock, patch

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


if __name__ == "__main__":
    unittest.main()
