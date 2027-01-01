# Experimental agent privacy preview

**Release on hold.** This is a restricted prototype. It lacks feature parity
and assumes trusted local software. Use synthetic fixtures only.

A grant alone cannot classify an app as ordinary. The trusted local operator
must separately classify exactly one bundle in `agent-app.policy` under the
instance state directory (normally `.state`). The only accepted file format is
one UTF-8 line such as `ordinary org.example.canvas`. Any other record, including
`protected org.example.private`, a missing file or conflicting records, denies
all apps. Removing the file blocks subsequent calls. There is no built-in
sensitive-app catalog. Misclassifying an app here and granting it access can
still expose it. Keep the policy and launch environment outside model control.

For an approved fictional app, set
**both** process environment variables when starting the selected SideTap
process. For example, a fictional drawing app could use
`SIDETAP_AGENT_APP=org.example.canvas` and `SIDETAP_AGENT_MODE=read`.
Do not put these in a shared launcher or persistent machine settings.
No agent tool can grant permission. Stop the process to revoke the grant.
Restart without either setting to deny access again.

* **read** allows current_app (bundle only), ocr, find_text and the pre-imported
  ui_tree. Only Next, Back, Cancel, Done, Close, Previous, OK and Continue
  survive as labels. The tree retains structure and matching coordinates.
  Free text, values and extra attributes are omitted even in full mode.
* **control** additionally allows tap, tap_text, swipe and long_press.
  These can have real effects, including sending or switching apps.
  STOP still applies. A failed check after a gesture cannot undo it.
  Inspect the viewer before retrying.
* Other phone tools including screenshots, clipboard, typing, launch, messaging
  and unlock stay blocked even with consent. No pixel capture or fallback
  runs for a blocked screenshot. Batch errors omit cached screens and details.

The grant covers one exact bundle in one process. Every other app is protected.
Unknown foreground, malformed trees and recognizable secret or keyboard screens
block screen reads and gestures. The policy uses fresh WDA snapshots, bypassing
the human cache. A read normally adds two foreground checks. A coordinate
gesture adds four foreground checks and one tree fetch. This can be slow.
WDA provides no atomic check-and-act. Transient overlays, missing accessibility
metadata and app changes between requests can escape detection. The marker
list is conservative and incomplete. Keep sensitive apps out of scope.

## Trust boundary

Use only the restricted MCP interface for an untrusted model. The debug console
and pre-imported stdin bindings use the same policy. Python stdin itself executes
arbitrary local code. Direct library imports, the operating system, WDA, viewer
HTTP endpoints for human control, screenshot cache, MJPEG stream and local photo
picker remain trusted local resources with raw access. Keep models away from
these resources and from process configuration. This patch provides no sandbox.

## Workflow evidence and release gates

With a fictional canvas already in drawing mode, a batch drew a triangle with
three specified strokes, tapped Done by label and verified Close. The mock
checked all endpoints and the state change. A variant requiring selection of
Pencil by label stopped before any gesture. No raw-text fallback was used.

| Synthetic MCP batch | Main c0aa079 | Draft 38cfccd | With separate policy |
| --- | --- | --- | --- |
| Drawing mode ready | completed, 8 requests | completed, 34 | completed, 34 |
| Must select Pencil | completed, 12 requests | blocked, 6 | blocked, 6 |

The ready case took median 1.31, 2.09 and 2.52 ms respectively over ten local
runs after one warm-up, with fresh fixture state. Mock transport has no device
latency. The request count matters more than the Python timings. No device
performance or general usability claim follows from this fixed layout.

1. Review app classification ownership and revocation independently. Test
   ambiguous identity, overlay changes and concurrent local control before
   considering wider access.
2. Prototype a reviewed per-app command for selecting a drawing tool. Require
   a unique verified control and expected state transition. Return a fixed
   status only. Test missing, duplicate, renamed and sensitive controls. Keep
   unrestricted text, pixels and sends unavailable.
3. Require both drawing variants to pass with no private fixture data in
   output or logs. Recheck STOP, approval, transitions, photo transfers and
   request costs. Require independent review before any rollout.

Stop agent processes before rollback. Removing the policy or grants keeps
access blocked. Reverting the whole draft restores unrestricted tools.
