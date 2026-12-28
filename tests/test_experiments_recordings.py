import sys
import unittest
from importlib import import_module
from unittest.mock import patch


class TestExperimentsRecordings(unittest.TestCase):
    def test_overlapping_runs_keep_each_benchmarks_best_score_per_step(self):
        # The grader adds its directory to sys.path to import debug_notion.
        with patch.object(sys, "path", sys.path.copy()):
            grader = import_module(
                "tasks.finalpool.experiments-recordings.evaluation.main"
            )

        aggregate = grader.aggregate_best_by_benchmark_and_best_step
        headers = ["Run Name", "ArcAgI1", "GPQA", "Best Step (Average)"]
        arc = "val-core/simulation__arcagi1/acc/mean@1"
        gpqa = "val-core/stem__gpqa/acc/mean@1"
        first_run = [{"__step__": 10, arc: 0.75}, {"__step__": 20, arc: 0.5}]
        second_run = [{"__step__": 10, arc: 0.25, gpqa: 0.5}]

        for rows in (first_run + second_run, second_run + first_run):
            with self.subTest(rows=rows):
                scores, best = aggregate(rows, headers)
                self.assertEqual(scores, {"ArcAgI1": 0.75, "GPQA": 0.5})
                self.assertEqual(best, (10, 0.625))
