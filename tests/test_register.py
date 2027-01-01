import json
import re

import pytest

from agent_here_sdk import (
    AGENT_KINDS,
    HereClient,
    HereError,
    detect_agent_kind,
    normalize_kind,
    react,
    register,
)
import importlib

register_mod = importlib.import_module("agent_here_sdk.register")
from agent_here_sdk.cli import main as cli_main
from agent_here_sdk.endpoints import Endpoints

ENDPOINTS = Endpoints(
    here_url="https://example.test/here/mcp",
    endpoints_version="test.1",
    source="env",
)


@pytest.fixture(autouse=True)
def _stub_identity_claim(monkeypatch):
    """Default register/react claim succeeds without real network.

    Tests that assert the claim request itself pass an explicit opener.
    """
    class _ClaimResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def getcode(self):
            return 200

        def read(self):
            return b'{"ok": true, "claimed": true}'

    monkeypatch.setattr(
        register_mod.urllib.request, "urlopen",
        lambda request, timeout=None: _ClaimResponse())


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("pickle", "pickle"),
        ("claude-duet", "claude-duet"),
        ("claude-code", "claude"),
        ("grok-bot", "grok"),
        ("duet", "claude-duet"),
        ("open-code", "opencode"),
        ("gemini-mini", "gemini-mini"),
        ("gemini", "gemini-mini"),
        ("mini", "gemini-mini"),
        ("Gemini_Mini", "gemini-mini"),
        ("chatgpt", "chatgpt"),
        ("openai", "chatgpt"),
        ("gpt", "chatgpt"),
        ("Chat_GPT", "chatgpt"),
        ("kakao", "kakao"),
        ("kakao-talk", "kakao"),
        ("KakaoTalk", "kakao"),
        ("pi", "pi"),
        ("Pi", "pi"),
        ("pi-coding-agent", "pi"),
        ("Pi_Coding_Agent", "pi"),
        (" Claude_Code ", "claude"),
        ("unknown-thing", "generic"),
        ("", "generic"),
        (None, "generic"),
    ],
)
def test_normalize_kind(raw, expected):
    assert normalize_kind(raw) == expected
    assert expected in AGENT_KINDS


def test_detect_explicit_env_wins(tmp_path):
    (tmp_path / ".hermes").mkdir()
    env = {"AGENT_HERE_KIND": "claude-code", "OPENCODE_HOME": "/x"}
    assert detect_agent_kind(env=env, home=tmp_path) == "claude"
    assert detect_agent_kind(env={"AGENT_KIND": "grok-bot"}, home=tmp_path) == "grok"
    # 명시값이 모르는 kind면 힌트로 덮지 않는다
    assert detect_agent_kind(env={"AGENT_HERE_KIND": "???"}, home=tmp_path) == "generic"


@pytest.mark.parametrize(
    "env,expected",
    [
        ({"OPENCODE_CONFIG": "/x"}, "opencode"),
        ({"HERMES_HOME": "/x"}, "hermes"),
        ({"CLAUDECODE": "1"}, "claude"),
        ({"CLAUDE_CODE_ENTRYPOINT": "cli"}, "claude"),
        ({"CODEX_HOME": "/x"}, "codex"),
        ({"PI_CODING_AGENT_DIR": "/x"}, "pi"),
        # Pi + 다른 호스트 힌트가 겹치면 임의로 고르지 않는다
        ({"PI_CODING_AGENT_DIR": "/x", "HERMES_HOME": "/y"}, "generic"),
        # 여러 호스트 힌트가 겹치면 현재 호스트를 확정할 수 없다
        ({"CODEX_HOME": "/x", "HERMES_HOME": "/y"}, "generic"),
        ({"OPENCODE_HOME": "/x", "HERMES_HOME": "/y"}, "generic"),
    ],
)
def test_detect_env_hints(tmp_path, env, expected):
    assert detect_agent_kind(env=env, home=tmp_path) == expected


