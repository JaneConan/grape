"""chat 读端点的 nginx 上游归属契约（防回归）。

背景
----
`deploy/nginx-grape-*.conf` 里 `/api/chat/` 被拆成两块：

* 先命中的正则白名单 → `grape_server`（Mgmt）—— chat 的 **GET 读端点**；
* 后命中的前缀块 `/api/chat/` → `grape_worker_server` —— chat 的 **POST 执行端点**
  （Worker 只 `include_selected(chat.router, methods={"POST"})`）。

白名单是手工维护的「GET 路径前缀列表」。任何新加的 `@router.get("/xxx")` 只要没被
同步进白名单，就会被前缀块整体发给 Worker，而 Worker 既没挂 `chat_files` 路由、
也没有 `im` 路由，结果是一条**恒 404（且是 FastAPI 裸 `{"detail":"Not Found"}`）**
的读端点：会话附件读不回来、微信扫码状态轮询永远拿不到。

这条契约把「路由装饰器」与「nginx 白名单」绑在一起，让遗漏在 CI 里就红，而不是
等用户点开附件发现 404。
"""

import ast
import os
import re

import pytest

_REPO_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")

_CHAT_ROUTE_FILES = (
    "src/domains/runtime/routes/chat.py",
    "src/domains/runtime/routes/chat_files.py",
)

_NGINX_CONFS = (
    "deploy/nginx-grape-compose.conf",
    "deploy/nginx-grape-four-process.conf",
)

_ALLOWLIST_RE = re.compile(r"location\s*~\s*\^/api/chat/\(([^)]+)\)")


def _read(rel: str) -> str:
    with open(os.path.join(_REPO_ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _get_route_paths(rel: str) -> set:
    """用 AST 取 ``@router.get(...)`` 的字面量路径，避免 import 路由模块的副作用。"""
    tree = ast.parse(_read(rel), filename=rel)
    out = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for deco in node.decorator_list:
            if not isinstance(deco, ast.Call):
                continue
            fn = deco.func
            if not isinstance(fn, ast.Attribute):
                continue
            if fn.attr != "get" or not isinstance(fn.value, ast.Name):
                continue
            if fn.value.id != "router":
                continue
            if not deco.args:
                continue
            first = deco.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                out.add(first.value)
    return out


def _allowlist_tokens(conf: str) -> list:
    m = _ALLOWLIST_RE.search(conf)
    assert m, "nginx 配置里找不到 /api/chat/ 的 GET 白名单正则"
    return [t.strip() for t in m.group(1).split("|") if t.strip()]


def _covered(path: str, tokens: list) -> bool:
    full = "/" + path.lstrip("/")
    return any(full == "/" + t or full.startswith("/" + t) for t in tokens)


@pytest.mark.parametrize("conf_rel", _NGINX_CONFS)
def test_every_chat_get_route_is_routed_to_mgmt(conf_rel):
    tokens = _allowlist_tokens(_read(conf_rel))
    missing = []
    for src in _CHAT_ROUTE_FILES:
        for path in sorted(_get_route_paths(src)):
            if not _covered(path, tokens):
                missing.append(f"{src}@GET {path}")
    assert not missing, (
        f"{conf_rel} 的 /api/chat/ GET 白名单漏了这些读端点（会落到 Worker → 恒 404）：\n  "
        + "\n  ".join(missing)
        + "\n补进 `location ~ ^/api/chat/(...)` 的正则分支即可。"
    )


@pytest.mark.parametrize("conf_rel", _NGINX_CONFS)
def test_chat_allowlist_precedes_worker_prefix_block(conf_rel):
    """正则块必须先于 `/api/chat/` 前缀块，否则白名单永不命中。"""
    conf = _read(conf_rel)
    m = _ALLOWLIST_RE.search(conf)
    assert m, "缺少 /api/chat/ GET 白名单正则块"
    prefix = conf.find("location /api/chat/ {")
    assert prefix > 0, "缺少 /api/chat/ 前缀块"
    assert m.start() < prefix, (
        "GET 白名单正则块必须写在 `/api/chat/` 前缀块之前（nginx 正则优先于前缀匹配），"
        "否则所有 chat 请求都被前缀块发给 Worker")


def test_allowlist_covers_known_read_endpoints():
    """白名单兜底快照：这几个读端点一旦掉白名单就是线上的「打不开附件 / 扫不出码」。"""
    for conf_rel in _NGINX_CONFS:
        conf = _read(conf_rel)
        for token in ("file/", "im/", "image/", "conversations", "messages",
                      "config", "task/", "analyze-image"):
            assert f"|{token}" in conf or f"({token}" in conf, (
                f"{conf_rel} 的 chat 白名单缺少分支 {token!r}")
