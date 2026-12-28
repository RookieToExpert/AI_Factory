"""Offline unit tests for triage/plan-review Feishu visibility and tier source labeling."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
from unittest.mock import patch

from devflow.config import EscalationConfig, TierOverrideConfig
from devflow.export_static import export_static_snapshot, parse_snapshot_js
from devflow.git_ops import DiffStats, TestReport
from devflow.pipeline import Orchestrator, tier_source_label
from devflow.runners import ProcessRegistry
from devflow.store import TaskStore
from devflow.web import _board_payload, _task_dict
from tests.test_pipeline import FakeNotifier, _msg, _ok_plan
from tests.test_tiering import (
    _RecordingRunner,
    _cfg_with_tiering,
    _ok_audit,
    _ok_dev,
    _ok_release,
)
from tests.test_web_console import _write_temp_config

ROOT = Path(__file__).parents[1]
READONLY_JS = ROOT / "devflow" / "static" / "readonly" / "readonly.js"


def test_tier_source_label_mapping():
    assert tier_source_label("manual_tag") == "手动指定"
    assert tier_source_label("manual_preset") == "预设指定"
    assert tier_source_label("manual_command") == "手动改档"
    assert tier_source_label("rule") == "关键词规则"
    assert tier_source_label("model") == "模型分诊"
    assert tier_source_label("default") == "未开分诊·默认"
    assert tier_source_label("fallback") == "分诊失败·兜底"
    assert tier_source_label("auto_escalation") == "自动升档"
    assert tier_source_label(None) == ""
    assert tier_source_label("") == ""


def test_triage_notifications_cover_all_sources_and_model_meta(tmp_path: Path):
    cfg = _cfg_with_tiering(tmp_path, triage=True, plan_review=False, notify_mode="verbose")
    store = TaskStore(cfg.db_path)

    # 1. Model triage -> includes source label, model name, and duration
    n_model = FakeNotifier(cfg.feishu)
    r_model = _RecordingRunner([
        {"tier": "S", "reason": "单行文案微调", "risk_flags": []},
        _ok_plan(),
    ])
    orch_model = Orchestrator(cfg, store, n_model, runner=r_model, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch_model.handle_incoming(_msg("vis-model", "rayctl tweak button copy"))
    t_model = store.find_by_thread_or_root(thread_id=None, root_id="vis-model", parent_id=None)
    assert t_model is not None and t_model.tier_source == "model"
    triage_posts = [p for p in n_model.posts if p["dedup_key"] == f"triage-{t_model.id}"]
    assert len(triage_posts) == 1
    assert triage_posts[0]["role"] == "supervisor"
    assert triage_posts[0]["parent_message_id"] == t_model.root_message_id
    assert triage_posts[0]["text"] == "🔍 需求分诊：S（模型分诊）· 单行文案微调 · gemini-4-hydrogen-low · 0.5s"
    plan_md_model = (cfg.logs_dir / t_model.id / "plan.md").read_text(encoding="utf-8")
    assert "档位：S（模型分诊）· 单行文案微调" in plan_md_model
    assert any("档位：S（模型分诊）· 单行文案微调" in p["text"] for p in n_model.posts)

    # 2. Manual tag (#S) -> 手动指定, no model suffix
    n_tag = FakeNotifier(cfg.feishu)
    r_tag = _RecordingRunner([_ok_plan()])
    orch_tag = Orchestrator(cfg, store, n_tag, runner=r_tag, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch_tag.handle_incoming(_msg("vis-tag", "#S rayctl fix typo"))
    t_tag = store.find_by_thread_or_root(thread_id=None, root_id="vis-tag", parent_id=None)
    assert t_tag is not None and t_tag.tier_source == "manual_tag"
    tag_post = next(p for p in n_tag.posts if p["dedup_key"] == f"triage-{t_tag.id}")
    assert tag_post["text"] == "🔍 需求分诊：S（手动指定）· 手动指定 #S"

    # 3. Preset (#fast) -> 预设指定
    n_preset = FakeNotifier(cfg.feishu)
    r_preset = _RecordingRunner([_ok_plan()])
    orch_preset = Orchestrator(cfg, store, n_preset, runner=r_preset, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch_preset.handle_incoming(_msg("vis-preset", "#fast rayctl fix typo"))
    t_preset = store.find_by_thread_or_root(thread_id=None, root_id="vis-preset", parent_id=None)
    assert t_preset is not None and t_preset.tier_source == "manual_preset"
    preset_post = next(p for p in n_preset.posts if p["dedup_key"] == f"triage-{t_preset.id}")
    assert preset_post["text"] == "🔍 需求分诊：S（预设指定）· 手动指定 #fast"

    # 4. Keyword hit with a model verdict -> model wins (keywords are only a hint)
    n_rule = FakeNotifier(cfg.feishu)
    r_rule = _RecordingRunner([
        {"tier": "S", "reason": "只是展示用量", "risk_flags": []},
        _ok_plan(),
    ])
    orch_rule = Orchestrator(cfg, store, n_rule, runner=r_rule, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch_rule.handle_incoming(_msg("vis-rule", "rayctl 显示 tokens 消耗"))
    t_rule = store.find_by_thread_or_root(thread_id=None, root_id="vis-rule", parent_id=None)
    assert t_rule is not None and t_rule.tier_source == "model"
    rule_post = next(p for p in n_rule.posts if p["dedup_key"] == f"triage-{t_rule.id}")
    assert rule_post["text"].startswith("🔍 需求分诊：S（模型分诊）· 只是展示用量")


def test_triage_disabled_shows_default_label_and_fixed_reason(tmp_path: Path):
    cfg = _cfg_with_tiering(tmp_path, triage=False, plan_review=False, notify_mode="verbose")
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = _RecordingRunner([_ok_plan()])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())

    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch.handle_incoming(_msg("vis-default", "rayctl add status flag"))

    task = store.find_by_thread_or_root(thread_id=None, root_id="vis-default", parent_id=None)
    assert task is not None
    assert task.tier == "M"
    assert task.tier_source == "default"

    expected_line = "档位：M（未开分诊·默认）· 未开启 pipeline.triage，按 M 执行"
    triage_post = next(p for p in notifier.posts if p["dedup_key"] == f"triage-{task.id}")
    assert triage_post["text"] == "🔍 需求分诊：M（未开分诊·默认）· 未开启 pipeline.triage，按 M 执行"
    assert any(expected_line in p["text"] for p in notifier.posts)
    plan_md = (cfg.logs_dir / task.id / "plan.md").read_text(encoding="utf-8")
    assert expected_line in plan_md


def test_triage_failure_shows_fallback_label_and_error_reason(tmp_path: Path):
    # 1. Triage runner exception -> fallback with error message
    cfg = _cfg_with_tiering(tmp_path, triage=True, plan_review=False, notify_mode="verbose")
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = _RecordingRunner([
        TimeoutError("triage timed out"),
        _ok_plan(),
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch.handle_incoming(_msg("vis-fb-err", "rayctl add flag"))

    task = store.find_by_thread_or_root(thread_id=None, root_id="vis-fb-err", parent_id=None)
    assert task is not None and task.tier == "M" and task.tier_source == "fallback"
    triage_post = next(p for p in notifier.posts if p["dedup_key"] == f"triage-{task.id}")
    assert "🔍 需求分诊：M（分诊失败·兜底）· " in triage_post["text"]
    assert "triage timed out" in triage_post["text"]
    plan_md = (cfg.logs_dir / task.id / "plan.md").read_text(encoding="utf-8")
    assert "档位：M（分诊失败·兜底）· " in plan_md
    assert "triage timed out" in plan_md
    assert any("档位：M（分诊失败·兜底）· " in p["text"] for p in notifier.posts)

    # 2. Missing triage role -> fallback with missing role reason
    cfg_no_role = _cfg_with_tiering(tmp_path / "norole", triage=True, plan_review=False, include_triage_role=False, notify_mode="verbose")
    store2 = TaskStore(cfg_no_role.db_path)
    notifier2 = FakeNotifier(cfg_no_role.feishu)
    orch2 = Orchestrator(cfg_no_role, store2, notifier2, runner=_RecordingRunner([_ok_plan()]), registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "norole/repos/rayctl"):
        orch2.handle_incoming(_msg("vis-fb-role", "rayctl add flag"))
    task2 = store2.find_by_thread_or_root(thread_id=None, root_id="vis-fb-role", parent_id=None)
    assert task2 is not None and task2.tier_source == "fallback"
    triage_post2 = next(p for p in notifier2.posts if p["dedup_key"] == f"triage-{task2.id}")
    assert "分诊失败·兜底" in triage_post2["text"]
    assert "未配置 triage 角色" in triage_post2["text"]


def test_plan_review_approve_and_revise_notifications_and_unique_dedup_keys(tmp_path: Path):
    cfg = _cfg_with_tiering(tmp_path, triage=True, plan_review=False, notify_mode="verbose")
    store = TaskStore(cfg.db_path)

    # 1. Approve flow
    n_ok = FakeNotifier(cfg.feishu)
    r_ok = _RecordingRunner([
        {"tier": "L", "reason": "核心模块重构", "risk_flags": ["arch"]},
        _ok_plan(),
        {"status": "approve", "summary": "方案完整", "issues": []},
    ])
    orch_ok = Orchestrator(cfg, store, n_ok, runner=r_ok, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch_ok.handle_incoming(_msg("vis-rev-ok", "rayctl redesign scheduler"))

    t_ok = store.find_by_thread_or_root(thread_id=None, root_id="vis-rev-ok", parent_id=None)
    assert t_ok is not None and t_ok.status == "AWAITING_GO"
    keys_ok = [p["dedup_key"] for p in n_ok.posts]
    assert len(keys_ok) == len(set(keys_ok))
    start_post = next(p for p in n_ok.posts if p["dedup_key"] == f"plan-review-start-{t_ok.id}-r1")
    done_post = next(p for p in n_ok.posts if p["dedup_key"] == f"plan-review-done-{t_ok.id}-r1")
    assert start_post["role"] == "supervisor"
    assert start_post["text"] == "🧐 claude-opus-5-5-high 正在交叉复核方案…"
    assert done_post["role"] == "supervisor"
    assert done_post["text"] == "✅ 交叉复核通过（claude-opus-5-5-high · 0.5s）"

    # 2. Revise flow -> review start, review revise counts, revision done with adopted/rejected counts
    n_rev = FakeNotifier(cfg.feishu)
    revised_plan = {
        **_ok_plan(),
        "title": "Revised scheduler plan",
        "review_responses": [
            "[采纳] #1 已补充锁保护",
            "[采纳] #2 已补充回滚路径",
            "[不采纳] #3 命名保持向后兼容",
        ],
    }
    r_rev = _RecordingRunner([
        {"tier": "L", "reason": "核心状态机改造", "risk_flags": ["state"]},
        _ok_plan(),
        {
            "status": "revise",
            "summary": "发现 3 处待完善项",
            "issues": [
                {"severity": "blocker", "point": "缺少并发锁", "evidence": "a.go", "suggestion": "加锁"},
                {"severity": "major", "point": "缺少失败回滚", "evidence": "b.go", "suggestion": "补回滚"},
                {"severity": "minor", "point": "变量名可优化", "evidence": "c.go", "suggestion": "重命名"},
            ],
        },
        revised_plan,
    ])
    orch_rev = Orchestrator(cfg, store, n_rev, runner=r_rev, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch_rev.handle_incoming(_msg("vis-rev-edit", "rayctl refactor state machine"))

    t_rev = store.find_by_thread_or_root(thread_id=None, root_id="vis-rev-edit", parent_id=None)
    assert t_rev is not None and t_rev.status == "AWAITING_GO"
    keys_rev = [p["dedup_key"] for p in n_rev.posts]
    assert len(keys_rev) == len(set(keys_rev))

    rev_start = next(p for p in n_rev.posts if p["dedup_key"] == f"plan-review-start-{t_rev.id}-r1")
    rev_done = next(p for p in n_rev.posts if p["dedup_key"] == f"plan-review-done-{t_rev.id}-r1")
    revise_done = next(p for p in n_rev.posts if p["dedup_key"] == f"plan-revise-done-{t_rev.id}-r1")
    assert rev_start["text"] == "🧐 claude-opus-5-5-high 正在交叉复核方案…"
    assert rev_done["text"] == (
        "✏️ 交叉复核提出 3 条修改意见（blocker 1 / major 1 / minor 1），已退回 gemini-4-carbon-high 修订"
    )
    assert revise_done["text"] == "📝 方案已按复核意见修订（采纳 2 条 / 未采纳 1 条）"
    assert all(p["role"] == "supervisor" and p["parent_message_id"] == t_rev.root_message_id for p in (rev_start, rev_done, revise_done))


def test_plan_review_skip_silent_for_tier_but_notified_for_fast_missing_or_error(tmp_path: Path):
    # 1. Tier M does not require review -> card marks unreviewed, NO standalone skip notification
    cfg_m = _cfg_with_tiering(tmp_path / "m", triage=True, plan_review=True, notify_mode="verbose")
    store_m = TaskStore(cfg_m.db_path)
    n_m = FakeNotifier(cfg_m.feishu)
    r_m = _RecordingRunner([
        {"tier": "M", "reason": "常规功能迭代", "risk_flags": []},
        _ok_plan(),
    ])
    orch_m = Orchestrator(cfg_m, store_m, n_m, runner=r_m, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "m/repos/rayctl"):
        orch_m.handle_incoming(_msg("vis-tier-m", "rayctl add json output"))

    t_m = store_m.find_by_thread_or_root(thread_id=None, root_id="vis-tier-m", parent_id=None)
    assert t_m is not None
    assert not any("跳过交叉复核" in p["text"] for p in n_m.posts)
    assert not any(p["dedup_key"].startswith("plan-review-skip-") for p in n_m.posts)
    plan_md_m = (cfg_m.logs_dir / t_m.id / "plan.md").read_text(encoding="utf-8")
    assert "未复核：M 档不需要复核" in plan_md_m
    assert any("未复核：M 档不需要复核" in p["text"] for p in n_m.posts)

    # 2. #fast preset (non-tier mode with plan_review=True) -> posts skip notification
    cfg_fast = _cfg_with_tiering(tmp_path / "fast", triage=False, plan_review=True, notify_mode="verbose")
    store_fast = TaskStore(cfg_fast.db_path)
    n_fast = FakeNotifier(cfg_fast.feishu)
    orch_fast = Orchestrator(cfg_fast, store_fast, n_fast, runner=_RecordingRunner([_ok_plan()]), registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "fast/repos/rayctl"):
        orch_fast.handle_incoming(_msg("vis-fast", "#fast rayctl quick fix"))
    t_fast = store_fast.find_by_thread_or_root(thread_id=None, root_id="vis-fast", parent_id=None)
    assert t_fast is not None
    skip_fast = next(p for p in n_fast.posts if p["dedup_key"] == f"plan-review-skip-{t_fast.id}-r1")
    assert skip_fast["text"] == "⏭ 跳过交叉复核：#fast 预设跳过复核"

    # 3. Missing plan_reviewer role -> posts skip notification
    cfg_miss = _cfg_with_tiering(tmp_path / "miss", triage=False, plan_review=True, include_plan_reviewer=False, notify_mode="verbose")
    store_miss = TaskStore(cfg_miss.db_path)
    n_miss = FakeNotifier(cfg_miss.feishu)
    orch_miss = Orchestrator(cfg_miss, store_miss, n_miss, runner=_RecordingRunner([_ok_plan()]), registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "miss/repos/rayctl"):
        orch_miss.handle_incoming(_msg("vis-miss", "rayctl add flag"))
    t_miss = store_miss.find_by_thread_or_root(thread_id=None, root_id="vis-miss", parent_id=None)
    assert t_miss is not None
    skip_miss = next(p for p in n_miss.posts if p["dedup_key"] == f"plan-review-skip-{t_miss.id}-r1")
    assert skip_miss["text"] == "⏭ 跳过交叉复核：未配置 plan_reviewer 角色"

    # 4. Reviewer exception -> posts start then skip notification
    cfg_err = _cfg_with_tiering(tmp_path / "err", triage=True, plan_review=False, notify_mode="verbose")
    store_err = TaskStore(cfg_err.db_path)
    n_err = FakeNotifier(cfg_err.feishu)
    r_err = _RecordingRunner([
        {"tier": "L", "reason": "大改动", "risk_flags": []},
        _ok_plan(),
        RuntimeError("reviewer timeout"),
    ])
    orch_err = Orchestrator(cfg_err, store_err, n_err, runner=r_err, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "err/repos/rayctl"):
        orch_err.handle_incoming(_msg("vis-err", "rayctl big change"))
    t_err = store_err.find_by_thread_or_root(thread_id=None, root_id="vis-err", parent_id=None)
    assert t_err is not None
    assert any(p["dedup_key"] == f"plan-review-start-{t_err.id}-r1" for p in n_err.posts)
    skip_err = next(p for p in n_err.posts if p["dedup_key"] == f"plan-review-skip-{t_err.id}-r1")
    assert skip_err["text"] == "⏭ 跳过交叉复核：reviewer timeout"


def test_escalation_supplemental_review_posts_start_and_end_notifications(tmp_path: Path):
    cfg = _cfg_with_tiering(
        tmp_path,
        triage=True,
        plan_review=False,
        escalation=EscalationConfig(max_files_S=2, max_lines_S=20, max_files_M=4, max_lines_M=50),
        notify_mode="verbose",
    )
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = _RecordingRunner([
        {"tier": "S", "reason": "看起来只是小改", "risk_flags": []},
        _ok_plan(),
        _ok_dev("changed 5 files"),
        {
            "status": "revise",
            "summary": "并发写入需核查",
            "issues": [
                {"severity": "major", "point": "未加锁", "evidence": "store.go", "suggestion": "加互斥锁"}
            ],
        },
        _ok_audit(),
        _ok_release(),
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())
    wt = tmp_path / "wt-esc-vis"
    wt.mkdir()
    big_stats = DiffStats(files=("a.go", "b.go", "c.go", "d.go", "e.go"), file_count=5, lines_added=60, lines_deleted=10)
    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/esc", "base1")),
        patch("devflow.pipeline.commit_worktree_changes", return_value=("head-esc", "diff --git a/a.go b/a.go\n+x\n", "hash-esc")),
        patch("devflow.pipeline.get_diff_numstat", return_value=big_stats),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(15, "https://github.com/x/y/pull/15")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged-esc"),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="ok"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        orch.handle_incoming(_msg("vis-esc", "rayctl tweak helper"))
        orch.handle_incoming(_msg("vis-esc-go", "go", root_id="vis-esc", mentioned=False))

    task = store.find_by_thread_or_root(thread_id=None, root_id="vis-esc", parent_id=None)
    assert task is not None and task.status == "DONE"
    dedup_keys = [p["dedup_key"] for p in notifier.posts]
    assert len(dedup_keys) == len(set(dedup_keys))

    esc_start = next(p for p in notifier.posts if p["dedup_key"] == f"escalation-review-start-{task.id}-r1")
    esc_done = next(p for p in notifier.posts if p["dedup_key"] == f"escalation-review-done-{task.id}-r1")
    assert "升档补充复核" in esc_start["text"]
    assert "claude-opus-5-5-high" in esc_start["text"]
    assert "升档补充复核" in esc_done["text"]
    assert "blocker 0 / major 1 / minor 0" in esc_done["text"]


def test_export_static_and_web_include_tier_source_and_readonly_escapes(tmp_path: Path):
    _, cfg = _write_temp_config(tmp_path)
    store = TaskStore(cfg.db_path)
    task = store.create_task(
        chat_id="c",
        root_message_id="m-vis-exp",
        thread_id=None,
        project_id="rayctl",
        request_text="fix",
        preset=None,
    )
    store.update_task(
        task.id,
        tier="L",
        tier_reason="用户手动升档 M -> L",
        tier_history=json.dumps(
            [
                {"from": None, "to": "M", "reason": "FIRST_REASON_SECRET", "source": "model"},
                {"from": "M", "to": "L", "reason": "SECOND_REASON_SECRET", "source": "manual_command"},
            ],
            ensure_ascii=False,
        ),
    )

    out_dir = tmp_path / "dist"
    export_static_snapshot(cfg=cfg, out_dir=out_dir)
    raw_js = (out_dir / "data.js").read_text(encoding="utf-8")
    assert "FIRST_REASON_SECRET" not in raw_js
    assert "SECOND_REASON_SECRET" not in raw_js
    snap = parse_snapshot_js(raw_js)
    assert snap is not None
    assert snap["tasks"][0]["tier"] == "L"
    assert snap["tasks"][0]["tier_source"] == "manual_command"

    # Web console API dicts also carry tier_source
    reloaded = store.get_task(task.id)
    assert reloaded is not None
    assert _task_dict(reloaded, cfg)["tier_source"] == "manual_command"
    orch = Orchestrator(cfg, store, FakeNotifier(cfg.feishu), runner=_RecordingRunner([]), registry=ProcessRegistry())
    board = _board_payload(orch, cfg)
    assert board["tasks"][0]["tier_source"] == "manual_command"

    # Static assertions on readonly.js & app.js (always run even without node)
    ro_src = READONLY_JS.read_text(encoding="utf-8")
    for token in ("TIER_SOURCE_LABELS", "tierSourceLabel", "未开分诊·默认", "分诊失败·兜底", "esc(formatTierTooltip(task))"):
        assert token in ro_src
    app_src = (ROOT / "devflow" / "static" / "app.js").read_text(encoding="utf-8")
    for token in ("tierTitle(t)", "drawerTierTitle", "未开分诊·默认", "分诊失败·兜底"):
        assert token in app_src

    # readonly.js renders tier source label in card & detail and escapes untrusted values
    node_script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(process.argv[1], "utf8");
const sandbox = { console, URLSearchParams };
vm.runInNewContext(source, sandbox, { filename: "readonly.js" });
const ro = sandbox.__DEVFLOW_READONLY__;

assert.equal(ro.tierSourceLabel("manual_tag"), "手动指定");
assert.equal(ro.tierSourceLabel("default"), "未开分诊·默认");
assert.equal(ro.tierSourceLabel("fallback"), "分诊失败·兜底");

const cardOk = ro.renderTaskCard({
  id: "DF-1", project_id: "p1", status: "AWAITING_GO",
  tier: "M", tier_source: "default", tier_reason: "未开启 pipeline.triage，按 M 执行",
  request_text: "req", updated_at: "2026-12-15T08:05:00Z",
}, { p1: "P1" });
assert.ok(cardOk.includes("未开分诊·默认"));

const detailOk = ro.renderTaskDetail({
  id: "DF-1", project_id: "p1", status: "AWAITING_GO",
  tier: "M", tier_source: "fallback", tier_reason: "模型分诊异常：timeout",
  request_text: "req", created_at: "2026-12-15T08:00:00Z", updated_at: "2026-12-15T08:05:00Z",
  events: [],
}, { p1: "P1" });
assert.ok(detailOk.includes("分诊失败·兜底"));

const cardXss = ro.renderTaskCard({
  id: "DF-2", project_id: "p1", status: "PLANNING",
  tier: "L", tier_source: "<script>bad()</script>", tier_reason: "\"><img src=x>",
  request_text: "req", updated_at: "2026-12-15T08:05:00Z",
}, { p1: "P1" });
assert.ok(!cardXss.includes("<script>"));
assert.ok(!cardXss.includes("<img "));
assert.ok(cardXss.includes("&lt;script&gt;bad()&lt;/script&gt;"));
"""
    try:
        subprocess.run(["node", "-e", node_script, str(READONLY_JS)], check=True, capture_output=True, text=True)
    except FileNotFoundError:
        pass