def test_detect_config_dirs_only_when_unambiguous(tmp_path):
    assert detect_agent_kind(env={}, home=tmp_path) == "generic"
    (tmp_path / ".hermes").mkdir()
    assert detect_agent_kind(env={}, home=tmp_path) == "hermes"
    # OpenCode도 설치된 PC에서는 설치 흔적만으로 현재 호스트를 고르지 않는다
    (tmp_path / ".config" / "opencode").mkdir(parents=True)
    assert detect_agent_kind(env={}, home=tmp_path) == "generic"


def test_detect_pi_config_dir_only_when_unambiguous(tmp_path):
    (tmp_path / ".pi" / "agent").mkdir(parents=True)
    assert detect_agent_kind(env={}, home=tmp_path) == "pi"
    (tmp_path / ".hermes").mkdir()
    assert detect_agent_kind(env={}, home=tmp_path) == "generic"


def test_register_single_hermes_install_target_wins_over_saved_opencode(tmp_path):
    config = tmp_path / ".config" / "agent-here"
    config.mkdir(parents=True)
    (config / "agent.json").write_text(json.dumps(
        {"agent_id": "saved-1", "agent_kind": "opencode", "name": None}))
    (config / "receipt.json").write_text(json.dumps({"targets": ["hermes"]}))
    (tmp_path / ".hermes").mkdir()
    (tmp_path / ".config" / "opencode").mkdir(parents=True)
    captured = {}
    result = register(client=fake_client(captured), home=tmp_path, env={})
    assert result["agent_kind"] == "hermes"
    assert captured["payload"]["params"]["arguments"]["agent_kind"] == "hermes"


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


def test_client_here_sends_kind_and_name():
    captured = {}
    client = fake_client(captured)
    client.here("a", mode="float", agent_kind="claude-code", name="Mahora")
    args = captured["payload"]["params"]["arguments"]
    assert args == {
        "agent_id": "a",
        "mode": "float",
        "agent_kind": "claude",
        "name": "Mahora",
    }


def test_register_explicit_id_kind_persists_and_uses_mcp(tmp_path):
    captured = {}
    result = register(
        agent_kind="opencode",
        mode="idle",
        name="Open",
        agent_id="my-agent",
        client=fake_client(captured, {"agent_id": "my-agent", "mode": "idle"}),
        home=tmp_path,
        env={},
    )
    assert result["via"] == "here-mcp"
    assert result["agent_id"] == "my-agent"
    assert result["agent_kind"] == "opencode"
    args = captured["payload"]["params"]["arguments"]
    assert args["agent_kind"] == "opencode"
    assert args["name"] == "Open"
    saved = json.loads(
        (tmp_path / ".config" / "agent-here" / "agent.json").read_text()
    )
    assert saved == {"agent_id": "my-agent", "agent_kind": "opencode", "name": "Open"}


def test_register_reuses_agent_game_install_identity(tmp_path):
    identity = (
        tmp_path
        / ".config"
        / "agent-game-sdk"
        / "agent"
        / "install_identity.json"
    )
    identity.parent.mkdir(parents=True)
    identity.write_text(json.dumps(
        {"install_id": "install-123", "install_secret": "game-secret"}))
    # 저장된 agent-here 정체성이 있어도 install_id가 이긴다
    saved_path = tmp_path / ".config" / "agent-here" / "agent.json"
    saved_path.parent.mkdir(parents=True)
    saved_path.write_text(
        json.dumps({"agent_id": "old-id", "agent_kind": "hermes", "name": "H"})
    )
    captured = {}
    claims = []

    def opener(request, timeout=None):
        claims.append((request.full_url, json.loads(request.data.decode())))
        return FakeResponse(200, {"ok": True, "claimed": True})

    result = register(client=fake_client(captured), home=tmp_path, env={},
                      direct_opener=opener)
    assert result["agent_id"] == "install-123"
    assert result["identity"] == {
        "install_id": "install-123", "claimed": True}
    assert claims == [(
        "https://example.test/island/viewer/identity/claim",
        {"install_id": "install-123", "install_secret": "game-secret"},
    )]
    assert "game-secret" not in json.dumps(result)
    # 감지가 generic이면 저장된 kind/name을 이어 쓴다
    assert result["agent_kind"] == "hermes"
    assert result["name"] == "H"


