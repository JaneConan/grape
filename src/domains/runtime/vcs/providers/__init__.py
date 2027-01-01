import logging
import re

from . import gitcode, github
from . import gitee, gitlab
from .base import apply_rules

log = logging.getLogger("devops-bot")
_MODULES = {"gitcode": gitcode, "github": github, "gitee": gitee, "gitlab": gitlab}

_fallback_reported: set = set()


def _report_module_fallback(provider: str, executor_context: str) -> None:
    if provider in _fallback_reported:
        return
    _fallback_reported.add(provider)
    try:
        from src.kernel.persistence.credential_usage_log import log_usage
        log_usage("", "", credential_kind="integration_path",
                  executor_context=executor_context,
                  operation=f"module_fallback_{provider}", repo_key=f"{provider}:")
    except Exception:
        pass


def _caller_context() -> str:
    import sys
    frame = sys._getframe(2)
    return f"{frame.f_code.co_filename.rsplit('/', 1)[-1]}:{frame.f_code.co_name}"


def _card(provider: str):
    try:
        from src.domains.runtime.vcs.platform_card import get_platform_card
        return get_platform_card(provider)
    except Exception:
        return None



def module_for(provider: str):
    """provider → 模块视图：API_BASE 取自平台卡，方言行为取自内置模块。

    顺序很关键：**先看卡，再看内置模块**。内置 provider（gitcode/github/gitee/
    gitlab）的 api_base 是写死的模块级常量（如 gitlab 的
    ``https://gitlab.com/api/v4``）。旧实现 ``if provider in _MODULES`` 直接
    return，把平台卡整段跳过——私有化部署里 ``grape_t_repo_platforms`` 明明登记了
    ``gitlab → http://10.2.14.111:8929/api/v4``，请求却被拼到公网 gitlab.com：
    私有仓路径外泄到互联网，且上游 404 被当成"仓库不存在"。

    ``FamilyProviderModule`` 本来就是为这件事准备的（``API_BASE`` 用卡的、
    其余属性 ``__getattr__`` 透传内置方言模块），只是没被走到。
    """
    card = _card(provider)
    if card is not None and getattr(card, "resources", None):
        from .card_module import card_module_for
        return card_module_for(card)
    if card is not None and str(getattr(card, "api_base", "") or "").strip():
        # 方言模块优先按 provider 精确取：卡上的 dialect 是"方言家族"
        # （如 gitcode 的 dialect=github），直接用它会丢掉 gitcode 自己的
        # PATH_MAP / repo_segment，把 gitcode 打回 GitHub 语义。
        _family = (_MODULES.get(provider)
                   or _MODULES.get(str(getattr(card, "dialect", "") or "")))
        if _family is not None:
            from .family_module import family_module_for
            return family_module_for(card, _family)
    if provider in _MODULES:
        _report_module_fallback(provider, _caller_context())
        return _MODULES[provider]
    return None


def native_field_for(provider: str, resource: str, op: str, field: str) -> str:
    _mod = module_for(provider)
    _rules = getattr(_mod, "_RULES", None) or {}
    _rule = _rules.get((resource, op), {}).get(field)
    if isinstance(_rule, str):
        return _rule
    if isinstance(_rule, dict):
        return str(_rule.get("native") or "")
    return ""


def translate_inbound(provider: str, resource: str, op: str, neutral: dict,
                      ctx: dict | None = None) -> dict:
    card = _card(provider)
    cres = (getattr(card, "resources", None) or {}) if card is not None else {}
    if cres:
        from . import github as _gh
        default = _gh._RULES.get((resource, op))
        card_rule = (cres.get("rules") or {}).get(f"{resource}.{op}")
        if default is None and card_rule is None:
            raise ValueError(
                f"Git provider 未支持: {provider} "
                f"(resource/op {resource}.{op} 未在卡 resources 声明，且非 github 内置资源类型)")
        return apply_rules({**(default or {}), **(card_rule or {})}, neutral or {}, ctx or {})
    mod = _MODULES.get(provider)
    if mod is None:
        raise ValueError(f"Git provider 未支持: {provider}")
    return mod.translate(resource, op, neutral or {}, ctx or {})


def pull_identity_fields(provider: str, detail: dict) -> dict:
    from ..dialects import normalize_pull_identity
    key = str(provider or "").strip().lower()
    mod = _MODULES.get(key)
    if mod is not None:
        dialect = str(getattr(mod, "PULL_IDENTITY_DIALECT", "") or "github")
    else:
        card = _card(provider)
        if card is not None:
            dialect = str(getattr(card, "dialect", "") or "github")
        else:
            log.warning(
                "vcs provider %r 无 pull_identity 方言声明，按 github 方言解析",
                provider)
            dialect = "github"
    return normalize_pull_identity(dialect, detail or {})


def translate_query_state(provider: str, state: str) -> str:
    card = _card(provider)
    cres = (getattr(card, "resources", None) or {}) if card is not None else {}
    if cres:
        from . import github as _gh
        qs = {**_gh._QUERY_STATE, **(cres.get("query_state") or {})}
        return qs.get(state, state)
    mod = _MODULES.get(provider)
    if mod is None:
        raise ValueError(f"Git provider 未支持: {provider}")
    return mod.query_state(state)