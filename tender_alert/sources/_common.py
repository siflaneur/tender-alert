"""各来源与往年核查共用的网页解码、HTML 列表解析、多子站调度及地区过滤工具。"""

from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
import contextlib
from datetime import date
from enum import StrEnum
import logging
import re
import ssl
from typing import NamedTuple
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter

from ..http import PoliteSession
from ..models import Notice

# 外地省市和大区名。不含「华东」（上海属于华东）
_REGIONS = (
    "北京|天津|重庆|河北|山西|内蒙古|辽宁|吉林|黑龙江|江苏|浙江|安徽|福建|江西|山东|河南|湖北|湖南|"
    "广东|广西|海南|四川|贵州|云南|西藏|陕西|甘肃|青海|宁夏|新疆|香港|澳门|台湾|"
    "南京|苏州|无锡|常州|南通|徐州|扬州|杭州|宁波|温州|绍兴|嘉兴|合肥|福州|厦门|南昌|济南|青岛|烟台|"
    "郑州|武汉|长沙|广州|深圳|东莞|佛山|南宁|海口|三亚|成都|贵阳|昆明|西安|兰州|西宁|银川|乌鲁木齐|"
    "哈尔滨|长春|沈阳|大连|石家庄|太原|呼和浩特|拉萨|大兴|西北|华北|东北|西南|华南|华中"
)
_BRANCH_RE = re.compile(rf"(?:{_REGIONS})(?:地区)?(?:分行|分公司|支行|基地|办事处)")
_REGION_RE = re.compile(_REGIONS)
_META_CHARSET_RE = re.compile(rb"<meta[^>]+charset\s*=\s*['\"]?\s*([a-zA-Z0-9._-]+)", re.I)


def decode_html(resp) -> str:
    """解码网页响应：响应头未声明编码时先读前 4KB 的 <meta charset> 或试 UTF-8，避免对大网页跑全文嗅探。"""
    enc = getattr(resp, "encoding", None)
    if enc and enc.lower() != "iso-8859-1":
        return resp.text
    raw = getattr(resp, "content", None)
    if isinstance(raw, (bytes, bytearray)):
        m = _META_CHARSET_RE.search(raw[:4096])
        if m:
            declared = m.group(1).decode("ascii", errors="ignore").lower()
            codec = "gb18030" if declared in ("gb2312", "gbk") else declared
            try:
                return raw.decode(codec)
            except (LookupError, UnicodeDecodeError):
                pass
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            pass
        fallback = getattr(resp, "apparent_encoding", None) or "gb18030"
        return raw.decode(fallback, errors="replace")
    resp.encoding = getattr(resp, "apparent_encoding", None) or "utf-8"
    return resp.text


def outside_shanghai(title: str) -> bool:
    """标题看起来是外地分支机构的采购。

    「天津分行」「西北分公司」这类一律算外地；否则标题带「上海」就算上海
    （上海很多路名是外地地名，如南京路、江苏路）；都没有时出现外地地名才算外地。
    """
    if _BRANCH_RE.search(title):
        return True
    if "上海" in title:
        return False
    return bool(_REGION_RE.search(title))


class LegacyTLSAdapter(HTTPAdapter):
    """有些银行、券商的服务器还在用旧式 TLS 重协商，OpenSSL 3 默认拒绝连接，这里只放开这一项。"""

    def init_poolmanager(self, *args, **kwargs):
        ctx = ssl.create_default_context()
        ctx.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4)
        kwargs["ssl_context"] = ctx
        return super().init_poolmanager(*args, **kwargs)


class RegionMode(StrEnum):
    """多子站来源的标题地区过滤策略。"""

    NONE = "none"
    REQUIRE_SHANGHAI = "require_shanghai"
    LOCAL = "local"

    @classmethod
    def coerce(cls, value: "RegionMode | bool | str") -> "RegionMode":
        if isinstance(value, cls):
            return value
        if value is True:
            return cls.REQUIRE_SHANGHAI
        if value is False:
            return cls.NONE
        return cls(str(value))

    def allows(self, title: str) -> bool:
        if self == RegionMode.REQUIRE_SHANGHAI:
            return "上海" in title
        if self == RegionMode.LOCAL:
            return not outside_shanghai(title)
        return True


_BUDGET_NUM_RE = re.compile(r"([\d.]+)(?:\s*元)?")
_COMMON_PURCHASER_RE = re.compile(
    r"(?:项目)?(?:招标人|采购人)(?:为|是|[:：])\s*([^\s。；;，,]{2,80})"
)


