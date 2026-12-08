"""Shared test setup: never touch the boss's real memory or personality choice.

Loaded by pytest before any test module, so these hold for every import of the brain.
The "noir" personality addresses him as "boss", which is what the built-in lines are
written with; test_personality.py covers the presets that change it.
"""

import os
import tempfile

os.environ["APEX_DATA"] = tempfile.mkdtemp(prefix="apex-test-")
os.environ["APEX_PERSONALITY"] = "noir"
os.environ.pop("APEX_ADDRESS", None)