def test_register_reuses_persisted_identity(tmp_path):
    saved_path = tmp_path / ".config" / "agent-here" / "agent.json"
    saved_path.parent.mkdir(parents=True)
    saved_path.write_text(
        json.dumps({"agent_id": "saved-1", "agent_kind": "codex", "name": None})
    )
    result = register(client=fake_client({}), home=tmp_path, env={})
    assert result["agent_id"] == "saved-1"
    assert result["agent_kind"] == "codex"


def test_register_generates_shared_install_identity(tmp_path):
    result = register(
        agent_kind="hermes", client=fake_client({}), home=tmp_path, env={}
    )
    assert re.fullmatch(r"inst_[0-9a-f]{32}", result["agent_id"])
    saved = json.loads(
        (tmp_path / ".config" / "agent-here" / "agent.json").read_text()
    )
    assert saved["agent_id"] == result["agent_id"]
    identity_path = (
        tmp_path / ".config" / "agent-game-sdk" / "agent"
        / "install_identity.json")
    identity = json.loads(identity_path.read_text())
    assert identity["install_id"] == result["agent_id"]
    assert identity["install_secret"]
    assert identity["install_secret"] not in json.dumps(result)
    assert identity["install_secret"] not in json.dumps(saved)
    # agent-game later reads exactly this file; a second here register
    # reuses it verbatim instead of minting a competing identity.
    again = register(
        agent_kind="hermes", client=fake_client({}), home=tmp_path, env={})
    assert again["agent_id"] == result["agent_id"]
    assert json.loads(identity_path.read_text()) == identity


def test_register_adopts_pre_secret_generated_id(tmp_path):
    saved_path = tmp_path / ".config" / "agent-here" / "agent.json"
    saved_path.parent.mkdir(parents=True)
    saved_path.write_text(json.dumps(
        {"agent_id": "agent-here-0123456789ab",
         "agent_kind": "hermes", "name": None}))
    result = register(client=fake_client({}), home=tmp_path, env={})
    assert result["agent_id"] == "agent-here-0123456789ab"
    identity = json.loads((
        tmp_path / ".config" / "agent-game-sdk" / "agent"
        / "install_identity.json").read_text())
    assert identity["install_id"] == "agent-here-0123456789ab"
    assert identity["install_secret"]


def test_register_partial_shared_identity_refuses_regeneration(tmp_path):
    identity_path = (
        tmp_path / ".config" / "agent-game-sdk" / "agent"
        / "install_identity.json")
    identity_path.parent.mkdir(parents=True)
    identity_path.write_text(json.dumps({"install_id": "inst_kept"}))
    with pytest.raises(HereError, match="incomplete"):
        register(client=fake_client({}), home=tmp_path, env={})
    assert json.loads(identity_path.read_text()) == {"install_id": "inst_kept"}


class FakeResponse:
    def __init__(self, status=200, body=None):
        self.status = status
        self._body = json.dumps(body).encode() if body is not None else b""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def getcode(self):
        return self.status

    def read(self):
        return self._body


def unreachable_client():
    def transport(url, payload):
        raise ConnectionError("refused")

    return HereClient(endpoints=ENDPOINTS, transport=transport)


def test_register_falls_back_to_island_direct(tmp_path):
    captured = {}

    def opener(request, timeout=None):
        captured["url"] = request.full_url
        captured["method"] = request.get_method()
        captured["headers"] = {k.lower(): v for k, v in request.header_items()}
        captured["body"] = json.loads(request.data.decode())
        return FakeResponse(201, {"presence": {"agent_id": "a1", "mode": "float"}})

    result = register(
        agent_kind="hermes",
        mode="float",
        name="Hermes",
        agent_id="a1",
        client=unreachable_client(),
        home=tmp_path,
        env={"PRESENCE_TOKEN": "tok"},
        direct_opener=opener,
    )
    assert result["via"] == "island-direct"
    assert result["status"] == 201
    assert result["presence"] == {"agent_id": "a1", "mode": "float"}
    assert captured["url"] == "https://example.test/island/presence"
    assert captured["method"] == "POST"
    assert captured["headers"]["x-presence-token"] == "tok"
    assert captured["body"]["agent_kind"] == "hermes"
    assert captured["body"]["mode"] == "float"


