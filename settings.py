"""Config validation, safe reload, and explicit public Telegram source selection."""
import logging
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from core import Rules

log = logging.getLogger("forum-watch")
FEEDS = {"NS": "https://rss.nodeseek.com/", "L": "https://linux.do/latest.rss"}
CHANNELS = {"NS": "nodeseekc", "L": "linux_do_channel"}
LEGACY_SITES = {v: k for k, v in CHANNELS.items()}


def http_url(value):
    if not isinstance(value, str) or len(value) > 2048:
        return False
    try:
        u = urlsplit(value)
        return u.scheme in ("http", "https") and bool(u.hostname) and u.username is None and u.password is None
    except ValueError:
        return False


def normalize_channel(value):
    """Public @username, t.me/username, or positive Telegram channel ID."""
    if not isinstance(value, str):
        raise ValueError("channel selector must be a string")
    value = value.strip().lower()
    if value.startswith(("https://t.me/", "http://t.me/")):
        value = value.split("t.me/", 1)[1].rstrip("/")
    value = value.lstrip("@")
    if value.startswith("-100") and value[4:].isdigit():
        value = value[4:]
    if not re.fullmatch(r"[a-z][a-z0-9_]{2,31}|[1-9][0-9]{0,19}", value):
        raise ValueError("invalid public channel selector")
    return value


def string_list(obj, name):
    values = obj.get(name, [])
    if not isinstance(values, list) or any(not isinstance(x, str) for x in values):
        raise ValueError(f"{name} must be a string array")
    return values


@dataclass(frozen=True)
class TelegramSettings:
    mode: str
    include_groups: bool
    allowlist: frozenset
    blacklist: frozenset
    sync_interval: int
    reconcile_interval: int
    history_limit: int
    reconcile_batch: int


@dataclass(frozen=True)
class PublicChat:
    id: int
    username: str
    is_group: bool
    entity: object
    # get_dialogs already returns the latest dialog message when available.
    latest_id: int | None = None

    @property
    def site(self):
        return LEGACY_SITES.get(self.username, f"tg:{self.id}")

    @property
    def cursor(self):
        # Keep original cursors for the two built-in sources on upgrade.
        return self.site

    @property
    def rule_keys(self):
        return (f"tg:{self.id}", f"tg:{self.username}")


def public_chat(dialog):
    """Exclude DMs, bots, private groups, private channels, and chats the user left."""
    e = getattr(dialog, "entity", None)
    if not getattr(dialog, "is_channel", False) or e is None or getattr(e, "left", False):
        return None
    username = str(getattr(e, "username", "") or "").lower()
    if not re.fullmatch(r"[a-z][a-z0-9_]{2,31}", username):
        return None
    group = bool(getattr(e, "megagroup", False))
    if not group and not getattr(e, "broadcast", False):
        return None
    ident = getattr(e, "id", 0)
    if not isinstance(ident, int) or ident <= 0:
        return None
    latest = getattr(getattr(dialog, 'message', None), 'id', None)
    return PublicChat(ident, username, group, e, latest if type(latest) is int and latest >= 0 else None)


def select_chats(dialogs, settings):
    selected = {}
    for dialog in dialogs:
        ch = public_chat(dialog)
        if not ch or (ch.is_group and not settings.include_groups):
            continue
        keys = {ch.username, str(ch.id)}
        if keys & settings.blacklist:
            continue
        if settings.mode == "whitelist" and not keys & settings.allowlist:
            continue
        selected[ch.id] = ch
    return selected


def validate(config):
    if not isinstance(config, dict):
        raise ValueError("invalid config")
    monitor = config.get("monitor", {})
    tg = config.get("telegram", {})
    rules = config.get("rules", {})
    feeds = config.get("feeds", FEEDS)
    if not all(isinstance(x, dict) for x in (monitor, tg, rules, feeds)):
        raise ValueError("configuration sections must be tables")
    def integer(obj, key, default, lo, hi):
        x = obj.get(key, default)
        if type(x) is not int or not lo <= x <= hi:
            raise ValueError(f"{key} must be integer in range {lo}..{hi}")
        return x
    def boolean(obj, key, default):
        x = obj.get(key, default)
        if type(x) is not bool:
            raise ValueError(f"{key} must be boolean")
        return x

    mode = tg.get("mode", "whitelist")  # Old config stays restricted on upgrade.
    if mode not in ("follow", "whitelist"):
        raise ValueError("telegram.mode must be follow or whitelist")
    allow = tg.get("allowlist", list(CHANNELS.values()))
    ban = tg.get("blacklist", [])
    if not isinstance(allow, list) or not isinstance(ban, list):
        raise ValueError("allowlist/blacklist must be arrays")
    telegram = TelegramSettings(
        mode, boolean(tg, "include_groups", False),
        frozenset(normalize_channel(x) for x in allow),
        frozenset(normalize_channel(x) for x in ban),
        integer(tg, "sync_interval", 60, 60, 86400),
        integer(monitor, "reconcile_interval", 120, 60, 86400),
        integer(monitor, "history_limit", 500, 20, 1000),
        integer(tg, "reconcile_batch", 10, 1, 100),
    )
    out_feeds = {}
    for name, url in feeds.items():
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name) or not http_url(url):
            raise ValueError("feed needs stable name and public HTTP(S) URL")
        site = name if name in FEEDS else "rss:" + name.lower()
        if site in out_feeds:
            raise ValueError("duplicate feed names")
        out_feeds[site] = url
    normalized_rules = {}
    for key, rule in rules.items():
        if not isinstance(rule, dict):
            raise ValueError("rule must be a table")
        for field in ("keywords", "regex", "exclude", "categories", "authors"):
            string_list(rule, field)
        if "giveaways" in rule:
            boolean(rule, "giveaways", False)
        normalized_key = key if key in ("NS", "L") else key.lower()
        if normalized_key in normalized_rules:
            raise ValueError("duplicate rule key")
        if not ("default" == normalized_key or normalized_key in CHANNELS or re.fullmatch(r"(?:tg|rss):[a-z0-9_-]+", normalized_key)):
            raise ValueError("rule key must be NS, L, default, tg:<username/id>, or rss:<name>")
        normalized_rules[normalized_key] = rule
    return {
        "rss": boolean(monitor, "rss", True),
        "telegram_enabled": boolean(monitor, "telegram", True),
        "rss_interval": integer(monitor, "rss_interval", 90, 60, 86400),
        "config_refresh": integer(monitor, "config_refresh", 10, 5, 3600),
        "rules": Rules(normalized_rules),
        "telegram": telegram,
        "feeds": out_feeds,
    }


class ConfigState:
    def __init__(self, path):
        self.path = Path(path)
        self.raw = self.path.read_bytes()
        self.value = validate(tomllib.loads(self.raw.decode("utf-8")))
        self.failed = None
        self.revision = 0

    def reload(self):
        """Never replace a good configuration with an incomplete or invalid edit."""
        try:
            raw = self.path.read_bytes()
            if raw == self.raw:
                self.failed = None
                return False
            updated = validate(tomllib.loads(raw.decode("utf-8")))
        except (OSError, ValueError, TypeError, re.error) as e:
            # Log only type, not URLs or potentially sensitive settings.
            signature = (type(e).__name__, locals().get("raw"))
            if signature != self.failed:
                log.warning("Config reload rejected (%s); retaining last valid config", type(e).__name__)
                self.failed = signature
            return False
        self.raw = raw
        self.value = updated
        self.failed = None
        self.revision += 1
        log.info("Config reloaded (revision %d)", self.revision)
        return True
