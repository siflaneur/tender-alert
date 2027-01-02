import email
from email.message import EmailMessage
from pathlib import Path
import smtplib
import tempfile
import unittest
from argparse import Namespace
from dataclasses import replace
from unittest import mock

from tender_alert import __main__ as cli
from tender_alert.config import Config, MailSettings, load_mail_settings
from tender_alert.mailer import build_html, send
from tender_alert.store import Store
from tender_alert.unsubscribe import (
    IMAP_STATE_KEY,
    RESUBSCRIBE_BODY,
    RESUBSCRIBE_SUBJECT,
    UNSUBSCRIBE_BODY,
    UNSUBSCRIBE_SUBJECT,
    SubscriptionEvent,
    SubscriptionStatus,
    SyncResult,
    build_admin_notification_html,
    build_list_unsubscribe_header,
    build_mailto_url,
    build_user_confirmation_html,
    parse_subscription_command,
    strip_quoted_reply,
    sync_imap_subscriptions,
)


def make_raw_email(
    sender: str,
    subject: str,
    body: str = "",
    *,
    date_header: str = "Sat, 02 Jan 2027 10:15:00 +0800",
    headers: dict[str, str] | None = None,
    html_body: str | None = None,
) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "bot@example.com"
    msg["Subject"] = subject
    msg["Date"] = date_header
    for k, v in (headers or {}).items():
        msg[k] = v
    if html_body is not None:
        msg.set_content(html_body, subtype="html", charset="utf-8")
    else:
        msg.set_content(body, charset="utf-8")
    return msg.as_bytes()


class FakeIMAP:
    def __init__(self, messages: dict[int, bytes], uidvalidity: str = "1001", fail_login: Exception | None = None):
        self.messages = messages
        self.uidvalidity = uidvalidity
        self.fail_login = fail_login
        self.selected_readonly = None
        self.closed = False
        self.logged_out = False
        self.commands: list[tuple] = []

    def login(self, user, password):
        if self.fail_login:
            raise self.fail_login
        return ("OK", [b"logged in"])

    def _simple_command(self, name, *args):
        self.commands.append((name, *args))
        return "OK"

    def select(self, mailbox="INBOX", readonly=False):
        self.selected_readonly = readonly
        return ("OK", [str(len(self.messages)).encode()])

    def response(self, code):
        if code == "UIDVALIDITY":
            return (code, [self.uidvalidity.encode()])
        return (code, [None])

    def status(self, mailbox, names):
        return ("OK", [f'INBOX (UIDVALIDITY {self.uidvalidity})'.encode()])

    def uid(self, cmd, *args):
        self.commands.append(("UID", cmd, *args))
        if cmd == "SEARCH":
            if len(args) >= 2 and args[1].startswith("UID "):
                spec = args[1][4:]
                start = int(spec.split(":")[0])
                # 模拟 RFC 3501：范围超出最大 UID 时服务端仍可能返回最大 UID
                matched = [u for u in sorted(self.messages) if u >= start]
                if not matched and self.messages:
                    matched = [max(self.messages)]
                return ("OK", [" ".join(str(u) for u in matched).encode()])
            return ("OK", [" ".join(str(u) for u in sorted(self.messages)).encode()])
        if cmd == "FETCH":
            uid = int(args[0])
            raw = self.messages[uid]
            return ("OK", [(f"{uid} (BODY[] {{{len(raw)}}}".encode(), raw), b")"])
        raise AssertionError(f"unexpected UID command: {cmd} {args}")

    def close(self):
        self.closed = True

    def logout(self):
        self.logged_out = True