# ---------------------------------------------------------------------------
# Feishu notify_mode ("concise" default vs "verbose") tests
# ---------------------------------------------------------------------------


def test_feishu_notify_mode_config_defaults_validation_and_hot_reload(tmp_path: Path):
    import pytest
    import yaml

    from devflow.config import BotConfig, FeishuConfig, load_config
    from devflow.feishu import Notifier
    from devflow.project_admin import reload_config_into

    # Positional 4-arg construction remains 100% backward compatible and defaults to "concise"
    bots = {"supervisor": BotConfig("supervisor", "sup", tmp_path / "sup.env")}
    f_pos = FeishuConfig("oc_1", "ou_1", True, bots)
    assert f_pos.notify_mode == "concise"
    assert FeishuConfig("oc_1", "ou_1", True, bots, " VERBOSE ").notify_mode == "verbose"

    for bad in ("quiet", "", "all", 123, True):
        with pytest.raises(ValueError, match="notify_mode"):
            FeishuConfig("oc_1", "ou_1", True, bots, bad)  # type: ignore[arg-type]

    # Legacy config.yaml without notify_mode defaults to concise; invalid raises ValueError
    cfg_path, cfg_init = _write_temp_config(tmp_path)
    assert cfg_init.feishu.notify_mode == "concise"

    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    raw["feishu"]["notify_mode"] = "verbose"
    cfg_path.write_text(yaml.safe_dump(raw), encoding="utf-8")

    store = TaskStore(cfg_init.db_path)
    notifier = Notifier(cfg_init.feishu, enabled=False)
    assert notifier.is_verbose is False
    orch = Orchestrator(cfg_init, store, notifier, runner=_RecordingRunner([]), registry=ProcessRegistry())
    reloaded = reload_config_into(orch, cfg_path)
    assert reloaded.feishu.notify_mode == "verbose"
    assert orch.cfg.feishu.notify_mode == "verbose"
    assert orch.notifier.is_verbose is True

    raw["feishu"]["notify_mode"] = "invalid_mode"
    cfg_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="notify_mode"):
        load_config(cfg_path)


