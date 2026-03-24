"""
freerouter.py — Locate freerouting and Java, then run a full DSN→SES→import
pipeline from within a KiCad plugin.

Reuses the freerouting KiCad plugin's JAR and Java detection logic without
importing from it directly (it may not be on sys.path).

Public API:
    find_jar()      — path to freerouting-*.jar or None
    find_java()     — path to java executable or None
    RouteDialog     — modal wx.Dialog that runs freerouting and imports SES
"""

from __future__ import annotations

import glob
import os
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import Callable, List, Optional

import pcbnew
import wx


# ---------------------------------------------------------------------------
# JAR / Java detection
# ---------------------------------------------------------------------------

def _kicad_plugin_dirs() -> List[str]:
    """Return the 3rdparty plugin directories for KiCad 9 and 10."""
    base = os.path.expanduser("~/Documents/KiCad")
    dirs = []
    for ver in ("10.0", "9.0"):
        d = os.path.join(base, ver, "3rdparty", "plugins",
                         "app_freerouting_kicad-plugin", "jar")
        if os.path.isdir(d):
            dirs.append(d)
    return dirs


def find_jar() -> Optional[str]:
    """Return the path to the newest freerouting JAR available, or None."""
    candidates: List[str] = []
    for jar_dir in _kicad_plugin_dirs():
        candidates.extend(glob.glob(os.path.join(jar_dir, "freerouting-*.jar")))

    if not candidates:
        return None

    # Pick the newest by version number embedded in filename
    def _ver_key(p: str):
        m = re.search(r"freerouting-([0-9.]+)\.jar", p)
        return tuple(int(x) for x in m.group(1).split(".")) if m else (0,)

    return sorted(candidates, key=_ver_key, reverse=True)[0]


def _java_version(java_exe: str) -> int:
    """Return the major Java version number, or 0 on failure."""
    try:
        out = subprocess.check_output(
            [java_exe, "-version"],
            stderr=subprocess.STDOUT,
            timeout=5,
        ).decode(errors="replace")
        m = re.search(r'"?(\d+)', out)
        return int(m.group(1)) if m else 0
    except Exception:
        return 0


def find_java(min_version: int = 21) -> Optional[str]:
    """
    Return a path to a Java executable with major version >= min_version,
    or None if none is found.

    Search order:
      1. Homebrew openjdk (macOS)
      2. $JAVA_HOME/bin/java
      3. 'java' on PATH
      4. Freerouting JRE in /tmp (downloaded by the freerouting plugin)
    """
    candidates = [
        "/opt/homebrew/opt/openjdk/bin/java",           # Homebrew macOS
        os.path.join(os.environ.get("JAVA_HOME", ""), "bin", "java"),
        "java",
    ]

    # Also check the temp JRE that the freerouting plugin may have downloaded
    tmp_jre = os.path.join("/tmp", "freerouting", "jre")
    if os.path.isdir(tmp_jre):
        for entry in sorted(os.listdir(tmp_jre), reverse=True):
            if entry.startswith("jdk-") and entry.endswith("-jre"):
                candidates.insert(0, os.path.join(tmp_jre, entry, "bin", "java"))

    for exe in candidates:
        if not exe:
            continue
        ver = _java_version(exe)
        if ver >= min_version:
            return exe

    return None


# ---------------------------------------------------------------------------
# Background thread
# ---------------------------------------------------------------------------

