"""从往年结果、合同及单一来源公告中提取曾经中标/成交的保险公司名称。"""

import html as html_lib
import re

from bs4 import BeautifulSoup

_HEADER_COL_RE = re.compile(r"^(?:中标|成交|中选|入选|入围|拟定唯一)?(?:供应商|单位|人|机构|公司)(?:名称)?$")
_HEADER_SKIP_RE = re.compile(r"地址|得分|金额|报价|代码|联系人|电话|评审|序号|备注|品目|标的|包名")
_FINAL_LABEL_RE = re.compile(
    r"(?:中标供应商|成交供应商|中选供应商|入选供应商|拟定唯一供应商|"
    r"中标单位|成交单位|中选单位|中标人|成交人|中选人|承保单位|承保机构|承保公司|"
    r"乙方(?:[（(]供应商[）)])?)(?:名称)?\s*[：:]\s*"
    r"([^\n。；;|<]{4,60})"
)
_CAND_LABEL_RE = re.compile(
    r"第一(?:中标|成交|中选)?候选(?:人|供应商|单位)(?:名称)?\s*[：:]\s*([^\n。；;|<]{4,60})"
)
_COMPANY_RE = re.compile(
    r"([一-龥()（）]{2,26}?(?:股份有限公司|有限责任公司|有限公司)"
    r"(?:[一-龥()（）]{0,16}?(?:分公司|支公司|中心支公司|营业部))?)"
)
_INSURER_RE = re.compile(
    r"([一-龥()（）]{2,20}?(?:财产保险|人寿保险|养老保险|健康保险|农业保险|航运保险|再保险|"
    r"保险经纪|保险公估|保险代理|保险[（(]集团[)）]|保险股份)"
    r"[一-龥()（）]{0,16}?(?:股份有限公司|有限责任公司|有限公司)"
    r"(?:[一-龥()（）]{0,16}?(?:分公司|支公司|中心支公司|营业部))?)"
)
_FOOTER_CUT_RE = re.compile(r"五、评审专家|评审专家名单|采购代理机构信息|凡对本次公告内容提出询问")


def _clean_company(raw: str, purchaser: str | None = None) -> list[str]:
    text = re.sub(r"\s+", " ", raw or "").strip(" ：:、，,。；;（）()")
    if not text:
        return []
    found: list[str] = []
    for m in _COMPANY_RE.finditer(text):
        name = m.group(1).strip("（）()")
        # 去掉表格连写时粘在前面的项目名后缀（如「项目中国人寿…」→「中国人寿…」）
        name = re.sub(
            r"^.*?(?:项目|标段|包件|标项|服务|保险)(?:[（(][^）)]{1,8}[）)])?"
            r"(?=(?:中国|太平洋|平安|太平|新华|泰康|阳光|大地|中华联合|大家|华安|永安|天安|"
            r"紫金|国泰|众安|安盛|中银|申能|国任|鼎和|英大|锦泰|东海|三井|美亚|苏黎世|安联|"
            r"江泰|中怡|达信|韦莱|[一-龥]{2,6}(?:财产|人寿|养老|健康|农业|航运|保险)))",
            "",
            name,
        )
        if len(name) < 6 or len(name) > 42:
            continue
        if purchaser and (name == purchaser or name in purchaser):
            continue
        if any(bad in name for bad in ("招标", "代理", "咨询", "评审", "交易中心")):
            if "保险经纪" not in name and "保险公估" not in name and "保险代理" not in name:
                continue
        if name not in found:
            found.append(name)
    return found


def extract_winners(html_or_text: str, supplier_field: str | None = None, purchaser: str | None = None) -> list[str]:
    """从结果/合同/单一来源正文或结构化字段里提取中标公司（若是候选人公示则带『（第一候选）』）。"""
    winners: list[str] = []
    if supplier_field:
        for part in re.split(r"[,，、;；/]", str(supplier_field)):
            for c in _clean_company(part, purchaser):
                if c not in winners:
                    winners.append(c)
        if winners:
            return winners[:4]

    if not html_or_text:
        return []
    html_or_text = html_lib.unescape(html_or_text)

    soup = BeautifulSoup(html_or_text, "lxml") if "<" in html_or_text else None
    if soup is not None:
        for table in soup.find_all("table"):
            rows = table.find_all("tr")
            if len(rows) < 2:
                continue
            for r_idx, hrow in enumerate(rows[:-1]):
                headers = [re.sub(r"\s+", "", cell.get_text()) for cell in hrow.find_all(["th", "td"])]
                col_idxs = [
                    idx for idx, h in enumerate(headers)
                    if _HEADER_COL_RE.search(h) and not _HEADER_SKIP_RE.search(h)
                ]
                if not col_idxs:
                    continue
                for tr in rows[r_idx + 1:]:
                    cells = tr.find_all(["td", "th"])
                    for idx in col_idxs:
                        if idx < len(cells):
                            for c in _clean_company(cells[idx].get_text(" ", strip=True), purchaser):
                                if c not in winners:
                                    winners.append(c)
                break
        if winners:
            return winners[:4]

    text = soup.get_text(" ", strip=True) if soup is not None else html_or_text
    text = re.sub(r"\s+", " ", text)
    cut = _FOOTER_CUT_RE.search(text)
    body = text[:cut.start()] if cut else text

    for m in _FINAL_LABEL_RE.finditer(body):
        for c in _clean_company(m.group(1), purchaser):
            if c not in winners:
                winners.append(c)
    if winners:
        return winners[:4]

    for m in _CAND_LABEL_RE.finditer(body):
        for c in _clean_company(m.group(1), purchaser):
            tag = f"{c}（第一候选）"
            if tag not in winners:
                winners.append(tag)
    if winners:
        return winners[:4]

    # 表格被压成纯文本行（如政采云部分公告没有标准 th）时，在正文里找持牌保险/保险经纪机构全称
    for m in _INSURER_RE.finditer(body):
        for c in _clean_company(m.group(1), purchaser):
            if c not in winners:
                winners.append(c)
    return winners[:4]
