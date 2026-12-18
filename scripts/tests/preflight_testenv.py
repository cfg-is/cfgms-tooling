"""Imported by every suite that loads po-cycle-preflight.py, before it loads.

The validator gate file, the validator home and the host's review record
folder (review_record.py) point at paths that do not exist, and
CFGMS_VALIDATOR_GATE is unset, so no test reads the host's
~/.config/cfgms/validator-gate, ~/.cache/cfgms-validator or
~/.local/state/cfgms/review-verdicts. A test that wants a gate, a home or
review records sets its own and restores these values after.
"""
import os
import tempfile

_ROOT = os.path.join(tempfile.gettempdir(), f"cfgms-preflight-test-nonexistent-{os.getpid()}")
os.environ["CFGMS_VALIDATOR_GATE_FILE"] = os.path.join(_ROOT, "validator-gate")
os.environ["CFGMS_VALIDATOR_HOME"] = os.path.join(_ROOT, "validator-home")
os.environ.pop("CFGMS_VALIDATOR_GATE", None)
REVIEW_RECORD_DIR = os.path.join(_ROOT, "review-verdicts")
os.environ["CFGMS_REVIEW_RECORD_DIR"] = REVIEW_RECORD_DIR
