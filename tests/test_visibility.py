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
    cfg = _cfg_with_tiering(tmp_path, triage=True, plan_review=False)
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

    # 4. Keyword rule overrides model -> 关键词规则
    n_rule = FakeNotifier(cfg.feishu)
    r_rule = _RecordingRunner([
        {"tier": "S", "reason": "小改", "risk_flags": []},
        _ok_plan(),
        {"status": "approve", "summary": "ok", "issues": []},
    ])
    orch_rule = Orchestrator(cfg, store, n_rule, runner=r_rule, registry=ProcessRegistry())
    with patch("devflow.pipeline.ensure_clean_mirror", return_value=tmp_path / "repos/rayctl"):
        orch_rule.handle_incoming(_msg("vis-rule", "rayctl 修改 token 鉴权"))
    t_rule = store.find_by_thread_or_root(thread_id=None, root_id="vis-rule", parent_id=None)
    assert t_rule is not None and t_rule.tier_source == "rule"
    rule_post = next(p for p in n_rule.posts if p["dedup_key"] == f"triage-{t_rule.id}")
    assert "🔍 需求分诊：L（关键词规则）· " in rule_post["text"]


def test_triage_disabled_shows_default_label_and_fixed_reason(tmp_path: Path):
    cfg = _cfg_with_tiering(tmp_path, triage=False, plan_review=False)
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
    cfg = _cfg_with_tiering(tmp_path, triage=True, plan_review=False)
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
    cfg_no_role = _cfg_with_tiering(tmp_path / "norole", triage=True, plan_review=False, include_triage_role=False)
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
    cfg = _cfg_with_tiering(tmp_path, triage=True, plan_review=False)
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
    cfg_m = _cfg_with_tiering(tmp_path / "m", triage=True, plan_review=True)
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
    cfg_fast = _cfg_with_tiering(tmp_path / "fast", triage=False, plan_review=True)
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
    cfg_miss = _cfg_with_tiering(tmp_path / "miss", triage=False, plan_review=True, include_plan_reviewer=False)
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
    cfg_err = _cfg_with_tiering(tmp_path / "err", triage=True, plan_review=False)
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
