import smtplib
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from tender_alert.config import Config, MailSettings, today_cst
from tender_alert.filters import in_region, in_window, match, still_matches
from tender_alert.mailer import build_html, send
from tender_alert.models import Notice, classify_kind
from tender_alert.sources import ccgp
from tender_alert.store import Store, normalize_title

CFG = Config(
    keywords=["保险", "车险", "意外险", "责任险", "财产险", "补充医疗", "承保"],
    exclude=["社会保险缴纳", "社会保险费", "社保代缴", "保险柜", "保险箱", "保险丝", "保险杠"],
    regions=["上海"],
    kinds=["tender", "correction", "other"],
    lookback_days=7,
    sources=[],
    request_interval=0,
    failure_threshold=3,
)


def notice(title, source="zfcg_sh", sid="1", day="2026-10-28", **kw):
    n = Notice(source=source, source_id=sid, title=title, url="https://example.com/" + sid, publish_date=day, **kw)
    n.kind = classify_kind(n.notice_type, n.title)
    return n


class ClassifyKindTest(unittest.TestCase):
    def test_kinds(self):
        cases = {
            "上海市某区教育局2026年车辆保险服务公开招标公告": "tender",
            "某医院团体意外险采购项目竞争性磋商公告": "tender",
            "某单位财产保险服务项目更正公告": "correction",
            "某单位财产保险服务项目招标公告（更正）": "correction",
            "某单位车辆保险项目中标结果公告": "result",
            "某单位2027年度保险服务采购意向": "intent",
            "某单位车辆保险服务项目": "other",
        }
        for title, kind in cases.items():
            self.assertEqual(classify_kind(None, title), kind, title)

    def test_notice_type_wins_over_title(self):
        self.assertEqual(classify_kind("中标（成交）结果公告", "某单位车辆保险服务项目"), "result")

    def test_vague_notice_type_falls_back_to_title(self):
        # 中国政府采购网把废标公告归在「其他公告」里
        self.assertEqual(classify_kind("其他公告", "上海科技大学2027外籍职工补充医疗保险的废标公告"), "result")
        self.assertEqual(classify_kind("采购终止（废标）公告", "某项目的废标公告"), "result")
        self.assertEqual(classify_kind(None, "中国浦东干部学院2026年保险服务采购项目的失败公告"), "result")
        self.assertEqual(classify_kind(None, "某医院门窗维修服务比选谈判失败公告（二次）"), "result")
        self.assertEqual(classify_kind("单一来源采购公示", "某项目单一来源采购公示"), "tender")


