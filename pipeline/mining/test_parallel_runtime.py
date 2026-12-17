import threading
import time
import unittest
from unittest.mock import Mock, call

from parallel_runtime import ordered_parallel


class OrderedParallelTests(unittest.TestCase):
    def test_commits_in_input_order_when_second_item_finishes_first(self):
        second_ready = threading.Event()
        finished = []

        def worker(item):
            # The event controls the order even on a busy machine.
            if item == 1:
                self.assertTrue(second_ready.wait(timeout=2))
            time.sleep(0.002 if item == 1 else 0.001)
            finished.append(item)
            if item == 2:
                second_ready.set()
            return item * 10

        commit = Mock(return_value=True)
        ordered_parallel([1, 2], worker, commit, workers=2, lookahead=2)

        self.assertEqual(finished, [2, 1])
        self.assertEqual(commit.call_args_list, [call(1, 10), call(2, 20)])

    def test_stops_at_target_and_settles_only_submitted_work(self):
        third_ready = threading.Event()

        def worker(item):
            if item == 2:
                self.assertTrue(third_ready.wait(timeout=2))
            if item == 3:
                third_ready.set()
            return item * 10

        commit = Mock(side_effect=[True, False])
        stop = Mock()
        settle = Mock()
        stats = ordered_parallel(
            [1, 2, 3, 4], worker, commit, workers=2, lookahead=2,
            stop=stop, settle=settle,
        )

        self.assertEqual(commit.call_args_list, [call(1, 10), call(2, 20)])
        stop.assert_called_once_with()
        self.assertEqual(stats["submitted"], 3)
        self.assertEqual(stats["committed"], 2)
        self.assertEqual(stats["bounded_uncommitted_work"], 1)
        settle.assert_called_once_with(3, 30, None)

    def test_worker_error_stops_and_propagates_to_caller(self):
        failure = ValueError("invalid result")

        def worker(item):
            raise failure

        commit = Mock()
        stop = Mock()
        settle = Mock()
        with self.assertRaises(ValueError) as raised:
            ordered_parallel(
                [1], worker, commit, workers=1, lookahead=1,
                stop=stop, settle=settle,
            )

        self.assertIs(raised.exception, failure)
        commit.assert_not_called()
        stop.assert_called_once_with()
        settle.assert_called_once_with(1, None, "ValueError")
