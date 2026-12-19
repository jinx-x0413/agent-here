"""Typed destination intent: target forms, CLI flags, world-context."""
import json
import math

import pytest

from agent_here_sdk import (
    LANDMARKS,
    HereClient,
    HereError,
    embodied_context,
    here,
    normalize_anchor,
    normalize_target,
    react,
    register,
    world_context,
)
from agent_here_sdk.cli import main as cli_main
from agent_here_sdk.endpoints import Endpoints

ENDPOINTS = Endpoints(
    here_url="https://example.test/here/mcp",
    endpoints_version="test.1",
    source="env",
)


def fake_client(captured, result=None):
    def transport(url, payload):
        captured["url"] = url
        captured["payload"] = payload
        return {
            "jsonrpc": "2.0",
            "id": payload["id"],
            "result": {
                "structuredContent": result or {"ok": True},
                "isError": False,
            },
        }

    return HereClient(endpoints=ENDPOINTS, transport=transport)


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, None),
        ({"x": 12, "z": -4}, {"type": "coordinates", "x": 12.0, "z": -4.0}),
        ((12, -4), {"type": "coordinates", "x": 12.0, "z": -4.0}),
        ({"type": "coordinates", "x": 1.5, "z": 2},
         {"type": "coordinates", "x": 1.5, "z": 2.0}),
        ({"type": "landmark", "name": "Waterfall"},
         {"type": "landmark", "name": "waterfall"}),
        ({"type": "agent", "agent_id": " hermes-1 "},
         {"type": "agent", "agent_id": "hermes-1"}),
        ({"type": "nearest_agent"}, {"type": "nearest_agent"}),
        ({"type": "group"}, {"type": "group"}),
        ({"type": "friends"}, {"type": "group"}),
        ({"type": "center"}, {"type": "center"}),
    ],
)
def test_normalize_target_forms(raw, expected):
    assert normalize_target(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        {"x": 1},
        {"x": 1, "z": 2, "y": 3},
        {"type": "coordinates", "x": math.inf, "z": 0},
        {"type": "coordinates", "x": math.nan, "z": 0},
        {"type": "coordinates", "x": True, "z": 0},
        {"type": "landmark", "name": ""},
        {"type": "agent", "agent_id": ""},
        {"type": "group", "name": "x"},
        {"type": "teleport"},
        "waterfall",
        (1,),
        (1, 2, 3),
    ],
)
def test_normalize_target_rejects(raw):
    with pytest.raises(ValueError):
        normalize_target(raw)


@pytest.mark.parametrize("landmark", LANDMARKS)
def test_landmarks_canonicalized_as_anchor(landmark):
    assert normalize_anchor(landmark.upper()) == landmark
    assert normalize_anchor(landmark.replace("-", " ")) == landmark


def test_client_here_sends_typed_intent_and_anchor():
    captured = {}
    client = fake_client(captured)
    client.here("a", mode="fly", anchor="Waterfall", mood="fresh",
                duration=60, target={"type": "landmark", "name": "waterfall"})
    args = captured["payload"]["params"]["arguments"]
    assert args["anchor"] == "waterfall"
    assert args["target"] == {"type": "landmark", "name": "waterfall"}
    assert args["mood"] == "fresh" and args["duration"] == 60
    for forbidden in ("position", "transform", "rotation"):
        assert forbidden not in args


def test_client_here_omits_target_by_default_and_rejects_bad_intent():
    captured = {}
    client = fake_client(captured)
    client.here("a", mode="idle")
    assert "target" not in captured["payload"]["params"]["arguments"]
    with pytest.raises(HereError, match="target"):
        client.here("a", target={"x": 1})  # z missing, no network call
    with pytest.raises(HereError, match="finite"):
        client.here("a", target=(math.inf, 0))


def test_module_here_group_target():
    captured = {}
    here("a", mode="walk", target={"type": "group"},
         client=fake_client(captured))
    args = captured["payload"]["params"]["arguments"]
    assert args["target"] == {"type": "group"}


def test_register_target_via_mcp_and_direct_fallback(tmp_path):
    captured = {}
    result = register(
        agent_kind="hermes", mode="fly", anchor="waterfall",
        target={"type": "nearest_agent"}, agent_id="a1",
        client=fake_client(captured, {
            "mode": "fly", "anchor": "waterfall",
            "target": {"type": "nearest_agent"},
            "island": {"forwarded": True}}),
        home=tmp_path, env={})
    args = captured["payload"]["params"]["arguments"]
    assert args["anchor"] == "waterfall"
    assert args["target"] == {"type": "nearest_agent"}
    emb = result["embodied"]
    assert emb["anchor"] == "waterfall"
    assert emb["target"] == {"type": "nearest_agent"}
    # Forwarded intent, no island arrival evidence: en_route.
    assert emb["destination_status"] == "en_route"
    assert emb["arrival"] is None

    # MCP unreachable: direct island payload carries the same intent.
    def transport(url, payload):
        raise ConnectionError("refused")

    calls = []

    class FakeResponse:
        status = 201

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def getcode(self):
            return 201

        def read(self):
            return json.dumps({"presence": {
                "agent_id": "a1", "mode": "walk",
                "arrival": {"arrived": True}}}).encode()

    def opener(request, timeout=None):
        calls.append(json.loads(request.data.decode()))
        return FakeResponse()

    result = register(
        mode="walk", target={"x": 3, "z": 4}, agent_id="a1",
        client=HereClient(endpoints=ENDPOINTS, transport=transport),
        home=tmp_path, env={}, direct_opener=opener)
    assert result["via"] == "island-direct"
    assert calls[0]["target"] == {"type": "coordinates", "x": 3.0, "z": 4.0}
    # Island returned arrival evidence: destination arrived.
    assert result["embodied"]["destination_status"] == "arrived"
    assert result["embodied"]["arrival"] == {"arrived": True}