class MatchTest(unittest.TestCase):
    def test_keyword_hit(self):
        self.assertEqual(match(notice("某局车辆保险服务招标公告"), CFG, True), ["保险"])

    def test_exclude_word(self):
        self.assertIsNone(match(notice("某档案馆保险柜采购公告"), CFG, True))
        self.assertIsNone(match(notice("某单位社保代缴服务采购公告"), CFG, True))

    def test_no_keyword(self):
        self.assertIsNone(match(notice("某学校食堂食材采购公告"), CFG, True))

    def test_insurer_as_buyer_is_noise(self):
        self.assertIsNone(match(notice("中国大地财产保险股份有限公司上海分公司硬件项目招标公告"), CFG, True))
        self.assertIsNone(match(notice("新华人寿保险股份有限公司办公家具采购公告"), CFG, True))
        self.assertIsNone(match(notice("上海市医疗保险事务中心硒鼓采购公告"), CFG, True))

    def test_insurance_service_titles_are_not_mistaken_for_agencies(self):
        for title in ("某区学生团体保险管理及理赔处理服务采购项目", "某区机关车辆保险管理与理赔处置服务采购项目"):
            self.assertEqual(match(notice(title), CFG, True), ["保险"], title)

    def test_still_matches_follows_current_config(self):
        row = {"kind": "correction", "title": "某局车辆保险服务更正公告", "keywords": "保险"}
        self.assertTrue(still_matches(row, CFG))
        self.assertFalse(still_matches(row, Config(**{**CFG.__dict__, "kinds": ["tender"]})))
        self.assertFalse(still_matches(row, Config(**{**CFG.__dict__, "exclude": ["车辆保险"]})))
        self.assertFalse(still_matches(row, Config(**{**CFG.__dict__, "keywords": ["车险"]})))

    def test_insurer_name_does_not_hide_real_keyword(self):
        n = notice("某集团车辆保险采购（中国人寿财产保险股份有限公司）招标公告")
        self.assertEqual(match(n, CFG, True), ["保险"])
        self.assertEqual(match(notice("某区遴选保险公司项目招标公告"), CFG, True), ["保险"])

    def test_match_text_for_intent(self):
        cfg = Config(**{**CFG.__dict__, "kinds": ["intent"]})
        n = notice("上海市民政局2027年08月政府采购意向", match_text="采购项目名称 为老服务机构综合责任保险 预算 50万元")
        self.assertEqual(match(n, cfg, True), ["保险"])
        self.assertIsNone(match(notice("上海市民政局2027年08月政府采购意向"), cfg, True))

    def test_result_excluded_by_default(self):
        self.assertIsNone(match(notice("某单位车辆保险项目中标结果公告"), CFG, True))

    def test_region_for_national_source(self):
        far = notice("北京某单位车辆保险服务招标公告", source="ccgp", region="北京")
        near = notice("某中央单位车辆保险服务招标公告", source="ccgp", purchaser="某中央单位上海分局")
        self.assertIsNone(match(far, CFG, False))
        self.assertEqual(match(near, CFG, False), ["保险"])

    def test_window(self):
        today = date(2026, 10, 29)
        self.assertTrue(in_window(notice("x", day="2026-10-22"), CFG, today))
        self.assertFalse(in_window(notice("x", day="2026-10-21"), CFG, today))
        self.assertTrue(in_window(notice("x", day="未知"), CFG, today))


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "t.db")

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def test_dedup_same_source(self):
        n = notice("某局车辆保险服务招标公告")
        self.assertTrue(self.store.add(n, ["保险"]))
        self.assertFalse(self.store.add(n, ["保险"]))
        self.assertEqual(len(self.store.pending("2026-10-01")), 1)

    def test_dedup_across_sources(self):
        self.assertTrue(self.store.add(notice("某局车辆保险服务招标公告", source="zfcg_sh", sid="a"), ["保险"]))
        # 跨站转载记录为重复后返回 False，避免日志虚报「新命中」
        self.assertFalse(self.store.add(notice("某局 车辆保险服务招标公告。", source="ccgp", sid="b", day="2026-10-29"), ["保险"]))
        self.assertEqual([r["source"] for r in self.store.pending("2026-10-01")], ["zfcg_sh"])

    def test_dedup_when_reposter_rewrites_type_suffix(self):
        # 2026-11-03 申通地铁和综合采购同一条，标题只差后缀，之前被提醒了两次
        self.store.add(notice("2026-2028年上海地铁维护保障有限公司职工商业保险项目采购公告",
                              source="shggzy_zhcg", sid="a", day="2026-11-03"), ["商业保险"])
        self.store.add(notice("2026-2028年上海地铁维护保障有限公司职工商业保险项目招标公告",
                              source="shmetro", sid="b", day="2026-11-03"), ["商业保险"])
        self.assertEqual([r["source"] for r in self.store.pending("2026-10-01")], ["shggzy_zhcg"])
        self.store.add(notice("某局车辆保险项目中标结果公告", source="shmetro", sid="c"), ["保险"])
        self.store.add(notice("某局车辆保险项目成交结果公告", source="shggzy_zhcg", sid="d"), ["保险"])
        self.assertEqual(len(self.store.pending("2026-10-01")), 2)

    def test_tender_and_result_of_same_project_both_kept(self):
        self.store.add(notice("某局车辆保险服务项目招标公告", sid="a", day="2026-10-27"), ["保险"])
        self.store.add(notice("某局车辆保险服务项目中标结果公告", sid="b", day="2026-10-29"), ["保险"])
        self.assertEqual(len(self.store.pending("2026-10-01")), 2)

    def test_different_events_not_merged(self):
        # 真实存档里差点被误合并的几种（2026-11-04 用全量存档压力测试发现）
        pairs = [
            ("ceair", "手持智能终端车载保险", "ceair", "手持智能终端车载保险（终止）"),
            ("baowu", "梅钢能环部车辆保险服务", "baowu", "梅钢能环部车辆保险服务中标结果公告"),
            ("zfcg_sh", "购买第三方车辆保险服务的废标公告", "zfcg_sh", "购买第三方车辆保险服务的中标（成交）结果公告"),
            ("zfcg_sh", "某局车辆保险服务项目中标候选人公示", "zfcg_sh", "某局车辆保险服务项目中标结果公告"),
            ("zfcg_sh", "某中学车辆保险服务的合同公告", "zfcg_sh", "某中学车辆保险服务的合同"),
        ]
        for i, (s1, t1, s2, t2) in enumerate(pairs):
            self.store.add(notice(t1, source=s1, sid=f"{i}a"), ["保险"])
            self.store.add(notice(t2, source=s2, sid=f"{i}b"), ["保险"])
        self.assertEqual(len(self.store.pending("2026-10-01")), 2 * len(pairs))

    def test_retender_is_not_duplicate(self):
        self.store.add(notice("某局车辆保险服务项目招标公告", sid="a", day="2026-10-27"), ["保险"])
        self.store.add(notice("某局车辆保险服务项目重新招标公告", sid="b", day="2026-10-29"), ["保险"])
        self.assertEqual(len(self.store.pending("2026-10-01")), 2)

    def test_normalize_title(self):
        self.assertEqual(normalize_title("某区教育局空调设备采购项目招标公告"), normalize_title("某区教育局 空调设备采购公告"))
        self.assertEqual(normalize_title("采购公告"), "采购公告")  # 去掉后缀就没了，保留原样

    def test_existing_rows_renormalized_on_open(self):
        self.store.add(notice("某局车辆保险项目采购公告", sid="a"), ["保险"])
        self.store.db.execute("UPDATE notices SET norm_title = '旧规则的值'")
        self.store.db.commit()
        reopened = Store(Path(self.tmp.name) / "t.db")
        self.assertEqual(reopened.db.execute("SELECT norm_title FROM notices").fetchone()[0],
                         normalize_title("某局车辆保险项目采购公告"))
        reopened.db.close()

    def test_same_title_same_source_different_ids(self):
        for sid in ("a", "b", "c"):
            self.store.add(notice("2026-2027年度飞机维修人责任险", source="ceair", sid=sid, day="2026-10-19"), ["责任险"])
        self.assertEqual(len(self.store.pending("2026-10-01")), 1)

    def test_same_title_far_apart_is_not_duplicate(self):
        self.store.add(notice("某局车辆保险服务招标公告", source="zfcg_sh", sid="a", day="2026-10-01"), ["保险"])
        self.store.add(notice("某局车辆保险服务招标公告", source="ccgp", sid="b", day="2026-10-28"), ["保险"])
        self.assertEqual(len(self.store.pending("2026-09-01")), 2)

    def test_mark_notified(self):
        self.store.add(notice("某局车辆保险服务招标公告"), ["保险"])
        self.store.mark_notified(self.store.pending("2026-10-01"))
        self.assertEqual(self.store.pending("2026-10-01"), [])

    def test_failure_counter(self):
        self.assertEqual(self.store.record_failure("ccgp", "boom"), 1)
        self.assertEqual(self.store.record_failure("ccgp", "boom"), 2)
        self.store.record_success("ccgp")
        self.assertEqual(self.store.record_failure("ccgp", "boom"), 1)

    def test_alert_persists_until_sent(self):
        for _ in range(3):
            self.store.record_failure("ccgp", "boom")
        self.assertEqual([r["source"] for r in self.store.unalerted_failures(3)], ["ccgp"])
        # 第 4 次失败时告警还没发出去（比如那次是 dry-run），仍然要告警
        self.store.record_failure("ccgp", "boom")
        self.assertEqual(len(self.store.unalerted_failures(3)), 1)
        self.store.mark_alerted(["ccgp"])
        self.store.record_failure("ccgp", "boom")
        self.assertEqual(self.store.unalerted_failures(3), [])
        # 恢复后再次坏掉，要重新告警
        self.store.record_success("ccgp")
        for _ in range(3):
            self.store.record_failure("ccgp", "boom")
        self.assertEqual(len(self.store.unalerted_failures(3)), 1)

    def test_undated_notice_is_still_pending(self):
        self.store.add(notice("某局车辆保险服务招标公告", day=""), ["保险"])
        self.assertEqual(len(self.store.pending("2026-10-22")), 1)

    def test_higher_priority_source_becomes_primary(self):
        prio = ["zfcg_sh", "shggzy", "ccgp"]
        self.store.add(notice("某局车辆保险服务招标公告", source="ccgp", sid="b"), ["保险"], prio)
        self.store.add(notice("某局车辆保险服务招标公告", source="zfcg_sh", sid="a"), ["保险"], prio)
        self.assertEqual([r["source"] for r in self.store.pending("2026-10-01")], ["zfcg_sh"])

    def test_notified_primary_is_never_replaced(self):
        prio = ["zfcg_sh", "shggzy", "ccgp"]
        self.store.add(notice("某局车辆保险服务招标公告", source="ccgp", sid="b"), ["保险"], prio)
        self.store.mark_notified(self.store.pending("2026-10-01"))
        self.store.add(notice("某局车辆保险服务招标公告", source="zfcg_sh", sid="a"), ["保险"], prio)
        self.assertEqual(self.store.pending("2026-10-01"), [])

    def test_scratch_store_does_not_touch_disk(self):
        path = Path(self.tmp.name) / "t.db"
        self.store.add(notice("某局车辆保险服务招标公告", sid="a"), ["保险"])
        scratch = Store(path, scratch=True)
        scratch.add(notice("某局财产保险服务招标公告", sid="b"), ["保险"])
        scratch.record_failure("ccgp", "boom")
        self.assertEqual(len(scratch.pending("2026-10-01")), 2)
        scratch.db.close()
        self.assertEqual(len(self.store.pending("2026-10-01")), 1)
        self.assertEqual(self.store.unalerted_failures(1), [])


    def test_archive_new_then_update(self):
        n = notice("某学校食堂食材采购公告", source="zfcg_sh", sid="x")
        self.assertTrue(self.store.archive(n))
        # 内容完全没变时不刷新 last_seen，避免历史月份 CSV 每次运行都被重写
        self.store.db.execute("UPDATE archive SET first_seen = '2026-01-01T00:00:00', last_seen = '2026-01-01T00:00:00'")
        self.store.db.commit()
        self.assertFalse(self.store.archive(n))
        unchanged_seen = self.store.db.execute("SELECT last_seen FROM archive").fetchone()[0]
        self.assertEqual(unchanged_seen, "2026-01-01T00:00:00")
        # 内容发生变化时才更新字段并刷新 last_seen
        n.title = "某学校食堂食材采购公告（更正）"
        self.assertFalse(self.store.archive(n))
        row = self.store.db.execute("SELECT title, last_seen > '2026-01-01T00:00:00' FROM archive").fetchone()
        self.assertEqual(tuple(row), ("某学校食堂食材采购公告（更正）", 1))
        self.assertEqual(self.store.pending("2026-10-01"), [])  # 存档不影响保险提醒

    def test_batch_commits_atomically(self):
        with self.store.batch():
            self.store.archive(notice("批量存档1", sid="1"))
            self.store.archive(notice("批量存档2", sid="2"))
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM archive").fetchone()[0], 2)

    def test_disk_store_enables_wal_and_busy_timeout(self):
        mode = self.store.db.execute("PRAGMA journal_mode").fetchone()[0]
        timeout = self.store.db.execute("PRAGMA busy_timeout").fetchone()[0]
        self.assertEqual(mode.lower(), "wal")
        self.assertEqual(timeout, 5000)

    def test_scratch_store_enables_busy_timeout(self):
        scratch = Store(Path(self.tmp.name) / "t.db", scratch=True)
        try:
            timeout = scratch.db.execute("PRAGMA busy_timeout").fetchone()[0]
            self.assertEqual(timeout, 5000)
        finally:
            scratch.db.close()


