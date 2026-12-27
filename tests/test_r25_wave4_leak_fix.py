"""Regression tests for R25 Wave 4 (P0-02): prevent post-pick deck mutation & aliasing in telemetry."""

import unittest

from sts2_auto import state as st


class TestR25Wave4LeakFix(unittest.TestCase):
    def test_get_current_deck_does_not_alias_caller_list(self):
        orig_deck = [{"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack"}]
        prev = st.run_history.get("tracked_deck")
        try:
            got = st.get_current_deck({"player": {"deck": orig_deck}})
            got.append({"id": "ANGER", "name": "Anger", "type": "Attack"})
            self.assertEqual(len(orig_deck), 1)
            self.assertEqual(orig_deck[0]["id"], "STRIKE_IRONCLAD")
        finally:
            if prev is None:
                st.run_history.pop("tracked_deck", None)
            else:
                st.run_history["tracked_deck"] = prev

    def test_headless_sampler_snapshots_pre_pick_deck_and_stamps_run_won(self):
        src = open("scripts/headless_sampler.py", encoding="utf-8").read()
        self.assertIn("pre_pick_player = dict(adapted_cr[\"player\"])", src)
        self.assertIn('_cr_rec["deck_is_pre_pick"] = True', src)
        self.assertIn('_rec["run_won"] = victory', src)

    def test_build_syn_v6_dataset_strips_legacy_post_pick_deck(self):
        src = open("scripts/build_syn_v6_dataset.py", encoding="utf-8").read()
        self.assertIn('not rec.get("deck_is_pre_pick")', src)
        self.assertIn("deck = deck[:-1]", src)


if __name__ == "__main__":
    unittest.main()
