import subprocess

import pytest

from agent_here_sdk.updater import UpdateError, find_repo, update


def make_repo(tmp_path, version="0.1.0", endpoints="2026-12-13.1"):
    repo = tmp_path / "agent-here-sdk"
    (repo / ".git").mkdir(parents=True)
    (repo / "pyproject.toml").write_text(
        f'[project]\nname = "agent-here-sdk"\nversion = "{version}"\n')
    (repo / "config.yaml").write_text(
        f'here_url: "https://example.com/here/mcp"\n'
        f'endpoints_version: "{endpoints}"\n')
    return repo


class FakeRunner:
    """git/pip 호출을 흉내낸다. responses: argv 튜플 -> stdout."""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def __call__(self, argv, cwd=None, capture_output=True, text=True):
        self.calls.append(list(argv))
        key = tuple(argv)
        if key in self.responses:
            return subprocess.CompletedProcess(argv, 0, self.responses[key], "")
        if argv[1:3] == ["-m", "pip"]:
            return subprocess.CompletedProcess(argv, 0, "installed", "")
        if argv[1:4] == ["checkout", "HEAD", "--"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(f"unexpected call: {argv}")


def base_responses(behind="2", ahead="0", dirty=""):
    return {
        ("git", "status", "--porcelain"): dirty,
        ("git", "rev-parse", "--abbrev-ref", "HEAD"): "main",
        ("git", "rev-parse", "HEAD"): "a" * 40,
        ("git", "fetch", "origin", "main"): "",
        ("git", "rev-parse", "origin/main"): "b" * 40,
        ("git", "rev-list", "--count", "HEAD..origin/main"): behind,
        ("git", "rev-list", "--count", "origin/main..HEAD"): ahead,
        ("git", "show", "origin/main:pyproject.toml"):
            '[project]\nname = "agent-here-sdk"\nversion = "0.2.0"\n',
        ("git", "show", "origin/main:config.yaml"):
            'here_url: "https://example.com/here/mcp"\n'
            'endpoints_version: "2026-12-14.1"\n',
        ("git", "merge", "--ff-only", "origin/main"): "Updating",
    }


def test_find_repo_from_cwd(tmp_path):
    repo = make_repo(tmp_path)
    sub = repo / "src"
    sub.mkdir()
    assert find_repo(cwd=sub, env={}) == repo.resolve()


def test_find_repo_missing(tmp_path):
    with pytest.raises(UpdateError):
        find_repo(cwd=tmp_path, env={},
                  package_file=tmp_path / "pkg" / "updater.py")


def test_check_reports_versions_without_merging(tmp_path):
    repo = make_repo(tmp_path)
    runner = FakeRunner(base_responses())
    result = update(repo=str(repo), check=True, runner=runner, home=tmp_path)
    assert result["update_available"] is True
    assert result["behind"] == 2
    assert result["version"] == "0.1.0"
    assert result["remote_version"] == "0.2.0"
    assert result["remote_endpoints_version"] == "2026-12-14.1"
    assert not any("merge" in call for call in runner.calls)


def test_update_fast_forwards_and_reinstalls(tmp_path):
    repo = make_repo(tmp_path)
    runner = FakeRunner(base_responses())
    result = update(repo=str(repo), runner=runner, home=tmp_path,
                    python="python3")
    assert result["updated"] is True
    assert result["installed"] is True
    assert ("git", "merge", "--ff-only", "origin/main") in [
        tuple(c) for c in runner.calls]
    assert any(c[1:3] == ["-m", "pip"] for c in runner.calls)


def test_update_up_to_date(tmp_path):
    repo = make_repo(tmp_path)
    runner = FakeRunner(base_responses(behind="0"))
    result = update(repo=str(repo), runner=runner, home=tmp_path)
    assert result["updated"] is False
    assert not any("merge" in call for call in runner.calls)


def test_update_refuses_dirty_tree(tmp_path):
    repo = make_repo(tmp_path)
    runner = FakeRunner(base_responses(dirty=" M README.md"))
    with pytest.raises(UpdateError, match="dirty"):
        update(repo=str(repo), runner=runner, home=tmp_path)
    assert not any("fetch" in call for call in runner.calls)


def test_update_overwrites_local_endpoint_config(tmp_path):
    # 로컬 테스트 주소로 고쳐둔 config.yaml은 공식 주소로 덮어쓴다.
    repo = make_repo(tmp_path)
    runner = FakeRunner(base_responses(
        dirty=" M config.yaml\n M src/agent_here_sdk/config.yaml"))
    result = update(repo=str(repo), runner=runner, home=tmp_path,
                    python="python3")
    assert result["updated"] is True
    assert result["overwritten_local_config"] == [
        "config.yaml", "src/agent_here_sdk/config.yaml"]
    assert ("git", "checkout", "HEAD", "--", "config.yaml",
            "src/agent_here_sdk/config.yaml") in [
        tuple(c) for c in runner.calls]
    assert ("git", "merge", "--ff-only", "origin/main") in [
        tuple(c) for c in runner.calls]


def test_update_local_config_plus_other_dirty_refuses(tmp_path):
    repo = make_repo(tmp_path)
    runner = FakeRunner(base_responses(
        dirty=" M config.yaml\n M src/agent_here_sdk/cli.py"))
    with pytest.raises(UpdateError, match="dirty"):
        update(repo=str(repo), runner=runner, home=tmp_path)
    assert not any("checkout" in call for call in runner.calls)


def test_update_up_to_date_restores_local_endpoint_config(tmp_path):
    repo = make_repo(tmp_path)
    runner = FakeRunner(base_responses(behind="0", dirty=" M config.yaml"))
    result = update(repo=str(repo), runner=runner, home=tmp_path,
                    python="python3")
    assert result["updated"] is False
    assert result["overwritten_local_config"] == ["config.yaml"]
    assert result["installed"] is True
    assert not any("merge" in call for call in runner.calls)


def test_check_reports_local_endpoint_config_without_discarding(tmp_path):
    repo = make_repo(tmp_path)
    runner = FakeRunner(base_responses(dirty=" M config.yaml"))
    result = update(repo=str(repo), check=True, runner=runner, home=tmp_path)
    assert result["local_endpoint_config"] == ["config.yaml"]
    assert not any("checkout" in call for call in runner.calls)


def test_update_diverged_keeps_local_endpoint_config(tmp_path):
    repo = make_repo(tmp_path)
    runner = FakeRunner(base_responses(
        behind="1", ahead="1", dirty=" M config.yaml"))
    with pytest.raises(UpdateError, match="diverged"):
        update(repo=str(repo), runner=runner, home=tmp_path)
    assert not any("checkout" in call for call in runner.calls)


def test_update_refuses_diverged(tmp_path):
    repo = make_repo(tmp_path)
    runner = FakeRunner(base_responses(behind="1", ahead="1"))
    with pytest.raises(UpdateError, match="diverged"):
        update(repo=str(repo), runner=runner, home=tmp_path)
    assert not any("merge" in call for call in runner.calls)
