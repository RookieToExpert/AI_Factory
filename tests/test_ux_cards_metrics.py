from pathlib import Path
from types import SimpleNamespace

from devflow.feishu import build_feishu_card
from devflow.store import TaskStore
from devflow.pipeline import Orchestrator
from devflow.web import _model_metrics, resolve_web_base_url, task_web_url


def test_feishu_card_at_color_and_title():
    card = build_feishu_card('<at user_id="ou_test"></at> ✅ **完成** `DF-1`')
    assert card["schema"] == "2.0"
    assert card["header"]["template"] == "green"
    assert card["header"]["title"]["content"] == "✅ 完成 DF-1"
    assert "<at id=ou_test></at>" in card["body"]["elements"][0]["content"]
    assert "`DF-1`" in card["body"]["elements"][0]["content"]


def test_feishu_card_color_inference():
    assert build_feishu_card("⏸ paused")["header"]["template"] == "orange"
    assert build_feishu_card("❌ failed")["header"]["template"] == "red"
    assert build_feishu_card("📋 plan")["header"]["template"] == "blue"


def test_web_deep_link_public_override():
    cfg = SimpleNamespace(web=SimpleNamespace(public_url="https://console.example/", host="127.0.0.1", port=8787))
    assert resolve_web_base_url(cfg) == "https://console.example"
    assert task_web_url(cfg, "DF-1", "plan") == "https://console.example/?task=DF-1&sub=plan"


def test_dev_round_uses_history(tmp_path: Path):
    store = TaskStore(tmp_path / "state.db")
    task = store.create_task(chat_id="c", root_message_id="m", thread_id=None, project_id=None, request_text="x", preset=None)
    store.log_event(task.id, "DEVELOPING", "dev_done", "r1")
    orch = object.__new__(Orchestrator)
    orch.store = store
    assert orch._next_dev_round(store.get_task(task.id)) == 2
    assert store.get_task(task.id).dev_round == 2


def test_model_metrics_reconciles_old_finished_lines(tmp_path: Path):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "devflow.log").write_text(
        "Starting t stage=plan cli=agy model=claude-opus-5-5-high effort=high\n"
        "Finished t stage=plan cli=agy in 1.0s\n"
        "Transient capacity hit on agy/claude-opus-5-5-high\n"
        "resuming session s on agy/claude-opus-5-5-high\n",
        encoding="utf-8",
    )
    role = SimpleNamespace(model="claude-opus-5-5-high", fallback=())
    cfg = SimpleNamespace(logs_dir=logs, roles={"supervisor": role})
    orch = SimpleNamespace(cfg=cfg, store=SimpleNamespace(list_recent_events=lambda _limit: []))
    metrics = _model_metrics(orch, cfg)["claude-opus-5-5-high"]
    assert metrics["starts"] == metrics["completions"] == 1
    assert metrics["capacity_hits"] == metrics["resumes"] == 1



def test_model_metrics_ignores_fraction_in_resume_line(tmp_path: Path):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "devflow.log").write_text(
        "2026-11-30 13:09:11 WARNING Transient capacity hit on codex/gpt-6.2-astra "
        "(progress=True, consec_miss=0/5, resume=13/80); cooling down 8s and resuming session sid-1\n",
        encoding="utf-8",
    )
    role = SimpleNamespace(model="gpt-6.2-astra", fallback=())
    cfg = SimpleNamespace(logs_dir=logs, roles={"dev": role})
    orch = SimpleNamespace(cfg=cfg, store=SimpleNamespace(list_recent_events=lambda _limit: []))
    all_metrics = _model_metrics(orch, cfg)
    assert "80" not in all_metrics
    assert all_metrics["gpt-6.2-astra"]["capacity_hits"] == 1
    assert all_metrics["gpt-6.2-astra"]["resumes"] == 1


def test_resolve_pytest_uses_worktree_or_runtime_venv(tmp_path: Path, monkeypatch):
    from devflow.git_ops import _resolve_test_command

    monkeypatch.setattr("devflow.git_ops.shutil.which", lambda _name, path=None: None)
    wt = tmp_path / "wt"
    venv_pytest = wt / ".venv" / "bin" / "pytest"
    venv_pytest.parent.mkdir(parents=True)
    venv_pytest.write_text("#!/bin/sh\n", encoding="utf-8")

    resolved = _resolve_test_command(("pytest", "-v"), wt, {"PATH": "/usr/bin"})
    assert resolved == [str(venv_pytest), "-v"]


