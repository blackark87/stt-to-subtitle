"""Shared GPU capacity and exclusive transcription reservations."""

import unittest

from stt_to_subtitle.resource_groups import (
    ResourceGroupLimiter,
    ResourceGroupTimeout,
)


class ResourceGroupLimiterTests(unittest.TestCase):
    def test_exclusive_transcriptions_keep_their_configured_concurrency(self) -> None:
        limiter = ResourceGroupLimiter()
        limiter.configure({"gpu": 3}, exclusive_capacities={"gpu": 2})

        with limiter.reserve("gpu", timeout=0.1, exclusive=True):
            with limiter.reserve("gpu", timeout=0.1, exclusive=True):
                self.assertEqual(limiter.active("gpu"), 2)
                self.assertFalse(limiter.try_acquire("gpu"))
                with self.assertRaises(ResourceGroupTimeout):
                    with limiter.reserve("gpu", timeout=0.01, exclusive=True):
                        self.fail("third transcription exceeded its limit")

        self.assertFalse(limiter.is_exclusive("gpu"))
        self.assertEqual(limiter.active("gpu"), 0)

    def test_exclusive_transcription_waits_for_all_translation_slots(self) -> None:
        limiter = ResourceGroupLimiter()
        limiter.configure({"gpu": 3})
        self.assertTrue(limiter.try_acquire("gpu"))
        self.assertTrue(limiter.try_acquire("gpu"))
        self.assertTrue(limiter.try_acquire("gpu"))
        self.assertFalse(limiter.try_acquire("gpu"))
        with self.assertRaises(ResourceGroupTimeout):
            with limiter.reserve("gpu", timeout=0.01, exclusive=True):
                self.fail("exclusive reservation started before requests drained")
        limiter.release("gpu")
        limiter.release("gpu")
        limiter.release("gpu")

        with limiter.reserve("gpu", timeout=0.1, exclusive=True):
            self.assertEqual(limiter.active("gpu"), 1)
            self.assertTrue(limiter.is_exclusive("gpu"))
            self.assertFalse(limiter.try_acquire("gpu"))

        self.assertEqual(limiter.active("gpu"), 0)
        self.assertFalse(limiter.is_exclusive("gpu"))
        self.assertTrue(limiter.try_acquire("gpu"))
        limiter.release("gpu")


if __name__ == "__main__":
    unittest.main()
