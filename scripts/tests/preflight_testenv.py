"""Imported by every suite that loads po-cycle-preflight.py, before it loads.

The validator gate file and the validator home point at paths that do not
exist, and CFGMS_VALIDATOR_GATE is unset, so no test reads the host's
~/.config/cfgms/validator-gate or ~/.cache/cfgms-validator. A test that wants
a gate or a home sets its own and restores these values after.
"""
import os
import tempfile

_ROOT = os.path.join(tempfile.gettempdir(), f"cfgms-preflight-test-nonexistent-{os.getpid()}")
os.environ["CFGMS_VALIDATOR_GATE_FILE"] = os.path.join(_ROOT, "validator-gate")
os.environ["CFGMS_VALIDATOR_HOME"] = os.path.join(_ROOT, "validator-home")
os.environ.pop("CFGMS_VALIDATOR_GATE", None)