def format_budget(raw) -> str | None:
    """把「2500000元」或数字金额统一格式化成「250万元」/「500元」。"""
    if raw in (None, ""):
        return None
    if isinstance(raw, (int, float)):
        yuan = float(raw)
    else:
        text = str(raw).strip()
        if not text:
            return None
        m = _BUDGET_NUM_RE.fullmatch(text)
        if not m:
            return text
        try:
            yuan = float(m.group(1))
        except ValueError:
            return text
    return f"{yuan / 10000:g}万元" if yuan >= 10000 else f"{yuan:g}元"


def extract_purchaser(text: str) -> str | None:
    """从纯文本正文中提取招标人/采购人名称。"""
    m = _COMMON_PURCHASER_RE.search(text or "")
    return m.group(1).strip(" ：:，,") if m else None


def remember_seen(new_ids: Iterable[str], previous: Iterable[str], limit: int) -> list[str]:
    """合并本轮新抓到的 ID 与历史水位 ID，去重并保留最新顺序后截断至 limit。"""
    return list(dict.fromkeys([*new_ids, *previous]))[:limit]


class SubJob(NamedTuple):
    """多子站来源中的单个子站抓取任务。"""

    key: str
    label: str
    func: Callable
    args: tuple = ()


_URL_DATE_RE = re.compile(r"/(?:t)?(20\d{2})/?(\d{2})(\d{2})(?:_|/)")  # 文章地址里的发布日期：/2026/1103/ 或 /t20261118_
_DATE_RES = [
    re.compile(r"(20\d{2})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})"),
    re.compile(r"(?<!\d)(\d{1,2})\s+(20\d{2})\s*[-/.]\s*(\d{1,2})(?!\d)"),  # 同济、上财：「09 2026-11」，日在前
    re.compile(r"(?<!\d)(\d{1,2})\s*[-/.]\s*(\d{1,2})\s+(20\d{2})(?!\d)"),  # 应用技术大学：「11-09 2026」，年在后
    re.compile(r"(?<!\d)(2\d)-(\d{2})-(\d{2})(?!\d)"),  # 上海黄金交易所：「26-11-18」，两位年份
]
_TITLE_CLASS = re.compile(r"title|tit |bt ", re.I)
# 标题里要有采购招标的字样，免得把导航、新闻、制度文件当成公告
_WANT = re.compile(r"采购|招标|中标|成交|询价|比选|磋商|竞价|谈判|单一来源|遴选|征集|比价|询比|流标|废标|结果公[示告]|候选人|"
                   r"需求调查|需求公示|征求意见|邀请公告")
_SKIP = re.compile(r"办法|规定|细则|制度|指南|流程图?$|模板|值班|培训|须知|下载|操作手册|工作会|管理中心$|办公室$|通知$|的通知|调研|党支部|"
                   r"^(?:更多|首页|采购公告|招标公告|中标公告|结果公告|成交公告|采购信息|招标信息|采购意向公开?|政府采购意向公开)$")
_ROW_TAGS = ("li", "tr", "dd", "dl", "div", "p", "td")


def _find_date(text: str) -> str | None:
    for i, rx in enumerate(_DATE_RES):
        m = rx.search(text)
        if m:
            a, b, c = m.groups()
            y, mo, d = ((a, b, c), (b, c, a), (c, a, b), ("20" + a, b, c))[i]
            try:
                return date(int(y), int(mo), int(d)).isoformat()
            except ValueError:
                continue
    return None


def _extract_link_title(a) -> str:
    """链接的标题：优先 title 属性（正文常被截成「…」），整行都在链接里时取里面的标题元素。"""
    text = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
    attr = re.sub(r"\s+", " ", a.get("title") or "").strip()
    if attr and not attr.startswith(("/", "http")):  # 二工大的 title 属性里放的是网址
        return attr
    inner = a.find(class_=_TITLE_CLASS) or a.find(["h1", "h2", "h3", "h4", "h5", "em"])
    if inner is not None:
        inner_text = re.sub(r"\s+", " ", inner.get_text(" ", strip=True))
        if len(inner_text) >= 6:
            return inner_text
    titled = a.find(attrs={"title": True})  # 中烟平台：完整标题在里面某个 span 的 title 属性里
    if titled is not None and len(titled["title"].strip()) >= 6:
        return re.sub(r"\s+", " ", titled["title"]).strip()
    if _find_date(text):  # 链接里标题和日期挨在一起（中银国际：<p>标题</p><span>日期</span>），取带采购字样的那一块
        for el in a.find_all(["p", "span", "div"]):
            part = re.sub(r"\s+", " ", el.get_text(" ", strip=True))
            if len(part) >= 6 and _WANT.search(part) and not _find_date(part):
                return part
    return text


