"""The command line's own logic (jobs are checked in WSL: tests/runtime/check_cli.py)."""
import io
import json
from pathlib import Path, PurePosixPath
import tempfile
from types import SimpleNamespace
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from metapool import cli
from metapool.platform.unfinished import claims_of
from metapool.runtime.selection import NO_BUILD, auto_build

UPSTREAM, MEM, GREEDY = "upstream-build", "mem-build", "greedy-build"
ENGINES = {UPSTREAM: {}, MEM: {"patchset": "global-search-mem-lengths-v1"}, GREEDY: {"patchset": "frontier"}}


class CliTests(unittest.TestCase):
    def test_windows_paths_are_read_as_mounted_drives(self):
        as_posix = lambda text: PurePosixPath(cli.linux_path(text).as_posix()).as_posix()  # noqa: E731
        self.assertEqual(as_posix("C:\\Users\\user\\MetaPool тест\\reads.fq.gz"), "/mnt/c/Users/user/MetaPool тест/reads.fq.gz")
        self.assertEqual(as_posix("g:/data/x.fna"), "/mnt/g/data/x.fna")
        self.assertEqual(as_posix("/home/metapool/x.fna"), "/home/metapool/x.fna")
        self.assertEqual(as_posix("reads/x.fna"), "reads/x.fna")
        self.assertEqual(as_posix("C:relative"), "C:relative")  # not an absolute Windows path

    def test_letter_version(self):
        with patch.object(cli, "__version__", "1.2.3.8"):
            self.assertEqual(cli.display_version(), "1.2.3h")
        with patch.object(cli, "__version__", "1.3.0"):
            self.assertEqual(cli.display_version(), "1.3.0")
        with patch.object(cli, "__version__", "1.3.0b1"):  # the window shows the same
            self.assertEqual(cli.display_version(), "1.3.0-beta")

    def test_build_and_execution_for_a_database(self):
        pinned = {"upstream": UPSTREAM, "greedy": GREEDY}
        self.assertEqual(auto_build(ENGINES, 1, "mem", pinned), (UPSTREAM, "monolithic"))
        self.assertEqual(auto_build(ENGINES, 1, "greedy", pinned), (UPSTREAM, "monolithic"))
        self.assertEqual(auto_build(ENGINES, 4, "mem", pinned), (MEM, "mem_replay"))
        self.assertEqual(auto_build(ENGINES, 4, "greedy", pinned), (GREEDY, "greedy_replay"))
        with self.assertRaisesRegex(ValueError, NO_BUILD):
            auto_build({UPSTREAM: {}}, 4, "greedy", {"upstream": UPSTREAM})

    def test_a_database_must_suit_the_method(self):
        # like the window, before a job is made
        cli.check_method("one", {"parts": [{}]}, "monolithic")
        cli.check_method("six", {"parts": [{}] * 6, "methods": {"methods": ["parts"]}}, "mem_replay")
        old = {"parts": [{}] * 3, "methods": {"methods": [], "not_for": {
            "parts": "no protein records of the parts (built by an early version of MetaPool): build it again"}}}
        with self.assertRaisesRegex(cli.Refused, "not for the method 'parts': no protein records"):
            cli.check_method("old", old, "greedy_replay")
        with self.assertRaisesRegex(cli.Refused, "not for the method 'whole'"):
            cli.check_method("six", {"parts": [{}] * 6, "methods": {"methods": ["parts"]}}, "monolithic")

    def test_the_run_id_option_does_not_replace_the_command(self):
        args = cli.parser().parse_args(["compare", "--run", "20261115-1", "--kaiju-out", "other.out"])
        self.assertIs(args.handler, cli.command_compare)
        self.assertEqual(args.run, "20261115-1")
        self.assertIs(cli.parser().parse_args(["run", "--db", "x", "-1", "a", "--out", "o"]).handler, cli.command_run)

    def test_a_comparison_reads_only_what_the_certificate_pins(self):
        from metapool.engines.kaiju.registry import sha256_file
        from metapool.results.ranks import SUMMARY_RANKS
        with tempfile.TemporaryDirectory() as folder:
            run, database = Path(folder).resolve(), object()        # as the store gives it; GitHub's temporary folder has a short name
            kaiju = run / "results/kaiju"
            kaiju.mkdir(parents=True)
            (run / "manifest.json").write_text("{}", encoding="utf-8")
            names = ["kaiju.out", *(f"summary_{rank}.tsv" for rank in SUMMARY_RANKS)]
            for name in names:
                (kaiju / name).write_text(name, encoding="utf-8")

            def certify(names):
                (run / "results/completion.json").write_text(json.dumps({
                    "manifest_sha256": sha256_file(run / "manifest.json"),
                    "files": {f"kaiju/{name}": {"sha256": sha256_file(kaiju / name)} for name in names}}), encoding="utf-8")
            service = SimpleNamespace(controller=SimpleNamespace(
                load=lambda run_id: {"state": "completed", "manifest": {}}, store=SimpleNamespace(paths=lambda run_id: (run, None)),
                finished_database=lambda manifest: database))
            certify(names)
            self.assertEqual(cli.finished_result(service, "r", None), (run, database, kaiju))
            certify(names[:-1])
            with self.assertRaisesRegex(cli.Refused, "certificate does not pin kaiju/summary_"):
                cli.finished_result(service, "r", None)
            certify(names)
            (kaiju / "kaiju.out").write_text("changed", encoding="utf-8")
            with self.assertRaisesRegex(cli.Refused, "kaiju.out changed since the analysis finished"):
                cli.finished_result(service, "r", None)

    def test_samples_from_options_and_from_a_table(self):
        # the files of this test live on a Windows drive: paths are taken as they are
        with tempfile.TemporaryDirectory() as folder, patch.object(cli, "linux_path", Path):
            root = Path(folder)
            for name in ("a_R1.fq.gz", "a_R2.fq.gz", "b_R1.fq.gz", "b_R2.fq.gz", "single.fna"):
                (root / name).write_bytes(b"x")
            parse = cli.parser().parse_args
            base = ["run", "--db", "d", "--out", str(root)]
            samples, labels = cli.read_samples(parse(base + ["-1", str(root / "single.fna")]))
            self.assertEqual((samples, labels), ([(root / "single.fna", None)], ["single"]))
            samples, labels = cli.read_samples(parse(base + ["-1", str(root / "a_R1.fq.gz"), "-2", str(root / "a_R2.fq.gz"),
                                                             "-1", str(root / "b_R1.fq.gz"), "-2", str(root / "b_R2.fq.gz")]))
            self.assertEqual(samples, [(root / "a_R1.fq.gz", root / "a_R2.fq.gz"), (root / "b_R1.fq.gz", root / "b_R2.fq.gz")])
            self.assertEqual(labels, ["a_R1", "b_R1"])
            (root / "batch.tsv").write_text("# comment\nfirst\ta_R1.fq.gz\ta_R2.fq.gz\n\nfirst\tb_R1.fq.gz\tb_R2.fq.gz\n", encoding="utf-8")
            samples, labels = cli.read_samples(parse(base + ["--samples", str(root / "batch.tsv")]))
            self.assertEqual(samples, [(root / "a_R1.fq.gz", root / "a_R2.fq.gz"), (root / "b_R1.fq.gz", root / "b_R2.fq.gz")])
            self.assertEqual(labels, ["first", "first (2)"])  # equal labels stay distinct
            refused = {"no reads": base,
                       "a -1 without its -2": base + ["-1", str(root / "a_R1.fq.gz"), "-1", str(root / "b_R1.fq.gz"),
                                                      "-2", str(root / "a_R2.fq.gz")],
                       "table and options": base + ["--samples", str(root / "batch.tsv"), "-1", str(root / "single.fna")],
                       "missing file": base + ["-1", str(root / "absent.fq")]}
            (root / "mixed.tsv").write_text("one\ta_R1.fq.gz\ta_R2.fq.gz\ntwo\tsingle.fna\n", encoding="utf-8")
            refused["single and paired in one batch"] = base + ["--samples", str(root / "mixed.tsv")]
            (root / "bad.tsv").write_text("only-a-label\n", encoding="utf-8")
            refused["table line without a file"] = base + ["--samples", str(root / "bad.tsv")]
            refused["one file as both mates"] = base + ["-1", str(root / "a_R1.fq.gz"), "-2", str(root / "a_R1.fq.gz")]
            refused["one file in two samples"] = base + ["-1", str(root / "a_R1.fq.gz"), "-1", str(root / "b_R1.fq.gz"), "-1",
                                                         str(root / "a_R1.fq.gz")]
            (root / "again_R2.fq.gz").hardlink_to(root / "a_R1.fq.gz")
            refused["one file under two names"] = base + ["-1", str(root / "a_R1.fq.gz"), "-2", str(root / "again_R2.fq.gz")]
            for name, argv in refused.items():
                with self.subTest(case=name), self.assertRaises(cli.Refused):
                    cli.read_samples(parse(argv))

    def test_a_table_that_cannot_be_read_is_a_refusal(self):
        # an empty table was an IndexError, a table saved by Excel in the Windows code page a failure
        with tempfile.TemporaryDirectory() as folder, patch.object(cli, "linux_path", Path):
            root = Path(folder)
            (root / "empty.tsv").write_text("# label, R1, R2\n\n", encoding="utf-8")
            (root / "ansi.tsv").write_bytes("улей\ta.fq.gz\n".encode("cp1251"))
            for name, words in (("empty.tsv", "names no samples"), ("ansi.tsv", "not a UTF-8 text table"),
                                ("missing.tsv", "Cannot read the table of samples")):
                args = cli.parser().parse_args(["run", "--db", "d", "--out", str(root), "--samples", str(root / name)])
                with self.subTest(table=name), self.assertRaisesRegex(cli.Refused, words):
                    cli.read_samples(args)

    def test_database_by_id(self):
        databases = {"/r/databases/a": {"db_id": "a"}, "/r/databases/b": {"db_id": "b"}}
        self.assertEqual(cli.find_database(databases, "b"), ("/r/databases/b", {"db_id": "b"}))
        with self.assertRaisesRegex(cli.Refused, "there are: a, b"):
            cli.find_database(databases, "c")

    def test_newest_runtime(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            with self.assertRaises(cli.Refused):
                cli.newest_runtime(home)
            for name in ("metapool-wsl-runtime-v9", "metapool-wsl-runtime-v16", "metapool-wsl-runtime-v2", "metapool-wsl-runtime-vX"):
                (home / name).mkdir()
                (home / name / "worker-manifest.json").write_text("{}", encoding="utf-8")
            (home / "metapool-wsl-runtime-v17").mkdir()     # an installation cut short: no manifest yet
            self.assertEqual(cli.newest_runtime(home).name, "metapool-wsl-runtime-v16")

    def test_the_runtime_comes_from_the_option_then_the_environment_then_home(self):
        # a runtime in any folder, for a server or a conda install
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            (home / "metapool-wsl-runtime-v3").mkdir()
            (home / "metapool-wsl-runtime-v3/worker-manifest.json").write_text("{}", encoding="utf-8")
            with patch.dict(cli.os.environ, {}, clear=False), patch.object(cli.Path, "home", return_value=home):
                cli.os.environ.pop("METAPOOL_RUNTIME", None)
                self.assertEqual(cli.default_runtime(), home / "metapool-wsl-runtime-v3")
                cli.os.environ["METAPOOL_RUNTIME"] = "/srv/metapool/runtime"
                self.assertEqual(PurePosixPath(cli.default_runtime().as_posix()).as_posix(), "/srv/metapool/runtime")
                cli.os.environ["METAPOOL_RUNTIME"] = "C:\\MetaPool\\runtime"  # read as /mnt/c/… like --runtime
                self.assertEqual(PurePosixPath(cli.default_runtime().as_posix()).as_posix(), "/mnt/c/MetaPool/runtime")
                cli.os.environ["METAPOOL_RUNTIME"] = ""
                self.assertEqual(cli.default_runtime(), home / "metapool-wsl-runtime-v3")
            from types import SimpleNamespace
            from metapool.cleaner import cli as cleaner
            args = SimpleNamespace(hosts=None, runtime=None)
            with patch.object(cleaner, "default_runtime", return_value=Path("/r")):
                self.assertEqual(cleaner.hosts_folder(args).as_posix(), "/r/hosts")

    def test_pip_and_conda_get_the_console_commands(self):
        import tomllib
        from metapool.cleaner import cli as cleaner
        from metapool.genus import cli as genus
        data = tomllib.loads((Path(__file__).resolve().parents[2] / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(data["project"]["scripts"], {"metapool": "metapool.cli:main",
                                                      "metacleaner": "metapool.cleaner.cli:main",
                                                      "metagenus": "metapool.genus.cli:main"})
        self.assertEqual(data["project"]["gui-scripts"], {"metapool-window": "metapool.gui.app:main"})
        self.assertTrue(callable(cli.main) and callable(cleaner.main) and callable(genus.main))

    def test_outside_linux_the_command_points_to_the_launcher(self):
        with patch.object(cli.sys, "platform", "win32"), redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(cli.main(["databases"]), cli.EXIT_REFUSED)
        self.assertIn("MetaPool-cli.cmd", stderr.getvalue())

    def test_a_refusal_is_exit_2_and_a_failure_exit_1(self):
        def refuse(args):
            raise cli.Refused("no such database")

        def fail(args):
            raise RuntimeError("engine stopped")
        for handler, code, text in ((refuse, cli.EXIT_REFUSED, "no such database"), (fail, cli.EXIT_FAILED, "failed: engine stopped")):
            with patch.object(cli.sys, "platform", "linux"), patch.object(cli, "command_databases", handler), \
                    redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(cli.main(["databases"]), code)
            self.assertIn(text, stderr.getvalue())


    def test_resume_continues_the_job_and_saves_its_folder(self):
        # `metapool resume RUN --out FOLDER` runs the same job again (finished parts are
        # kept by the job itself); a job owned by a running worker is refused, a stop is exit 130.
        from contextlib import contextmanager
        import hashlib
        from types import SimpleNamespace
        from metapool.platform.process import ProcessCancelled
        from metapool.runtime.jobs import JobError
        folder = Path(tempfile.mkdtemp())
        results = folder / "run" / "results"
        results.mkdir(parents=True)
        (results / "summary.json").write_text('{"objects": 7, "classified": 5}', encoding="utf-8")
        certificate = b'{"files": {"summary.json": {"sha256": "ab"}}}'
        (results / "completion.json").write_bytes(certificate)
        certified = {"summary.json": "ab", "completion.json": hashlib.sha256(certificate).hexdigest()}
        executed, held = [], []

        class Store:
            @contextmanager
            def acquire(self, run_id, wait=1.0):
                held.append((run_id, wait > 60))    # hours of search are not refused for a lock another one holds a moment
                yield
                held.append("let go")

        class Controller:
            on_progress = None
            outcome = None
            store = Store()

            def load(self, run_id):
                if run_id != "run-1":
                    raise JobError("missing")
                return {"state": "cancelled", "completed_parts": 2, "total_parts": 6,
                        "spec": {"database_root": "/db/nr_euk_2026_11_04", "mode": "mem_replay",
                                 "profile": {"mode": "mem"}, "engine_build_id": "b"}}

            def execute(self, run_id, cancel_event=None):
                executed.append(run_id)
                if self.outcome is not None:
                    raise self.outcome
                return results / "classification.tsv"

            def cancel(self):
                pass
        controller = Controller()
        saved = []
        service = SimpleNamespace(controller=controller)
        with patch.object(cli.sys, "platform", "linux"), patch.object(cli, "open_service", return_value=service), \
                patch.object(cli, "linux_path", side_effect=Path), \
                patch("metapool.results.folder.save_results_folder",
                      side_effect=lambda source, out, name, certified, claims: saved.append((source, name, certified, len(held)))
                      or out / f"MetaPool_{name}"), \
                redirect_stderr(io.StringIO()) as stderr, patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.assertEqual(cli.main(["resume", "run-1", "--out", str(folder / "out")]), 0)
            # saved under the job's lock, of the certificate's files with their SHA-256
            self.assertEqual((executed, saved), (["run-1"], [(results, "run-1", certified, 1)]))
            self.assertEqual(held, [("run-1", True), "let go"])
            self.assertIn("7 reads/pairs, 5 classified", stdout.getvalue())
            self.assertIn("resuming run-1 (cancelled, parts 2/6)", stderr.getvalue())
            self.assertEqual(cli.main(["resume", "nope", "--out", str(folder / "out")]), cli.EXIT_REFUSED)
            # an unusable --name is refused before anything runs, as in `run`
            self.assertEqual(cli.main(["resume", "run-1", "--out", str(folder / "out"), "--name", "a/b"]),
                             cli.EXIT_REFUSED)
            self.assertEqual(executed, ["run-1"])
            controller.outcome = JobError("Analysis is already owned by a running worker")
            self.assertEqual(cli.main(["resume", "run-1", "--out", str(folder / "out")]), cli.EXIT_REFUSED)
            controller.outcome = ProcessCancelled("Analysis was cancelled")
            self.assertEqual(cli.main(["resume", "run-1", "--out", str(folder / "out")]), cli.EXIT_STOPPED)
            self.assertIn("metapool resume run-1 --out", stderr.getvalue())
            # a failure names the run (with --quiet nothing else does)
            controller.outcome = JobError("Pinned database part changed")
            self.assertEqual(cli.main(["resume", "run-1", "--quiet", "--out", str(folder / "out")]), cli.EXIT_FAILED)
            self.assertIn("failed: Pinned database part changed (what is finished is kept: metapool resume run-1",
                          stderr.getvalue())
            controller.outcome = None
            with patch("metapool.results.folder.save_results_folder", side_effect=OSError(28, "No space left on device")):
                self.assertEqual(cli.main(["resume", "run-1", "--quiet", "--out", str(folder / "out")]), cli.EXIT_FAILED)
            self.assertIn("the analysis is finished, but its folder could not be saved", stderr.getvalue())
            self.assertIn("metapool export run-1 --out", stderr.getvalue())
            # a turn whose results the window has taken and deleted here: nothing is left to save, and it is said
            (results.parent / "release.json").write_text("{}", encoding="utf-8")
            self.assertEqual(cli.main(["resume", "run-1", "--quiet", "--out", str(folder / "out")]), cli.EXIT_REFUSED)
            self.assertIn("deleted from Linux after the window's copy", stderr.getvalue())
            self.assertEqual(len(saved), 1)

    def test_a_stop_while_the_job_is_prepared_is_not_lost(self):
        # Ctrl+C while the reads were hashed only set a flag of a controller that ran nothing yet, and the
        # analysis went on for hours
        import signal
        from types import SimpleNamespace
        from metapool.platform.process import ProcessCancelled
        folder = Path(tempfile.mkdtemp())
        steps = []

        class Controller:
            on_progress = None

            def create(self, spec, check_cancelled=None):
                check_cancelled()
                signal.raise_signal(signal.SIGINT)
                steps.append("hashed")
                check_cancelled()
                steps.append("created")
                return "run-2"

            def execute(self, run_id, cancel_event=None):
                steps.append("executed")

            def cancel(self):
                steps.append("cancel")
        args = SimpleNamespace(quiet=True, name=None, json=False)
        before = signal.getsignal(signal.SIGINT)
        with redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(cli.execute_and_save(args, Controller(), folder, create=object(), describe={}),
                             cli.EXIT_STOPPED)
        self.assertEqual(sorted(steps), ["cancel", "hashed"])   # a thread of its own cancels (below)
        self.assertIn("stopped before the analysis was made", stderr.getvalue())
        self.assertEqual(signal.getsignal(signal.SIGINT), before)

        class Late(Controller):  # ... and one that comes between the two reaches the job as its own event
            def create(self, spec, check_cancelled=None):
                signal.raise_signal(signal.SIGINT)
                return "run-2"

            def execute(self, run_id, cancel_event=None):
                if cancel_event.is_set():
                    raise ProcessCancelled("Analysis was cancelled")
        with redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(cli.execute_and_save(args, Late(), folder, create=object(), describe={}), cli.EXIT_STOPPED)
        self.assertIn("metapool resume run-2", stderr.getvalue())

    def test_a_stop_never_waits_for_a_lock_the_main_thread_holds(self):
        # the handler itself cancelled the job, and a signal that came while the main thread held the
        # controller's lock waited for that lock for good
        import signal
        import threading
        import time
        from types import SimpleNamespace
        from metapool.platform.process import ProcessCancelled
        guard, cancelled = threading.Lock(), []

        class Controller:
            on_progress = None

            def execute(self, run_id, cancel_event=None):
                with guard:
                    signal.raise_signal(signal.SIGINT)
                    self.reached = True
                deadline = time.monotonic() + 120
                while not cancel_event.is_set() and time.monotonic() < deadline:
                    time.sleep(0.01)
                raise ProcessCancelled("Analysis was cancelled")

            def cancel(self):
                with guard:
                    cancelled.append(threading.current_thread() is threading.main_thread())
        controller = Controller()
        args = SimpleNamespace(quiet=True, name=None, json=False)
        with redirect_stderr(io.StringIO()):
            self.assertEqual(cli.execute_and_save(args, controller, Path(tempfile.mkdtemp()), run_id="run-3", describe={}),
                             cli.EXIT_STOPPED)
        self.assertTrue(controller.reached)
        self.assertEqual(cancelled, [False])

        class Twice(Controller):    # the second one leaves at once
            def execute(self, run_id, cancel_event=None):
                signal.raise_signal(signal.SIGINT)
                signal.raise_signal(signal.SIGINT)
        with redirect_stderr(io.StringIO()), self.assertRaises(KeyboardInterrupt):
            cli.execute_and_save(args, Twice(), Path(tempfile.mkdtemp()), run_id="run-3", describe={})

    def test_a_terminal_that_closed_does_not_fail_the_job(self):
        class Gone(io.StringIO):
            def write(self, text):
                raise OSError(5, "Input/output error")
        with redirect_stderr(Gone()):
            cli.say("running 1/6")

    def test_export_saves_a_finished_result_and_never_searches(self):
        # `metapool export RUN --out FOLDER` saves the folder of
        # a completed job from its checked result; it refuses anything else and never executes.
        from contextlib import contextmanager
        from types import SimpleNamespace
        from metapool.runtime.jobs import JobError
        import hashlib
        folder = Path(tempfile.mkdtemp())
        results = folder / "run" / "results"
        results.mkdir(parents=True)
        summary_bytes = b'{"objects": 9, "classified": 4}'
        (results / "summary.json").write_bytes(summary_bytes)
        certificate = ('{"schema_version": 1, "files": {"summary.json": {"sha256": "%s"}}}'
                       % hashlib.sha256(summary_bytes).hexdigest()).encode()
        (results / "completion.json").write_bytes(certificate)
        calls = []

        class Store:
            busy = False

            @contextmanager
            def acquire(self, run_id):
                if self.busy:
                    raise JobError("Analysis is already owned by a running worker")
                calls.append(("lock", run_id))
                yield
                calls.append(("unlock", run_id))

        class Controller:
            store = Store()
            state = "completed"
            delivered = results / "classification.tsv"

            def load(self, run_id):
                if run_id != "run-1":
                    raise JobError("missing")
                return {"state": self.state, "spec": {"database_root": "/db/viruses", "mode": "greedy_replay",
                                                      "profile": {"mode": "greedy"}, "engine_build_id": "g",
                                                      "extra_samples": [["a", None]]}}

            def _completed_result(self, run_id):
                calls.append(("check", run_id))
                if isinstance(self.delivered, Exception):
                    raise self.delivered
                return self.delivered

            def execute(self, run_id):  # export must never get here
                raise AssertionError("export executed the job")
        controller = Controller()
        saved = []
        service = SimpleNamespace(controller=controller)
        out = folder / "out"

        def save(source, parent, name, certified, claims):
            self.assertEqual(claims, claims_of(results.parents[2]))     # what the runtime's killed commands left is known by them
            if getattr(save, "refuse", False):
                raise ValueError("The result has files its completion certificate does not list: report/extra.tsv")
            calls.append(("save", name))
            saved.append((source, parent, name, certified))
            return parent / f"MetaPool_{name}"
        with patch.object(cli.sys, "platform", "linux"), patch.object(cli, "open_service", return_value=service), \
                patch.object(cli, "linux_path", side_effect=Path), \
                patch("metapool.results.folder.save_results_folder", side_effect=save), \
                redirect_stderr(io.StringIO()) as stderr, patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.assertEqual(cli.main(["export", "run-1", "--out", str(out), "--name", "fish"]), 0)
            # the copy is made under the job's lock, of the certificate's files with their SHA-256
            self.assertEqual(calls, [("lock", "run-1"), ("check", "run-1"), ("save", "fish"), ("unlock", "run-1")])
            self.assertEqual(saved, [(results, out, "fish", {
                "summary.json": hashlib.sha256(summary_bytes).hexdigest(),
                "completion.json": hashlib.sha256(certificate).hexdigest()})])
            self.assertTrue(out.is_dir())
            self.assertIn("9 reads/pairs, 4 classified", stdout.getvalue())
            self.assertEqual(cli.main(["export", "run-1", "--out", str(out), "--json"]), 0)
            report = __import__("json").loads(stdout.getvalue().split("\n", 1)[1])
            self.assertEqual((report["exported"], report["samples"], report["database"], report["mode"]),
                             (True, 2, "viruses", "greedy"))
            self.assertEqual(saved[-1][2], "run-1")  # the run ID names the folder by default
            refused = []
            controller.state = "cancelled"
            refused.append(cli.main(["export", "run-1", "--out", str(out)]))
            self.assertIn("not completed", stderr.getvalue())
            self.assertIn("metapool resume run-1 --out FOLDER", stderr.getvalue())
            controller.state = "completed"
            controller.delivered = None  # completed, but its completion certificate is gone
            refused.append(cli.main(["export", "run-1", "--out", str(out)]))
            self.assertIn("no completion certificate", stderr.getvalue())
            controller.delivered = JobError("Pinned final report/taxa.tsv changed or is missing")
            refused.append(cli.main(["export", "run-1", "--out", str(out)]))
            self.assertIn("report/taxa.tsv changed", stderr.getvalue())
            controller.delivered = results / "classification.tsv"
            Store.busy = True
            refused.append(cli.main(["export", "run-1", "--out", str(out)]))
            Store.busy = False
            refused.append(cli.main(["export", "nope", "--out", str(out)]))
            refused.append(cli.main(["export", "run-1", "--out", str(out), "--name", "a/b"]))
            save.refuse = True  # a file the certificate does not list: refused, no empty folder left
            fresh = folder / "fresh"
            refused.append(cli.main(["export", "run-1", "--out", str(fresh)]))
            self.assertIn("does not list: report/extra.tsv", stderr.getvalue())
            self.assertFalse(fresh.exists())
            self.assertEqual(refused, [cli.EXIT_REFUSED] * 7)
            self.assertEqual(len(saved), 2)  # no refusal saved anything


if __name__ == "__main__":
    unittest.main()
