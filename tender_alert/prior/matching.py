"""往年同项目匹配规则：一次性工程险识别、保障年度提取、险种分桶与采购单位锚定。"""

import re
from datetime import date

from ..config import Config

LOOKBACK_YEARS_DAYS = 365 * 3 + 180  # 近 3 年半，覆盖「2024-2026 → 2027-2029」这类三年期保单
MIN_CYCLE_GAP_DAYS = 150  # 标题没写保障年度时，至少相隔约 5 个月才算上一轮（排除同轮重招/更正）

# 一次性工程类/单次活动运输类保险：不按年度续保，跳过往年同标查询
_ONE_OFF_RE = re.compile(
    r"潜在缺陷保?险|工程质量保?险|(?:建筑|安装|建安|建设)?工程一切险|建安一切险|"
    r"建筑工程险|安装工程险|建工险|建工意外险|施工人员.*意外|建筑施工.*意外|"
    r"借展.*运输保?险|展览.*往返运输及保险"
)

# 险种分桶：同一采购单位买车险和买补充医疗不是同一个标，分桶必须相容
_BUCKETS: list[tuple[str, re.Pattern]] = [
    ("auto", re.compile(r"车险|车辆.*险|机动车.*险|公务用车.*险")),
    ("medical_life", re.compile(
        r"补充医疗|医疗保障|医疗补助|团体医疗|商业医疗|团体意外|人身意外|"
        r"员工团体保险|员工商业保险|员工人身保险|职工商业保险|综合福利保险|老年人.*意外|失独|住院.*保险"
    )),
    ("liability_pub", re.compile(r"公众责任")),
    ("liability_emp", re.compile(r"雇主责任|雇主险")),
    ("liability_do", re.compile(r"董监高|董事.*责任|董责险")),
    ("liability_med", re.compile(r"医疗.*责任|医责险")),
    ("liability_safe", re.compile(r"安责险|安全生产责任")),
    ("liability_other", re.compile(r"维修人责任|物流责任|校方责任")),
    ("property", re.compile(r"财产险|财产保险|财产一切险|企财险|抵押物保险|机损险|机器损坏|运营线路保险")),
    ("vessel", re.compile(r"船舶保险|船舶险")),
    ("community", re.compile(r"社区.*保险|社会综合保险|公共管理.*保险|阳光综合险|残疾人综合保险|为老服务.*保险")),
]
# 街镇社区保险常在「社区公共管理综合保险」与「社区管理公众责任保险」之间换叫法，视为相容险种
_COMPATIBLE_BUCKETS = {("community", "liability_pub"), ("liability_pub", "community")}

_YEAR_SPAN_RE = re.compile(r"(?<!\d)(20\d{2})\s*[-—–~至/]\s*(20\d{2})\s*年?度?")
_SHORT_SPAN_RE = re.compile(r"(?<!\d)(2\d)\s*[-—–~至/]\s*(2\d)\s*年")
_SINGLE_YEAR_RE = re.compile(r"(?<!\d)(20\d{2})\s*年?度")
_YEAR_NIAN_RE = re.compile(r"(?<!\d)(20\d{2})\s*年")