class ArchiveConfigTest(unittest.TestCase):
    def test_fetch_kinds_follows_archive_switch(self):
        self.assertEqual(CFG.fetch_kinds, CFG.kinds)
        on = Config(**{**CFG.__dict__, "archive": True})
        self.assertEqual(set(on.fetch_kinds), {"tender", "correction", "result", "intent", "other"})

    def test_in_region(self):
        self.assertTrue(in_region(notice("某工程", region="北京"), CFG, True))
        self.assertTrue(in_region(notice("某工程", purchaser="上海某局"), CFG, False))
        self.assertFalse(in_region(notice("某工程", region="北京"), CFG, False))

MAIL = MailSettings(host="smtp.example.com", port=465, user="a@example.com", password="x", to=["b@example.com"])


class ReportMailTest(unittest.TestCase):
    def test_report_without_new_notices(self):
        report = [
            {"name": "上海政府采购网", "fetched": 944, "new": 0, "archived": 944},
            {"name": "国泰海通·供应商门户", "error": "SSLError: handshake failed", "failures": 2},
        ]
        html = build_html([], [], {}, report)
        self.assertIn("本次没有新的上海保险类公告", html)
        self.assertIn("2 个来源，1 个正常、1 个失败，共新存档 944 条", html)
        self.assertIn("失败（连续第 2 次）：SSLError: handshake failed", html)

    def test_report_shows_sources_skipped_today(self):
        report = [{"name": "上海政府采购网", "fetched": 900, "new": 0, "archived": 300},
                  {"name": "上海高校·采购招标公告", "skipped": True}]
        html = build_html([], [], {}, report)
        self.assertIn("2 个来源，1 个正常、1 个今天已抓过", html)
        # 正常和跳过的来源不逐个列出，邮件里不出现它们的名字
        self.assertNotIn("上海政府采购网", html)
        self.assertNotIn("上海高校·采购招标公告", html)

    def test_report_without_archive_hides_archive_column(self):
        html = build_html([], [], {}, [{"name": "上海银行", "fetched": 14, "new": 0, "archived": None}])
        self.assertNotIn("新存档", html)

    def test_notice_detail_line_matches_prior_font_size(self):
        row = {
            "publish_date": "2026-11-18",
            "kind": "tender",
            "url": "https://example.com/1",
            "title": "员工团体保险采购项目招标公告",
            "purchaser": "测试单位",
            "source": "orgs",
            "keywords": "保险",
            "extra": '{"deadline": "2099-11-23", "prior": {"status": "none"}}',
        }
        html = build_html([row], [], {"orgs": "企事业单位"})
        self.assertIn('color:#888;font-size:12px">往年核查：近 3 年公开渠道未见同标</span>', html)
        self.assertIn('color:#888;font-size:12px">截止/开标 2099-11-23 · 命中：保险</span>', html)
        self.assertIn("由 tender-alert 自动发送。</p>", html)
        self.assertNotIn("config.toml", html)


class SendTest(unittest.TestCase):
    def test_bad_quit_reply_after_delivery_is_not_a_failure(self):
        with mock.patch("smtplib.SMTP_SSL") as smtp:
            smtp.return_value.quit.side_effect = smtplib.SMTPResponseException(-1, b"\x00\x00\x00")
            send(MAIL, "s", "<p>x</p>")
            smtp.return_value.sendmail.assert_called_once()
            smtp.return_value.close.assert_called_once()

    def test_login_failure_raises(self):
        with mock.patch("smtplib.SMTP_SSL") as smtp:
            smtp.return_value.login.side_effect = smtplib.SMTPAuthenticationError(535, b"bad")
            with self.assertRaises(smtplib.SMTPAuthenticationError):
                send(MAIL, "s", "<p>x</p>")
            smtp.return_value.sendmail.assert_not_called()


CCGP_ITEM = (
    '<li><a href="http://www.ccgp.gov.cn/cggg/zygg/gkzb/202610/t20261009_27448388.htm">'
    '中国浦东干部学院2026年<font color="red">保险</font>服务采购项目公开招标公告</a><p>…</p>'
    "<span>{time} | 采购人：中国浦东干部学院 | 代理机构：某代理 <br/> <strong>公开招标公告</strong>"
    " | 上海 | <strong>服务/保险服务</strong></span></li>"
)


