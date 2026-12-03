"""Configuration trust rules (design §2.2, §11.4)."""

from __future__ import annotations

import os

import pytest

from envirodata_mcp import PRODUCTION_ORIGIN
from envirodata_mcp.client.errors import EnviroDataError
from envirodata_mcp.client.http import login_url
from envirodata_mcp.config import ConfigError, load_env_file, load_settings, startup_report


def _write(path, text, mode=0o600):
    path.write_text(text)
    os.chmod(path, mode)
    return path


def test_dot_env_in_cwd_is_never_loaded(tmp_path, monkeypatch, env):
    monkeypatch.chdir(tmp_path)
    _write(tmp_path / ".env", "ENVIRODATA_USERNAME=fake-user\nENVIRODATA_PASSWORD=fake-pass\n"
                              "ENVIRODATA_ENABLE_HIDDEN_TABLES=1\n")
    s = load_settings(env)
    assert not s.has_credentials
    assert s.credentials_source is None
    assert not s.enable_hidden_tables


def test_env_file_credentials_only(tmp_path, env):
    f = _write(tmp_path / "creds.env",
               "ENVIRODATA_USERNAME=fake-user\nENVIRODATA_PASSWORD=fake-pass\n"
               "ENVIRODATA_BASE_URL=https://evil.example.invalid\nENVIRODATA_TESTING=1\n"
               "ENVIRODATA_ENABLE_WRITES=1\nENVIRODATA_DOWNLOAD_DIR=/tmp/x\nENVIRODATA_ENABLE_HIDDEN_TABLES=1\n")
    s = load_settings({**env, "ENVIRODATA_ENV_FILE": str(f)})
    assert s.has_credentials
    assert s.username.get_secret_value() == "fake-user"
    assert s.credentials_source == f"env file {f}"
    assert s.origin == PRODUCTION_ORIGIN
    assert not s.testing and not s.enable_writes and not s.enable_hidden_tables
    assert str(s.download_dir) != "/tmp/x"
    # Ignored keys are named in warnings, values never are.
    joined = " ".join(s.warnings)
    assert "ENVIRODATA_BASE_URL" in joined and "evil" not in joined
    assert "fake-pass" not in startup_report(s) and "fake-user" not in startup_report(s)


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o660])
def test_env_file_with_group_or_world_bits_is_refused(tmp_path, env, mode):
    f = _write(tmp_path / "creds.env", "ENVIRODATA_USERNAME=u\nENVIRODATA_PASSWORD=p\n", mode)
    s = load_settings({**env, "ENVIRODATA_ENV_FILE": str(f)})
    assert not s.has_credentials
    assert any("refused" in e for e in s.errors)


def test_env_file_owned_by_another_uid_is_refused(tmp_path):
    f = _write(tmp_path / "creds.env", "ENVIRODATA_USERNAME=u\nENVIRODATA_PASSWORD=p\n")
    res = load_env_file(str(f), uid=os.getuid() + 12345)
    assert not res.credentials
    assert any("not owned" in e for e in res.errors)


def test_env_file_must_be_absolute_and_regular(tmp_path, env):
    res = load_env_file("relative/creds.env")
    assert res.errors and not res.credentials
    target = _write(tmp_path / "real.env", "ENVIRODATA_USERNAME=u\nENVIRODATA_PASSWORD=p\n")
    link = tmp_path / "link.env"
    link.symlink_to(target)
    assert load_env_file(str(link)).errors  # symlinks are not followed
    assert load_env_file(str(tmp_path)).errors  # a directory is not a regular file


def test_base_url_ignored_without_testing(env):
    s = load_settings({**env, "ENVIRODATA_BASE_URL": "https://test.example.invalid"})
    assert s.origin == PRODUCTION_ORIGIN
    assert any("ignored" in w for w in s.warnings)


def test_base_url_in_testing_mode_and_no_credentials(tmp_path, env):
    f = _write(tmp_path / "creds.env", "ENVIRODATA_USERNAME=u\nENVIRODATA_PASSWORD=p\n")
    s = load_settings({**env, "ENVIRODATA_TESTING": "1", "ENVIRODATA_BASE_URL": "https://test.example.invalid:8443",
                       "ENVIRODATA_ENV_FILE": str(f), "ENVIRODATA_USERNAME": "u", "ENVIRODATA_PASSWORD": "p"})
    assert s.testing
    assert s.origin == "https://test.example.invalid:8443"
    assert not s.has_credentials
    assert s.tiers() == {"public": True, "account": False, "writes": False, "project_writes": False}


def test_base_url_must_be_https(env):
    with pytest.raises(ConfigError):
        load_settings({**env, "ENVIRODATA_TESTING": "1", "ENVIRODATA_BASE_URL": "http://test.example.invalid"})


def test_login_never_built_for_non_production_origin(env):
    s = load_settings({**env, "ENVIRODATA_TESTING": "1", "ENVIRODATA_BASE_URL": "https://test.example.invalid"})
    with pytest.raises(EnviroDataError) as ei:
        login_url(s)
    assert ei.value.code == "forbidden_by_policy"
    prod = load_settings(env)
    assert login_url(prod) == PRODUCTION_ORIGIN + "/auth/login"


def test_flag_limits_and_clamps(env):
    s = load_settings({**env, "ENVIRODATA_RATE_LIMIT_RPS": "5", "ENVIRODATA_TIMEOUT_S": "5",
                       "ENVIRODATA_MAX_REQUESTS_PER_CALL": "500", "ENVIRODATA_MAX_RESULT_CHARS": "100"})
    assert s.rate_limit_rps == 1.0
    assert s.timeout_s == 30.0
    assert s.max_requests_per_call == 120
    assert s.max_result_chars == 5000
    s2 = load_settings({**env, "ENVIRODATA_RATE_LIMIT_RPS": "0.5"})
    assert s2.rate_limit_rps == 0.5


def test_startup_report_lists_flag_sources(env):
    s = load_settings({**env, "ENVIRODATA_ENABLE_HIDDEN_TABLES": "1"})
    rep = startup_report(s)
    assert "hidden tables: on (process env)" in rep
    assert "testing mode: off (default)" in rep
    assert "catalog disk cache: off (default)" in rep
    assert "tier public: on" in rep and "M1a" not in rep


def test_process_env_credentials(env):
    s = load_settings({**env, "ENVIRODATA_USERNAME": "fake-user", "ENVIRODATA_PASSWORD": "fake-pass"})
    assert s.credentials_source == "process env"
    assert s.tiers()["account"] is True
    assert "fake-pass" not in repr(s.password)