def test_notifier_post_and_idle_reload_verbose_only_gate(tmp_path: Path):
    from devflow.config import BotConfig, FeishuConfig
    from devflow.deploy import schedule_idle_reload
    from devflow.feishu import Notifier

    bots = {"supervisor": BotConfig("supervisor", "sup", tmp_path / "sup.env"), "release": BotConfig("release", "rel", tmp_path / "rel.env")}

    sent_concise: list[str] = []
    n_concise = Notifier(FeishuConfig("oc_1", "ou_1", True, bots, "concise"), enabled=True)
    n_concise._bots["release"].reply_thread = lambda mid, text, dk: sent_concise.append(dk) or "m1"  # type: ignore[method-assign]
    n_concise.post(role="release", parent_message_id="om_1", text="noise", dedup_key="reload-ok-1", verbose_only=True)
    n_concise.post(role="release", parent_message_id="om_1", text="alert", dedup_key="reload-fail-1", verbose_only=False)
    assert sent_concise == ["reload-fail-1"]

    sent_verbose: list[str] = []
    n_verbose = Notifier(FeishuConfig("oc_1", "ou_1", True, bots, "verbose"), enabled=True)
    n_verbose._bots["release"].reply_thread = lambda mid, text, dk: sent_verbose.append(dk) or "m1"  # type: ignore[method-assign]
    n_verbose.post(role="release", parent_message_id="om_1", text="ok", dedup_key="reload-ok-1", verbose_only=True)
    assert sent_verbose == ["reload-ok-1"]

    # Verify deploy.schedule_idle_reload marks ONLY reload-ok as verbose_only=True
    _, cfg = _write_temp_config(tmp_path)
    proj = next(iter(cfg.projects.values()))
    deploy_cfg = {
        "type": "command",
        "reload_when_idle_cmd": ["echo", "reload"],
        "health_checks": [{"cmd": ["true"]}],
    }
    captured_popen: list[list[str]] = []
    with patch("devflow.deploy.subprocess.Popen", side_effect=lambda argv, **kw: captured_popen.append(list(argv))):
        scheduled = schedule_idle_reload(
            cfg,
            proj,
            task_id="DF-TEST-1",
            root_message_id="om_root",
            merged_sha="abcdef123456",
            deploy_cfg=deploy_cfg,
        )
    assert scheduled is True
    helper_code = captured_popen[0][2]
    assert "dedup_key=f'reload-ok-{sha[:8]}', verbose_only=True" in helper_code
    assert "dedup_key=f'reload-fail-{sha[:8]}', mention_owner=True)" in helper_code
    assert "dedup_key=f'reload-skip-{sha[:8]}')" in helper_code
    assert "dedup_key=f'verify-fail-{sha[:8]}', mention_owner=True)" in helper_code