def ccgp_page(total, items, ul=True):
    body = f'<ul class="vT-srch-result-list-bid">{items}</ul>' if ul else "<div>改版了</div>"
    return f"<p>共找到<span>{total}</span>条</p>{body}<script>Pager({{size:1, current:0}})</script>"


class CcgpParseTest(unittest.TestCase):
    def test_normal_page(self):
        notices, pages = ccgp._parse(ccgp_page(1, CCGP_ITEM.format(time="2026.10.09 10:23:17")))
        self.assertEqual(pages, 1)
        n = notices[0]
        self.assertEqual(n.title, "中国浦东干部学院2026年保险服务采购项目公开招标公告")
        self.assertEqual(n.source_id, "27448388")
        self.assertEqual(n.publish_date, "2026-10-09 10:23")
        self.assertEqual(n.purchaser, "中国浦东干部学院")
        self.assertEqual(n.notice_type, "公开招标公告")
        self.assertEqual(n.region, "上海")

    def test_zero_results(self):
        self.assertEqual(ccgp._parse(ccgp_page(0, "")), ([], 1))

    def test_layout_changes_raise_instead_of_returning_nothing(self):
        with self.assertRaises(RuntimeError):
            ccgp._parse(ccgp_page(16, "", ul=False))
        with self.assertRaises(RuntimeError):
            ccgp._parse(ccgp_page(16, ""))
        with self.assertRaises(RuntimeError):
            ccgp._parse(ccgp_page(1, CCGP_ITEM.format(time="2026-10-09 10:23:17")))
        with self.assertRaises(RuntimeError):
            ccgp._parse("<html>没有结果数</html>")

    def test_rate_limited(self):
        with self.assertRaises(ccgp.RateLimited):
            ccgp._parse("<title>频繁访问!</title>您的访问过于频繁,请稍后再试。")




class OnceADayTest(unittest.TestCase):
    """更新慢的来源每天只抓一次。"""

    def setUp(self):
        from argparse import Namespace
        from dataclasses import replace
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "t.db")
        self.cfg = replace(CFG, once_a_day=("edu",))
        self.args = Namespace(sources=None, record=False, dry_run=False)
        self.today = today_cst()

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def done(self, key, **kw):
        from argparse import Namespace
        from tender_alert.__main__ import already_done_today
        args = Namespace(**{**vars(self.args), **kw})
        return already_done_today(key, self.cfg, self.store, args, self.today)

    def test_skips_only_after_success_today(self):
        self.assertFalse(self.done("edu"))  # 今天还没抓过
        self.store.record_failure("edu", "boom")
        self.assertFalse(self.done("edu"))  # 失败不算，下次运行补抓
        self.store.record_success("edu")
        self.assertTrue(self.done("edu"))

    def test_yesterdays_success_does_not_count(self):
        self.store.record_success("edu")
        self.store.db.execute("UPDATE source_health SET last_success = '2020-01-01T10:00:00'")
        self.assertFalse(self.done("edu"))

    def test_frequent_sources_and_explicit_requests_always_run(self):
        self.store.record_success("edu")
        self.store.record_success("zfcg_sh")
        self.assertFalse(self.done("zfcg_sh"))  # 不在每天一次的名单里
        self.assertFalse(self.done("edu", sources=["edu"]))  # 用 --sources 点名
        self.assertFalse(self.done("edu", record=True))  # 录样本


class RuntimeGuardTest(unittest.TestCase):
    def test_single_instance_lock_blocks_second_holder_then_releases(self):
        from tender_alert.__main__ import single_instance_lock
        with tempfile.TemporaryDirectory() as tmp:
            lock_file = Path(tmp) / "run.lock"
            with single_instance_lock(lock_file) as first:
                self.assertTrue(first)
                with single_instance_lock(lock_file) as second:
                    self.assertFalse(second)
            with single_instance_lock(lock_file) as third:
                self.assertTrue(third)

    def test_write_preview_keeps_at_most_max_previews(self):
        from tender_alert.__main__ import MAX_PREVIEWS, write_preview
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            manual1 = out / "2026-11-本月项目往年核查.html"
            manual2 = out / "prior-preview-20261118.html"
            manual1.write_text("manual1", encoding="utf-8")
            manual2.write_text("manual2", encoding="utf-8")
            for i in range(MAX_PREVIEWS + 5):
                (out / f"20261118-1000{i:02d}.html").write_text("old", encoding="utf-8")
            latest = write_preview("测试主题", "<p>正文</p>", preview_dir=out)
            remaining = list(out.glob("*.html"))
            self.assertEqual(len(remaining), MAX_PREVIEWS + 2)
            self.assertIn(latest, remaining)
            self.assertIn(manual1, remaining)
            self.assertIn(manual2, remaining)


class QuietEmptyTest(unittest.TestCase):
    def _run_with(self, notices=(), fail_times=0, quiet_empty=True):
        from argparse import Namespace
        from dataclasses import replace
        import tender_alert.__main__ as m

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "t.db"
            cfg = replace(CFG, sources=["ccgp"], failure_threshold=2)
            mail = MailSettings("smtp.example.com", 465, "u@example.com", "pw", ["to@example.com"])
            args = Namespace(
                dry_run=False, sources=["ccgp"], quiet_empty=quiet_empty,
                days=None, test_mail=False, export_json=False, export_archive=False,
                record=False, verbose=False,
            )

            class FakeMod:
                NAME = "中国政府采购网"
                REGION_SCOPED = True
                STATEFUL = False

                @staticmethod
                def fetch(session, c, since):
                    if fail_times:
                        raise RuntimeError("boom")
                    return list(notices)

            if fail_times > 1:
                st = Store(db_path)
                for _ in range(fail_times - 1):
                    st.record_failure("ccgp", "boom")
                st.db.close()

            with (
                mock.patch.object(m, "DB_PATH", db_path),
                mock.patch.object(m, "load_config", return_value=cfg),
                mock.patch.object(m, "load_mail_settings", return_value=mail),
                mock.patch.object(m, "wait_for_network", return_value=True),
                mock.patch.object(m, "load_source", return_value=FakeMod),
                mock.patch.object(m, "enrich_pending", side_effect=lambda rows, *a: rows),
                mock.patch.object(m, "send") as mock_send,
            ):
                code = m.run(args)
            return code, mock_send

    def test_quiet_empty_skips_mail_when_no_notices_and_no_warnings(self):
        code, mock_send = self._run_with(notices=(), quiet_empty=True)
        self.assertEqual(code, 0)
        mock_send.assert_not_called()

    def test_default_still_sends_empty_report_without_quiet_empty(self):
        code, mock_send = self._run_with(notices=(), quiet_empty=False)
        self.assertEqual(code, 0)
        mock_send.assert_called_once()

    def test_quiet_empty_still_sends_when_new_notice_found(self):
        today_str = today_cst().isoformat()
        n = notice("中国浦东干部学院2026年保险服务公开招标公告", source="ccgp", sid="1", day=today_str)
        code, mock_send = self._run_with(notices=[n], quiet_empty=True)
        self.assertEqual(code, 0)
        mock_send.assert_called_once()

    def test_quiet_empty_still_sends_when_source_failure_reaches_threshold(self):
        with self.assertLogs("tender_alert", "ERROR") as logs:
            code, mock_send = self._run_with(fail_times=2, quiet_empty=True)
        self.assertEqual(code, 0)
        self.assertIn("连续第 2 次", logs.output[0])
        mock_send.assert_called_once()