_PREFIX_CLEAN_RE = re.compile(
    r"^(?:【[^】]{1,20}】|\[[^\]]{1,20}\]|供应商征集公告[（(]|关于)+"
)
_NOISE_RE = re.compile(
    r"(?:20\d{2}\s*[-—–~至/]\s*20\d{2}\s*年?度?|2\d\s*[-—–~至/]\s*2\d\s*年|20\d{2}\s*年?度?|"
    r"[（(【\[][^）)】\]]*(?:二次|第二次|第三次|重新|重招|更正|变更|延期|终止|流标|废标|失败|包件|标包|第\d+号标)[^）)】\]]*[）)】\]]|"
    r"标包[一二三四1-9][、，,]?)"
)
_TAIL_CLEAN_RE = re.compile(
    r"(?:的?(?:公开|邀请)?(?:招标|采购|竞争性磋商|竞争性谈判|询价|比选|询比|竞价|单一来源|征集|遴选|"
    r"中标|成交|中选|入围|候选人|结果|更正|变更|澄清|延期|终止|废标|流标|失败|合同|验收|方式|信息)*"
    r"(?:项目|服务|产品及服务|供应商|公告|公示|文件)+|[）)]|[-—_]+)+$"
)
_GENERIC_CORE_RE = re.compile(
    r"^(?:上海市?)?(?:车辆|机动车|公务用车|员工|职工|团体|商业|补充医疗|医疗保障|医疗补助|团体医疗|"
    r"医疗责任|医责|公众责任|雇主责任|雇主|董监高责任|董监高|董事及高级管理人员责任|董责|"
    r"安全生产责任|安责|校方责任|物流责任|维修人责任|人身意外|团体意外|意外伤害|意外|"
    r"财产一切|财产综合|财产|企财|机器损坏|机损|船舶|综合福利|社会综合|社区公共管理|社区管理|"
    r"社区|街道社区|综合|责任|保险|车险|意外险|责任险|财产险|一切险|综合险|医责险|安责险|董责险|"
    r"雇主险|团意险|企财险|机损险|船舶险|服务|采购|管理|年度|项目|及|与|和|的)+$"
)

# 从标题中识别下属子公司/具体机构名，避免同集团不同子公司互相串标，也用于无采购人字段时锚定单位
_SUB_ORG_RE = re.compile(
    r"([一-龥]{2,18}?(?:物业管理|物业|实业|维护保障|维保|数据|技术|信息|物流|市政管理|磁浮交通|"
    r"东方希杰|联合发展|地铁集团|申通地铁|集团|银行(?:上海)?分行|银行|证券|信托|"
    r"社区卫生服务中心|卫生服务中心|医院|学院|大学|学校|中学|小学|幼儿园|研究院|研究所|"
    r"博物馆|图书馆|支队|总队|管理局|航道局|委员会|残联|残疾人联合会|福利院)"
    r"(?:股份)?(?:有限)?(?:责任)?(?:公司)?)"
)
_DISTRICT_RE = re.compile(
    r"(浦东新区|黄浦区|徐汇区|长宁区|静安区|普陀区|虹口区|杨浦区|闵行区|宝山区|嘉定区|金山区|松江区|青浦区|奉贤区|崇明区)"
)
_INDEPENDENT_UNIT_RE = re.compile(
    r"(?:医院|卫生服务中心|大学|学院|学校|中学|小学|幼儿园|公司|集团|银行|分行|证券|信托|研究所|研究院|镇|街道)$"
)
_TITLE_ORG_NOISE_RE = re.compile(r"保险|车险|意外险|责任险|财产险|综合险|一切险|医疗责任|补充医疗|招标|采购|承保")


def is_one_off_project(title: str) -> bool:
    """是否为一次性工程类或单次展览运输类保险。"""
    return bool(_ONE_OFF_RE.search(title or ""))


def coverage_years(title: str) -> tuple[int, int] | None:
    """提取标题里的保障年度，如「2027-2029年度」→ (2027, 2029)，「2027年」→ (2027, 2027)。"""
    m = _YEAR_SPAN_RE.search(title)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = _SHORT_SPAN_RE.search(title)
    if m:
        return 2000 + int(m.group(1)), 2000 + int(m.group(2))
    m = _SINGLE_YEAR_RE.search(title) or _YEAR_NIAN_RE.search(title)
    if m:
        y = int(m.group(1))
        return y, y
    return None


def insurance_buckets(title: str) -> set[str]:
    return {name for name, rx in _BUCKETS if rx.search(title)}


def buckets_compatible(a: set[str], b: set[str]) -> bool:
    if not a or not b:
        return True
    if a & b:
        return True
    return any((x, y) in _COMPATIBLE_BUCKETS for x in a for y in b)


