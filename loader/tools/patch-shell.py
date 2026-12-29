#!/usr/bin/env python3
"""Patch the Eaglercraft 26.2 workspace checkout for the fiber-reset safety net.

Usage: patch-shell.py WORKSPACE_DIR

1. target_teavm_wasm_gc MainClass.java: add a static `eaglerFiberReset` method with
   @JSExport/@JSMethod. TeaVM exports it as `exports.eaglerFiberReset` (the same way
   the entry point's `main` is exported). It calls Fiber.resetAfterFailedRun().
2. target_teavm_wasm_gc/src/web/index.html (the page shell):
   - keep the FIRST fatal error in the crash journal (later traps used to overwrite it),
   - keep the first few uncaught errors / rejections in `firstErrors` / `firstRejections`
     (the log ring fills up with the same error when the game loop is broken),
   - call the exported fiber reset from the window error listener, so a JavaScript error
     that escaped the wasm game code cannot leave the game fiber stuck in its resume path.

Run it before "Build the standalone HTML". Running it twice is safe.
"""
import os
import sys

MAIN_CLASS = "target_teavm_wasm_gc/src/main/java/net/lax1dude/eaglercraft/v1_8/internal/wasm_gc_teavm/MainClass.java"
SHELL_HTML = "target_teavm_wasm_gc/src/web/index.html"

MAIN_OLD_IMPORT = "import org.teavm.jso.JSBody;\n"
MAIN_NEW_IMPORT = (
    "import org.teavm.jso.JSBody;\n"
    "import org.teavm.jso.JSExport;\n"
    "import org.teavm.jso.JSMethod;\n"
    "import org.teavm.runtime.Fiber;\n"
)

MAIN_OLD_ANCHOR = '\t@JSBody(script = "Error.stackTraceLimit = 1024;")\n'
MAIN_NEW_METHOD = (
    "\t/**\n"
    "\t * Called by the page when a JavaScript error escaped the game's WebAssembly code\n"
    "\t * (for example TeaVM's unwrapJavaObject on a null JS wrapper). Such an error skips\n"
    "\t * the fiber's own cleanup, so this puts the fiber back in a clean state.\n"
    "\t */\n"
    "\t@JSExport\n"
    "\t@JSMethod(\"eaglerFiberReset\")\n"
    "\tpublic static void eaglerFiberReset() {\n"
    "\t\tFiber.resetAfterFailedRun();\n"
    "\t}\n"
    "\n"
)

FATAL_OLD = """\t\t\t\tfunction fatal(kind, error) {
\t\t\t\t\tjournal.state = "fatal";
\t\t\t\t\tjournal.fatalKind = kind || "unknown";
\t\t\t\t\tjournal.error = "" + (error && (error.stack || error.message || error));
\t\t\t\t\tsave();
\t\t\t\t}
"""

FATAL_NEW = """\t\t\t\tfunction fatal(kind, error) {
\t\t\t\t\tvar text = "" + (error && (error.stack || error.message || error));
\t\t\t\t\tif (journal.state === "fatal") {
\t\t\t\t\t\t// Keep the first failure: later traps are usually just fallout from it.
\t\t\t\t\t\tjournal.fatalCount = (journal.fatalCount || 1) + 1;
\t\t\t\t\t\tjournal.laterFatals = journal.laterFatals || [];
\t\t\t\t\t\tif (journal.laterFatals.length < 4) {
\t\t\t\t\t\t\tjournal.laterFatals.push({ at: Date.now(), kind: kind || "unknown", error: text.slice(0, 4096) });
\t\t\t\t\t\t}
\t\t\t\t\t\tsave();
\t\t\t\t\t\treturn;
\t\t\t\t\t}
\t\t\t\t\tjournal.state = "fatal";
\t\t\t\t\tjournal.fatalKind = kind || "unknown";
\t\t\t\t\tjournal.error = text;
\t\t\t\t\tsave();
\t\t\t\t}
"""