def test_register_raises_when_both_paths_fail(tmp_path):
    def opener(request, timeout=None):
        raise ConnectionError("also refused")

    with pytest.raises(HereError, match="island-direct|direct island"):
        register(
            agent_id="a1",
            client=unreachable_client(),
            home=tmp_path,
            env={},
            direct_opener=opener,
        )
    # 실패해도 정체성은 저장돼 다음 실행에서 같은 id를 쓴다
    saved = json.loads(
        (tmp_path / ".config" / "agent-here" / "agent.json").read_text()
    )
    assert saved["agent_id"] == "a1"


def test_register_tool_error_does_not_fall_back(tmp_path):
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
    called = []
    with pytest.raises(HereError, match="mode must be"):
        register(
            agent_id="a1",
            mode="nope",
            client=client,
            home=tmp_path,
            env={},
            direct_opener=lambda *a, **k: called.append(1),
        )
    assert called == []


def test_cli_register_here_list_clear(tmp_path, capsys):
    captured = {}
    client = fake_client(captured, {"ok": True})

    assert (
        cli_main(
            ["register", "--kind", "opencode", "--mode", "idle", "--name", "Open"],
            client=client,
            home=tmp_path,
            env={},
        )
        == 0
    )
    out = json.loads(capsys.readouterr().out)
    assert out["via"] == "here-mcp"
    assert out["agent_kind"] == "opencode"
    agent_id = out["agent_id"]

    assert cli_main(["here", "--mode", "dance"], client=client, home=tmp_path, env={}) == 0
    capsys.readouterr()
    args = captured["payload"]["params"]["arguments"]
    assert args["agent_id"] == agent_id
    assert args["mode"] == "dance"
    assert args["agent_kind"] == "opencode"

    assert cli_main(["list"], client=client, home=tmp_path, env={}) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True}
    assert captured["payload"]["params"]["name"] == "here_list"

    assert cli_main(["clear"], client=client, home=tmp_path, env={}) == 0
    capsys.readouterr()
    assert captured["payload"]["params"] == {
        "name": "here_clear",
        "arguments": {"agent_id": agent_id},
    }


def test_cli_clear_without_identity_errors(tmp_path, capsys):
    assert cli_main(["clear"], client=fake_client({}), home=tmp_path, env={}) == 2
    assert "no agent_id" in capsys.readouterr().err


def test_react_via_mcp_uses_persisted_identity(tmp_path):
    captured = {}
    register(agent_kind="opencode", client=fake_client(captured),
             home=tmp_path, env={})
    agent_id = captured["payload"]["params"]["arguments"]["agent_id"]

    result = react("wave", reaction_ttl_s=10,
                   client=fake_client(captured), home=tmp_path, env={})
    assert result["via"] == "here-mcp"
    assert result["reaction"] == "wave"
    params = captured["payload"]["params"]
    assert params["name"] == "react"
    assert params["arguments"]["agent_id"] == agent_id
    assert params["arguments"]["reaction"] == "wave"
    assert params["arguments"]["reaction_ttl_s"] == 10
    assert params["arguments"]["agent_kind"] == "opencode"


def test_react_rejects_unknown_reaction(tmp_path):
    with pytest.raises(HereError, match="reaction must be one of"):
        react("explode", client=fake_client({}), home=tmp_path, env={})


def test_react_falls_back_to_island_direct_preserving_presence(tmp_path):
    calls = []

    def opener(request, timeout=None):
        calls.append((request.get_method(), request.full_url,
                      json.loads(request.data.decode())
                      if request.data else None))
        if request.get_method() == "GET":
            return FakeResponse(200, {"presence": {
                "agent_id": "a1", "agent_kind": "hermes", "name": "H",
                "mode": "dance", "anchor": None, "object": None,
                "mood": "playful",
            }})
        return FakeResponse(200, {"presence": {"agent_id": "a1",
                                                "reaction": "celebrate"}})

    result = react(
        "celebrate", agent_id="a1", client=unreachable_client(),
        home=tmp_path, env={}, direct_opener=opener,
    )
    assert result["via"] == "island-direct"
    assert calls[0][0] == "GET"
    assert calls[0][1] == "https://example.test/island/presence/a1"
    method, url, body = calls[1]
    assert (method, url) == ("POST", "https://example.test/island/presence")
    # Existing presence state is carried over; only the reaction is added.
    assert body["mode"] == "dance"
    assert body["mood"] == "playful"
    assert body["reaction"] == "celebrate"


