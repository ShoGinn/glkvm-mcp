# Changelog

This file records modifications in the ShoGinn fork. Version numbers describe
fork package metadata; they do not imply an upstream release or acceptance.
Original authorship and history remain in Git. See [fork stewardship](docs/FORK.md).

## Unreleased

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
