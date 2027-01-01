"""`/api/git-repo/*` 的 provider 判定必须能落在一个非 gitcode 的私有化部署上。

回归来源（2027-01 全量功能巡检）：GitLab 私有化实例上，用**用户级** JWT 调
`GET /api/git-repo/{owner}/{repo}/branches` 等一整族端点，全部返回

    424 CREDENTIAL_NOT_CONFIGURED
    "用户未配置可用的 gitcode token，无法以本人身份执行该仓库操作"

而同仓的 `/api/issues/{owner}/{repo}` / `/api/pipeline/...` / `/api/dashboard/...`
全部 200，`/api/repos/{owner}/{repo}/vcs-role` 也明确返回 `provider=gitlab`。

根因：`_provider()` 只从 token 的 `repo_key` 取前缀，用户级 JWT 没有该字段，
旧代码 `parse_repo_key(...)[0] or "gitcode"` 硬兜底成 gitcode。会话/Worker token
带 repo_key 所以流水线正常，只有用户身份走 CLI 时整族端点不可用。

修复后：token 无 repo_key 时按 URL 的 owner/repo 反查 managed_repos 登记，
查不到就 400 provider_undetermined，不再静默假装是 gitcode。
"""

import pytest

from src.api import git_repo_api


def _user(repo_key: str = ""):
    u = {"id": 1, "username": "u", "auth_type": "jwt"}
    if repo_key:
        u["repo_key"] = repo_key
    return u


class _Req:
    """只提供 _provider 需要的 path_params。"""

    def __init__(self, owner: str = "", repo: str = ""):
        self.path_params = {"owner": owner, "repo": repo}


@pytest.fixture()
def registry(monkeypatch):
    """把 managed_repos 登记替换成可控字典：{repo_key: True}。"""
    rows = {}

    def _candidates(base):
        # 模拟内核：候选集先带请求上下文前缀，否则退默认 gitcode 前缀。
        return [f"gitcode:{base}", f"gitlab:{base}", f"github:{base}"]

    monkeypatch.setattr("src.kernel.repo_key.repo_key_candidates", _candidates)

    class _Conn:
        def execute(self, sql, params):
            key = params[0]

            class _Cur:
                def fetchone(self):
                    return (key,) if rows.get(key) else None

            return _Cur()

    class _Reader:
        def __enter__(self):
            return _Conn()

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr("src.kernel.bulk_read.reader", lambda _scope: _Reader())
    return rows


def test_session_token_provider_wins_over_registry(registry):
    """会话 token 自带 repo_key 时，它就是唯一来源，不该去查登记。"""
    registry["gitlab:acme/demo"] = True
    assert git_repo_api._provider(_Req("acme", "demo"), _user("github:acme/demo")) == "github"


def test_user_jwt_resolves_gitlab_from_registry(registry):
    """核心回归：用户级 JWT 没有 repo_key，必须从托管登记得出 gitlab。"""
    registry["gitlab:acme/demo"] = True
    assert git_repo_api._provider(_Req("acme", "demo"), _user()) == "gitlab"


def test_user_jwt_prefers_registered_row_over_default_gitcode(registry):
    """只有 gitlab 登记行时，不能被候选集里的 gitcode 默认前缀带偏。"""
    registry["gitlab:acme/only-gitlab"] = True
    assert git_repo_api._provider(_Req("acme", "only-gitlab"), _user()) == "gitlab"


def test_unregistered_repo_fails_loudly(registry):
    """未登记仓不许静默当 gitcode：必须 400 且错误码可识别。"""
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as ei:
        git_repo_api._provider(_Req("nobody", "nowhere"), _user())
    assert ei.value.status_code == 400
    assert ei.value.detail["error_code"] == "provider_undetermined"


def test_missing_path_params_fails_loudly(registry):
    """路径里没有 owner/repo 时也无从推断，同样 400 而不是默认 gitcode。"""
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as ei:
        git_repo_api._provider(_Req(), _user())
    assert ei.value.detail["error_code"] == "provider_undetermined"


def test_gitlab_is_a_supported_provider():
    """回归护栏：gitlab 必须在 provider 模块表里，否则修好判定也只是换成 403。"""
    assert git_repo_api._is_supported_provider("gitlab")


def test_owner_path_prefix_wins_over_registry(registry):
    """`{provider}:{owner}` 形式的路径前缀与 mgmt 侧约定一致，应直接采信。"""
    registry["gitcode:acme/demo"] = True
    assert git_repo_api._provider(_Req("gitlab:acme", "demo"), _user()) == "gitlab"


def test_single_part_owner_with_unknown_prefix_is_not_trusted(registry):
    """`foo:bar` 里 foo 不是已接入平台时，不能当成 provider 前缀吞掉。"""
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as ei:
        git_repo_api._provider(_Req("weird:acme", "demo"), _user())
    assert ei.value.detail["error_code"] == "provider_undetermined"

