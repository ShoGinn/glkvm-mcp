# Changelog

This file records modifications in the ShoGinn fork. Version numbers describe
fork package metadata; they do not imply an upstream release or acceptance.
Original authorship and history remain in Git. See [fork stewardship](docs/FORK.md).

## Unreleased

### 2026-11-30 — Codex integration setup

- Document Codex's stdio configuration, absolute launch paths, password
  forwarding and private-config alternative, timeouts, and read-only connection
  checks. Explain reconnecting after checkout or dependency updates.

### 2026-11-30 — reliable native print pacing

- Request kvmd's native slow-print mode and a minimum 30 ms event delay.
  Size print chunks and total request budgets for paced key and modifier
  events, rejecting over-budget requests before input.
- A bounded kvmd 4.82 diagnostic in a disposable Windows text editor dropped
  characters at the default native pace; a separate 24-character slow-mode
  request rendered exactly. Automated tests verify the integrated request
  flags and budgets; this is not broad hardware qualification.

### 2026-11-30 — bounded key-combo cleanup

- Make `key_combo` attempt one reverse-order release for every attempted press,
  including a press with an ambiguous result. Cleanup has one total bounded,
  cancellation-shielded deadline and continues after individual release errors
  while time remains. A failed or incomplete cleanup reports an uncertain
  shortcut outcome and advises inspecting the target and keyboard before
  retrying the full chord.
- Reject empty or whitespace-containing key names before HID input; keep an empty
  chord as a no-op. Preserve the existing key sequence, default hold, and
  post-action observation behavior. No hardware verification is claimed.

### 2026-11-30 — native GLKVM keymap selection for typing

- Add optional `GLKVM_KEYMAP` selection using kvmd's advertised keymap list and
  native `/api/hid/print` keymap parameter. Unset or empty preserves the device
  default. Before input, require the configured name to be advertised and the
  keyboard to be online with reported CapsLock off; failed or unavailable
  preflight rejects without fallback. The native API is documented in
  [GLKVM's HID API](https://github.com/gl-inet/glkvm/blob/main/kvmd/apps/kvmd/api/hid.py#L165-L194).
- Forward UTF-8 text to kvmd without local layout tables or key-event planning.
  kvmd may normalize or drop unsupported characters; the MCP does not verify
  rendered text or guarantee arbitrary Unicode. No hardware verification or
  upstream acceptance is claimed.

### 2026-11-30 — bounded input conveniences

- Add strict 1..50 tap repetition for `key`; down/up actions accept only one.
  Repeated tap and `click_text` failures stop immediately and report completed
  inputs plus the uncertain current input. `click_text` supports 1..3 clicks
  and returns bounding boxes for alternative OCR matches. Selectively adapt
  these input conveniences from upstream commit `39ab476`, with fork-side
  validation and outcome reporting.
- Add optional `press_enter` to `type_text`, defaulting to false. Enter is sent
  only after typing completes; an uncertain Enter result reports the completed
  text separately and advises against replaying it. Existing typing limits and
  echo suppression remain in effect.
- Make `key_tap` attempt one bounded, cancellation-shielded release after a
  successful or ambiguous press. Preserve the press failure if cleanup also
  fails, and deliver cancellation after cleanup on the successful path.
- Validate convenience counts before HID dispatch and preserve action-completed
  results when post-action observation fails. No live KVM verification is
  claimed.

### 2026-11-30 — screen metadata and input cleanup reliability

- Default standalone screenshots and OCR images to a 1920-pixel maximum width;
  include the JPEG and compact text/structured metadata for source resolution,
  actual encoded dimensions, scale, crop origin, active desktop bounds, and frame
  hash. Continue the selective screenshot/coordinate adaptation from upstream
  commit `39ab476`. Report fresh active bounds from `snapshot_info` and retain
  full-screen coordinates for regional crops.
- Cache `/api/hid/inactivity` as unsupported only after a structured 404, skip
  repeat probes for that authenticated session, and clear the capability cache
  after forced authentication. Other failures continue to use the motion
  fallback without marking the endpoint unsupported.
- Attempt one bounded, cancellation-shielded mouse-button release after a drag
  press request, even when a move or cancellation interrupts the drag. Preserve
  the original failure if cleanup also fails; a failed network cleanup does not
  establish physical release.
- Clarify MCP coordinate, compact observation, and post-action inspection
  guidance. No hardware verification is claimed.

### 2026-11-30 — protocol and runtime CI coverage

- Exercise tool schemas and JSON/image responses through FastMCP's in-memory
  client, with sentinel HTTP transport and mocked KVM/OCR behavior.
- Add an offline blank-frame OCR smoke test for the bundled models and native
  dependencies.
- Require Python 3.14 or later and run the offline unittests on Ubuntu
  with Python 3.14; keep lint/type checks on Ubuntu Python 3.14 behind the
  existing `checks` status gate. The current lock has no Python 3.15 ONNX Runtime
  wheel.

### 2026-11-30 — upstream inspection and calibration improvements

- Selectively adapt OCR modes, region cropping with full-screen coordinates,
  click anchors, and post-action inspection from upstream commits `39ab476`
  and `ca11a6f`; retain the fork's existing bounded `observe_screen` contract.
- Detect symmetric side bars from fresh frames for absolute mouse calibration;
  ambiguous dark frames and capped margins conservatively use full-frame width.
- Add read-only video status and JSON-body support to the raw API helper.
- Add weekly Dependabot configuration for uv and GitHub Actions with grouped
  minor/patch updates and no automatic merging. On GitHub forks, version updates
  must also be enabled in repository settings after this config reaches default.
- Bound inspection results and preserve the action-completed status when a
  follow-up observation fails. No hardware verification is claimed.

### 2026-10-22 — documentation and fork stewardship

- Identify upstream and fork provenance; document contribution, synchronization,
  review, licensing, and release responsibilities.
- Correct setup and data-flow guidance; document TLS, token-cache, raw API,
  artifact-retention, and MSD limitations.
- Separate inherited hardware claims from fork validation requirements.

## 0.1.1 — fork changes dated 2026-10-22

Merged into fork main as `01cc21c` (pull request #1), including development
commit `8a8c810`. No release tag is asserted here:

- Bound shared HTTP operations and typing work; do not automatically replay
  posted HID input after authentication rejection. Report uncertain typing
  outcomes and validate input before sending it.
- Improve observation diagnostics and add bottom-line OCR selection.
- Add locked uv development tooling, Python 3.14 pinning, and CI checks for Ruff,
  ty, and the offline unittest suite.

### Earlier fork changes — 2026-10-19

Recorded in commit `28d02ad`:

- Add bounded text-only `observe_screen`, fresh-capture provenance, OCR cache
  metadata, and optional private frame artifacts.
- Add `refresh_auth` and optional typing-result echo suppression.

## Upstream baseline — 2026-10-06

Commit `5428b80` from GlassOnTin/glkvm-mcp, package version 0.1.0: original
HTTPS GLKVM driver, screen/OCR tools, HID input, activity detection, raw API,
and opt-in mass-storage tools under AGPL-3.0-or-later. Hardware claims in the
README originate from this baseline and are not new fork validation.
