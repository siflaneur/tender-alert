"""数据来源插件协议与统一调用入口。每个来源模块提供：

    NAME: str              显示名称，如「上海政府采购网」
    REGION_SCOPED: bool    True 表示抓回来的都是上海的公告，不用再按地区筛
    fetch(session, cfg, since) -> list[Notice]
                           抓取 since（date）及之后发布的公告

需要跨次运行记住状态的来源，再设 STATEFUL = True，fetch 多收 state（dict）和 dry_run 两个参数：
state 是上次存的内容，原地修改后，抓取成功时会自动存回数据库（dry-run 时不存）。

全量存档模式下抓「全部公告列表」的来源再设 INCREMENTAL = True：主流程传进来的 since 会改成
「上次成功运行的前一天」（不早于回看窗口），避免每次都把 30 天的全量重新翻一遍。
"""

from dataclasses import dataclass, field
from datetime import date
import importlib
from types import ModuleType
from typing import Protocol, runtime_checkable

from ..config import Config
from ..models import Notice


@runtime_checkable
class SourcePlugin(Protocol):
    """数据来源模块契约，便于静态检查与新来源扩展。"""

    NAME: str
    REGION_SCOPED: bool

    def fetch(self, *args, **kwargs) -> list[Notice]: ...


@dataclass(slots=True)
class FetchResult:
    """单次来源抓取返回的标准结构（含可选子站点健康状态）。"""

    notices: list[Notice]
    sub_health: dict[str, tuple[str, str | None]] = field(default_factory=dict)


def load_source(key: str) -> ModuleType:
    return importlib.import_module(f"{__name__}.{key}")


def invoke_source(
    module: SourcePlugin | ModuleType,
    session,
    cfg: Config,
    since: date,
    state: dict,
    *,
    dry_run: bool = False,
) -> FetchResult:
    """统一封装 STATEFUL / 无状态来源的调用与子站点健康提取。"""
    if hasattr(session, "sub_health"):
        session.sub_health = {}
    if getattr(module, "STATEFUL", False):
        notices = module.fetch(session, cfg, since, state, dry_run=dry_run)
    else:
        notices = module.fetch(session, cfg, since)
    sub_health = dict(getattr(session, "sub_health", {}) or {})
    return FetchResult(notices=notices, sub_health=sub_health)


def source_display_name(key: str) -> str:
    """把来源 key（含 `orgs:unionpay` 这类子单位 key）转成可读名称。"""
    parent, sep, sub = key.partition(":")
    try:
        module = load_source(parent)
    except ImportError:
        return key
    if not sep:
        return module.NAME
    sub_fn = getattr(module, "sub_name", None)
    label = sub_fn(sub) if callable(sub_fn) else None
    return f"{module.NAME} · {label or sub}"