class ResolveSourcesTest(unittest.TestCase):
    def test_resolve_sources_supports_include_and_exclude(self):
        import sys
        from tender_alert.__main__ import parse_args, resolve_sources

        cfg_sources = ["zfcg_sh", "shggzy_zhcg", "ccgp", "edu"]
        self.assertEqual(resolve_sources(cfg_sources), cfg_sources)
        self.assertEqual(resolve_sources(cfg_sources, exclude=["ccgp"]), ["zfcg_sh", "shggzy_zhcg", "edu"])
        self.assertEqual(resolve_sources(cfg_sources, exclude=["ccgp,edu"]), ["zfcg_sh", "shggzy_zhcg"])
        self.assertEqual(
            resolve_sources(cfg_sources, include=["zfcg_sh,ccgp", "edu"], exclude=["ccgp"]),
            ["zfcg_sh", "edu"],
        )

        with mock.patch.object(sys, "argv", ["tender_alert", "--exclude-sources", "ccgp", "edu,orgs", "--no-stdout"]):
            args = parse_args()
        self.assertEqual(args.exclude_sources, ["ccgp", "edu,orgs"])
        self.assertTrue(args.no_stdout)

    def test_setup_logging_no_stdout_skips_stream_handler(self):
        import logging
        from logging.handlers import RotatingFileHandler
        from tender_alert.__main__ import setup_logging

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("tender_alert.__main__.ROOT", Path(tmp)), \
                mock.patch("tender_alert.__main__.logging.basicConfig") as mock_cfg:
            setup_logging(verbose=False, no_stdout=True)
            handlers_no_stdout = mock_cfg.call_args.kwargs["handlers"]
            for h in handlers_no_stdout:
                h.close()
            self.assertEqual(len(handlers_no_stdout), 1)
            self.assertIsInstance(handlers_no_stdout[0], RotatingFileHandler)

            setup_logging(verbose=False, no_stdout=False)
            handlers_with_stdout = mock_cfg.call_args.kwargs["handlers"]
            for h in handlers_with_stdout:
                h.close()
            self.assertEqual(len(handlers_with_stdout), 2)
            self.assertTrue(any(isinstance(h, logging.StreamHandler) and not isinstance(h, RotatingFileHandler)
                                for h in handlers_with_stdout))


class TimezoneCstTest(unittest.TestCase):
    def test_cst_helpers_and_deadline_ignore_host_timezone(self):
        from datetime import datetime, timezone
        from tender_alert import config

        # 模拟宿主机在 UTC 15:50（对应北京时间 23:50，同一天；而日本时间已到次日 00:50）
        fake_now_cst = datetime(2026, 12, 2, 23, 50, 0, tzinfo=config.CST)
        with mock.patch.object(config, "datetime") as mock_dt:
            mock_dt.now.side_effect = lambda tz=None: fake_now_cst if tz == config.CST else datetime(2026, 12, 3, 0, 50)
            self.assertEqual(config.today_cst(), date(2026, 12, 2))
            self.assertEqual(config.iso_now_cst(), "2026-12-02T23:50:00")

            # 截止时间 2026-12-02 23:55 按北京时间尚未截止（不能被东京 00:50 误判为已截止）
            row = {
                "publish_date": "2026-12-02",
                "kind": "tender",
                "url": "https://example.com/1",
                "title": "车辆保险项目",
                "purchaser": "测试单位",
                "source": "zfcg_sh",
                "keywords": "保险",
                "extra": '{"deadline": "2026-12-02 23:55"}',
            }
            html = build_html([row], [], {"zfcg_sh": "上海政府采购网"})
            self.assertNotIn("已截止", html)

            # 截止时间 2026-12-02 23:45 按北京时间已截止
            row["extra"] = '{"deadline": "2026-12-02 23:45"}'
            html_expired = build_html([row], [], {"zfcg_sh": "上海政府采购网"})
            self.assertIn("已截止", html_expired)


