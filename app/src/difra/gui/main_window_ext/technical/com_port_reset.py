"""Restart a wedged COM port the way Device Manager does: disable, then enable.

Windows error 31 ("A device attached to the system is not functioning") survives
another serial open. The USB device has to be restarted. That needs administrator
rights, so a normal Diffra launch asks Windows for permission once.
"""

import ctypes
import logging
import subprocess
import tempfile
import time
from pathlib import Path

logger = logging.getLogger(__name__)

# Only these bench ports are restarted. Anything else is left alone.
RESET_PORTS = {"COM6", "COM12"}


def allow_reset_port(port):
    """Let a newly chosen install port be restarted the same way as COM6 and COM12."""
    text = str(port or "").strip().upper()
    if text:
        RESET_PORTS.add(text)


def should_reset(port):
    return str(port or "").strip().upper() in RESET_PORTS


def _is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _ps_quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def _port_present(port):
    want = str(port or "").strip().upper()
    try:
        from serial.tools import list_ports
    except Exception:
        return True
    for entry in list_ports.comports():
        if str(getattr(entry, "device", "") or "").strip().upper() == want:
            return True
    return False


def _run_ps(script_path, timeout_s):
    completed = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script_path),
        ],
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )
    detail = "\n".join(
        part.strip()
        for part in (completed.stdout, completed.stderr)
        if part and part.strip()
    )
    return completed.returncode, detail


def _cycle_script(port, result_path):
    return "\n".join(
        [
            "$ErrorActionPreference = 'Stop'",
            "$port = %s" % _ps_quote(port),
            "$result = %s" % _ps_quote(result_path),
            "function Write-Result([string]$text) {",
            "  Set-Content -LiteralPath $result -Value $text -Encoding ascii",
            "  # Written elevated: let the non-elevated Diffra (Users group) read it back.",
            "  try { icacls $result /grant '*S-1-5-32-545:R' | Out-Null } catch {}",
            "}",
            "try {",
            "  $dev = @(Get-PnpDevice -Class Ports | Where-Object {",
            "    $_.FriendlyName -match ('\\(' + [regex]::Escape($port) + '\\)')",
            "  })",
            "  if (-not $dev) {",
            "    $dev = @(Get-PnpDevice | Where-Object {",
            "      $_.FriendlyName -match ('\\(' + [regex]::Escape($port) + '\\)')",
            "    })",
            "  }",
            "  if (-not $dev) { throw \"No device is listed for $port\" }",
            "  $id = [string]$dev[0].InstanceId",
            "  Disable-PnpDevice -InstanceId $id -Confirm:$false",
            "  Start-Sleep -Seconds 2",
            "  Enable-PnpDevice -InstanceId $id -Confirm:$false",
            "  Write-Result \"ok $id\"",
            "} catch {",
            "  Write-Result $_.Exception.Message",
            "  exit 1",
            "}",
            "",
        ]
    )


# Set up once by C:\ProgramData\Diffra\com_reset\Setup_COM_Reset_Task.ps1 (as administrator).
TASK_FOLDER = Path(r"C:\ProgramData\Diffra\com_reset")


def _task_name(port):
    return "\\Diffra\\COM reset %s" % port


def _task_exists(port):
    try:
        completed = subprocess.run(
            ["schtasks", "/Query", "/TN", _task_name(port)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        return completed.returncode == 0
    except Exception:
        return False


def _run_task(port, timeout_s=60.0):
    """Start the elevated scheduled task and wait for its fresh result file.

    Returns (code, written): code 0 when the task wrote a result in time.
    """
    result_path = TASK_FOLDER / ("result_%s.txt" % port)
    started = time.time()
    completed = subprocess.run(
        ["schtasks", "/Run", "/TN", _task_name(port)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if completed.returncode != 0:
        return 1, (completed.stderr or completed.stdout or "schtasks /Run failed").strip()
    deadline = started + float(timeout_s)
    while time.time() < deadline:
        try:
            if result_path.stat().st_mtime >= started - 1.0:
                time.sleep(0.2)
                return 0, result_path.read_text(encoding="ascii", errors="replace").strip()
        except OSError:
            pass
        time.sleep(0.5)
    return 1, "the restart task did not finish within %.0f s" % timeout_s


def reset_com_port(port, on_status=None):
    """Disable then enable the PnP device for this COM port.

    Returns (ok, detail). on_status, when set, receives short progress lines.
    """
    name = str(port or "").strip().upper()
    if name not in RESET_PORTS:
        return False, "%s is not restarted automatically" % (name or "that port")

    def say(text):
        logger.warning(text)
        if callable(on_status):
            try:
                on_status(text)
            except Exception:
                logger.debug("COM reset status callback failed", exc_info=True)

    folder = Path(tempfile.mkdtemp(prefix="difra-com-reset-"))
    worker = folder / "restart.ps1"
    result_path = folder / "result.txt"
    worker.write_text(_cycle_script(name, result_path), encoding="utf-8")

    say("%s failed to open. Restarting that USB device." % name)
    if _is_admin():
        code, detail = _run_ps(worker, timeout_s=60)
    elif _task_exists(name):
        # No prompt: the scheduled task already has administrator rights.
        say("Restarting %s through the Diffra scheduled task." % name)
        code, written = _run_task(name)
        detail = written
        result_path.write_text(written if code == 0 else "", encoding="ascii")
    else:
        say("Windows will ask permission to restart %s." % name)
        launcher = folder / "elevate.ps1"
        launcher.write_text(
            "\n".join(
                [
                    "$ErrorActionPreference = 'Stop'",
                    "Start-Process -FilePath powershell.exe -Verb RunAs -Wait -WindowStyle Hidden -ArgumentList @(",
                    "  '-NoProfile',",
                    "  '-ExecutionPolicy', 'Bypass',",
                    "  '-File', %s" % _ps_quote(worker),
                    ")",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        try:
            code, detail = _run_ps(launcher, timeout_s=120)
        except subprocess.TimeoutExpired:
            return False, "Timed out waiting for permission to restart %s" % name

    written = ""
    try:
        written = result_path.read_text(encoding="ascii", errors="replace").strip()
    except PermissionError:
        # The elevated script wrote it but we cannot read it; the launcher exited
        # cleanly, so treat it as done and let the port check below decide.
        if code == 0:
            written = "ok (result file not readable)"
    except OSError:
        written = ""
    if code != 0 or not written.lower().startswith("ok"):
        reason = written or detail or "restart did not finish"
        say("Could not restart %s: %s" % (name, reason))
        return False, reason

    deadline = time.time() + 15.0
    while time.time() < deadline:
        if _port_present(name):
            time.sleep(1.0)
            say("%s is back." % name)
            return True, written
        time.sleep(0.5)
    say("%s did not come back after the restart." % name)
    return False, "%s did not reappear" % name
