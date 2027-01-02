import argparse
from concurrent.futures import ThreadPoolExecutor
import contextlib
import copy
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from html import escape
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import sqlite3
import sys
from types import ModuleType

from .config import ROOT, iso_now_cst, load_config, load_mail_settings, now_cst, today_cst
from .export import export_archive_csv, export_csv, export_json
from .filters import in_region, in_window, match, still_matches
from .http import PoliteSession, wait_for_network
from .mailer import build_html, send
from .models import Notice, NoticeKind, SourceReport, classify_kind
from .prior import enrich_pending
from .recording import Recorder
from .robots import RobotsGuard
from .sources import invoke_source, load_source, source_display_name
from .store import Store
from .unsubscribe import (
    UNSUBSCRIBE_BODY,
    UNSUBSCRIBE_SUBJECT,
    SyncResult,
    build_admin_notification_html,
    build_list_unsubscribe_header,
    build_mailto_url,
    build_user_confirmation_html,
    normalize_email,
    sync_imap_subscriptions,
)

log = logging.getLogger("tender_alert")

DB_PATH = ROOT / "data" / "tender-alert.db"
LOCK_PATH = ROOT / "data" / "run.lock"
HISTORY_CSV = ROOT / "exports" / "历史命中公告.csv"
HISTORY_JSON = ROOT / "exports" / "历史命中公告.json"
ARCHIVE_DIR = ROOT / "exports" / "全量存档"
FIXTURE_DIR = ROOT / "tests" / "fixtures"
LOG_MAX_BYTES = 5 * 1024 * 1024  # 单个日志最多 5MB，自动轮转保留最近 3 份
LOG_BACKUP_COUNT = 3
MAX_PREVIEWS = 20  # previews/ 最多保留最近 20 个网页预览
FETCH_WORKERS = 5  # 跨域名并发抓取来源的线程池上限
MAIL_SCHEDULE_STATE_KEY = "_mail_schedule"


def setup_logging(verbose: bool, no_stdout: bool = False) -> None:
    (ROOT / "logs").mkdir(exist_ok=True)
    handlers: list[logging.Handler] = [
        RotatingFileHandler(
            ROOT / "logs" / "tender-alert.log",
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        ),
    ]
    if sys.stdout is not None and not no_stdout:  # 用 pythonw 或 cron --no-stdout 定时运行时只写轮转文件
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="tender_alert", description="上海保险招标提醒")
    p.add_argument("--dry-run", action="store_true", help="只生成邮件预览，不发送，也不改动数据库")
    p.add_argument("--sources", nargs="+", help="只跑指定来源，空格或逗号分隔，如 zfcg_sh ccgp")
    p.add_argument("--exclude-sources", nargs="+", help="排除指定来源，空格或逗号分隔，如 ccgp（云端可借此免改 config.toml）")
    p.add_argument("--quiet-empty", action="store_true", help="本次既无新命中公告也无来源异常告警时，不发空报告邮件（仍写日志与存档）")
    p.add_argument("--no-mail", action="store_true", help="仅抓取并入库，不发送邮件")
    p.add_argument("--send-mail", action="store_true", help="强制本次立即发送邮件（忽略 config.toml 里的 daily_send_hour 每日汇总时段限制）")
    p.add_argument("--retry-digest", action="store_true", help="配合 11:00 定时补发任务使用：今日汇总尚未成功发送时才执行抓取与补发，已发则直接跳过")
    p.add_argument("--no-stdout", action="store_true", help="日志只写入轮转文件，不再输出到标准输出（适合 cron 定时任务）")
    p.add_argument("--days", type=int, help="临时覆盖 config.toml 里的 lookback_days")
    p.add_argument("--test-mail", action="store_true", help="发一封测试邮件，检查邮箱配置")
    p.add_argument("--list-subscribers", action="store_true", help="列出收件人列表与订阅状态，不抓取")
    p.add_argument("--unsubscribe", nargs="+", metavar="EMAIL", help="手动退订指定邮箱（空格或逗号分隔），不抓取")
    p.add_argument("--resubscribe", nargs="+", metavar="EMAIL", help="手动恢复指定邮箱订阅（空格或逗号分隔），不抓取")
    p.add_argument("--sync-unsubscribe", action="store_true", help="通过 IMAP 同步一次退订/恢复订阅邮件并发送通知，不抓取网站")
    p.add_argument("--export-json", action="store_true", help=f"把历史筛中结果导出成 JSON（{HISTORY_JSON.relative_to(ROOT)}），不抓取")
    p.add_argument("--export-archive", action="store_true", help=f"把全量存档按月重新导出成 CSV（{ARCHIVE_DIR.relative_to(ROOT)}），不抓取")
    p.add_argument("--record", action="store_true",
                   help=f"和 --dry-run 一起用：把各来源收到的真实响应录成测试样本（{FIXTURE_DIR.relative_to(ROOT)}）")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args()