class _RouterThread(threading.Thread):
    """Runs freerouting in a subprocess; calls on_complete() when done."""

    def __init__(self, command: List[str], on_complete: Callable):
        super().__init__(daemon=True)
        self.command = command
        self.on_complete = on_complete
        self.process: Optional[subprocess.Popen] = None
        self.stdout: bytes = b""
        self.stderr: bytes = b""
        self.error: Optional[Exception] = None

    def run(self):
        try:
            self.process = subprocess.Popen(
                self.command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            self.stdout, self.stderr = self.process.communicate()
        except Exception as exc:
            self.error = exc
        finally:
            wx.CallAfter(self.on_complete)

    def terminate(self):
        if self.process:
            self.process.kill()

    @property
    def success(self) -> bool:
        return (self.process is not None
                and self.error is None
                and self.process.returncode == 0)


# ---------------------------------------------------------------------------
# Modal routing-in-progress dialog
# ---------------------------------------------------------------------------

class RouteDialog(wx.Dialog):
    """
    Modal dialog that:
      1. Writes the prioritised DSN to <board_dir>/freerouting.dsn
      2. Launches freerouting in a background thread
      3. Imports the SES back into KiCad when freerouting finishes
      4. Shows a Terminate button so the user can abort

    Args:
        parent       — parent window
        board        — live pcbnew.BOARD
        dsn_src_path — the prioritised DSN file to feed to freerouting
        java_path    — path to java executable
        jar_path     — path to freerouting JAR
    """

    _ID_TERMINATE = wx.NewId()
    _ID_DONE      = wx.NewId()

    def __init__(
        self,
        parent: wx.Window,
        board: pcbnew.BOARD,
        dsn_src_path: str,
        java_path: str,
        jar_path: str,
    ):
        super().__init__(
            parent,
            title="PedalForge — Routing",
            style=wx.CAPTION,
        )
        self._dsn_src = dsn_src_path

        board_path = board.GetFileName()
        board_dir = os.path.dirname(os.path.abspath(board_path)) if board_path else "/tmp"
        self._dsn_work = os.path.join(board_dir, "freerouting.dsn")
        self._ses_path = os.path.join(board_dir, "freerouting.ses")

        self._command = [java_path, "-jar", jar_path,
                         "-de", self._dsn_work,
                         "-do", self._ses_path,
                         "-host", "KiCad"]
        self._thread: Optional[_RouterThread] = None
        self._aborted = False
        self._router_ok = False   # set True only when router exits cleanly

        self._build_ui()

    # ------------------------------------------------------------------

    def _build_ui(self):
        sizer = wx.BoxSizer(wx.VERTICAL)

        self._status = wx.StaticText(
            self,
            label="Freerouting is running.\nClose the freerouting window when done,\nor press Terminate to abort.",
        )
        sizer.Add(self._status, 0, wx.ALL | wx.ALIGN_CENTER_HORIZONTAL, 16)

        self._gauge = wx.Gauge(self, range=100, size=wx.Size(300, 16),
                               style=wx.GA_HORIZONTAL | wx.GA_SMOOTH)
        self._gauge.Pulse()
        sizer.Add(self._gauge, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 16)

        btn = wx.Button(self, id=self._ID_TERMINATE, label="Terminate")
        btn.Bind(wx.EVT_BUTTON, self._on_terminate)
        sizer.Add(btn, 0, wx.ALIGN_CENTER_HORIZONTAL | wx.BOTTOM, 12)

        self.SetSizerAndFit(sizer)
        self.Centre()

        # Pulse the gauge while routing
        self._timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, lambda _: self._gauge.Pulse(), self._timer)
        self._timer.Start(200)

    # ------------------------------------------------------------------

    def ShowModal(self) -> int:
        """Copy DSN, launch router, then block."""
        import shutil
        try:
            shutil.copy2(self._dsn_src, self._dsn_work)
        except OSError as exc:
            wx.MessageBox(
                f"Could not write DSN:\n{exc}",
                "PedalForge", wx.OK | wx.ICON_ERROR,
            )
            return wx.ID_CANCEL

        # Remove stale SES
        try:
            os.remove(self._ses_path)
        except OSError:
            pass

        self._thread = _RouterThread(self._command, self._on_router_done)
        self._thread.start()

        return super().ShowModal()

    def _on_router_done(self):
        """
        Called on the GUI thread when the router subprocess exits.
        Only closes the dialog — import happens in launch_freerouting() after
        ShowModal() returns and the modal loop is fully unwound.
        """
        try:
            self._timer.Stop()
        except Exception:
            pass

        try:
            self._gauge.SetValue(100)
        except Exception:
            pass

        if self._aborted:
            self.EndModal(wx.ID_CANCEL)
            return

        if not self._thread.success:
            stderr = self._thread.stderr.decode(errors="replace")[-800:] if self._thread.stderr else ""
            wx.MessageBox(
                "Freerouting exited with an error.\n\n" + (stderr or "(no output)"),
                "PedalForge", wx.OK | wx.ICON_ERROR,
            )
            self.EndModal(wx.ID_CANCEL)
            return

        if not os.path.isfile(self._ses_path):
            wx.MessageBox(
                f"No SES file found at:\n{self._ses_path}\n\n"
                "Did freerouting finish successfully?",
                "PedalForge", wx.OK | wx.ICON_WARNING,
            )
            self.EndModal(wx.ID_CANCEL)
            return

        # Router finished cleanly with a SES file — close dialog, let
        # launch_freerouting() do the import after the modal loop unwinds.
        self._router_ok = True
        self.EndModal(wx.ID_OK)

    def _on_terminate(self, _evt):
        self._aborted = True
        if self._thread:
            self._thread.terminate()
        try:
            self._timer.Stop()
        except Exception:
            pass
        self.EndModal(wx.ID_CANCEL)


