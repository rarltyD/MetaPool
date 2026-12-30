"""Double-click launcher of the MetaCleaner window, as MetaPool.pyw is for MetaPool."""

import ctypes
import logging
import ntpath
import os
from pathlib import Path
import sys

def _bootstrap_io_path(value):
    """Use long-path I/O before the application's source can be imported."""
    if os.name != "nt":
        return Path(value)
    value = str(value)
    if value.startswith("\\\\?\\"):
        tail = value[4:]
        if tail[:4].casefold() == "unc\\":
            value = "\\\\" + tail[4:]
        elif len(tail) >= 3 and tail[0] in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz" and tail[1:3] == ":\\":
            value = tail
        else:
            raise ValueError("Unsupported launcher device path")
    if value.startswith(("\\\\.\\", "\\??\\")):
        raise ValueError("Unsupported launcher device path")
    value = ntpath.normpath(os.path.abspath(value))
    drive, tail = ntpath.splitdrive(value)
    if (len(drive) == 2 and drive[0] in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
            and drive[1] == ":" and tail.startswith("\\")):
        return Path("\\\\?\\" + value)
    if (drive.startswith("\\\\") and len(drive.split("\\")) == 4
            and all(drive.split("\\")[2:])):
        return Path("\\\\?\\UNC\\" + value[2:])
    raise ValueError("Launcher requires a local drive or UNC file path")


PROJECT_ROOT = _bootstrap_io_path(__file__).resolve().parent
if PROJECT_ROOT.name == "scripts" and (PROJECT_ROOT.parent / "src").is_dir():  # a release keeps this file there
    PROJECT_ROOT = PROJECT_ROOT.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))
LOG = PROJECT_ROOT / "work" / "metacleaner-launch.log"
log_ready = False

try:
    if sys.version_info < (3, 10):
        raise RuntimeError("Python 3.10 or newer is needed.")
    LOG.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=LOG, level=logging.INFO,
                        format="%(asctime)s %(levelname)s [pid=%(process)d] %(message)s", encoding="utf-8")
    log_ready = True
    # The token lets integration tests identify only their own new window.
    token = os.environ.get("METAPOOL_LAUNCH_TEST_TOKEN", "")
    logging.info("Launcher started token=%s executable=%s", token, sys.executable)
    from metapool.cleaner.gui import main
    result = main(PROJECT_ROOT)
    logging.info("Launcher exited code=%s", result)
except Exception as error:
    if log_ready:
        logging.exception("MetaCleaner startup failed")
    details = f"Details: {LOG}" if log_ready else "The log is not available. Check access to the program folder."
    text = f"MetaCleaner could not start: {error}\n\n{details}\nPython 3.10+ with Tkinter is needed."
    if sys.platform == "win32":
        ctypes.windll.user32.MessageBoxW(None, text, "MetaCleaner: start", 0x10)
    else:
        print(text, file=sys.stderr)
    raise SystemExit(1)