_AUTO_PREVIEW_RE = re.compile(r"^\d{8}-\d{6}\.html$")


def write_preview(subject: str, html: str, preview_dir: Path | None = None) -> Path:
    out_dir = preview_dir or (ROOT / "previews")
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{now_cst():%Y%m%d-%H%M%S}.html"
    path.write_text(f"<html><head><meta charset='utf-8'><title>{subject}</title></head><body>{html}</body></html>", encoding="utf-8")
    auto_files = [p for p in out_dir.iterdir() if p.is_file() and _AUTO_PREVIEW_RE.match(p.name)]
    old = sorted(auto_files, key=lambda p: (p.stat().st_mtime, p.name))[:-MAX_PREVIEWS]
    for p in old:
        p.unlink(missing_ok=True)
    return path


@contextlib.contextmanager
def single_instance_lock(lock_path: Path = LOCK_PATH):
    """正式运行时的单实例文件互斥锁，防止手动运行与后台定时任务撞车导致锁库或重复发信。

    进程退出（含意外崩溃或被强杀）后操作系统会自动释放底层文件锁，不会留下死锁文件。
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    f = open(lock_path, "a+b")
    locked = False
    try:
        f.seek(0)
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                locked = True
            except OSError:
                locked = False
        else:
            import fcntl
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError:
                locked = False
        yield locked
    finally:
        if locked:
            try:
                if os.name == "nt":
                    import msvcrt
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        f.close()


def already_done_today(key: str, cfg, store: Store, args: argparse.Namespace, today: date) -> bool:
    """更新慢的来源（config.toml 的 once_a_day）当天已经抓成功过，这次就跳过。

    当天还没成功（电脑没开、上一次失败）时照常抓，所以早上那次失败了，下午会自动补上。
    用 --sources 点名要跑、或者在录测试样本时，不跳过。
    """
    if key not in cfg.once_a_day or args.sources or args.record:
        return False
    return store.last_success_date(key) == today


def _split_source_args(values: list[str] | None) -> list[str]:
    if not values:
        return []
    return [k.strip() for v in values for k in v.split(",") if k.strip()]


def resolve_sources(cfg_sources: list[str], include: list[str] | None = None,
                    exclude: list[str] | None = None) -> list[str]:
    base = list(dict.fromkeys(_split_source_args(include))) if include else list(cfg_sources)
    excluded = set(_split_source_args(exclude))
    return [k for k in base if k not in excluded]


def _active_recipients(mail, store: Store) -> list[str]:
    unsub = store.unsubscribed_emails()
    return [a for a in mail.to if normalize_email(a) not in unsub]


def _notify_subscription_changes(mail, sync: SyncResult, active_count: int) -> None:
    events = [*sync.unsubscribed, *sync.resubscribed]
    if not events:
        return
    for ev in events:
        subj, html = build_user_confirmation_html(ev, mail.user)
        try:
            send(mail, subj, html, recipients=[ev.email])
            log.info("已发送订阅状态确认邮件给 %s：%s", ev.email, subj)
        except Exception:
            log.warning("发送订阅状态确认邮件给 %s 失败", ev.email, exc_info=True)
    if mail.admin_email:
        subj, html = build_admin_notification_html(sync, active_count, len(mail.to))
        try:
            send(mail, subj, html, recipients=[mail.admin_email])
            log.info("已发送订阅变更通知给管理员 %s：%s", mail.admin_email, subj)
        except Exception:
            log.warning("发送订阅变更通知给管理员 %s 失败", mail.admin_email, exc_info=True)


def _cmd_list_subscribers() -> int:
    mail = load_mail_settings()
    store = Store(DB_PATH, scratch=not DB_PATH.exists())
    try:
        records = {r["email"]: r for r in store.list_subscriptions()}
    finally:
        store.db.close()

    ordered: list[str] = []
    seen: set[str] = set()
    for addr in mail.to:
        norm = normalize_email(addr)
        if norm and norm not in seen:
            ordered.append(norm)
            seen.add(norm)
    for norm in sorted(records):
        if norm not in seen:
            ordered.append(norm)
            seen.add(norm)

    if not ordered:
        print("尚未配置任何收件人（请在 .env 中设置 MAIL_TO）。")
        return 0

    for norm in ordered:
        row = records.get(norm)
        in_env = any(normalize_email(a) == norm for a in mail.to)
        status = "已退订" if (row and row["status"] == "unsubscribed") else "已订阅"
        scope = "" if in_env else "（不在 MAIL_TO 中）"
        extra = ""
        if row:
            reason = f"，主题：{row['reason']}" if row["reason"] else ""
            extra = f" | 更新于 {row['updated_at']}（来源：{row['source']}{reason}）"
        print(f"- {norm}{scope}：{status}{extra}")
    return 0


def _cmd_set_subscription(raw_emails: list[str], status: str) -> int:
    emails = [item.strip() for item in _split_source_args(raw_emails) if item.strip()]
    if not emails:
        log.error("请至少指定一个邮箱地址")
        return 2
    invalid = [e for e in emails if "@" not in e or "." not in e.partition("@")[2]]
    if invalid:
        log.error("邮箱格式不正确：%s", ", ".join(invalid))
        return 2

    label = "已退订" if status == "unsubscribed" else "已恢复订阅"
    store = Store(DB_PATH)
    try:
        for addr in emails:
            changed = store.set_subscription(addr, status, source="cli")
            norm = normalize_email(addr)
            suffix = "" if changed else "（原本已是该状态）"
            print(f"{norm}：{label}{suffix}")
    finally:
        store.db.close()
    return 0


def should_send_mail(cfg, store: Store, args: argparse.Namespace, run_time: datetime) -> tuple[bool, str | None]:
    """判定本次运行是否应发送邮件；返回 (是否发送, 跳过原因)。"""
    if getattr(args, "no_mail", False):
        return False, "已指定 --no-mail，本次仅抓取入库"
    if getattr(args, "send_mail", False):
        return True, None
    hour = getattr(cfg, "daily_send_hour", None)
    if hour is None:
        return True, None
    today_str = run_time.date().isoformat()
    if run_time.hour < hour:
        return False, f"当前为 {run_time:%H:%M}，早于每日汇总发送时间 {hour:02d}:00，本次仅抓取入库"
    last_sent = store.get_state(MAIL_SCHEDULE_STATE_KEY).get("last_digest_date")
    if last_sent == today_str:
        return False, f"今天（{today_str}）已发送过每日汇总邮件，本次仅抓取入库（下次汇总将于次日 {hour:02d}:00 发送）"
    return True, None


def _mark_digest_done(store: Store, today: date) -> None:
    store.set_state(MAIL_SCHEDULE_STATE_KEY, {"last_digest_date": today.isoformat()})


def is_digest_done_today(db_path: Path, today: date) -> bool:
    """轻量只读检查今日每日汇总是否已发送（不加载全量 archive 表）。"""
    if not db_path.exists():
        return False
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.execute("PRAGMA busy_timeout=5000")
        row = conn.execute("SELECT value FROM source_state WHERE source = ?", (MAIL_SCHEDULE_STATE_KEY,)).fetchone()
        if not row:
            return False
        return json.loads(row[0]).get("last_digest_date") == today.isoformat()
    except (sqlite3.Error, ValueError, TypeError):
        return False
    finally:
        if conn is not None:
            conn.close()


def run(args: argparse.Namespace) -> int:
    cfg = load_config()
    mail = load_mail_settings()
    if args.days is not None:
        cfg.lookback_days = args.days
    if getattr(args, "no_mail", False) and getattr(args, "send_mail", False):
        log.error("--no-mail 和 --send-mail 不能同时使用")
        return 2

    if getattr(args, "retry_digest", False) and is_digest_done_today(DB_PATH, today_cst()):
        log.info("今天（%s）每日汇总已发送，--retry-digest 跳过本次运行", today_cst().isoformat())
        return 0

    if args.test_mail:
        if not mail.configured:
            log.error("邮箱还没配置：复制 .env.example 为 .env 并填写")
            return 1
        active_to = list(mail.to)
        if DB_PATH.exists():
            st = Store(DB_PATH, scratch=True)
            try:
                active_to = _active_recipients(mail, st)
            finally:
                st.db.close()
        if not active_to:
            log.warning("所有配置收件人均已取消订阅，跳过测试邮件发送（可用 --list-subscribers 查看、--resubscribe 恢复）")
            return 0
        mailto = build_mailto_url(mail.user, UNSUBSCRIBE_SUBJECT, UNSUBSCRIBE_BODY)
        html = (
            "<div style=\"font-family:'Microsoft YaHei',sans-serif;font-size:14px;color:#222\">"
            "<p>收到这封邮件说明邮箱配置正确。</p>"
            f'<p style="color:#888;font-size:12px">由 tender-alert 自动发送。如需退订，可点击 '
            f'<a href="{escape(mailto, quote=True)}" style="color:#888">取消订阅</a> 或直接回复「退订」。</p></div>'
        )
        sent = send(
            mail,
            "招标提醒：测试邮件",
            html,
            recipients=active_to,
            list_unsubscribe=build_list_unsubscribe_header(mail.user),
        )
        log.info("测试邮件已发送到 %s", ", ".join(sent))
        return 0

    if getattr(args, "sync_unsubscribe", False):
        if not mail.imap_configured:
            log.warning("IMAP 尚未配置或已关闭（IMAP_SYNC=0），跳过退订同步")
            return 0
        store = Store(DB_PATH, scratch=args.dry_run)
        try:
            sync = sync_imap_subscriptions(mail, store)
            if sync.error:
                log.error("退订同步失败：%s", sync.error)
                return 1
            active_to = _active_recipients(mail, store)
            log.info(
                "退订同步完成：扫描 %d 封，新退订 %d 人，新恢复 %d 人，当前有效 %d/%d",
                sync.scanned, len(sync.unsubscribed), len(sync.resubscribed), len(active_to), len(mail.to),
            )
            if not args.dry_run and mail.configured and (sync.unsubscribed or sync.resubscribed):
                _notify_subscription_changes(mail, sync, len(active_to))
            return 0
        finally:
            store.db.close()

    if not wait_for_network():
        # 网络不通时所有来源都会失败，不应计入各来源的连续失败次数，否则会误发告警
        log.error("等了 3 分钟仍连不上外网，本次运行跳过，不计入任何来源的失败次数")
        return 1

    if args.record and not args.dry_run:
        log.error("--record 只能和 --dry-run 一起用，免得录样本时改动数据库或发信")
        return 2

    keys = resolve_sources(cfg.sources, args.sources, getattr(args, "exclude_sources", None))
    run_time = now_cst()
    today = run_time.date()
    since = today - timedelta(days=cfg.lookback_days)
    store = Store(DB_PATH, scratch=args.dry_run)
    try:
        return _run_with_store(args, cfg, mail, keys, today, since, store, run_time=run_time)
    finally:
        store.db.close()


@dataclass(slots=True)
class _FetchTask:
    key: str
    module: ModuleType
    since: date
    state: dict
    state_before: dict | None


@dataclass(slots=True)
class _PlanItem:
    kind: str  # "skipped" | "load_error" | "fetch"
    key: str
    error: Exception | None = None


@dataclass(slots=True)
class _FetchOutcome:
    key: str
    module: ModuleType
    since: date
    state: dict
    state_before: dict | None
    notices: list[Notice] = field(default_factory=list)
    sub_health: dict[str, tuple[str, str | None]] = field(default_factory=dict)
    recorder: Recorder | None = None
    error: Exception | None = None


def _run_with_store(
    args: argparse.Namespace,
    cfg,
    mail,
    keys: list[str],
    today: date,
    since: date,
    store: Store,
    run_time: datetime | None = None,
) -> int:
    run_time = run_time or now_cst()
    will_send, skip_reason = should_send_mail(cfg, store, args, run_time)
    source_names: dict[str, str] = {}
    report: list[SourceReport] = []  # 每个来源本次的运行情况，附在邮件末尾
    robots = RobotsGuard(ROOT / "data" / "robots_cache.json")  # 所有请求都先过 robots.txt 检查

    # 1) 在主线程完成 SQLite 读取与任务准备（保持各来源原始优先级顺序）
    plan: list[_PlanItem] = []
    fetch_tasks: list[_FetchTask] = []
    for key in keys:
        if already_done_today(key, cfg, store, args, today):
            try:
                source_names[key] = load_source(key).NAME
            except ImportError:
                source_names[key] = key
            log.info("%s：每天一次的来源，今天已经抓过，跳过", source_names[key])
            plan.append(_PlanItem("skipped", key))
            continue
        state = store.get_state(key)
        state_before = copy.deepcopy(state) if args.record else None
        try:
            module = load_source(key)
        except Exception as e:
            plan.append(_PlanItem("load_error", key, e))
            continue
        source_names[key] = module.NAME
        src_since = since
        if cfg.archive and getattr(module, "INCREMENTAL", False):
            # 抓全量列表的来源每次只从上次成功的前一天抓起：更早的已经存档、也做过保险筛选
            last = store.last_success_date(key)
            if last and last - timedelta(days=1) > since:
                src_since = last - timedelta(days=1)
        fetch_tasks.append(_FetchTask(key, module, src_since, state, state_before))
        plan.append(_PlanItem("fetch", key))

    # 2) 网络抓取与往年核查共享同一个根限速状态，避免刚抓完立刻重打同域名触发限流
    with PoliteSession(interval=cfg.request_interval, robots=robots) as root_session:
        def _fetch_one(task: _FetchTask) -> _FetchOutcome:
            with root_session.fork() as session:
                if args.record:
                    session.recorder = Recorder()
                try:
                    res = invoke_source(
                        task.module, session, cfg, task.since, task.state, dry_run=args.dry_run,
                    )
                    return _FetchOutcome(
                        key=task.key,
                        module=task.module,
                        since=task.since,
                        state=task.state,
                        state_before=task.state_before,
                        notices=res.notices,
                        sub_health=res.sub_health,
                        recorder=session.recorder,
                    )
                except Exception as e:
                    return _FetchOutcome(
                        key=task.key,
                        module=task.module,
                        since=task.since,
                        state=task.state,
                        state_before=task.state_before,
                        error=e,
                    )

        if len(fetch_tasks) > 1 and not args.record:
            with ThreadPoolExecutor(max_workers=min(FETCH_WORKERS, len(fetch_tasks))) as pool:
                fetched_map = {out.key: out for out in pool.map(_fetch_one, fetch_tasks)}
        else:
            fetched_map = {out.key: out for out in (_fetch_one(t) for t in fetch_tasks)}

        # 3) 回到主线程按原始来源顺序写入数据库，保证去重主来源判定稳定
        for item in plan:
            key = item.key
            if item.kind == "skipped":
                report.append(SourceReport(name=source_names[key], skipped=True))
                continue
            if item.kind == "load_error":
                load_err = item.error
                failures = store.record_failure(key, f"{type(load_err).__name__}: {load_err}")
                log.error("%s 抓取失败（连续第 %d 次）", source_names.get(key, key), failures, exc_info=load_err)
                report.append(SourceReport(
                    name=source_names.get(key, key),
                    error=f"{type(load_err).__name__}: {load_err}"[:120],
                    failures=failures,
                ))
                continue

            outcome = fetched_map[key]
            module = outcome.module
            if outcome.error is not None:
                err = outcome.error
                failures = store.record_failure(key, f"{type(err).__name__}: {err}")
                log.error("%s 抓取失败（连续第 %d 次）", source_names.get(key, key), failures, exc_info=err)
                report.append(SourceReport(
                    name=source_names.get(key, key),
                    error=f"{type(err).__name__}: {err}"[:120],
                    failures=failures,
                ))
                continue
            if args.record and outcome.recorder and outcome.recorder.responses:
                outcome.recorder.save(
                    FIXTURE_DIR / f"{key}.json.gz", source=key, since=outcome.since.isoformat(),
                    archive=cfg.archive, state=outcome.state_before,
                )
                log.info("%s：已录下 %d 个响应做测试样本", module.NAME, len(outcome.recorder.responses))

            new = archived = 0
            with store.batch():
                store.record_success(key)
                for sub_key, (sub_label, sub_err) in outcome.sub_health.items():
                    source_names[sub_key] = f"{module.NAME} · {sub_label}"
                    if sub_err is None:
                        store.record_success(sub_key)
                    else:
                        sub_failures = store.record_failure(sub_key, sub_err)
                        log.info("%s 连续第 %d 次抓取失败", source_names[sub_key], sub_failures)
                for n in outcome.notices:
                    if n.kind == NoticeKind.OTHER:
                        n.kind = classify_kind(n.notice_type, n.title)
                    if cfg.archive and in_region(n, cfg, module.REGION_SCOPED):
                        archived += store.archive(n)
                    if not in_window(n, cfg, today):
                        continue
                    hits = match(n, cfg, module.REGION_SCOPED)
                    if not hits:
                        log.debug("未命中 [%s] %s %s", n.kind, n.publish_date[:10], n.title)  # 用 -v 查看，方便调关键词
                    elif store.add(n, hits, cfg.sources):
                        new += 1
                if getattr(module, "STATEFUL", False):
                    store.set_state(key, outcome.state)
            log.info("%s：抓到 %d 条，新命中 %d 条%s", module.NAME, len(outcome.notices), new,
                     f"，新存档 {archived} 条" if cfg.archive else "")
            report.append(SourceReport(
                name=module.NAME,
                fetched=len(outcome.notices),
                new=new,
                archived=archived if cfg.archive else None,
            ))

        rows = [r for r in store.pending(since.isoformat()) if still_matches(r, cfg)]
        if not args.dry_run and not will_send:
            log.info("%s（当前待汇总公告 %d 条）", skip_reason, len(rows))
            return 0
        if rows and not args.record:
            with root_session.fork() as prior_session:
                rows = [r for r in enrich_pending(rows, cfg, store, prior_session) if still_matches(r, cfg)]
    failing = [
        f for f in store.unalerted_failures(cfg.failure_threshold)
        if f["source"].partition(":")[0] in keys
    ]
    if not rows:
        log.info("没有新的上海保险类公告")
        if not failing and getattr(args, "quiet_empty", False):
            log.info("已启用 --quiet-empty，无新公告且无异常告警，跳过发信")
            if (
                not args.dry_run
                and getattr(cfg, "daily_send_hour", None) is not None
                and not getattr(args, "send_mail", False)
            ):
                _mark_digest_done(store, today)
            return 0

    # 邮件里显示来源名称，包括这次没跑但之前存下来的来源（含 orgs:xxx / edu:xxx 子单位）
    for key in {r["source"] for r in rows} | {f["source"] for f in failing}:
        if key not in source_names:
            source_names[key] = source_display_name(key)
    warnings = [
        f"{source_names[f['source']]} 已连续 {f['consecutive_failures']} 次抓取失败：{f['last_error']}"
        for f in failing
    ]
    total_archived = sum(r.archived or 0 for r in report)
    if rows:
        subject = f"上海保险招标提醒：{len(rows)} 条新公告"
    elif warnings:
        subject = "招标提醒：数据来源异常"
    else:
        subject = "招标提醒：本次无新保险公告" + (f"（新存档 {total_archived} 条）" if cfg.archive else "")
    html = build_html(rows, warnings, source_names, report, unsubscribe_email=mail.user or None)

    if args.dry_run or not mail.configured:
        path = write_preview(subject, html)
        reason = "--dry-run" if args.dry_run else "邮箱未配置"
        extra = f"（正式运行此时将跳过发信：{skip_reason}）" if args.dry_run and not will_send else ""
        log.info("%s，未发送。邮件预览：%s%s", reason, path, extra)
        return 0

    if not args.record:
        sync = sync_imap_subscriptions(mail, store)
        active_to = _active_recipients(mail, store)
        if sync.unsubscribed or sync.resubscribed:
            _notify_subscription_changes(mail, sync, len(active_to))
    else:
        active_to = _active_recipients(mail, store)

    if not active_to:
        log.warning("所有配置收件人均已取消订阅，跳过本次发信（可用 --list-subscribers 查看、--resubscribe 恢复）")
        return 0

    try:
        sent = send(
            mail,
            subject,
            html,
            recipients=active_to,
            list_unsubscribe=build_list_unsubscribe_header(mail.user),
        )
    except Exception:
        path = write_preview(subject, html)
        log.exception("邮件发送失败，下次运行会重试。邮件预览：%s", path)
        return 1
    store.mark_notified(rows)
    store.mark_alerted([f["source"] for f in failing])
    if getattr(cfg, "daily_send_hour", None) is not None and not getattr(args, "no_mail", False):
        _mark_digest_done(store, today)
    log.info("已发送邮件到 %s：%s", ", ".join(sent), subject)
    return 0


def update_history_csv() -> None:
    """正式运行后刷新历史结果 CSV。导出失败只记日志，不影响本次运行结果。"""
    if not DB_PATH.exists():
        return
    try:
        count = export_csv(DB_PATH, HISTORY_CSV)
    except PermissionError:
        log.warning("%s 正被别的程序（多半是 Excel）打开，没能更新，关掉后下次运行会更新", HISTORY_CSV.name)
    except Exception:
        log.exception("更新历史结果 CSV 失败")
    else:
        log.info("历史结果已更新：%s（%d 条）", HISTORY_CSV, count)


def update_archive_csv(touched_since: str | None) -> None:
    """正式运行后刷新全量存档的月度 CSV，只重写这次有变动的月份。失败只记日志。"""
    if not DB_PATH.exists():
        return
    try:
        written = export_archive_csv(DB_PATH, ARCHIVE_DIR, touched_since)
    except Exception:
        log.exception("更新全量存档 CSV 失败")
    else:
        if written:
            log.info("全量存档已导出：%s（%s）", ARCHIVE_DIR,
                     "，".join(f"{m} {n} 条" for m, n in written.items()))


def main() -> int:
    if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = parse_args()
    setup_logging(args.verbose, args.no_stdout)
    if args.export_archive:
        try:
            written = export_archive_csv(DB_PATH, ARCHIVE_DIR)
            log.info("已导出全量存档 %d 个月、共 %d 条：%s", len(written), sum(written.values()), ARCHIVE_DIR)
            return 0
        except Exception:
            log.exception("导出全量存档失败")
            return 1
    if args.export_json:
        try:
            count = export_json(DB_PATH, HISTORY_JSON)
            log.info("已导出 %d 条历史结果：%s", count, HISTORY_JSON)
            return 0
        except Exception:
            log.exception("导出历史 JSON 失败")
            return 1

    if args.list_subscribers:
        return _cmd_list_subscribers()
    if args.unsubscribe:
        return _cmd_set_subscription(args.unsubscribe, "unsubscribed")
    if args.resubscribe:
        return _cmd_set_subscription(args.resubscribe, "subscribed")

    need_lock = not args.dry_run and not args.test_mail
    lock_ctx = single_instance_lock(LOCK_PATH) if need_lock else contextlib.nullcontext(True)
    with lock_ctx as acquired:
        if not acquired:
            log.warning("已有另一个 tender-alert 实例正在正式运行，本次跳过避免锁库或重复发信")
            return 0
        started = iso_now_cst()  # 只重新导出这次运行动过的月份
        skip_csv = args.sync_unsubscribe or (args.retry_digest and is_digest_done_today(DB_PATH, today_cst()))
        try:
            code = run(args)
        except Exception:
            # 定时运行时看不到控制台，所有意外错误都要进日志文件
            log.exception("运行失败")
            code = 1
        if need_lock and not skip_csv:
            update_history_csv()
            update_archive_csv(started)  # 没开存档时本次没有存档变动，什么也不写
        return code


if __name__ == "__main__":
    sys.exit(main())
