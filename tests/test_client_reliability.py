from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, call, patch

import anyio
import httpx

from glkvm_mcp import kvmd
from glkvm_mcp.kvmd import GlkvmClient, GlkvmError, InputOutcomeUnknown


class ClientReliabilityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.client = GlkvmClient()
        self.client.login = AsyncMock(return_value="opaque-token")
        self.requests: list[httpx.Request] = []

    async def asyncTearDown(self) -> None:
        if self.client._http is not None:
            await self.client._http.aclose()

    def use_transport(self, handler) -> None:
        self.client._http = httpx.AsyncClient(
            base_url="https://kvm.invalid",
            transport=httpx.MockTransport(handler),
        )

    async def test_auth_rejection_does_not_replay_posted_input(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return httpx.Response(401, text="private response body", request=request)

        self.use_transport(handler)
        with self.assertRaises(GlkvmError) as caught:
            await self.client.request(
                "POST",
                "/api/hid/print",
                raw_content=b"sensitive target text",
            )

        self.assertEqual(len(self.requests), 1)
        self.assertEqual(caught.exception.category, "authentication")
        self.assertEqual(caught.exception.status_code, 401)
        self.assertNotIn("private response body", str(caught.exception))
        self.assertNotIn("sensitive target text", str(caught.exception))

    async def test_stale_auth_retry_is_limited_to_get(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            if len(self.requests) == 1:
                return httpx.Response(401, request=request)
            return httpx.Response(200, json={"ok": True}, request=request)

        self.use_transport(handler)
        response = await self.client.request("GET", "/api/hid")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(
            self.client.login.await_args_list, [call(), call(force=True), call()]
        )

    async def test_inactivity_404_is_cached_for_the_session(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return httpx.Response(404, request=request)

        self.use_transport(handler)
        self.client.motion_probe = AsyncMock(
            return_value={"span_s": 1.0, "diffs": [0.0]}
        )

        await self.client.interference_check()
        await self.client.interference_check()

        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0].url.path, "/api/hid/inactivity")
        self.assertIs(self.client._inactivity_supported, False)
        self.assertEqual(self.client.motion_probe.await_count, 2)

    async def test_non_404_inactivity_failures_are_not_cached(self) -> None:
        for status_code in (401, 403, 500):
            with self.subTest(status_code=status_code):
                if self.client._http is not None:
                    await self.client._http.aclose()
                self.requests.clear()
                self.client._inactivity_supported = None

                def handler(
                    request: httpx.Request, response_code: int = status_code
                ) -> httpx.Response:
                    self.requests.append(request)
                    return httpx.Response(response_code, request=request)

                self.use_transport(handler)
                self.client.motion_probe = AsyncMock(
                    return_value={"span_s": 1.0, "diffs": [0.0]}
                )
                await self.client.interference_check()
                first_count = len(self.requests)
                await self.client.interference_check()

                self.assertIsNone(self.client._inactivity_supported)
                self.assertGreater(len(self.requests), first_count)

    async def test_inactivity_timeout_is_not_cached(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            raise httpx.ReadTimeout("temporary timeout", request=request)

        self.use_transport(handler)
        self.client.motion_probe = AsyncMock(
            return_value={"span_s": 1.0, "diffs": [0.0]}
        )

        await self.client.interference_check()
        await self.client.interference_check()

        self.assertEqual(len(self.requests), 2)
        self.assertIsNone(self.client._inactivity_supported)

    async def test_forced_login_clears_cached_endpoint_capabilities(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"ok": True, "result": {"token": "t" * 40}},
                request=request,
            )

        self.use_transport(handler)
        self.client._inactivity_supported = False
        with (
            patch.object(kvmd, "PASSWORD", "test-password"),
            patch.object(self.client, "_save_token_file"),
        ):
            token = await GlkvmClient.login(self.client, force=True)

        self.assertEqual(token, "t" * 40)
        self.assertIsNone(self.client._inactivity_supported)

    async def test_type_text_timeout_is_uncertain_and_is_not_retried(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            raise httpx.ReadTimeout("sensitive transport details", request=request)

        self.use_transport(handler)
        with self.assertRaises(InputOutcomeUnknown) as caught:
            await self.client.type_text("sensitive target text", delay=0)

        self.assertEqual(len(self.requests), 1)
        self.assertEqual(caught.exception.category, "timeout")
        self.assertNotIn("sensitive target text", str(caught.exception))

    async def test_type_text_rejects_oversize_or_unbounded_work_before_login(
        self,
    ) -> None:
        invalid_requests = [
            ("x" * 9_001, 0.01),
            ("short", 0.101),
            ("x" * 9_000, 0.02),  # estimated serial work exceeds the 5-minute cap
        ]
        for text, delay in invalid_requests:
            with self.subTest(length=len(text), delay=delay):
                with self.assertRaises(GlkvmError) as caught:
                    await self.client.type_text(text, delay=delay)
                self.assertEqual(caught.exception.category, "validation")

        self.client.login.assert_not_awaited()
        self.assertEqual(self.requests, [])

    async def test_invalid_unicode_in_later_chunk_is_rejected_before_login(
        self,
    ) -> None:
        text = "a" * 900 + "\ud800"

        with self.assertRaises(GlkvmError) as caught:
            await self.client.type_text(text, delay=0.01)

        self.assertEqual(caught.exception.category, "validation")
        self.assertNotIn("\ud800", str(caught.exception))
        self.client.login.assert_not_awaited()
        self.assertEqual(self.requests, [])

    async def test_mouse_click_requires_both_coordinates_before_sending_input(
        self,
    ) -> None:
        with self.assertRaises(GlkvmError) as caught:
            await self.client.mouse_click(x=12, y=None)

        self.assertEqual(caught.exception.category, "validation")
        self.client.login.assert_not_awaited()
        self.assertEqual(self.requests, [])

    async def test_key_tap_releases_once_after_successful_press(self) -> None:
        key_down = AsyncMock()
        key_up = AsyncMock()
        with (
            patch.object(self.client, "key_down", new=key_down),
            patch.object(self.client, "key_up", new=key_up),
        ):
            await self.client.key_tap("KeyA", hold_s=0)

        key_down.assert_awaited_once_with("KeyA")
        key_up.assert_awaited_once_with("KeyA")

    async def test_key_tap_sends_one_press_and_one_release_over_mock_http(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return httpx.Response(200, json={"ok": True}, request=request)

        self.use_transport(handler)
        await self.client.key_tap("KeyA", hold_s=0)

        self.assertEqual(len(self.requests), 2)
        self.assertEqual(
            [request.url.params["state"] for request in self.requests], ["1", "0"]
        )
        self.assertTrue(
            all(
                request.url.path == "/api/hid/events/send_key"
                for request in self.requests
            )
        )

    async def test_ambiguous_http_press_gets_one_release_without_post_replay(
        self,
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            if len(self.requests) == 1:
                raise httpx.ReadTimeout("private timeout detail", request=request)
            return httpx.Response(200, json={"ok": True}, request=request)

        self.use_transport(handler)
        with self.assertRaises(GlkvmError) as caught:
            await self.client.key_tap("KeyA", hold_s=0)

        self.assertEqual(caught.exception.category, "timeout")
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(
            [request.url.params["state"] for request in self.requests], ["1", "0"]
        )

    async def test_key_tap_attempts_one_release_after_ambiguous_press_and_preserves_error(
        self,
    ) -> None:
        key_down = AsyncMock(side_effect=GlkvmError("press outcome unknown"))
        key_up = AsyncMock(side_effect=OSError("release unavailable"))
        with (
            patch.object(self.client, "key_down", new=key_down),
            patch.object(self.client, "key_up", new=key_up),
        ):
            with self.assertRaisesRegex(GlkvmError, "press outcome unknown"):
                await self.client.key_tap("KeyA", hold_s=0)

        key_down.assert_awaited_once_with("KeyA")
        key_up.assert_awaited_once_with("KeyA")

    async def test_key_tap_propagates_cancellation_after_shielded_release(self) -> None:
        events: list[str] = []

        async def key_down(_key: str) -> None:
            events.append("pressed")

        async def key_up(_key: str) -> None:
            events.append("release-started")
            await anyio.sleep(0)
            scope.cancel()
            await anyio.sleep(0)
            events.append("release-finished")

        with anyio.CancelScope() as scope:
            with (
                patch.object(self.client, "key_down", new=key_down),
                patch.object(self.client, "key_up", new=key_up),
            ):
                await self.client.key_tap("KeyA", hold_s=0)
                events.append("returned")

        self.assertTrue(scope.cancel_called)
        self.assertEqual(events, ["pressed", "release-started", "release-finished"])

    async def test_key_tap_preserves_press_error_if_cancelled_during_release(
        self,
    ) -> None:
        events: list[str] = []
        press_error = GlkvmError("press failed")

        async def key_down(_key: str) -> None:
            raise press_error

        async def key_up(_key: str) -> None:
            events.append("release-started")
            scope.cancel()
            await anyio.sleep(0)
            events.append("release-finished")

        observed: BaseException | None = None
        with anyio.CancelScope() as scope:
            with (
                patch.object(self.client, "key_down", new=key_down),
                patch.object(self.client, "key_up", new=key_up),
            ):
                try:
                    await self.client.key_tap("KeyA", hold_s=0)
                except GlkvmError as exc:
                    observed = exc

        self.assertTrue(scope.cancel_called)
        self.assertIs(observed, press_error)
        self.assertEqual(events, ["release-started", "release-finished"])

    async def test_key_tap_release_cleanup_has_a_finite_deadline(self) -> None:
        async def hang_release(_key: str) -> None:
            await anyio.sleep_forever()

        key_up = AsyncMock(side_effect=hang_release)
        with (
            patch.object(self.client, "key_down", new=AsyncMock()),
            patch.object(self.client, "key_up", new=key_up),
            patch.object(kvmd, "_KEY_RELEASE_TIMEOUT_S", 0.001),
        ):
            with self.assertRaisesRegex(TimeoutError, "key release request timed out"):
                await self.client.key_tap("KeyA", hold_s=0)

        key_up.assert_awaited_once_with("KeyA")


if __name__ == "__main__":
    unittest.main()
