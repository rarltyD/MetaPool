"""Window languages: English source strings in the code, every language in gui/locales/<code>.py."""
import ast
from pathlib import Path
import re
import string
import tempfile
import unittest

import no_boxes  # noqa: F401  (a message box nobody expects fails the test)
from metapool.gui import i18n
from metapool.gui.locales import ru

SRC = Path(__file__).resolve().parents[2] / "src" / "metapool"
APP = SRC / "gui" / "app.py"
# The MetaCleaner window follows the same rule; so does an analysis in turns.
WINDOWS = (APP, SRC / "cleaner" / "gui.py", *(SRC / "gui" / name for name in (
    "program.py", "shell.py", "start.py", "run_log.py", "turn_runner.py", "debug_window.py", "trim_window.py")))
# MetaGenus and the trimming say everything through core/words.py: their windows, their reports and what Linux tells the window.
SAID = tuple(sorted(path for package in ("genus", "trim") for path in (SRC / package).glob("*.py")))
CYRILLIC = re.compile("[А-Яа-яЁё]")


def fields(text: str) -> set[str]:
    return {name for _, name, _, _ in string.Formatter().parse(text) if name}


def edges(text: str) -> tuple[str, str]:
    return text[:len(text) - len(text.lstrip())], text[len(text.rstrip()):]


def window_literals() -> list[tuple[str, int, str]]:
    """(file, line, text) of every literal passed to t() or translate() in the window code, and to words.py's in genus/ and trim/."""
    found = []
    for path in (*WINDOWS, *SAID):
        shown = {"t", "translate"} | ({"Text", "GenusError", "TrimError", "say"} if path in SAID or path.name == "trim_window.py" else set())
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", None)
                if name in shown and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                    found.append((path.name, node.lineno, node.args[0].value))
    return found


def label_constants() -> list[str]:
    """Window labels kept in module constants of gui/app.py and shown through t(variable)."""
    from metapool.gui import app
    labels = list(app.STATE_LABELS.values()) + list(app.MODE_LABELS) + [title for _, title in app.TAXA_LEVELS]
    labels += list(app.RANK_EXPORTS) + [app.BATCH_EXPORT, app.ALL_SAMPLES] + list(app.COMPARE_CATEGORIES.values())
    labels += [title for title, _ in app.READ_FILETYPES] + list(app.METHOD_LABELS) + list(app.GROUP_LABELS.values())
    # the sample comparison's report and chart get their texts from the window (results/compare_report.py).
    from metapool.results.compare_report import TEXTS
    from metapool.trim.provenance import CLEANED_BEFORE
    from metapool.trim.report import REASONS
    return labels + list(TEXTS) + genus_constants() + list(REASONS.values()) + [CLEANED_BEFORE]


def genus_constants() -> list[str]:
    """MetaGenus: what the settings are, and the texts report.html is made of."""
    from dataclasses import fields as settings_of
    from metapool.genus import report, route
    said = [item.metadata for item in settings_of(route.Settings) if item.metadata]
    return [text for one in said for text in (one["text"], one["part"], *one["otherwise"].values()) if text] + [*report.SCRIPT_TEXTS]


