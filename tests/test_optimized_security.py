"""Security-relevant runtime invariants must survive optimized bytecode."""
import subprocess
import sys
import textwrap

import pytest

from cli_agent.workflows.flow import _when_ref_value


def test_invalid_when_reference_fails_explicitly():
    with pytest.raises(AssertionError, match="Runtime invariant failed"):
        _when_ref_value("invalid reference", outputs={}, statuses={}, flow_input={},
                        item=None, iteration_id=None, allow_unknown=False)


def test_invariant_survives_optimized_interpreter():
    code = textwrap.dedent("""
        import sys
        from cli_agent.workflows.flow import _when_ref_value
        if sys.flags.optimize < 1:
            raise RuntimeError("Not optimized")
        try:
            _when_ref_value("invalid reference", outputs={}, statuses={}, flow_input={},
                            item=None, iteration_id=None, allow_unknown=False)
        except AssertionError as error:
            if "Runtime invariant failed" not in str(error):
                raise
        else:
            raise RuntimeError("Invariant disappeared with optimization")
    """)
    result = subprocess.run([sys.executable, "-O", "-c", code],
                            capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stderr
