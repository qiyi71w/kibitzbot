"""Test doubles shared by kibitzbot's tests.

- ``kibitzbot.testing.fake_agy``: Harness fake. Replays recorded agy output at the process
  boundary to test the Harness adapter.
- ``kibitzbot.testing.fake_runner``: workflow fake runner. Replays scripted
  ``PhaseOutcome`` values to test code above the Phase runner.

Neither substitutes for the other: the Harness fake never produces a ``PhaseOutcome`` and
the fake runner never exercises agy parsing.
"""
