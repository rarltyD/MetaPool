"""Interface language: English by default; Russian and eight more on request.

The source strings in the code are English (they are the keys); ``t()``
returns the text of the selected language from ``gui/locales/<code>.py`` (WINDOW
and RUNTIME, keyed by the English text; ``ru.py`` holds the original Russian
texts). A string a language lacks is shown in English; unit tests require every
window string in every language and no Cyrillic in the code. The choice is stored
per installation in ``work/gui-settings.json``. ``scripts/locale_strings.py``
exports what a language lacks and imports it back.
"""

from __future__ import annotations

from functools import cache
import importlib
import json
from pathlib import Path
import re

from metapool.platform import native

LANGUAGES = {"en": "English", "ru": "Русский", "kk": "Қазақша", "zh": "中文（简体）", "ja": "日本語", "ko": "한국어",
             "fr": "Français", "es": "Español", "de": "Deutsch", "pt": "Português"}
# Machine translations, not reviewed by native speakers yet. Russian (ru) is the original.
LOCALES = ("kk", "zh", "ja", "ko", "fr", "es", "de", "pt")
# Written in Cyrillic: a phrase of 4+ words must not be the Russian source itself (short terms may be).
CYRILLIC_LOCALES = ("kk",)
DECIMAL_COMMA = {"ru", "kk", "fr", "es", "de", "pt"}        # 1 234,5; the others write 1,234.5
SPACE_BEFORE_PERCENT = DECIMAL_COMMA - {"pt"}
DEFAULT = "en"
_language = DEFAULT


@cache
def locale(code: str) -> tuple[dict, dict]:
    """WINDOW and RUNTIME of a translated language; empty when its module is missing."""
    try:
        module = importlib.import_module(f"metapool.gui.locales.{code}")
    except ImportError:
        return {}, {}
    return module.WINDOW, module.RUNTIME


def set_language(code: str) -> None:
    global _language
    if code not in LANGUAGES:
        raise ValueError("Unsupported interface language: " + str(code))
    _language = code


def language() -> str:
    return _language


def without_wsl(text: str) -> str:
    """«Connect Linux (WSL)» -> «Connect Linux»: where MetaPool runs on Linux itself there is no WSL. All ten
    languages name it in brackets; the few texts that name it otherwise have a text of their own for Linux."""
    return re.sub(r"\s?[(\uff08][^()\uff08\uff09]*WSL[^()\uff08\uff09]*[)\uff09]", "", text) if native.HERE else text


def translate(text: str, code: str, /, **values) -> str:  # «/»: a text may have a field {code} or {text} of its own
    """Translate an English source string into an explicitly given language (e.g. one not active yet)."""
    result = without_wsl(text if code == "en" else (locale(code)[0].get(text) or text))
    return result.format(**values) if values else result


def t(text: str, /, **values) -> str:
    """Translate an English source string; ``values`` fill ``{name}`` fields."""
    return translate(text, _language, **values)


def written(text: str, code: str | None = None) -> str:
    """The text of a number ("1,234.5", "2e-05") as people write it in the window's language, or in ``code``."""
    return text.replace(",", "\u00a0").replace(".", ",") if (code or _language) in DECIMAL_COMMA else text


def number(value: float, digits: int = 0, code: str | None = None) -> str:
    return written(f"{value:,.{digits}f}", code)


def percent(value: float, digits: int = 0, code: str | None = None) -> str:
    """12.5% or 12,5 %; ``value`` is 12.5."""
    return number(value, digits, code) + percent_sign(code)


def percent_sign(code: str | None = None) -> str:
    return "\u00a0%" if (code or _language) in SPACE_BEFORE_PERCENT else "%"


def settings_path(project_root: str | Path) -> Path:
    return Path(project_root) / "work" / "gui-settings.json"


def load_preference(project_root: str | Path) -> str:
    try:
        code = json.loads(settings_path(project_root).read_text(encoding="utf-8")).get("language", DEFAULT)
    except (OSError, ValueError, AttributeError):
        return DEFAULT
    return code if isinstance(code, str) and code in LANGUAGES else DEFAULT