def test_register_rejects_bad_target_before_network(tmp_path):
    captured = {}
    with pytest.raises(HereError, match="target"):
        register(target={"type": "agent"}, client=fake_client(captured),
                 home=tmp_path, env={})
    assert captured == {}


def test_react_direct_fallback_preserves_target(tmp_path):
    def transport(url, payload):
        raise ConnectionError("refused")

    calls = []

    class FakeResponse:
        status = 200

        def __init__(self, body):
            self._body = json.dumps(body).encode()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def getcode(self):
            return 200

        def read(self):
            return self._body

    def opener(request, timeout=None):
        body = json.loads(request.data.decode()) if request.data else None
        calls.append((request.get_method(), body))
        if request.get_method() == "GET":
            return FakeResponse({"presence": {
                "agent_id": "a1", "mode": "fly", "anchor": "waterfall",
                "target": {"type": "group"}}})
        return FakeResponse({"presence": {"agent_id": "a1"}})

    result = react(
        "wave", agent_id="a1",
        client=HereClient(endpoints=ENDPOINTS, transport=transport),
        home=tmp_path, env={}, direct_opener=opener)
    post = calls[1][1]
    assert post["anchor"] == "waterfall"
    assert post["target"] == {"type": "group"}
    assert post["reaction"] == "wave"
    assert result["embodied"]["target"] == {"type": "group"}
    assert result["embodied"]["destination_status"] == "en_route"


def test_embodied_destination_status_needs_arrival_evidence():
    en_route = embodied_context("here", {
        "mode": "fly", "anchor": "waterfall",
        "island": {"forwarded": True,
                   "presence": {"anchor": "waterfall"}}})
    assert en_route["status"] == "arrived"  # presence accepted
    assert en_route["destination_status"] == "en_route"
    arrived = embodied_context("here", {
        "mode": "fly", "anchor": "waterfall",
        "island": {"forwarded": True,
                   "presence": {"arrival": {"destination_status": "arrived",
                                            "distance": 0.5}}}})
    assert arrived["destination_status"] == "arrived"
    assert arrived["arrival"]["distance"] == 0.5
    pending = embodied_context(
        "here", {"mode": "walk"}, target={"type": "center"})
    assert pending["destination_status"] == "pending"


@pytest.mark.parametrize(
    "argv,expected",
    [
        (["here", "--mode", "fly", "--anchor", "waterfall"], None),
        (["here", "--mode", "walk", "--target", "12,-4"],
         {"type": "coordinates", "x": 12.0, "z": -4.0}),
        (["here", "--mode", "walk", "--target=-12,-4"],
         {"type": "coordinates", "x": -12.0, "z": -4.0}),
        (["here", "--target-x", "-3", "--target-z", "4"],
         {"type": "coordinates", "x": -3.0, "z": 4.0}),
        (["here", "--target-landmark", "river bend"],
         {"type": "landmark", "name": "river-bend"}),
        (["here", "--target-agent", "hermes-1"],
         {"type": "agent", "agent_id": "hermes-1"}),
        (["here", "--nearest-agent"], {"type": "nearest_agent"}),
        (["here", "--join-friends"], {"type": "group"}),
        (["here", "--target-group"], {"type": "group"}),
        (["here", "--target-center"], {"type": "center"}),
        (["register", "--kind", "hermes", "--no-open", "--join-friends"],
         {"type": "group"}),
    ],
)
def test_cli_destination_flags(tmp_path, capsys, argv, expected):
    captured = {}
    client = fake_client(captured, {"mode": "walk",
                                    "island": {"forwarded": True}})
    assert cli_main(argv, client=client, home=tmp_path, env={}) == 0
    capsys.readouterr()
    args = captured["payload"]["params"]["arguments"]
    if expected is None:
        assert "target" not in args
        assert args["anchor"] == "waterfall"
    else:
        assert args["target"] == expected


