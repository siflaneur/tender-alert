"""往年历史公告采集器：本地数据库 + 各公开招标来源渠道。"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
import logging
import time

from ..config import Config
from ..http import set_host_interval
from ..models import classify_kind
from ..sources import airport, ccgp, ceair, gtht, orgs, shggzy, sse, zfcg_sh
from ..sources._common import decode_html, parse_list
from .matching import is_same_project, parse_date, search_keywords, unit_anchor
from .winners import extract_winners

log = logging.getLogger(__name__)


@dataclass
class Candidate:
    publish_date: str  # YYYY-MM-DD
    title: str
    url: str
    kind: str  # tender / result / other
    purchaser: str | None = None
    winners: list[str] | None = None
    detail_fetcher: object = None  # 选中后才按需请求一次详情页取中标人，节省请求


def _fetch_html_winners(session, url: str, purchaser: str | None) -> list[str]:
    resp = session.get(url)
    resp.raise_for_status()
    return extract_winners(decode_html(resp), None, purchaser)


def collect_local(store, cur_title: str, cur_purchaser: str | None, cur_date: date, since_3y: date,
                  cfg: Config, cache: dict | None = None) -> list[Candidate]:
    if cache is not None:
        if "_local_rows" not in cache:
            cache["_local_rows"] = store.history_insurance_rows("1900-01-01", "9999-12-31")
        rows = cache["_local_rows"]
    else:
        rows = store.history_insurance_rows(since_3y.isoformat(), cur_date.isoformat())
    out: list[Candidate] = []
    for row in rows:
        d = parse_date(row["publish_date"])
        if not d or d < since_3y or d > cur_date:
            continue
        if not is_same_project(cur_title, cur_purchaser, cur_date, row["title"], row["purchaser"], d, cfg):
            continue
        kind = row["kind"] if row["kind"] != "other" else classify_kind(row["notice_type"], row["title"])
        out.append(Candidate(
            publish_date=d.isoformat(),
            title=row["title"],
            url=row["url"],
            kind=kind,
            purchaser=row["purchaser"],
        ))
    return out


def collect_zfcg(session, cur_title: str, cur_purchaser: str | None, cur_date: date, since_3y: date, cfg: Config) -> list[Candidate]:
    kws = search_keywords(cur_title, cur_purchaser)
    if not kws:
        return []
    out: list[Candidate] = []
    seen: set[str] = set()
    # 先查结果与合同（能直接拿到中标公司），没命中再查往年采购公告
    result_codes = [("ZcyAnnouncement4", "result"), ("77-298537", "result"), ("ZcyAnnouncement5", "result")]
    tender_codes = [("ZcyAnnouncement2", "tender"), ("ZcyAnnouncement1", "tender"), ("77-987173", "tender")]

    for kw in kws:
        for code, kind in result_codes:
            for rec in zfcg_sh.search_records(session, code, kw, True, since_3y):
                aid = rec.get("articleId") or ""
                if aid in seen:
                    continue
                n = zfcg_sh.to_notice(rec, code)
                d = parse_date(n.publish_date)
                if not d or not is_same_project(cur_title, cur_purchaser, cur_date, n.title, n.purchaser, d, cfg):
                    continue
                seen.add(aid)
                winners = extract_winners(rec.get("content") or "", rec.get("supplierName"), n.purchaser or cur_purchaser)
                out.append(Candidate(d.isoformat(), n.title, n.url, kind, n.purchaser, winners))
        if any(c.winners for c in out):
            return out

    # 有些公告标题只写「2027年社会综合保险」，单位名只在采购人字段里：用「采购人 + 保险」做一次全文检索兜底
    u = unit_anchor(cur_title, cur_purchaser)
    if u:
        buyer_q = f"{u} 保险"
        for rec in zfcg_sh.search_records(session, "ZcyAnnouncement4", buyer_q, False, since_3y):
            aid = rec.get("articleId") or ""
            if aid in seen:
                continue
            n = zfcg_sh.to_notice(rec, "ZcyAnnouncement4")
            d = parse_date(n.publish_date)
            if not d or not is_same_project(cur_title, cur_purchaser, cur_date, n.title, n.purchaser, d, cfg):
                continue
            seen.add(aid)
            winners = extract_winners(rec.get("content") or "", rec.get("supplierName"), n.purchaser or cur_purchaser)
            out.append(Candidate(d.isoformat(), n.title, n.url, "result", n.purchaser, winners))
        if any(c.winners for c in out):
            return out

    for kw in kws[:1]:
        for code, kind in tender_codes:
            for rec in zfcg_sh.search_records(session, code, kw, True, since_3y):
                aid = rec.get("articleId") or ""
                if aid in seen:
                    continue
                n = zfcg_sh.to_notice(rec, code)
                d = parse_date(n.publish_date)
                if not d or not is_same_project(cur_title, cur_purchaser, cur_date, n.title, n.purchaser, d, cfg):
                    continue
                seen.add(aid)
                # 单一来源公示正文里常有「拟定唯一供应商」
                winners = extract_winners(rec.get("content") or "", rec.get("supplierName"), n.purchaser or cur_purchaser) if code == "ZcyAnnouncement1" else []
                out.append(Candidate(d.isoformat(), n.title, n.url, kind, n.purchaser, winners))
        if out:
            break
    return out


def collect_shggzy(session, cur_title: str, cur_purchaser: str | None, cur_date: date, since_3y: date, cfg: Config) -> list[Candidate]:
    kws = search_keywords(cur_title, cur_purchaser)
    if not kws:
        return []
    out: list[Candidate] = []
    for kw in kws:
        res = shggzy.query_records(session, [kw], since_3y, 0)
        for rec in res.get("records") or []:
            n = shggzy.to_notice(rec)
            d = parse_date(n.publish_date)
            if not d or not is_same_project(cur_title, cur_purchaser, cur_date, n.title, n.purchaser, d, cfg):
                continue
            kind = n.kind if n.kind != "other" else classify_kind(n.notice_type, n.title)
            winners = extract_winners(rec.get("content") or "", None, n.purchaser or cur_purchaser) if kind == "result" else []
            out.append(Candidate(d.isoformat(), n.title, n.url, kind, n.purchaser, winners))
        if out:
            break
    return out


def collect_unionpay(session, cur_title: str, cur_purchaser: str | None, cur_date: date, since_3y: date, cfg: Config) -> list[Candidate]:
    url = "https://supplier.unionpay.com/jcepp-esp/notice/queryNewNoticePageList"
    resp = session.get(url, params={
        "searchType": "01",
        "title": "保险",
        "sendTimeMin": f"{since_3y.isoformat()} 00:00:00",
        "sendTimeMax": f"{cur_date.isoformat()} 23:59:59",
    })
    resp.raise_for_status()
    out: list[Candidate] = []
    for title, item_url, day_str in parse_list(decode_html(resp), resp.url):
        d = parse_date(day_str)
        if not d or not is_same_project(cur_title, cur_purchaser or "中国银联", cur_date, title, "中国银联", d, cfg):
            continue
        kind = classify_kind(None, title)
        fetcher = (lambda u=item_url: _fetch_html_winners(session, u, "中国银联")) if kind == "result" else None
        out.append(Candidate(d.isoformat(), title, item_url, kind, "中国银联", detail_fetcher=fetcher))
    return out


def collect_smg(session, cur_title: str, cur_purchaser: str | None, cur_date: date, since_3y: date, cfg: Config, cache: dict) -> list[Candidate]:
    list_url = "https://caigou.smg.cn/review/ann/index.html"
    if "smg_items" not in cache:
        resp = session.get(list_url)
        resp.raise_for_status()
        cache["smg_items"] = parse_list(decode_html(resp), list_url, stop_before=since_3y.isoformat())
    out: list[Candidate] = []
    for title, item_url, day_str in cache["smg_items"]:
        d = parse_date(day_str)
        if not d or d < since_3y:
            continue
        if not is_same_project(cur_title, cur_purchaser, cur_date, title, "上海广播电视台（SMG）", d, cfg):
            continue
        kind = classify_kind(None, title)
        fetcher = (lambda u=item_url: _fetch_html_winners(session, u, cur_purchaser)) if kind == "result" else None
        out.append(Candidate(d.isoformat(), title, item_url, kind, "上海广播电视台（SMG）", detail_fetcher=fetcher))
    return out


def collect_sitc(session, cur_title: str, cur_purchaser: str | None, cur_date: date, since_3y: date, cfg: Config) -> list[Candidate]:
    kws = search_keywords(cur_title, None)
    if not kws:
        return []
    out: list[Candidate] = []
    for kw in kws[:1]:
        for type_no, template_id, default_kind in reversed(orgs.SITC_TYPES):  # 先查结果公告(type=3)
            url = f"{orgs.SITC_API}?method=getNotice&type={type_no}&templateId={template_id}&showNotice=all&seacrhVal={kw}"
            resp = session.post(url, headers={"Referer": orgs.SITC_PAGE})
            resp.raise_for_status()
            for rec in (resp.json().get("data") or []):
                title = (rec.get("fdSubject") or "").strip()
                fd_id = str(rec.get("fdId") or "").strip()
                d = parse_date(rec.get("publishTime") or rec.get("time"))
                if not title or not fd_id or not d or d < since_3y:
                    continue
                if not is_same_project(cur_title, cur_purchaser, cur_date, title, None, d, cfg):
                    continue
                kind = "result" if default_kind == "result" else classify_kind(None, title)
                detail_url = f"{orgs.SITC_API}?method=view&fdId={fd_id}"
                fetcher = (lambda u=detail_url: _fetch_html_winners(session, u, cur_purchaser)) if kind == "result" else None
                out.append(Candidate(d.isoformat(), title, detail_url, kind, None, detail_fetcher=fetcher))
    return out


@dataclass(frozen=True, slots=True)
class SpecificCollectorSpec:
    """来源专属往年采集器的注册规则：支持按 source key 或正文/单位关键词匹配触发。"""

    name: str
    collector: Callable[..., list[Candidate]]
    sources: frozenset[str] = frozenset()
    keywords: tuple[str, ...] = ()
    exclude_keywords: tuple[str, ...] = ()

    def matches(self, source: str, scope: str) -> bool:
        if source and source in self.sources:
            return True
        if not self.keywords or not any(k in scope for k in self.keywords):
            return False
        return not any(ex in scope for ex in self.exclude_keywords)


def _collect_ceair(session, _source: str, cur_title: str, cur_purchaser: str | None, cur_date: date,
                   since_3y: date, cfg: Config, _cache: dict) -> list[Candidate]:
    set_host_interval(session, ceair.BASE, ceair.MIN_INTERVAL)
    out: list[Candidate] = []
    for kw in search_keywords(cur_title, None)[:1]:
        for rec in ceair.search_records(session, kw, since_3y, page_size=50, max_pages=1):
            title = (rec.get("title") or "").strip()
            d = parse_date(rec.get("publishTime"))
            if d and is_same_project(cur_title, cur_purchaser, cur_date, title, "东方航空", d, cfg):
                kind = classify_kind(None, title)
                out.append(Candidate(d.isoformat(), title, ceair.notice_url(rec["id"]), kind, "东方航空"))
    return out


def _collect_airport(session, _source: str, cur_title: str, cur_purchaser: str | None, cur_date: date,
                     since_3y: date, cfg: Config, cache: dict) -> list[Candidate]:
    if not cache.get("airport_warmed"):
        airport.warm_up(session)
        cache["airport_warmed"] = True
    out: list[Candidate] = []
    for kw in search_keywords(cur_title, None)[:1]:
        for rec in airport.search_records(session, kw, since_3y):
            n = airport.to_notice(rec)
            d = parse_date(n.publish_date)
            if d and is_same_project(cur_title, cur_purchaser, cur_date, n.title, None, d, cfg):
                out.append(Candidate(d.isoformat(), n.title, n.url, classify_kind(None, n.title)))
    return out


def _collect_gtht(session, _source: str, cur_title: str, cur_purchaser: str | None, cur_date: date,
                  since_3y: date, cfg: Config, _cache: dict) -> list[Candidate]:
    gtht.prepare_session(session)
    out: list[Candidate] = []
    for flag, kind in (("02", "result"), ("01", "tender")):
        for rec in gtht.search_records(session, flag, since_3y, "险"):
            n = gtht.to_notice(rec, flag)
            d = parse_date(n.publish_date)
            if d and is_same_project(cur_title, cur_purchaser, cur_date, n.title, n.purchaser, d, cfg):
                out.append(Candidate(d.isoformat(), n.title, n.url, kind, n.purchaser))
    return out


def _collect_sse(session, _source: str, cur_title: str, cur_purchaser: str | None, cur_date: date,
                 since_3y: date, cfg: Config, cache: dict) -> list[Candidate]:
    if "sse_notices" not in cache:
        sse_all = []
        for idx in range(6):
            page_url = sse.LIST_URL if idx == 0 else f"{sse.LIST_URL}s_list_{idx}.shtml"
            resp = session.get(page_url)
            if resp.status_code == 404:
                break
            resp.raise_for_status()
            resp.encoding = "utf-8"
            sse_all.extend(sse.parse_notices(resp.text))
        cache["sse_notices"] = sse_all
    out: list[Candidate] = []
    for n in cache["sse_notices"]:
        d = parse_date(n.publish_date)
        if d and d >= since_3y and is_same_project(cur_title, cur_purchaser, cur_date, n.title, "上海证券交易所", d, cfg):
            out.append(Candidate(d.isoformat(), n.title, n.url, classify_kind(None, n.title), "上海证券交易所"))
    return out


SPECIFIC_COLLECTORS: list[SpecificCollectorSpec] = [
    SpecificCollectorSpec(
        name="unionpay",
        keywords=("银联",),
        exclude_keywords=("银联商务",),
        collector=lambda session, _src, t, p, d, s3, cfg, _cache: collect_unionpay(session, t, p, d, s3, cfg),
    ),
    SpecificCollectorSpec(
        name="smg",
        keywords=("SMG", "广播电视台", "文广", "东方希杰"),
        collector=lambda session, _src, t, p, d, s3, cfg, cache: collect_smg(session, t, p, d, s3, cfg, cache),
    ),
    SpecificCollectorSpec(
        name="ceair",
        sources=frozenset({"ceair"}),
        keywords=("东航", "东方航空"),
        collector=_collect_ceair,
    ),
    SpecificCollectorSpec(
        name="airport",
        sources=frozenset({"airport"}),
        keywords=("机场",),
        collector=_collect_airport,
    ),
    SpecificCollectorSpec(
        name="gtht",
        sources=frozenset({"gtht"}),
        keywords=("国泰海通", "国泰君安", "海通证券"),
        collector=_collect_gtht,
    ),
    SpecificCollectorSpec(
        name="sse",
        sources=frozenset({"sse"}),
        keywords=("证券交易所", "上交所"),
        collector=_collect_sse,
    ),
]


def register_specific_collector(spec: SpecificCollectorSpec) -> None:
    """注册（或按 name 覆盖）来源专属往年核查采集器，方便后续扩展新机构。"""
    for idx, existing in enumerate(SPECIFIC_COLLECTORS):
        if existing.name == spec.name:
            SPECIFIC_COLLECTORS[idx] = spec
            return
    SPECIFIC_COLLECTORS.append(spec)


def collect_source_specific(session, source: str, cur_title: str, cur_purchaser: str | None, cur_date: date, since_3y: date, cfg: Config, cache: dict) -> list[Candidate]:
    scope = f"{cur_title} {cur_purchaser or ''}"
    out: list[Candidate] = []
    for spec in SPECIFIC_COLLECTORS:
        if spec.matches(source, scope):
            out.extend(spec.collector(session, source, cur_title, cur_purchaser, cur_date, since_3y, cfg, cache))
    return out


def collect_ccgp(session, cur_title: str, cur_purchaser: str | None, cur_date: date, since_3y: date, cfg: Config, cache: dict) -> list[Candidate]:
    """在沪中央单位（消防、航道局、浦东干部学院等）只发中国政府采购网：仅在政采上海站未命中时低频补查 1 次。"""
    if cache.get("ccgp_rate_limited"):
        return []
    u = unit_anchor(cur_title, cur_purchaser)
    kws = search_keywords(cur_title, cur_purchaser)
    kw = f"{u} 保险" if u else (kws[0] if kws else "")
    if not kw:
        return []
    set_host_interval(session, ccgp.HOME, 5.0)
    set_host_interval(session, ccgp.SEARCH_URL, 5.0)
    if not cache.get("ccgp_warmed"):
        ccgp.warm_up(session)
        time.sleep(3.0)
        cache["ccgp_warmed"] = True
    try:
        rows = ccgp.search_notices(session, kw, "0", since_3y, max_pages=1)
    except ccgp.RateLimited as e:
        log.warning("中国政府采购网往年检索被限流，本轮后续跳过：%s", e)
        cache["ccgp_rate_limited"] = True
        return []
    out: list[Candidate] = []
    for n in rows:
        d = parse_date(n.publish_date)
        if not d or not is_same_project(cur_title, cur_purchaser, cur_date, n.title, n.purchaser, d, cfg):
            continue
        kind = classify_kind(n.notice_type, n.title)
        fetcher = (lambda url=n.url, p=n.purchaser or cur_purchaser: _fetch_html_winners(session, url, p)) if kind == "result" else None
        out.append(Candidate(d.isoformat(), n.title, n.url, kind, n.purchaser, detail_fetcher=fetcher))
    return out
