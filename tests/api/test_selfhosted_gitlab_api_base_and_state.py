"""私有化 GitLab 的两处适配缺口（2027-01 全量功能巡检发现）。

**一、平台卡的 api_base 被内置模块常量压掉，私有仓请求打到公网**

部署里 `grape_t_repo_platforms` 登记的是：

    provider=gitlab  name="GitLab (内网自建)"
    host=10.2.14.111:8929  api_base=http://10.2.14.111:8929/api/v4

但 `GET /api/git-repo/root/grape-demo/branches` 的服务端日志是：

    Git repo API GET https://gitlab.com/api/v4/projects/root%2Fgrape-demo/branches
    ... failed (404): {"error":"404 Not Found"}

即内置 `providers/gitlab.py` 里的 `API_BASE = "https://gitlab.com/api/v4"`
把卡覆盖了。私有仓路径外泄到互联网，同时上游返回的 404 被当成"仓库不存在"
进了 breaker（`permanent=True`），后续同仓调用继续失败。

根因：`providers.module_for()` 首行 `if provider in _MODULES: return _MODULES[provider]`
提前返回，`FamilyProviderModule`（API_BASE 取卡、其余透传内置方言）那段永远走不到。

**二、列 PR 漏做 state 方言翻译**

`list_issues` 有 `state = translate_query_state(p, state)`，`list_pulls` 没有。
GitLab 的 MR 列表只认 `opened`，收到 `open` 直接
400 `state does not have a valid value`，于是私有化 GitLab 上列 PR 恒失败。
"""

import pytest

from src.api import git_repo_api
from src.domains.runtime.vcs import providers as vcs_providers


class _Card:
    """只提供 module_for 关心的字段。"""

    def __init__(self, provider, api_base, dialect, resources=None):
        self.provider = provider
        self.api_base = api_base
        self.dialect = dialect
        self.resources = resources


def _use_card(monkeypatch, card):
    monkeypatch.setattr(vcs_providers, "_card", lambda _p: card)


# ---------------------------------------------------------------- api_base


def test_selfhosted_gitlab_card_api_base_wins(monkeypatch):
    """核心回归：私有化 GitLab 的 api_base 必须生效，不能是 gitlab.com。"""
    _use_card(monkeypatch, _Card("gitlab", "http://10.2.14.111:8929/api/v4", "gitlab"))
    mod = vcs_providers.module_for("gitlab")
    assert mod.API_BASE == "http://10.2.14.111:8929/api/v4"
    assert "gitlab.com" not in mod.API_BASE


def test_selfhosted_gitlab_keeps_native_dialect(monkeypatch):
    """换 api_base 不能把方言弄丢：/pulls 仍要映射成 /merge_requests。"""
    _use_card(monkeypatch, _Card("gitlab", "http://10.2.14.111:8929/api/v4", "gitlab"))
    mod = vcs_providers.module_for("gitlab")
    assert (mod.PATH_MAP or {}).get("/pulls") == "/merge_requests"


def test_gitcode_card_does_not_degrade_to_github_dialect(monkeypatch):
    """gitcode 卡的 dialect 是 github；按 dialect 取模块会丢掉 gitcode 自己的路径规则。"""
    _use_card(monkeypatch, _Card("gitcode", "https://gitcode.com/api/v5", "github"))
    mod = vcs_providers.module_for("gitcode")
    assert mod.__class__.__name__ == "FamilyProviderModule"
    # 透传的必须是 gitcode 模块，而不是 github 模块
    assert mod._family is vcs_providers._MODULES["gitcode"]


def test_public_gitlab_card_is_equivalent_to_builtin(monkeypatch):
    """公有云 gitlab 卡与内置常量一致时行为零变更。"""
    _use_card(monkeypatch, _Card("gitlab", "https://gitlab.com/api/v4", "gitlab"))
    mod = vcs_providers.module_for("gitlab")
    assert mod.API_BASE == vcs_providers._MODULES["gitlab"].API_BASE


def test_no_card_falls_back_to_builtin(monkeypatch):
    """没有卡（全新安装、还没登记平台）时退回内置模块。"""
    _use_card(monkeypatch, None)
    mod = vcs_providers.module_for("github")
    assert mod is vcs_providers._MODULES["github"]


