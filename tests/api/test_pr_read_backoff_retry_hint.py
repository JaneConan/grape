"""PR 读退避窗口的「等多久再来」可执行化（Issue #7549 补强）。

背景
----
Issue #7549 给 PR 读加了资源级 404/410 退避。设计上「永久缺失」和「暂时退避」
共用上游状态码 404，只靠 `error_code`（`PR_MISSING` / `PR_READ_BACKOFF`）区分。
沿用 404 是被 `tests/runtime/test_issue_7549_pr_read_ledger.py` 锁住的有意选择，
本用例不推翻它，只补两件缺失的东西：

1. **暂时退避那一支的文案写反了**：原文 `PR resource permanently missing; ...`，
   而这一支的定义恰恰是"非永久"。排查时按这句话走会直接跑偏（去找"PR 被删了"）。
2. **没有可机器读取的重试时点**：退避窗口是 300 / 900 / 3600 秒，客户端只能看到
   一个裸 404，既不知道等多久，也不知道该不该等。

本用例守住：退避期带 `Retry-After` + `X-Grape-PR-Backoff`，文案不再出现
`permanently`，永久缺失仍带 `X-Grape-PR-Missing` 且不带重试头。
"""

import pytest
from fastapi import HTTPException

from src.domains.runtime.vcs import pr_read_ledger as prl


class _Req:
    """最小 request 替身：_pr_read_precheck 只用 path_params 之外的显式入参。"""


def _api():
    from src.api import git_repo_api
    return git_repo_api


def _patch_ledger(monkeypatch, status, state_dict):
    monkeypatch.setattr(prl, "blocked_pr_read",
                        lambda *a, **k: (status, state_dict))
    # 排除 caller 级断路器干扰，聚焦资源级退避
    from src.domains.runtime.vcs import issue_poll_breaker as breaker
    monkeypatch.setattr(breaker, "caller_backoff_status", lambda *a, **k: None)


def _backoff_state(seconds_left):
    import time
    return {"status": prl.STATE_OK if hasattr(prl, "STATE_OK") else "ok",
            "fail_count": 1,
            "last_status_code": "404",
            "next_probe_at": time.time() + seconds_left}


def test_backoff_returns_retry_after_and_does_not_claim_permanent(monkeypatch):
    _patch_ledger(monkeypatch, 404, _backoff_state(120))
    with pytest.raises(HTTPException) as ei:
        _api()._pr_read_precheck("acme", "demo", 7, {"id": 1}, "gitcode", "get_pull")
    exc = ei.value
    assert exc.status_code == 404          # 沿用 Issue #7549 的既有约定
    assert exc.detail["error_code"] == "PR_READ_BACKOFF"
    # 关键：剩余秒数可机器读取（body + 标准头 + 判据头）
    assert 100 <= exc.detail["retry_after_seconds"] <= 130
    assert exc.headers["Retry-After"] == str(exc.detail["retry_after_seconds"])
    assert exc.headers["X-Grape-PR-Backoff"] == exc.headers["Retry-After"]
    # 关键：文案不能再把"暂时退避"说成"永久缺失"
    assert "permanently" not in exc.detail["message"].lower()
    assert "not deleted" in exc.detail["message"].lower()


def test_permanent_missing_keeps_judgement_header_without_retry(monkeypatch):
    _patch_ledger(monkeypatch, 404, {"status": prl.PR_STATUS_MISSING,
                                     "fail_count": 9,
                                     "last_status_code": "404",
                                     "next_probe_at": 0})
    with pytest.raises(HTTPException) as ei:
        _api()._pr_read_precheck("acme", "demo", 7, {"id": 1}, "gitcode", "get_pull")
    exc = ei.value
    assert exc.detail["error_code"] == "PR_MISSING"
    assert exc.detail["retry_after_seconds"] == 0
    assert exc.headers["X-Grape-PR-Missing"] == "1"
    assert "Retry-After" not in exc.headers


@pytest.mark.parametrize("left,expected_min", [(1, 1), (120, 120), (3540, 3540)])
def test_retry_after_seconds_tracks_next_probe(left, expected_min):
    assert prl.retry_after_seconds(_backoff_state(left)) >= expected_min


def test_retry_after_seconds_is_zero_once_window_elapsed():
    assert prl.retry_after_seconds(_backoff_state(-30)) == 0


def test_retry_after_seconds_zero_for_permanent_missing():
    assert prl.retry_after_seconds({"status": prl.PR_STATUS_MISSING,
                                    "next_probe_at": 9e18}) == 0


def test_retry_after_seconds_tolerates_empty_state():
    assert prl.retry_after_seconds({}) == 0
    assert prl.retry_after_seconds(None) == 0
