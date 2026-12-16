import pytest
from typer.testing import CliRunner

from overmind.__main__ import app


@pytest.mark.covers("cli-contract")
def test_retired_experiment_command_is_rejected_before_connecting():
    result = CliRunner().invoke(app, ["experiment", "list"])
    assert result.exit_code == 2
    assert "No such command" in result.output