class ConcurrentFetchTest(unittest.TestCase):
    def test_multi_sources_run_concurrently_and_keep_priority_and_serial_record(self):
        import threading
        from argparse import Namespace
        from dataclasses import replace
        import tender_alert.__main__ as m

        today_str = today_cst().isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "t.db"
            cfg = replace(CFG, sources=["zfcg_sh", "ccgp"], archive=False)
            mail = MailSettings("", 465, "", "", [])

            entered = threading.Barrier(2, timeout=0.5)
            order = []

            class ModA:
                NAME = "主来源"
                REGION_SCOPED = True
                STATEFUL = False

                @staticmethod
                def fetch(session, c, since):
                    entered.wait()
                    order.append("A")
                    return [notice("某单位车辆保险公开招标公告", source="zfcg_sh", sid="a1", day=today_str)]

            class ModB:
                NAME = "转载来源"
                REGION_SCOPED = True
                STATEFUL = False

                @staticmethod
                def fetch(session, c, since):
                    entered.wait()
                    order.append("B")
                    return [notice("某单位车辆保险公开招标公告", source="ccgp", sid="b1", day=today_str)]

            mods = {"zfcg_sh": ModA, "ccgp": ModB}
            args = Namespace(
                dry_run=False, sources=None, exclude_sources=None, quiet_empty=False,
                days=None, test_mail=False, export_json=False, export_archive=False,
                record=False, verbose=False,
            )
            with (
                mock.patch.object(m, "DB_PATH", db_path),
                mock.patch.object(m, "load_config", return_value=cfg),
                mock.patch.object(m, "load_mail_settings", return_value=mail),
                mock.patch.object(m, "wait_for_network", return_value=True),
                mock.patch.object(m, "load_source", side_effect=lambda k: mods[k]),
                mock.patch.object(m, "enrich_pending", side_effect=lambda rows, *a: rows),
                mock.patch.object(m, "write_preview", return_value=Path(tmp) / "p.html"),
            ):
                code = m.run(args)
            self.assertEqual(code, 0)
            self.assertEqual(set(order), {"A", "B"})  # 两个来源通过了同一 Barrier，证明真实并发

            st = Store(db_path)
            try:
                rows = st.db.execute("SELECT source, duplicate_of FROM notices ORDER BY source DESC").fetchall()
                by_src = {r["source"]: r["duplicate_of"] for r in rows}
                self.assertIsNone(by_src["zfcg_sh"])  # 高优先级来源为主记录
                self.assertEqual(by_src["ccgp"], "zfcg_sh:a1")
            finally:
                st.db.close()

            # --record 模式保持串行，不启线程池
            rec_args = Namespace(**{**vars(args), "dry_run": True, "record": True})
            with (
                mock.patch.object(m, "DB_PATH", db_path),
                mock.patch.object(m, "load_config", return_value=cfg),
                mock.patch.object(m, "load_mail_settings", return_value=mail),
                mock.patch.object(m, "wait_for_network", return_value=True),
                mock.patch.object(m, "load_source", side_effect=lambda k: mods[k]),
                mock.patch.object(m, "ThreadPoolExecutor") as mock_pool,
                mock.patch.object(m, "write_preview", return_value=Path(tmp) / "p2.html"),
            ):
                entered.reset()
                # 串行模式下如果用 barrier 会超时，改为非 barrier 顺序校验
                ModA.fetch = staticmethod(lambda s, c, since: [])
                ModB.fetch = staticmethod(lambda s, c, since: [])
                m.run(rec_args)
                mock_pool.assert_not_called()

    def test_polite_sessions_are_closed_via_context_manager(self):
        from argparse import Namespace
        from dataclasses import replace
        import tender_alert.__main__ as m
        from tender_alert.http import PoliteSession

        today_str = today_cst().isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "t.db"
            cfg = replace(CFG, sources=["zfcg_sh"], archive=False)
            mail = MailSettings("", 465, "", "", [])
            args = Namespace(
                dry_run=False, sources=None, exclude_sources=None, quiet_empty=False,
                days=None, test_mail=False, export_json=False, export_archive=False,
                record=False, verbose=False,
            )

            class Mod:
                NAME = "测试来源"
                REGION_SCOPED = True
                STATEFUL = False

                @staticmethod
                def fetch(session, c, since):
                    return [notice("某单位车辆保险公开招标公告", source="zfcg_sh", sid="s1", day=today_str)]

            closed_count = 0
            orig_close = PoliteSession.close

            def tracked_close(self):
                nonlocal closed_count
                closed_count += 1
                return orig_close(self)

            with (
                mock.patch.object(m, "DB_PATH", db_path),
                mock.patch.object(m, "load_config", return_value=cfg),
                mock.patch.object(m, "load_mail_settings", return_value=mail),
                mock.patch.object(m, "wait_for_network", return_value=True),
                mock.patch.object(m, "load_source", return_value=Mod),
                mock.patch.object(m, "enrich_pending", side_effect=lambda rows, *a: rows),
                mock.patch.object(m, "write_preview", return_value=Path(tmp) / "p.html"),
                mock.patch.object(PoliteSession, "close", tracked_close),
            ):
                self.assertEqual(m.run(args), 0)
            self.assertEqual(closed_count, 3)  # root_session + 抓取子 session + prior_session 各关闭 1 次

    def test_fetch_and_prior_share_rate_limit_state(self):
        from argparse import Namespace
        from dataclasses import replace
        import tender_alert.__main__ as m

        today_str = today_cst().isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "t.db"
            cfg = replace(CFG, sources=["ceair"], archive=False)
            mail = MailSettings("", 465, "", "", [])
            args = Namespace(
                dry_run=False, sources=None, exclude_sources=None, quiet_empty=False,
                days=None, test_mail=False, export_json=False, export_archive=False,
                record=False, verbose=False,
            )

            class Mod:
                NAME = "东方航空"
                REGION_SCOPED = True
                STATEFUL = False

                @staticmethod
                def fetch(session, c, since):
                    session.set_host_interval("caigou.ceair.com", 5.0)
                    session.mark_requested("caigou.ceair.com")
                    with session._lock:
                        session._slow["caigou.ceair.com"] = 10.0
                    return [notice("东航某单位车辆保险招标公告", source="ceair", sid="c1", day=today_str)]

            seen_in_prior = {}

            def fake_enrich(rows, _cfg, _store, prior_session):
                seen_in_prior["interval"] = prior_session._host_intervals.get("caigou.ceair.com")
                seen_in_prior["slow"] = prior_session._slow.get("caigou.ceair.com")
                seen_in_prior["last"] = prior_session._last.get("caigou.ceair.com")
                return rows

            with (
                mock.patch.object(m, "DB_PATH", db_path),
                mock.patch.object(m, "load_config", return_value=cfg),
                mock.patch.object(m, "load_mail_settings", return_value=mail),
                mock.patch.object(m, "wait_for_network", return_value=True),
                mock.patch.object(m, "load_source", return_value=Mod),
                mock.patch.object(m, "enrich_pending", side_effect=fake_enrich),
                mock.patch.object(m, "write_preview", return_value=Path(tmp) / "p.html"),
            ):
                self.assertEqual(m.run(args), 0)
            self.assertEqual(seen_in_prior["interval"], 5.0)
            self.assertEqual(seen_in_prior["slow"], 10.0)
            self.assertIsNotNone(seen_in_prior["last"])