class UnsubscribeParseTest(unittest.TestCase):
    KNOWN = {"alice@example.com", "bob@example.com"}

    def test_mailto_and_header_encode_chinese(self):
        url = build_mailto_url("bot@example.com", UNSUBSCRIBE_SUBJECT, UNSUBSCRIBE_BODY)
        self.assertTrue(url.startswith("mailto:bot@example.com?subject="))
        self.assertIn("&body=", url)
        self.assertEqual(build_list_unsubscribe_header("bot@example.com"), f"<{url}>")

    def test_strip_quoted_reply_removes_original_footer(self):
        text = "收到，谢谢\n\n------------------ Original ------------------\n如需退订，可点击取消订阅或直接回复「退订」。"
        self.assertEqual(strip_quoted_reply(text), "收到，谢谢")

    def test_quoted_unsubscribe_text_does_not_trigger_unsubscribe(self):
        raw = make_raw_email(
            "Alice <ALICE@example.com>",
            "Re: 上海保险招标提醒：2 条新公告",
            "收到，挺好的\n\n-----原始邮件-----\n发件人: 招标提醒 <bot@example.com>\n如需退订，可回复「退订」。",
        )
        self.assertIsNone(parse_subscription_command(raw, self.KNOWN))

    def test_reply_unsubscribe_and_resubscribe(self):
        raw_unsub = make_raw_email(
            "Alice <ALICE@example.com>",
            "Re: 上海保险招标提醒：1 条新公告",
            "退订\n\n> 由 tender-alert 自动发送。如需退订，可回复「退订」。",
        )
        ev1 = parse_subscription_command(raw_unsub, self.KNOWN, uid=7)
        self.assertIsNotNone(ev1)
        self.assertEqual(ev1.email, "alice@example.com")
        self.assertEqual(ev1.action, SubscriptionStatus.UNSUBSCRIBED)
        self.assertEqual(ev1.uid, 7)

        raw_resub = make_raw_email("bob@example.com", "恢复订阅招标提醒", "恢复订阅")
        ev2 = parse_subscription_command(raw_resub, self.KNOWN, uid=8)
        self.assertIsNotNone(ev2)
        self.assertEqual(ev2.email, "bob@example.com")
        self.assertEqual(ev2.action, SubscriptionStatus.SUBSCRIBED)

    def test_ignores_unknown_sender_and_self_or_auto_reply(self):
        unknown = make_raw_email("stranger@example.com", "退订招标提醒", "退订")
        self.assertIsNone(parse_subscription_command(unknown, self.KNOWN))

        self_mail = make_raw_email(
            "alice@example.com", "退订招标提醒", "退订", headers={"X-Tender-Alert": "1"}
        )
        self.assertIsNone(parse_subscription_command(self_mail, self.KNOWN))

        auto_reply = make_raw_email(
            "alice@example.com", "退订", "退订", headers={"Auto-Submitted": "auto-replied"}
        )
        self.assertIsNone(parse_subscription_command(auto_reply, self.KNOWN))

    def test_html_only_email_unsubscribe(self):
        raw = make_raw_email("alice@example.com", "反馈", html_body="<p>请取消订阅</p>")
        ev = parse_subscription_command(raw, self.KNOWN)
        self.assertIsNotNone(ev)
        self.assertEqual(ev.action, SubscriptionStatus.UNSUBSCRIBED)


class ConfigAndStoreSubscriptionTest(unittest.TestCase):
    def test_load_mail_settings_derives_imap_and_admin(self):
        env = {
            "SMTP_HOST": "smtp.qq.com",
            "SMTP_PORT": "465",
            "SMTP_USER": "bot@qq.com",
            "SMTP_PASSWORD": "secret",
            "MAIL_TO": "a@example.com, b@example.com",
        }
        with mock.patch("tender_alert.config.load_dotenv"), mock.patch.dict("os.environ", env, clear=True):
            ms = load_mail_settings()
        self.assertEqual(ms.imap_host, "imap.qq.com")
        self.assertEqual(ms.imap_port, 993)
        self.assertEqual(ms.admin_email, "bot@qq.com")
        self.assertTrue(ms.imap_configured)

        env_off = {**env, "IMAP_SYNC": "0", "ADMIN_EMAIL": "admin@example.com"}
        with mock.patch("tender_alert.config.load_dotenv"), mock.patch.dict("os.environ", env_off, clear=True):
            ms_off = load_mail_settings()
        self.assertFalse(ms_off.imap_configured)
        self.assertEqual(ms_off.admin_email, "admin@example.com")

    def test_store_subscription_crud_and_scratch_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            st = Store(db)
            self.assertTrue(st.set_subscription("Alice@Example.com", "unsubscribed", source="imap", reason="退订"))
            self.assertFalse(st.set_subscription("alice@example.com", "unsubscribed", source="cli"))
            self.assertEqual(st.unsubscribed_emails(), {"alice@example.com"})
            self.assertEqual(len(st.list_subscriptions()), 1)
            st.db.close()

            scratch = Store(db, scratch=True)
            self.assertEqual(scratch.unsubscribed_emails(), {"alice@example.com"})
            self.assertTrue(scratch.set_subscription("alice@example.com", "subscribed", source="cli"))
            scratch.db.close()

            reopened = Store(db)
            self.assertEqual(reopened.unsubscribed_emails(), {"alice@example.com"})
            reopened.db.close()


class ImapSyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "t.db"
        self.store = Store(self.db)
        self.mail = MailSettings(
            host="smtp.163.com",
            port=465,
            user="bot@163.com",
            password="pw",
            to=["alice@example.com", "bob@example.com"],
            imap_host="imap.163.com",
            imap_port=993,
            admin_email="admin@example.com",
        )

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def test_sync_readonly_uid_cursor_and_net_transition(self):
        msgs = {
            10: make_raw_email("alice@example.com", "退订招标提醒", "退订"),
            11: make_raw_email("bob@example.com", "退订", "退订"),
            12: make_raw_email("bob@example.com", "恢复订阅", "恢复订阅"),
        }
        fake1 = FakeIMAP(msgs, uidvalidity="42")
        res1 = sync_imap_subscriptions(self.mail, self.store, imap_factory=lambda *a, **kw: fake1)
        self.assertTrue(fake1.selected_readonly)
        self.assertTrue(fake1.closed and fake1.logged_out)
        self.assertIsNone(res1.error)
        self.assertEqual(res1.scanned, 3)
        self.assertEqual([e.email for e in res1.unsubscribed], ["alice@example.com"])
        self.assertEqual(res1.resubscribed, [])
        self.assertEqual(self.store.unsubscribed_emails(), {"alice@example.com"})
        self.assertEqual(self.store.get_state(IMAP_STATE_KEY), {"uidvalidity": "42", "last_uid": 12})
        # 163 邮箱发送 ID 命令
        self.assertTrue(any(c[0] == "ID" for c in fake1.commands))

        # 第二次增量同步：无新邮件时 RFC 3501 可能仍返回 UID 12，必须过滤掉
        fake2 = FakeIMAP(msgs, uidvalidity="42")
        res2 = sync_imap_subscriptions(self.mail, self.store, imap_factory=lambda *a, **kw: fake2)
        self.assertEqual(res2.scanned, 0)
        self.assertEqual(res2.unsubscribed, [])
        self.assertEqual(res2.resubscribed, [])

        # 新邮件 UID 15：Alice 恢复订阅
        msgs[15] = make_raw_email("alice@example.com", RESUBSCRIBE_SUBJECT, RESUBSCRIBE_BODY)
        fake3 = FakeIMAP(msgs, uidvalidity="42")
        res3 = sync_imap_subscriptions(self.mail, self.store, imap_factory=lambda *a, **kw: fake3)
        self.assertEqual(res3.scanned, 1)
        self.assertEqual([e.email for e in res3.resubscribed], ["alice@example.com"])
        self.assertEqual(self.store.unsubscribed_emails(), set())

    def test_sync_graceful_degradation_on_imap_error(self):
        fake = FakeIMAP({}, fail_login=OSError("network down"))
        with self.assertLogs("tender_alert.unsubscribe", "WARNING"):
            res = sync_imap_subscriptions(self.mail, self.store, imap_factory=lambda *a, **kw: fake)
        self.assertIn("OSError", res.error)
        self.assertEqual(res.unsubscribed, [])