def test_empty_api_base_does_not_win(monkeypatch):
    """卡上 api_base 为空时不能拿空串去拼 URL。"""
    _use_card(monkeypatch, _Card("gitlab", "", "gitlab"))
    mod = vcs_providers.module_for("gitlab")
    assert mod.API_BASE == vcs_providers._MODULES["gitlab"].API_BASE


def test_unknown_provider_without_card_is_none(monkeypatch):
    _use_card(monkeypatch, None)
    assert vcs_providers.module_for("nosuchvcs") is None


def test_git_repo_support_picks_card_api_base(monkeypatch):
    """消费面必须走卡：`git_repo_support._provider_module` 是 URL 拼装的唯一入口。

    它原本也先查内置静态表并命中即返回，于是 `module_for` 的修复被绕过，
    上游仍然是 gitlab.com。这条用例钉住这条链路。
    """
    from src.domains.runtime.vcs import git_repo_support

    _use_card(monkeypatch, _Card("gitlab", "http://10.2.14.111:8929/api/v4", "gitlab"))
    mod = git_repo_support._provider_module("gitlab")
    assert mod.API_BASE == "http://10.2.14.111:8929/api/v4"
    url = git_repo_support._vcs_url("root", "grape-demo", "/branches", {"state": "opened"}, "gitlab")
    assert url.startswith("http://10.2.14.111:8929/api/v4/projects/"), url
    assert "gitlab.com" not in url, url


# ------------------------------------------------------------------- state


def test_translate_query_state_maps_open_to_opened():
    assert vcs_providers.translate_query_state("gitlab", "open") == "opened"
    assert vcs_providers.translate_query_state("gitlab", "closed") == "closed"
    # GitHub/GitCode 侧 open 是原生值，不能被改写成 opened
    assert vcs_providers.translate_query_state("github", "open") == "open"


def test_list_pulls_sends_translated_state(monkeypatch):
    """核心回归：list_pulls 必须把 state=open 翻成 opened 再发上游。"""
    seen = {}

    monkeypatch.setattr(git_repo_api, "_repo_token", lambda *a, **k: "tok")

    def _fake_req(provider, method, url, token, body=None):
        seen["url"] = url
        return {"ok": True}

    monkeypatch.setattr(git_repo_api, "_vcs_req", _fake_req)

    git_repo_api.list_pulls("acme", "demo", state="open", page=1, per_page=50,
                            user={"repo_key": "gitlab:acme/demo"}, p="gitlab")
    assert "state=opened" in seen["url"], seen["url"]
    assert "merge_requests" in seen["url"], seen["url"]


def test_list_pulls_keeps_github_state_open(monkeypatch):
    seen = {}
    monkeypatch.setattr(git_repo_api, "_repo_token", lambda *a, **k: "tok")

    def _fake_req(provider, method, url, token, body=None):
        seen["url"] = url
        return {}

    monkeypatch.setattr(git_repo_api, "_vcs_req", _fake_req)

    git_repo_api.list_pulls("acme", "demo", state="open", page=1, per_page=50,
                            user={"repo_key": "github:acme/demo"}, p="github")
    # 注意 "state=opened" 里也含 "state=open" 子串，必须显式排除
    assert "state=opened" not in seen["url"], seen["url"]
    assert "state=open&" in seen["url"] or seen["url"].endswith("state=open"), seen["url"]


# ------------------------------------------------------- repository/ 路径方言


def test_gitlab_branches_go_under_repository_segment():
    """GitLab 的 branches 在 /repository/branches 下，不是项目级 /branches。

    实测（真实私有 GitLab + 真实 PAT）：
      GET /projects/root%2Fgrape-demo/branches            → 404 {"error":"404 Not Found"}
      GET /projects/root%2Fgrape-demo/repository/branches → 200 [{"name":"main",...}]
    """
    from src.domains.runtime.vcs import git_repo_support

    url = git_repo_support._vcs_url("root", "grape-demo", "/branches", {"per_page": 50}, "gitlab")
    assert "/repository/branches" in url, url
    assert "/projects/root%2Fgrape-demo/repository/branches" in url, url


def test_gitlab_commits_go_under_repository_segment():
    from src.domains.runtime.vcs import git_repo_support

    url = git_repo_support._vcs_url("root", "grape-demo", "/commits", {"per_page": 20}, "gitlab")
    assert "/projects/root%2Fgrape-demo/repository/commits" in url, url