# ---------------------------------------------------------------------------
# Convenience function used by route_dialog.py
# ---------------------------------------------------------------------------

def launch_freerouting(
    parent: wx.Window,
    board: pcbnew.BOARD,
    dsn_src_path: str,
) -> bool:
    """
    Locate Java + JAR, show RouteDialog, return True if routing completed.

    Displays user-friendly error dialogs if Java or the JAR are not found.
    """
    jar = find_jar()
    if not jar:
        wx.MessageBox(
            "Could not find the freerouting JAR.\n\n"
            "Install the freerouting plugin via KiCad's Plugin Manager first.",
            "PedalForge", wx.OK | wx.ICON_ERROR,
        )
        return False

    java = find_java()
    if not java:
        wx.MessageBox(
            "Could not find Java 21 or newer.\n\n"
            "Install Java (e.g. via Homebrew: brew install openjdk) "
            "or run the freerouting plugin once so it can download its own JRE.",
            "PedalForge", wx.OK | wx.ICON_ERROR,
        )
        return False

    dlg = RouteDialog(parent, board, dsn_src_path, java, jar)
    result = dlg.ShowModal()
    router_ok = dlg._router_ok
    ses_path  = dlg._ses_path
    dsn_work  = dlg._dsn_work
    dlg.Destroy()   # fully unwind modal loop before touching pcbnew

    if not (result == wx.ID_OK and router_ok):
        return False

    # Defer the import until after Run() has fully returned and KiCad is back
    # in its normal event loop.  Calling ImportSpecctraSES while the plugin
    # Run() frame is still on the stack crashes KiCad 10 — the official
    # freerouting plugin uses the same wx.CallAfter pattern for this reason.
    def _do_import():
        try:
            ok = pcbnew.ImportSpecctraSES(ses_path)
        except Exception as exc:
            _log_to_file(f"ImportSpecctraSES exception: {exc}")
            return
        for path in (dsn_work, ses_path):
            try:
                os.remove(path)
            except OSError:
                pass
        if ok:
            _log_to_file("SES import OK — routes applied")
        else:
            _log_to_file("ImportSpecctraSES returned False")

    # 300 ms delay gives KiCad's event loop time to fully settle after Run()
    # before ImportSpecctraSES modifies the board.  CallAfter alone is too
    # immediate and intermittently crashes KiCad 10-rc2.
    wx.CallLater(300, _do_import)
    return True


def _log_to_file(msg: str) -> None:
    try:
        import datetime
        log_path = os.path.join(os.path.dirname(__file__), "debug.log")
        with open(log_path, "a") as f:
            f.write(f"[{datetime.datetime.now():%H:%M:%S}] freerouter: {msg}\n")
    except Exception:
        pass