class MailerAndCliUnsubscribeTest(unittest.TestCase):
    def test_build_html_footer_and_templates(self):
        html_plain = build_html([], [], {})
        self.assertIn("由 tender-alert 自动发送。</p>", html_plain)
        self.assertNotIn("取消订阅", html_plain)

        html_unsub = build_html([], [], {}, unsubscribe_email="bot@example.com")
        self.assertIn("取消订阅", html_unsub)
        self.assertIn("mailto:bot@example.com?subject=", html_unsub)

        ev = SubscriptionEvent("alice@example.com", SubscriptionStatus.UNSUBSCRIBED, "2027-01-02T10:00:00", "退订")
        u_subj, u_html = build_user_confirmation_html(ev, "bot@example.com")
        self.assertIn("已取消订阅", u_subj)
        self.assertIn("重新订阅", u_html)

        a_subj, a_html = build_admin_notification_html(SyncResult(unsubscribed=[ev]), 1, 2)
        self.assertIn("取消订阅", a_subj)
        self.assertIn("alice@example.com", a_html)
        self.assertIn("<b>1</b> / 2", a_html)

    def test_send_delivers_individually_with_headers(self):
        mail = MailSettings("smtp.example.com", 465, "bot@example.com", "pw", ["a@example.com", "b@example.com"])
        header = build_list_unsubscribe_header("bot@example.com")
        with mock.patch("smtplib.SMTP_SSL") as smtp:
            sent = send(mail, "测试", "<p>hi</p>", recipients=["a@example.com", "b@example.com"], list_unsubscribe=header)
            self.assertEqual(sent, ["a@example.com", "b@example.com"])
            self.assertEqual(smtp.return_value.sendmail.call_count, 2)
            for idx, expected_rcpt in enumerate(("a@example.com", "b@example.com")):
                args = smtp.return_value.sendmail.call_args_list[idx].args
                self.assertEqual(args[1], [expected_rcpt])
                parsed = email.message_from_string(args[2])
                self.assertEqual(parsed["To"], expected_rcpt)
                self.assertEqual(parsed["X-Tender-Alert"], "1")
                self.assertEqual(parsed["List-Unsubscribe"], header)

    def test_send_partial_failure_still_delivers_others(self):
        mail = MailSettings("smtp.example.com", 465, "bot@example.com", "pw", ["a@example.com", "b@example.com"])
        with mock.patch("smtplib.SMTP_SSL") as smtp, self.assertLogs("tender_alert.mailer", "WARNING"):
            smtp.return_value.sendmail.side_effect = [smtplib.SMTPRecipientsRefused({}), {}]
            sent = send(mail, "测试", "<p>hi</p>")
            self.assertEqual(sent, ["b@example.com"])

    def test_all_unsubscribed_skips_alert_send_and_keeps_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            st = Store(db)
            st.set_subscription("to@example.com", "unsubscribed", source="cli")
            st.db.close()

            cfg = Config(
                keywords=["保险"], exclude=[], regions=["上海"], kinds=["tender"],
                lookback_days=7, sources=["ccgp"], request_interval=0, failure_threshold=3,
            )
            mail = MailSettings("smtp.example.com", 465, "bot@example.com", "pw", ["to@example.com"])
            args = Namespace(
                dry_run=False, sources=["ccgp"], quiet_empty=False,
                days=None, test_mail=False, export_json=False, export_archive=False,
                record=False, verbose=False, sync_unsubscribe=False,
            )

            class FakeMod:
                NAME = "中国政府采购网"
                REGION_SCOPED = True
                STATEFUL = False

                @staticmethod
                def fetch(session, c, since):
                    return []

            with (
                mock.patch.object(cli, "DB_PATH", db),
                mock.patch.object(cli, "load_config", return_value=cfg),
                mock.patch.object(cli, "load_mail_settings", return_value=mail),
                mock.patch.object(cli, "wait_for_network", return_value=True),
                mock.patch.object(cli, "load_source", return_value=FakeMod),
                mock.patch.object(cli, "sync_imap_subscriptions", return_value=SyncResult()),
                mock.patch.object(cli, "send") as mock_send,
                self.assertLogs("tender_alert", "WARNING") as logs,
            ):
                code = cli.run(args)
            self.assertEqual(code, 0)
            mock_send.assert_not_called()
            self.assertIn("所有配置收件人均已取消订阅", "\n".join(logs.output))

    def test_cli_subscriber_management_and_sync_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            mail = MailSettings(
                "smtp.example.com", 465, "bot@example.com", "pw",
                ["alice@example.com", "bob@example.com"],
                imap_host="imap.example.com", imap_port=993, admin_email="admin@example.com",
            )
            with (
                mock.patch.object(cli, "DB_PATH", db),
                mock.patch.object(cli, "load_mail_settings", return_value=mail),
                mock.patch("builtins.print") as mock_print,
            ):
                self.assertEqual(cli._cmd_set_subscription(["alice@example.com"], "unsubscribed"), 0)
                self.assertEqual(cli._cmd_list_subscribers(), 0)
                out = "\n".join(str(c.args[0]) for c in mock_print.call_args_list)
                self.assertIn("alice@example.com：已退订", out)
                self.assertIn("bob@example.com：已订阅", out)
                self.assertEqual(cli._cmd_set_subscription(["alice@example.com"], "subscribed"), 0)

            ev = SubscriptionEvent("alice@example.com", SubscriptionStatus.UNSUBSCRIBED, "2027-01-02T10:00:00", "退订")
            sync_res = SyncResult(unsubscribed=[ev], scanned=1)
            args = Namespace(
                dry_run=False, days=None, test_mail=False, sync_unsubscribe=True,
                sources=None, exclude_sources=None, quiet_empty=False, record=False, verbose=False,
            )
            with (
                mock.patch.object(cli, "DB_PATH", db),
                mock.patch.object(cli, "load_config", return_value=replace(Config(["保险"], [], ["上海"], ["tender"], 7, [], 0, 3))),
                mock.patch.object(cli, "load_mail_settings", return_value=mail),
                mock.patch.object(cli, "sync_imap_subscriptions", return_value=sync_res),
                mock.patch.object(cli, "send") as mock_send,
            ):
                self.assertEqual(cli.run(args), 0)
            # 1 封给退订人确认 + 1 封给管理员通知
            self.assertEqual(mock_send.call_count, 2)
            self.assertEqual(mock_send.call_args_list[0].kwargs["recipients"], ["alice@example.com"])
            self.assertEqual(mock_send.call_args_list[1].kwargs["recipients"], ["admin@example.com"])


if __name__ == "__main__":
    unittest.main()
