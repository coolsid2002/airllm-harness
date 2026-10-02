"""Autonomous exploration of any Android app, built on bugscout's explorer, oracles and judge.

bugscout (~/Downloads/bugscout) supplies the app map, the action guardrails, the bug oracles and
the reproduce-twice judge. This package adds what it does not have: fast screen reads through the
Artemis accessibility helper, local models instead of a cloud API, scenario passes (offline,
process death, rotation) over the app map, and export of everything found into a test plan that
a person approves before it becomes pytest.
"""
