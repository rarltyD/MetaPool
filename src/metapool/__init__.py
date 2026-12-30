"""MetaPool: Kaiju over a database split into parts, with the answer of whole-index Kaiju."""
import re

__version__ = "1.0"


def display_version(version: str | None = None) -> str:
    """How a version is shown (window, command line, START_HERE.txt).

    1.2.3.1 → «1.2.3a»: a release with a letter keeps a PEP 440 number that sorts after
    1.2.3 (PEP 440 reads «1.2.3a» as an alpha *before* it). 1.3.0b1 → «1.3.0-beta»,
    1.3.0b2 → «1.3.0-beta.2» (PEP 440 sorts them after 1.2.x and before 1.3.0)."""
    text = version or __version__
    parts = text.split(".")
    if len(parts) == 4 and parts[3].isdigit() and 1 <= int(parts[3]) <= 26:
        return ".".join(parts[:3]) + "abcdefghijklmnopqrstuvwxyz"[int(parts[3]) - 1]
    beta = re.fullmatch(r"(\d+\.\d+\.\d+)b(\d+)", text)
    if beta:
        return beta[1] + "-beta" + ("" if beta[2] == "1" else "." + beta[2])
    return text
