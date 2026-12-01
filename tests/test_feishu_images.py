from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from devflow.feishu import download_message_images, extract_image_keys
from devflow.pipeline import Orchestrator
from devflow.prompts import build_dev_prompt, build_plan_prompt
from devflow.runners import CLIRunner, ProcessRegistry
from devflow.store import TaskStore
from tests.test_pipeline import FakeNotifier, _make_cfg


def test_extract_image_keys_from_post_and_image():
    post_payload = json.dumps({
        "title": "",
        "content": [
            [{"tag": "img", "image_key": "img_1"}, {"tag": "text", "text": "bug"}],
            [{"tag": "img", "image_key": "img_1"}, {"tag": "img", "image_key": "img_2"}],
        ],
    })
    assert extract_image_keys(post_payload, "post") == ["img_1", "img_2"]

    locale_post = json.dumps({"zh_cn": {"content": [[{"tag": "img", "image_key": "img_zh"}]]}})
    assert extract_image_keys(locale_post, "post") == ["img_zh"]

    img_payload = json.dumps({"image_key": "img_single"})
    assert extract_image_keys(img_payload, "image") == ["img_single"]


def test_download_message_images_saves_with_content_type_extension(tmp_path: Path):
    class _FakeResp:
        headers = {"Content-Type": "image/jpeg; charset=binary"}

        def read(self, _n=-1):
            return b"\xff\xd8\xffFAKEJPEG"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _FakeOpener:
        def open(self, _req, timeout=20):
            return _FakeResp()

    sender = SimpleNamespace(get_token=lambda: "tok-1")
    with patch("devflow.feishu.build_opener", return_value=_FakeOpener()):
        paths = download_message_images(sender, "om_test_1", ["img_a"], tmp_path / "attachments")
    assert len(paths) == 1
    assert paths[0].suffix == ".jpg"
    assert paths[0].read_bytes() == b"\xff\xd8\xffFAKEJPEG"


def test_extract_attachment_paths_enforces_attachments_dir_boundary(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    store = TaskStore(cfg.db_path)
    orch = Orchestrator(cfg, store, FakeNotifier(cfg.feishu))

    valid_img = cfg.attachments_dir / "om_1-1.png"
    valid_img.parent.mkdir(parents=True, exist_ok=True)
    valid_img.write_bytes(b"png")
    outside_img = tmp_path / "secret.png"
    outside_img.write_bytes(b"secret")

    task = store.create_task(
        chat_id="c1",
        root_message_id="m_img",
        thread_id=None,
        project_id="rayctl",
        request_text=f"[图片: {valid_img}] [图片: {outside_img}] 优化按钮",
        preset=None,
    )
    found = orch._extract_attachment_paths(task)
    assert found == [valid_img.resolve()]

    plan_prompt = build_plan_prompt(cfg, task.request_text, "rayctl", [], attachments=[str(p) for p in found])
    assert "用户附带的本地截图" in plan_prompt and str(valid_img.resolve()) in plan_prompt
    dev_prompt = build_dev_prompt(cfg.projects["rayctl"], {"title": "fix"}, [], attachments=[str(p) for p in found])
    assert "用户附带截图" in dev_prompt and str(valid_img.resolve()) in dev_prompt


def test_codex_runner_attaches_image_flags(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    runner = CLIRunner(cfg, ProcessRegistry())
    img = tmp_path / "shot.png"
    img.write_bytes(b"png")
    out_file = tmp_path / "out.json"
    schema_file = tmp_path / "schema.json"
    schema_file.write_text("{}", encoding="utf-8")
    seen_argv: list[list[str]] = []

    def fake_exec(*, argv, **kwargs):
        seen_argv.append(argv)
        out_file.write_text('{"status":"ok"}', encoding="utf-8")
        return 0, "", ""

    with patch.object(runner, "_exec", side_effect=fake_exec):
        runner._run_codex(
            task_id="T1",
            role_cfg=cfg.roles["dev"],
            prompt="check ui",
            schema_file=schema_file,
            out_file=out_file,
            cwd=tmp_path,
            read_only=False,
            env={},
            live_log=tmp_path / "live.log",
            images=[img],
        )
    assert "-i" in seen_argv[0]
    assert str(img) in seen_argv[0]
    # Variadic `-i <FILE>...` must be terminated before the positional prompt argument
    assert seen_argv[0].index("-i") < seen_argv[0].index("--skip-git-repo-check")
    assert seen_argv[0].index("--skip-git-repo-check") < seen_argv[0].index("--")
    assert seen_argv[0][-1] == "check ui"