def test_concise_mode_full_lifecycle_suppresses_noise_and_preserves_observability(tmp_path: Path):
    from devflow.config import RoleConfig
    from devflow.runners import PoolCooldownTracker, RunResult, format_pool_cooldown_reason

    cfg = _cfg_with_tiering(tmp_path, triage=True, plan_review=False)
    assert cfg.feishu.notify_mode == "concise"
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    tracker = PoolCooldownTracker(store=store)

    revised_plan = {
        **_ok_plan(),
        "title": "Revised concise plan",
        "review_responses": ["[采纳] #1 已补充测试"],
    }
    outcomes = [
        {"tier": "L", "reason": "架构调整", "risk_flags": ["arch"]},
        _ok_plan(),
        {
            "status": "revise",
            "summary": "补测试",
            "issues": [{"severity": "major", "point": "补单测", "evidence": "a.go", "suggestion": "加单测"}],
        },
        revised_plan,
        # dev r1 -> test fails -> auto rework
        _ok_dev("r1 initial"),
        # dev r2 -> test passes -> audit rejects -> auto rework
        _ok_dev("r2 fixed test"),
        {"status": "changes_requested", "summary": "missing edge case", "blocking_issues": ["handle empty"], "non_blocking_notes": [], "question": ""},
        # dev r3 -> test passes -> audit approves -> release hits merge conflict -> auto bounce
        _ok_dev("r3 fixed audit"),
        _ok_audit(),
        # dev r4 (conflict fix) -> test passes -> audit approves -> release auto-syncs default -> merges
        _ok_dev("r4 resolved conflict"),
        _ok_audit(),
        _ok_release(),
    ]

    class NoisyLifecycleRunner:
        def __init__(self) -> None:
            self._idx = 0

        def run_structured(self, *, task_id, stage, role_cfg, prompt, schema, cwd, on_failover=None, on_heartbeat=None, **kwargs):
            data = outcomes[self._idx]
            self._idx += 1
            if stage == "plan" and on_heartbeat is not None:
                on_heartbeat(240, "reading repo")
            if stage == "dev-r1" and on_failover is not None:
                prev_cfg = RoleConfig("dev", "codex", "gpt-6.2-astra", "high", 60)
                next_cfg = RoleConfig("dev", "agy", "gemini-4-carbon-high", "high", 60)
                cd_entry, _ = tracker.record_rate_limit("codex", "gpt-6.2-astra", "Resets in 15 minutes", cfg.pipeline)
                on_failover(prev_cfg, next_cfg, format_pool_cooldown_reason(cd_entry))
                on_failover(prev_cfg, next_cfg, "capacity")
            return RunResult(data=data, raw_output="{}", duration_sec=0.2, cli=role_cfg.cli, model=role_cfg.model, effort=role_cfg.effort)

    orch = Orchestrator(cfg, store, notifier, runner=NoisyLifecycleRunner(), registry=ProcessRegistry())
    wt = tmp_path / "wt-concise"
    wt.mkdir()
    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/concise", "base1")),
        patch(
            "devflow.pipeline.commit_worktree_changes",
            side_effect=[
                ("head1", "diff1", "hash1"),
                ("head2", "diff2", "hash2"),
                ("head3", "diff3", "hash3"),
                ("head4", "diff4", "hash4"),
            ],
        ),
        patch(
            "devflow.pipeline.run_project_tests",
            side_effect=[
                TestReport(False, "FAIL TestA", "assertion failed"),
                TestReport(True, "PASS", "ok"),
                TestReport(True, "PASS", "ok"),
                TestReport(True, "PASS", "ok"),
                TestReport(True, "PASS", "ok"),
            ],
        ),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(88, "https://github.com/x/y/pull/88")),
        patch(
            "devflow.pipeline.rebase_worktree_onto_default",
            side_effect=[RuntimeError("UU a.go 合并冲突"), (True, "head5", "base2")],
        ),
        patch("devflow.pipeline.push_worktree_branch"),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged88"),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="deployed ok"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        orch.handle_incoming(_msg("concise-1", "rayctl refactor core"))
        orch.handle_incoming(_msg("concise-go", "go", root_id="concise-1", mentioned=False))

    task = store.find_by_thread_or_root(thread_id=None, root_id="concise-1", parent_id=None)
    assert task is not None and task.status == "DONE"

    # In concise mode, ONLY the 7 expected lifecycle notifications are sent:
    # ack -> plan -> go -> dev-start -> audit-start -> release-stage-start -> release-done
    # (internal rework loops, triage, plan-review, failovers, heartbeats, test-failed, merge-conflict are silenced)
    from devflow.feishu import build_feishu_card

    keys = [p["dedup_key"] for p in notifier.posts]
    assert len(keys) == 7, f"unexpected Feishu notifications in concise mode: {keys}"
    expected_prefixes = [
        f"ack-{task.id}",
        "plan-",
        "go-",
        "dev-start-",
        "audit-start-",
        "release-stage-start-",
        "release-done-",
    ]
    for key, prefix in zip(keys, expected_prefixes):
        assert key.startswith(prefix), f"expected {key!r} to start with {prefix!r}; all keys={keys}"
    assert len(keys) == len(set(keys))

    roles = [p["role"] for p in notifier.posts]
    assert roles == ["supervisor", "supervisor", "supervisor", "dev", "audit", "release", "release"]
    assert set(roles) == {"supervisor", "dev", "audit", "release"}

    # Verify release-stage-start renders blue (in-progress), not green (completed)
    rel_start_post = notifier.posts[5]
    assert build_feishu_card(rel_start_post["text"])["header"]["template"] == "blue"
    assert build_feishu_card(notifier.posts[6]["text"])["header"]["template"] == "green"

    # Full observability preserved in SQLite events and PoolCooldownTracker
    event_kinds = {e["kind"] for e in store.list_events(task.id, limit=200)}
    for expected_kind in ("triaged", "plan_review", "model_failover", "test_failed", "dev_done", "changes_requested", "merge_conflict", "merged_default", "done"):
        assert expected_kind in event_kinds
    assert any(c["pool_key"] == "codex" for c in tracker.list_active())


