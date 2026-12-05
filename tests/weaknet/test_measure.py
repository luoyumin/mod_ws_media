"""Accounting controls for the marked stereo stream, independent of FreeSWITCH."""
import unittest

import numpy as np

from measure import TRACE, quantiles, summarize


class CaptureWindowTest(unittest.TestCase):
    def test_partial_frames_and_missing_at_both_edges(self):
        ms = 1_000_000
        frames = np.array([(20 * i * ms, 1, 320 * i, 320, 0) for i in range(6)], dtype=TRACE)
        spans = [(0, 320, 15*ms), (337, 640, 45*ms), (640, 950, 70*ms),
                 (952, 1280, 90*ms), (1280, 1597, 140*ms), (1600, 1920, 180*ms)]
        row, delays, weights = summarize(frames, spans, 20*ms, 100*ms)
        self.assertEqual((row['samples'], row['missing'], row['longest_gap_ms']), (1280, 22, 17/16))
        self.assertEqual(dict(zip(delays // ms, weights)), {25: 303, 30: 630, 50: 8, 60: 317})
        with self.assertRaisesRegex(AssertionError, 'not bracketed'):
            summarize(frames, spans[:-1], 20*ms, 100*ms)

    def test_sample_weighted_nearest_rank(self):
        self.assertEqual(quantiles(np.array([200, 10, 20]) * 1_000_000, np.array([11, 950, 39])), [10, 200])


if __name__ == '__main__':
    unittest.main()