LISTENERS_OLD = """\t\t\t\twindow.addEventListener("error", function (event) {
\t\t\t\t\t// Optional scripts can throw without stopping the game. Keep their
\t\t\t\t\t// diagnostics, but let explicit game/shell crash handlers mark failure.
\t\t\t\t\tvar error = event && event.error;
\t\t\t\t\tif (error && typeof WebAssembly !== "undefined"
\t\t\t\t\t\t\t&& error instanceof WebAssembly.RuntimeError) {
\t\t\t\t\t\tfatal("wasm-trap", error);
\t\t\t\t\t} else {
\t\t\t\t\t\tjournal.lastWindowError = "" + (error && (error.stack || error.message) || event && event.message || "Unknown error");
\t\t\t\t\t\tsave();
\t\t\t\t\t}
\t\t\t\t});
\t\t\t\twindow.addEventListener("unhandledrejection", function (event) {
\t\t\t\t\tvar reason = event && event.reason;
\t\t\t\t\tif (reason && /out of memory|allocation failed|memory access out of bounds/i.test(
\t\t\t\t\t\t"" + (reason.stack || reason.message || reason))) {
\t\t\t\t\t\tfatal("memory-pressure", reason);
\t\t\t\t\t}
\t\t\t\t});
"""

LISTENERS_NEW = """\t\t\t\tfunction noteWindowFailure(kind, error, event) {
\t\t\t\t\tvar text = "" + (error && (error.stack || error.message) || event && event.message || "Unknown error");
\t\t\t\t\tjournal.errorCount = (journal.errorCount || 0) + 1;
\t\t\t\t\tjournal.firstErrors = journal.firstErrors || [];
\t\t\t\t\tif (journal.firstErrors.length < 6) {
\t\t\t\t\t\t// The log ring fills up with the same error when the game is stuck, so keep
\t\t\t\t\t\t// the first errors in a place that later errors cannot push out.
\t\t\t\t\t\tjournal.firstErrors.push({
\t\t\t\t\t\t\tat: Date.now(),
\t\t\t\t\t\t\tkind: kind,
\t\t\t\t\t\t\tstage: journal.stage,
\t\t\t\t\t\t\ttext: text.length > 12000 ? text.slice(0, 12000) + "...[cut]" : text
\t\t\t\t\t\t});
\t\t\t\t\t\tsave();
\t\t\t\t\t}
\t\t\t\t\treturn text;
\t\t\t\t}
\t\t\t\tfunction tryResetGameFiber() {
\t\t\t\t\t// A JavaScript error that got out of a JS function called by the game skips the
\t\t\t\t\t// game's own cleanup. The game fiber then stays in its resume state and every
\t\t\t\t\t// later click, key and network message fails. The JS stack is empty here, so the
\t\t\t\t\t// fiber can be reset through the exported method. Does nothing if no fiber is stuck.
\t\t\t\t\ttry {
\t\t\t\t\t\tvar tv = window.__tv;
\t\t\t\t\t\tvar resetFiber = tv && tv.exports && tv.exports.eaglerFiberReset;
\t\t\t\t\t\tif (typeof resetFiber === "function" && window.__eaglerGameReady === true) {
\t\t\t\t\t\t\tresetFiber();
\t\t\t\t\t\t\tjournal.fiberResets = (journal.fiberResets || 0) + 1;
\t\t\t\t\t\t\tsave();
\t\t\t\t\t\t}
\t\t\t\t\t} catch (resetErr) {
\t\t\t\t\t\tjournal.fiberResetError = "" + (resetErr && (resetErr.stack || resetErr.message) || resetErr);
\t\t\t\t\t\tsave();
\t\t\t\t\t}
\t\t\t\t}
\t\t\t\twindow.addEventListener("error", function (event) {
\t\t\t\t\t// Optional scripts can throw without stopping the game. Keep their
\t\t\t\t\t// diagnostics, but let explicit game/shell crash handlers mark failure.
\t\t\t\t\tvar error = event && event.error;
\t\t\t\t\tvar isTrap = !!(error && typeof WebAssembly !== "undefined"
\t\t\t\t\t\t\t&& error instanceof WebAssembly.RuntimeError);
\t\t\t\t\tvar text = noteWindowFailure(isTrap ? "wasm-trap" : "error", error, event);
\t\t\t\t\tif (isTrap) {
\t\t\t\t\t\tfatal("wasm-trap", error);
\t\t\t\t\t} else {
\t\t\t\t\t\tjournal.lastWindowError = text;
\t\t\t\t\t\tsave();
\t\t\t\t\t}
\t\t\t\t\ttryResetGameFiber();
\t\t\t\t});
\t\t\t\twindow.addEventListener("unhandledrejection", function (event) {
\t\t\t\t\tvar reason = event && event.reason;
\t\t\t\t\tvar text = "" + (reason && (reason.stack || reason.message || reason));
\t\t\t\t\tjournal.rejectionCount = (journal.rejectionCount || 0) + 1;
\t\t\t\t\tjournal.firstRejections = journal.firstRejections || [];
\t\t\t\t\tif (journal.firstRejections.length < 6) {
\t\t\t\t\t\tjournal.firstRejections.push({ at: Date.now(), stage: journal.stage,
\t\t\t\t\t\t\ttext: text.length > 6000 ? text.slice(0, 6000) + "...[cut]" : text });
\t\t\t\t\t\tsave();
\t\t\t\t\t}
\t\t\t\t\tif (reason && /out of memory|allocation failed|memory access out of bounds/i.test(text)) {
\t\t\t\t\t\tfatal("memory-pressure", reason);
\t\t\t\t\t}
\t\t\t\t});
"""


