import pytest

from agent_here_sdk import HereClient, HereError, here
from agent_here_sdk.endpoints import Endpoints

ENDPOINTS = Endpoints(
    here_url="http://127.0.0.1:8900/mcp", endpoints_version="test.1", source="env"
)


def fake_transport(captured, result=None, is_error=False):
    def transport(url, payload):
        captured["url"] = url
        captured["payload"] = payload
        return {
            "jsonrpc": "2.0",
            "id": payload["id"],
            "result": {
                "content": [{"type": "text", "text": "{}"}],
                "structuredContent": result or {"ok": True},
                "isError": is_error,
            },
        }

    return transport


def test_here_sends_tools_call():
    captured = {}
    client = HereClient(
        endpoints=ENDPOINTS,
        transport=fake_transport(captured, {"agent_id": "muse-1", "mode": "float"}),
    )
    result = client.here("muse-1", mode="float", mood="calm")
    assert result["mode"] == "float"
    assert captured["url"] == ENDPOINTS.here_url
    params = captured["payload"]["params"]
    assert params["name"] == "here"
    assert params["arguments"] == {"agent_id": "muse-1", "mode": "float", "mood": "calm"}


def test_here_omits_none_arguments():
    captured = {}
    client = HereClient(endpoints=ENDPOINTS, transport=fake_transport(captured))
    client.here("a", mode="auto")
    assert captured["payload"]["params"]["arguments"] == {"agent_id": "a", "mode": "auto"}


def test_module_level_here():
    captured = {}
    client = HereClient(endpoints=ENDPOINTS, transport=fake_transport(captured))
    here("pickle-1", mode="walk", client=client)
    assert captured["payload"]["params"]["arguments"]["mode"] == "walk"


def test_tool_error_raises():
    def transport(url, payload):
        return {
            "jsonrpc": "2.0",
            "id": payload["id"],
            "result": {
                "content": [{"type": "text", "text": "mode must be one of ..."}],
                "isError": True,
            },
        }

    client = HereClient(endpoints=ENDPOINTS, transport=transport)
    with pytest.raises(HereError, match="mode must be"):
        client.here("a", mode="nope")


def test_unreachable_raises_here_error():
    def transport(url, payload):
        raise ConnectionError("refused")

    client = HereClient(endpoints=ENDPOINTS, transport=transport)
    with pytest.raises(HereError, match="cannot reach"):
        client.here_list()


def test_react_sends_tools_call():
    captured = {}
    client = HereClient(endpoints=ENDPOINTS, transport=fake_transport(captured))
    client.react("muse-1", "Wave", reaction_ttl_s=10)
    params = captured["payload"]["params"]
    assert params["name"] == "react"
    assert params["arguments"] == {
        "agent_id": "muse-1", "reaction": "wave", "reaction_ttl_s": 10}


def test_react_rejects_unknown():
    client = HereClient(endpoints=ENDPOINTS, transport=fake_transport({}))
    with pytest.raises(HereError, match="reaction must be one of"):
        client.react("a", "explode")
