"""Pytest session defaults for Jinghong security & integration suites."""

from __future__ import annotations

import os

# Mark pytest runs explicitly as test mode so tests that opt into JINGHONG_AUTH_DISABLED=1
# satisfy the dual-gate guard; production Fail-Fast tests override WORKBENCH_ENV explicitly.
os.environ.setdefault("WORKBENCH_ENV", "test")
