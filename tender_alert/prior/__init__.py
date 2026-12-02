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

import json
import logging
from datetime import timedelta

from ..config import Config, today_cst
from .collectors import (
    Candidate,
    collect_ccgp,
    collect_local,
    collect_shggzy,
    collect_sitc,
    collect_source_specific,
    collect_zfcg,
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

# 兼容别名
_collect_source_specific = collect_source_specific
_collect_ccgp = collect_ccgp


def pick_best(candidates: list[Candidate]) -> dict:
    """从候选历史公告中选出最有参考价值的一条（最新一轮优先；同轮内有中标结果的优先）。"""
    if not candidates:
        return {"status": "none"}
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

    return {
        "status": "found",
        "date": chosen.publish_date[:10],
        "title": chosen.title,
        "url": chosen.url,
        "kind": chosen.kind,
        "winners": chosen.winners or [],
    }


def lookup_prior(row, cfg: Config, store, session, cache: dict | None = None) -> dict:
    """查询单条公告的往年发布及中标情况，返回可存入 extra['prior'] 的字典。"""
    title = row["title"]
    purchaser = row["purchaser"]
    source = row["source"]
    if is_one_off_project(title):
        return {"status": "one_off"}
    if not unit_anchor(title, purchaser):
        return {"status": "none"}

    cur_date = parse_date(row["publish_date"]) or today_cst()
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
        extra = json.loads(r["extra"] or "{}")
        if "prior" in extra:
            continue
        prior_info = lookup_prior(r, cfg, store, session, cache)
        extra["prior"] = prior_info
        store.update_extra(r["source"], r["source_id"], extra)
        updated = True
        status = prior_info.get("status")
        if status == "found":
            w = "、".join(prior_info.get("winners") or []) or "未查到公开中标人"
            log.info("往年核查 [%s] → %s %s（%s）", r["title"][:35], prior_info["date"], prior_info["title"][:30], w)
        elif status == "one_off":
            log.info("往年核查 [%s] → 一次性工程险，跳过", r["title"][:35])
        else:
            log.info("往年核查 [%s] → 近 3 年公开渠道未见同标", r["title"][:35])
    if not updated:
        return rows
    keys = {(r["source"], r["source_id"]) for r in rows}
    since = min((r["publish_date"][:10] for r in rows if r["publish_date"]), default="1970-01-01")
    return [r for r in store.pending(since) if (r["source"], r["source_id"]) in keys]


def format_prior_text(prior: dict | None) -> str:
    """格式化成纯文本（供 CSV 导出和日志使用）。"""
    if not prior:
        return ""
    status = prior.get("status")
    if status == "one_off":
        return "一次性工程险（跳过）"
    if status == "none":
        return "近3年未见同标"
    if status == "found":
        ym = (prior.get("date") or "")[:7]
        winners = prior.get("winners") or []
        if winners:
            return f"{ym} 发过｜原中标：{'、'.join(winners)}"
        return f"{ym} 发过（未查到公开中标人）"
    return ""


__all__ = [
    "LOOKBACK_YEARS_DAYS",
    "MIN_CYCLE_GAP_DAYS",
    "Candidate",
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
    "unit_anchor",
]
