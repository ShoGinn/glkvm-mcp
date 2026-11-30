from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, call, patch

import anyio
import httpx

from glkvm_mcp import kvmd
from glkvm_mcp.kvmd import GlkvmClient, GlkvmError, InputOutcomeUnknown


class ClientReliabilityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.keymap_patch = patch.object(kvmd, "KEYMAP", "")
        self.keymap_patch.start()
        self.client = GlkvmClient()
        self.client.login = AsyncMock(return_value="opaque-token")
        self.requests: list[httpx.Request] = []

    async def asyncTearDown(self) -> None:
        if self.client._http is not None:
            await self.client._http.aclose()
        self.keymap_patch.stop()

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

    async def test_native_keymap_is_selected_on_every_bounded_print_chunk(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            if request.url.path == "/api/hid/keymaps":
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "result": {"keymaps": {"available": ["en-us", "en-gb"]}},
                    },
                    request=request,
                )
            if request.url.path == "/api/hid":
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "result": {
                            "keyboard": {"online": True, "leds": {"caps": False}}
                        },
                    },
                    request=request,
                )
            return httpx.Response(200, json={"ok": True}, request=request)

        self.use_transport(handler)
        with patch.object(kvmd, "KEYMAP", "en-gb"):
            await self.client.type_text("é" * 800, delay=0)

        keymap_reads = [r for r in self.requests if r.url.path == "/api/hid/keymaps"]
        state_reads = [r for r in self.requests if r.url.path == "/api/hid"]
        prints = [r for r in self.requests if r.url.path == "/api/hid/print"]
        self.assertEqual(len(keymap_reads), 1)
        self.assertEqual(len(state_reads), 1)
        self.assertGreater(len(prints), 1)
        self.assertTrue(all(r.url.params["keymap"] == "en-gb" for r in prints))
        self.assertTrue(all(r.url.params["delay"] == "0.03" for r in prints))
        self.assertTrue(all(r.url.params["slow"] == "true" for r in prints))
        self.assertEqual(b"".join(r.content for r in prints), ("é" * 800).encode())
        for request in prints:
            characters = len(request.content.decode("utf-8"))
            self.assertLessEqual(characters, 900)
            timeout = request.extensions["timeout"]["read"]
            self.assertGreaterEqual(timeout, 5 + characters * 10 * 0.03)
            self.assertLessEqual(timeout, 120)

    async def test_unset_keymap_uses_default_printer_without_keymap_parameter(
        self,
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return httpx.Response(200, json={"ok": True}, request=request)

        self.use_transport(handler)
        with patch.object(kvmd, "KEYMAP", ""):
            await self.client.type_text("hé£", delay=0)

        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0].url.path, "/api/hid/print")
        self.assertNotIn("keymap", self.requests[0].url.params)
        self.assertEqual(self.requests[0].url.params["slow"], "true")
        self.assertEqual(self.requests[0].content, "hé£".encode())

    async def test_slow_print_budget_rejects_long_work_before_login(self) -> None:
        with self.assertRaises(GlkvmError) as caught:
            await self.client.type_text("x" * 1_000, delay=0)

        self.assertEqual(caught.exception.category, "validation")
        self.client.login.assert_not_awaited()
        self.assertEqual(self.requests, [])

    async def test_unsupported_or_malformed_native_keymap_is_rejected_before_input(
        self,
    ) -> None:
        responses = (
            {"ok": True, "result": {"keymaps": {"available": ["en-us"]}}},
            {"ok": True, "result": {"keymaps": {"available": "en-gb"}}},
            {"ok": True, "result": {"keymaps": {"available": ["en-us", 3]}}},
            {"ok": True, "result": {}},
        )
        for payload in responses:
            with self.subTest(payload=payload):
                self.requests.clear()
                if self.client._http is not None:
                    await self.client._http.aclose()

                def handler(request: httpx.Request, body=payload) -> httpx.Response:
                    self.requests.append(request)
                    return httpx.Response(200, json=body, request=request)

                self.use_transport(handler)
                with (
                    patch.object(kvmd, "KEYMAP", "en-gb"),
                    self.assertRaises(GlkvmError) as caught,
                ):
                    await self.client.type_text("hello", delay=0)

                self.assertEqual(caught.exception.category, "validation")
                self.assertEqual(
                    [r.url.path for r in self.requests], ["/api/hid/keymaps"]
                )

    async def test_native_keymap_preflight_errors_are_sanitized(self) -> None:
        for response in (
            httpx.Response(401, text="private auth body"),
            httpx.Response(200, text="private non-json body"),
        ):
            with self.subTest(status=response.status_code):
                self.requests.clear()
                if self.client._http is not None:
                    await self.client._http.aclose()

                def handler(request: httpx.Request, result=response) -> httpx.Response:
                    self.requests.append(request)
                    return httpx.Response(
                        result.status_code,
                        text=result.text,
                        request=request,
                    )

                self.use_transport(handler)
                with (
                    patch.object(kvmd, "KEYMAP", "en-gb"),
                    self.assertRaises(GlkvmError) as caught,
                ):
                    await self.client.type_text("hello", delay=0)

                expected_category = (
                    "authentication" if response.status_code == 401 else "internal"
                )
                self.assertEqual(caught.exception.category, expected_category)
                self.assertNotIn("private", str(caught.exception))
                self.assertTrue(all(r.method == "GET" for r in self.requests))
                self.assertFalse(
                    any(r.url.path == "/api/hid/print" for r in self.requests)
                )

    async def test_native_keymap_requires_online_keyboard_and_caps_lock_off(
        self,
    ) -> None:
        states = (
            {"online": False, "leds": {"caps": False}},
            {"online": True, "leds": {"caps": True}},
            {"online": True, "leds": {"caps": "false"}},
            {"online": True, "leds": {}},
        )
        for keyboard in states:
            with self.subTest(keyboard=keyboard):
                self.requests.clear()
                if self.client._http is not None:
                    await self.client._http.aclose()

                def handler(request: httpx.Request, value=keyboard) -> httpx.Response:
                    self.requests.append(request)
                    if request.url.path == "/api/hid/keymaps":
                        return httpx.Response(
                            200,
                            json={
                                "ok": True,
                                "result": {"keymaps": {"available": ["en-gb"]}},
                            },
                            request=request,
                        )
                    return httpx.Response(
                        200,
                        json={"ok": True, "result": {"keyboard": value}},
                        request=request,
                    )

                self.use_transport(handler)
                with (
                    patch.object(kvmd, "KEYMAP", "en-gb"),
                    self.assertRaises(GlkvmError) as caught,
                ):
                    await self.client.type_text("hé£🙂", delay=0)

                self.assertEqual(caught.exception.category, "validation")
                self.assertEqual(
                    [r.url.path for r in self.requests],
                    ["/api/hid/keymaps", "/api/hid"],
                )

    async def test_missing_or_malformed_keyboard_state_is_rejected(self) -> None:
        for response in (
            httpx.Response(404, text="private missing-state body"),
            httpx.Response(200, text="private non-json state body"),
        ):
            with self.subTest(status=response.status_code):
                self.requests.clear()
                if self.client._http is not None:
                    await self.client._http.aclose()

                def handler(
                    request: httpx.Request, state_response=response
                ) -> httpx.Response:
                    self.requests.append(request)
                    if request.url.path == "/api/hid/keymaps":
                        return httpx.Response(
                            200,
                            json={
                                "ok": True,
                                "result": {"keymaps": {"available": ["en-gb"]}},
                            },
                            request=request,
                        )
                    return httpx.Response(
                        state_response.status_code,
                        text=state_response.text,
                        request=request,
                    )

                self.use_transport(handler)
                with (
                    patch.object(kvmd, "KEYMAP", "en-gb"),
                    self.assertRaises(GlkvmError) as caught,
                ):
                    await self.client.type_text("hello", delay=0)

                self.assertEqual(caught.exception.category, "validation")
                self.assertNotIn("private", str(caught.exception))
                self.assertEqual(
                    [r.url.path for r in self.requests],
                    ["/api/hid/keymaps", "/api/hid"],
                )

    async def test_native_printer_timeout_after_partial_chunk_is_not_retried(
        self,
    ) -> None:
        print_count = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal print_count
            self.requests.append(request)
            if request.url.path == "/api/hid/keymaps":
                return httpx.Response(
                    200,
                    json={"ok": True, "result": {"keymaps": {"available": ["en-gb"]}}},
                    request=request,
                )
            if request.url.path == "/api/hid":
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "result": {
                            "keyboard": {"online": True, "leds": {"caps": False}}
                        },
                    },
                    request=request,
                )
            print_count += 1
            if print_count == 2:
                raise httpx.ReadTimeout("private print timeout", request=request)
            return httpx.Response(200, json={"ok": True}, request=request)

        self.use_transport(handler)
        with patch.object(kvmd, "KEYMAP", "en-gb"):
            with self.assertRaises(InputOutcomeUnknown) as caught:
                await self.client.type_text("x" * 800, delay=0)

        self.assertEqual(caught.exception.category, "timeout")
        self.assertEqual(print_count, 2)
        self.assertEqual(
            [r.url.path for r in self.requests],
            ["/api/hid/keymaps", "/api/hid", "/api/hid/print", "/api/hid/print"],
        )
        self.assertTrue(
            all(
                r.url.params.get("keymap") == "en-gb"
                for r in self.requests
                if r.url.path == "/api/hid/print"
            )
        )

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

    async def test_key_combo_releases_in_reverse_order_after_success(self) -> None:
        events: list[tuple[str, str]] = []

        async def key_down(key: str) -> None:
            events.append(("down", key))

        async def key_up(key: str) -> None:
            events.append(("up", key))

        with (
            patch.object(self.client, "key_down", new=key_down),
            patch.object(self.client, "key_up", new=key_up),
        ):
            await self.client.key_combo(["ControlLeft", "ShiftLeft", "KeyR"])

        self.assertEqual(
            events,
            [
                ("down", "ControlLeft"),
                ("down", "ShiftLeft"),
                ("down", "KeyR"),
                ("up", "KeyR"),
                ("up", "ShiftLeft"),
                ("up", "ControlLeft"),
            ],
        )

    async def test_key_combo_releases_ambiguous_second_press_without_replay(
        self,
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            if len(self.requests) == 2:
                raise httpx.ReadTimeout("private timeout detail", request=request)
            return httpx.Response(200, json={"ok": True}, request=request)

        self.use_transport(handler)
        with self.assertRaises(InputOutcomeUnknown) as caught:
            await self.client.key_combo(["ControlLeft", "KeyE"], hold_s=0)

        self.assertEqual(caught.exception.category, "timeout")
        self.assertEqual(
            [
                (request.url.params["key"], request.url.params["state"])
                for request in self.requests
            ],
            [
                ("ControlLeft", "1"),
                ("KeyE", "1"),
                ("KeyE", "0"),
                ("ControlLeft", "0"),
            ],
        )

    async def test_key_combo_release_failure_does_not_skip_other_releases(self) -> None:
        events: list[tuple[str, str]] = []

        async def key_down(key: str) -> None:
            events.append(("down", key))

        async def key_up(key: str) -> None:
            events.append(("up", key))
            if key == "KeyE":
                raise GlkvmError("release failed", category="network")

        with (
            patch.object(self.client, "key_down", new=key_down),
            patch.object(self.client, "key_up", new=key_up),
        ):
            with self.assertRaises(InputOutcomeUnknown) as caught:
                await self.client.key_combo(["ControlLeft", "KeyE"], hold_s=0)

        self.assertEqual(caught.exception.category, "network")
        self.assertEqual(
            events,
            [
                ("down", "ControlLeft"),
                ("down", "KeyE"),
                ("up", "KeyE"),
                ("up", "ControlLeft"),
            ],
        )

    async def test_key_combo_propagates_cleanup_control_flow_signal(self) -> None:
        cleanup_signal = KeyboardInterrupt("cleanup interrupted")
        events: list[tuple[str, str]] = []

        async def key_down(key: str) -> None:
            events.append(("down", key))

        async def key_up(key: str) -> None:
            events.append(("up", key))
            if key == "KeyE":
                raise cleanup_signal

        with (
            patch.object(self.client, "key_down", new=key_down),
            patch.object(self.client, "key_up", new=key_up),
        ):
            with self.assertRaises(KeyboardInterrupt) as caught:
                await self.client.key_combo(["ControlLeft", "KeyE"], hold_s=0)

        self.assertIs(caught.exception, cleanup_signal)
        self.assertEqual(
            events,
            [
                ("down", "ControlLeft"),
                ("down", "KeyE"),
                ("up", "KeyE"),
                ("up", "ControlLeft"),
            ],
        )

    async def test_key_combo_cleanup_signal_outranks_earlier_release_error(
        self,
    ) -> None:
        cleanup_signal = SystemExit("cleanup control flow")
        events: list[tuple[str, str]] = []

        async def key_down(key: str) -> None:
            events.append(("down", key))

        async def key_up(key: str) -> None:
            events.append(("up", key))
            if key == "KeyE":
                raise OSError("ordinary release error")
            if key == "ShiftLeft":
                raise cleanup_signal

        with (
            patch.object(self.client, "key_down", new=key_down),
            patch.object(self.client, "key_up", new=key_up),
        ):
            with self.assertRaises(SystemExit) as caught:
                await self.client.key_combo(
                    ["ControlLeft", "ShiftLeft", "KeyE"], hold_s=0
                )

        self.assertIs(caught.exception, cleanup_signal)
        self.assertEqual(
            events,
            [
                ("down", "ControlLeft"),
                ("down", "ShiftLeft"),
                ("down", "KeyE"),
                ("up", "KeyE"),
                ("up", "ShiftLeft"),
                ("up", "ControlLeft"),
            ],
        )

    async def test_key_combo_cleanup_signal_outranks_later_timeout(self) -> None:
        cleanup_signal = GeneratorExit("cleanup control flow")
        events: list[tuple[str, str]] = []

        async def key_down(key: str) -> None:
            events.append(("down", key))

        async def key_up(key: str) -> None:
            events.append(("up", key))
            if key == "KeyE":
                raise cleanup_signal
            if key == "ShiftLeft":
                await anyio.sleep_forever()

        with (
            patch.object(self.client, "key_down", new=key_down),
            patch.object(self.client, "key_up", new=key_up),
            patch.object(kvmd, "_KEY_RELEASE_TIMEOUT_S", 0.03),
        ):
            with self.assertRaises(GeneratorExit) as caught:
                await self.client.key_combo(
                    ["ControlLeft", "ShiftLeft", "KeyE"], hold_s=0
                )

        self.assertIs(caught.exception, cleanup_signal)
        self.assertEqual(
            events,
            [
                ("down", "ControlLeft"),
                ("down", "ShiftLeft"),
                ("down", "KeyE"),
                ("up", "KeyE"),
                ("up", "ShiftLeft"),
            ],
        )

    async def test_key_combo_rejects_malformed_names_before_hid(self) -> None:
        key_down = AsyncMock()
        key_up = AsyncMock()
        with (
            patch.object(self.client, "key_down", new=key_down),
            patch.object(self.client, "key_up", new=key_up),
        ):
            with self.assertRaises(GlkvmError) as caught:
                await self.client.key_combo(["ControlLeft", "Key R"])

        self.assertEqual(caught.exception.category, "validation")
        key_down.assert_not_awaited()
        key_up.assert_not_awaited()

    async def test_key_combo_propagates_cancellation_after_press_cleanup(self) -> None:
        events: list[tuple[str, str]] = []

        async def key_down(key: str) -> None:
            events.append(("down", key))
            if key == "KeyE":
                scope.cancel()
                await anyio.sleep(0)

        async def key_up(key: str) -> None:
            events.append(("up", key))

        with anyio.CancelScope() as scope:
            with (
                patch.object(self.client, "key_down", new=key_down),
                patch.object(self.client, "key_up", new=key_up),
            ):
                await self.client.key_combo(["ControlLeft", "KeyE"], hold_s=0)

        self.assertTrue(scope.cancel_called)
        self.assertEqual(
            events,
            [
                ("down", "ControlLeft"),
                ("down", "KeyE"),
                ("up", "KeyE"),
                ("up", "ControlLeft"),
            ],
        )

    async def test_key_combo_propagates_cancellation_arriving_during_cleanup(
        self,
    ) -> None:
        events: list[tuple[str, str]] = []

        async def key_down(key: str) -> None:
            events.append(("down", key))

        async def key_up(key: str) -> None:
            events.append(("up", key))
            if key == "KeyE":
                scope.cancel()
            await anyio.sleep(0)

        with anyio.CancelScope() as scope:
            with (
                patch.object(self.client, "key_down", new=key_down),
                patch.object(self.client, "key_up", new=key_up),
            ):
                await self.client.key_combo(["ControlLeft", "KeyE"], hold_s=0)

        self.assertTrue(scope.cancel_called)
        self.assertEqual(
            events,
            [
                ("down", "ControlLeft"),
                ("down", "KeyE"),
                ("up", "KeyE"),
                ("up", "ControlLeft"),
            ],
        )

    async def test_key_combo_preserves_press_failure_over_cleanup_signal_and_cancel(
        self,
    ) -> None:
        press_error = GlkvmError("press failed", category="network")
        events: list[tuple[str, str]] = []

        async def key_down(key: str) -> None:
            events.append(("down", key))
            if key == "KeyE":
                raise press_error

        async def key_up(key: str) -> None:
            events.append(("up", key))
            if key == "KeyE":
                scope.cancel()
                raise SystemExit("cleanup control flow")

        observed: InputOutcomeUnknown | None = None
        with anyio.CancelScope() as scope:
            with (
                patch.object(self.client, "key_down", new=key_down),
                patch.object(self.client, "key_up", new=key_up),
            ):
                try:
                    await self.client.key_combo(["ControlLeft", "KeyE"], hold_s=0)
                except InputOutcomeUnknown as exc:
                    observed = exc

        self.assertTrue(scope.cancel_called)
        self.assertIsNotNone(observed)
        self.assertEqual(observed.category, "network")
        self.assertEqual(
            events,
            [
                ("down", "ControlLeft"),
                ("down", "KeyE"),
                ("up", "KeyE"),
                ("up", "ControlLeft"),
            ],
        )

    async def test_key_combo_cleanup_uses_one_finite_deadline(self) -> None:
        async def slow_release(_key: str) -> None:
            await anyio.sleep(0.01)
            raise GlkvmError("release unavailable", category="network")

        key_up = AsyncMock(side_effect=slow_release)
        started = anyio.current_time()
        with (
            patch.object(self.client, "key_down", new=AsyncMock()),
            patch.object(self.client, "key_up", new=key_up),
            patch.object(kvmd, "_KEY_RELEASE_TIMEOUT_S", 0.02),
        ):
            with self.assertRaises(InputOutcomeUnknown) as caught:
                await self.client.key_combo(
                    ["ControlLeft", "ShiftLeft", "KeyE"], hold_s=0
                )

        self.assertEqual(caught.exception.category, "timeout")
        self.assertLess(anyio.current_time() - started, 0.15)
        self.assertLess(key_up.await_count, 3)


if __name__ == "__main__":
    unittest.main()
