# Agent privacy preview

Only grant access to an ordinary app you trust. Open it by hand and set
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

Review on synthetic fixtures first. Reverting the commit restores the prior
unrestricted tools. Stop agent processes before rollback.
