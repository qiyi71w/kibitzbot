"""Test doubles shared by kibitzbot's tests.

- ``kibitzbot.testing.fake_agy``: Harness fake. Replays recorded agy output at the process
  boundary to test the Harness adapter.
- ``kibitzbot.testing.fake_runner``: workflow fake runner. Replays scripted
  ``PhaseOutcome`` values to test code above the Phase runner;
  ``kibitzbot.testing.runner_script`` loads such a script from YAML.
- ``kibitzbot.testing.fake_github``: in-memory GitHub REST API for the App client.
- ``kibitzbot.testing.webhooks``: signed webhook deliveries and event payloads.
- ``kibitzbot.testing.fake_quota``: quota fake. Scripted ``agy usage --json`` readings for
  the run queue's quota reads.
- ``kibitzbot.testing.kuma``: local HTTP stand-in for an Uptime Kuma push monitor.

The Harness fake and the fake runner do not substitute for each other: the Harness fake
never produces a ``PhaseOutcome`` and the fake runner never exercises agy parsing.
"""