def test_concise_mode_user_command_acks_queue_and_stage_transitions(tmp_path: Path):
    """Verify concise mode emits immediate acks for revise/dev-queued/reopen/resume/manual-release/plan-queue/reldesign."""
    from dataclasses import replace as dc_replace
    from devflow.runners import RunResult

    # 1. revise-*, resume-*, and reopen-* (verify reopen-* fires BEFORE _cleanup_residual_worktree)
    cfg = _cfg_with_tiering(tmp_path / "cmd", triage=False, plan_review=False)
    assert cfg.feishu.notify_mode == "concise"
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)

    class ResumeReopenRunner:
        def __init__(self) -> None:
            self.dev_calls = 0

        def run_structured(self, *, stage, role_cfg, **kwargs):
            if stage == "plan":
                return RunResult(_ok_plan(), "{}", 0.1, role_cfg.cli, role_cfg.model, role_cfg.effort)
            if stage.startswith("dev-"):
                self.dev_calls += 1
                if self.dev_calls == 1:
                    return RunResult(
                        {"status": "needs_user", "summary": "need choice", "changed_files": [], "tests_run": "", "notes_for_reviewer": "", "question": "选 A 还是 B？"},
                        "{}",
                        0.1,
                        role_cfg.cli,
                        role_cfg.model,
                        role_cfg.effort,
                    )
                return RunResult(_ok_dev(), "{}", 0.1, role_cfg.cli, role_cfg.model, role_cfg.effort)
            if stage.startswith("audit-"):
                return RunResult(_ok_audit(), "{}", 0.1, role_cfg.cli, role_cfg.model, role_cfg.effort)
            return RunResult(_ok_release(), "{}", 0.1, role_cfg.cli, role_cfg.model, role_cfg.effort)

    orch = Orchestrator(cfg, store, notifier, runner=ResumeReopenRunner(), registry=ProcessRegistry())
    wt = tmp_path / "cmd" / "wt-1"
    wt.mkdir(parents=True)
    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "cmd/repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/cmd1", "base1")),
        patch("devflow.pipeline.commit_worktree_changes", return_value=("head1", "diff1", "hash1")),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(101, "https://github.com/x/y/pull/101")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged101"),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="ok"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        orch.handle_incoming(_msg("cmd-1", "rayctl add feature"))
        orch.handle_incoming(_msg("cmd-rev", "请补充边界测试", root_id="cmd-1", mentioned=False))
        orch.handle_incoming(_msg("cmd-go", "go", root_id="cmd-1", mentioned=False))

        task = store.find_by_thread_or_root(thread_id=None, root_id="cmd-1", parent_id=None)
        assert task is not None and task.status == "NEEDS_USER"
        keys_before_resume = [p["dedup_key"] for p in notifier.posts]
        assert any(k == f"ack-{task.id}" for k in keys_before_resume)
        assert any(k == "revise-cmd-rev" for k in keys_before_resume)
        assert any(k == "go-cmd-go" for k in keys_before_resume)
        assert any(k.startswith("dev-start-") for k in keys_before_resume)
        assert any(k.startswith("pause-DEVELOPING-") for k in keys_before_resume)

        # Resume from NEEDS_USER -> emits resume-* and announces new delivery cycle stages
        post_count_before_resume = len(notifier.posts)
        orch.handle_incoming(_msg("cmd-resume", "选 A", root_id="cmd-1", mentioned=False))
        task = store.get_task(task.id)
        assert task is not None and task.status == "DONE"
        resumed_keys = [p["dedup_key"] for p in notifier.posts[post_count_before_resume:]]
        assert resumed_keys[0] == "resume-cmd-resume"
        assert any(k.startswith("dev-start-") for k in resumed_keys)
        assert any(k.startswith("audit-start-") for k in resumed_keys)
        assert any(k.startswith("release-stage-start-") for k in resumed_keys)
        assert any(k.startswith("release-done-") for k in resumed_keys)

        # Reopen from terminal DONE via Feishu thread reply -> reopen-* MUST fire BEFORE _cleanup_residual_worktree
        order_log: list[str] = []
        orig_post = notifier.post

        def _tracking_post(*args, **kwargs):
            res = orig_post(*args, **kwargs)
            dk = kwargs.get("dedup_key", "")
            if dk.startswith("reopen-"):
                order_log.append(f"post:{dk}")
            return res

        def _tracking_cleanup(t, prev_wt):
            order_log.append("cleanup")

        with (
            patch.object(notifier, "post", side_effect=_tracking_post),
            patch.object(orch, "_cleanup_residual_worktree", side_effect=_tracking_cleanup),
        ):
            orch.handle_incoming(_msg("cmd-reopen", "再加一个参数校验", root_id="cmd-1", mentioned=False))
        assert order_log == ["post:reopen-cmd-reopen", "cleanup"]

        # Reopen via Web prepare_control_action("reopen") -> reopen-* ALSO fires BEFORE _cleanup_residual_worktree
        store.update_task(task.id, status="DONE")
        order_log.clear()
        with (
            patch.object(notifier, "post", side_effect=_tracking_post),
            patch.object(orch, "_cleanup_residual_worktree", side_effect=_tracking_cleanup),
        ):
            res = orch.prepare_control_action(task.id, "reopen", text="Web 端补充要求", trigger_id="web-1")
            assert res.ok and res.background is not None
            res.background()
        assert order_log == ["post:reopen-web-1", "cleanup"]

    # 2. dev-queued-* is sent in concise mode, while background dev-queue-start-* stays silent
    cfg_q = _cfg_with_tiering(tmp_path / "devq", triage=False, plan_review=False)
    proj_q = cfg_q.projects["rayctl"]
    cfg_q.projects["rayctl"] = dc_replace(proj_q, max_dev_concurrency=1)
    store_q = TaskStore(cfg_q.db_path)
    notifier_q = FakeNotifier(cfg_q.feishu)
    orch_q = Orchestrator(cfg_q, store_q, notifier_q, runner=_RecordingRunner([_ok_plan(), _ok_plan()]), registry=ProcessRegistry())

    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "devq/repos/rayctl"):
        orch_q.handle_incoming(_msg("dq-1", "rayctl task one"))
        orch_q.handle_incoming(_msg("dq-2", "rayctl task two"))

    t1 = store_q.find_by_thread_or_root(thread_id=None, root_id="dq-1", parent_id=None)
    t2 = store_q.find_by_thread_or_root(thread_id=None, root_id="dq-2", parent_id=None)
    assert t1 is not None and t2 is not None
    # Hold the single dev slot with t1
    store_q.update_task(t1.id, status="DEVELOPING")
    # Approving t2 queues it -> emits dev-queued-* in concise mode
    orch_q.handle_incoming(_msg("dq-2-go", "go", root_id="dq-2", mentioned=False))
    t2 = store_q.get_task(t2.id)
    assert t2 is not None and t2.status == "QUEUED"
    assert any(p["dedup_key"].startswith("dev-queued-dq-2-go-") for p in notifier_q.posts)

    # Background dequeue (_run_dequeued_dev_task) keeps dev-queue-start-* silent in concise mode
    store_q.update_task(t1.id, status="DONE")
    with patch.object(orch_q, "run_delivery_stages", return_value=t2):
        orch_q.drain_dev_queue("rayctl")
        orch_q.wait_for_dev_queue(timeout=5.0)
    assert not any(p["dedup_key"].startswith("dev-queue-start-") for p in notifier_q.posts)

    # 3. from_queue=True in run_plan_stage emits plan-start-<task_id> in concise mode
    q_task = store_q.create_task(
        chat_id="c",
        root_message_id="issue-root-1",
        thread_id=None,
        project_id="rayctl",
        request_text="queued issue task",
        preset=None,
    )
    store_q.update_task(q_task.id, status="QUEUED")
    orch_q_plan = Orchestrator(cfg_q, store_q, notifier_q, runner=_RecordingRunner([_ok_plan()]), registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "devq/repos/rayctl"):
        orch_q_plan.run_plan_stage(q_task.id, from_queue=True)
    assert any(p["dedup_key"] == f"plan-start-{q_task.id}" for p in notifier_q.posts)

    # 4. Manual release (AWAITING_RELEASE / RELEASE_FAILED) emits release-start-* in concise mode
    rel_task = store_q.create_task(
        chat_id="c",
        root_message_id="rel-root-1",
        thread_id=None,
        project_id="rayctl",
        request_text="manual release task",
        preset=None,
    )
    store_q.update_task(
        rel_task.id,
        status="AWAITING_RELEASE",
        merged_sha="abcdef1234567890",
        head_sha="abcdef1234567890",
        pr_number=55,
        pr_url="https://github.com/x/y/pull/55",
        plan_json=json.dumps({**_ok_plan(), "release_plan": {"recipe": "legacy", "trigger": "manual", "params": {}}}, ensure_ascii=False),
    )
    rel_before = len(notifier_q.posts)
    with patch("devflow.pipeline.run_post_merge_deploy", return_value="deployed ok"):
        orch_q.handle_incoming(_msg("rel-go-1", "release", root_id="rel-root-1", mentioned=False))
    rel_keys = [p["dedup_key"] for p in notifier_q.posts[rel_before:]]
    assert rel_keys[0] == "release-start-rel-go-1"
    assert not any(k.startswith("release-stage-start-") for k in rel_keys)
    assert any(k.startswith("release-done-") for k in rel_keys)

    # 5. Release-design command & follow-up emit reldesign-ack-* / reldesign-redraft-ack-* before drafting
    rd_before = len(notifier_q.posts)
    fake_draft_result = {
        "base_hash": "hash1",
        "draft": {"default": "merge_only", "recipes": {"merge_only": {"type": "none"}}},
        "findings": [],
        "questions": [],
        "diff": {"added": [], "modified": [], "removed": []},
        "summary": "draft ok",
    }
    with patch.object(orch_q, "draft_project_release", return_value=fake_draft_result):
        orch_q.handle_incoming(_msg("rd-1", "发布方案：rayctl 新增一个发布方案"))
        # Trivial ack inside draft thread must NOT trigger redraft-ack
        orch_q.handle_incoming(_msg("rd-trivial", "好的", root_id="rd-1", mentioned=False))
        # Substantive follow-up MUST trigger reldesign-redraft-ack-* before reldesign-redraft-*
        orch_q.handle_incoming(_msg("rd-2", "改成手动触发", root_id="rd-1", mentioned=False))
    rd_keys = [p["dedup_key"] for p in notifier_q.posts[rd_before:]]
    assert rd_keys == [
        "reldesign-ack-rd-1",
        "reldesign-draft-rd-1",
        "reldesign-redraft-ack-rd-2",
        "reldesign-redraft-rd-2",
    ]


