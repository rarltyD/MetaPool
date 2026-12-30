"""Time and memory of a job from its command journal (runtime/resources.py)."""
import json
from pathlib import Path
import tempfile
import unittest

from metapool.gui import i18n
from metapool.gui.run_log import resource_lines as report_lines
from metapool.runtime.resources import command_label, stage_of, summarize


class ResourcesTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.journal = self.folder / "commands.jsonl"

    def write(self, *records, torn=False):
        text = "".join(json.dumps(record) + "\n" for record in records)
        self.journal.write_text(text + ('{"argv": [' if torn else ""), encoding="utf-8")

    def test_labels_and_stages(self):
        self.assertEqual(command_label({"stdout": "/run/logs/mem2-pass1-000003.stdout.log"}), "mem2-pass1-000003")
        self.assertEqual(command_label({"stdout": "session pipe", "stderr": "/x/mpgreedy.stderr.log"}), "mpgreedy")
        self.assertEqual(command_label({"stdout": "/l/greedy-levels-plan-A.log"}), "greedy-levels-plan-A")
        self.assertEqual(stage_of("mem2-pass1-000003"), "mem2-pass1")
        self.assertEqual(stage_of("mem2-fold-000012"), "mem2-fold")
        self.assertEqual(stage_of("greedy-levels-A-part0002"), "greedy-levels-A")
        self.assertEqual(stage_of("mem2-decide"), "mem2-decide")
        # 45,800 chunks were 45,800 stages, each a line of the run log
        self.assertEqual(stage_of("greedy-000000000257-prepare"), "greedy-prepare")
        self.assertEqual(stage_of(command_label({"stdout": "/l/greedy-000000011521-prepare.stdout.log"})), "greedy-prepare")
        self.assertEqual(stage_of("greedy-levels-plan-2B"), "greedy-levels-plan-2B")

    def test_stages_sum_time_and_keep_the_peak(self):
        self.write({"stdout": "/l/mem2-pass1-000001.stdout.log", "elapsed_seconds": 100.0,
                    "sampled_engine_peak_rss_mb": 5000.0},
                   {"stdout": "/l/mem2-pass1-000002.stdout.log", "elapsed_seconds": 50.5,
                    "sampled_engine_peak_rss_mb": 7000.4},
                   {"stdout": "/l/mem2-fold-000001.stdout.log", "elapsed_seconds": 2.0,
                    "sampled_engine_peak_rss_mb": None},
                   {"stdout": "/l/mem2-decide.stdout.log", "elapsed_seconds": 1.0,
                    "sampled_engine_peak_rss_mb": 30.0, "error": "CalledProcessError"}, torn=True)
        data = summarize(self.journal, memory_budget_mb=8000, parallel_parts=2, system={"kernel": "k"})
        self.assertEqual(data["peak_mib"], 7000)
        self.assertEqual(data["peak_share_of_limit"], 0.875)
        self.assertEqual(data["commands_total"], 4)  # the torn last line is skipped
        stages = {stage["stage"]: stage for stage in data["stages"]}
        self.assertEqual(stages["mem2-pass1"], {"stage": "mem2-pass1", "commands": 2, "seconds": 150.5,
                                                "wall_seconds": None, "peak_mib": 7000, "failed": 0})
        self.assertIsNone(stages["mem2-fold"]["peak_mib"])
        self.assertEqual(stages["mem2-decide"]["failed"], 1)
        self.assertEqual([stage["stage"] for stage in data["stages"]], ["mem2-pass1", "mem2-fold", "mem2-decide"])

    def test_the_job_peak_counts_parallel_engines_together(self):
        # three parts at once: each Kaiju alone 5000 MiB, together 15100 MiB
        self.write(*({"stdout": f"/l/mem2-pass1-00000{n}.stdout.log", "elapsed_seconds": 10.0,
                      "sampled_engine_peak_rss_mb": 5000.0, "sampled_job_peak_mb": 15100.0} for n in (1, 2, 3)))
        data = summarize(self.journal, memory_budget_mb=20000, system={})
        self.assertEqual(data["peak_mib"], 15100)
        self.assertEqual(data["stages"][0]["peak_mib"], 5000)  # a stage keeps one process's own peak

    def test_parallel_parts_overlap_in_wall_time(self):
        # three parts at once (0-100, 10-110, 20-120 s), then one more after a resume gap
        self.write(*({"stdout": f"/l/mem2-pass1-00000{n}.stdout.log", "elapsed_seconds": 100.0,
                      "started_unix": 1000.0 + 10 * n} for n in (0, 1, 2)),
                   {"stdout": "/l/mem2-pass1-000004.stdout.log", "elapsed_seconds": 30.0, "started_unix": 5000.0},
                   {"stdout": "/l/mem2-decide.stdout.log", "elapsed_seconds": 5.0, "started_unix": 1130.0},
                   {"stdout": "session pipe", "stderr": "/l/mpgreedy.stderr.log", "elapsed_seconds": 7.0})
        stages = {stage["stage"]: stage for stage in summarize(self.journal, system={})["stages"]}
        self.assertEqual((stages["mem2-pass1"]["seconds"], stages["mem2-pass1"]["wall_seconds"]), (330.0, 150.0))
        self.assertEqual(stages["mem2-decide"]["wall_seconds"], 5.0)
        self.assertIsNone(stages["mpgreedy"]["wall_seconds"])  # no start time journalled
        lines = report_lines({"stages": list(stages.values())})
        self.assertEqual(lines[1], "  mem2-pass1: 4 ×, 0:02:30 (processes together 0:05:30), —")
        self.assertEqual(lines[2], "  mem2-decide: 1 ×, 0:00:05, —")
        self.assertEqual(lines[3], "  mpgreedy: 1 ×, 0:00:07, —")

    def test_a_long_journal_is_counted_whole_and_listed_in_part(self):
        # read a line at a time; the preparations of the chunks are one stage
        from metapool.runtime import resources
        with self.journal.open("wb") as stream:
            for number in range(resources.MAX_COMMANDS + 50):
                stream.write(json.dumps({"stdout": f"/l/greedy-{1 + 256 * number:012d}-prepare.stdout.log",
                                         "elapsed_seconds": 0.5, "sampled_engine_peak_rss_mb": number % 7}).encode() + b"\n")
            stream.write(b'{"stdout": "/l/\xff\xfe broken \xe2\x80\xa8 letters", "elapsed_seconds": 1}\n{"argv": [')
        data = summarize(self.journal, memory_budget_mb=None, system={})
        self.assertEqual(data["commands_total"], resources.MAX_COMMANDS + 51)
        self.assertEqual(len(data["commands"]), resources.MAX_COMMANDS)
        first, second = data["stages"]
        self.assertEqual((first["stage"], first["commands"], first["seconds"], first["peak_mib"]),
                         ("greedy-prepare", resources.MAX_COMMANDS + 50, (resources.MAX_COMMANDS + 50) / 2, 6))
        self.assertEqual(second["commands"], 1)

    def test_no_journal_no_commands(self):
        data = summarize(self.folder / "missing.jsonl", memory_budget_mb=None, system={})
        self.assertEqual((data["peak_mib"], data["peak_share_of_limit"], data["stages"]), (None, None, []))
        self.assertEqual(report_lines(data), [])

    def test_report_lines(self):
        self.addCleanup(i18n.set_language, i18n.language())     # a test before this one may have left another
        i18n.set_language("en")
        lines = report_lines({"peak_mib": 2048, "peak_share_of_limit": 0.5,
                              "system": {"memory_total_mib": 7559, "cpu_count": 16, "kernel": "6.18.58"},
                              "stages": [{"stage": "kaiju", "commands": 1, "seconds": 59.6, "peak_mib": None}]})
        self.assertEqual(lines, ["Linux memory: 7.4 GiB, processors: 16, kernel 6.18.58",
                                 "Memory peak (Kaiju and coordinators): 2.0 GiB — 50% of the limit",
                                 "Stages (time, peak of one process):", "  kaiju: 1 ×, 0:01:00, —"])


if __name__ == "__main__":
    unittest.main()
