# glkvm-mcp

This is the [ShoGinn fork](https://github.com/ShoGinn/glkvm-mcp) of
[GlassOnTin/glkvm-mcp](https://github.com/GlassOnTin/glkvm-mcp). The original
implementation and hardware calibration come from upstream. Fork changes add
bounded text observations, authentication recovery, input reliability, and
local quality checks. On 2026-11-30, this fork selectively adapted screen
inspection, active-display calibration, and read-only video status work from
upstream commits [`39ab476`](https://github.com/GlassOnTin/glkvm-mcp/commit/39ab47617ebe69301b001d5b073cba3eb7fdee58)
and [`ca11a6f`](https://github.com/GlassOnTin/glkvm-mcp/commit/ca11a6f814c412fe3236b13569b5cc4cc604d15b),
with fork-specific safety and output limits. See [fork stewardship](docs/FORK.md), the
[changelog](CHANGELOG.md), [contributing](CONTRIBUTING.md), and
[security guidance](SECURITY.md).

The repository includes a Dependabot config for weekly uv and GitHub Actions
updates on Monday at 09:00 Eastern. It groups minor and patch updates and caps
open pull requests at five per ecosystem. This config starts working after it is
merged to the default branch and Dependabot version updates are enabled in the
GitHub fork's settings. Updates require review and CI; automatic merging is not
enabled. Dependabot updates dependencies only and does not synchronize source
from upstream.

MCP server for the GLKVM KVM session: accurate mouse, complete keyboard, OCR element tree, human-interference detection. It drives a GL.iNet GLKVM (PiKVM kvmd fork) over its HTTPS API, with no agent installed on the target; the main control path uses USB HID and HDMI capture; optional MSD tools also expose USB storage.

Upstream reports building and verifying against a GL.iNet RM10 running kvmd 4.82 (GL fork). Other models and firmware versions require their own validation. Stock upstream PiKVM is untested: the shared request driver retries a GET once after authentication recovery for a 401 or the GL fork's stale-token 403 response and falls back to screen-motion probing when `/api/hid/inactivity` 404s, these compatibility paths have not been verified against stock kvmd.

## Requirements

- Python 3.14+ with uv
- A GLKVM device reachable over HTTPS, and its web UI password
- OCR runs locally with rapidocr-onnxruntime on CPU. OCR text and tool results go to your MCP client; `screenshot` returns image content to that client.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `GLKVM_HOST` | `glkvm.lan` | Device hostname |
| `GLKVM_USER` | `admin` | Web UI user |
| `GLKVM_PASSWORD` | unset | Web UI password, required |
| `GLKVM_BASE` | `https://<GLKVM_HOST>` | Full base URL override |
| `GLKVM_KEYMAP` | unset/empty | Optional native GLKVM keymap name (for example, `en-us`); empty uses the device default |
| `GLKVM_ALLOW_MSD` | unset | Set to `1`/`true`/`yes` to enable the `msd_*` tools |
| `GLKVM_ARTIFACT_DIR` | `~/.local/share/glkvm-mcp/artifacts` | Private local directory for frames explicitly saved by `observe_screen` |

## Installation and startup

Clone the fork and install the locked dependencies:

```sh
git clone https://github.com/ShoGinn/glkvm-mcp.git
cd glkvm-mcp
uv sync --locked
```

Provide `GLKVM_PASSWORD` through your MCP host's secret/environment mechanism.
For a local launch with that variable already exported:

```sh
uv run --frozen python -m glkvm_mcp.server
```

The server uses stdio. Configure the host to launch from the checkout; if its
working directory is elsewhere, use uv's `--directory` option with the absolute
checkout path. The following Claude Code `.mcp.json` example inherits the password
from the launching environment (do not commit credentials):

```json
{
  "mcpServers": {
    "glkvm": {
      "command": "uv",
      "args": ["run", "--directory", "/absolute/path/to/glkvm-mcp", "--frozen", "python", "-m", "glkvm_mcp.server"]
    }
  }
}
```

The configuration variables above are read at startup, except the MSD opt-in
and artifact directory, which are checked when those tools are called.

## Codex integration

Install the fork and its locked dependencies using
[installation and startup](#installation-and-startup) first. Codex launches
this server as a local stdio process; it does not need an HTTP MCP URL or a
separately running server.

From the fork checkout, run `command -v uv` and `pwd` to find the absolute
executable and checkout paths. Add the following to your user-level
`~/.codex/config.toml`, replacing the paths and device hostname. If a `glkvm`
entry already exists, update it rather than adding duplicate TOML tables.

```toml
[mcp_servers.glkvm]
command = "/absolute/path/to/uv"
args = ["run", "--frozen", "python", "-m", "glkvm_mcp.server"]
cwd = "/absolute/path/to/glkvm-mcp"
env_vars = ["GLKVM_PASSWORD"]
startup_timeout_sec = 30
tool_timeout_sec = 600

[mcp_servers.glkvm.env]
GLKVM_HOST = "glkvm.lan"
GLKVM_USER = "admin"
# Optional: choose a native keymap that matches the target OS layout.
# GLKVM_KEYMAP = "en-us"
```

Use absolute paths so startup does not depend on the desktop app's `PATH` or
the current Codex project's working directory. The longer tool timeout allows
for the server's bounded typing phase plus preflight and observation; Codex's
default tool timeout is 60 seconds.

`env_vars` forwards `GLKVM_PASSWORD` from the environment of the Codex process.
Supply it through your secret manager or shell environment before launching
Codex. A later export in another terminal does not update an already-running
desktop app's environment.

If environment forwarding is unavailable for your desktop launch, remove the
`env_vars` line and add this entry inside the existing
`[mcp_servers.glkvm.env]` table in your private user configuration:

```toml
GLKVM_PASSWORD = "<device-password>"
```

This alternative stores the password locally in plaintext. Keep that user
configuration private and out of version control; never put the real password
in a repository's `.codex/config.toml` or `.mcp.json`. TOML `env` values are
literal strings, so use `env_vars` for forwarding rather than writing
`"$GLKVM_PASSWORD"` as the value.

Restart Codex or reconnect its GLKVM MCP connection after setup or a server
update. Check registration with:

```sh
codex mcp list
```

That checks configuration, not device connectivity. In Codex, first ask for
`video_state`, then a fresh `observe_screen(max_lines=10)` observation. Confirm
the expected target before using keyboard or mouse tools. The fork exposes
`observe_screen` and `refresh_auth`; if those tools are missing, check the
configured `cwd`, Git branch, and MCP connection before sending input.

After pulling updates into that checkout, run `uv sync --locked` there and
reconnect the MCP server. An existing connection can retain the previously
loaded code and tool list. For more client options, see the
[official Codex MCP configuration guide](https://developers.openai.com/codex/mcp#configure-with-configtoml).

## Tools

Screen:

- `screenshot` - fresh JPEG plus compact metadata and structured content. The
  default `max_width=1920` returns 1080p captures at 1:1; larger captures are
  scaled. The metadata reports source resolution, actual encoded image size,
  scale, crop origin, active desktop bounds, and frame hash. Optional
  `region=[x,y,width,height]` crops in full-screen target pixels. A nonpositive
  `max_width` keeps the native image size; tiny positive values retain at least
  one pixel in each output dimension.
- `observe_screen` - fresh capture summarized as bounded OCR text, with native-pixel boxes, confidence estimates, capture receipt time, frame hash, and OCR cache metadata; it returns one JSON text block and no image/resource blocks. `line_selection="bottom"` selects the last screen lines for terminal prompts. `save_frame=true` stores a unique read-only PNG locally and returns its absolute path, byte count, hash, and provenance.
- `screen_elements` - defaults to the existing OCR tree and image; optional `mode="lines"|"text"|"find"|"diff"` returns compact OCR, and `region=[x,y,width,height]` crops OCR while preserving full-screen coordinates. Text output is capped at 100 lines and 32,768 serialized characters. Included images default to a 1920-pixel maximum width and report actual image dimensions, scale, and crop origin.
- `snapshot_info` - fresh display resolution, active desktop bounds, and frame hash to test freshness
- `video_state` - read HDMI signal, source resolution, and capture rate

Input (coordinates are target-screen pixels):

- `click_at`, `click_text`, `move_mouse`, `mouse_relative`, `drag`, `scroll`;
  `click_text` also supports `near=[x,y]`, a named `anchor`, `dx`/`dy` offsets,
  and `clicks=1..3`. Alternative OCR matches include their bounding boxes.
- `key`, `key_combo`, `type_text` - keys are KeyboardEvent.code names, so
  `MetaLeft` opens the target's Start menu; `key` can repeat taps 1–50 times
  (down/up actions allow only one); `type_text` forwards UTF-8 text to kvmd's
  printer by default, supports `echo_text=false` to omit the typed value from
  its result, and optionally taps Enter with `press_enter=true` after typing
  completes.
- Set `GLKVM_KEYMAP` to a native keymap name advertised by the device, such as
  `en-us` or `en-gb`, to pass it to kvmd's text printer on every chunk. The
  configured name is checked against `/api/hid/keymaps` before input. With the
  variable unset or empty, the printer uses the device default. When a keymap
  is configured, an unsupported name, failed capability lookup, offline
  keyboard, unknown CapsLock state, or reported CapsLock-on state rejects the
  request before input; there is no silent fallback. The configured keymap
  must match the target OS layout; the MCP does not detect that layout. kvmd
  owns key translation and modifier sequencing. This MCP does not verify what
  appeared on screen. Its printer may normalize or
  drop unsupported characters and does not guarantee arbitrary Unicode
  rendering. Keyboard state is kvmd's last reported state and may not reflect
  a concurrent physical change.
- Text printing always requests native `slow=true` pacing. Published GLKVM
  firmware uses a fixed 30 ms event interval in this mode and ignores the
  `delay` parameter. For implementations that honor it, the requested event
  delay is at least 30 ms, even when `delay_ms=0`. The timing budget accounts
  conservatively for modifier changes and composed characters; large requests
  can reach the 300-second budget before the 9,000-character ceiling.
- `click_at`, `click_text`, `scroll`, `key`, `key_combo`, and `type_text` accept `inspect_after="lines"|"text"|"diff"|"tree"` or `return_screenshot=true` to include a fresh post-action observation in the same call. When a follow-up capture fails, the result says the input completed and should not be repeated without checking the target. Cropped screenshots include their full-screen pixel origin.
- `drag` makes one bounded, cancellation-shielded release request after the
  press has succeeded or has an uncertain outcome, including when a later
  movement is interrupted. `key_tap` uses the same bounded cleanup pattern
  after a successful or ambiguous key press. A failed network cleanup cannot
  guarantee that the physical input was released.
- `key_combo` attempts one bounded, cancellation-shielded release for each
  attempted key press, in reverse order, including an ambiguous press failure.
  Empty or whitespace-containing key names are rejected before HID input; an
  empty chord remains a no-op. If a chord result is uncertain, inspect the
  target and keyboard state before retrying the full chord.
- Repeated key taps and `click_text` clicks stop on the first failure and report completed inputs plus the uncertain current input; inspect the target before retrying. If typing completes but the optional Enter tap is uncertain, the result identifies the completed text separately and advises retrying Enter alone if needed.

State and safety:

- `human_activity` - warns when input the tool did not produce is happening (keyboard/mouse inactivity counter, or screen motion as fallback). A structured 404 from `/api/hid/inactivity` is cached for the current authenticated session; the tool then uses screen motion without repeatedly probing the missing endpoint. A forced login clears this capability cache.
- `refresh_auth` - forces a new KVM login and returns only success or a sanitized failure category
- `kvmd_api` - raw GET/POST passthrough for anything the driver does not wrap; use `as_json=true` for endpoints that require a JSON request body

`observe_screen` always requests a new KVM frame, even when its OCR result is
reused for identical pixels. `line_selection="top"` is the default. Selecting
`"bottom"` keeps the last lines in screen reading order, while returned lines
remain top-to-bottom. Truncation counts include lines outside that selected
window. Its UTC capture time is the local server's receipt
time: kvmd does not provide a device capture timestamp or verified physical
target identity. OCR confidence is an estimate, and low-confidence text may be
wrong. `max_lines` and `max_chars` bound the returned OCR payload and report any
truncation. Saved PNGs use unique names, a private directory, and read-only file
permissions; they remain local to the MCP server host. `echo_text=false` only
omits typed text from the tool result. MCP clients or server logs may still
record the input argument, so `type_text` is not a secret-safe channel. An
existing artifact directory must already be owner-only and writable; saving
refuses a permissive directory without changing its permissions.

Capture and authentication failures from `observe_screen` and `refresh_auth`
include a failure stage, category, and HTTP status when known. They omit
exception text, response bodies, URLs, and credentials. Authentication and
individual normal HTTP operations have 30-second deadlines and 5-second
connect/pool timeouts. Typing is limited to 9,000 characters and allows up to
300 seconds after preflight and authentication; individual print chunks are
bounded to 120 seconds. Delay
values are limited to 0–100 ms, and oversized or over-budget requests are
rejected before input starts. Explicit keymap selection adds read-only
capability and keyboard-state preflight requests. Optional Enter and post-action
observation run as separate operations; no aggregate deadline covers preflight,
authentication, typing, Enter, and observation together. A timed-out `type_text`
request returns `status="uncertain"` because kvmd may have received some or all
of the input. Input requests are never automatically retried; inspect the
target before trying again.

Python 3.14 is pinned in `.python-version` for local development. The package
requires Python 3.14 or later. The current locked ONNX Runtime dependency has
no Python 3.15 wheel, so CI selects Python 3.14. Lint, type checks, and the
offline unittest suite run on Ubuntu. The test job explicitly selects and
asserts the Python version.
Sync and run the checks locally with:

```sh
uv sync --locked
uv run --frozen ruff check .
uv run --frozen ruff format --check .
uv run --frozen ty check glkvm_mcp
uv run --frozen python -m unittest discover -s tests -v
```

After updating this checkout or its dependencies, restart the configured MCP
host and check a fresh observation before using HID tools. This confirms the
MCP connection and visible output but does not prove which physical target is
connected.

File transfer (opt-in via `GLKVM_ALLOW_MSD=1`, see below):

- `msd_state`, `msd_push_files`, `msd_pull_files`, `msd_connect`, `msd_disconnect`, `msd_remove_image`

The `msd_*` tools use the KVM's emulated USB mass-storage drive: push wraps files in a FAT image and attaches it as a USB disk on the target; pull streams the image back after the target writes files to it. They are disabled by default because attaching USB storage is visible to the target (and to any EDP/security tooling on it). HID actions also affect the target and may be observed or audited. Keep MSD off unless the target owner authorizes removable storage. This flag gates only the named `msd_*` wrappers; `kvmd_api` can still POST directly to `/api/msd`, so it is not a security boundary.

## Accuracy notes

Absolute mouse mapping is recalibrated from a fresh frame before absolute-coordinate input. It detects symmetric black side bars and maps the HID range across the remaining active width. Uniformly dark frames, very wide margins, and ambiguous/asymmetric bars use the full frame width; dark or low-contrast layouts can therefore need visual verification. The detector is a heuristic, not a universal calibration guarantee. OCR boxes are pixel-accurate for line boxes and a few pixels for word boxes.

The upstream README reports live verification of keyboard (keys, combos, Unicode typing over `/api/hid/print`), mouse absolute/relative/wheel/drag, caps-lock LED echo probe, snapshot, OCR tree, MSD push/pull byte-exact roundtrip. Upstream lists these as not exercised live: `msd_connect`/`msd_disconnect` attach/detach (deliberately - it injects a USB-drive event into the session in use), horizontal wheel direction, and `human_activity` against a genuinely concurrent human operator.

FastMCP in-memory protocol tests mock KVM/OCR behavior and reject unexpected HTTP
requests. The separate OCR runtime smoke test runs the bundled models on a
deterministic blank frame to exercise native dependencies without a device,
network access, or model downloads. These checks do not establish fresh hardware
verification. For each hardware check, record the commit, model, firmware,
resolution, tools exercised, and outcome. No console actions are needed to run
the offline checks above.

## Troubleshooting

- Authentication failure: check the host and user, ensure the password reaches
  the server environment, then use `refresh_auth`. Never share tokens or raw
  response bodies in an issue.
- Failed capture: discard the previous observation for action planning. Obtain
  a successful fresh observation before sending input.
- Uncertain typing result: inspect the screen before retrying; text may already
  have reached the target.
- Artifact save failure: use a directory owned by the server user with owner-only
  access and write permission. The tool refuses an existing permissive directory.
- Dependency or tool mismatch: run `uv sync --locked`, restart the MCP host, and
  obtain a fresh observation. Confirm it launches the intended checkout.

See [SECURITY.md](SECURITY.md) for TLS, token-cache, and data-handling limitations.

## License

AGPL-3.0-or-later, see `LICENSE`.
