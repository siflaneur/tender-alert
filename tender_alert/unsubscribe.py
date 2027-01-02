"""邮件退订 / 恢复订阅：mailto 生成、邮件回复解析、IMAP 只读同步及通知模板。"""

from dataclasses import dataclass, field
from datetime import timedelta
import email
import email.policy
from email.utils import parseaddr, parsedate_to_datetime
from enum import StrEnum
from html import escape
import imaplib
import logging
import re
from urllib.parse import quote

from bs4 import BeautifulSoup

from .config import CST, MailSettings, iso_now_cst, today_cst

log = logging.getLogger(__name__)

IMAP_STATE_KEY = "_imap_unsubscribe"
UNSUBSCRIBE_SUBJECT = "退订招标提醒"
UNSUBSCRIBE_BODY = "退订"
RESUBSCRIBE_SUBJECT = "恢复订阅招标提醒"
RESUBSCRIBE_BODY = "恢复订阅"

_EN_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_REPLY_PREFIX_RE = re.compile(r"^\s*(?:(?:re|fw|fwd|回复|转发)\s*[:：]\s*)+", re.IGNORECASE)
_QUOTE_BOUNDARY_RE = re.compile(
    r"^\s*(?:>|-----+\s*原始邮件\s*-----+|---+\s*Original(?:\s+Message)?\s*---+|\s*On .+ wrote:\s*$|\s*在 .+ 写道[：:]\s*$|(?:发件人|From)\s*[:：]|由\s*tender-alert\s*自动发送)",
    re.IGNORECASE,
)
_RESUBSCRIBE_SUBJECT_RE = re.compile(r"(?:恢复订阅|重新订阅|继续订阅|\bresubscribe\b)", re.IGNORECASE)
_UNSUBSCRIBE_SUBJECT_RE = re.compile(r"(?:退订|取消订阅|\bunsubscribe\b)", re.IGNORECASE)
_RESUBSCRIBE_BODY_RE = re.compile(r"(?:恢复订阅|重新订阅|继续订阅|\bresubscribe\b)", re.IGNORECASE)
_UNSUBSCRIBE_BODY_RE = re.compile(r"(?:退订|取消订阅|不再接收|停止接收|\bunsubscribe\b)", re.IGNORECASE)
_UIDVALIDITY_RE = re.compile(r"UIDVALIDITY\s+(\d+)", re.IGNORECASE)


class SubscriptionStatus(StrEnum):
    SUBSCRIBED = "subscribed"
    UNSUBSCRIBED = "unsubscribed"


@dataclass(slots=True)
class SubscriptionEvent:
    email: str
    action: SubscriptionStatus
    timestamp: str
    subject: str
    uid: int = 0


@dataclass(slots=True)
class SyncResult:
    unsubscribed: list[SubscriptionEvent] = field(default_factory=list)
    resubscribed: list[SubscriptionEvent] = field(default_factory=list)
    scanned: int = 0
    error: str | None = None


def normalize_email(addr: str) -> str:
    return parseaddr(addr or "")[1].strip().lower()


def build_mailto_url(sender: str, subject: str, body: str) -> str:
    return f"mailto:{sender}?subject={quote(subject)}&body={quote(body)}"


def build_list_unsubscribe_header(sender: str) -> str:
    return f"<{build_mailto_url(sender, UNSUBSCRIBE_SUBJECT, UNSUBSCRIBE_BODY)}>"


def strip_quoted_reply(text: str) -> str:
    """只保留引用分隔符之前的用户新输入正文，避免原邮件页脚的「退订」字样造成误判。"""
    kept: list[str] = []
    for raw_line in (text or "").splitlines():
        if _QUOTE_BOUNDARY_RE.search(raw_line):
            break
        line = raw_line.strip()
        if line:
            kept.append(line)
            if len(kept) >= 10:
                break
    return "\n".join(kept)[:400]


def _extract_body_text(msg: email.message.EmailMessage) -> str:
    plain_parts: list[str] = []
    html_parts: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_disposition() == "attachment":
                continue
            ctype = part.get_content_type()
            try:
                content = part.get_content()
            except (LookupError, UnicodeDecodeError, KeyError):
                continue
            if not isinstance(content, str):
                continue
            if ctype == "text/plain":
                plain_parts.append(content)
            elif ctype == "text/html":
                html_parts.append(content)
    else:
        try:
            content = msg.get_content()
        except (LookupError, UnicodeDecodeError, KeyError):
            content = ""
        if isinstance(content, str):
            if msg.get_content_type() == "text/html":
                html_parts.append(content)
            else:
                plain_parts.append(content)
    if plain_parts:
        return "\n".join(plain_parts)
    if html_parts:
        return BeautifulSoup("\n".join(html_parts), "lxml").get_text("\n")
    return ""


def _parse_msg_timestamp(date_header: str | None) -> str:
    if date_header:
        try:
            dt = parsedate_to_datetime(date_header)
            if dt.tzinfo is not None:
                dt = dt.astimezone(CST).replace(tzinfo=None)
            return dt.isoformat(timespec="seconds")
        except (TypeError, ValueError, IndexError):
            pass
    return iso_now_cst()


