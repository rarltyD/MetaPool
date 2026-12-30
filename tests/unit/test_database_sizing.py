"""Parts as large as the memory allows."""
import re
import unittest

from pathlib import Path
import tempfile

from metapool.database.sizing import (GIB, budget_needed, build_room, index_bytes_from_fasta,
                                      linux_available_bytes, mkbwt_peak_bytes, mkbwt_threads, plan_parts)

NR_EUK = 187e9  # Kaiju nr_euk 2023 index
# nr_euk 2026, part0002: letters, FASTA bytes (mkbwt -l), proteins
PART = (66_643_540_827, 70_729_396_090, 181_197_522)
MIB = 1024 ** 2


class SizingTests(unittest.TestCase):
    def test_nr_euk_on_the_powerful_pc_is_one_part(self):
        plan = plan_parts(NR_EUK, 236 * GIB)  # imported as it is: no build here
        self.assertEqual(plan["parts"], 1)

    def test_building_limits_the_part_on_the_same_pc(self):
        plan = plan_parts(NR_EUK, 236 * GIB, 236 * GIB)
        self.assertEqual((plan["parts"], plan["limited_by"]), (2, "build"))

    def test_a_64_gb_pc(self):
        self.assertEqual(plan_parts(NR_EUK, 64 * GIB)["parts"], 4)  # built on a big PC
        self.assertEqual(plan_parts(NR_EUK, 64 * GIB, 64 * GIB)["parts"], 7)  # built on the 64 GB PC itself
        plan = plan_parts(NR_EUK, 64 * GIB)
        self.assertLess(plan["search_ram_gb"], 64 * GIB / 1e9)

    def test_fasta_estimate_and_bad_input(self):
        self.assertAlmostEqual(index_bytes_from_fasta(137e9) / 1e9, 187.7, places=1)
        for index, search, build in ((0, 64 * GIB, None), (NR_EUK, 0, None), (NR_EUK, 64 * GIB, -1)):
            with self.assertRaises(ValueError):
                plan_parts(index, search, build)

    def test_a_small_pc_gets_an_advice_too(self):
        # the reserve was all the memory of a Linux with 8 GiB or less (half of a 16 GB PC under WSL), so the
        # window said «Choose the FASTA» of one that was chosen, and the count stayed 1
        plan = plan_parts(13.7e9, 7.4 * GIB, 7.4 * GIB)         # a FASTA of 10 GB
        self.assertEqual((plan["parts"], plan["limited_by"]), (8, "build"))
        self.assertLess(plan["build_ram_gb"], 3.7 * GIB / 1e9)
        letters = 13.7e9 / 1.44 / plan["parts"]                 # … and such a part is built there
        self.assertGreaterEqual(mkbwt_threads(int(letters), int(letters * 1.053), int(letters / 368), 4, int(7 * GIB))[0], 1)
        self.assertEqual(plan_parts(NR_EUK, 16 * GIB)["parts"], 27)      # from 16 GiB on as before


