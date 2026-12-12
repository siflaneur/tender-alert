"""上海高校的采购/招标公告（各校采购与招标管理部门的网站）。

高校达到政府采购限额的项目已经在上海政府采购网、中国政府采购网里；这里补的是只发在学校自己网站上的
校内采购（竞价、询价、比选、校内招标等）。保险类很少，主要给全量存档用。

一校一个网站，但绝大多数是同一类静态列表页（苏迪 WebPlus 的 list.htm、博达的 info/…htm 等）：
一行一条，有标题链接和日期。所以这里用一个通用解析器 parse_list，学校只在 SCHOOLS 里登记
「名称 + 列表页地址」。每次每个地址只取第一页：一天三次运行，足够跟上学校的发布量。

上海交大、上海工程技术大学用的是同一套「数字化采购平台」（思必得 sfw_cms），列表由公开的 JSON 接口加载，
见 PLATFORM_SCHOOLS 和 fetch_platform。

单个学校失败（网站临时打不开、改版）只记警告，不影响其他学校；失败的学校达到三分之一才整体报错。
接不了的学校（列表靠接口加载、要登录等）见 HANDOFF.md。
"""

from datetime import date
import logging
import re
from typing import NamedTuple

from ..config import Config
from ..models import Notice, classify_kind
from ._common import SubJob, decode_html, parse_list, run_sub_sources, sub_source_id

NAME = "上海高校·采购招标公告"
REGION_SCOPED = True  # 都是上海的学校

log = logging.getLogger(__name__)

class SchoolSite(NamedTuple):
    key: str
    name: str
    urls: list[str]


class PlatformSchoolSite(NamedTuple):
    key: str
    name: str
    base: str
    page_qs: str
    queries: list[list[tuple[str, str]]]


# key 用在 source_id 里，定了就不要改，否则会重复存档。
SCHOOLS: list[SchoolSite] = [
    SchoolSite("fudan", "复旦大学", ["https://czzx.fudan.edu.cn/"]),  # 首页汇总了各栏目的最新公告
    SchoolSite("tongji", "同济大学", ["https://czb.tongji.edu.cn/sggl/cgw/index.jsp"]),
    SchoolSite("ecnu", "华东师范大学", ["https://cgxx.ecnu.edu.cn/cggghw/index.chtml", "https://cgxx.ecnu.edu.cn/jggghw/index.chtml"]),
    SchoolSite("ecust", "华东理工大学", ["https://czzx.ecust.edu.cn/"]),
    SchoolSite("dhu", "东华大学", ["https://ztb.dhu.edu.cn/"]),
    SchoolSite("sufe", "上海财经大学", ["https://zhaobiao.sufe.edu.cn/20281/list.htm", "https://zhaobiao.sufe.edu.cn/20282/list.htm"]),
    SchoolSite("shisu", "上海外国语大学", ["https://osaa.shisu.edu.cn/662/list.htm"]),
    SchoolSite("shanghaitech", "上海科技大学", ["https://www.shanghaitech.edu.cn/1428/list.htm", "https://www.shanghaitech.edu.cn/1526/list.htm"]),
    SchoolSite("shnu", "上海师范大学", ["https://zcc.shnu.edu.cn/23119/list.htm"]),
    SchoolSite("shu", "上海大学", ["https://bidding.shu.edu.cn/sy/xtgg_index.jsp"]),
    SchoolSite("shou", "上海海洋大学", ["https://ztb.shou.edu.cn/9350/list.htm"]),
    SchoolSite("shutcm", "上海中医药大学", ["https://www.shutcm.edu.cn/249/list.htm"]),
    SchoolSite("ecupl", "华东政法大学", ["https://xxgk.ecupl.edu.cn/cgztb/list.htm"]),
    SchoolSite("suibe", "上海对外经贸大学", ["https://www.suibe.edu.cn/zhtb/zbgg/list.htm"]),
    SchoolSite("shiep", "上海电力大学", ["https://sysyzcglc.shiep.edu.cn/313/list.htm"]),
    SchoolSite("sit", "上海应用技术大学", ["https://czb.sit.edu.cn/cggg.htm"]),
    SchoolSite("sspu", "上海第二工业大学", ["https://zc.sspu.edu.cn/1310/list.htm"]),
    SchoolSite("sdju", "上海电机学院", ["https://zbb.sdju.edu.cn/"]),
    SchoolSite("shupl", "上海政法学院", ["https://www.shupl.edu.cn/sbc/cggl/list.htm", "https://xxgk.shupl.edu.cn/wsgs_3881/list.htm"]),
    SchoolSite("shcmusic", "上海音乐学院", ["https://www.shcmusic.edu.cn/1526/list.htm"]),
    SchoolSite("sta", "上海戏剧学院", ["https://zt.sta.edu.cn/4563/list.htm", "https://zt.sta.edu.cn/4564/list.htm"]),
    SchoolSite("sumhs", "上海健康医学院", ["https://www.sumhs.edu.cn/11321/list.htm"]),
    SchoolSite("sbs", "上海商学院", ["https://zcc.sbs.edu.cn/gg/index.htm"]),
    SchoolSite("shcc", "上海海关学院", ["https://czc.shcc.edu.cn/371/list.htm", "https://hbc.shcc.edu.cn/cggg/list.htm"]),
    SchoolSite("sppc", "上海出版印刷高等专科学校", ["https://www.sppc.edu.cn/zbgg/list.htm"]),
    SchoolSite("sitsh", "上海旅游高等专科学校", ["https://www.sitsh.edu.cn/zbgg_500/list.htm"]),
    # 海事大学一个栏目一个列表：招标公告、比选公告、单一来源公示、中标结果公示、更正公告。行里只写「11月03日」，年份从链接里取
    SchoolSite("shmtu", "上海海事大学", [f"https://info.shmtu.edu.cn/{n}/list.htm" for n in (12378, 12379, 12380, 12381, 12382)]),
]