def test_verbose_mode_multi_round_rework_dedup_keys_are_unique(tmp_path: Path):
    """In verbose mode, repeated DEVELOPING / AUDITING / RELEASING entries all notify with unique dedup_keys."""
    cfg = _cfg_with_tiering(tmp_path, triage=False, plan_review=False, notify_mode="verbose")
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)
    runner = _RecordingRunner([
        _ok_plan(),
        # r1: audit rejects -> rework
        _ok_dev("r1"),
        {"status": "changes_requested", "summary": "fix bug", "blocking_issues": ["bug"], "non_blocking_notes": [], "question": ""},
        # r2: audit approves -> release hits merge conflict -> bounce back
        _ok_dev("r2"),
        _ok_audit(),
        # r3: audit approves -> release passes
        _ok_dev("r3"),
        _ok_audit(),
        _ok_release(),
    ])
    orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())
    wt = tmp_path / "wt-verbose"
    wt.mkdir()
    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/verb", "base1")),
        patch(
            "devflow.pipeline.commit_worktree_changes",
            side_effect=[
                ("head1", "diff1", "hash1"),
                ("head2", "diff2", "hash2"),
                ("head3", "diff3", "hash3"),
            ],
        ),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "PASS", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(77, "https://github.com/x/y/pull/77")),
        patch(
            "devflow.pipeline.rebase_worktree_onto_default",
            side_effect=[RuntimeError("CONFLICT a.go"), (True, "head4", "base2")],
        ),
        patch("devflow.pipeline.push_worktree_branch"),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
        patch("devflow.pipeline.merge_pr_locked", return_value="merged77"),
        patch("devflow.pipeline.run_post_merge_deploy", return_value="ok"),
        patch("devflow.pipeline.remove_worktree"),
    ):
        orch.handle_incoming(_msg("verb-1", "rayctl fix multi"))
        orch.handle_incoming(_msg("verb-go", "go", root_id="verb-1", mentioned=False))

    keys = [p["dedup_key"] for p in notifier.posts]
    assert len(keys) == len(set(keys)), f"duplicate dedup_keys found: {keys}"
    assert sum(1 for k in keys if k.startswith("dev-start-")) == 3
    assert sum(1 for k in keys if k.startswith("audit-start-")) == 3
    assert sum(1 for k in keys if k.startswith("release-stage-start-")) == 2