def test_gitlab_pulls_still_map_to_merge_requests():
    """加了新映射不能把已有的 /pulls → /merge_requests 挤掉。"""
    from src.domains.runtime.vcs import git_repo_support

    url = git_repo_support._vcs_url("root", "grape-demo", "/pulls", {"state": "opened"}, "gitlab")
    assert url.endswith("/merge_requests?state=opened"), url


def test_github_branches_keep_native_path():
    """GitHub / GitCode 侧路径不能跟着变成 /repository/branches。"""
    from src.domains.runtime.vcs import git_repo_support

    for provider in ("github", "gitcode"):
        url = git_repo_support._vcs_url("acme", "demo", "/branches", {"per_page": 50}, provider)
        assert "/repository/" not in url, url
        assert url.endswith("/branches?per_page=50"), url


# -------------------------------------------------- 标签颜色 / 里程碑到期日


def test_gitlab_declares_label_color_hash_prefix():
    """GitLab 只收 `#ff0000`（201），`ff0000` 直接 400，所以必须声明补 `#`。"""
    from src.domains.runtime.vcs.providers import gitlab as _gitlab

    assert getattr(_gitlab, "LABEL_COLOR_PREFIX_HASH", False) is True


def test_label_color_gets_hash_for_gitlab(monkeypatch):
    """端到端：create_label 发给 GitLab 的 color 必须带 #。"""
    seen = {}

    monkeypatch.setattr(git_repo_api, "_repo_token", lambda *a, **k: "tok")
    monkeypatch.setattr(git_repo_api, "_capability_guard", lambda *a, **k: None)

    def _fake_req(provider, method, url, token, body=None):
        seen["body"] = body
        return {"id": 1}

    monkeypatch.setattr(git_repo_api, "_vcs_req", _fake_req)

    class _B:
        name = "smoke"
        color = "#ff0000"

    git_repo_api.create_label("acme", "demo", _B(), user={"repo_key": "gitlab:acme/demo"}, p="gitlab")
    assert seen["body"]["color"] == "#ff0000", seen["body"]


def test_milestone_due_on_maps_to_due_date_for_gitlab(monkeypatch):
    """中性名 due_on 必须翻成 GitLab 的 due_date，否则到期日被静默丢弃。"""
    seen = {}

    monkeypatch.setattr(git_repo_api, "_repo_token", lambda *a, **k: "tok")
    monkeypatch.setattr(git_repo_api, "_capability_guard", lambda *a, **k: None)
    monkeypatch.setattr(git_repo_api, "_milestone_due_on",
                        lambda p, v, required=False: v)

    def _fake_req(provider, method, url, token, body=None):
        seen["body"] = body
        return {"id": 1, "iid": 1, "state": "open", "due_date": body.get("due_date")}

    monkeypatch.setattr(git_repo_api, "_vcs_req", _fake_req)

    class _B:
        title = "smoke"
        description = ""
        due_on = "2027-12-31"

    git_repo_api.create_milestone("acme", "demo", _B(), user={"repo_key": "gitlab:acme/demo"}, p="gitlab")
    assert seen["body"].get("due_date") == "2027-12-31", seen["body"]
    assert "due_on" not in seen["body"], seen["body"]


def test_milestone_payload_unchanged_for_github(monkeypatch):
    """GitHub 没有 due_date，due_on 必须原样保留。"""
    seen = {}

    monkeypatch.setattr(git_repo_api, "_repo_token", lambda *a, **k: "tok")
    monkeypatch.setattr(git_repo_api, "_capability_guard", lambda *a, **k: None)
    monkeypatch.setattr(git_repo_api, "_milestone_due_on",
                        lambda p, v, required=False: v)

    def _fake_req(provider, method, url, token, body=None):
        seen["body"] = body
        return {"number": 1, "state": "open", "due_on": body.get("due_on")}

    monkeypatch.setattr(git_repo_api, "_vcs_req", _fake_req)

    class _B:
        title = "smoke"
        description = ""
        due_on = "2027-12-31"

    git_repo_api.create_milestone("acme", "demo", _B(), user={"repo_key": "github:acme/demo"}, p="github")
    assert seen["body"].get("due_on") == "2027-12-31", seen["body"]