def load_setting(project_root: str | Path, key: str, default=None):
    try:
        settings = json.loads(settings_path(project_root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default
    return settings.get(key, default) if isinstance(settings, dict) else default


def save_preference(project_root: str | Path, code: str) -> None:
    if code not in LANGUAGES:
        raise ValueError("Unsupported interface language: " + str(code))
    save_setting(project_root, "language", code)


def save_setting(project_root: str | Path, key: str, value) -> None:
    """One setting of the window; the others in the file stay (also the light or dark look)."""
    path = settings_path(project_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(settings, dict):
            settings = {}
    except (OSError, ValueError):
        settings = {}
    settings[key] = value
    from metapool.runtime.store import atomic_json
    atomic_json(path, settings)  # unique temporary, fsync, Windows lock retry



# Messages produced outside the window: the Linux worker, the job controller,
# the database builder, the WSL client and the files in a results folder. Code
# there writes English. Early runtimes wrote the
# Russian text (locales/ru.py RUNTIME). ``runtime()`` shows either in the
# selected language. Fields are ``{name}``; each matches any text and is itself
# translated if it is a known message (so a nested reason is translated too).
RUNTIME = [
    "Job prepared",
    "Checking and preparing input files",
    "Checking protein records and global order",
    "Searching part {number} of {total}",
    "Parts completed: {completed} of {total}",
    "MEM v2 pass 1: part {number} of {total}",
    "MEM searches {parallel} of {total} parts at once; {reserve} GiB of the limit is kept in reserve.",
    "MEM v2: {parallel} parts in memory at once, {each} CPU threads each",
    "MEM v2 pass {stage}: {count} parts in memory ({parts}), {done} of {total} done",
    "MEM v2: choosing the final matches",
    "MEM v2 pass 2: part {number} of {total}",
    "Preparing final tables",
    "MetaPool's Linux file system has become read-only, so nothing can be written and the analysis cannot run. Linux does this to a disk it has found damage on, to keep it from getting worse. Close MetaPool and repair the disk as docs/read_only_disk.md describes; databases and finished analyses are not changed by this.",
    # the disk — what can really be written (inside WSL the Windows drive under the Linux disk too)
    'The disk is nearly full: only {free} GiB can still be written{where}. MetaPool stops below {floor} GiB so that its Linux disk cannot fill up and turn read-only; nothing done so far is lost. Free space, then start or resume the analysis.',
    " on drive {drive}, which holds MetaPool's Linux disk; space freed inside Linux reaches that drive only after the disk is compacted (docs/read_only_disk.md)",
    "The Windows drive that holds MetaPool's Linux disk was not found, so only the Linux disk's own free space is watched; keep that drive from filling up.",
    'Starting this analysis needs {need} GiB of free disk and only {free} GiB can be written{where}. Free space, then start or resume the analysis.',
    'Greedy by levels needs about {need} GiB of disk to search even {count} reads at a time, and only {free} GiB can be written{where}; this counts the {floor} GiB MetaPool keeps free and the room for the results. Free space, or run fewer samples in one analysis.',
    'Greedy by levels: from read {first} of {total}, in groups of up to {count} reads (about {groups} to go); a group needs about {need} GiB of disk, {free} GiB can be written{where}',
    'Greedy by levels: this group would still write about {need} GiB, and {free} GiB can be written: it goes on with its first {count} reads, the other {left} open the next group',
    # the passes of Greedy by levels (shown in English in every language before); the pass with
    # parts kept comes before the one without, whose pattern would match it too
    'Greedy levels: planning {name}',
    'Greedy levels: pass {name}, {kept} of {total} parts kept from the stopped run, {parallel} parts at once',
    'Greedy levels: pass {name}, {parallel} parts at once',
    'Greedy levels: pass {name}, {part} done ({done} of {total})',
    'Greedy levels: pass {name}, {percent}% of its requests answered ({done} of {total} parts done)',
    'Greedy levels: pass {name} kept from the stopped run',
    'Greedy levels: objects {first}–{last}; final replay',
    'Greedy levels: first replay, {percent}% of the reads done ({sessions} at once)',
    'Greedy levels: final replay, {percent}% of the reads done ({sessions} at once)',
    'Greedy levels: saving the answers, {percent}% of the reads done',
    "Splitting the batch into samples",
    "Writing Kaiju files, summaries and Krona",
    "Analysis completed",
    "Job cancelled; completed parts are kept",
    "Analysis stopped: {reason}",
    "File “{label}”{role}: {reason}",
    # the one database build refuses a FASTA that is not in Kaiju's prepared form
    "Protein record {number} ({header}) is not in Kaiju's prepared form: one line '>accession_taxid' without a "
    "description and one line of the 20 amino acids in upper case. Prepare the FASTA with kaiju-convertNR or "
    "kaiju-makedb",
    "Database build failed: {error}. The staging {staging} is kept: the same command continues it",
    "Database building was cancelled",
    "Index (FMI) size does not prove RAM use; large inputs are not verified yet.",
    "The RAM limit is checked every 0.1 s on the private memory of Kaiju and the merge tools together "
    "(mapped protein files are not counted); GUI and Python memory is separate and not measured yet.",
    # the in-place builds (MEM v3, frontier v6) map the index; the limit sees the search's own memory
    "Kaiju reads each part's index in place from its file: the RAM limit does not count those pages "
    "(page cache), the memory planned for a part does.",
    "The selected budget leaves less than 1 GiB of available memory for the operating system.",
    "For gzip input the decompressed size is not known in advance.",
    "Merging parts is experimental: known differences from single-database Kaiju; equivalence is not certified.",
    "MEM replay is verified on small data. It needs the original protein records of the 20 standard amino "
    "acids; observations are stored on disk. Time, SSD space and memory on a large database are not verified yet.",
    "Greedy frontier is verified on small data: every query goes to all parts. The queue and observations are "
    "stored on disk; exceeding a limit stops the job. Memory and speed on a large database are not verified yet.",
    # what is verified now; the two above are said by older runtimes
    "MEM over all parts gives the same answers as single-database Kaiju in MetaPool's checks, including nr_euk "
    "2023 in 47 parts (1.59 million reads); this does not prove it for every database. It needs the original "
    "protein records of the 20 standard amino acids; the answers of the parts are stored on disk.",
    "Greedy sends every query to all parts. It gives the same answers as single-database Kaiju in MetaPool's "
    "checks on small data and a medium database; on a large real database it has not been compared or timed yet. "
    "Exceeding a limit stops the job.",
    "One database part needs about {need} GiB of RAM.",
    "Greedy over all parts keeps every part loaded: about {need} GiB of RAM.",
    "The RAM limit {limit} GiB is below what one database part needs (about {need} GiB); raise the limit",
    "Greedy over all parts keeps every part loaded and needs about {need} GiB of RAM; the limit is {limit} GiB. "
    "Raise the limit (up to the memory given to WSL) or use MEM, which loads parts one at a time",
    "This Greedy build cannot keep parts loaded; on a large database every request would load every part "
    "again. Choose the Greedy frontier v3 build",
    "Greedy: objects {first}–{last} of {total}; querying all parts",
    "Greedy: objects {first}–{last} of {total}; {detail}",
    "Greedy: {last} of {total} objects checked against all {parts} parts",
    "Greedy: query {number}, part {part}",
    "Distributing whole protein records",
    # kaiju-mkbwt threads chosen for the memory; before the plain "Building index {part}",
    # whose field would swallow the rest
    "Index {part}: {requested} threads would need more memory than the {available} GiB available; using "
    "{threads} threads (forecast ~{forecast} GiB)",
    "Building index {part} ({threads} threads, forecast ~{forecast} GiB of {available} GiB)",
    "Building index {part} ({threads} threads)",
    "Index {part} ({letters} letters) needs ~{need} GiB even with one thread, but {available} GiB are available "
    "(less a reserve of {reserve} GiB). Free memory, give WSL more memory (.wslconfig) or build the database in "
    "more parts",
    "Index {part} ({letters} letters) needs ~{need} GiB even with one thread, but {available} GiB are available "
    "(less a reserve of {reserve} GiB). Free memory or build the database in more parts",
    # the Kaiju memory limit caps a build with a margin; the refusal names the limit that admits one thread
    "Index {part} ({letters} letters) needs a Kaiju memory limit of at least {required} GiB even with one thread "
    "(a forecast of ~{need} GiB and a margin for its error), not {limit} GiB. Raise the Kaiju memory limit or "
    "build the database in more parts",
    "Building index {part}",
    "Database ready; equivalence of a partitioned analysis is not certified",
    "Checking and copying source proteins and taxonomy to Linux",
    "Database built and verified",
    "The selected Linux user was not found. Choose an installed runtime version with “Linux version…”.",
    "The selected Linux runtime is not installed. Choose an available runtime with “Linux version…”.",
    "The pinned Linux environment has changed. A new verified runtime version is needed; earlier jobs are kept.",
    "WSL is unavailable. Check that it is installed and can start the selected Linux runtime.",
    "Windows denied access to start it. Check that the selected WSL installation and its files are accessible.",
    "The runtime did not confirm that the worker started. Technical reason: {reason}",
    "Could not connect WSL “{distribution}”, user “{user}”. {reason}",
    "This Linux runtime version does not support sample batches; choose a newer one",
    "Linux finished the analysis; verifying the transfer of the full report…",
    "Database build stopped",
    "Result transfer stopped; native checkpoints are kept",
    "The local copy of the result is missing or damaged. Press “Resume” to fetch a verified copy from Linux. "
    "Earlier local files are kept. {reason}",
    # the window's copy of the results is not started when its drive cannot hold it
    # (wsl_worker.EXPORT_SPACE_MESSAGE). The client's prefix and the worker's error types (a
    # RemoteWorkerError reads "WorkerError: …") are matched as well, so the reason inside them
    # is shown translated.
    "The results of this analysis take {size} GiB, and drive {drive}, where the window keeps its copy of them, has "
    "{free} GiB free; MetaPool keeps {floor} GiB free there. The analysis is complete and its results stay in "
    "Linux: free space on that drive, then press “Resume” to copy them.",
    "Windows result transfer/verification: {reason}",
    "Result transfer/verification: {reason}",
    "MetaPool's worker did not start. {reason}",
    "WorkerError: {reason}",
    "JobError: {reason}",
    # an analysis in turns (wsl_worker.release_run, plan_turns; greedy_jobs.COPY_ROOM_REFUSAL)
    'The results of this analysis take {size} GiB, and drive {drive}, where the window keeps its copy of them, has {free} GiB free; MetaPool keeps {floor} GiB free there. The analysis is complete and its results stay in Linux: free space on that drive, then select the analysis in Jobs and press “Resume” or “Show result” to copy them.',
    "The window's copies of the results of this analysis need up to {size} GiB on drive {drive}, which has {free} GiB free; MetaPool keeps {floor} GiB free there, and space freed inside Linux does not reach that drive. Free space on that drive, then resume the analysis.",
    "The results of this analysis were deleted from Linux after the window's copy of them had been verified: an analysis in turns frees the disk for its next turn. They cannot be fetched from Linux again; the window's copy holds them, and so does the folder they were saved to, if one was chosen.",
    "The window's copy of this analysis is missing or damaged, and its results were deleted from Linux after that copy had been verified (an analysis in turns). Restore the folder {folder} from a backup, or open the results saved to the chosen folder.",
    "The window's copy of this analysis is missing; nothing was deleted",
    "The window's copy belongs to another job; nothing was deleted",
    'Only a completed analysis can be released',
    "Releasing an analysis needs the window's registered result cache",
    'The window has no verified copy of this analysis; its results stay in Linux',
    'This Linux runtime cannot run an analysis in turns; update MetaPool',
    'An analysis in turns takes 1 to {most} samples',
    # a turn kept only in the folder it was saved to (wsl_client.move_window_copy, results/folder.py)
    "The results of this analysis are kept only in the folder {folder}, where they were saved and checked (an "
    "analysis in turns); neither the window nor Linux keeps a copy. That folder cannot be read as it was saved: "
    "{reason}. Connect the drive that holds it, or restore the folder from a backup, then press “Refresh”.",
    "The saved copy lacks the file {name}",
    "The saved copy differs from the job's certificate in the file {name}",
    "The saved folder is missing: {folder}",
    "The window's copy differs from its verified receipt; nothing was deleted",
    "The window has no verified copy of this analysis; nothing was deleted",
    "The record of results kept in their folder was changed",
    "The record of results kept in their folder belongs to another job or runtime",
    "The results of this analysis are kept in another folder: {folder}",
    "The saved folder is inside the window's own copies of results; nothing was deleted",
    "The file {name} of the saved copy is open in another program",
    "The saved copy changed while it was checked, in the file {name}",
    "This is not the folder of a completed MetaPool analysis",
    "Choose a folder outside the analysis results",
    "The copy differs from its source file: {name}",
    "The file {name} was changed after the analysis had ended; nothing was saved",
    "Too many results folders of this analysis in the selected place",
    # MetaCleaner host databases (cleaner/host.py writes English)
    "chromosomes and mitochondrion",
    "chromosomes, mitochondrion, unplaced and other",
    "everything",
    "No header says «chromosome»: every sequence is kept",
    "No mitochondrion (MT) in this FASTA: its reads would stay in the cleaned files; add the host's MT sequence "
    "(often only the RefSeq/GCF copy has it)",
    # «Debug…»: deleting what analyses leave on the Linux disk (runtime/cleanup.py) and compacting it
    # (platform/compact.py); a store lock refused
    'A completed analysis is not deleted here: its Linux copy is freed once the window holds a verified copy of its results',
    'Another MetaPool window, the MetaPool command line or a database build is running; close it, then delete again',
    'A job of this runtime cannot be read, so no copy of reads is deleted; delete that job first',
    'This analysis was created a few minutes ago and may be about to start; try again later',
    'Only a completed analysis has working files to free; this one did not complete',
    'There is no runtime {name}',
    'A MetaPool window is connected to {name}; close it, then delete again',
    'Analysis is already owned by a running worker',
    'The file of the Linux disk of {name} is not registered in Windows; nothing was compacted',
    "Windows still holds MetaPool's Linux disk after «wsl --shutdown»: a WSL window, Docker or another program that uses WSL is open. Close it and compact again; nothing was compacted.",
    'Administrator rights were not given, so the Linux disk was not compacted',
    'Windows could not start diskpart as administrator (error {code}); nothing was compacted',
    'diskpart could not compact the Linux disk (exit code {code}); the disk is as it was. diskpart said: {said}',
    'The path of the Linux disk has characters diskpart cannot read from a script, and no Latin name for it could be made: {path}. Compact it by hand as docs/read_only_disk.md says; nothing was compacted.',
    'Cannot open the Linux disk {disk} (Windows error {error}); nothing was compacted',
    'This Linux runtime cannot show what analyses leave on its disk; update MetaPool to use «Debug…»',
    # «Debug…»: deletions that fail or stop part way, copies of reads being taken, a job
    # running in an older runtime; one compaction at a time, a disk left attached
    "This job's folder is a link or not a folder; nothing was deleted",
    'An analysis is running in {name}; let it end, then delete again',
    'A copy of reads is being taken for a new analysis right now; delete the copies of reads again in a moment',
    'Nothing was deleted: {error}',
    'A deletion failed and part of it could not be put back ({error}); that part is under «Deletions cut short»',
    'Moved to «Deletions cut short», but not all of it was deleted ({error}); delete «Deletions cut short» to finish',
    'diskpart could not compact the Linux disk (exit code {code}), and Windows still holds its file: it may still be attached. Detach it in Disk Management (Action, Detach VHD) or restart Windows before MetaPool connects to Linux again. diskpart said: {said}',
    'Another MetaPool window is compacting the Linux disk now; wait until it ends',
    "Windows' System32 folder was not found; nothing was compacted",
]


def _pattern(template: str) -> re.Pattern:
    parts = re.split(r"\{(\w+)\}", template)
    regex = "".join(f"(?P<{part}>.*)" if index % 2 else re.escape(part) for index, part in enumerate(parts))
    return re.compile(regex, re.DOTALL)


@cache
def _runtime_patterns() -> list:
    russian = locale("ru")[1]
    return [(_pattern(en), _pattern(russian.get(en, en)), en) for en in RUNTIME]


MESSAGES = {"reason", "error", "detail", "where"}       # what in a message is one itself; a sample's name is never translated


def translate_runtime(message: str, code: str) -> str:
    """A message from outside the window, in the requested language."""
    if not isinstance(message, str) or not message:
        return message
    for en_pattern, ru_pattern, en in _runtime_patterns():
        for pattern in (en_pattern, ru_pattern):
            match = pattern.fullmatch(message)
            if match:
                target = without_wsl(en if code == "en" else locale(code)[1].get(en) or en)
                values = {name: translate_runtime(value, code) if name in MESSAGES else value
                          for name, value in match.groupdict().items()}
                return target.format(**values)
    return message


def runtime(message: str) -> str:
    return translate_runtime(message, _language)
