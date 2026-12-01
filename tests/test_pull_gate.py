import unittest

from sourcebox.pull_gate import PullGate, demo_pull_step


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class PullGateTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.gate = PullGate(connect_seconds=2.0, release_seconds=1.5, clock=self.clock)
        self.default_gate = PullGate(clock=self.clock)

    def feed(self, open_, seconds):
        """Report the demo as open/closed once a second for `seconds`; return last state."""
        state = None
        for _ in range(int(seconds)):
            state = self.gate.update(open_)
            self.clock.advance(1.0)
        return state

    def test_stays_off_until_the_demo_has_been_open_long_enough(self):
        self.assertFalse(self.gate.update(True))
        self.clock.advance(1.0)
        self.assertFalse(self.gate.update(True), "open for 1s is not connected yet")
        self.clock.advance(1.0)
        self.assertTrue(self.gate.update(True), "open for 2s is connected")

    def test_a_brief_touch_never_turns_it_on(self):
        self.gate.update(True)
        self.clock.advance(1.0)
        self.gate.update(False)  # closed again before connecting
        self.clock.advance(1.0)
        self.assertFalse(self.gate.update(True))
        self.clock.advance(1.9)
        self.assertFalse(self.gate.update(True), "the open timer restarted")

    def test_holds_on_for_a_moment_after_the_demo_closes(self):
        self.feed(True, 3)
        self.assertTrue(self.gate.active)
        self.assertTrue(self.gate.update(False), "closing starts the release delay")
        self.clock.advance(1.0)
        self.assertTrue(self.gate.update(False), "still inside the delay")
        self.clock.advance(0.6)
        self.assertFalse(self.gate.update(False), "delay is over")

    def test_demo_reopening_during_the_delay_keeps_it_on(self):
        self.feed(True, 3)
        self.gate.update(False)
        self.clock.advance(1.0)
        self.assertTrue(self.gate.update(True))
        self.clock.advance(5.0)
        self.assertTrue(self.gate.update(True), "release timer was cleared by the reopen")
        self.gate.update(False)
        self.clock.advance(1.0)
        self.assertTrue(self.gate.update(False), "a later close gets a fresh full delay")

    def test_defaults_turn_on_at_once_but_end_with_a_delay(self):
        self.assertTrue(self.default_gate.update(True), "no connect delay by default")
        self.default_gate.update(False)
        self.clock.advance(1.0)
        self.assertTrue(self.default_gate.update(False), "still holding after the demo closed")
        self.clock.advance(1.0)
        self.assertFalse(self.default_gate.update(False))

    def test_never_on_without_a_demo(self):
        self.assertFalse(self.feed(False, 10))

    def test_can_connect_again_after_releasing(self):
        self.feed(True, 3)
        self.feed(False, 3)
        self.assertFalse(self.gate.active)
        self.assertFalse(self.gate.update(True))
        self.clock.advance(2.0)
        self.assertTrue(self.gate.update(True))

    def test_reset_clears_everything(self):
        self.feed(True, 3)
        self.gate.reset()
        self.assertFalse(self.gate.active)
        self.assertFalse(self.gate.update(True))


class DemoPullStepTests(unittest.TestCase):
    def test_nothing_is_set_before_the_scene_is_ready(self):
        self.assertEqual(demo_pull_step(True, False, True, False), (False, None))

    def test_a_demo_already_playing_takes_effect_on_the_first_ready_frame(self):
        last, new = demo_pull_step(True, False, True, False)  # still loading
        self.assertEqual(new, None)
        last, new = demo_pull_step(True, True, True, last)    # text appears
        self.assertEqual((last, new), (True, True))
        self.assertEqual(demo_pull_step(True, True, True, last), (True, None), "only once")

    def test_demo_ending_turns_pull_off_once(self):
        self.assertEqual(demo_pull_step(True, True, False, True), (False, False))
        self.assertEqual(demo_pull_step(True, True, False, False), (False, None))

    def test_outside_the_cone_scene_it_only_tracks(self):
        self.assertEqual(demo_pull_step(False, False, True, False), (True, None))
        self.assertEqual(demo_pull_step(False, True, False, True), (False, None))

    def test_reentering_with_a_demo_playing_fires_after_ready(self):
        # Sourcebox.py resets last to False when the scene is entered
        self.assertEqual(demo_pull_step(True, True, True, False), (True, True))


if __name__ == "__main__":
    unittest.main()