class TypedModelsAndHelpersTest(unittest.TestCase):
    def test_models_enums_and_stored_notice_coerce(self):
        from tender_alert.models import NoticeKind, PriorInfo, PriorStatus, SourceReport, StoredNotice

        self.assertEqual(NoticeKind.TENDER, "tender")
        self.assertIsNone(PriorInfo.from_dict({"status": "unknown"}))
        info = PriorInfo.from_dict({
            "status": "found", "date": "2025-11-01", "title": "旧公告",
            "url": "https://e/1", "kind": "result", "winners": ["甲保险公司"],
        })
        assert info is not None
        self.assertEqual(info.status, PriorStatus.FOUND)
        self.assertEqual(info.to_dict()["winners"], ["甲保险公司"])

        with tempfile.TemporaryDirectory() as tmp:
            st = Store(Path(tmp) / "t.db")
            try:
                st.add(notice("某单位车险招标公告", sid="m1", extra={"budget": "30万元", "deadline": "2026-12-20 10:00"}), ["保险", "车险"])
                st.update_extra("zfcg_sh", "m1", {"budget": "30万元", "deadline": "2026-12-20 10:00", "prior": info.to_dict()})
                row = st.pending("2026-10-01")[0]
                sn = StoredNotice.coerce(row)
                self.assertEqual(sn.budget, "30万元")
                self.assertEqual(sn.deadline, "2026-12-20 10:00")
                self.assertEqual(sn.keywords, ("保险", "车险"))
                self.assertEqual(sn["keywords"], "保险,车险")
                assert sn.prior is not None
                self.assertEqual(sn.prior.winners, ("甲保险公司",))
            finally:
                st.db.close()

        rep = SourceReport.coerce({"name": "测试源", "fetched": 5, "new": 1, "archived": 3})
        self.assertEqual(rep.name, "测试源")
        self.assertEqual(rep["archived"], 3)

    def test_load_config_merges_local_override(self):
        from tender_alert.config import load_config

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "config.toml"
            local = Path(tmp) / "config.local.toml"
            base.write_text(
                '[filter]\nkeywords = ["保险"]\nlookback_days = 30\n'
                '[sources]\nenabled = ["zfcg_sh", "ccgp"]\nrequest_interval = 2.0\n',
                encoding="utf-8",
            )
            local.write_text(
                '[filter]\nlookback_days = 14\n'
                '[sources]\nenabled = ["zfcg_sh"]\n',
                encoding="utf-8",
            )
            cfg = load_config(base, local_path=local)
            self.assertEqual(cfg.keywords, ["保险"])
            self.assertEqual(cfg.lookback_days, 14)
            self.assertEqual(cfg.sources, ["zfcg_sh"])

    def test_common_utilities_and_source_plugin_protocol(self):
        from tender_alert.sources import SourcePlugin, invoke_source, zfcg_sh
        from tender_alert.sources._common import RegionMode, extract_purchaser, format_budget, remember_seen

        self.assertIsInstance(zfcg_sh, SourcePlugin)
        self.assertEqual(format_budget("2500000元"), "250万元")
        self.assertEqual(format_budget(500), "500元")
        self.assertEqual(format_budget("760000"), "76万元")
        self.assertEqual(format_budget("详见招标文件"), "详见招标文件")
        self.assertIsNone(format_budget(""))
        self.assertEqual(extract_purchaser("本项目采购人为：上海某测试单位，金额50万。"), "上海某测试单位")
        self.assertEqual(remember_seen(["n1", "n2"], ["o1", "n1", "o2", "o3"], 4), ["n1", "n2", "o1", "o2"])
        self.assertTrue(RegionMode.coerce(True).allows("上海某项目"))
        self.assertFalse(RegionMode.coerce(True).allows("外地某项目"))
        self.assertFalse(RegionMode.coerce("local").allows("北京分公司采购"))

        class DummyStateful:
            NAME = "状态源"
            REGION_SCOPED = True
            STATEFUL = True

            @staticmethod
            def fetch(session, c, since, state, dry_run=False):
                session.sub_health = {"sub:1": ("子站", None)}
                state["ok"] = not dry_run
                return [notice("某单位车险招标公告", sid="d1")]

        sess = type("S", (), {"sub_health": {}})()
        state = {}
        res = invoke_source(DummyStateful, sess, CFG, date(2026, 12, 1), state, dry_run=False)
        self.assertEqual(len(res.notices), 1)
        self.assertEqual(res.sub_health, {"sub:1": ("子站", None)})
        self.assertTrue(state["ok"])