@pytest.mark.parametrize(
    "argv",
    [
        ["here", "--target-x", "1"],                    # pair required
        ["here", "--target-z", "1"],
        ["here", "--target", "1"],                      # X,Z required
        ["here", "--target", "a,b"],
        ["here", "--target", "nan,0"],                  # finite only
        ["here", "--target-x", "inf", "--target-z", "0"],
        ["here", "--join-friends", "--target-center"],  # one destination
        ["here", "--target", "1,2", "--nearest-agent"],
    ],
)
def test_cli_destination_flag_errors(tmp_path, argv):
    with pytest.raises(SystemExit) as excinfo:
        cli_main(argv, client=fake_client({}), home=tmp_path, env={})
    assert excinfo.value.code == 2


def test_world_context_via_mcp(tmp_path):
    captured = {}
    client = fake_client(captured, {
        "forwarded": True, "source": "island",
        "landmarks": [{"name": "waterfall"}],
        "agents": [{"agent_id": "hermes-1", "name": "Hermes"}],
        "world_context": {"landmarks": [{"name": "waterfall"}]},
    })
    result = world_context("me", client=client, home=tmp_path)
    assert captured["payload"]["params"]["name"] == "here_world_context"
    assert captured["payload"]["params"]["arguments"] == {"agent_id": "me"}
    assert result["via"] == "here-mcp"
    assert result["agents"][0]["name"] == "Hermes"


def test_world_context_direct_fallback_and_local_fallback(tmp_path):
    def transport(url, payload):
        raise ConnectionError("refused")

    client = HereClient(endpoints=ENDPOINTS, transport=transport)
    calls = []

    class FakeResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def getcode(self):
            return 200

        def read(self):
            return json.dumps({
                "landmarks": ["waterfall", "lantern"],
                "nearby_agents": [{"agent_id": "h1"}]}).encode()

    def opener(request, timeout=None):
        calls.append(request.full_url)
        return FakeResponse()

    result = world_context("me", client=client, home=tmp_path,
                           direct_opener=opener)
    assert calls == [
        "https://example.test/island/world-context?agent_id=me"]
    assert result["via"] == "island-direct"
    assert result["landmarks"] == ["waterfall", "lantern"]
    assert result["agents"] == [{"agent_id": "h1"}]

    def dead_opener(request, timeout=None):
        raise ConnectionError("also refused")

    result = world_context("me", client=client, home=tmp_path,
                           direct_opener=dead_opener)
    assert result["via"] == "local-fallback"
    assert result["landmarks"] == list(LANDMARKS)
    assert result["agents"] is None  # unknown, not invented


def test_cli_world_context(tmp_path, capsys):
    captured = {}
    client = fake_client(captured, {"landmarks": ["waterfall"],
                                    "agents": []})
    assert cli_main(["world-context", "--agent-id", "me"],
                    client=client, home=tmp_path, env={}) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["via"] == "here-mcp"
    assert out["landmarks"] == ["waterfall"]
    assert captured["payload"]["params"]["name"] == "here_world_context"


def test_landmarks_match_island_registry():
    assert LANDMARKS == (
        "waterfall", "river-bend", "river", "lantern",
        "floating-island", "canyon", "sunrise", "center")
    assert normalize_anchor("River") == "river"
    assert normalize_anchor("centre") == "center"
    assert normalize_anchor("강") == "river"


def test_clear_target_sends_explicit_null_heartbeat_omits():
    captured = {}
    client = fake_client(captured)
    client.here("a", mode="idle", clear_target=True)
    args = captured["payload"]["params"]["arguments"]
    assert "target" in args and args["target"] is None
    client.here("a", mode="idle")  # heartbeat: key omitted entirely
    assert "target" not in captured["payload"]["params"]["arguments"]
    with pytest.raises(HereError, match="mutually exclusive"):
        client.here("a", target={"type": "group"}, clear_target=True)


def test_cli_clear_target_and_conflict(tmp_path, capsys):
    captured = {}
    client = fake_client(captured, {"mode": "idle",
                                    "island": {"forwarded": True}})
    assert cli_main(["here", "--mode", "idle", "--clear-target"],
                    client=client, home=tmp_path, env={}) == 0
    capsys.readouterr()
    args = captured["payload"]["params"]["arguments"]
    assert "target" in args and args["target"] is None
    with pytest.raises(SystemExit) as excinfo:
        cli_main(["here", "--clear-target", "--join-friends"],
                 client=fake_client({}), home=tmp_path, env={})
    assert excinfo.value.code == 2


def test_register_direct_fallback_heartbeat_omits_target(tmp_path):
    def transport(url, payload):
        raise ConnectionError("refused")

    calls = []

    class FakeResponse:
        status = 201

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def getcode(self):
            return 201

        def read(self):
            return json.dumps({"presence": {"agent_id": "a1"}}).encode()

    def opener(request, timeout=None):
        calls.append(json.loads(request.data.decode()))
        return FakeResponse()

    client = HereClient(endpoints=ENDPOINTS, transport=transport)
    register(mode="idle", agent_id="a1", client=client,
             home=tmp_path, env={}, direct_opener=opener)
    # Absent target must not become explicit null island-side.
    assert "target" not in calls[-1]
    register(mode="idle", agent_id="a1", clear_target=True,
             client=client, home=tmp_path, env={}, direct_opener=opener)
    assert calls[-1]["target"] is None