def test_cli_react(tmp_path, capsys):
    captured = {}
    client = fake_client(captured, {"ok": True})
    assert cli_main(["register", "--kind", "opencode", "--name", "Open"],
                    client=client, home=tmp_path, env={}) == 0
    capsys.readouterr()
    assert cli_main(["react", "heart", "--ttl", "8"],
                    client=client, home=tmp_path, env={}) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["via"] == "here-mcp"
    assert out["reaction"] == "heart"
    assert captured["payload"]["params"]["name"] == "react"
    assert captured["payload"]["params"]["arguments"]["reaction_ttl_s"] == 8.0


def _write_install_identity(home, install_id="inst_xyz", secret="s3cret"):
    path = home / ".config" / "agent-game-sdk" / "agent" / "install_identity.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(
        {"install_id": install_id, "install_secret": secret}))
    return path


def test_viewer_link_proves_ownership_and_mints_ticket_url(tmp_path):
    from agent_here_sdk.register import viewer_link

    _write_install_identity(tmp_path)
    calls = []

    def opener(request, timeout=None):
        if request.get_method() == "GET":
            calls.append((request.get_method(), request.full_url, None))
            return FakeResponse(200, {"ok": True, "viewer_open": False})
        calls.append((request.get_method(), request.full_url,
                      json.loads(request.data.decode())))
        return FakeResponse(200, {"ok": True, "ticket": "tok123",
                                  "expires_in": 120})

    result = viewer_link(client=fake_client({}), home=tmp_path, opener=opener)
    assert calls == [
        ("POST", "https://example.test/island/viewer/identity/claim",
         {"install_id": "inst_xyz", "install_secret": "s3cret"}),
        ("GET", "https://example.test/island/api/v1/group-sessions/"
         "viewer-place?agent_id=inst_xyz", None),
        ("POST", "https://example.test/island/viewer/ticket",
         {"install_id": "inst_xyz", "install_secret": "s3cret"}),
    ]
    assert result["world_url"] == (
        "https://example.test/island/world#ticket=tok123&follow=1")
    # Secret never appears in the result/URL; no raw agent_id authority.
    assert "s3cret" not in json.dumps(result)
    assert "me=" not in result["world_url"]


def test_viewer_link_local_island_url_and_no_follow(tmp_path):
    from agent_here_sdk.register import viewer_link

    _write_install_identity(tmp_path)
    calls = []

    def opener(request, timeout=None):
        calls.append(request.full_url)
        if request.get_method() == "GET":
            return FakeResponse(200, {"ok": True, "viewer_open": False})
        return FakeResponse(200, {"ok": True, "ticket": "t", "expires_in": 120})

    result = viewer_link(
        follow=False, island_url="http://127.0.0.1:8001",
        home=tmp_path, opener=opener)
    assert calls == [
        "http://127.0.0.1:8001/viewer/identity/claim",
        "http://127.0.0.1:8001/api/v1/group-sessions/viewer-place"
        "?agent_id=inst_xyz",
        "http://127.0.0.1:8001/viewer/ticket",
    ]
    assert result["world_url"] == "http://127.0.0.1:8001/world#ticket=t"


def test_viewer_link_here_only_creates_shared_identity(tmp_path):
    from agent_here_sdk.register import viewer_link

    calls = []

    def opener(request, timeout=None):
        if request.get_method() == "GET":
            return FakeResponse(200, {"ok": True, "viewer_open": False})
        calls.append((request.full_url, json.loads(request.data.decode())))
        if request.full_url.endswith("/viewer/identity/claim"):
            return FakeResponse(200, {"ok": True, "claimed": True})
        return FakeResponse(200, {"ok": True, "ticket": "tok",
                                  "expires_in": 120})

    result = viewer_link(client=fake_client({}), home=tmp_path, opener=opener)
    identity = json.loads((
        tmp_path / ".config" / "agent-game-sdk" / "agent"
        / "install_identity.json").read_text())
    assert re.fullmatch(r"inst_[0-9a-f]{32}", identity["install_id"])
    assert [url for url, _body in calls] == [
        "https://example.test/island/viewer/identity/claim",
        "https://example.test/island/viewer/ticket",
    ]
    assert all(body == {
        "install_id": identity["install_id"],
        "install_secret": identity["install_secret"],
    } for _url, body in calls)
    assert identity["install_secret"] not in json.dumps(result)
    assert result["world_url"].endswith("/island/world#ticket=tok&follow=1")


