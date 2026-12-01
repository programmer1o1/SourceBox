"""Decides when PULL mode turns on and off for the demo being watched.

The demo scanner only says whether a demo is open right now. This adds timing:

* PULL holds on for `release_seconds` after the demo closes, so it ends with a
  short delay instead of cutting off, and a demo that reopens in that window keeps
  PULL on.
* `connect_seconds` is how long the demo must stay open before PULL turns on. It is
  0 (immediate) for now.
"""

import time

CONNECT_SECONDS = 0.0
RELEASE_SECONDS = 1.5


class PullGate:
    def __init__(
        self,
        connect_seconds=CONNECT_SECONDS,
        release_seconds=RELEASE_SECONDS,
        clock=time.monotonic,
    ):
        self.connect_seconds = connect_seconds
        self.release_seconds = release_seconds
        self._clock = clock
        self.active = False
        self._open_since = None
        self._closed_since = None

    def update(self, demo_open):
        """Feed the latest scan result; returns whether PULL should be on."""
        now = self._clock()
        if demo_open:
            self._closed_since = None
            if self._open_since is None:
                self._open_since = now
            if not self.active and now - self._open_since >= self.connect_seconds:
                self.active = True
        else:
            self._open_since = None  # a brief touch never counts as connected
            if self.active:
                if self._closed_since is None:
                    self._closed_since = now
                if now - self._closed_since >= self.release_seconds:
                    self.active = False
                    self._closed_since = None
        return self.active

    def reset(self):
        self.active = False
        self._open_since = None
        self._closed_since = None


def demo_pull_step(in_cone_scene, pull_ready, demo_playing, last_demo_playing):
    """One frame of the demo-to-PULL hand-off.

    Returns (new_last_demo_playing, new_pull) where new_pull is True/False when the
    scene's PULL should be set, or None to leave it alone. Nothing is set until the
    scene is ready (the INTERLOPE.DME text is on screen), and last_demo_playing is
    held back until then, so a demo that was already playing takes effect on the
    first ready frame instead of being lost.
    """
    if not in_cone_scene:
        return demo_playing, None
    if pull_ready and demo_playing != last_demo_playing:
        return demo_playing, demo_playing
    return last_demo_playing, None