class MkbwtMemoryTests(unittest.TestCase):
    """kaiju-mkbwt's peak grows with its threads (nr_euk 2026 on 256 GB)."""

    def test_the_forecast_covers_both_measured_15_thread_runs(self):
        forecast = mkbwt_peak_bytes(*PART, threads=15)
        self.assertGreater(forecast, 235_278 * MIB)  # part0001 finished at this sampled peak
        self.assertGreater(forecast, 255_490 * MIB)  # part0002 was killed by Linux at this one
        self.assertLess(mkbwt_peak_bytes(*PART, threads=8), forecast)
        self.assertLess(mkbwt_peak_bytes(*PART, threads=1), mkbwt_peak_bytes(*PART, threads=8))

    def test_threads_are_lowered_to_fit_and_refused_when_one_does_not(self):
        available = 249 * GIB  # MemAvailable of the 251 GiB WSL before the run
        threads, forecast = mkbwt_threads(*PART, 15, available)
        self.assertLess(threads, 15)
        self.assertGreaterEqual(threads, 8)  # the user's choice of 8 threads fits
        self.assertLessEqual(forecast, available)
        self.assertGreater(mkbwt_peak_bytes(*PART, threads=threads + 1), available - max(4 * GIB, 0.05 * available))
        self.assertEqual(mkbwt_threads(*PART, 4, available)[0], 4)  # fewer requested: kept
        self.assertEqual(mkbwt_threads(*PART, 15, None)[0], 15)  # memory unknown (Windows tests)
        with self.assertRaisesRegex(ValueError, "even with one thread"):
            mkbwt_threads(*PART, 15, 64 * GIB)

    def test_a_budget_caps_the_room_with_a_margin_and_no_reserve_comes_out_of_it(self):
        # the reserve (at least 4 GiB) came out of min(available, budget), so the window's default
        # Kaiju memory limit (4 GiB) and the test databases' 1 GiB (install_tiny) fit no index at all. A budget is
        # also where the runner stops a command, so the room it gives keeps a margin for the forecast's error.
        small = (2_094_468, 2_218_743, 5_398)  # the medium fixture's part0001 of 52
        for budget in (1, 4):
            threads, forecast = mkbwt_threads(*small, 4, 64 * GIB, budget * GIB)
            self.assertEqual(threads, 4)
            self.assertLessEqual(budget_needed(forecast), budget * GIB)
        room = int((4 * GIB - 64 * MIB) / 1.5)
        self.assertEqual(build_room(64 * GIB, 4 * GIB), room)  # the budget binds, with its margin
        self.assertEqual(build_room(5 * GIB, 4 * GIB), 2.5 * GIB)  # Linux's free memory less its reserve binds
        self.assertEqual(build_room(None, 4 * GIB), room)  # free memory unknown: the budget
        self.assertEqual(build_room(64 * GIB, None), 60 * GIB)  # no budget: as before
        self.assertIsNone(build_room(None, None))
        # a computer of 8 GB. Its Linux has 3.8 GiB, less than the reserve was, and every build was refused there
        self.assertEqual(build_room(int(3.8 * GIB), None), int(1.9 * GIB))
        self.assertEqual(mkbwt_threads(13, 40, 3, 4, int(3.3 * GIB), GIB)[0], 4)       # the tiny example
        self.assertEqual([build_room(n * GIB, None) / GIB for n in (8, 80, 200)], [4, 76, 190])    # from 8 GiB on as before
        # Measured: parts of the medium fixture, the runner's sampled peak
        # of kaiju-mkbwt and kaiju-mkfmi (MiB). The smallest budget that admits a forecast stays above both, so the
        # runner does not stop a build the planner let start; the forecast alone does not.
        for part, threads, mkbwt, mkfmi in (((108_762_245, 115_094_789, 275_000), 1, 270.05, 163.50),
                                            ((108_762_245, 115_094_789, 275_000), 4, 339.91, 163.50),
                                            ((27_190_367, 28_771_558, 68_683), 4, 80.73, 40.15),
                                            ((2_094_468, 2_218_743, 5_398), 4, 6.09, 0.03)):
            forecast = mkbwt_peak_bytes(*part, threads=threads)
            self.assertLess(forecast, mkbwt * MIB)
            self.assertGreater(budget_needed(forecast), max(mkbwt, mkfmi) * MIB * 1.1)
            self.assertEqual(mkbwt_threads(*part, threads, None, budget_needed(forecast)), (threads, forecast))
        # the threads are lowered to fit the budget's room
        threads, forecast = mkbwt_threads(*PART, 15, 249 * GIB, 230 * GIB)
        self.assertEqual(threads, 3)
        self.assertLessEqual(budget_needed(forecast), 230 * GIB)
        self.assertGreater(budget_needed(mkbwt_peak_bytes(*PART, threads=4)), 230 * GIB)
        # a refusal names the limit that binds and what to do about it; for a budget, the limit that admits one
        # thread, which the window's int(GiB * 1024) MiB of it does
        with self.assertRaisesRegex(ValueError, r"needs a Kaiju memory limit of at least 187\.0 GiB even with one "
                                                r"thread \(a forecast of ~124\.6 GiB and a margin for its error\), not "
                                                r"64\.0 GiB\. Raise the Kaiju memory limit or build the database"):
            mkbwt_threads(*PART, 15, 249 * GIB, 64 * GIB)
        for part in (PART, (108_762_245, 115_094_789, 275_000), (27_190_367, 28_771_558, 68_683)):
            with self.assertRaises(ValueError) as caught:  # the smallest budget the builder takes: 128 MiB
                mkbwt_threads(*part, 4, None, 128 * MIB)
            required = float(re.search(r"at least ([0-9.]+) GiB", str(caught.exception)).group(1))
            self.assertEqual(mkbwt_threads(*part, 1, None, int(required * 1024) * MIB)[0], 1)
            self.assertRaises(ValueError, mkbwt_threads, *part, 1, None, int((required - 0.1) * 1024) * MIB)
        self.assertEqual(mkbwt_threads(*small, 4, None, 128 * MIB)[0], 4)  # a part of 2 M letters fits it
        with self.assertRaisesRegex(ValueError, r"but 64\.0 GiB are available \(less a reserve of 4\.0 GiB\)\. "
                                                r"Free memory, give WSL more memory"):
            mkbwt_threads(*PART, 15, 64 * GIB, 200 * GIB)

    def test_linux_available_memory(self):
        folder = Path(tempfile.mkdtemp())
        meminfo = folder / "meminfo"
        meminfo.write_text("MemTotal:       263000000 kB\nMemAvailable:   261000000 kB\n", encoding="ascii")
        self.assertEqual(linux_available_bytes(meminfo), 261000000 * 1024)
        self.assertIsNone(linux_available_bytes(folder / "missing"))
        meminfo.write_text("MemTotal: 1 kB\n", encoding="ascii")
        self.assertIsNone(linux_available_bytes(meminfo))


if __name__ == "__main__":
    unittest.main()
