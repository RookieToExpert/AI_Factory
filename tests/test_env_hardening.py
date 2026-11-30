from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from devflow.config import AppConfig, FeishuConfig, PipelineConfig, ProjectConfig, ProxyConfig
from devflow.git_ops import bootstrap_worktree, verify_project_baseline
from devflow.prompts import build_dev_prompt


def _cfg(tmp_path: Path) -> AppConfig:
    import os
    return AppConfig(
        data_dir=tmp_path,
        env_path=os.environ.get("PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"),
        proxy=ProxyConfig(),
        feishu=FeishuConfig("", "", False, {}),
        roles={},
        effort_presets={},
        pipeline=PipelineConfig(),
        projects={},
    )


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "README.md").write_text("ok", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=test@example.invalid", "-c", "user.name=test", "commit", "-qm", "init"],
        check=True,
    )
    sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    subprocess.run(["git", "-C", str(repo), "update-ref", "refs/remotes/origin/main", sha], check=True)
    return repo


def test_bootstrap_links_excludes_and_runs_setup(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    repo = _repo(tmp_path)
    wt = tmp_path / "wt"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(wt)], check=True)
    source = tmp_path / "shared.env"
    source.write_text("VALUE=1", encoding="utf-8")
    project = ProjectConfig(
        "demo", "Demo", (), "owner/repo", "main", "", "", (),
        setup_commands=((sys.executable, "-c", "from pathlib import Path; Path('setup.ok').write_text('yes')"),),
        shared_links=({"source": str(source), "target": ".env"},),
    )
    bootstrap_worktree(cfg, project, wt)
    assert (wt / ".env").is_symlink()
    assert (wt / "setup.ok").read_text(encoding="utf-8") == "yes"
    assert ".env" in (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8").splitlines()

    with pytest.raises(ValueError):
        bootstrap_worktree(cfg, ProjectConfig(**{**project.__dict__, "shared_links": ({"source": str(source), "target": "../escape"},)}), wt)


def test_verify_project_baseline_cleans_detached_worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _cfg(tmp_path)
    repo = _repo(tmp_path)
    project = ProjectConfig(
        "demo", "Demo", (), "owner/repo", "main", "", "", ((sys.executable, "-c", "from pathlib import Path; assert Path('setup.ok').exists()"),),
        setup_commands=((sys.executable, "-c", "from pathlib import Path; Path('setup.ok').write_text('yes')"),),
    )
    monkeypatch.setattr("devflow.git_ops.ensure_clean_mirror", lambda _cfg, _project: repo)
    report = verify_project_baseline(cfg, project)
    assert report.passed
    assert not list(cfg.worktrees_dir.glob("_preflight-demo-*"))


def test_dev_prompt_includes_tail_of_failed_test_output(tmp_path: Path) -> None:
    project = ProjectConfig("demo", "Demo", (), "owner/repo", "main", "Python", "", ())
    prompt = build_dev_prompt(project, {"title": "fix"}, [], attempt=2, last_test_output="real failure output")
    assert "编排器实测失败输出" in prompt
    assert "real failure output" in prompt


def test_web_api_project_bootstrap_fields_and_test_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import argparse
    import json
    import urllib.error
    import urllib.request
    import yaml

    from devflow.config import load_config
    from devflow.feishu import Notifier
    from devflow.git_ops import TestReport
    from devflow.pipeline import Orchestrator
    from devflow.store import TaskStore
    from devflow.web import start_web_server

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        yaml.safe_dump(
            {
                "data_dir": str(tmp_path),
                "web": {"enabled": True, "host": "127.0.0.1", "port": 0, "require_auth_local": False},
                "feishu": {"chat_id": "c1", "owner_open_id": "u1", "require_mention": True, "bots": {}},
                "roles": {
                    "supervisor": {"cli": "agy", "model": "m1", "effort": "high"},
                    "dev": {"cli": "codex", "model": "m2", "effort": "high"},
                    "audit": {"cli": "codex", "model": "m3", "effort": "high"},
                    "release": {"cli": "codex", "model": "m4", "effort": "low"},
                },
                "projects": {
                    "demo": {
                        "label": "Demo",
                        "aliases": ["demo"],
                        "repository": "owner/demo",
                        "default_branch": "main",
                        "test_commands": [["pytest"]],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    orch = Orchestrator(cfg, TaskStore(cfg.db_path), Notifier(cfg.feishu, enabled=False))
    handle = start_web_server(orch, host="127.0.0.1", port=0)

    def req(method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(
            f"{handle.url}{path}",
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode())

    try:
        status, saved = req(
            "PUT",
            "/api/projects/demo",
            {
                "label": "Demo",
                "repository": "owner/demo",
                "aliases": ["demo"],
                "test_commands": [["pytest"]],
                "setup_commands": [["python3", "-m", "venv", ".venv"]],
                "shared_links": [{"source": "~/.cache/demo", "target": ".cache/demo"}],
                "deploy": {"type": "none"},
            },
        )
        assert status == 200
        assert saved["setup_commands"] == [["python3", "-m", "venv", ".venv"]]
        assert saved["shared_links"] == [{"source": "~/.cache/demo", "target": ".cache/demo"}]

        _, projects = req("GET", "/api/projects")
        assert projects[0]["setup_commands"] == [["python3", "-m", "venv", ".venv"]]
        assert projects[0]["shared_links"] == [{"source": "~/.cache/demo", "target": ".cache/demo"}]

        # Traversal or root target must return 400
        for bad_target in ("../escape", "/etc/passwd", "."):
            with pytest.raises(urllib.error.HTTPError) as exc:
                req(
                    "PUT",
                    "/api/projects/demo",
                    {
                        "label": "Demo",
                        "repository": "owner/demo",
                        "shared_links": [{"source": "/tmp/x", "target": bad_target}],
                    },
                )
            assert exc.value.code == 400

        monkeypatch.setattr(
            "devflow.web.verify_project_baseline",
            lambda _cfg, _proj: TestReport(passed=False, summary="❌ pytest (rc=1)", output="AssertionError: boom"),
        )
        status, check = req("POST", "/api/projects/demo/test-check", {})
        assert status == 200
        assert check["passed"] is False
        assert "AssertionError: boom" in check["output"]
    finally:
        handle.stop()


def test_fail_fast_feeds_real_test_output_to_dev_and_pauses_at_max_rework(tmp_path: Path) -> None:
    from unittest.mock import patch

    from devflow.git_ops import TestReport
    from devflow.pipeline import Orchestrator
    from devflow.runners import RunResult
    from devflow.store import TaskStore
    from tests.test_pipeline import FakeNotifier, _make_cfg, _msg, _ok_plan

    class PromptCapturingRunner:
        def __init__(self, responses: list[dict]) -> None:
            self.responses = list(responses)
            self.calls: list[dict] = []

        def run_structured(self, *, stage, role_cfg, prompt, **kwargs):
            self.calls.append({"stage": stage, "prompt": prompt})
            return RunResult(
                data=self.responses.pop(0),
                raw_output="{}",
                duration_sec=0.1,
                cli=role_cfg.cli,
                model=role_cfg.model,
                effort=role_cfg.effort,
                session_id="sess-ff",
            )

    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = PromptCapturingRunner([
        _ok_plan(),
        {"status": "ok", "summary": "r1", "changed_files": ["a.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
        {"status": "ok", "summary": "r2", "changed_files": ["a.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
        {"status": "ok", "summary": "r3", "changed_files": ["a.go"], "tests_run": "ok", "notes_for_reviewer": "", "question": ""},
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner)
    wt = tmp_path / "wt-ff"
    wt.mkdir()

    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/ff", "base111")),
        patch("devflow.pipeline.commit_worktree_changes", side_effect=[("h1", "d1", "hash1"), ("h2", "d2", "hash2"), ("h3", "d3", "hash3")]),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(False, "❌ go test (rc=1)", "FAIL TestFoo: expected 2 got 1")),
    ):
        orch.handle_incoming(_msg("mf1", "rayctl fix ff"))
        orch.handle_incoming(_msg("mf2", "go", root_id="mf1"))
        task = store.find_by_thread_or_root(thread_id=None, root_id="mf1", parent_id=None)
        assert task is not None
        assert task.status == "NEEDS_USER"
        assert task.rework_count == 2
        assert "FAIL TestFoo: expected 2 got 1" in (task.last_question or "")
        # Audit must NEVER be called when tests stay red
        assert not any(c["stage"].startswith("audit-") for c in runner.calls)
        # Dev r2 prompt must receive the orchestrator's real failure output
        dev_r2 = [c for c in runner.calls if c["stage"] == "dev-r2"][0]
        assert "FAIL TestFoo: expected 2 got 1" in dev_r2["prompt"]


def test_doctor_check_tests_exit_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import argparse
    import yaml

    from devflow.git_ops import TestReport
    from devflow.main import cmd_doctor

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        yaml.safe_dump(
            {
                "data_dir": str(tmp_path),
                "feishu": {"chat_id": "c1", "owner_open_id": "u1", "require_mention": True, "bots": {}},
                "roles": {"supervisor": {"cli": "agy", "model": "m1", "effort": "high"}},
                "projects": {
                    "demo": {
                        "label": "Demo",
                        "aliases": ["demo"],
                        "repository": "owner/demo",
                        "default_branch": "main",
                        "test_commands": [["pytest"]],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("devflow.main.dns_fallback.install", lambda: None)
    monkeypatch.setattr(
        "devflow.main.subprocess.run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, stdout="ok", stderr=""),
    )
    args = argparse.Namespace(config=str(cfg_file), check_tests=True)

    monkeypatch.setattr("devflow.main.verify_project_baseline", lambda _c, _p: TestReport(True, "✅ ok", ""))
    assert cmd_doctor(args) == 0

    monkeypatch.setattr("devflow.main.verify_project_baseline", lambda _c, _p: TestReport(False, "❌ fail", "err"))
    assert cmd_doctor(args) == 1
