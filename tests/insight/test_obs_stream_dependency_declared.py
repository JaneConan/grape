"""obs 任务事件流的 AG-UI 依赖必须真能被镜像装上（防清单漂移）。

背景
----
`GET /api/obs/tasks/{task_id}/events`（AG-UI 1.0 over SSE）在缺包时按设计返回 501，
这点没问题。问题在**缺包这件事本身是必然发生的**：

* 引入了 `from ag_ui.core import ...`（Issue #3086）；
* 同时只把 `ag-ui-protocol` 写进了 `requirements.txt`；
* 而镜像自 Issue #699 Phase 0 起从 `pyproject.toml` 装（`pip install ".[...]"`），
  `requirements.txt` 已不是安装源。

结果：任何镜像都拿不到 `ag_ui`，运维照
`help/usage/server-environment-variables.md` 把 `GRAPE_OBS_TASK_EVENTS_*` 三个
开关配好、重启，端点依旧 501，且文档里没有任何补救提示 —— 死路。

这条用例把「代码里的 import」与「镜像实际安装的 extras」绑在一起，让漂移在 CI 红，
而不是等交付现场打开监控面板才发现任务事件流是空的。
"""

import ast
import os
import re

import pytest

_REPO_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
_TASK_EVENTS = "src/domains/insight/observability/task_events.py"
_PYPROJECT = "pyproject.toml"
_DOCKERFILE = "Dockerfile"


def _read(rel: str) -> str:
    with open(os.path.join(_REPO_ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _extra_block(pyproject: str, name: str) -> str:
    m = re.search(
        rf"^{re.escape(name)}\s*=\s*\[(.*?)^\]",
        pyproject, re.S | re.M)
    assert m, f"pyproject.toml 缺少 extra `{name}`"
    return m.group(1)


def _requires_ag_ui() -> bool:
    """代码是否真的 import 了 ag_ui（用 AST，不触发导入副作用）。"""
    tree = ast.parse(_read(_TASK_EVENTS), filename=_TASK_EVENTS)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "ag_ui":
            return True
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name.split(".")[0] == "ag_ui":
                    return True
    return False


def test_task_events_still_imports_ag_ui():
    """前提校验：一旦改成别的协议库，本文件的其余断言要跟着改。"""
    assert _requires_ag_ui(), f"{_TASK_EVENTS} 不再 import ag_ui，请同步本用例"


def test_pyproject_declares_ag_ui_protocol_in_an_extra():
    assert "ag-ui-protocol" in _extra_block(_read(_PYPROJECT), "obs-stream")


def test_all_extra_pulls_in_obs_stream():
    assert "obs-stream" in _extra_block(_read(_PYPROJECT), "all"), (
        "`all` 没带 obs-stream → `pip install grape[all]` 装不到 ag-ui-protocol")


def test_image_build_installs_the_extra_holding_ag_ui():
    """Dockerfile 的 pip 安装串必须包含承载 ag-ui-protocol 的 extra。"""
    docker = _read(_DOCKERFILE)
    calls = re.findall(r'pip install[^\n]*"\.\[([^\]]+)\]"', docker)
    assert calls, "Dockerfile 里找不到 `pip install \".[...]\"` 形式的安装行"
    extras = {e.strip() for call in calls for e in call.split(",")}
    assert "obs-stream" in extras, (
        "Dockerfile 安装的 extras 里没有 obs-stream → 镜像仍然缺 ag_ui，"
        "任务事件流恒 501。当前：" + ", ".join(sorted(extras)))


def test_extra_has_pinned_range():
    """给个上下界，避免上游 2.x 破坏 AG-UI 1.0 事件形状。"""
    assert re.search(r"ag-ui-protocol\s*>=\s*1\.0\s*,\s*<\s*2",
                     _extra_block(_read(_PYPROJECT), "obs-stream"))
