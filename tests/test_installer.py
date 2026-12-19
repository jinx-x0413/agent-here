"""install-skill: 스킬이 실제로 에이전트 스킬 디렉터리에 생기는지."""
from agent_here_sdk import cli
from agent_here_sdk.installer import (
    SKILL_SRC, detect_targets, install_skills, parse_target_choice,
    resolve_targets, skill_dir,
)


def test_skill_source_bundled():
    text = SKILL_SRC.read_text(encoding="utf-8")
    assert "name: agent-here" in text
    assert "agent-here register" in text


def test_install_skill_creates_file_per_target(tmp_path):
    result = install_skills("opencode,claude,codex,hermes,pi",
                            home=tmp_path, env={})
    assert result["targets"] == ["opencode", "claude", "codex", "hermes",
                                 "pi"]
    for target in result["targets"]:
        dest = skill_dir(target, tmp_path, env={}) / "SKILL.md"
        assert dest.exists(), dest
        text = dest.read_text(encoding="utf-8")
        assert "name: agent-here" in text
        assert f"Host identity: you are `{target}`" in text
        assert f"agent-here register --kind {target} --mode idle" in text


def test_openclaw_is_manual_note(tmp_path):
    result = install_skills("openclaw", home=tmp_path)
    assert "manual" in result["results"][0]


def test_none_installs_nothing_and_is_remembered(tmp_path):
    assert install_skills("none", home=tmp_path)["targets"] == []
    # 기억된 선택: 다시 물지 않고 없음 유지
    assert resolve_targets("", home=tmp_path, is_tty=True,
                           ask=lambda _: "1") == []


def test_remembered_choice_reused(tmp_path):
    install_skills("codex", home=tmp_path)
    assert resolve_targets("", home=tmp_path, is_tty=True,
                           ask=lambda _: "1") == ["codex"]
    # --choose-targets 면 다시 묻는다
    assert resolve_targets("", home=tmp_path, is_tty=True, choose=True,
                           ask=lambda _: "2") == ["claude"]


def test_noninteractive_takes_detected(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".config" / "opencode").mkdir(parents=True)
    detected = detect_targets(tmp_path)
    assert "claude" in detected and "opencode" in detected
    assert resolve_targets("", home=tmp_path, is_tty=False) == detected


def test_parse_target_choice():
    detected = ["opencode"]
    assert parse_target_choice("", detected) == ["opencode"]
    assert parse_target_choice("1,3", detected) == ["opencode", "codex"]
    assert parse_target_choice("5", detected) == ["pi"]
    assert parse_target_choice("7", detected) == [
        "opencode", "claude", "codex", "hermes", "pi", "openclaw"]
    assert parse_target_choice("8", detected) == []
    assert parse_target_choice("x", detected) is None
    assert parse_target_choice("99", detected) is None


def test_cli_install_skill(tmp_path, capsys):
    rc = cli.main(["install-skill", "--target", "hermes"], home=tmp_path)
    assert rc == 0
    assert (tmp_path / ".hermes" / "skills" / "agent-here"
            / "SKILL.md").exists()
    assert "hermes" in capsys.readouterr().out


def test_ensure_cli_link_replaces_old_pip_install(tmp_path):
    """옛 pip 설치본(일반 파일)이 ~/.local/bin에 있어도 백업 후 심링크로 교체."""
    import os
    if os.name == "nt":
        return
    from agent_here_sdk.installer import ensure_cli_link
    bindir = tmp_path / ".local" / "bin"
    bindir.mkdir(parents=True)
    old = bindir / "agent-here"
    old.write_text("#!/bin/sh\necho old-no-update\n")
    venv_bin = tmp_path / "clone" / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "agent-here").write_text("#!/bin/sh\necho new\n")
    msg = ensure_cli_link(home=tmp_path, executable=str(venv_bin / "python"))
    assert old.is_symlink()
    assert os.readlink(old) == str(venv_bin / "agent-here")
    assert list(bindir.glob("agent-here.bak-*")), msg
    # idempotent
    assert "ok" in ensure_cli_link(home=tmp_path,
                                   executable=str(venv_bin / "python"))


def test_install_command_includes_cli_link(tmp_path, monkeypatch):
    import os
    if os.name == "nt":
        return
    from agent_here_sdk.cli import main
    rc = main(["install", "--target", "none"], home=tmp_path)
    assert rc == 0
    assert (tmp_path / ".local" / "bin" / "agent-here").is_symlink()


def test_pi_skill_dir_default_and_env_override(tmp_path):
    assert skill_dir("pi", tmp_path, env={}) == (
        tmp_path / ".pi" / "agent" / "skills" / "agent-here")
    custom = tmp_path / "elsewhere" / "pi-agent"
    env = {"PI_CODING_AGENT_DIR": str(custom)}
    assert skill_dir("pi", tmp_path, env=env) == (
        custom / "skills" / "agent-here")
    # 빈 override는 기본 경로로 돌아간다
    assert skill_dir("pi", tmp_path,
                     env={"PI_CODING_AGENT_DIR": "  "}) == (
        tmp_path / ".pi" / "agent" / "skills" / "agent-here")


def test_pi_install_fixes_kind_and_respects_env_dir(tmp_path):
    custom = tmp_path / "pi-agent"
    result = install_skills(
        "pi", home=tmp_path, env={"PI_CODING_AGENT_DIR": str(custom)})
    dest = custom / "skills" / "agent-here" / "SKILL.md"
    assert dest.exists(), result
    text = dest.read_text(encoding="utf-8")
    assert "Host identity: you are `pi`" in text
    assert "agent-here register --kind pi --mode idle" in text
    # 기본 경로에는 만들지 않는다
    assert not (tmp_path / ".pi").exists()


def test_pi_detected_by_config_dir_or_env_dir(tmp_path, monkeypatch):
    import shutil as _shutil
    monkeypatch.setattr(_shutil, "which", lambda _cmd: None)
    assert "pi" not in detect_targets(tmp_path, env={})
    (tmp_path / ".pi" / "agent").mkdir(parents=True)
    assert "pi" in detect_targets(tmp_path, env={})
    other = tmp_path / "other-home"
    other.mkdir()
    custom = tmp_path / "pi-agent"
    custom.mkdir()
    assert "pi" in detect_targets(
        other, env={"PI_CODING_AGENT_DIR": str(custom)})
    # override가 없는 디렉터리를 가리키면 감지하지 않는다
    assert "pi" not in detect_targets(
        other, env={"PI_CODING_AGENT_DIR": str(tmp_path / "nope")})


def test_cli_install_skill_pi(tmp_path, capsys):
    rc = cli.main(["install-skill", "--target", "pi"], home=tmp_path,
                  env={})
    assert rc == 0
    assert (tmp_path / ".pi" / "agent" / "skills" / "agent-here"
            / "SKILL.md").exists()
    assert "pi" in capsys.readouterr().out