def _row_date(node, title: str, whole_row: bool = False) -> str | None:
    """在一行里找发布日期。先看短小的元素（日期一般单独放在 span/div 里，有的还拆成「日」和「年月」两块），
    免得把摘要里的截止日期、标题里的日期当成发布日期。"""
    for el in node.find_all(True):
        text = el.get_text(" ", strip=True)
        if len(text) <= 24 and text not in title:
            day = _find_date(text)
            if day:
                return day
    if whole_row:
        return None
    return _find_date(node.get_text(" ", strip=True).replace(title, " "))


def parse_list(html: str, base_url: str, stop_before: str | None = None) -> list[tuple[str, str, str]]:
    """从列表页里取出 (标题, 链接, 日期)。日期在标题链接所在的那一行里找，找不到的不要。

    给了 stop_before（YYYY-MM-DD）时，针对 SMG 这类单页几千条全历史按时间倒序排列的页面，
    连续遇到 40 条早于 stop_before 的公告就提前停下（留足余量兼容顶部少量置顶旧公告）。
    """
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style"]):
        tag.decompose()
    items: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    old_streak = 0
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("javascript", "#", "mailto")):
            continue
        title = _extract_link_title(a)
        if not 6 <= len(title) <= 150 or not _WANT.search(title) or _SKIP.search(title):
            continue
        day = _row_date(a, title, whole_row=True)  # 有的网站整行都包在链接里
        node = a
        for _ in range(4):  # 否则往上找「这一行」：最近的、文字不长、里面有日期的容器
            if day:
                break
            node = node.parent
            if node is None or node.name in ("body", "html"):
                break
            if node.name not in _ROW_TAGS:
                continue
            if len(node.get_text(" ", strip=True)) > len(title) + 120:
                break
            if len({x["href"] for x in node.find_all("a", href=True)}) > 2:
                break  # 已经是好几条公告的共同容器了，里面的日期不属于这一条
            day = _row_date(node, title)
        url = urljoin(base_url, href)
        if not day:  # 行里没有带年份的日期（海事大学只写「11月03日」）：用文章地址里的日期
            m = _URL_DATE_RE.search(url)
            day = _find_date("-".join(m.groups())) if m else None
        if day and url not in seen:
            seen.add(url)
            items.append((title, url, day))
            if stop_before:
                old_streak = old_streak + 1 if day[:10] < stop_before else 0
                if old_streak >= 40:
                    break
    return items


def sub_source_id(key: str, url: str) -> str:
    parts = urlsplit(url)
    return f"{key}:{parts.path}{'?' + parts.query if parts.query else ''}"


SUB_SOURCE_WORKERS = 5


def run_sub_sources(source: str, session, jobs: list[SubJob] | list[tuple], since: date,
                    logger: logging.Logger, unit_noun: str = "个单位") -> list[Notice]:
    """执行多子站来源（edu / orgs）的任务，独立记录子健康状态并在失败达 1/3 时整体报错。

    实网抓取且非录制模式时按独立子站线程并发（共享 PoliteSession 的按域名限速器）；
    测试 FakeSession/ReplaySession 或 --record 模式保持顺序执行以确保回放确定性。
    """
    concurrent = (
        isinstance(session, PoliteSession)
        and getattr(session, "recorder", None) is None
        and len(jobs) > 1
    )

    def _run_one(job: tuple):
        sub_key, label, func, args = job
        ctx = session.fork() if concurrent else contextlib.nullcontext(session)
        with ctx as worker:
            try:
                return sub_key, label, func(worker, *args), None
            except Exception as e:
                return sub_key, label, None, e

    if concurrent:
        with ThreadPoolExecutor(max_workers=min(SUB_SOURCE_WORKERS, len(jobs))) as pool:
            results = list(pool.map(_run_one, jobs))
    else:
        results = [_run_one(job) for job in jobs]

    found: dict[str, Notice] = {}
    failed: list[str] = []
    sub_health: dict[str, tuple[str, str | None]] = {}
    since_str = since.isoformat()
    for sub_key, label, batch, err_obj in results:
        if err_obj is not None:
            err = f"{type(err_obj).__name__}: {str(err_obj)[:200]}"
            logger.warning("%s 抓取失败：%s", label, err[:140])
            failed.append(label)
            sub_health[f"{source}:{sub_key}"] = (label, err)
            continue
        sub_health[f"{source}:{sub_key}"] = (label, None)
        for n in batch:
            if n.publish_date[:10] >= since_str:
                found.setdefault(n.source_id, n)
    if len(failed) * 3 >= len(jobs):
        raise RuntimeError(f"{len(jobs)} {unit_noun}里有 {len(failed)} 个抓取失败：{'、'.join(failed[:8])}")
    session.sub_health = sub_health
    return list(found.values())
