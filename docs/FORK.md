# Fork stewardship

This fork is maintained at <https://github.com/ShoGinn/glkvm-mcp> and derives
from <https://github.com/GlassOnTin/glkvm-mcp>. Preserve upstream authorship,
commit history, copyright notices, and the AGPL-3.0-or-later license. The
upstream baseline for the existing fork changes is commit
`5428b80` (2026-10-06); this records provenance, not a claim that upstream has
no newer commits.

## Scope and upstream contributions

Keep this a focused GLKVM MCP implementation. Prefer small, independently
reviewable fixes that upstream can adopt without personal agent configurations,
customer details, credentials, or environment-specific policy. Report problems
introduced by this fork to its maintainer first (fork issues are currently
disabled; use a pull request for a proposed fix or an established contact channel). Before proposing a general fix
upstream, check its current code, contribution guidance, and existing issues or
pull requests; explain the reproducible problem and offer a minimal patch with
validation. Record any upstream issue or pull request in the changelog once it
actually exists. A local patch is not an upstream submission or acceptance.

This fork selectively adapted observation and geometry work from upstream
commits `39ab476` and `ca11a6f` on 2026-11-30. The imported behavior includes
regional/compact OCR, post-action observations, screen-derived active bounds,
read-only video status, and JSON request bodies. This follow-up also adapts the
1,920-pixel screenshot default and screen metadata from `39ab476` while
preserving the fork's image-plus-JSON response and bounded text-only
`observe_screen` contract. These commits are not merged as complete upstream
changes: automatic EDID actions, jiggler controls, hand-maintained alternate
keyboard-layout translation, and scrollback reading remain outside this
integration.
This follow-up also adapts the key-repeat, repeated `click_text`, alternative
match-box, and optional Enter-after-typing patterns present in the inspected
upstream source at `39ab476`, while preserving strict fork-side bounds, Unicode
typing, echo suppression, and uncertainty reporting. It does not claim upstream
acceptance or hardware verification.
The optional `GLKVM_KEYMAP` path uses GLKVM's native keyboard API: it checks the
configured name against `GET /api/hid/keymaps` and passes it as the `keymap`
parameter to `POST /api/hid/print`. Before typing, it also requires the
reported keyboard to be online with CapsLock off. kvmd owns character mapping
and modifier sequencing; this MCP forwards UTF-8 and does not verify rendered
text or guarantee arbitrary Unicode. The online and LED fields are the last
reported state, with no freshness guarantee. See the
[GLKVM HID API source](https://github.com/gl-inet/glkvm/blob/main/kvmd/apps/kvmd/api/hid.py#L165-L194).
This is a selective API adaptation, not an upstream submission or hardware
verification.
The upstream baseline for the fork's original changes remains `5428b80`.

Dependabot is configured for weekly uv dependency and GitHub Actions updates.
On this GitHub fork, the configuration takes effect only after merge to the
default branch and enabling version updates in repository settings. It groups
minor and patch updates, opens at most five pull requests per ecosystem, and
does not auto-merge. This updates dependencies only; it is not source
synchronization from upstream.

## Updating from upstream

Remote names are local conventions. This checkout currently uses `origin` for
GlassOnTin and `shoginn` for ShoGinn; clones of the fork normally use `origin`
for ShoGinn instead. Run `git remote -v` before fetching or pushing. Do not
rename existing remotes or push to upstream as part of a routine sync.

For a clone of the fork with no `upstream` remote yet:

```sh
git remote add upstream https://github.com/GlassOnTin/glkvm-mcp.git
git fetch upstream
```

On a feature branch, compare the fetched upstream tip with the fork baseline
and review every incoming change. Merge the intended upstream revision through
a pull request; avoid rewriting published fork history or force-pushing shared
branches. Resolve conflicts explicitly, run the offline checks in
[CONTRIBUTING.md](../CONTRIBUTING.md), and document changed behavior and the new
baseline. Hardware-facing changes also need a separately authorized, bounded
live check with recorded firmware and results before being called live-verified.

## Release and review checklist

- Use a feature branch and an independent review; never commit directly to main.
- Update user-facing docs and the changelog with changes and relevant dates.
- Preserve attribution and license notices. When distributing modified source,
  include prominent modification notices and dates. When distributing binaries,
  provide the corresponding source as required by the license. If a modified
  version supports remote network interaction, prominently offer those users
  access to its corresponding source as required by AGPL section 13. See the
  exact obligations in [LICENSE](../LICENSE).
- Run locked dependency installation and the CI checks; distinguish mock tests
  from actual device validation. Review dependency and workflow updates too.
- Publish source matching the released revision, including its lockfile and
  build/run instructions; identify the revision and any unverified behavior.
- Keep fork version numbers and upstream release claims distinct. Do not imply
  upstream endorsement or acceptance of fork changes.

There is no automatic upstream synchronization or release publication workflow
in this repository. Check upstream during maintenance and before a release.
