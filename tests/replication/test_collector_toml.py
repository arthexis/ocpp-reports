import pytest
from ocpp_reports.collector_config import load_collector_config


def test_collector_toml_credentials(tmp_path):
    path = tmp_path / "collector.toml"
    path.write_text('[sources]\n"sat-001" = "token-001"\n"sat-002" = "token-002"\n')
    assert load_collector_config(path) == {"sat-001": "token-001", "sat-002": "token-002"}


def test_empty_source_mapping_is_valid(tmp_path):
    path = tmp_path / "collector.toml"
    path.write_text("[sources]\n")
    assert load_collector_config(path) == {}


@pytest.mark.parametrize("content", ["", '[sources]\na = ""\n',
                                     '[sources]\na = 123\n', '[wrong]\na = "token"\n'])
def test_collector_rejects_missing_or_invalid_tokens(tmp_path, content):
    path = tmp_path / "collector.toml"
    path.write_text(content)
    with pytest.raises(ValueError):
        load_collector_config(path)


def test_enrollment_export_returns_only_requested_source(tmp_path, monkeypatch):
    import tomllib
    from typer.testing import CliRunner
    from ocpp_reports import collector_config

    config = tmp_path / "collector.toml"
    token = "a" * 32
    other_token = "b" * 32
    config.write_text(f'[sources]\ngway-003 = "{token}"\ngway-006 = "{other_token}"\n')
    monkeypatch.setattr(collector_config, "DEFAULT_COLLECTOR_CONFIG", config)
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "enrollment-config gway-003")
    result = CliRunner().invoke(collector_config.app, ["enrollment-config", "--allow-source", "gway-003"])
    assert result.exit_code == 0
    assert tomllib.loads(result.stdout) == {
        "forwarder": {
            "source_id": "gway-003",
            "endpoint": "https://collector.gelectriic.com/api/replication",
            "token": token,
        }
    }
    assert other_token not in result.stdout


@pytest.mark.parametrize("request_command", [None, "enrollment-config gway-006",
                                             "enrollment-config gway-003 extra"])
def test_enrollment_export_rejects_out_of_scope_requests(request_command, monkeypatch):
    from typer.testing import CliRunner
    from ocpp_reports import collector_config

    if request_command is None:
        monkeypatch.delenv("SSH_ORIGINAL_COMMAND", raising=False)
    else:
        monkeypatch.setenv("SSH_ORIGINAL_COMMAND", request_command)

    def fail_if_read(path):
        pytest.fail("Rejected requests must not read the credential store")

    monkeypatch.setattr(collector_config, "load_collector_config", fail_if_read)
    result = CliRunner().invoke(collector_config.app, ["enrollment-config", "--allow-source", "gway-003"])
    assert result.exit_code == 1
    assert result.stdout == ""