def parse_subscription_command(raw_bytes: bytes, known_recipients: set[str], uid: int = 0) -> SubscriptionEvent | None:
    """解析一封原始邮件是否为已知收件人发来的退订 / 恢复订阅指令。"""
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    if msg.get("X-Tender-Alert"):
        return None
    auto_submitted = str(msg.get("Auto-Submitted") or "").strip().lower()
    if auto_submitted and auto_submitted != "no":
        return None

    sender = normalize_email(str(msg.get("From") or ""))
    if not sender or "mailer-daemon" in sender or "postmaster" in sender:
        return None
    if sender not in known_recipients:
        return None

    subject = str(msg.get("Subject") or "").strip()
    clean_subject = _REPLY_PREFIX_RE.sub("", subject).strip()

    action: SubscriptionStatus | None = None
    if _RESUBSCRIBE_SUBJECT_RE.search(clean_subject):
        action = SubscriptionStatus.SUBSCRIBED
    elif _UNSUBSCRIBE_SUBJECT_RE.search(clean_subject):
        action = SubscriptionStatus.UNSUBSCRIBED
    else:
        reply_body = strip_quoted_reply(_extract_body_text(msg))
        if _RESUBSCRIBE_BODY_RE.search(reply_body):
            action = SubscriptionStatus.SUBSCRIBED
        elif _UNSUBSCRIBE_BODY_RE.search(reply_body):
            action = SubscriptionStatus.UNSUBSCRIBED

    if action is None:
        return None

    ts = _parse_msg_timestamp(str(msg.get("Date") or "") or None)
    return SubscriptionEvent(email=sender, action=action, timestamp=ts, subject=subject[:120], uid=uid)


def _extract_raw_bytes(fetch_data) -> bytes | None:
    for item in fetch_data or ():
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            return bytes(item[1])
    return None


def _parse_uids(search_data) -> list[int]:
    if not search_data or not search_data[0]:
        return []
    raw = search_data[0]
    text = raw.decode("ascii", errors="ignore") if isinstance(raw, (bytes, bytearray)) else str(raw)
    return sorted({int(tok) for tok in text.split() if tok.isdigit()})


def _read_uidvalidity(client) -> str:
    try:
        _, vals = client.response("UIDVALIDITY")
        if vals and vals[0]:
            v = vals[0]
            return v.decode("ascii", errors="ignore").strip() if isinstance(v, (bytes, bytearray)) else str(v).strip()
    except (imaplib.IMAP4.error, AttributeError):
        pass
    try:
        typ, data = client.status("INBOX", "(UIDVALIDITY)")
        if typ == "OK" and data and data[0]:
            raw = data[0].decode("ascii", errors="ignore") if isinstance(data[0], (bytes, bytearray)) else str(data[0])
            m = _UIDVALIDITY_RE.search(raw)
            if m:
                return m.group(1)
    except (imaplib.IMAP4.error, AttributeError):
        pass
    return ""


def _record_net_event(result: SyncResult, event: SubscriptionEvent, initial_unsub: set[str]) -> None:
    """同一批邮件里若先退订又恢复（或反之），只保留相对于批次开始前的净变更事件。"""
    result.unsubscribed = [e for e in result.unsubscribed if e.email != event.email]
    result.resubscribed = [e for e in result.resubscribed if e.email != event.email]
    initial_status = SubscriptionStatus.UNSUBSCRIBED if event.email in initial_unsub else SubscriptionStatus.SUBSCRIBED
    if event.action == initial_status:
        return
    if event.action == SubscriptionStatus.UNSUBSCRIBED:
        result.unsubscribed.append(event)
    else:
        result.resubscribed.append(event)