def test_concise_mode_preserves_blockers_readonly_warnings_and_direct_user_replies(tmp_path: Path):
    from devflow.readonly_guard import ReadOnlyViolation
    from devflow.runners import RunResult
    from devflow.web import start_web_server
    from tests.test_web_console import _http_json

    cfg = _cfg_with_tiering(tmp_path, triage=False, plan_review=False)
    assert cfg.feishu.notify_mode == "concise"
    store = TaskStore(cfg.db_path)
    notifier = FakeNotifier(cfg.feishu)

    class ViolationRunner:
        def __init__(self) -> None:
            self.step = 0

        def run_structured(self, *, stage, role_cfg, **kwargs):
            self.step += 1
            if stage == "plan":
                return RunResult(_ok_plan(), "{}", 0.1, role_cfg.cli, role_cfg.model, role_cfg.effort)
            if stage.startswith("dev-"):
                return RunResult(_ok_dev(), "{}", 0.1, role_cfg.cli, role_cfg.model, role_cfg.effort)
            if stage.startswith("audit-"):
                return RunResult(
                    _ok_audit(),
                    "{}",
                    0.1,
                    role_cfg.cli,
                    role_cfg.model,
                    role_cfg.effort,
                    readonly_violation=ReadOnlyViolation(
                        role="audit",
                        cli=role_cfg.cli,
                        model=role_cfg.model,
                        stage=stage,
                        directories=[str(tmp_path)],
                        paths=["dirty.txt"],
                        fully_reverted=True,
                        repos=[],
                    ),
                )
            return RunResult(
                {"status": "needs_user", "release_note": "", "risk_check": "need confirmation", "question": "请确认是否继续发布"},
                "{}",
                0.1,
                role_cfg.cli,
                role_cfg.model,
                role_cfg.effort,
            )

    orch = Orchestrator(cfg, store, notifier, runner=ViolationRunner(), registry=ProcessRegistry())
    wt = tmp_path / "wt-ro"
    wt.mkdir()
    with (
        patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"),
        patch("devflow.pipeline.create_worktree", return_value=(wt, "devflow/ro", "base1")),
        patch("devflow.pipeline.commit_worktree_changes", return_value=("head1", "diff1", "hash1")),
        patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
        patch("devflow.pipeline.push_and_upsert_pr", return_value=(99, "https://github.com/x/y/pull/99")),
        patch("devflow.pipeline.verify_release_checkout"),
        patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
    ):
        orch.handle_incoming(_msg("ro-1", "rayctl check alerts"))
        # Direct user queries / commands MUST still receive replies in concise mode
        orch.handle_incoming(_msg("ro-help", "help"))
        orch.handle_incoming(_msg("ro-status", "status", root_id="ro-1", mentioned=False))
        orch.handle_incoming(_msg("ro-go", "go", root_id="ro-1", mentioned=False))

    keys = [p["dedup_key"] for p in notifier.posts]
    assert any(k.startswith("plan-") for k in keys)
    assert any(k.startswith("help-") for k in keys)
    assert any(k.startswith("status-") for k in keys)
    # Audit passed WITH readonly violation -> MUST NOT be silenced
    assert any(k.startswith("audit-pass-") for k in keys)
    # NEEDS_USER pause -> MUST NOT be silenced
    assert any(k.startswith("pause-RELEASING-") for k in keys)

    # Cancel task -> MUST notify
    task = store.find_by_thread_or_root(thread_id=None, root_id="ro-1", parent_id=None)
    assert task is not None
    orch.cancel_task(task.id, reason="测试终止")
    assert any(p["dedup_key"] == f"cancelled-{task.id}" for p in notifier.posts)

    # Web /api/overview exposes feishu_notify_mode
    server = start_web_server(orch, host="127.0.0.1", port=0)
    try:
        status, overview, _headers = _http_json(f"{server.url}/api/overview")
        assert status == 200
        assert overview["feishu_notify_mode"] == "concise"
    finally:
        server.stop()