class DailyDigestScheduleTest(unittest.TestCase):
    def test_load_config_parses_daily_send_hour(self):
        from tender_alert.config import load_config

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "config.toml"
            local = Path(tmp) / "config.local.toml"
            base.write_text(
                '[filter]\nkeywords = ["保险"]\n[sources]\nenabled = ["zfcg_sh"]\n[mail]\ndaily_send_hour = 10\n',
                encoding="utf-8",
            )
            self.assertEqual(load_config(base, local_path=local).daily_send_hour, 10)

            for raw_val in ("-1", '""', "false"):
                local.write_text(f"[mail]\ndaily_send_hour = {raw_val}\n", encoding="utf-8")
                self.assertIsNone(load_config(base, local_path=local).daily_send_hour)

            local.write_text("[mail]\ndaily_send_hour = 25\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(base, local_path=local)

    def test_should_send_mail_boundaries(self):
        from argparse import Namespace
        from dataclasses import replace
        from datetime import datetime
        from tender_alert.__main__ import MAIL_SCHEDULE_STATE_KEY, should_send_mail
        from tender_alert.config import CST

        st = Store(Path(":memory:"))
        try:
            args = Namespace(no_mail=False, send_mail=False)
            self.assertTrue(should_send_mail(replace(CFG, daily_send_hour=None), st, args, datetime(2027, 1, 2, 9, 0, tzinfo=CST))[0])

            cfg = replace(CFG, daily_send_hour=10)
            self.assertFalse(should_send_mail(cfg, st, args, datetime(2027, 1, 2, 9, 59, tzinfo=CST))[0])
            self.assertTrue(should_send_mail(cfg, st, args, datetime(2027, 1, 2, 10, 0, tzinfo=CST))[0])
            self.assertFalse(should_send_mail(cfg, st, Namespace(no_mail=True, send_mail=False), datetime(2027, 1, 2, 10, 0, tzinfo=CST))[0])

            st.set_state(MAIL_SCHEDULE_STATE_KEY, {"last_digest_date": "2027-01-02"})
            self.assertFalse(should_send_mail(cfg, st, args, datetime(2027, 1, 2, 15, 0, tzinfo=CST))[0])
            self.assertTrue(should_send_mail(cfg, st, Namespace(no_mail=False, send_mail=True), datetime(2027, 1, 2, 15, 0, tzinfo=CST))[0])
            self.assertTrue(should_send_mail(cfg, st, args, datetime(2027, 1, 3, 10, 0, tzinfo=CST))[0])
        finally:
            st.db.close()

    def _run_at(self, db_path, dt, notices, *, fail_send=False, quiet_empty=False, dry_run=False, send_mail=False, no_mail=False, retry_digest=False):
        from argparse import Namespace
        from dataclasses import replace
        import tender_alert.__main__ as m
        from tender_alert.unsubscribe import SyncResult

        cfg = replace(CFG, sources=["ccgp"], lookback_days=30, daily_send_hour=10)
        mail = MailSettings("smtp.example.com", 465, "bot@example.com", "pw", ["to@example.com"])
        args = Namespace(
            dry_run=dry_run, sources=["ccgp"], exclude_sources=None, quiet_empty=quiet_empty,
            days=None, test_mail=False, export_json=False, export_archive=False,
            record=False, verbose=False, sync_unsubscribe=False, send_mail=send_mail, no_mail=no_mail,
            retry_digest=retry_digest,
        )

        class FakeMod:
            NAME = "中国政府采购网"
            REGION_SCOPED = True
            STATEFUL = False

            @staticmethod
            def fetch(session, c, since):
                return list(notices)

        sent_calls = []

        def fake_send(settings, subject, html, **kw):
            if fail_send:
                raise RuntimeError("smtp down")
            sent_calls.append((subject, html))
            return list(kw.get("recipients") or settings.to)

        with (
            mock.patch.object(m, "DB_PATH", db_path),
            mock.patch.object(m, "load_config", return_value=cfg),
            mock.patch.object(m, "load_mail_settings", return_value=mail),
            mock.patch.object(m, "now_cst", return_value=dt),
            mock.patch.object(m, "today_cst", return_value=dt.date()),
            mock.patch.object(m, "wait_for_network", return_value=True),
            mock.patch.object(m, "load_source", return_value=FakeMod),
            mock.patch.object(m, "enrich_pending", side_effect=lambda rows, *a: rows) as mock_enrich,
            mock.patch.object(m, "sync_imap_subscriptions", return_value=SyncResult()),
            mock.patch.object(m, "send", side_effect=fake_send),
            mock.patch.object(m, "write_preview", return_value=Path(db_path).parent / "preview.html") as mock_preview,
        ):
            code = m.run(args)
        return code, sent_calls, mock_enrich, mock_preview

    def test_three_daily_scrapes_send_one_morning_digest(self):
        from datetime import datetime
        from tender_alert.config import CST

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            n_a = notice("甲单位保险招标公告", source="ccgp", sid="a", day="2027-01-02")
            n_b = notice("乙单位保险招标公告", source="ccgp", sid="b", day="2027-01-02")
            n_c = notice("丙单位保险招标公告", source="ccgp", sid="c", day="2027-01-02")
            n_d = notice("丁单位保险招标公告", source="ccgp", sid="d", day="2027-01-03")

            code, s1, e1, _ = self._run_at(db, datetime(2027, 1, 2, 10, 0, tzinfo=CST), [n_a])
            self.assertEqual(code, 0)
            self.assertEqual(len(s1), 1)
            self.assertIn("甲单位保险招标公告", s1[0][1])
            e1.assert_called_once()

            code, s2, e2, _ = self._run_at(db, datetime(2027, 1, 2, 15, 0, tzinfo=CST), [n_b])
            self.assertEqual(code, 0)
            self.assertEqual(s2, [])
            e2.assert_not_called()

            code, s3, e3, _ = self._run_at(db, datetime(2027, 1, 2, 22, 0, tzinfo=CST), [n_c])
            self.assertEqual(code, 0)
            self.assertEqual(s3, [])
            e3.assert_not_called()

            code, s4, e4, _ = self._run_at(db, datetime(2027, 1, 3, 10, 0, tzinfo=CST), [n_d])
            self.assertEqual(code, 0)
            self.assertEqual(len(s4), 1)
            self.assertEqual(s4[0][0], "上海保险招标提醒：3 条新公告")
            for title in ("乙单位", "丙单位", "丁单位"):
                self.assertIn(title, s4[0][1])
            self.assertNotIn("甲单位", s4[0][1])
            e4.assert_called_once()

    def test_failed_morning_send_retries_at_afternoon_run(self):
        from datetime import datetime
        from tender_alert.config import CST

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            n_a = notice("甲单位保险招标公告", source="ccgp", sid="a", day="2027-01-02")
            with self.assertLogs("tender_alert", "ERROR"):
                code, s1, _, _ = self._run_at(db, datetime(2027, 1, 2, 10, 0, tzinfo=CST), [n_a], fail_send=True)
            self.assertEqual(code, 1)
            self.assertEqual(s1, [])

            code, s2, _, _ = self._run_at(db, datetime(2027, 1, 2, 15, 0, tzinfo=CST), [])
            self.assertEqual(code, 0)
            self.assertEqual(len(s2), 1)

            code, s3, _, _ = self._run_at(db, datetime(2027, 1, 2, 22, 0, tzinfo=CST), [])
            self.assertEqual(code, 0)
            self.assertEqual(s3, [])

    def test_quiet_empty_marks_digest_done_and_dry_run_still_previews(self):
        from datetime import datetime
        from tender_alert.config import CST

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            code, s1, _, _ = self._run_at(db, datetime(2027, 1, 2, 10, 0, tzinfo=CST), [], quiet_empty=True)
            self.assertEqual(code, 0)
            self.assertEqual(s1, [])

            n_b = notice("乙单位保险招标公告", source="ccgp", sid="b", day="2027-01-02")
            code, s2, _, _ = self._run_at(db, datetime(2027, 1, 2, 15, 0, tzinfo=CST), [n_b], quiet_empty=True)
            self.assertEqual(code, 0)
            self.assertEqual(s2, [])

            code, s3, _, prev = self._run_at(db, datetime(2027, 1, 2, 16, 0, tzinfo=CST), [], dry_run=True)
            self.assertEqual(code, 0)
            self.assertEqual(s3, [])
            prev.assert_called_once()

    def test_retry_digest_skips_when_morning_succeeded(self):
        from datetime import datetime
        import tender_alert.__main__ as m
        from tender_alert.config import CST

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            n_a = notice("甲单位保险招标公告", source="ccgp", sid="a", day="2027-01-02")
            code, s1, _, _ = self._run_at(db, datetime(2027, 1, 2, 10, 0, tzinfo=CST), [n_a])
            self.assertEqual(code, 0)
            self.assertEqual(len(s1), 1)

            cfg = m.load_config()
            from dataclasses import replace
            cfg = replace(cfg, sources=["ccgp"], daily_send_hour=10)
            args = m.parse_args.__globals__["argparse"].Namespace(
                dry_run=False, sources=["ccgp"], exclude_sources=None, quiet_empty=False,
                days=None, test_mail=False, export_json=False, export_archive=False,
                record=False, verbose=False, sync_unsubscribe=False, send_mail=False, no_mail=False,
                retry_digest=True,
            )
            with (
                mock.patch.object(m, "DB_PATH", db),
                mock.patch.object(m, "load_config", return_value=cfg),
                mock.patch.object(m, "load_mail_settings", return_value=MailSettings("smtp.example.com", 465, "b@e.com", "p", ["t@e.com"])),
                mock.patch.object(m, "today_cst", return_value=datetime(2027, 1, 2, 11, 0, tzinfo=CST).date()),
                mock.patch.object(m, "wait_for_network") as mock_net,
                mock.patch.object(m, "load_source") as mock_src,
                mock.patch.object(m, "send") as mock_send,
            ):
                self.assertEqual(m.run(args), 0)
                mock_net.assert_not_called()
                mock_src.assert_not_called()
                mock_send.assert_not_called()

    def test_retry_digest_sends_at_eleven_when_morning_failed(self):
        from datetime import datetime
        from tender_alert.config import CST

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            n_a = notice("甲单位保险招标公告", source="ccgp", sid="a", day="2027-01-02")
            with self.assertLogs("tender_alert", "ERROR"):
                code, s1, _, _ = self._run_at(db, datetime(2027, 1, 2, 10, 0, tzinfo=CST), [n_a], fail_send=True)
            self.assertEqual(code, 1)
            self.assertEqual(s1, [])

            code, s2, _, _ = self._run_at(db, datetime(2027, 1, 2, 11, 0, tzinfo=CST), [], retry_digest=True)
            self.assertEqual(code, 0)
            self.assertEqual(len(s2), 1)
            self.assertIn("甲单位保险招标公告", s2[0][1])

            code, s3, _, _ = self._run_at(db, datetime(2027, 1, 2, 15, 0, tzinfo=CST), [])
            self.assertEqual(code, 0)
            self.assertEqual(s3, [])


if __name__ == "__main__":
    unittest.main()