def core_topic(title: str) -> str:
    """去掉年份、批次括号和公告后缀，留下核心项目短语。"""
    s = _PREFIX_CLEAN_RE.sub("", (title or "").strip())
    s = _NOISE_RE.sub("", s)
    s = _TAIL_CLEAN_RE.sub("", s)
    s = re.sub(r"[\s“”\"'、，,：:（）()\[\]【】]+", "", s)
    return s


def unit_anchor(title: str, purchaser: str | None) -> str | None:
    """提取用于跨年度锚定采购人的简称（如「惠南镇」「静安区残疾人联合会」「中国银联」）。"""
    raw = (purchaser or "").strip()
    if raw and "（代理）" not in raw and raw != "—":
        u = re.sub(r"[（(]本级[）)]", "", raw)
        # 街镇政府保留「XX镇/XX街道」最稳
        town = re.search(r"([一-龥]{2,6}(?:镇|街道))(?:人民政府|办事处)?$", u)
        if town:
            return town.group(1)
        u = re.sub(r"^上海市", "", u)
        u = re.sub(r"(?:股份有限公司|有限责任公司|有限公司|人民政府)$", "", u)
        u = u.strip()
        if len(u) >= 3:
            return u
    cleaned = _NOISE_RE.sub(" ", _PREFIX_CLEAN_RE.sub("", title or "")).strip()
    cleaned = re.sub(r"^(?:关于)+", "", cleaned).strip()
    m = _SUB_ORG_RE.search(cleaned)
    if m and not _TITLE_ORG_NOISE_RE.search(m.group(1)):
        u = re.sub(r"^(?:上海|上海市)", "", m.group(1))
        u = re.sub(r"(?:股份有限公司|有限责任公司|有限公司)$", "", u)
        return u if len(u) >= 3 else m.group(1)
    # 镇/区前缀写在标题开头的情况（如「唐镇社区公共管理综合保险」「虹口区消防救援支队…」）
    m2 = re.match(r"^(?:上海市?)?([一-龥]{2,10}?(?:镇|街道|支队|总队|医院|学院|大学|博物馆|航道管理局|干部学院|集团|银行|分行))", cleaned)
    if m2 and not _TITLE_ORG_NOISE_RE.search(m2.group(1)):
        return m2.group(1)
    return None


def _sub_org_stem(title: str) -> str | None:
    cleaned = _NOISE_RE.sub(" ", _PREFIX_CLEAN_RE.sub("", title or "")).strip()
    m = _SUB_ORG_RE.search(cleaned)
    if not m or _TITLE_ORG_NOISE_RE.search(m.group(1)):
        return None
    s = re.sub(r"^(?:上海|上海市)", "", m.group(1))
    s = re.sub(r"(?:管理)?(?:股份有限公司|有限责任公司|有限公司|公司)$", "", s)
    return s if len(s) >= 2 else None


def is_earlier_cycle(cur_title: str, cur_date: date, cand_title: str, cand_date: date) -> bool:
    days = (cur_date - cand_date).days
    if days <= 0 or days > LOOKBACK_YEARS_DAYS:
        return False
    cy, py = coverage_years(cur_title), coverage_years(cand_title)
    if cy and py:
        if py[0] >= cy[0] or (cy[0] - py[0]) > 4:
            return False
        return days >= 60  # 跨保障年度也至少间隔两个月，避免同批多标段误判
    return days >= MIN_CYCLE_GAP_DAYS


def _char_bigrams(s: str) -> set[str]:
    return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) >= 2 else ({s} if s else set())