def test_release_done_acceptance_checks_concise_vs_verbose(tmp_path: Path):
    checks = [
        "启动临时端口 18999 并验证 /api/tasks 返回 200",
        "运行 pytest -v 全部 500 项通过 (rc=0)",
    ]
    for mode in ("concise", "verbose"):
        cfg = _cfg_with_tiering(tmp_path / mode, triage=False, plan_review=False, notify_mode=mode)
        store = TaskStore(cfg.db_path)
        notifier = FakeNotifier(cfg.feishu)
        runner = _RecordingRunner([
            _ok_plan(),
            _ok_dev(),
            _ok_audit(),
            {**_ok_release(), "acceptance_checks": checks, "release_note": "页面已支持大白话置顶展示"},
        ])
        orch = Orchestrator(cfg, store, notifier, runner=runner, registry=ProcessRegistry())
        wt = tmp_path / f"wt-{mode}"
        wt.mkdir()
        with (
            patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / mode / "repos/rayctl"),
            patch("devflow.pipeline.create_worktree", return_value=(wt, f"devflow/t-{mode}", "base1")),
            patch("devflow.pipeline.commit_worktree_changes", return_value=("head1", "diff1", "hash1")),
            patch("devflow.pipeline.run_project_tests", return_value=TestReport(True, "ok", "ok")),
            patch("devflow.pipeline.push_and_upsert_pr", return_value=(55, "https://github.com/x/y/pull/55")),
            patch("devflow.pipeline.rebase_worktree_onto_default", return_value=(False, "head1", "base1")),
            patch("devflow.pipeline.verify_release_checkout"),
            patch("devflow.pipeline.verify_and_clean_worktree", return_value=""),
            patch("devflow.pipeline.merge_pr_locked", return_value="merged55"),
            patch("devflow.pipeline.run_post_merge_deploy", return_value="deployed"),
            patch("devflow.pipeline.remove_worktree"),
        ):
            orch.handle_incoming(_msg(f"rel-{mode}-1", "rayctl improve page"))
            orch.handle_incoming(_msg(f"rel-{mode}-2", "go", root_id=f"rel-{mode}-1", mentioned=False))

        done_posts = [p["text"] for p in notifier.posts if p["dedup_key"] == "release-done-merged55"]
        assert len(done_posts) == 1
        done_text = done_posts[0]
        if mode == "concise":
            assert "实测验收：已通过 2 项独立实测验收" in done_text
            assert "pytest -v" not in done_text
            assert "18999" not in done_text
        else:
            assert "实测验收：启动临时端口 18999" in done_text
            assert "pytest -v" in done_text
