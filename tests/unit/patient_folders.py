"""A test's temporary folder is deleted though another program looks into it at that moment.

On Windows a file that any program holds open cannot be deleted, and some look at new files when they like (an antivirus
program, the search index). A test that has passed then fails at the deletion of its folder: «The process cannot access the
file because it is being used by another process». Such a look is over in milliseconds, so the deletion is tried again for
some seconds. A file that the test or a program of ours has left open stays held, and the test fails as it did.

Imported by every test module that starts programs."""
import tempfile
import time

SECONDS = 5.0
_cleanup = tempfile.TemporaryDirectory.cleanup


def _cleanup_with_patience(self):
    end = time.monotonic() + SECONDS
    while True:
        try:
            return _cleanup(self)
        except PermissionError:
            if time.monotonic() >= end:
                raise
            time.sleep(0.05)


tempfile.TemporaryDirectory.cleanup = _cleanup_with_patience