def read(path):
    with open(path, encoding="utf-8", newline="") as f:
        return f.read().replace("\r\n", "\n")


def write(path, text):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def replace_once(text, old, new, label):
    count = text.count(old)
    if count != 1:
        raise SystemExit("[patch-shell] %s: expected 1 match, found %d" % (label, count))
    return text.replace(old, new)


def patch_main_class(workspace):
    path = os.path.join(workspace, MAIN_CLASS)
    text = read(path)
    if "eaglerFiberReset" in text:
        print("[patch-shell] MainClass.java already patched")
    else:
        text = replace_once(text, MAIN_OLD_IMPORT, MAIN_NEW_IMPORT, "MainClass imports")
        text = replace_once(text, MAIN_OLD_ANCHOR, MAIN_NEW_METHOD + MAIN_OLD_ANCHOR, "MainClass method")
        write(path, text)
        print("[patch-shell] MainClass.java patched")
    text = read(path)
    for needle in ("import org.teavm.jso.JSExport;", "import org.teavm.jso.JSMethod;",
                   "import org.teavm.runtime.Fiber;", '@JSMethod("eaglerFiberReset")',
                   "Fiber.resetAfterFailedRun();"):
        if needle not in text:
            raise SystemExit("[patch-shell] MainClass.java patch check failed: missing %r" % needle)


def patch_shell(workspace):
    path = os.path.join(workspace, SHELL_HTML)
    text = read(path)
    if "eaglerFiberReset" in text:
        print("[patch-shell] index.html already patched")
    else:
        text = replace_once(text, FATAL_OLD, FATAL_NEW, "index.html fatal()")
        text = replace_once(text, LISTENERS_OLD, LISTENERS_NEW, "index.html error listeners")
        write(path, text)
        print("[patch-shell] index.html patched")
    text = read(path)
    for needle in ("function noteWindowFailure(", "function tryResetGameFiber()",
                   "tv.exports.eaglerFiberReset", "journal.firstErrors", "journal.laterFatals"):
        if needle not in text:
            raise SystemExit("[patch-shell] index.html patch check failed: missing %r" % needle)


def main():
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    workspace = sys.argv[1]
    patch_main_class(workspace)
    patch_shell(workspace)
    print("[patch-shell] done")


if __name__ == "__main__":
    main()