def is_same_project(
    cur_title: str,
    cur_purchaser: str | None,
    cur_date: date,
    cand_title: str,
    cand_purchaser: str | None,
    cand_date: date,
    cfg: Config,
) -> bool:
    """判断候选历史公告是否为当前公告的往年同一项目。"""
    if not cand_title or is_one_off_project(cand_title):
        return False
    if any(w in cand_title for w in cfg.exclude):
        return False
    if not any(k in cand_title for k in cfg.keywords):
        return False
    if not is_earlier_cycle(cur_title, cur_date, cand_title, cand_date):
        return False

    b_cur, b_cand = insurance_buckets(cur_title), insurance_buckets(cand_title)
    if not buckets_compatible(b_cur, b_cand):
        return False

    # 如果两边标题都明确写了下属子公司/具体单位（如「文广物业」vs「文广实业」），必须一致
    sub_cur, sub_cand = _sub_org_stem(cur_title), _sub_org_stem(cand_title)
    if sub_cur and sub_cand and sub_cur not in sub_cand and sub_cand not in sub_cur:
        return False

    c_cur, c_cand = core_topic(cur_title), core_topic(cand_title)
    u_cur = unit_anchor(cur_title, cur_purchaser)
    # 当前公告既没有真实采购人字段、标题里也未写明具体采购单位时（如综合采购「2027年度医疗责任保险服务项目」），
    # 无法确认对方身份，绝不拿通用险种名去跨库乱认往年标
    if not u_cur:
        return False

    u_cand = unit_anchor(cand_title, cand_purchaser)
    cur_scope = f"{cur_title} {cur_purchaser or ''}"
    cand_scope = f"{cand_title} {cand_purchaser or ''}"
    unit_hit = (u_cur in cand_scope) or bool(u_cand and u_cand in cur_scope)

    specific_cur = len(c_cur) >= 6 and not _GENERIC_CORE_RE.match(c_cur)
    specific_cand = len(c_cand) >= 6 and not _GENERIC_CORE_RE.match(c_cand)

    if not unit_hit:
        # 仅在「同行政区政府直属机构更名」且标题自带相同区名+长专项名时放行
        # （例如：宝山区计生指导中心 → 宝山区人口和家庭发展指导中心，「宝山区失独家庭特扶对象住院综合保险」）；
        # 医院、学校、公司、街镇等独立主体采购人不同时一律拒绝
        if (
            u_cand
            and specific_cur
            and specific_cand
            and min(len(c_cur), len(c_cand)) >= 10
            and (c_cur in c_cand or c_cand in c_cur)
            and not _INDEPENDENT_UNIT_RE.search(u_cur)
            and not _INDEPENDENT_UNIT_RE.search(u_cand)
        ):
            d_cur = _DISTRICT_RE.search(cur_title or "")
            d_cand = _DISTRICT_RE.search(cand_title or "")
            if d_cur and d_cand and d_cur.group(1) == d_cand.group(1):
                return True
        return False

    # 同一采购单位确认后，再比项目名或险种分桶
    if specific_cur and specific_cand and (c_cur in c_cand or c_cand in c_cur):
        return True
    if b_cur and b_cand:
        return True
    bg_a, bg_b = _char_bigrams(c_cur), _char_bigrams(c_cand)
    if bg_a and bg_b and len(bg_a & bg_b) / len(bg_a | bg_b) >= 0.45:
        return True

    return False


def parse_date(s: str | None) -> date | None:
    if not s or len(s) < 10:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def search_keywords(title: str, purchaser: str | None) -> list[str]:
    """生成 1–2 个精炼且在原文中连续出现的检索词：先搜具体核心词段，再退到采购单位简称。"""
    kws: list[str] = []
    stripped = _TAIL_CLEAN_RE.sub("", _NOISE_RE.sub(" ", _PREFIX_CLEAN_RE.sub("", title or "")))
    for seg in re.findall(r"[一-龥]{4,20}", stripped):
        if not _GENERIC_CORE_RE.match(seg) and seg not in kws:
            kws.append(seg)
            break
    u = unit_anchor(title, purchaser)
    if u and u not in kws:
        kws.append(u)
    return kws[:2]
