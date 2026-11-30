"""Every text-mode subprocess call must pin its decoding. No phone needed.

text=True alone decodes child output with the ANSI code page (cp1252 on most
Windows). go-ios prints UTF-8, so a Vietnamese app name ("\u0110" = C4 90) killed
subprocess's reader thread, left stdout None, and crashed `phone-harness up`
with AttributeError. Windows console tools print in the OEM code page, where a
localized tasklist line raised the same UnicodeDecodeError.

So every call passes encoding="utf-8" (correct for go-ios and openssl) and
errors="replace" (Windows tools only ever yield ASCII fields we parse).
"""

import ast
from pathlib import Path

SRC = Path(__file__).parents[1] / "src" / "phone_harness"


def _kwarg(call: ast.Call, name: str):
    for kw in call.keywords:
        if kw.arg == name and isinstance(kw.value, ast.Constant):
            return kw.value.value
    return None


def _text_mode_calls():
    for path in sorted(SRC.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("run", "Popen", "check_output")
                and (_kwarg(node, "text") is True or _kwarg(node, "universal_newlines") is True)
            ):
                yield f"{path.name}:{node.lineno}", node


def test_text_mode_subprocess_calls_pin_utf8_and_replace():
    offenders = [
        where
        for where, call in _text_mode_calls()
        if _kwarg(call, "encoding") != "utf-8" or _kwarg(call, "errors") != "replace"
    ]
    assert not offenders, (
        'text=True without encoding="utf-8", errors="replace": ' + ", ".join(offenders)
    )


def test_the_guard_actually_sees_calls():
    # A refactor that renamed the module dir would turn the guard into a no-op.
    assert sum(1 for _ in _text_mode_calls()) >= 10