class TranslationCoverageTests(unittest.TestCase):
    """Every window text is English in the code and has every language; nothing stays Russian."""

    def test_the_code_has_no_cyrillic(self):
        found = []
        for path in SRC.rglob("*.py"):
            if "locales" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            names = set()
            if path.name == "i18n.py":  # language names in their own scripts (Russian, Kazakh)
                names = {id(node) for statement in tree.body if isinstance(statement, ast.Assign)
                         and getattr(statement.targets[0], "id", "") == "LANGUAGES" for node in ast.walk(statement)}
            found += [(path.name, node.lineno) for node in ast.walk(tree)
                      if isinstance(node, ast.Constant) and isinstance(node.value, str)
                      and CYRILLIC.search(node.value) and id(node) not in names]
            found += [(path.name, number) for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
                      if "#" in line and CYRILLIC.search(line.split("#", 1)[1])]
        self.assertEqual(found, [], "Code, comments and docstrings are English")

    def test_every_window_text_is_in_russian(self):
        literals = window_literals()
        self.assertGreater(len(literals), 400)
        missing = [(name, line, text[:60]) for name, line, text in literals if text not in ru.WINDOW]
        missing += [("constants", 0, text[:60]) for text in label_constants() if text not in ru.WINDOW]
        self.assertEqual(missing, [], "English text without its Russian (and other) translations")

    def test_no_stale_strings(self):
        used = {text for _, _, text in window_literals()} | set(label_constants())
        self.assertEqual(sorted(set(ru.WINDOW) - used), [], "A translated string the window no longer shows")

    def test_placeholders_match(self):
        for english, russian in ru.WINDOW.items():
            self.assertEqual(fields(russian), fields(english), english[:60])
            self.assertIsNone(CYRILLIC.search(english), english[:60])

    def test_runtime_messages_both_ways(self):
        self.assertEqual(set(ru.RUNTIME), set(i18n.RUNTIME))
        for english in i18n.RUNTIME:
            self.assertEqual(fields(ru.RUNTIME[english]), fields(english), english[:60])
            self.assertIsNone(CYRILLIC.search(english), english[:60])
        cases = [("Searching part 2 of 3", "Анализ части 2 из 3"),
                 ("Analysis stopped: Searching part 2 of 3", "Анализ остановлен: Анализ части 2 из 3"),
                 ("Greedy: objects 1–32 of 40; Greedy: query 7, part p2",
                  "Greedy: объекты 1–32 из 40; Greedy: запрос 7, часть p2"),
                 ("File “a.fq” (R2): Input a.fq is not UTF-8 text at line 1",
                  "Файл «a.fq» (R2): Input a.fq is not UTF-8 text at line 1"),
                 # the passes of Greedy by levels; the pass with parts kept is not read as the shorter one
                 ("Greedy levels: pass 1B, 3 of 6 parts kept from the stopped run, 2 parts at once",
                  "Greedy по уровням: проход 1B, из остановленного запуска сохранено частей: 3 из 6; "
                  "одновременно частей: 2"),
                 ("Greedy levels: pass 1B, 2 parts at once", "Greedy по уровням: проход 1B, одновременно частей: 2"),
                 ("Greedy levels: pass 2B, 45% of its requests answered (3 of 6 parts done)",
                  "Greedy по уровням: проход 2B, отвечено 45 % запросов (готово частей: 3 из 6)"),
                 ("Greedy levels: pass 3T, part0004 done (4 of 6)",
                  "Greedy по уровням: проход 3T, часть part0004 готова (4 из 6)"),
                 ("Greedy levels: objects 1–2000; final replay",
                  "Greedy по уровням: объекты 1–2000; итоговый пересчёт"),
                 ("unknown technical text", "unknown technical text")]
        for english, russian in cases:
            self.assertEqual(i18n.translate_runtime(english, "ru"), russian)
            # An early runtime wrote the Russian side; English mode shows English.
            self.assertEqual(i18n.translate_runtime(russian, "en"), english)
            self.assertEqual(i18n.translate_runtime(english, "en"), english)
        # a sample may be called as a word of ours is: its name is what the user gave
        self.assertEqual(i18n.translate_runtime("File “everything” (R1): Job prepared", "ru"), "Файл «everything» (R1): Задание подготовлено")

    def test_readiness_warnings_of_this_and_older_runtimes(self):
        """Every fixed warning the worker writes (runtime/jobs.py) is translated, and so are the MEM and
        Greedy warnings of the runtimes before it, which still say «verified on small data»."""
        tree = ast.parse((SRC / "runtime" / "jobs.py").read_text(encoding="utf-8"))
        written = [node.args[0].value for node in ast.walk(tree)
                   if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "append"
                   and getattr(node.func.value, "id", "") == "warnings"
                   and node.args and isinstance(node.args[0], ast.Constant)]
        self.assertGreaterEqual(len(written), 4)
        self.assertTrue(any("nr_euk 2023 in 47 parts" in text for text in written))
        older = [text for text in i18n.RUNTIME if text.startswith(("MEM replay is verified on small data",
                                                                    "Greedy frontier is verified on small data"))]
        self.assertEqual(len(older), 2)
        self.assertFalse(set(older) & set(written))
        for code in ("ru", *i18n.LOCALES):
            for english in written + older:
                self.assertNotEqual(i18n.translate_runtime(english, code), english, f"{code}: {english[:50]}")

    def test_language_switch_and_preference(self):
        try:
            i18n.set_language("ru")
            self.assertEqual(i18n.t("Stop"), "Остановить")
            i18n.set_language("en")
            self.assertEqual(i18n.t("Stop"), "Stop")
            self.assertEqual(i18n.t("Parts: {done} / {total}", done=1, total=3), "Parts: 1 / 3")
            self.assertEqual(i18n.t("text without translation"), "text without translation")
            with self.assertRaises(ValueError):
                i18n.set_language("xx")
            with tempfile.TemporaryDirectory() as folder:
                self.assertEqual(i18n.load_preference(folder), "en")
                i18n.save_preference(folder, "ru")
                self.assertEqual(i18n.load_preference(folder), "ru")
                for broken in ("{broken", '{"language": []}', '{"language": 5}', "[]"):
                    (Path(folder) / "work" / "gui-settings.json").write_text(broken, encoding="utf-8")
                    self.assertEqual(i18n.load_preference(folder), "en")
        finally:
            i18n.set_language("ru")