def test_probe_python_without_global_pytest_suggests_venv_setup(tmp_path: Path, monkeypatch):
    import subprocess
    from devflow.project_admin import probe_github_repo
    from devflow.config import AppConfig, FeishuConfig, PipelineConfig, ProxyConfig

    mirror = tmp_path / "repos" / "demo"
    mirror.mkdir(parents=True)
    (mirror / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")

    cfg = AppConfig(
        data_dir=tmp_path,
        env_path="/usr/bin:/bin",
        proxy=ProxyConfig(),
        feishu=FeishuConfig("", "", False, {}),
        roles={},
        effort_presets={},
        pipeline=PipelineConfig(),
        projects={},
    )
    monkeypatch.setattr("devflow.project_admin.ensure_clean_mirror", lambda _c, _p: mirror)
    monkeypatch.setattr("devflow.project_admin.subprocess.run", lambda *a, **k: subprocess.CompletedProcess(a[0], 1, "", ""))
    monkeypatch.setattr("shutil.which", lambda _n, path=None: None)

    res = probe_github_repo(cfg, "owner/demo")
    assert res["setup_commands"][0] == ["python3", "-m", "venv", ".venv"]
    assert res["test_commands"] == [[".venv/bin/pytest", "-v"]]



def test_resolve_mentioned_roles_matches_by_open_id_and_ignores_humans():
    from devflow.feishu import resolve_mentioned_roles

    by_id = {"ou_bot_sup": "supervisor", "ou_bot_audit": "audit"}
    by_name = {"supervisor": "supervisor", "audit": "audit"}

    # Bot display name in Feishu differs from config.yaml name -> still matches via open_id!
    ok, roles = resolve_mentioned_roles(
        [{"id": {"open_id": "ou_bot_sup"}, "name": "CustomDisplayName"}],
        by_id,
        by_name,
    )
    assert ok is True and roles == ("supervisor",)

    # Mentioning a human colleague must NOT trigger a new top-level task
    ok_human, roles_human = resolve_mentioned_roles(
        [{"id": {"open_id": "ou_colleague"}, "name": "Alice"}],
        by_id,
        by_name,
    )
    assert ok_human is False and roles_human == ()

    # If /bot/v3/info failed at boot (empty open_id map), fall back conservatively so @bot is never dropped
    ok_fb, roles_fb = resolve_mentioned_roles(
        [{"id": {"open_id": "ou_bot_sup"}, "name": "CustomDisplayName"}],
        {},
        by_name,
    )
    assert ok_fb is True and roles_fb == ()



def test_build_subprocess_env_appends_runtime_venv_bin(tmp_path: Path):
    import sys
    from devflow.runners import build_subprocess_env, detect_host_capabilities
    from tests.test_pipeline import _make_cfg

    cfg = _make_cfg(tmp_path)
    env = build_subprocess_env(cfg)
    runtime_bin = str(Path(sys.executable).parent)
    assert runtime_bin in env["PATH"].split(":")
    caps = detect_host_capabilities(cfg)
    assert "pytest" in caps["available"]


def test_model_metrics_bounded_tail_and_rate_limit_hits(tmp_path: Path):
    logs = tmp_path / "logs"
    logs.mkdir()
    log_path = logs / "devflow.log"
    # Write > 4 MiB of old log lines (must be skipped by bounded tail read), followed by fresh tail lines
    old_line = "Starting old stage=plan cli=agy model=old-model-ignored effort=high\n"
    pad_count = (4 * 1024 * 1024 // len(old_line)) + 200
    tail = (
        "2026-12-25 10:00:00 INFO Starting t1 stage=dev-r1 cli=codex model=gpt-6.2-astra effort=high\n"
        "2026-12-25 10:00:02 WARNING Upstream rate limit hit on codex/gpt-6.2-astra (pool=openai, progress=False); halting\n"
        "2026-12-25 10:00:03 WARNING Upstream rate limit hit for agy/claude-opus-5-5-high.\n"
        "2026-12-25 10:00:05 INFO Finished t1 stage=dev-r1 cli=codex model=gpt-6.2-astra in 5.0s\n"
    )
    log_path.write_text((old_line * pad_count) + tail, encoding="utf-8")

    role = SimpleNamespace(model="gpt-6.2-astra", fallback=())
    cfg = SimpleNamespace(logs_dir=logs, roles={"dev": role})
    orch = SimpleNamespace(cfg=cfg, store=SimpleNamespace(list_recent_events=lambda _limit: []))
    all_metrics = _model_metrics(orch, cfg)

    assert all_metrics["gpt-6.2-astra"]["starts"] == 1
    assert all_metrics["gpt-6.2-astra"]["completions"] == 1
    assert all_metrics["gpt-6.2-astra"]["rate_limit_hits"] == 1
    assert all_metrics["claude-opus-5-5-high"]["rate_limit_hits"] == 1
    # Bounded read skips the bulk of the >4 MiB head
    assert all_metrics.get("old-model-ignored", {}).get("starts", 0) < pad_count
