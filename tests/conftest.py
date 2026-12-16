"""Global offline test safety fixtures."""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _block_real_gh_issue_comment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent any test from accidentally posting real `gh issue comment` calls to GitHub."""
    from devflow import github_issues

    def _noop_gh_issue_comment(cfg, repository: str, issue_number: int, body: str, *, timeout: int = 20) -> None:
        return None

    monkeypatch.setattr(github_issues, "_exec_gh_issue_comment", _noop_gh_issue_comment)