class OtherLanguagesTests(unittest.TestCase):
    """Russian (the original) and eight more languages (gui/locales), the others machine translations."""

    def test_every_language_has_every_string(self):
        self.assertEqual(set(i18n.LANGUAGES), {"en", "ru", *i18n.LOCALES})
        for code in ("ru", *i18n.LOCALES):
            window, runtime = i18n.locale(code)
            self.assertEqual(set(window), set(ru.WINDOW), code)
            self.assertEqual(set(runtime), set(i18n.RUNTIME), code)
            pairs = [(english, ru.WINDOW[english], window[english]) for english in ru.WINDOW]
            pairs += [(english, ru.RUNTIME[english], runtime[english]) for english in i18n.RUNTIME]
            for english, russian, text in pairs:
                where = f"{code}: {english[:50]}"
                self.assertTrue(text.strip(), where)
                self.assertEqual(fields(text), fields(english), where)
                if code in i18n.CYRILLIC_LOCALES:  # Kazakh: Cyrillic, but not the Russian text itself
                    if len(russian.split()) >= 4:  # short terms are often the same words
                        self.assertNotEqual(text.strip(), russian.strip(), where)
                elif code != "ru":
                    self.assertIsNone(CYRILLIC.search(text), where)
                self.assertEqual(edges(text), edges(english), where)  # labels are glued together
                for name in ("MetaPool", "MetaCleaner", "MetaGenus"):
                    if name in english:
                        self.assertIn(name, text, where)  # the names are never translated
                text.format(**{name: "x" for name in fields(english)})

    def test_t_and_runtime_in_another_language(self):
        try:
            i18n.set_language("de")
            self.assertEqual(i18n.t("Stop"), "Anhalten")
            self.assertEqual(i18n.t("Parts: {done} / {total}", done=1, total=3), "Teile: 1 / 3")
            self.assertEqual(i18n.t("text without translation"), "text without translation")
            self.assertEqual(i18n.translate("Stop", "ja"), "停止")
            # The worker writes English; an early runtime wrote Russian; nested fields too.
            self.assertEqual(i18n.translate_runtime("Searching part 2 of 3", "de"), "Teil 2 von 3 wird durchsucht")
            self.assertEqual(i18n.translate_runtime("Анализ части 2 из 3", "fr"), "Recherche dans la partie 2 sur 3")
            self.assertEqual(i18n.translate_runtime("Analysis stopped: Searching part 2 of 3", "es"),
                             "Análisis detenido: Buscando en la parte 2 de 3")
            self.assertEqual(i18n.translate_runtime("unknown technical text", "zh"), "unknown technical text")
            # a worker's refusal behind the client's prefix and its error type is translated too
            from metapool.runtime.wsl_worker import EXPORT_SPACE_MESSAGE
            self.assertIn(EXPORT_SPACE_MESSAGE, i18n.RUNTIME)
            refusal = EXPORT_SPACE_MESSAGE.format(size="1.5", drive="G:", free="4.2", floor="4.0")
            shown = i18n.translate_runtime("Windows result transfer/verification: WorkerError: " + refusal, "ru")
            self.assertTrue(shown.startswith("Перенос результата в Windows и его проверка: WorkerError: "
                                             "Результаты этого анализа занимают 1.5 GiB, а на диске G:"), shown)
            self.assertEqual(i18n.translate_runtime("JobError: Searching part 2 of 3", "de"),
                             "JobError: Teil 2 von 3 wird durchsucht")
            # the messages of an analysis in turns, as the window gets them
            from metapool.platform.wsl_client import RELEASED_COPY_MESSAGE
            from metapool.runtime.greedy_jobs import COPY_ROOM_REFUSAL
            from metapool.runtime.wsl_worker import RELEASED_MESSAGE
            for message in (RELEASED_COPY_MESSAGE, COPY_ROOM_REFUSAL, RELEASED_MESSAGE):
                self.assertIn(message, i18n.RUNTIME)
            shown = i18n.translate_runtime("Windows result transfer/verification: WorkerError: " + RELEASED_MESSAGE, "ru")
            self.assertTrue(shown.startswith("Перенос результата в Windows и его проверка: WorkerError: Результаты "
                                             "этого анализа удалены из Linux"), shown)
            refusal = COPY_ROOM_REFUSAL.format(size="2.0", drive="D:", free="5.1", floor="4.0")
            shown = i18n.translate_runtime("JobError: " + refusal, "ko")
            self.assertTrue(shown.startswith("JobError: 이 분석 결과에 대해 창이 만드는 사본에는 드라이브 D:에 최대 2.0 GiB"), shown)
            shown = i18n.translate_runtime(RELEASED_COPY_MESSAGE.format(folder=r"C:\cache\run-1"), "de")
            self.assertIn(r"Stellen Sie den Ordner C:\cache\run-1 aus einer Sicherung", shown)
            # a turn kept only in its saved folder; the reason is translated too
            from metapool.platform.wsl_client import MOVED_COPY_MESSAGE
            self.assertIn(MOVED_COPY_MESSAGE, i18n.RUNTIME)
            moved = MOVED_COPY_MESSAGE.format(folder=r"D:\out\MetaPool_run-1",
                                              reason="The saved copy lacks the file raw/greedy_coverage.jsonl")
            shown = i18n.translate_runtime("Windows result transfer/verification: " + moved, "ru")
            self.assertTrue(shown.startswith("Перенос результата в Windows и его проверка: Результаты этого анализа "
                                             r"хранятся только в папке D:\out\MetaPool_run-1"), shown)
            self.assertIn("В сохранённой копии нет файла raw/greedy_coverage.jsonl", shown)
            self.assertIn("In der gespeicherten Kopie fehlt die Datei raw/greedy_coverage.jsonl",
                          i18n.translate_runtime(moved, "de"))
            # the refusals of a move: a file changed while held, or held elsewhere
            for reason, russian in (("The saved copy changed while it was checked, in the file raw/summary.json",
                                     "Сохранённая копия изменилась во время проверки — в файле raw/summary.json"),
                                    ("The file report/objects.tsv of the saved copy is open in another program",
                                     "Файл report/objects.tsv сохранённой копии открыт в другой программе")):
                self.assertIn(russian, i18n.translate_runtime(MOVED_COPY_MESSAGE.format(folder="D:\\x", reason=reason),
                                                              "ru"))
            self.assertEqual(i18n.translate_runtime("The saved folder is inside the window's own copies of results; "
                                                    "nothing was deleted", "ru"),
                             "Сохранённая папка лежит внутри собственных копий результатов окна; ничего не удалено")
        finally:
            i18n.set_language("ru")

    def test_the_build_memory_refusals_are_translated(self):
        # a refusal names the limit that binds; the window gets it inside the build's failure
        from metapool.database.sizing import GIB, mkbwt_threads
        part = (66_643_540_827, 70_729_396_090, 181_197_522)  # nr_euk 2026, part0002
        refusals = {}
        for name, available, budget in (("limit", 249 * GIB, 64 * GIB), ("free", 64 * GIB, None)):
            with self.assertRaises(ValueError) as caught:
                mkbwt_threads(*part, 15, available, budget)
            refusals[name] = f"Index part0002 (66,643,540,827 letters) {caught.exception}"  # as lean_build says it
        failure = ("Database build failed: {error}. The staging /home/u/.db.lean-building is kept: the same command "
                   "continues it")
        shown = i18n.translate_runtime(failure.format(error=refusals["limit"]), "ru")
        self.assertIn("Индексу part0002 (66,643,540,827 букв) нужен лимит Kaiju не меньше 187.0 GiB даже с одним "
                      "потоком (прогноз ~124.6 GiB и запас на его погрешность), а не 64.0 GiB. Увеличьте лимит Kaiju",
                      shown)
        self.assertNotIn("Database build failed", shown)
        shown = i18n.translate_runtime(refusals["free"], "ru")
        self.assertTrue(shown.startswith("Индексу part0002 (66,643,540,827 букв) нужно ~124.6 GiB даже с одним "
                                         "потоком, а свободно 64.0 GiB (из них 4.0 GiB — запас)"), shown)
        for code in ("de", "es", "fr", "ja", "kk", "ko", "pt", "zh"):
            for refusal in refusals.values():
                self.assertNotIn("even with one thread", i18n.translate_runtime(refusal, code), code)

    def test_a_missing_string_falls_back_to_english(self):
        window, _ = i18n.locale("fr")
        saved = window.pop("Stop")
        try:
            self.assertEqual(i18n.translate("Stop", "fr"), "Stop")
        finally:
            window["Stop"] = saved

    def test_the_language_of_the_window_picks_its_font(self):
        import tkinter as tk
        from tkinter import font as tkfont
        from metapool.gui import theme
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"no display: {error}")
        try:
            available = set(tkfont.families(root))
            for code in ("zh", "ja", "ko", "fr", "ru"):
                i18n.set_language(code)
                wanted = [name for name in theme.FAMILIES.get(code, ()) + (theme.FAMILY,) if name in available]
                expected = wanted[0] if wanted else tkfont.nametofont("TkDefaultFont").actual("family")
                self.assertEqual(theme._family(theme._look(root)), expected, code)
        finally:
            root.destroy()
            i18n.set_language("ru")

    def test_the_import_tool_refuses_broken_lines(self):
        import importlib.util
        path = SRC.parents[1] / "scripts" / "locale_strings.py"
        spec = importlib.util.spec_from_file_location("locale_strings_test", path)
        tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tool)
        english = "Parts in memory at once: {value}"
        self.assertIn(english, ru.WINDOW)
        self.assertEqual(tool.problems("W1", english, "Teile im Speicher: {value}"), [])
        self.assertTrue(tool.problems("W1", english, "Teile im Speicher: {wert}"))
        self.assertTrue(tool.problems("W1", english, "Части: {value}"))
        self.assertTrue(tool.problems("W1", english, "  "))
        self.assertTrue(tool.problems("W1", "MetaPool {version} run log", "Journal {version}"))
        self.assertEqual(tool.problems("W1", english, "Частей в памяти: {value}", code="ru"), [])  # Russian is Cyrillic
        self.assertEqual(tool.edges(" — {share} % of the limit", "— {share} % du plafond "), " — {share} % du plafond")
        self.assertEqual(tool.unescape("a\\nb\\\\n"), "a\nb\\n")
        numbered = tool.sources()
        self.assertEqual(numbered["W1"][1], next(iter(ru.WINDOW)))
        self.assertEqual(numbered["R1"][1], i18n.RUNTIME[0])


