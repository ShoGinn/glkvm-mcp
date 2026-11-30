from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, call, patch

import anyio
import httpx

from glkvm_mcp import kvmd
from glkvm_mcp.kvmd import GlkvmClient, GlkvmError, InputOutcomeUnknown


class ClientReliabilityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.layout_patch = patch.object(kvmd, "KEYBOARD_LAYOUT", "")
        self.layout_patch.start()
        self.client = GlkvmClient()
        self.client.login = AsyncMock(return_value="opaque-token")
        self.requests: list[httpx.Request] = []

    async def asyncTearDown(self) -> None:
        if self.client._http is not None:
            await self.client._http.aclose()
        self.layout_patch.stop()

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

    async def _capture_layout_events(
        self, text: str, layout: str, caps_lock: bool
    ) -> list[tuple[str, str]]:
        events: list[tuple[str, str]] = []

        async def key_down(key: str) -> None:
            events.append(("down", key))

        async def key_up(key: str) -> None:
            events.append(("up", key))

        async def key_tap(key: str, hold_s: float = 0.03) -> None:
            events.append(("tap", key))

        with (
            patch.object(kvmd, "KEYBOARD_LAYOUT", layout),
            patch.object(
                self.client,
                "get_json",
                new=AsyncMock(
                    return_value={
                        "ok": True,
                        "result": {
                            "keyboard": {
                                "online": True,
                                "leds": {"caps": caps_lock},
                            }
                        },
                    }
                ),
            ),
            patch.object(self.client, "key_down", new=key_down),
            patch.object(self.client, "key_up", new=key_up),
            patch.object(self.client, "key_tap", new=key_tap),
        ):
            await self.client.type_text(text, delay=0)
        return events

    async def test_layout_mode_maps_us_uk_punctuation_and_coalesces_shift(self) -> None:
        us_events = await self._capture_layout_events('"@~', "us", False)
        self.assertEqual(
            us_events,
            [
                ("down", "ShiftLeft"),
                ("tap", "Quote"),
                ("tap", "Digit2"),
                ("tap", "Backquote"),
                ("up", "ShiftLeft"),
            ],
        )

        uk_events = await self._capture_layout_events('"@£¬', "uk", False)
        self.assertEqual(
            uk_events,
            [
                ("down", "ShiftLeft"),
                ("tap", "Digit2"),
                ("tap", "Quote"),
                ("tap", "Digit3"),
                ("tap", "Backquote"),
                ("up", "ShiftLeft"),
            ],
        )

    async def test_layout_mode_accepts_printable_ascii_tab_and_newline(self) -> None:
        text = "".join(chr(code) for code in range(32, 127)) + "\t\n"
        for layout in ("us", "uk"):
            with self.subTest(layout=layout):
                events = await self._capture_layout_events(text, layout, False)
                self.assertEqual(sum(kind == "tap" for kind, _key in events), len(text))

    async def test_layout_mode_accounts_for_caps_lock_without_toggling_it(self) -> None:
        caps_off = await self._capture_layout_events("aA", "us", False)
        self.assertEqual(
            caps_off,
            [
                ("tap", "KeyA"),
                ("down", "ShiftLeft"),
                ("tap", "KeyA"),
                ("up", "ShiftLeft"),
            ],
        )
        caps_on = await self._capture_layout_events("aA", "us", True)
        self.assertEqual(
            caps_on,
            [
                ("down", "ShiftLeft"),
                ("tap", "KeyA"),
                ("up", "ShiftLeft"),
                ("tap", "KeyA"),
            ],
        )

    async def test_layout_preflight_rejects_invalid_config_empty_text_and_unicode(
        self,
    ) -> None:
        with patch.object(kvmd, "KEYBOARD_LAYOUT", "invalid"):
            with self.assertRaises(GlkvmError) as caught:
                await self.client.type_text("", delay=0)
            self.assertEqual(caught.exception.category, "validation")

        for invalid_text in ("a☺", "a\ud800"):
            with self.subTest(text=repr(invalid_text)):
                with patch.object(kvmd, "KEYBOARD_LAYOUT", "us"):
                    with self.assertRaises(GlkvmError) as caught:
                        await self.client.type_text(invalid_text, delay=0)
                self.assertEqual(caught.exception.category, "validation")

        with patch.object(kvmd, "KEYBOARD_LAYOUT", "us"):
            with self.assertRaises(GlkvmError) as caught:
                await self.client.type_text("a" * 9_000, delay=0)
        self.assertEqual(caught.exception.category, "validation")
        with patch.object(kvmd, "KEYBOARD_LAYOUT", "us"):
            with self.assertRaises(GlkvmError) as caught:
                await self.client.type_text("a" * 3_000, delay=0)
        self.assertEqual(caught.exception.category, "validation")
        self.client.login.assert_not_awaited()
        self.assertEqual(self.requests, [])

    async def test_layout_mode_requires_boolean_caps_state_before_key_events(
        self,
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": {
                        "keyboard": {
                            "online": True,
                            "leds": {"caps": "false"},
                        }
                    },
                },
                request=request,
            )

        self.use_transport(handler)
        with patch.object(kvmd, "KEYBOARD_LAYOUT", "us"):
            with self.assertRaises(GlkvmError) as caught:
                await self.client.type_text("a", delay=0)

        self.assertEqual(caught.exception.category, "validation")
        self.assertEqual([r.url.path for r in self.requests], ["/api/hid"])

        for keyboard in (
            {"online": False, "leds": {"caps": False}},
            {"online": True, "leds": {}},
        ):
            with self.subTest(keyboard=keyboard):
                key_down = AsyncMock()
                with (
                    patch.object(kvmd, "KEYBOARD_LAYOUT", "us"),
                    patch.object(
                        self.client,
                        "get_json",
                        new=AsyncMock(
                            return_value={"ok": True, "result": {"keyboard": keyboard}}
                        ),
                    ),
                    patch.object(self.client, "key_down", new=key_down),
                ):
                    with self.assertRaises(GlkvmError) as malformed:
                        await self.client.type_text("a", delay=0)
                self.assertEqual(malformed.exception.category, "validation")
                key_down.assert_not_awaited()

    async def test_layout_caps_read_preserves_sanitized_auth_category_and_status(
        self,
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return httpx.Response(401, text="private response body", request=request)

        self.use_transport(handler)
        with patch.object(kvmd, "KEYBOARD_LAYOUT", "us"):
            with self.assertRaises(GlkvmError) as caught:
                await self.client.type_text("a", delay=0)

        self.assertEqual(caught.exception.category, "authentication")
        self.assertEqual(caught.exception.status_code, 401)
        self.assertNotIn("private response body", str(caught.exception))
        # Idempotent GETs may refresh once after a stale-auth response.
        self.assertEqual(
            [request.url.path for request in self.requests], ["/api/hid", "/api/hid"]
        )

    async def test_missing_hid_state_is_rejected_with_status_before_key_input(
        self,
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return httpx.Response(404, text="private response body", request=request)

        self.use_transport(handler)
        with patch.object(kvmd, "KEYBOARD_LAYOUT", "us"):
            with self.assertRaises(GlkvmError) as caught:
                await self.client.type_text("a", delay=0)

        self.assertEqual(caught.exception.category, "validation")
        self.assertEqual(caught.exception.status_code, 404)
        self.assertNotIn("private response body", str(caught.exception))
        self.assertEqual(len(self.requests), 1)

    async def test_layout_mode_wraps_mid_input_failure_and_releases_shift_once(
        self,
    ) -> None:
        key_down = AsyncMock()
        key_up = AsyncMock(side_effect=OSError("private release failure"))
        key_tap = AsyncMock(
            side_effect=GlkvmError("private input failure", category="network")
        )
        with (
            patch.object(kvmd, "KEYBOARD_LAYOUT", "us"),
            patch.object(
                self.client,
                "get_json",
                new=AsyncMock(
                    return_value={
                        "ok": True,
                        "result": {
                            "keyboard": {"online": True, "leds": {"caps": False}}
                        },
                    }
                ),
            ),
            patch.object(self.client, "key_down", new=key_down),
            patch.object(self.client, "key_up", new=key_up),
            patch.object(self.client, "key_tap", new=key_tap),
        ):
            with self.assertRaises(InputOutcomeUnknown) as caught:
                await self.client.type_text("A", delay=0)

        self.assertEqual(caught.exception.category, "network")
        key_down.assert_awaited_once_with("ShiftLeft")
        key_tap.assert_awaited_once_with(
            "KeyA", hold_s=kvmd._TYPE_TEXT_LAYOUT_CHAR_HOLD_S
        )
        key_up.assert_awaited_once_with("ShiftLeft")

    async def test_layout_mode_releases_ambiguous_shift_press_and_preserves_cancellation(
        self,
    ) -> None:
        key_down = AsyncMock(side_effect=GlkvmError("ambiguous Shift press"))
        key_up = AsyncMock()
        key_tap = AsyncMock()
        with (
            patch.object(kvmd, "KEYBOARD_LAYOUT", "us"),
            patch.object(
                self.client,
                "get_json",
                new=AsyncMock(
                    return_value={
                        "ok": True,
                        "result": {
                            "keyboard": {"online": True, "leds": {"caps": False}}
                        },
                    }
                ),
            ),
            patch.object(self.client, "key_down", new=key_down),
            patch.object(self.client, "key_up", new=key_up),
            patch.object(self.client, "key_tap", new=key_tap),
        ):
            with self.assertRaises(InputOutcomeUnknown):
                await self.client.type_text("A", delay=0)

        key_down.assert_awaited_once_with("ShiftLeft")
        key_up.assert_awaited_once_with("ShiftLeft")
        key_tap.assert_not_awaited()

        key_down = AsyncMock()
        key_up = AsyncMock()
        key_tap = AsyncMock(side_effect=asyncio.CancelledError())
        with (
            patch.object(kvmd, "KEYBOARD_LAYOUT", "us"),
            patch.object(
                self.client,
                "get_json",
                new=AsyncMock(
                    return_value={
                        "ok": True,
                        "result": {
                            "keyboard": {"online": True, "leds": {"caps": False}}
                        },
                    }
                ),
            ),
            patch.object(self.client, "key_down", new=key_down),
            patch.object(self.client, "key_up", new=key_up),
            patch.object(self.client, "key_tap", new=key_tap),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await self.client.type_text("A", delay=0)
        key_up.assert_awaited_once_with("ShiftLeft")

    async def test_layout_cleanup_propagates_cancellation_and_keeps_prior_failure(
        self,
    ) -> None:
        for input_failure in (
            None,
            GlkvmError("private key failure", category="network"),
        ):
            with self.subTest(input_failure=input_failure is not None):
                events: list[str] = []
                event_log = events
                key_failure = input_failure
                scope_ref: list[anyio.CancelScope] = []

                async def key_down(_key: str, _events=event_log) -> None:
                    _events.append("shift-down")

                async def key_tap(
                    _key: str,
                    hold_s: float = 0.03,
                    _events=event_log,
                    _failure=key_failure,
                ) -> None:
                    if _failure is not None:
                        _events.append("key-failed")
                        raise _failure
                    _events.append("key-tapped")

                async def key_up(
                    _key: str, _events=event_log, _scope_ref=scope_ref
                ) -> None:
                    _events.append("shift-release-started")
                    _scope_ref[0].cancel()
                    await anyio.sleep(0)
                    _events.append("shift-release-finished")

                with (
                    patch.object(kvmd, "KEYBOARD_LAYOUT", "us"),
                    patch.object(
                        self.client,
                        "get_json",
                        new=AsyncMock(
                            return_value={
                                "ok": True,
                                "result": {
                                    "keyboard": {
                                        "online": True,
                                        "leds": {"caps": False},
                                    }
                                },
                            }
                        ),
                    ),
                    patch.object(self.client, "key_down", new=key_down),
                    patch.object(self.client, "key_up", new=key_up),
                    patch.object(self.client, "key_tap", new=key_tap),
                ):
                    with anyio.CancelScope() as scope:
                        scope_ref.append(scope)
                        if input_failure is None:
                            with self.assertRaises(asyncio.CancelledError):
                                await self.client.type_text("A", delay=0)
                        else:
                            with self.assertRaises(InputOutcomeUnknown) as caught:
                                await self.client.type_text("A", delay=0)
                            self.assertEqual(caught.exception.category, "network")
                            self.assertIs(caught.exception.__cause__, input_failure)

                self.assertTrue(scope.cancel_called)
                self.assertEqual(
                    events[-2:],
                    ["shift-release-started", "shift-release-finished"],
                )

    async def test_layout_cleanup_propagates_non_exception_baseexception(self) -> None:
        class AbortSignal(BaseException):
            pass

        abort = AbortSignal()
        key_up = AsyncMock()
        with (
            patch.object(kvmd, "KEYBOARD_LAYOUT", "us"),
            patch.object(
                self.client,
                "get_json",
                new=AsyncMock(
                    return_value={
                        "ok": True,
                        "result": {
                            "keyboard": {"online": True, "leds": {"caps": False}}
                        },
                    }
                ),
            ),
            patch.object(self.client, "key_down", new=AsyncMock()),
            patch.object(self.client, "key_up", new=key_up),
            patch.object(self.client, "key_tap", new=AsyncMock(side_effect=abort)),
        ):
            with self.assertRaises(AbortSignal) as caught:
                await self.client.type_text("A", delay=0)

        self.assertIs(caught.exception, abort)
        key_up.assert_awaited_once_with("ShiftLeft")

    async def test_legacy_printer_remains_default_when_layout_is_empty(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return httpx.Response(200, json={"ok": True}, request=request)

        self.use_transport(handler)
        with patch.object(kvmd, "KEYBOARD_LAYOUT", ""):
            await self.client.type_text("hé£", delay=0)

        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0].url.path, "/api/hid/print")
        self.assertEqual(self.requests[0].content, "hé£".encode())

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