def sync_imap_subscriptions(
    mail: MailSettings,
    store,
    *,
    lookback_days: int = 30,
    max_messages: int = 200,
    imap_factory=imaplib.IMAP4_SSL,
) -> SyncResult:
    """通过 IMAP 只读模式同步收件箱中的退订 / 恢复订阅邮件。

    使用 readonly=True 与 BODY.PEEK[]，不会改变邮件已读状态，便于多端共享同一发信邮箱。
    """
    result = SyncResult()
    if not mail.imap_configured:
        return result

    known = {normalize_email(a) for a in mail.to if normalize_email(a)}
    if not known:
        return result

    client = None
    try:
        client = imap_factory(mail.imap_host, mail.imap_port, timeout=20)
        client.login(mail.user, mail.password)
        if mail.imap_host.lower().endswith(("163.com", "126.com", "yeah.net")):
            try:
                client._simple_command("ID", '("name" "tender-alert" "version" "1.0")')
            except Exception:
                pass
        client.select("INBOX", readonly=True)
        uidvalidity = _read_uidvalidity(client)
        state = store.get_state(IMAP_STATE_KEY)
        last_uid = int(state.get("last_uid") or 0)

        if uidvalidity and uidvalidity == state.get("uidvalidity") and last_uid > 0:
            _, data = client.uid("SEARCH", None, f"UID {last_uid + 1}:*")
            uids = [u for u in _parse_uids(data) if u > last_uid]
        else:
            since_day = today_cst() - timedelta(days=lookback_days)
            since_str = f"{since_day.day:02d}-{_EN_MONTHS[since_day.month - 1]}-{since_day.year}"
            _, data = client.uid("SEARCH", None, "SINCE", since_str)
            uids = _parse_uids(data)[-max_messages:]
            last_uid = 0

        initial_unsub = store.unsubscribed_emails()
        new_last_uid = last_uid
        for uid in uids:
            result.scanned += 1
            typ, fetch_data = client.uid("FETCH", str(uid), "(BODY.PEEK[])")
            if uid > new_last_uid:
                new_last_uid = uid
            if typ != "OK":
                continue
            raw = _extract_raw_bytes(fetch_data)
            if not raw:
                continue
            event = parse_subscription_command(raw, known, uid=uid)
            if event is None:
                continue
            changed = store.set_subscription(
                event.email,
                event.action.value,
                source="imap",
                reason=event.subject,
                updated_at=event.timestamp,
            )
            if changed:
                _record_net_event(result, event, initial_unsub)

        if new_last_uid > 0:
            store.set_state(IMAP_STATE_KEY, {"uidvalidity": uidvalidity, "last_uid": new_last_uid})
    except (imaplib.IMAP4.error, OSError, TimeoutError) as exc:
        log.warning("IMAP 同步退订状态失败（本次继续使用本地订阅名单）：%s: %s", type(exc).__name__, exc)
        result.error = f"{type(exc).__name__}: {exc}"
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
            try:
                client.logout()
            except Exception:
                pass
    return result


def build_user_confirmation_html(event: SubscriptionEvent, sender_email: str) -> tuple[str, str]:
    """生成给退订/恢复订阅收件人的确认邮件 (subject, html)。"""
    addr = escape(event.email)
    if event.action == SubscriptionStatus.UNSUBSCRIBED:
        mailto = build_mailto_url(sender_email, RESUBSCRIBE_SUBJECT, RESUBSCRIBE_BODY)
        subject = "招标提醒：已取消订阅"
        html = (
            "<div style=\"font-family:'Microsoft YaHei',sans-serif;font-size:14px;color:#222\">"
            f"<p>你好，邮箱 <b>{addr}</b> 已成功取消接收「上海保险招标提醒」邮件。</p>"
            f'<p>如以后需要重新接收，点击 <a href="{escape(mailto, quote=True)}">重新订阅</a> '
            "或直接回复「恢复订阅」即可。</p>"
            '<p style="color:#888;font-size:12px">由 tender-alert 自动发送。</p></div>'
        )
        return subject, html

    mailto = build_mailto_url(sender_email, UNSUBSCRIBE_SUBJECT, UNSUBSCRIBE_BODY)
    subject = "招标提醒：已恢复订阅"
    html = (
        "<div style=\"font-family:'Microsoft YaHei',sans-serif;font-size:14px;color:#222\">"
        f"<p>你好，邮箱 <b>{addr}</b> 已重新恢复接收「上海保险招标提醒」邮件。</p>"
        f'<p>如需再次退订，可随时点击 <a href="{escape(mailto, quote=True)}">取消订阅</a> '
        "或回复「退订」。</p>"
        '<p style="color:#888;font-size:12px">由 tender-alert 自动发送。</p></div>'
    )
    return subject, html


def build_admin_notification_html(sync: SyncResult, active_count: int, total_count: int) -> tuple[str, str]:
    """生成给管理员的收件人订阅状态变更通知 (subject, html)。"""
    if sync.unsubscribed and not sync.resubscribed:
        subject = "招标提醒：有收件人取消订阅"
    else:
        subject = "招标提醒：收件人订阅状态变更通知"

    parts = ["<div style=\"font-family:'Microsoft YaHei',sans-serif;font-size:14px;color:#222\">"]
    if sync.unsubscribed:
        parts.append("<p><b>已取消订阅：</b></p><ul>")
        for ev in sync.unsubscribed:
            parts.append(
                f"<li>{escape(ev.email)}（{escape(ev.timestamp)}，邮件主题：{escape(ev.subject or '无')}）</li>"
            )
        parts.append("</ul>")
    if sync.resubscribed:
        parts.append("<p><b>已恢复订阅：</b></p><ul>")
        for ev in sync.resubscribed:
            parts.append(
                f"<li>{escape(ev.email)}（{escape(ev.timestamp)}，邮件主题：{escape(ev.subject or '无')}）</li>"
            )
        parts.append("</ul>")
    parts.append(f"<p style=\"color:#555;font-size:13px\">当前有效收件人：<b>{active_count}</b> / {total_count}。</p>")
    parts.append('<p style="color:#888;font-size:12px">由 tender-alert 自动发送。</p></div>')
    return subject, "\n".join(parts)
