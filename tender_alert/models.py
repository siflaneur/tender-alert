from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
import json
from typing import Any


class NoticeKind(StrEnum):
    """归一化后的公告类型。"""

    TENDER = "tender"
    CORRECTION = "correction"
    RESULT = "result"
    INTENT = "intent"
    OTHER = "other"


KIND_LABELS: dict[str, str] = {
    NoticeKind.TENDER: "招标/采购",
    NoticeKind.CORRECTION: "更正/变更",
    NoticeKind.RESULT: "结果",
    NoticeKind.INTENT: "采购意向",
    NoticeKind.OTHER: "其他",
}


class PriorStatus(StrEnum):
    """往年同标续标核查结果状态。"""

    ONE_OFF = "one_off"
    NONE = "none"
    FOUND = "found"


@dataclass(slots=True)
class PriorInfo:
    """往年同标续标核查结构化结果。"""

    status: PriorStatus
    date: str = ""
    title: str = ""
    url: str = ""
    kind: str = NoticeKind.OTHER
    winners: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, raw: "PriorInfo | Mapping[str, Any] | None") -> "PriorInfo | None":
        if raw is None or isinstance(raw, cls):
            return raw
        status_raw = raw.get("status")
        if not status_raw:
            return None
        try:
            status = PriorStatus(status_raw)
        except ValueError:
            return None
        if status != PriorStatus.FOUND:
            return cls(status=status)
        return cls(
            status=status,
            date=str(raw.get("date") or ""),
            title=str(raw.get("title") or ""),
            url=str(raw.get("url") or ""),
            kind=str(raw.get("kind") or NoticeKind.OTHER),
            winners=tuple(str(w) for w in (raw.get("winners") or ())),
        )

    def to_dict(self) -> dict[str, Any]:
        if self.status != PriorStatus.FOUND:
            return {"status": str(self.status)}
        return {
            "status": str(self.status),
            "date": self.date,
            "title": self.title,
            "url": self.url,
            "kind": str(self.kind),
            "winners": list(self.winners),
        }


@dataclass(slots=True)
class Notice:
    """一条招标公告，各来源抓到的数据统一成这个格式。"""

    source: str  # 来源 key，如 zfcg_sh
    source_id: str  # 来源内的唯一 id，用于去重
    title: str
    url: str  # 详情页地址，浏览器能直接打开
    publish_date: str  # YYYY-MM-DD
    purchaser: str | None = None
    notice_type: str | None = None  # 来源给出的原始类型名，如「公开招标公告」
    region: str | None = None
    kind: str = NoticeKind.OTHER  # 归一化后的类型，见 classify_kind
    match_text: str | None = None  # 标题之外也参与关键词匹配的文字，如采购意向的正文摘要
    extra: dict[str, Any] = field(default_factory=dict)  # budget 预算、deadline 截止/开标时间，会显示在邮件里


@dataclass(slots=True)
class StoredNotice:
    """已入库公告（含一次解析好的 extra/budget/deadline/prior），供筛选、邮件与导出共用。"""

    source: str
    source_id: str
    title: str
    url: str
    publish_date: str
    purchaser: str | None = None
    notice_type: str | None = None
    kind: str = NoticeKind.OTHER
    keywords: tuple[str, ...] = ()
    first_seen: str = ""
    notified_at: str | None = None
    budget: str | None = None
    deadline: str | None = None
    prior: PriorInfo | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def keywords_text(self) -> str:
        return ",".join(self.keywords)

    def __getitem__(self, key: str) -> Any:
        if key == "keywords":
            return self.keywords_text
        if key == "extra":
            return json.dumps(self.extra, ensure_ascii=False)
        try:
            return getattr(self, key)
        except AttributeError as exc:
            raise KeyError(key) from exc

    @classmethod
    def coerce(cls, row: "StoredNotice | Mapping[str, Any] | Any") -> "StoredNotice":
        if isinstance(row, cls):
            return row
        keys = set(row.keys()) if hasattr(row, "keys") else set()
        get = (lambda k, default=None: row[k] if k in keys else default) if keys else row.get

        raw_extra = get("extra", None)
        if isinstance(raw_extra, Mapping):
            extra = dict(raw_extra)
        elif raw_extra:
            extra = json.loads(raw_extra)
        else:
            extra = {}

        raw_kw = get("keywords", "")
        if isinstance(raw_kw, str):
            keywords = tuple(k for k in raw_kw.split(",") if k)
        else:
            keywords = tuple(str(k) for k in (raw_kw or ()) if k)

        return cls(
            source=str(get("source", "")),
            source_id=str(get("source_id", "")),
            title=str(get("title", "")),
            url=str(get("url", "")),
            publish_date=str(get("publish_date", "") or ""),
            purchaser=get("purchaser", None),
            notice_type=get("notice_type", None),
            kind=str(get("kind", NoticeKind.OTHER) or NoticeKind.OTHER),
            keywords=keywords,
            first_seen=str(get("first_seen", "") or ""),
            notified_at=get("notified_at", None),
            budget=extra.get("budget") or None,
            deadline=extra.get("deadline") or None,
            prior=PriorInfo.from_dict(extra.get("prior")),
            extra=extra,
        )


@dataclass(slots=True)
class SourceReport:
    """单个数据来源在一次运行中的统计结果。"""

    name: str
    fetched: int = 0
    new: int = 0
    archived: int | None = None
    skipped: bool = False
    error: str | None = None
    failures: int = 0

    def __getitem__(self, key: str) -> Any:
        try:
            return getattr(self, key)
        except AttributeError as exc:
            raise KeyError(key) from exc

    @classmethod
    def coerce(cls, item: "SourceReport | Mapping[str, Any]") -> "SourceReport":
        if isinstance(item, cls):
            return item
        return cls(
            name=str(item.get("name", "")),
            fetched=int(item.get("fetched") or 0),
            new=int(item.get("new") or 0),
            archived=item.get("archived"),
            skipped=bool(item.get("skipped", False)),
            error=item.get("error"),
            failures=int(item.get("failures") or 0),
        )


# 按顺序匹配，先命中的生效：「XX招标公告（更正）」应归为更正而不是招标
_KIND_RULES: list[tuple[NoticeKind, tuple[str, ...]]] = [
    (NoticeKind.INTENT, ("意向", "招标计划", "采购计划")),
    (NoticeKind.CORRECTION, ("更正", "变更", "澄清", "延期", "补充公告")),
    (NoticeKind.RESULT, ("中标", "成交", "结果", "废标", "流标", "终止", "失败", "异常", "合同公告", "验收")),
    (NoticeKind.TENDER, ("招标", "采购公告", "磋商", "谈判", "询价", "单一来源", "竞价", "比选", "邀请", "资格预审", "征集")),
]


def classify_kind(notice_type: str | None, title: str) -> str:
    """把各网站五花八门的公告类型归成 tender / correction / result / intent / other。"""
    for text in (notice_type or "", title):
        for kind, words in _KIND_RULES:
            if any(w in text for w in words):
                return kind.value
    return NoticeKind.OTHER.value
