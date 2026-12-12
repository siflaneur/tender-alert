"""往年同项目续标核查与曾经中标公司提取。

只对本次准备发信提醒的新命中公告做核查：
1. 先识别一次性工程类保险（建安工程一切险、工程质量潜在缺陷保险 IDI、施工人员意外险等），
   直接标记为 `one_off` 并跳过往年查询，避免把别的地块/工地项目误认成续标。
2. 对可续保项目回查近 3 年（兼容 1 年期及「2027-2029」这类 2–3 年一签的保单）：
   依次查本地数据库（archive + notices）、上海政府采购网公开接口、国企采购公开接口，
   以及对应机构自有公开列表（中国银联、SMG、上海国际招标、东航、机场、国泰海通）。
3. 若定位到上一轮中标/成交结果或合同公告，提取曾经的中标保险公司（或第一候选人）写入
   `notices.extra["prior"]`，供邮件展示和 CSV 导出。任何外部查询异常只记警告，不阻断发信。
"""

from collections.abc import Mapping
from datetime import timedelta
import logging

from ..config import Config, today_cst
from ..models import PriorInfo, PriorStatus, StoredNotice
from .collectors import (
    Candidate,
    SpecificCollectorSpec,
    collect_ccgp,
    collect_local,
    collect_shggzy,
    collect_sitc,
    collect_source_specific,
    collect_zfcg,
    register_specific_collector,
)
from .matching import (
    LOOKBACK_YEARS_DAYS,
    MIN_CYCLE_GAP_DAYS,
    buckets_compatible,
    core_topic,
    coverage_years,
    insurance_buckets,
    is_earlier_cycle,
    is_one_off_project,
    is_same_project,
    parse_date,
    unit_anchor,
)
from .winners import extract_winners

log = logging.getLogger(__name__)


def pick_best(candidates: list[Candidate]) -> dict:
    """从候选历史公告中选出最有参考价值的一条（最新一轮优先；同轮内有中标结果的优先）。"""
    if not candidates:
        return PriorInfo(status=PriorStatus.NONE).to_dict()
    candidates.sort(key=lambda c: (c.publish_date, 1 if c.kind == "result" else 0), reverse=True)
    newest_dt = parse_date(candidates[0].publish_date)

    # 在最新一轮（与最新候选相差 180 天内）里优先找结果公告并提取中标公司
    same_round = [
        c for c in candidates
        if newest_dt and parse_date(c.publish_date) and (newest_dt - parse_date(c.publish_date)).days <= 180
    ]
    results = [c for c in same_round if c.kind == "result"]
    chosen = results[0] if results else same_round[0]

    for c in results:
        if not c.winners and c.detail_fetcher is not None:
            try:
                c.winners = c.detail_fetcher()
            except Exception as e:
                log.warning("读取往年结果详情失败（%s）：%s", c.url, e)
                c.winners = []
            c.detail_fetcher = None
        if c.winners:
            chosen = c
            break

    return PriorInfo(
        status=PriorStatus.FOUND,
        date=chosen.publish_date[:10],
        title=chosen.title,
        url=chosen.url,
        kind=chosen.kind,
        winners=tuple(chosen.winners or ()),
    ).to_dict()