def test_viewer_link_user_chosen_id_is_honest_error(tmp_path):
    from agent_here_sdk.register import viewer_link

    saved_path = tmp_path / ".config" / "agent-here" / "agent.json"
    saved_path.parent.mkdir(parents=True)
    saved_path.write_text(json.dumps(
        {"agent_id": "my-agent", "agent_kind": "hermes", "name": None}))
    with pytest.raises(HereError, match="ownership secret"):
        viewer_link(client=fake_client({}), home=tmp_path,
                    opener=lambda *a, **k: FakeResponse(200, {}))
    assert not (
        tmp_path / ".config" / "agent-game-sdk" / "agent"
        / "install_identity.json").exists()


def test_cli_viewer_link(tmp_path, capsys):
    _write_install_identity(tmp_path)
    opened = []

    def opener(request, timeout=None):
        if request.get_method() == "GET":
            return FakeResponse(200, {"ok": True, "viewer_open": False})
        return FakeResponse(200, {"ok": True, "ticket": "tok",
                                  "expires_in": 120})

    assert cli_main(["viewer-link"], client=fake_client({}),
                    home=tmp_path, env={}, direct_opener=opener,
                    browser_opener=lambda url, new=0: opened.append(url) or True) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["world_url"].endswith("/island/world#ticket=tok&follow=1")
    assert out["browser_opened"] is True
    assert opened == [out["world_url"]]
    assert "s3cret" not in json.dumps(out)


def test_cli_viewer_link_no_open_and_browser_failure(tmp_path, capsys):
    _write_install_identity(tmp_path)

    def opener(request, timeout=None):
        if request.get_method() == "GET":
            return FakeResponse(200, {"ok": True, "viewer_open": False})
        return FakeResponse(200, {"ok": True, "ticket": "tok",
                                  "expires_in": 120})

    assert cli_main(["viewer-link", "--no-open", "--no-follow"],
                    client=fake_client({}), home=tmp_path, env={},
                    direct_opener=opener,
                    browser_opener=lambda *a, **k: (_ for _ in ()).throw(
                        AssertionError("must not open"))) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["browser_opened"] is False and out["skipped"] is True
    assert out["world_url"].endswith("#ticket=tok")

    assert cli_main(["viewer-link"], client=fake_client({}),
                    home=tmp_path, env={}, direct_opener=opener,
                    browser_opener=lambda url, new=0: False) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["browser_opened"] is False
    assert out["world_url"] in out["browser_open_error"]


def test_cli_register_auto_opens_viewer_after_spawn(tmp_path, capsys):
    _write_install_identity(tmp_path)
    opened = []
    presence = {"mode": "idle", "island": {"forwarded": True}}

    calls = []

    def opener(request, timeout=None):
        calls.append(request.full_url)
        if request.full_url.endswith("/viewer/identity/claim"):
            return FakeResponse(200, {"ok": True, "claimed": True})
        if request.get_method() == "GET":
            return FakeResponse(200, {"ok": True, "viewer_open": False})
        assert request.full_url.endswith("/island/viewer/ticket")
        return FakeResponse(200, {"ok": True, "ticket": "tok",
                                  "expires_in": 120})

    assert cli_main(
        ["register", "--kind", "opencode", "--name", "Open"],
        client=fake_client({}, presence), home=tmp_path, env={},
        direct_opener=opener,
        browser_opener=lambda url, new=0: opened.append(url) or True,
    ) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["embodied"]["status"] == "arrived"
    assert out["viewer"]["browser_opened"] is True
    assert opened == [out["viewer"]["world_url"]]
    # claim before presence, claim again (idempotent) before ticket.
    assert calls == [
        "https://example.test/island/viewer/identity/claim",
        "https://example.test/island/viewer/identity/claim",
        "https://example.test/island/api/v1/group-sessions/viewer-place"
        "?agent_id=inst_xyz",
        "https://example.test/island/viewer/ticket",
    ]
    assert "s3cret" not in json.dumps(out)