class NumberTests(unittest.TestCase):
    def test_a_number_is_written_as_the_language_writes_it(self):
        for code, whole, part, share in (("en", "1,234,567", "1,234.5", "71.3%"), ("ja", "1,234,567", "1,234.5", "71.3%"),
                                         ("ru", "1 234 567", "1 234,5", "71,3 %"), ("de", "1 234 567", "1 234,5", "71,3 %"),
                                         ("pt", "1 234 567", "1 234,5", "71,3%")):
            with self.subTest(code):
                said = [i18n.number(1234567, code=code), i18n.number(1234.5, 1, code), i18n.percent(71.3, 1, code)]
                self.assertEqual([text.replace("\u00a0", " ") for text in said], [whole, part, share])
                self.assertTrue(all(" " not in text for text in said))      # a line is never broken inside a number
        self.assertEqual(i18n.written("-2.1e-05", "ru"), "-2,1e-05")

    def test_the_windows_language_is_the_usual_one(self):
        self.addCleanup(i18n.set_language, i18n.language())
        i18n.set_language("ru")
        self.assertEqual(i18n.percent(0.25, 2), "0,25\u00a0%")
        i18n.set_language("en")
        self.assertEqual(i18n.number(1000), "1,000")


if __name__ == "__main__":
    unittest.main()
