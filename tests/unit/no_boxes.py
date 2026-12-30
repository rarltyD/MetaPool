"""No message box waits on the screen for somebody to close it: a box that a test does not expect is answered at once, and
that test fails. Imported by every test module that opens windows.

Under Linux the keys are asked for without ``focus -force``: Tk 8.6 for X11, asked so by the second application of a
process, looks at a window of the first, already destroyed one, and the process ends with a segmentation fault (1 of 4 with
several test windows open at once). MetaPool's programs have one application to a process.

What a window left for later ends with the window: Tcl keeps such calls, and a window of the next test met them as «invalid
command name …», hundreds of lines in the output of the tests.

What Python still holds of a closed window is cleared before the next test, in the thread of the tests. Otherwise Python clears it
when it likes, also in a thread that a later test has begun: there every picture of the window waits a second for its Tk, the test
fails meanwhile, and the process ends at last with «Tcl_AsyncDelete: async handler deleted by the wrong thread»."""
import gc
import os
import unittest

try:
    import tkinter
    from tkinter import messagebox
except ImportError:
    messagebox = None       # without Tk there are no windows

BOXES: list[str] = []
ANSWERS = {"yesno": "no", "yesnocancel": "cancel", "okcancel": "cancel", "retrycancel": "cancel"}
CLOSED: list[bool] = []     # windows closed since the last clearing
_run = unittest.TestCase.run


def _show(title=None, message=None, _icon=None, _type=None, **options):
    BOXES.append(f"{title}: {message}")
    return ANSWERS.get(str(_type), "ok")


def _run_without_boxes(self, result=None):
    BOXES.clear()
    if CLOSED:
        CLOSED.clear()
        gc.collect()
    outcome = _run(self, result)
    if BOXES and result is not None:
        error = AssertionError("A message box that the test does not expect: " + " | ".join(BOXES))
        result.addFailure(self, (AssertionError, error, None))
    return outcome


def _destroy_with_what_waits(self):
    for waiting in self.tk.splitlist(self.tk.call("after", "info")):
        self.tk.call("after", "cancel", waiting)
    self.update_idletasks()     # ttk tells its widgets of a new look when there is time for it, also after their end
    _destroy(self)
    CLOSED.append(True)


if messagebox is not None and messagebox._show is not _show:
    messagebox._show = _show
    _destroy, tkinter.Tk.destroy = tkinter.Tk.destroy, _destroy_with_what_waits
    unittest.TestCase.run = _run_without_boxes
    if os.name != "nt":
        tkinter.Misc.focus_force = tkinter.Misc.focus_set
