import pytest

from agent_here_sdk.endpoints import EndpointsNotConfigured, load_endpoints


def test_bundled_config_loads(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_HERE_CONFIG", raising=False)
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
    monkeypatch.setenv("AGENT_HERE_CONFIG", str(config))
    endpoints = load_endpoints(start=tmp_path)
    assert endpoints.here_url == "https://example.test/here/mcp"
    assert endpoints.source == "env"


def test_repo_config_found_by_walking_up(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_HERE_CONFIG", raising=False)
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
    endpoints = load_endpoints(start=tmp_path)
    assert (
        endpoints.here_url
        == "https://fairly-meter-ext-bright.trycloudflare.com/here/mcp"
    )
    assert endpoints.endpoints_version == "2026-12-13.1"