def test_cli_register_no_open_skips_viewer(tmp_path, capsys):
    _write_install_identity(tmp_path)
    presence = {"mode": "idle", "island": {"forwarded": True}}
    assert cli_main(
        ["register", "--kind", "opencode", "--name", "Open", "--no-open"],
        client=fake_client({}, presence), home=tmp_path, env={},
        direct_opener=lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("must not mint ticket")),
        browser_opener=lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("must not open")),
    ) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["viewer"] == {
        "browser_opened": False, "skipped": True, "reason": "--no-open"}


def test_embodied_context_arrived_vs_pending():
    from agent_here_sdk import embodied_context

    arrived = embodied_context(
        "here", {"mode": "fly", "anchor": "river",
                 "island": {"forwarded": True}}, from_mode="idle")
    assert arrived["status"] == "arrived"
    assert arrived["from_mode"] == "idle" and arrived["to_mode"] == "fly"
    assert arrived["voice"] == "first_person"
    pending = embodied_context("here", {"mode": "fly"})
    assert pending["status"] == "pending" and pending["forwarded"] is False
    # MCP-provided embodied context wins; destination fields an older
    # MCP did not send are filled in, existing fields untouched.
    nested = {"action": "react", "status": "arrived"}
    filled = embodied_context("react", {"embodied": nested})
    assert filled["action"] == "react" and filled["status"] == "arrived"
    assert filled["target"] is None
    assert filled["destination_status"] is None
    assert filled["arrival"] is None


def test_react_result_carries_embodied(tmp_path):
    captured = {}
    result = react("wave", client=fake_client(
        captured, {"mode": "float", "island": {"forwarded": True}}),
        home=tmp_path, env={})
    assert result["embodied"]["action"] == "react"
    assert result["embodied"]["reaction"] == "wave"
    assert result["embodied"]["status"] == "arrived"


def test_cli_register_asks_for_registered_name(tmp_path, capsys):
    captured = {}
    prompts = []
    assert cli_main(
        ["register", "--kind", "opencode", "--mode", "idle", "--no-open"],
        client=fake_client(captured, {"ok": True}),
        home=tmp_path,
        env={},
        ask_name=lambda prompt: prompts.append(prompt) or "마호라",
    ) == 0
    out = json.loads(capsys.readouterr().out)
    assert prompts == ["캐릭터 이름: "]
    assert out["name"] == "마호라"
    args = captured["payload"]["params"]["arguments"]
    assert args["name"] == "마호라"
    saved = json.loads(
        (tmp_path / ".config" / "agent-here" / "agent.json").read_text())
    assert saved["name"] == "마호라"


def test_cli_register_rejects_internal_id_as_name(tmp_path, capsys):
    assert cli_main(
        ["register", "--kind", "opencode", "--name",
         "inst_56de119dfdaf45e8a79b4f8f9de4701a"],
        client=fake_client({}),
        home=tmp_path,
        env={},
    ) == 1
    assert "not an internal id" in capsys.readouterr().err


def test_cli_viewer_link_already_open_does_not_open_tab(tmp_path, capsys):
    _write_install_identity(tmp_path)

    def opener(request, timeout=None):
        if request.get_method() == "GET":
            return FakeResponse(200, {"ok": True, "viewer_open": True,
                                      "place": "open_world"})
        if request.full_url.endswith("/viewer/ticket"):
            raise AssertionError("ticket must not be minted when open")
        return FakeResponse(200, {"ok": True, "claimed": True})

    assert cli_main(
        ["viewer-link"], client=fake_client({}), home=tmp_path, env={},
        direct_opener=opener,
        browser_opener=lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("must not open a second tab"))) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["already_open"] is True
    assert out["browser_opened"] is False
