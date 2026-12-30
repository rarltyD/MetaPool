"""Window languages: export what a language lacks, import its translation.

usage:
  python -I -B scripts/locale_strings.py --export zh --out zh_todo.txt [--all]
  python -I -B scripts/locale_strings.py --import zh zh_done.txt

The export lists one string per line, "W<n>" (window: the English keys of
gui/locales/ru.py WINDOW, which holds every window string) or "R<n>" (messages of
the Linux runtime, gui/i18n.RUNTIME), a tab and the English text; a newline in a
text is written as \\n. A translation file has the same lines with the translated
text. The numbers follow the order of ru.py WINDOW and RUNTIME, so import a
translation against the same files it was exported from. A new window string is
added to ru.py first (by hand, with its Russian text), then exported for the others.

The import refuses the whole file on any error: a number that does not exist,
other {fields} than the source, an empty text, Cyrillic letters (not in ru, kk), or «MetaPool»,
«MetaCleaner» or «MetaGenus» missing where the source has it (the names are never translated). Leading and
trailing spaces and newlines are taken from the English text (labels are glued
together in the window). The result is gui/locales/<code>.py with the strings in
the order of ru.py; translations already there are kept unless replaced.
"""
import argparse
import importlib
import json
from pathlib import Path
import re
import string
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from metapool.gui import i18n  # noqa: E402

LOCALES = ROOT / "src" / "metapool" / "gui" / "locales"
CYRILLIC = re.compile("[А-Яа-яЁё]")
NAMES = {"kk": "Kazakh", "zh": "Simplified Chinese", "ja": "Japanese", "ko": "Korean", "fr": "French", "es": "Spanish",
         "de": "German", "pt": "Brazilian Portuguese"}


def fields(text: str) -> set[str]:
    return {name for _, name, _, _ in string.Formatter().parse(text) if name}


def sources() -> dict[str, tuple[str, str, str]]:
    """Number -> (kind, English key, Russian text). The keys are the English strings."""
    from metapool.gui.locales import ru
    numbered = {f"W{index}": ("window", en, text) for index, (en, text) in enumerate(ru.WINDOW.items(), 1)}
    numbered.update({f"R{index}": ("runtime", en, ru.RUNTIME[en]) for index, en in enumerate(i18n.RUNTIME, 1)})
    return numbered


def existing(code: str) -> tuple[dict, dict]:
    path = LOCALES / f"{code}.py"
    if not path.is_file():
        return {}, {}
    module = importlib.import_module(f"metapool.gui.locales.{code}")
    return dict(module.WINDOW), dict(module.RUNTIME)


def escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("\n", "\\n").replace("\t", "\\t")


def unescape(text: str) -> str:
    return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t", "\\": "\\"}.get(m[1], "\\" + m[1]), text)


def edges(source: str, text: str) -> str:
    """The spaces and newlines around the English text, around the translation."""
    lead = source[:len(source) - len(source.lstrip())]
    trail = source[len(source.rstrip()):]
    return lead + text.strip() + trail


def problems(number: str, source: str, text: str, russian: str = "", code: str = "") -> list[str]:
    found = []
    if not text.strip():
        found.append(f"{number}: empty")
    if fields(text) != fields(source):
        found.append(f"{number}: fields {sorted(fields(text))} instead of {sorted(fields(source))}")
    if code in i18n.CYRILLIC_LOCALES:
        if CYRILLIC.search(russian) and text.strip() == russian.strip() and len(russian.split()) >= 4:
            found.append(f"{number}: the Russian text itself, not a translation")
    elif code != "ru" and CYRILLIC.search(text):
        found.append(f"{number}: Cyrillic letters")
    for name in ("MetaPool", "MetaCleaner", "MetaGenus"):
        if name in source and name not in text:
            found.append(f"{number}: «{name}» is missing (the name is never translated)")
    try:
        text.format(**{name: "x" for name in fields(source)})
    except (ValueError, IndexError, KeyError) as error:
        found.append(f"{number}: braces do not format ({error})")
    return found


def export(code: str, out: Path, everything: bool) -> int:
    window, runtime = existing(code)
    lines = []
    for number, (kind, en, _) in sources().items():
        have = window if kind == "window" else runtime
        if everything or en not in have:
            lines.append(f"{number}\t{escape(en)}")
    out.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return len(lines)


def write_module(code: str, window: dict, runtime: dict) -> Path:
    numbered = sources()
    order_w = [en for kind, en, _ in numbered.values() if kind == "window" and en in window]
    order_r = [en for kind, en, _ in numbered.values() if kind == "runtime" and en in runtime]
    dump = lambda value: json.dumps(value, ensure_ascii=False)  # noqa: E731  (a valid Python literal)
    lines = [f'"""{NAMES.get(code, code)} ({code}) for the MetaPool, MetaCleaner and MetaGenus windows.',
             "",
             "Machine-translated from the English and Russian texts; not reviewed by a native",
             "speaker yet.",
             "Keys are the English source strings: the texts in the code (gui/app.py, cleaner/gui.py, genus/)",
             "and the runtime messages in gui/i18n.py RUNTIME. Written by scripts/locale_strings.py --import;",
             "a missing string is shown in English.",
             '"""', "", "WINDOW = {"]
    lines += [f"    {dump(en)}: {dump(window[en])}," for en in order_w]
    lines += ["}", "", "RUNTIME = {"]
    lines += [f"    {dump(en)}: {dump(runtime[en])}," for en in order_r]
    lines += ["}", ""]
    path = LOCALES / f"{code}.py"
    path.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    return path


def import_file(code: str, source_file: Path) -> tuple[int, Path]:
    numbered = sources()
    window, runtime = existing(code)
    found, seen, errors = {}, set(), []
    for line_number, line in enumerate(source_file.read_text(encoding="utf-8-sig").splitlines(), 1):
        if not line.strip():
            continue
        number, separator, text = line.partition("\t")
        number = number.strip()
        if not separator or number not in numbered:
            errors.append(f"line {line_number}: «{line[:40]}» is not «W<n>/R<n>, tab, text»")
            continue
        if number in seen:
            errors.append(f"line {line_number}: {number} twice")
        seen.add(number)
        kind, en, russian = numbered[number]
        text = edges(en, unescape(text))
        errors += problems(number, en, text, russian, code)
        found[number] = (kind, en, text)
    if errors:
        raise SystemExit("Nothing imported:\n  " + "\n  ".join(errors[:60]))
    for kind, en, text in found.values():
        (window if kind == "window" else runtime)[en] = text
    return len(found), write_module(code, window, runtime)


def main():
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    action = cli.add_mutually_exclusive_group(required=True)
    action.add_argument("--export", metavar="CODE")
    action.add_argument("--import", dest="import_", nargs=2, metavar=("CODE", "FILE"))
    cli.add_argument("--out", type=Path, help="where --export writes")
    cli.add_argument("--all", action="store_true", help="--export every string, not only missing ones")
    args = cli.parse_args()
    if args.export:
        if args.export not in i18n.LOCALES or args.out is None:
            cli.error(f"--export needs one of {', '.join(i18n.LOCALES)} and --out")
        print(f"{export(args.export, args.out, args.all)} strings -> {args.out}")
    else:
        code, path = args.import_
        if code not in i18n.LOCALES:
            cli.error(f"--import needs one of {', '.join(i18n.LOCALES)}")
        count, written = import_file(code, Path(path))
        print(f"{count} strings -> {written}")


if __name__ == "__main__":
    main()
