import os
import tomllib
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

from .models import NoticeKind

ROOT = Path(__file__).resolve().parent.parent

CST = timezone(timedelta(hours=8))

ALL_KINDS = [k.value for k in NoticeKind]


def now_cst() -> datetime:
    """返回固定东八区（UTC+8）当前时间，消除对宿主系统时区设置的依赖。"""
    return datetime.now(CST)


def today_cst() -> date:
    """返回固定东八区（UTC+8）当前日期。"""
    return now_cst().date()


def iso_now_cst() -> str:
    """返回不含时区后缀的东八区 ISO 时间字符串（兼容既有库表与缓存格式）。"""
    return now_cst().replace(tzinfo=None).isoformat(timespec="seconds")


@dataclass
class Config:
    keywords: list[str]
    exclude: list[str]
    regions: list[str]
    kinds: list[str]
    lookback_days: int
    sources: list[str]
    request_interval: float
    failure_threshold: int
    archive: bool = False  # 全量存档：抓到的所有上海公告都存下来，不限保险、不限类型
    once_a_day: tuple[str, ...] = ()  # 更新慢的来源：当天抓成功过一次就不再抓
    daily_send_hour: int | None = None  # 东八区每日汇总发送起始小时（0-23）；None 表示每次运行都发

    @property
    def fetch_kinds(self) -> list[str]:
        """来源按这个决定抓哪些公告类型：开了全量存档就抓全部类型，否则只抓要提醒的类型。"""
        return ALL_KINDS if self.archive else self.kinds


@dataclass(slots=True)
class MailSettings:
    host: str
    port: int
    user: str
    password: str
    to: list[str]
    imap_host: str = ""
    imap_port: int = 993
    admin_email: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.host and self.user and self.password and self.to)

    @property
    def imap_configured(self) -> bool:
        return bool(self.imap_host and self.user and self.password and self.to)


def load_config(path: Path = ROOT / "config.toml", local_path: Path | None = None) -> Config:
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    override_path = local_path if local_path is not None else (ROOT / "config.local.toml" if path == ROOT / "config.toml" else None)
    if override_path is not None and override_path.exists():
        with open(override_path, "rb") as f:
            override = tomllib.load(f)
        for sec, val in override.items():
            if isinstance(raw.get(sec), dict) and isinstance(val, dict):
                raw[sec] = {**raw[sec], **val}
            else:
                raw[sec] = val
    flt, src, alert = raw["filter"], raw["sources"], raw.get("alert", {})
    raw_hour = raw.get("mail", {}).get("daily_send_hour")
    if raw_hour is None or raw_hour == "" or raw_hour is False:
        daily_send_hour = None
    elif isinstance(raw_hour, bool) or not isinstance(raw_hour, int):
        raise ValueError(f"mail.daily_send_hour 必须是 0–23 的整数或 -1，当前值：{raw_hour!r}")
    elif raw_hour < 0:
        daily_send_hour = None
    elif raw_hour > 23:
        raise ValueError(f"mail.daily_send_hour 必须在 0–23 之间，当前值：{raw_hour!r}")
    else:
        daily_send_hour = raw_hour
    return Config(
        keywords=flt["keywords"],
        exclude=flt.get("exclude", []),
        regions=flt.get("regions", ["上海"]),
        kinds=flt.get("kinds", ["tender", "correction", "other"]),
        lookback_days=int(flt.get("lookback_days", 7)),
        sources=src["enabled"],
        request_interval=float(src.get("request_interval", 2.0)),
        failure_threshold=int(alert.get("failure_threshold", 3)),
        archive=bool(raw.get("archive", {}).get("enabled", False)),
        once_a_day=tuple(src.get("once_a_day", [])),
        daily_send_hour=daily_send_hour,
    )


def load_mail_settings() -> MailSettings:
    load_dotenv(ROOT / ".env")
    host = os.getenv("SMTP_HOST", "").strip()
    user = os.getenv("SMTP_USER", "").strip()
    imap_sync_raw = os.getenv("IMAP_SYNC", "1").strip().lower()
    imap_enabled = imap_sync_raw not in {"0", "false", "no", "off"}
    imap_host = os.getenv("IMAP_HOST", "").strip()
    if not imap_host and imap_enabled and host.lower().startswith("smtp."):
        imap_host = "imap." + host[5:]
    if not imap_enabled:
        imap_host = ""
    admin_email = os.getenv("ADMIN_EMAIL", "").strip() or user
    return MailSettings(
        host=host,
        port=int(os.getenv("SMTP_PORT", "465") or 465),
        user=user,
        password=os.getenv("SMTP_PASSWORD", "").strip(),
        to=[a.strip() for a in os.getenv("MAIL_TO", "").split(",") if a.strip()],
        imap_host=imap_host,
        imap_port=int(os.getenv("IMAP_PORT", "993") or 993),
        admin_email=admin_email,
    )