def lookup_prior(row, cfg: Config, store, session, cache: dict | None = None) -> dict:
    """查询单条公告的往年发布及中标情况，返回可存入 extra['prior'] 的字典。"""
    notice = StoredNotice.coerce(row)
    title = notice.title
    purchaser = notice.purchaser
    source = notice.source
    if is_one_off_project(title):
        return PriorInfo(status=PriorStatus.ONE_OFF).to_dict()
    if not unit_anchor(title, purchaser):
        return PriorInfo(status=PriorStatus.NONE).to_dict()

    cur_date = parse_date(notice.publish_date) or today_cst()
    since_3y = cur_date - timedelta(days=LOOKBACK_YEARS_DAYS)
    cache = cache if cache is not None else {}

    memo_key = (unit_anchor(title, purchaser) or "", frozenset(insurance_buckets(title)), core_topic(title))
    if memo_key in cache:
        return cache[memo_key]

    candidates: list[Candidate] = []
    try:
        candidates.extend(collect_local(store, title, purchaser, cur_date, since_3y, cfg, cache))
    except Exception as e:
        log.warning("本地往年检索异常（%s）：%s", title[:40], e)

    if session is not None:
        try:
            candidates.extend(collect_source_specific(session, source, title, purchaser, cur_date, since_3y, cfg, cache))
        except Exception as e:
            log.warning("来源自有往年检索失败（%s）：%s", title[:40], e)

        if not any(c.winners or c.detail_fetcher for c in candidates):
            if source in ("zfcg_sh", "ccgp", "shggzy_zhcg", "orgs", "edu"):
                try:
                    candidates.extend(collect_zfcg(session, title, purchaser, cur_date, since_3y, cfg))
                except Exception as e:
                    log.warning("上海政采往年检索失败（%s）：%s", title[:40], e)

        if not any(c.winners or c.detail_fetcher for c in candidates):
            if source in ("shggzy", "shggzy_zhcg", "shmetro", "chengtou", "orgs"):
                try:
                    candidates.extend(collect_shggzy(session, title, purchaser, cur_date, since_3y, cfg))
                except Exception as e:
                    log.warning("国企采购往年检索失败（%s）：%s", title[:40], e)

        if not any(c.winners or c.detail_fetcher for c in candidates) and source == "orgs":
            try:
                candidates.extend(collect_sitc(session, title, purchaser, cur_date, since_3y, cfg))
            except Exception as e:
                log.warning("国际招标往年检索失败（%s）：%s", title[:40], e)

        if not candidates and source == "ccgp":
            try:
                candidates.extend(collect_ccgp(session, title, purchaser, cur_date, since_3y, cfg, cache))
            except Exception as e:
                log.warning("中国政采往年检索失败（%s）：%s", title[:40], e)

    result = pick_best(candidates)
    cache[memo_key] = result
    return result


def enrich_pending(rows: list, cfg: Config, store, session) -> list:
    """为尚未做过往年核查的待发信公告补充 extra['prior']，并返回刷新后的行列表。"""
    if not rows:
        return rows
    cache: dict = {}
    updated = False
    for r in rows:
        notice = StoredNotice.coerce(r)
        if "prior" in notice.extra:
            continue
        prior_info = lookup_prior(notice, cfg, store, session, cache)
        extra = {**notice.extra, "prior": prior_info}
        store.update_extra(notice.source, notice.source_id, extra)
        updated = True
        parsed = PriorInfo.from_dict(prior_info)
        if parsed and parsed.status == PriorStatus.FOUND:
            w = "、".join(parsed.winners) or "未查到公开中标人"
            log.info("往年核查 [%s] → %s %s（%s）", notice.title[:35], parsed.date, parsed.title[:30], w)
        elif parsed and parsed.status == PriorStatus.ONE_OFF:
            log.info("往年核查 [%s] → 一次性工程险，跳过", notice.title[:35])
        else:
            log.info("往年核查 [%s] → 近 3 年公开渠道未见同标", notice.title[:35])
    if not updated:
        return rows
    keys = {(r["source"], r["source_id"]) for r in rows}
    since = min((r["publish_date"][:10] for r in rows if r["publish_date"]), default="1970-01-01")
    return [r for r in store.pending(since) if (r["source"], r["source_id"]) in keys]


def format_prior_text(prior: PriorInfo | Mapping[str, object] | None) -> str:
    """格式化成纯文本（供 CSV 导出和日志使用）。"""
    info = PriorInfo.from_dict(prior)
    if info is None:
        return ""
    if info.status == PriorStatus.ONE_OFF:
        return "一次性工程险（跳过）"
    if info.status == PriorStatus.NONE:
        return "近3年未见同标"
    if info.status == PriorStatus.FOUND:
        ym = info.date[:7]
        if info.winners:
            return f"{ym} 发过｜原中标：{'、'.join(info.winners)}"
        return f"{ym} 发过（未查到公开中标人）"
    return ""


__all__ = [
    "LOOKBACK_YEARS_DAYS",
    "MIN_CYCLE_GAP_DAYS",
    "Candidate",
    "SpecificCollectorSpec",
    "buckets_compatible",
    "collect_ccgp",
    "collect_local",
    "collect_shggzy",
    "collect_sitc",
    "collect_source_specific",
    "collect_zfcg",
    "core_topic",
    "coverage_years",
    "enrich_pending",
    "extract_winners",
    "format_prior_text",
    "insurance_buckets",
    "is_earlier_cycle",
    "is_one_off_project",
    "is_same_project",
    "lookup_prior",
    "pick_best",
    "register_specific_collector",
    "unit_anchor",
]
