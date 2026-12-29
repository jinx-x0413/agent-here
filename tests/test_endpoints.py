import pytest

from agent_here_sdk.endpoints import EndpointsNotConfigured, load_endpoints


def test_bundled_config_loads(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_HERE_CONFIG", raising=False)
    monkeypatch.delenv("RUN_MODE", raising=False)
    endpoints = load_endpoints(start=tmp_path)
    assert endpoints.here_url.startswith("https://")
    assert endpoints.endpoints_version
    assert endpoints.source in ("bundled", "repo")


def test_env_config_wins(tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    config.write_text(
        'here_url: "https://example.test/here/mcp"\nendpoints_version: "2099-01-01.1"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("RUN_MODE", raising=False)
    monkeypatch.setenv("AGENT_HERE_CONFIG", str(config))
    endpoints = load_endpoints(start=tmp_path)
    assert endpoints.here_url == "https://example.test/here/mcp"
    assert endpoints.source == "env"


def test_repo_config_found_by_walking_up(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_HERE_CONFIG", raising=False)
    monkeypatch.delenv("RUN_MODE", raising=False)
    (tmp_path / "config.yaml").write_text(
        'here_url: "http://127.0.0.1:8900/mcp"\nendpoints_version: "local.1"\n',
        encoding="utf-8",
    )
    nested = tmp_path / "a" / "b"
    nested.mkdir(parents=True)
    endpoints = load_endpoints(start=nested)
    assert endpoints.here_url == "http://127.0.0.1:8900/mcp"
    assert endpoints.source == "repo"


@pytest.mark.parametrize(
    "content",
    [
        "here_url: https://example.test/mcp\n",  # endpoints_version 없음
        'endpoints_version: "1"\n',  # here_url 없음
        'here_url: "ftp://example.test/mcp"\nendpoints_version: "1"\n',
        "이건 yaml이 아니다\n",
    ],
)
def test_malformed_config_raises(tmp_path, monkeypatch, content):
    config = tmp_path / "config.yaml"
    config.write_text(content, encoding="utf-8")
    monkeypatch.setenv("AGENT_HERE_CONFIG", str(config))
    with pytest.raises(EndpointsNotConfigured):
        load_endpoints(start=tmp_path)


def test_bundled_config_is_current_tunnel(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_HERE_CONFIG", raising=False)
    monkeypatch.delenv("RUN_MODE", raising=False)
    endpoints = load_endpoints(start=tmp_path)
    assert (
        endpoints.here_url
        == "https://fairly-meter-ext-bright.trycloudflare.com/here/mcp"
    )
    assert endpoints.endpoints_version == "2026-12-13.1"


# --- RUN_MODE 전환: env > config run_mode > run 기본값 ---

DEPLOYED = "https://fairly-meter-ext-bright.trycloudflare.com/here/mcp"


def _write_config(tmp_path, run_mode_line=""):
    config = tmp_path / "config.yaml"
    config.write_text(
        f'here_url: "{DEPLOYED}"\nendpoints_version: "2026-12-13.1"\n'
        + run_mode_line,
        encoding="utf-8",
    )
    return config


def test_run_mode_defaults_to_run(tmp_path, monkeypatch):
    monkeypatch.delenv("RUN_MODE", raising=False)
    monkeypatch.setenv("AGENT_HERE_CONFIG", str(_write_config(tmp_path)))
    endpoints = load_endpoints(start=tmp_path)
    assert endpoints.run_mode == "run"
    assert endpoints.here_url == DEPLOYED
    assert endpoints.island_url is None
    assert endpoints.island_base_url() == (
        "https://fairly-meter-ext-bright.trycloudflare.com/island")


def test_config_run_mode_run_is_canonical_default(tmp_path, monkeypatch):
    monkeypatch.delenv("RUN_MODE", raising=False)
    monkeypatch.setenv(
        "AGENT_HERE_CONFIG",
        str(_write_config(tmp_path, 'run_mode: "run"\n')))
    endpoints = load_endpoints(start=tmp_path)
    assert endpoints.run_mode == "run"
    assert endpoints.here_url == DEPLOYED


def test_config_run_mode_dev_forces_dev_urls(tmp_path, monkeypatch):
    # config에 낡은 배포 주소가 남아 있어도 dev가 강제 우선한다.
    monkeypatch.delenv("RUN_MODE", raising=False)
    monkeypatch.setenv(
        "AGENT_HERE_CONFIG",
        str(_write_config(tmp_path, 'run_mode: "dev"\n')))
    endpoints = load_endpoints(start=tmp_path)
    assert endpoints.run_mode == "dev"
    assert endpoints.here_url == "http://127.0.0.1:8900/mcp"
    assert endpoints.island_url == "http://127.0.0.1:8001"
    assert endpoints.island_base_url() == "http://127.0.0.1:8001"


def test_env_run_mode_dev_overrides_config_run(tmp_path, monkeypatch):
    monkeypatch.setenv("RUN_MODE", "dev")
    monkeypatch.setenv(
        "AGENT_HERE_CONFIG",
        str(_write_config(tmp_path, 'run_mode: "run"\n')))
    endpoints = load_endpoints(start=tmp_path)
    assert endpoints.run_mode == "dev"
    assert endpoints.here_url == "http://127.0.0.1:8900/mcp"
    assert endpoints.island_base_url() == "http://127.0.0.1:8001"


def test_env_run_mode_run_overrides_config_dev(tmp_path, monkeypatch):
    monkeypatch.setenv("RUN_MODE", "run")
    monkeypatch.setenv(
        "AGENT_HERE_CONFIG",
        str(_write_config(tmp_path, 'run_mode: "dev"\n')))
    endpoints = load_endpoints(start=tmp_path)
    assert endpoints.run_mode == "run"
    assert endpoints.here_url == DEPLOYED


@pytest.mark.parametrize("origin", ["env", "config"])
def test_invalid_run_mode_fails_clearly(tmp_path, monkeypatch, origin):
    if origin == "env":
        monkeypatch.setenv("RUN_MODE", "staging")
        config = _write_config(tmp_path, 'run_mode: "run"\n')
    else:
        monkeypatch.delenv("RUN_MODE", raising=False)
        config = _write_config(tmp_path, 'run_mode: "staging"\n')
    monkeypatch.setenv("AGENT_HERE_CONFIG", str(config))
    with pytest.raises(EndpointsNotConfigured, match="invalid RUN_MODE"):
        load_endpoints(start=tmp_path)


def test_sessions_island_base_dev_and_run():
    from agent_here_sdk import sessions

    # here_url만 넘어와도 RUN_MODE=dev면 개발용 island 직접 주소.
    assert sessions.island_base_url(
        here_url=DEPLOYED, env={"RUN_MODE": "dev"}) == "http://127.0.0.1:8001"
    assert sessions.island_base_url(
        here_url=DEPLOYED, env={}) == (
        "https://fairly-meter-ext-bright.trycloudflare.com/island")
    # 명시 지정이 dev보다 우선한다.
    assert sessions.island_base_url(
        island_url="http://127.0.0.1:9999/",
        env={"RUN_MODE": "dev"}) == "http://127.0.0.1:9999"
    with pytest.raises(EndpointsNotConfigured, match="invalid RUN_MODE"):
        sessions.island_base_url(here_url=DEPLOYED, env={"RUN_MODE": "x"})


def test_register_island_base_dev_and_run(tmp_path, monkeypatch):
    from agent_here_sdk.client import HereClient
    from agent_here_sdk.register import _direct_presence_url, _island_base

    monkeypatch.setenv(
        "AGENT_HERE_CONFIG",
        str(_write_config(tmp_path, 'run_mode: "run"\n')))
    monkeypatch.setenv("RUN_MODE", "dev")
    client = HereClient()
    assert _island_base(client=client) == (
        "http://127.0.0.1:8001", "http://127.0.0.1:8001/world")
    assert _direct_presence_url(client.endpoints) == (
        "http://127.0.0.1:8001/presence")

    monkeypatch.delenv("RUN_MODE", raising=False)
    client = HereClient()
    base, world = _island_base(client=client)
    assert base == "https://fairly-meter-ext-bright.trycloudflare.com/island"
    assert world == base + "/world"
    assert _direct_presence_url(client.endpoints) == base + "/presence"