# 用「数字化采购平台」的学校：先正常打开列表页，再调它的列表接口；条件照抄网页上各栏目自己发的参数。
PLATFORM_SCHOOLS: list[PlatformSchoolSite] = [
    PlatformSchoolSite("sjtu", "上海交通大学", "https://pboffice.sjtu.edu.cn", "page=cms.psms.gglist&typeDetail=XQ&cate=103249", [
        [("type", "ZCXQ"), ("type", "YQXQ"), ("type", "BYXQ"), ("type", "CSXQ"), ("categoryId", "103249"), ("ggType", "XQ")],  # 采购公告
        [("type", "ZCGG"), ("type", "ZCGS"), ("type", "FBGG"), ("type", "BGGG"), ("categoryId", "103250"), ("ggType", "GG")],  # 成交公告
    ]),
    PlatformSchoolSite("sues", "上海工程技术大学", "https://qlcdzhcg.sues.edu.cn", "page=cms.psms.gglist&typeDetail=XQ&orgType=A", [[]]),  # 不带条件就是全部
]
PLATFORM_LIMIT = 50
# 平台的公告类型代码：标题看不出类型时用
_PLATFORM_KINDS = {"ZCGS": "tender", "BGGG": "correction", "ZCGG": "result", "FBGG": "result", "YXGK": "intent"}
_OPS_RE = re.compile(r'ops_uuid\s*=\s*"([0-9a-f]+)"')
def fetch_school(session, key: str, school: str, urls: list[str], stop_before: str | None = None) -> list[Notice]:
    notices = []
    for list_url in urls:
        resp = session.get(list_url)
        resp.raise_for_status()
        for title, url, day in parse_list(decode_html(resp), list_url, stop_before=stop_before):
            notices.append(Notice(
                source="edu", source_id=sub_source_id(key, url), title=title, url=url, publish_date=day,
                purchaser=school, region="上海", kind="other",  # 主流程按标题归类
            ))
    if not notices:
        raise RuntimeError(f"{school}的公告列表一条也没解析出来，可能是网站改版了")
    return notices


def fetch_platform(session, key: str, school: str, base: str, page_qs: str,
                   queries: list[list[tuple[str, str]]]) -> list[Notice]:
    """「数字化采购平台」的学校：打开列表页（拿会话和页面里的 ops_uuid 参数），再调公开的列表接口。"""
    endpoint = base + "/sfw_cms/e"
    page_url = f"{endpoint}?{page_qs}"
    page = session.get(page_url)
    page.raise_for_status()
    ops = _OPS_RE.search(page.text)
    notices = []
    for extra in queries:
        data = [("window_", "json"), ("start", "1"), ("limit", str(PLATFORM_LIMIT)), ("filter", ""),
                ("sort", "beginTime desc"), *extra, ("keywords", "")]
        if ops:
            data.append(("ops_uuid", ops.group(1)))
        data += [("request_method_", "ajax"), ("browser_", "notmsie"), ("page", "cms.psms.publish.query")]
        resp = session.post(endpoint, data=data, headers={"X-Requested-With": "XMLHttpRequest", "Referer": page_url})
        resp.raise_for_status()
        try:
            rows = resp.json()["resultset"] or []
        except (ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(f"{school}采购平台的列表接口返回格式变了") from exc
        for row in rows:
            title = re.sub(r"\s+", " ", row.get("subject") or "").strip()
            nid = row.get("id")
            day = (row.get("syncTime") or row.get("beginTime") or "")[:16]
            if not title or not nid or not day:
                continue
            if row.get("url"):
                url = row["url"]
            elif row.get("syncId"):
                url = f"{base}/provider/#/publish/{row['syncId']}"  # 网页上点标题打开的就是这个地址
            else:
                url = page_url
            kind = classify_kind(None, title)
            if kind == "other":  # 标题看不出来再看平台的类型代码（…XQ 是各种采购需求公告）
                code = row.get("type") or ""
                kind = _PLATFORM_KINDS.get(code, "tender" if code.endswith("XQ") else "other")
            notices.append(Notice(
                source="edu", source_id=f"{key}:{nid}", title=title, url=url, publish_date=day,
                purchaser=school, notice_type=row.get("shopTypeName") or None, region="上海", kind=kind,
                extra={"deadline": (row.get("endTime") or "")[:16] or None},
            ))
    if not notices:
        raise RuntimeError(f"{school}采购平台一条公告也没返回，可能是接口参数变了")
    return notices


def sub_name(sub_key: str) -> str | None:
    for key, school, _ in SCHOOLS:
        if key == sub_key:
            return school
    for row in PLATFORM_SCHOOLS:
        if row[0] == sub_key:
            return row[1]
    return None


def fetch(session, cfg: Config, since: date) -> list[Notice]:
    jobs = [SubJob(key, school, fetch_school, (key, school, urls, since.isoformat())) for key, school, urls in SCHOOLS]
    jobs += [SubJob(row[0], row[1], fetch_platform, row) for row in PLATFORM_SCHOOLS]
    return run_sub_sources("edu", session, jobs, since, log, unit_noun="所高校")
