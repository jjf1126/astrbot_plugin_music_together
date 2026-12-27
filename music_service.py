"""一起听歌实时状态机与多平台（网易云音乐 / QQ音乐）推荐续播服务。"""
from __future__ import annotations

import asyncio
import json
import random
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from astrbot.api import logger

from .apple_client import (
    APPLE_QUALITY_LABELS,
    APPLE_QUALITY_OPTIONS,
    AppleMusicClient,
    normalize_apple_quality,
)
from .netease_client import (
    QUALITY_LABELS,
    NeteaseClient,
    normalize_quality_level,
)
from .qq_client import (
    QQ_QUALITY_LABELS,
    QQ_QUALITY_OPTIONS,
    QQMusicClient,
    normalize_qq_quality,
)

SUPPORTED_PLATFORMS: tuple[str, ...] = ("netease", "qq", "apple")
PLATFORM_LABELS: dict[str, str] = {
    "netease": "网易云音乐",
    "qq": "QQ音乐",
    "apple": "Apple Music",
}

NETEASE_QUALITY_OPTIONS: tuple[tuple[str, str], ...] = (
    ("jymaster", "超清母带"),
    ("sky", "沉浸环绕声"),
    ("jyeffect", "高清环绕声"),
    ("hires", "Hi-Res"),
    ("lossless", "SQ 无损"),
    ("exhigh", "极高音质"),
    ("higher", "较高音质"),
    ("standard", "标准音质"),
)

PLATFORM_QUALITY_OPTIONS: dict[str, tuple[tuple[str, str], ...]] = {
    "netease": NETEASE_QUALITY_OPTIONS,
    "qq": QQ_QUALITY_OPTIONS,
    "apple": APPLE_QUALITY_OPTIONS,
}


def normalize_platform_quality(
    platform: str,
    level: str | None,
    default: str = "lossless",
) -> str:
    plat = normalize_platform(platform, default="netease")
    if plat == "qq":
        return normalize_qq_quality(level, default=default)
    if plat == "apple":
        return normalize_apple_quality(level, default=default)
    val = str(level or "").strip().lower()
    alias = {
        "master": "jymaster",
        "atmos_2": "sky",
        "atmos_51": "jyeffect",
        "hq": "exhigh",
        "sq": "lossless",
    }
    mapped = alias.get(val, val)
    return normalize_quality_level(mapped, default=default)


def get_quality_label(platform: str, level: str | None) -> str:
    plat = normalize_platform(platform, default="netease")
    lv = str(level or "").strip().lower()
    if plat == "qq":
        return QQ_QUALITY_LABELS.get(lv, QUALITY_LABELS.get(lv, lv))
    if plat == "apple":
        return APPLE_QUALITY_LABELS.get(lv, QUALITY_LABELS.get(lv, lv))
    return QUALITY_LABELS.get(lv, QQ_QUALITY_LABELS.get(lv, lv))


def _extract_cookie_fingerprint(platform: str, raw_cookie: str) -> str:
    """提取决定登录态有效性的关键字段指纹，用于判断链接解析插件是否刷新了更新的 Cookie。"""
    text = str(raw_cookie or "").strip()
    if not text:
        return ""
    pairs: dict[str, str] = {}
    for seg in text.split(";"):
        if "=" not in seg:
            continue
        k, v = seg.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k:
            pairs[k] = v
    if platform == "qq":
        keys = (
            "uin",
            "qm_keyst",
            "qqmusic_key",
            "psrf_qqaccess_token",
            "psrf_musickey_createtime",
            "psrf_access_token_expiresAt",
        )
    else:
        keys = ("MUSIC_U", "__csrf")
    return "|".join(f"{k}={pairs.get(k, '')}" for k in keys)


def _has_valid_platform_cookie(platform: str, raw_cookie: str) -> bool:
    text = str(raw_cookie or "").strip()
    if not text:
        return False
    if platform == "qq":
        return ("qm_keyst=" in text or "qqmusic_key=" in text) and (
            "uin=" in text or "euin=" in text or "wxopenid=" in text
        )
    return "MUSIC_U=" in text


def normalize_platform(raw: str | None, default: str = "netease") -> str:
    val = str(raw or "").strip().lower()
    if val in ("qq", "qqmusic", "qq_music", "qq音乐"):
        return "qq"
    if val in ("apple", "applemusic", "apple_music", "am", "apple music", "苹果音乐", "苹果"):
        return "apple"
    if val in ("netease", "163", "wyy", "cloud", "netease_music", "网易云", "网易云音乐"):
        return "netease"
    return default


def format_mmss(sec: float) -> str:
    s = max(0, int(round(sec or 0)))
    m, r = divmod(s, 60)
    return f"{m:02d}:{r:02d}"


def format_log_time(ts: float) -> str:
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%H:%M:%S")
    except Exception:
        return "--:--:--"


def format_log_datetime(ts: float) -> str:
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


class _SafeFormatDict(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


DEFAULT_CONTEXT_PROMPT_TEMPLATE = """<music_together_live_status>
当前一起听歌状态：{status_label}（平台：{platform_label} ｜ 网页在线端：{online_clients}）
当前曲目：《{track_name}》 - {track_artist}{track_album_part}
当前播放进度：{position} / {duration}（曲目ID：{track_id}）
播放设置：自动推荐续播{auto_recommend_text} ｜ 模式：{play_mode} ｜ 队列共 {queue_total} 首
最近操作：{last_action}
{recent_actions_block}{upcoming_block}{lyrics_block}提示：你可以自然聊聊正在听的歌与当前唱到的歌词；如需切换平台(网易云/QQ音乐/Apple Music)、查完整歌词/歌单/搜歌/点歌/切歌/暂停或开启推荐漫游，请直接调用 music_together_* 工具。
</music_together_live_status>"""


class MusicRoomService:
    """管理共享播放器状态、多平台独立队列与账号态、自动推荐续播、歌词同步与 WebSocket 广播。"""

    MAX_QUEUE_SIZE = 10000
    SNAPSHOT_QUEUE_WINDOW = 120
    MAX_ACTION_LOG_ITEMS = 500

    def __init__(
        self,
        *,
        data_dir: Path,
        default_quality: str = "lossless",
        auto_recommend_enabled: bool = True,
        import_cookie_from_link_parser: bool = True,
        default_platform: str = "netease",
        action_log_retention_minutes: int = 1440,
        bot_visible_log_minutes: int = 30,
        bot_visible_log_max_items: int = 10,
        lyric_context_before: int = 2,
        lyric_context_after: int = 2,
        custom_context_prompt: str = "",
    ) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.auth_files: dict[str, Path] = {
            "netease": self.data_dir / "netease_auth.json",
            "qq": self.data_dir / "qq_auth.json",
            "apple": self.data_dir / "apple_auth.json",
        }
        self.auth_file = self.auth_files["netease"]
        self.state_file = self.data_dir / "room_state.json"
        self.action_log_file = self.data_dir / "action_logs.json"

        self.action_log_retention_minutes: int = max(0, int(action_log_retention_minutes or 0))
        self.bot_visible_log_minutes: int = max(0, int(bot_visible_log_minutes or 0))
        self.bot_visible_log_max_items: int = max(1, min(50, int(bot_visible_log_max_items or 10)))
        self.lyric_context_before: int = max(0, min(30, int(lyric_context_before if lyric_context_before is not None else 2)))
        self.lyric_context_after: int = max(0, min(30, int(lyric_context_after if lyric_context_after is not None else 2)))
        self.custom_context_prompt: str = str(custom_context_prompt or "")
        self.action_logs: list[dict[str, Any]] = []
        self._last_natural_end_key: str = ""
        self._last_natural_end_at: float = 0.0

        self.import_cookie_from_link_parser: bool = bool(import_cookie_from_link_parser)
        self._link_parser_cfg_path: Path = (
            self.data_dir.parent.parent / "config" / "astrbot_plugin_link_context_parser_config.json"
        )
        self._last_synced_link_mtime: float = 0.0
        self._last_synced_link_fp: dict[str, str] = {"netease": "", "qq": "", "apple": ""}
        self._auth_updated_at: dict[str, float] = {"netease": 0.0, "qq": 0.0, "apple": 0.0}
        self._auth_source: dict[str, str] = {"netease": "local", "qq": "local", "apple": "local"}

        self.platform: str = normalize_platform(default_platform, default="netease")
        self.platform_qualities: dict[str, str] = {
            "netease": normalize_platform_quality("netease", default_quality, default="lossless"),
            "qq": normalize_platform_quality("qq", default_quality, default="lossless"),
            "apple": normalize_platform_quality("apple", default_quality, default="lossless"),
        }
        self.default_quality = self.platform_qualities[self.platform]
        self.clients: dict[str, Any] = {
            "netease": NeteaseClient(),
            "qq": QQMusicClient(),
            "apple": AppleMusicClient(cache_dir=self.data_dir / "apple_audio_cache"),
        }
        self.profiles: dict[str, dict[str, Any] | None] = {
            "netease": None,
            "qq": None,
            "apple": None,
        }
        self.logged_in_map: dict[str, bool] = {
            "netease": False,
            "qq": False,
            "apple": False,
        }
        self.liked_ids_map: dict[str, set[str]] = {
            "netease": set(),
            "qq": set(),
            "apple": set(),
        }
        self._liked_ids_synced_at: dict[str, float] = {
            "netease": 0.0,
            "qq": 0.0,
            "apple": 0.0,
        }

        # 按平台独立维护的队列与历史状态（切换平台时自动保存与恢复）
        self._platform_states: dict[str, dict[str, Any]] = {
            p: {
                "queue": [],
                "current_index": -1,
                "position_sec": 0.0,
                "duration_sec": 0.0,
                "history": [],
            }
            for p in SUPPORTED_PLATFORMS
        }

        # 当前激活平台的播放器状态
        self.queue: list[dict[str, Any]] = []
        self.current_index: int = -1
        self.is_playing: bool = False
        self.position_sec: float = 0.0
        self.duration_sec: float = 0.0
        self.position_updated_at: float = time.time()
        self.play_mode: str = "sequence"  # sequence | repeat_one | shuffle
        self.auto_recommend: bool = bool(auto_recommend_enabled)
        self.recommend_source: str = "auto"  # auto(相似+漫游) | simi(相似漫游) | fm(私人漫游/猜你喜欢) | daily(每日推荐)
        self.simi_seed_track: dict[str, str] | None = None
        self.web_actor_name: str = ""
        self.web_actor_source: str = "default"
        self.last_action_by: str = ""
        self.last_action_note: str = ""
        self.last_activity_at: float = 0.0
        self.history: list[dict[str, Any]] = []
        self.current_lyrics: dict[str, Any] = {"song_id": "", "lines": [], "instrumental": False}
        self.current_stream_meta: dict[str, Any] = {}
        self._queue_version: int = 0

        self._lock = asyncio.Lock()
        self._ws_clients: set[Any] = set()
        self._state_version: int = 0

        self._load_all_auth(import_from_link_parser=import_cookie_from_link_parser)
        self._load_state()
        self._load_action_logs()

    # ================= 操作日志记录与清理 =================

    def update_runtime_preferences(
        self,
        *,
        action_log_retention_minutes: int | None = None,
        bot_visible_log_minutes: int | None = None,
        bot_visible_log_max_items: int | None = None,
        lyric_context_before: int | None = None,
        lyric_context_after: int | None = None,
        custom_context_prompt: str | None = None,
    ) -> dict[str, Any]:
        pruned = False
        if action_log_retention_minutes is not None:
            self.action_log_retention_minutes = max(0, min(525600, int(action_log_retention_minutes)))
            pruned = True
        if bot_visible_log_minutes is not None:
            self.bot_visible_log_minutes = max(0, min(525600, int(bot_visible_log_minutes)))
        if bot_visible_log_max_items is not None:
            self.bot_visible_log_max_items = max(1, min(50, int(bot_visible_log_max_items)))
        if lyric_context_before is not None:
            self.lyric_context_before = max(0, min(30, int(lyric_context_before)))
        if lyric_context_after is not None:
            self.lyric_context_after = max(0, min(30, int(lyric_context_after)))
        if custom_context_prompt is not None:
            self.custom_context_prompt = str(custom_context_prompt)
        if pruned:
            self._prune_action_logs()
            self._save_action_logs()
        return self.get_runtime_preferences()

    def get_runtime_preferences(self) -> dict[str, Any]:
        return {
            "action_log_retention_minutes": self.action_log_retention_minutes,
            "bot_visible_log_minutes": self.bot_visible_log_minutes,
            "bot_visible_log_max_items": self.bot_visible_log_max_items,
            "lyric_context_before": self.lyric_context_before,
            "lyric_context_after": self.lyric_context_after,
            "custom_context_prompt": self.custom_context_prompt,
            "default_context_prompt": DEFAULT_CONTEXT_PROMPT_TEMPLATE,
        }

    def _load_action_logs(self) -> None:
        if not self.action_log_file.exists():
            self.action_logs = []
            return
        try:
            raw = json.loads(self.action_log_file.read_text(encoding="utf-8"))
            items = raw.get("logs") if isinstance(raw, dict) else raw
            if not isinstance(items, list):
                self.action_logs = []
                return
            normalized: list[dict[str, Any]] = []
            for row in items:
                if not isinstance(row, dict):
                    continue
                ts = float(row.get("ts") or 0.0)
                if ts <= 0:
                    continue
                normalized.append(
                    {
                        "id": str(row.get("id") or f"{int(ts * 1000)}"),
                        "ts": ts,
                        "time_text": str(row.get("time_text") or format_log_time(ts)),
                        "datetime_text": str(row.get("datetime_text") or format_log_datetime(ts)),
                        "actor": str(row.get("actor") or "未知"),
                        "action": str(row.get("action") or "action"),
                        "summary": str(row.get("summary") or ""),
                        "platform": str(row.get("platform") or self.platform),
                        "platform_label": str(
                            row.get("platform_label") or PLATFORM_LABELS.get(str(row.get("platform") or self.platform), "")
                        ),
                        "track_id": str(row.get("track_id") or ""),
                        "track_name": str(row.get("track_name") or ""),
                    }
                )
            normalized.sort(key=lambda x: float(x.get("ts") or 0.0), reverse=True)
            self.action_logs = normalized[: self.MAX_ACTION_LOG_ITEMS]
            if self._prune_action_logs():
                self._save_action_logs()
        except Exception as exc:
            logger.debug(f"[MusicTogether] 读取操作日志失败: {exc}")
            self.action_logs = []

    def _save_action_logs(self) -> None:
        try:
            payload = {
                "retention_minutes": self.action_log_retention_minutes,
                "updated_at": time.time(),
                "logs": self.action_logs[: self.MAX_ACTION_LOG_ITEMS],
            }
            self.action_log_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:
            logger.debug(f"[MusicTogether] 保存操作日志失败: {exc}")

    def _prune_action_logs(self, *, now: float | None = None) -> bool:
        cur_now = float(now if now is not None else time.time())
        before_len = len(self.action_logs)
        if self.action_log_retention_minutes > 0:
            cutoff = cur_now - self.action_log_retention_minutes * 60.0
            self.action_logs = [row for row in self.action_logs if float(row.get("ts") or 0.0) >= cutoff]
        if len(self.action_logs) > self.MAX_ACTION_LOG_ITEMS:
            self.action_logs = self.action_logs[: self.MAX_ACTION_LOG_ITEMS]
        return len(self.action_logs) != before_len

    def _record_action_log(
        self,
        *,
        actor: str,
        action: str,
        summary: str,
        track: dict[str, Any] | None = None,
        platform: str | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        plat = normalize_platform(platform, default=self.platform) if platform else self.platform
        trk = track if isinstance(track, dict) else self.current_track
        entry = {
            "id": f"{int(now * 1000)}_{random.randint(100, 999)}",
            "ts": round(now, 3),
            "time_text": format_log_time(now),
            "datetime_text": format_log_datetime(now),
            "actor": str(actor or "未知").strip() or "未知",
            "action": str(action or "action").strip() or "action",
            "summary": str(summary or "").strip(),
            "platform": plat,
            "platform_label": PLATFORM_LABELS.get(plat, plat),
            "track_id": str((trk or {}).get("id") or ""),
            "track_name": str((trk or {}).get("name") or ""),
        }
        self.action_logs.insert(0, entry)
        self._prune_action_logs(now=now)
        self._save_action_logs()
        return entry

    def get_action_logs(
        self,
        *,
        within_minutes: int | None = None,
        limit: int = 80,
    ) -> list[dict[str, Any]]:
        now = time.time()
        if self._prune_action_logs(now=now):
            self._save_action_logs()
        items = self.action_logs
        if within_minutes is not None:
            mins = max(0, int(within_minutes))
            if mins == 0:
                return []
            cutoff = now - mins * 60.0
            items = [row for row in items if float(row.get("ts") or 0.0) >= cutoff]
        lim = max(1, min(self.MAX_ACTION_LOG_ITEMS, int(limit or 80)))
        return [dict(row) for row in items[:lim]]

    def clear_action_logs(self) -> int:
        cnt = len(self.action_logs)
        self.action_logs = []
        self._save_action_logs()
        return cnt

    # ================= 当前平台便捷属性 =================

    @property
    def client(self) -> Any:
        return self.clients[self.platform]

    @property
    def platform_label(self) -> str:
        return PLATFORM_LABELS.get(self.platform, self.platform)

    @property
    def logged_in(self) -> bool:
        return bool(self.logged_in_map.get(self.platform, False))

    @logged_in.setter
    def logged_in(self, val: bool) -> None:
        self.logged_in_map[self.platform] = bool(val)

    @property
    def profile(self) -> dict[str, Any] | None:
        return self.profiles.get(self.platform)

    @profile.setter
    def profile(self, val: dict[str, Any] | None) -> None:
        self.profiles[self.platform] = val

    def get_client(self, platform: str | None = None) -> Any:
        p = normalize_platform(platform, default=self.platform) if platform else self.platform
        return self.clients[p]

    async def close_all_clients(self) -> None:
        for cl in self.clients.values():
            try:
                await cl.close()
            except Exception:
                pass

    # ================= 持久化与链接解析插件 Cookie 同步 =================

    def _read_link_parser_cookies(self) -> tuple[float, dict[str, str]]:
        """检测并读取链接解析插件配置文件中保存的网易云/QQ音乐保活 Cookie。"""
        if not self.import_cookie_from_link_parser:
            return 0.0, {}
        candidate = self._link_parser_cfg_path
        if not candidate.exists():
            return 0.0, {}
        try:
            mtime = float(candidate.stat().st_mtime)
            cfg = json.loads(candidate.read_text(encoding="utf-8-sig"))
            raw_cookies = cfg.get("cookies") or {}
            out: dict[str, str] = {}
            for plat, cfg_key in (("netease", "netease_music_cookies"), ("qq", "qq_music_cookies")):
                val = str(raw_cookies.get(cfg_key) or "").strip()
                if _has_valid_platform_cookie(plat, val):
                    out[plat] = val
            return mtime, out
        except Exception as exc:
            logger.debug(f"[MusicTogether] 读取链接解析插件配置失败: {exc}")
            return 0.0, {}

    def _load_all_auth(self, *, import_from_link_parser: bool = True) -> None:
        self.import_cookie_from_link_parser = bool(import_from_link_parser)
        link_mtime, link_cookies = self._read_link_parser_cookies() if self.import_cookie_from_link_parser else (0.0, {})
        self._last_synced_link_mtime = link_mtime

        for plat in SUPPORTED_PLATFORMS:
            cookie = ""
            local_updated_at = 0.0
            local_source = "local"
            af = self.auth_files[plat]
            if af.exists():
                try:
                    data = json.loads(af.read_text(encoding="utf-8"))
                    cookie = str(data.get("cookie") or "").strip()
                    local_updated_at = float(data.get("updated_at") or 0.0)
                    local_source = str(data.get("source") or "local").strip() or "local"
                    prof = data.get("profile")
                    if isinstance(prof, dict):
                        self.profiles[plat] = prof
                except Exception as exc:
                    logger.warning(f"[MusicTogether] 读取 {plat} 登录态失败: {exc}")

            link_cookie = link_cookies.get(plat, "")
            link_fp = _extract_cookie_fingerprint(plat, link_cookie)
            local_fp = _extract_cookie_fingerprint(plat, cookie)
            self._last_synced_link_fp[plat] = link_fp

            should_use_link = False
            if self.import_cookie_from_link_parser and link_cookie:
                if not cookie:
                    should_use_link = True
                elif link_fp and link_fp != local_fp and link_mtime > (local_updated_at + 1.0):
                    # 链接解析插件的配置比本地 auth 更新，且关键凭证字段发生了刷新
                    should_use_link = True

            if should_use_link:
                cookie = link_cookie
                local_updated_at = link_mtime or time.time()
                local_source = "link_parser"
                logger.info(f"[MusicTogether] 已自动同步链接解析插件的 {PLATFORM_LABELS[plat]} 保活 Cookie")

            self._auth_updated_at[plat] = local_updated_at
            self._auth_source[plat] = local_source

            if cookie:
                self.clients[plat].set_cookie(cookie)
                self.logged_in_map[plat] = bool(self.clients[plat].has_login_cookie)
                if should_use_link:
                    try:
                        self.save_auth(plat, source="link_parser", updated_at=local_updated_at)
                    except Exception:
                        pass

    def sync_cookies_from_link_parser(
        self,
        *,
        platform: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """检测链接解析插件配置文件变化，自动同步更新后的保活 Cookie。

        - 若未检测到链接解析插件配置文件，静默跳过；
        - 若链接解析插件里某平台的保活 Cookie 关键字段已刷新且文件更新时间更新（或 force=True），
          立即同步到内存客户端、清空音频 URL 缓存并持久化到本地 auth 文件；
        - 若本地刚手动扫码/粘贴更新了更新的 Cookie（updated_at 更新），不会被旧文件覆盖。
        """
        if not self.import_cookie_from_link_parser and not force:
            return {"ok": True, "available": False, "synced": []}
        if not self._link_parser_cfg_path.exists():
            return {"ok": True, "available": False, "synced": []}

        try:
            current_mtime = float(self._link_parser_cfg_path.stat().st_mtime)
        except OSError:
            return {"ok": True, "available": False, "synced": []}

        if not force and current_mtime <= self._last_synced_link_mtime:
            return {"ok": True, "available": True, "synced": []}

        mtime, link_cookies = self._read_link_parser_cookies()
        self._last_synced_link_mtime = max(self._last_synced_link_mtime, mtime)
        targets = (
            [normalize_platform(platform, default=self.platform)]
            if platform
            else list(SUPPORTED_PLATFORMS)
        )

        synced: list[str] = []
        for plat in targets:
            link_cookie = link_cookies.get(plat, "")
            if not link_cookie:
                continue
            link_fp = _extract_cookie_fingerprint(plat, link_cookie)
            cur_cookie = self.clients[plat].cookie_string
            cur_fp = _extract_cookie_fingerprint(plat, cur_cookie)

            if not force:
                # 凭证未变化时无需重复覆写
                if link_fp and link_fp == cur_fp:
                    self._last_synced_link_fp[plat] = link_fp
                    continue
                # 如果链接解析插件上次已同步过同一份旧指纹，且本地后来手动更新过，不倒退覆盖
                if (
                    link_fp
                    and link_fp == self._last_synced_link_fp.get(plat)
                    and cur_cookie
                ):
                    continue
                # 若本地登录态时间更新且非空，不覆盖更新的手动登录凭证
                if (
                    cur_cookie
                    and self._auth_source.get(plat) != "link_parser"
                    and self._auth_updated_at.get(plat, 0.0) > (mtime + 1.0)
                ):
                    self._last_synced_link_fp[plat] = link_fp
                    continue

            if link_cookie != cur_cookie:
                self.clients[plat].set_cookie(link_cookie)
                self.logged_in_map[plat] = bool(self.clients[plat].has_login_cookie)
                self._auth_updated_at[plat] = mtime or time.time()
                self._auth_source[plat] = "link_parser"
                self._last_synced_link_fp[plat] = link_fp
                try:
                    self.save_auth(plat, source="link_parser", updated_at=self._auth_updated_at[plat])
                except Exception:
                    pass
                synced.append(plat)
                logger.info(
                    f"[MusicTogether] 检测到链接解析插件已刷新 {PLATFORM_LABELS[plat]} 保活 Cookie，已自动同步"
                )
            else:
                self._last_synced_link_fp[plat] = link_fp

        return {
            "ok": True,
            "available": True,
            "synced": synced,
            "mtime": mtime,
        }

    def save_auth(
        self,
        platform: str | None = None,
        *,
        source: str | None = None,
        updated_at: float | None = None,
    ) -> None:
        plat = normalize_platform(platform, default=self.platform) if platform else self.platform
        ts = float(updated_at) if updated_at is not None else time.time()
        src = str(source or self._auth_source.get(plat) or "local")
        self._auth_updated_at[plat] = ts
        self._auth_source[plat] = src
        payload = {
            "platform": plat,
            "cookie": self.clients[plat].cookie_string,
            "profile": self.profiles.get(plat),
            "source": src,
            "updated_at": ts,
        }
        self.auth_files[plat].write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def persist_refreshed_platform_cookie(self, platform: str) -> None:
        """当客户端（如 QQ 音乐 refresh_musickey）在运行中自动续签了 Cookie，持久化到本地 auth 并尝试同步回写链接解析配置。"""
        plat = normalize_platform(platform, default=self.platform)
        now = time.time()
        try:
            self.save_auth(plat, source="auto_refresh", updated_at=now)
        except Exception as exc:
            logger.debug(f"[MusicTogether] 保存续签后的 {plat} Cookie 失败: {exc}")

        if not self.import_cookie_from_link_parser or not self._link_parser_cfg_path.exists():
            return
        cfg_key = "qq_music_cookies" if plat == "qq" else "netease_music_cookies"
        new_cookie = self.clients[plat].cookie_string
        if not new_cookie:
            return
        try:
            raw_text = self._link_parser_cfg_path.read_text(encoding="utf-8-sig")
            cfg = json.loads(raw_text)
            if isinstance(cfg, dict) and isinstance(cfg.get("cookies"), dict):
                if cfg["cookies"].get(cfg_key) != new_cookie:
                    cfg["cookies"][cfg_key] = new_cookie
                    self._link_parser_cfg_path.write_text(
                        json.dumps(cfg, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                    self._last_synced_link_mtime = float(self._link_parser_cfg_path.stat().st_mtime)
                    self._last_synced_link_fp[plat] = _extract_cookie_fingerprint(plat, new_cookie)
                    logger.info(f"[MusicTogether] 已将自动续签的 {PLATFORM_LABELS[plat]} Cookie 回写到链接解析插件配置")
        except Exception as exc:
            logger.debug(f"[MusicTogether] 回写续签后的 {plat} Cookie 到链接解析配置失败: {exc}")

    def _sync_active_to_platform_bucket(self) -> None:
        self._platform_states[self.platform] = {
            "queue": self.queue[: self.MAX_QUEUE_SIZE],
            "current_index": self.current_index,
            "position_sec": self.estimated_position_sec(),
            "duration_sec": self.effective_duration_sec(),
            "history": self.history[:60],
        }

    def _restore_platform_bucket(self, plat: str) -> None:
        bucket = self._platform_states.get(plat) or {}
        self.queue = list(bucket.get("queue") or [])[: self.MAX_QUEUE_SIZE]
        self.current_index = int(bucket.get("current_index", -1))
        if self.current_index >= len(self.queue):
            self.current_index = len(self.queue) - 1
        self.position_sec = max(0.0, float(bucket.get("position_sec") or 0.0))
        self.duration_sec = max(0.0, float(bucket.get("duration_sec") or 0.0))
        self.history = list(bucket.get("history") or [])[:60]
        self.position_updated_at = time.time()
        self._queue_version += 1

    def _load_state(self) -> None:
        if not self.state_file.exists():
            return
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            saved_plat = normalize_platform(data.get("active_platform"), default=self.platform)
            self.platform = saved_plat

            raw_buckets = data.get("platform_states")
            if isinstance(raw_buckets, dict):
                for p in SUPPORTED_PLATFORMS:
                    b = raw_buckets.get(p)
                    if isinstance(b, dict):
                        q = list(b.get("queue") or [])[: self.MAX_QUEUE_SIZE]
                        idx = int(b.get("current_index", -1))
                        if idx >= len(q):
                            idx = len(q) - 1
                        self._platform_states[p] = {
                            "queue": q,
                            "current_index": idx,
                            "position_sec": max(0.0, float(b.get("position_sec") or 0.0)),
                            "duration_sec": max(0.0, float(b.get("duration_sec") or 0.0)),
                            "history": list(b.get("history") or [])[:60],
                        }
            else:
                # 兼容旧版单平台（网易云）room_state.json
                q = list(data.get("queue") or [])[: self.MAX_QUEUE_SIZE]
                idx = int(data.get("current_index", -1))
                if idx >= len(q):
                    idx = len(q) - 1
                self._platform_states["netease"] = {
                    "queue": q,
                    "current_index": idx,
                    "position_sec": 0.0,
                    "duration_sec": 0.0,
                    "history": list(data.get("history") or [])[:60],
                }

            self._restore_platform_bucket(self.platform)

            self.play_mode = str(data.get("play_mode") or "sequence")
            if "auto_recommend" in data:
                self.auto_recommend = bool(data["auto_recommend"])
            self.recommend_source = str(data.get("recommend_source") or "auto")
            raw_seed = data.get("simi_seed_track")
            if isinstance(raw_seed, dict) and raw_seed.get("id"):
                self.simi_seed_track = {
                    "id": str(raw_seed.get("id") or ""),
                    "name": str(raw_seed.get("name") or ""),
                    "artist": str(raw_seed.get("artist") or ""),
                    "platform": str(raw_seed.get("platform") or self.platform),
                }
            saved_web_actor = str(data.get("web_actor_name") or "").strip()
            if saved_web_actor:
                self.web_actor_name = saved_web_actor
                self.web_actor_source = str(data.get("web_actor_source") or "cached")
            raw_pq = data.get("platform_qualities")
            if isinstance(raw_pq, dict):
                for p in SUPPORTED_PLATFORMS:
                    if raw_pq.get(p):
                        self.platform_qualities[p] = normalize_platform_quality(
                            p, raw_pq.get(p), default=self.platform_qualities[p]
                        )
            elif data.get("quality"):
                self.platform_qualities[self.platform] = normalize_platform_quality(
                    self.platform, data.get("quality"), default=self.platform_qualities[self.platform]
                )
            self.default_quality = self.platform_qualities[self.platform]
        except Exception as exc:
            logger.warning(f"[MusicTogether] 读取播放状态失败: {exc}")

    def _save_state(self) -> None:
        try:
            self._sync_active_to_platform_bucket()
            payload = {
                "active_platform": self.platform,
                "platform_states": self._platform_states,
                # 保留顶层兼容字段，方便旧工具或调试查看
                "queue": self.queue[: self.MAX_QUEUE_SIZE],
                "current_index": self.current_index,
                "play_mode": self.play_mode,
                "auto_recommend": self.auto_recommend,
                "recommend_source": self.recommend_source,
                "simi_seed_track": self.simi_seed_track,
                "web_actor_name": self.web_actor_name,
                "web_actor_source": self.web_actor_source,
                "quality": self.default_quality,
                "platform_qualities": dict(self.platform_qualities),
                "history": self.history[:60],
                "updated_at": time.time(),
            }
            self.state_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:
            logger.debug(f"[MusicTogether] 保存播放状态失败: {exc}")

    # ================= 平台切换 =================

    async def switch_platform(self, platform: str, *, actor: str = "用户") -> dict[str, Any]:
        """在网易云音乐 / QQ音乐之间自由切换，并持久化为下次进入的默认平台。"""
        target = normalize_platform(platform, default="")
        if target not in SUPPORTED_PLATFORMS:
            return {"ok": False, "error": f"不支持的音乐平台: {platform}（支持 netease / qq / apple）"}

        async with self._lock:
            if target == self.platform:
                return {
                    "ok": True,
                    "changed": False,
                    "platform": self.platform,
                    "platform_label": self.platform_label,
                    "state": self.build_snapshot(include_lyrics=False),
                }
            # 保存旧平台进度与队列，并暂停当前播放避免切平台后突然出声或冲突
            self._sync_active_to_platform_bucket()
            self.is_playing = False
            self.platform = target
            self.default_quality = self.platform_qualities.get(
                target, normalize_platform_quality(target, self.default_quality, default="lossless")
            )
            self.sync_cookies_from_link_parser(platform=target)
            self._restore_platform_bucket(target)
            self.current_lyrics = {"song_id": "", "lines": [], "instrumental": False}
            self.current_stream_meta = {}
            self.last_activity_at = time.time()
            self.last_action_by = actor
            self.last_action_note = f"{actor}切换到了 {self.platform_label}"
            self._record_action_log(
                actor=actor,
                action="switch_platform",
                summary=self.last_action_note,
                platform=self.platform,
            )

            if self.current_track:
                await self._prepare_current_track_assets()
            self._save_state()

        # 如果该平台有登录态但还没拉过昵称，顺手刷新一次
        if self.clients[target].has_login_cookie and not self.profiles.get(target):
            try:
                await self.refresh_account(platform=target)
            except Exception:
                pass

        await self.broadcast_state(
            event_type="platform_change",
            extra={"platform": self.platform, "platform_label": self.platform_label, "actor": actor},
        )
        return {
            "ok": True,
            "changed": True,
            "platform": self.platform,
            "platform_label": self.platform_label,
            "state": self.build_snapshot(include_lyrics=False),
        }

    # ================= 占位曲目按需补全 =================

    @staticmethod
    def _is_stub_track(track: dict[str, Any] | None) -> bool:
        if not isinstance(track, dict):
            return True
        if track.get("_stub"):
            return True
        name = str(track.get("name") or "").strip()
        return (not name) or name.startswith("加载中")

    async def _hydrate_queue_indices(self, indices: list[int]) -> None:
        """按需将队列中尚未补全信息的轻量占位曲目（仅含 id）补齐为歌名/歌手/封面等元数据。"""
        need_map: dict[str, list[int]] = {}
        for idx in indices:
            if 0 <= idx < len(self.queue):
                item = self.queue[idx]
                sid = str(item.get("id") or "").strip()
                if sid and self._is_stub_track(item):
                    need_map.setdefault(sid, []).append(idx)
        if not need_map:
            return
        details = await self.client.get_song_detail(list(need_map.keys()))
        by_id = {str(d.get("id")): d for d in details if d.get("id")}
        for sid, idx_list in need_map.items():
            detail = by_id.get(sid)
            if not detail:
                continue
            for idx in idx_list:
                if 0 <= idx < len(self.queue) and str(self.queue[idx].get("id")) == sid:
                    src = self.queue[idx].get("source") or "playlist"
                    hydrated = dict(detail)
                    hydrated["source"] = src
                    hydrated["platform"] = self.platform
                    self.queue[idx] = hydrated

    async def get_queue_slice(self, offset: int = 0, limit: int = 80) -> dict[str, Any]:
        """分页读取播放队列；如遇尚未加载详情的占位项，自动为本页补齐歌名/歌手/封面。"""
        off = max(0, int(offset or 0))
        lim = max(1, min(300, int(limit or 80)))
        async with self._lock:
            total = len(self.queue)
            end = min(total, off + lim)
            if off < end:
                await self._hydrate_queue_indices(list(range(off, end)))
            items = [dict(self.queue[i], _queue_index=i) for i in range(off, end)]
            return {
                "ok": True,
                "platform": self.platform,
                "total": total,
                "offset": off,
                "limit": lim,
                "has_more": end < total,
                "current_index": self.current_index,
                "queue_version": self._queue_version,
                "items": items,
            }

    def set_web_actor_name(self, name: str, *, source: str = "session") -> bool:
        clean = str(name or "").strip()
        if not clean:
            return False
        changed = (clean != self.web_actor_name) or (source != self.web_actor_source)
        self.web_actor_name = clean
        self.web_actor_source = source
        if changed:
            self._save_state()
        return changed

    def get_web_actor_name(self, fallback: str = "网页端") -> str:
        name = str(self.web_actor_name or "").strip()
        return name or fallback

    def _track_like_keys(self, track: dict[str, Any] | None) -> set[str]:
        if not isinstance(track, dict):
            return set()
        keys: set[str] = set()
        for k in ("id", "song_mid", "song_id"):
            val = str(track.get(k) or "").strip()
            if val:
                keys.add(val)
        return keys

    def is_track_liked(self, track: dict[str, Any] | None = None, *, platform: str | None = None) -> bool:
        plat = normalize_platform(platform, default=self.platform) if platform else self.platform
        target = track if track is not None else self.current_track
        keys = self._track_like_keys(target)
        if not keys:
            return False
        liked_set = self.liked_ids_map.get(plat) or set()
        return bool(keys & liked_set)

    async def refresh_liked_ids(self, *, platform: str | None = None, force: bool = False) -> set[str]:
        plat = normalize_platform(platform, default=self.platform) if platform else self.platform
        if not self.logged_in_map.get(plat):
            self.liked_ids_map[plat] = set()
            self._liked_ids_synced_at[plat] = 0.0
            return set()
        now = time.time()
        if not force and self._liked_ids_synced_at.get(plat, 0.0) and (now - self._liked_ids_synced_at[plat]) < 300:
            return self.liked_ids_map.get(plat) or set()
        prof = self.profiles.get(plat) or {}
        uid = str(prof.get("user_id") or "").strip()
        client = self.clients.get(plat)
        getter = getattr(client, "get_liked_song_ids", None)
        if not callable(getter):
            return self.liked_ids_map.get(plat) or set()
        try:
            ids = await getter(uid)
            if isinstance(ids, (set, list, tuple)):
                self.liked_ids_map[plat] = {str(x).strip() for x in ids if str(x or "").strip()}
                self._liked_ids_synced_at[plat] = now
        except Exception as exc:
            logger.debug(f"[MusicTogether] 刷新 {plat} 红心歌单失败: {exc}")
        return self.liked_ids_map.get(plat) or set()

    async def set_track_like(
        self,
        song_id: str,
        *,
        like: bool | None = None,
        actor: str = "网页端",
    ) -> dict[str, Any]:
        """收藏或取消收藏歌曲，同步更新本地红心集合、操作日志与网页实时状态。"""
        plat = self.platform
        sid = str(song_id or "").strip()
        track: dict[str, Any] | None = None
        if self.current_track and str(self.current_track.get("id") or "") == sid:
            track = self.current_track
        else:
            for item in self.queue:
                if str(item.get("id") or "") == sid:
                    track = item
                    break
        keys = self._track_like_keys(track)
        if sid:
            keys.add(sid)

        if like is None:
            target_like = not bool(keys & (self.liked_ids_map.get(plat) or set()))
        else:
            target_like = bool(like)

        res = await self.client.like_song(sid, like=target_like)
        if not res.get("ok"):
            return res

        async with self._lock:
            liked_set = self.liked_ids_map.setdefault(plat, set())
            if target_like:
                liked_set.update(keys)
            else:
                liked_set.difference_update(keys)
            self._liked_ids_synced_at[plat] = time.time()
            tname = str((track or {}).get("name") or "").strip()
            self.last_activity_at = time.time()
            self.last_action_by = actor
            if tname:
                self.last_action_note = f"{actor}{'红心收藏了' if target_like else '取消红心了'}《{tname}》"
            else:
                self.last_action_note = f"{actor}{'点了红心' if target_like else '取消了红心'}"
            self._record_action_log(
                actor=actor,
                action="like" if target_like else "unlike",
                summary=self.last_action_note,
                track=track,
            )

        await self.broadcast_state(
            event_type="like_change",
            extra={"song_id": sid, "liked": target_like, "actor": actor},
        )
        return {
            **res,
            "ok": True,
            "song_id": sid,
            "liked": target_like,
            "current_track_liked": self.is_track_liked(),
        }

    # ================= 登录状态刷新 =================

    async def refresh_account(self, *, platform: str | None = None, source: str | None = None) -> dict[str, Any]:
        plat = normalize_platform(platform, default=self.platform) if platform else self.platform
        status = await self.clients[plat].get_account_status()
        self.logged_in_map[plat] = bool(status.get("logged_in"))
        self.profiles[plat] = status.get("profile") if self.logged_in_map[plat] else None
        keep_ts = self._auth_updated_at.get(plat) or time.time()
        self.save_auth(plat, source=source or self._auth_source.get(plat) or "local", updated_at=keep_ts if source is None else time.time())
        if self.logged_in_map[plat]:
            await self.refresh_liked_ids(platform=plat, force=True)
        else:
            self.liked_ids_map[plat] = set()
            self._liked_ids_synced_at[plat] = 0.0
        if plat == self.platform:
            await self.broadcast_state()
        return {"platform": plat, "logged_in": self.logged_in_map[plat], "profile": self.profiles[plat]}

    async def refresh_all_accounts(self) -> None:
        self.sync_cookies_from_link_parser()
        for plat in SUPPORTED_PLATFORMS:
            if self.clients[plat].has_login_cookie:
                try:
                    await self.refresh_account(platform=plat)
                except Exception as exc:
                    logger.debug(f"[MusicTogether] 刷新 {plat} 登录态失败: {exc}")

    async def set_cookie_and_verify(
        self,
        raw_cookie: str,
        *,
        platform: str | None = None,
        source: str = "manual",
    ) -> dict[str, Any]:
        plat = normalize_platform(platform, default=self.platform) if platform else self.platform
        self.clients[plat].set_cookie(raw_cookie)
        res = await self.refresh_account(platform=plat, source=source)
        return res

    async def logout(self, *, platform: str | None = None) -> dict[str, Any]:
        plat = normalize_platform(platform, default=self.platform) if platform else self.platform
        if plat == "apple" and hasattr(self.clients[plat], "wrapper"):
            try:
                await self.clients[plat].wrapper.clear_session()
            except Exception:
                pass
        self.clients[plat].set_cookie("")
        self.logged_in_map[plat] = False
        self.profiles[plat] = None
        self.save_auth(plat, source="logout", updated_at=time.time())
        if plat == self.platform:
            await self.broadcast_state()
        return {"platform": plat, "logged_in": False, "profile": None}

    # ================= 当前进度与歌词计算 =================

    @property
    def current_track(self) -> dict[str, Any] | None:
        if 0 <= self.current_index < len(self.queue):
            return self.queue[self.current_index]
        return None

    def estimated_position_sec(self) -> float:
        pos = float(self.position_sec or 0.0)
        if self.is_playing:
            elapsed = max(0.0, time.time() - float(self.position_updated_at or time.time()))
            pos += elapsed
        dur = self.effective_duration_sec()
        if dur > 0:
            pos = min(pos, dur)
        return round(max(0.0, pos), 2)

    def effective_duration_sec(self) -> float:
        if self.duration_sec and self.duration_sec > 0:
            return float(self.duration_sec)
        track = self.current_track
        if track and track.get("duration_sec"):
            return float(track["duration_sec"])
        return 0.0

    def get_lyric_window(
        self,
        pos_sec: float | None = None,
        radius: int | None = None,
        *,
        before: int | None = None,
        after: int | None = None,
    ) -> dict[str, Any]:
        lines = self.current_lyrics.get("lines") or []
        if before is None:
            before = self.lyric_context_before if radius is None else int(radius)
        if after is None:
            after = self.lyric_context_after if radius is None else int(radius)
        before = max(0, min(30, int(before)))
        after = max(0, min(30, int(after)))
        if not lines:
            return {
                "current_index": -1,
                "current_line": "",
                "current_tline": "",
                "nearby": [],
                "before": before,
                "after": after,
                "instrumental": bool(self.current_lyrics.get("instrumental")),
            }
        pos = self.estimated_position_sec() if pos_sec is None else float(pos_sec)
        idx = -1
        for i, item in enumerate(lines):
            if float(item.get("time_sec", 0.0)) <= pos + 0.35:
                idx = i
            else:
                break
        if idx < 0:
            idx = 0
        start = max(0, idx - before)
        end = min(len(lines), idx + after + 1)
        nearby = []
        for i in range(start, end):
            row = lines[i]
            nearby.append(
                {
                    "index": i,
                    "is_current": i == idx,
                    "time": format_mmss(row.get("time_sec", 0.0)),
                    "text": row.get("text", ""),
                    "ttext": row.get("ttext", ""),
                }
            )
        cur = lines[idx]
        return {
            "current_index": idx,
            "current_line": cur.get("text", ""),
            "current_tline": cur.get("ttext", ""),
            "nearby": nearby,
            "before": before,
            "after": after,
            "instrumental": False,
        }

    # ================= 状态快照 & WS 广播 =================

    def build_snapshot(self, *, include_lyrics: bool = True, include_full_queue: bool = False) -> dict[str, Any]:
        track = self.current_track
        pos = self.estimated_position_sec()
        dur = self.effective_duration_sec()
        lyric_win = self.get_lyric_window(pos)
        total_q = len(self.queue)
        if include_full_queue or total_q <= self.SNAPSHOT_QUEUE_WINDOW:
            queue_payload = [dict(t, _queue_index=i) for i, t in enumerate(self.queue)]
            queue_window_offset = 0
        else:
            half = self.SNAPSHOT_QUEUE_WINDOW // 2
            cur = max(0, self.current_index)
            start = max(0, min(cur - half, total_q - self.SNAPSHOT_QUEUE_WINDOW))
            end = min(total_q, start + self.SNAPSHOT_QUEUE_WINDOW)
            queue_payload = [dict(self.queue[i], _queue_index=i) for i in range(start, end)]
            queue_window_offset = start

        accounts_summary = {
            p: {
                "platform": p,
                "label": PLATFORM_LABELS[p],
                "logged_in": bool(self.logged_in_map.get(p, False)),
                "profile": self.profiles.get(p),
            }
            for p in SUPPORTED_PLATFORMS
        }

        apple_client = self.clients.get("apple")
        apple_wrapper_status = (
            apple_client.wrapper.get_status()
            if apple_client is not None and hasattr(apple_client, "wrapper")
            else None
        )
        if isinstance(apple_wrapper_status, dict):
            apple_sf = str(
                (self.profiles.get("apple") or {}).get("storefront")
                or getattr(apple_client, "storefront", "")
                or apple_wrapper_status.get("storefront")
                or "cn"
            ).strip().lower()
            if apple_sf:
                apple_wrapper_status = {**apple_wrapper_status, "storefront": apple_sf}

        snap: dict[str, Any] = {
            "version": self._state_version,
            "queue_version": self._queue_version,
            "server_time": time.time(),
            "online_clients": len(self._ws_clients),
            "platform": self.platform,
            "platform_label": self.platform_label,
            "supported_platforms": [
                {"id": p, "label": PLATFORM_LABELS[p]} for p in SUPPORTED_PLATFORMS
            ],
            "accounts": accounts_summary,
            "apple_wrapper": apple_wrapper_status,
            "logged_in": self.logged_in,
            "profile": self.profile,
            "current_index": self.current_index,
            "current_track": track,
            "current_track_liked": self.is_track_liked(track),
            "is_playing": self.is_playing,
            "position_sec": pos,
            "position_text": format_mmss(pos),
            "duration_sec": dur,
            "duration_text": format_mmss(dur),
            "play_mode": self.play_mode,
            "auto_recommend": self.auto_recommend,
            "recommend_source": self.recommend_source,
            "simi_seed_track": self.simi_seed_track,
            "web_actor_name": self.get_web_actor_name(),
            "web_actor_source": self.web_actor_source,
            "quality": self.default_quality,
            "quality_label": get_quality_label(self.platform, self.default_quality),
            "platform_qualities": dict(self.platform_qualities),
            "quality_options": [
                {"value": v, "label": lbl}
                for v, lbl in PLATFORM_QUALITY_OPTIONS.get(self.platform, NETEASE_QUALITY_OPTIONS)
            ],
            "link_parser_sync_available": self._link_parser_cfg_path.exists(),
            "link_parser_sync_enabled": self.import_cookie_from_link_parser,
            "auth_source": self._auth_source.get(self.platform, "local"),
            "last_action_by": self.last_action_by,
            "last_action_note": self.last_action_note,
            "last_activity_at": self.last_activity_at,
            "action_logs": self.get_action_logs(limit=40),
            "action_logs_total": len(self.action_logs),
            "preferences": self.get_runtime_preferences(),
            "stream_meta": self.current_stream_meta,
            "lyric_window": lyric_win,
            "queue": queue_payload,
            "queue_total": total_q,
            "queue_window_offset": queue_window_offset,
            "history": self.history[:20],
        }
        if include_lyrics:
            snap["lyrics"] = self.current_lyrics
        return snap

    def register_ws(self, ws: Any) -> None:
        self._ws_clients.add(ws)

    def unregister_ws(self, ws: Any) -> None:
        self._ws_clients.discard(ws)

    async def broadcast_state(self, *, event_type: str = "state", extra: dict[str, Any] | None = None) -> None:
        self._state_version += 1
        if not self._ws_clients:
            return
        payload = {
            "type": event_type,
            "state": self.build_snapshot(include_lyrics=True),
        }
        if extra:
            payload["extra"] = extra
        dead = []
        for ws in list(self._ws_clients):
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._ws_clients.discard(ws)

    # ================= 核心播放控制 =================

    async def _prepare_current_track_assets(self) -> None:
        if 0 <= self.current_index < len(self.queue):
            prefetch = [
                i
                for i in range(max(0, self.current_index - 1), min(len(self.queue), self.current_index + 6))
                if self._is_stub_track(self.queue[i])
            ]
            if prefetch:
                await self._hydrate_queue_indices(prefetch)
        track = self.current_track
        if not track:
            self.current_lyrics = {"song_id": "", "lines": [], "instrumental": False}
            self.current_stream_meta = {}
            return
        sid = str(track.get("id") or "")
        if not sid:
            return
        # 播放前顺手检测链接解析插件是否刷新了保活 Cookie
        self.sync_cookies_from_link_parser(platform=self.platform)
        # 若曲目携带 media_mid，同步预热到 QQ 客户端缓存，避免二次查详情
        if self.platform == "qq" and isinstance(self.client, QQMusicClient) and sid not in self.client._track_detail_cache:
            self.client._track_detail_cache[sid] = dict(track)

        if not self.duration_sec and track.get("duration_sec"):
            self.duration_sec = float(track.get("duration_sec") or 0.0)
        lyrics_task = self.client.get_lyrics(sid)
        url_task = self.client.get_song_url(sid, level=self.default_quality)
        lyrics, stream_info = await asyncio.gather(lyrics_task, url_task)
        if stream_info.get("cookie_refreshed"):
            self.persist_refreshed_platform_cookie(self.platform)
        self.current_lyrics = lyrics
        self.current_stream_meta = {
            "song_id": sid,
            "platform": self.platform,
            "ok": bool(stream_info.get("ok", True)),
            "error": str(stream_info.get("error") or ""),
            "requested_level": stream_info.get("requested_level", self.default_quality),
            "level": stream_info.get("level", ""),
            "level_label": stream_info.get("level_label", ""),
            "downgraded": bool(stream_info.get("downgraded", False)),
            "br": stream_info.get("br", 0),
            "is_trial": bool(stream_info.get("is_trial", False)),
            "type": stream_info.get("type", "mp3"),
            "mime_type": stream_info.get("mime_type", "audio/mpeg"),
        }

    def _record_history(self, track: dict[str, Any]) -> None:
        if not track or not track.get("id"):
            return
        sid = str(track["id"])
        self.history = [h for h in self.history if str(h.get("id")) != sid]
        entry = dict(track)
        entry["platform"] = self.platform
        entry["played_at"] = time.time()
        self.history.insert(0, entry)
        self.history = self.history[:60]

    async def play_playlist_all(
        self,
        playlist_id: str,
        *,
        start_song_id: str = "",
        actor: str = "用户",
    ) -> dict[str, Any]:
        """一键载入整张歌单的全部歌曲（支持上千首不截断）。"""
        overview = await self.client.get_playlist_overview(playlist_id)
        pl_meta = overview.get("playlist")
        track_ids: list[str] = list(overview.get("track_ids") or [])
        initial_tracks: dict[str, dict[str, Any]] = overview.get("initial_tracks") or {}
        if not pl_meta or not track_ids:
            return {"ok": False, "error": "歌单为空或无法读取"}

        dedup_ids = list(dict.fromkeys(track_ids))[: self.MAX_QUEUE_SIZE]
        start_idx = 0
        start_sid = str(start_song_id or "").strip()
        if start_sid and start_sid in dedup_ids:
            start_idx = dedup_ids.index(start_sid)

        eager_set: list[str] = []
        for idx in list(range(0, min(len(dedup_ids), 80))) + list(
            range(max(0, start_idx - 10), min(len(dedup_ids), start_idx + 40))
        ):
            sid = dedup_ids[idx]
            if sid not in initial_tracks and sid not in self.client._track_detail_cache:
                eager_set.append(sid)
        if eager_set:
            await self.client.get_song_detail(list(dict.fromkeys(eager_set)))

        new_q: list[dict[str, Any]] = []
        for sid in dedup_ids:
            item = initial_tracks.get(sid) or self.client._track_detail_cache.get(sid)
            if item:
                t = dict(item)
                t["source"] = "playlist"
                t["platform"] = self.platform
                new_q.append(t)
            else:
                new_q.append(
                    {
                        "id": sid,
                        "platform": self.platform,
                        "name": "",
                        "artist": "",
                        "album": "",
                        "cover": "",
                        "duration_ms": 0,
                        "duration_sec": 0.0,
                        "fee": 0,
                        "vip": False,
                        "source": "playlist",
                        "_stub": True,
                    }
                )

        async with self._lock:
            self.queue = new_q
            self.current_index = start_idx
            self._queue_version += 1
            self.is_playing = True
            self.position_sec = 0.0
            cur_track = self.queue[self.current_index]
            self.duration_sec = float(cur_track.get("duration_sec") or 0.0)
            self.position_updated_at = time.time()
            self.last_activity_at = time.time()
            self.last_action_by = actor
            pl_name = str(pl_meta.get("name") or playlist_id)
            self.last_action_note = f"{actor}载入了歌单《{pl_name}》（共 {len(self.queue)} 首）"
            self._record_action_log(
                actor=actor,
                action="play_playlist",
                summary=self.last_action_note,
                track=cur_track,
            )
            await self._prepare_current_track_assets()
            if self.current_track:
                self._record_history(self.current_track)
            self._save_state()

        await self.broadcast_state(event_type="track_change", extra={"command": "play_playlist", "actor": actor})
        return {
            "ok": True,
            "playlist": pl_meta,
            "loaded_count": len(new_q),
            "current_track": self.current_track,
            "state": self.build_snapshot(include_lyrics=False),
        }

    async def play_track(
        self,
        track: dict[str, Any],
        *,
        actor: str = "用户",
        note: str = "",
        replace_queue: bool = False,
        extra_tracks: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        async with self._lock:
            sid = str(track.get("id") or "").strip()
            if not sid:
                return {"ok": False, "error": "曲目缺少有效 ID"}

            track = dict(track)
            track["platform"] = self.platform

            if replace_queue:
                new_q = [track]
                if extra_tracks:
                    seen = {sid}
                    for item in extra_tracks:
                        tid = str(item.get("id") or "")
                        if tid and tid not in seen:
                            seen.add(tid)
                            copy_item = dict(item)
                            copy_item["platform"] = self.platform
                            new_q.append(copy_item)
                self.queue = new_q[: self.MAX_QUEUE_SIZE]
                self.current_index = 0
                self._queue_version += 1
            else:
                existing_idx = next((i for i, t in enumerate(self.queue) if str(t.get("id")) == sid), -1)
                if existing_idx >= 0:
                    self.current_index = existing_idx
                    self.queue[existing_idx] = track
                else:
                    insert_pos = self.current_index + 1 if 0 <= self.current_index < len(self.queue) else len(self.queue)
                    self.queue.insert(insert_pos, track)
                    self.current_index = insert_pos
                    self._queue_version += 1
                if extra_tracks:
                    seen = {str(t.get("id")) for t in self.queue}
                    added_extra = False
                    for item in extra_tracks:
                        tid = str(item.get("id") or "")
                        if tid and tid not in seen:
                            seen.add(tid)
                            copy_item = dict(item)
                            copy_item["platform"] = self.platform
                            self.queue.append(copy_item)
                            added_extra = True
                    if added_extra:
                        self._queue_version += 1
                self.queue = self.queue[: self.MAX_QUEUE_SIZE]

            self.is_playing = True
            self.position_sec = 0.0
            self.duration_sec = float(track.get("duration_sec") or 0.0)
            self.position_updated_at = time.time()
            self.last_activity_at = time.time()
            self.last_action_by = actor
            self.last_action_note = note or f"{actor}点了《{track.get('name')}》"
            self._record_action_log(
                actor=actor,
                action="play_track",
                summary=self.last_action_note,
                track=track,
            )
            self._record_history(track)
            await self._prepare_current_track_assets()
            self._save_state()

        await self.broadcast_state(event_type="track_change", extra={"command": "play_track", "actor": actor})
        return {"ok": True, "state": self.build_snapshot(include_lyrics=False)}

    async def play_index(self, index: int, *, actor: str = "用户") -> dict[str, Any]:
        async with self._lock:
            if not self.queue:
                return {"ok": False, "error": "播放列表为空"}
            if index < 0 or index >= len(self.queue):
                return {"ok": False, "error": "索引超出范围"}
            self.current_index = index
            if self._is_stub_track(self.queue[index]):
                await self._hydrate_queue_indices([index])
            track = self.queue[index]
            self.is_playing = True
            self.position_sec = 0.0
            self.duration_sec = float(track.get("duration_sec") or 0.0)
            self.position_updated_at = time.time()
            self.last_activity_at = time.time()
            self.last_action_by = actor
            self.last_action_note = f"{actor}切换到《{track.get('name')}》"
            self._record_action_log(
                actor=actor,
                action="play_index",
                summary=self.last_action_note,
                track=track,
            )
            self._record_history(track)
            await self._prepare_current_track_assets()
            self._save_state()

        await self.broadcast_state(event_type="track_change", extra={"command": "play_index", "actor": actor})
        return {"ok": True, "state": self.build_snapshot(include_lyrics=False)}

    async def enqueue_tracks(
        self,
        tracks: list[dict[str, Any]],
        *,
        play_next: bool = False,
        actor: str = "用户",
    ) -> dict[str, Any]:
        added = 0
        auto_started = False
        async with self._lock:
            seen = {str(t.get("id")) for t in self.queue}
            insert_at = self.current_index + 1 if (play_next and 0 <= self.current_index < len(self.queue)) else len(self.queue)
            for item in tracks:
                tid = str(item.get("id") or "")
                if not tid or tid in seen:
                    continue
                seen.add(tid)
                copy_item = dict(item)
                copy_item["platform"] = self.platform
                self.queue.insert(insert_at, copy_item)
                insert_at += 1
                added += 1
            self.queue = self.queue[: self.MAX_QUEUE_SIZE]
            if added:
                self._queue_version += 1
            if self.current_index < 0 and self.queue:
                self.current_index = 0
                self.is_playing = True
                self.position_sec = 0.0
                self.duration_sec = float(self.queue[0].get("duration_sec") or 0.0)
                self.position_updated_at = time.time()
                self._record_history(self.queue[0])
                await self._prepare_current_track_assets()
                auto_started = True
            self.last_activity_at = time.time()
            self.last_action_by = actor
            if added:
                if added == 1 and tracks:
                    tname = str((tracks[0] or {}).get("name") or "")
                    self.last_action_note = (
                        f"{actor}{'插播了下一首' if play_next else '加入了'}《{tname}》"
                        if tname
                        else f"{actor}加入了 1 首歌曲"
                    )
                else:
                    self.last_action_note = f"{actor}加入了 {added} 首歌曲"
                self._record_action_log(
                    actor=actor,
                    action="enqueue",
                    summary=self.last_action_note,
                    track=tracks[0] if tracks else None,
                )
            self._save_state()

        await self.broadcast_state(
            event_type="track_change" if auto_started else "state",
            extra={"command": "enqueue", "added": added, "actor": actor},
        )
        return {"ok": True, "added": added, "auto_started": auto_started, "queue_len": len(self.queue)}

    async def remove_from_queue(self, index: int, *, actor: str = "用户") -> dict[str, Any]:
        track_changed = False
        async with self._lock:
            if index < 0 or index >= len(self.queue):
                return {"ok": False, "error": "索引超出范围"}
            removed = self.queue.pop(index)
            if not self.queue:
                self.current_index = -1
                self.is_playing = False
                self.position_sec = 0.0
                self.duration_sec = 0.0
                self.current_lyrics = {"song_id": "", "lines": [], "instrumental": False}
                track_changed = True
            elif index < self.current_index:
                self.current_index -= 1
            elif index == self.current_index:
                if self.current_index >= len(self.queue):
                    self.current_index = len(self.queue) - 1
                self.position_sec = 0.0
                self.position_updated_at = time.time()
                await self._prepare_current_track_assets()
                track_changed = True
            self.last_action_by = actor
            self.last_action_note = f"{actor}移除了《{removed.get('name')}》"
            self._record_action_log(
                actor=actor,
                action="remove_track",
                summary=self.last_action_note,
                track=removed,
            )
            self.last_activity_at = time.time()
            self._queue_version += 1
            self._save_state()
        await self.broadcast_state(event_type="track_change" if track_changed else "state")
        return {"ok": True, "removed": removed}

    async def clear_queue(self, *, keep_current: bool = True, actor: str = "用户") -> dict[str, Any]:
        async with self._lock:
            if keep_current and self.current_track:
                self.queue = [self.current_track]
                self.current_index = 0
            else:
                self.queue = []
                self.current_index = -1
                self.is_playing = False
                self.position_sec = 0.0
                self.duration_sec = 0.0
                self.current_lyrics = {"song_id": "", "lines": [], "instrumental": False}
            self.last_action_by = actor
            self.last_action_note = f"{actor}整理了播放队列"
            self._record_action_log(
                actor=actor,
                action="clear_queue",
                summary=self.last_action_note,
            )
            self.last_activity_at = time.time()
            self._queue_version += 1
            self._save_state()
        await self.broadcast_state()
        return {"ok": True}

    async def set_playing(self, playing: bool, *, actor: str = "用户") -> dict[str, Any]:
        async with self._lock:
            if playing and not self.current_track:
                rec = await self._fetch_auto_recommend_batch(limit=8)
                if not rec:
                    return {"ok": False, "error": "播放列表为空，且暂时拉取不到推荐歌曲"}
                self.queue = [dict(x, platform=self.platform) for x in rec]
                self.current_index = 0
                self.position_sec = 0.0
                self.duration_sec = float(rec[0].get("duration_sec") or 0.0)
                self._record_history(self.queue[0])
                await self._prepare_current_track_assets()
            else:
                self.position_sec = self.estimated_position_sec()
            self.is_playing = bool(playing)
            self.position_updated_at = time.time()
            self.last_activity_at = time.time()
            self.last_action_by = actor
            cur_name = str((self.current_track or {}).get("name") or "")
            if playing:
                self.last_action_note = f"{actor}继续播放《{cur_name}》" if cur_name else f"{actor}继续播放"
            else:
                self.last_action_note = f"{actor}暂停了《{cur_name}》" if cur_name else f"{actor}暂停了播放"
            self._record_action_log(
                actor=actor,
                action="play" if playing else "pause",
                summary=self.last_action_note,
            )
            self._save_state()
        await self.broadcast_state(event_type="control", extra={"command": "play" if playing else "pause", "actor": actor})
        return {"ok": True, "is_playing": self.is_playing}

    async def seek(self, position_sec: float, *, actor: str = "用户") -> dict[str, Any]:
        async with self._lock:
            dur = self.effective_duration_sec()
            pos = max(0.0, float(position_sec))
            if dur > 0:
                pos = min(pos, dur)
            self.position_sec = round(pos, 2)
            self.position_updated_at = time.time()
            self.last_activity_at = time.time()
            self.last_action_by = actor
            self.last_action_note = f"{actor}把进度调到了 {format_mmss(pos)}"
            self._record_action_log(
                actor=actor,
                action="seek",
                summary=self.last_action_note,
            )
        await self.broadcast_state(event_type="seek", extra={"position_sec": self.position_sec, "actor": actor})
        return {"ok": True, "position_sec": self.position_sec}

    async def set_modes(
        self,
        *,
        play_mode: str | None = None,
        auto_recommend: bool | None = None,
        recommend_source: str | None = None,
        quality: str | None = None,
        actor: str = "用户",
    ) -> dict[str, Any]:
        quality_changed = False
        async with self._lock:
            changed_notes: list[str] = []
            mode_labels = {"sequence": "列表顺序", "repeat_one": "单曲循环", "shuffle": "随机播放"}
            if play_mode in ("sequence", "repeat_one", "shuffle") and play_mode != self.play_mode:
                self.play_mode = play_mode
                changed_notes.append(f"播放模式改为{mode_labels.get(play_mode, play_mode)}")
            if auto_recommend is not None and bool(auto_recommend) != self.auto_recommend:
                self.auto_recommend = bool(auto_recommend)
                changed_notes.append(f"{'开启' if self.auto_recommend else '关闭'}了自动推荐续播")
            if recommend_source in ("auto", "simi", "fm", "daily") and recommend_source != self.recommend_source:
                self.recommend_source = recommend_source
                if recommend_source != "simi":
                    self.simi_seed_track = None
                elif self.current_track:
                    self.simi_seed_track = {
                        "id": str(self.current_track.get("id") or ""),
                        "name": str(self.current_track.get("name") or ""),
                        "artist": str(self.current_track.get("artist") or ""),
                        "platform": self.platform,
                    }
                source_labels = {
                    "auto": "智能混合推荐",
                    "simi": "相似漫游",
                    "fm": "猜你喜欢电台" if self.platform == "qq" else "私人漫游",
                    "daily": "每日30首" if self.platform == "qq" else "每日推荐",
                }
                changed_notes.append(f"推荐模式切换为{source_labels.get(recommend_source, recommend_source)}")
            if quality is not None:
                norm_q = normalize_platform_quality(self.platform, quality, default="")
                if norm_q and norm_q != self.default_quality:
                    self.default_quality = norm_q
                    self.platform_qualities[self.platform] = norm_q
                    quality_changed = True
                    self.position_sec = self.estimated_position_sec()
                    self.position_updated_at = time.time()
                    if self.current_track:
                        await self._prepare_current_track_assets()
                    changed_notes.append(f"音质切到了{get_quality_label(self.platform, norm_q)}")
            if changed_notes:
                self.last_action_note = f"{actor}把" + "、".join(changed_notes)
                self._record_action_log(
                    actor=actor,
                    action="quality" if quality_changed else "mode",
                    summary=self.last_action_note,
                )
            self.last_activity_at = time.time()
            self.last_action_by = actor
            self._save_state()
        await self.broadcast_state(
            event_type="quality_change" if quality_changed else "state",
            extra={"quality": self.default_quality, "actor": actor} if quality_changed else None,
        )
        return {
            "ok": True,
            "play_mode": self.play_mode,
            "auto_recommend": self.auto_recommend,
            "recommend_source": self.recommend_source,
            "quality": self.default_quality,
            "quality_label": get_quality_label(self.platform, self.default_quality),
            "stream_meta": self.current_stream_meta,
        }

    async def sync_from_client(
        self,
        *,
        position_sec: float | None = None,
        duration_sec: float | None = None,
        is_playing: bool | None = None,
        song_id: str | None = None,
        platform: str | None = None,
    ) -> None:
        """接收前端网页定时上报的真实播放进度。"""
        async with self._lock:
            if platform and normalize_platform(platform, default=self.platform) != self.platform:
                return
            cur = self.current_track
            if song_id and cur and str(cur.get("id")) != str(song_id):
                return
            if position_sec is not None:
                self.position_sec = max(0.0, round(float(position_sec), 2))
                self.position_updated_at = time.time()
            if duration_sec is not None and float(duration_sec) > 0:
                self.duration_sec = round(float(duration_sec), 2)
                if cur and not cur.get("duration_sec"):
                    cur["duration_sec"] = self.duration_sec
            if is_playing is not None:
                self.is_playing = bool(is_playing)
            self.last_activity_at = time.time()

    # ================= 自动推荐续播 =================

    async def _fetch_auto_recommend_batch(self, *, seed_song_id: str = "", limit: int = 8) -> list[dict[str, Any]]:
        """按当前平台拉取相似推荐 + 私人漫游/猜你喜欢 + 每日推荐混合补入新歌。"""
        existing_ids = {str(t.get("id")) for t in self.queue}
        recent_ids = {str(h.get("id")) for h in self.history[:15]}
        candidates: list[dict[str, Any]] = []

        if self.recommend_source == "daily":
            candidates.extend(await self.client.get_daily_recommend())
        elif self.recommend_source == "fm":
            candidates.extend(await self.client.get_personal_fm())
            if len(candidates) < 4:
                candidates.extend(await self.client.get_personal_fm())
        elif self.recommend_source == "simi":
            # 相似漫游持续生效：优先按当前播放歌曲与种子曲目拉取相似歌曲，持续延续相近曲风
            simi_seeds: list[str] = []
            if seed_song_id:
                simi_seeds.append(str(seed_song_id))
            seed_meta = self.simi_seed_track if isinstance(self.simi_seed_track, dict) else None
            if (
                seed_meta
                and seed_meta.get("id")
                and str(seed_meta.get("platform") or self.platform) == self.platform
                and str(seed_meta["id"]) not in simi_seeds
            ):
                simi_seeds.append(str(seed_meta["id"]))
            for sid in simi_seeds:
                try:
                    candidates.extend(await self.client.get_similar_songs(sid))
                except Exception:
                    pass
                if len(candidates) >= limit + 4:
                    break
            if len(candidates) < 3:
                try:
                    candidates.extend(await self.client.get_personal_fm())
                except Exception:
                    pass
        else:
            if seed_song_id:
                try:
                    candidates.extend(await self.client.get_similar_songs(seed_song_id))
                except Exception:
                    pass
            try:
                candidates.extend(await self.client.get_personal_fm())
            except Exception:
                pass
            if len(candidates) < 4:
                try:
                    candidates.extend(await self.client.get_daily_recommend())
                except Exception:
                    pass

        if not candidates:
            try:
                candidates.extend(await self.client.get_personalized_new_songs(limit=15))
            except Exception:
                pass

        fresh: list[dict[str, Any]] = []
        fallback: list[dict[str, Any]] = []
        seen_local: set[str] = set()
        for item in candidates:
            tid = str(item.get("id") or "")
            if not tid or tid in seen_local:
                continue
            seen_local.add(tid)
            copy_item = dict(item)
            copy_item["platform"] = self.platform
            if tid not in existing_ids and tid not in recent_ids:
                fresh.append(copy_item)
            elif tid not in existing_ids:
                fallback.append(copy_item)

        picked = fresh[:limit]
        if len(picked) < limit:
            picked.extend(fallback[: limit - len(picked)])
        return picked

    async def start_recommend_radio(
        self,
        mode: str = "fm",
        *,
        actor: str = "用户",
        replace_queue: bool = True,
    ) -> dict[str, Any]:
        """一键开启每日推荐 / 私人漫游(猜你喜欢) / 相似电台播放。"""
        tracks: list[dict[str, Any]] = []
        fm_label = "猜你喜欢电台" if self.platform == "qq" else "私人漫游"
        daily_label = "每日30首" if self.platform == "qq" else "每日推荐"
        label = fm_label
        simi_seed_info: dict[str, str] | None = None
        if mode == "daily":
            label = daily_label
            tracks = await self.client.get_daily_recommend()
        elif mode == "simi" and self.current_track:
            cur_t = self.current_track
            simi_seed_info = {
                "id": str(cur_t.get("id") or ""),
                "name": str(cur_t.get("name") or ""),
                "artist": str(cur_t.get("artist") or ""),
                "platform": self.platform,
            }
            label = f"《{cur_t.get('name')}》相似漫游"
            tracks = await self.client.get_similar_songs(str(cur_t.get("id")))
            if not tracks:
                tracks = await self.client.get_personal_fm()
        else:
            label = fm_label
            batch1 = await self.client.get_personal_fm()
            batch2 = await self.client.get_personal_fm() if len(batch1) < 10 else []
            seen = set()
            for t in batch1 + batch2:
                tid = str(t.get("id") or "")
                if tid and tid not in seen:
                    seen.add(tid)
                    tracks.append(t)

        if not tracks:
            tracks = await self.client.get_personalized_new_songs(limit=15)
        if not tracks:
            return {"ok": False, "error": "暂时没有拉取到推荐歌曲，请稍后重试"}

        async with self._lock:
            self.auto_recommend = True
            if mode == "simi":
                self.recommend_source = "simi"
                self.simi_seed_track = simi_seed_info or {
                    "id": str(tracks[0].get("id") or ""),
                    "name": str(tracks[0].get("name") or ""),
                    "artist": str(tracks[0].get("artist") or ""),
                    "platform": self.platform,
                }
            elif mode in ("fm", "daily"):
                self.recommend_source = mode
                self.simi_seed_track = None
            else:
                self.recommend_source = "auto"
                self.simi_seed_track = None

        return await self.play_track(
            tracks[0],
            actor=actor,
            note=f"{actor}开启了{self.platform_label}{label}",
            replace_queue=replace_queue,
            extra_tracks=tracks[1:],
        )

    async def next_track(
        self,
        *,
        actor: str = "用户",
        ended_naturally: bool = False,
        expected_song_id: str = "",
    ) -> dict[str, Any]:
        appended_rec = 0
        replayed_same = False
        async with self._lock:
            cur_before = self.current_track
            cur_before_id = str((cur_before or {}).get("id") or "")
            exp_id = str(expected_song_id or "").strip()
            now = time.time()
            if ended_naturally:
                # 多端同时播完同一首歌时防重入：若已切到别的歌，或在 2.5 秒内刚处理过同一首歌的自然结束，直接返回当前状态
                if exp_id and cur_before_id and exp_id != cur_before_id:
                    return {
                        "ok": True,
                        "deduped": True,
                        "appended_recommend": 0,
                        "state": self.build_snapshot(include_lyrics=False),
                    }
                end_key = f"{self.platform}:{cur_before_id}:{self.current_index}"
                if end_key and end_key == self._last_natural_end_key and (now - self._last_natural_end_at) < 2.5:
                    return {
                        "ok": True,
                        "deduped": True,
                        "appended_recommend": 0,
                        "state": self.build_snapshot(include_lyrics=False),
                    }
                self._last_natural_end_key = end_key
                self._last_natural_end_at = now

            if not self.queue:
                if self.auto_recommend:
                    rec = await self._fetch_auto_recommend_batch(limit=8)
                    if rec:
                        self.queue = rec
                        self.current_index = 0
                        self._queue_version += 1
                        appended_rec = len(rec)
                if not self.queue:
                    return {"ok": False, "error": "播放列表为空"}
            elif ended_naturally and self.play_mode == "repeat_one":
                replayed_same = True
            elif self.play_mode == "shuffle" and len(self.queue) > 1:
                # 相似漫游 / 自动续播下随机切歌：优先抽本队列里还没听过的歌，全部听过一轮后自动补入新一轮相似/推荐曲
                recent_set = {str(h.get("id") or "") for h in self.history[: max(len(self.queue), 12)]}
                unheard = [
                    i
                    for i in range(len(self.queue))
                    if i != self.current_index and str(self.queue[i].get("id") or "") not in recent_set
                ]
                if unheard:
                    self.current_index = random.choice(unheard)
                elif self.auto_recommend and self.recommend_source in ("simi", "fm"):
                    seed_id = str((self.current_track or {}).get("id") or "")
                    rec = await self._fetch_auto_recommend_batch(seed_song_id=seed_id, limit=6)
                    if rec:
                        self.queue.extend(rec)
                        self.queue = self.queue[-self.MAX_QUEUE_SIZE :]
                        self._queue_version += 1
                        appended_rec = len(rec)
                        self.current_index = len(self.queue) - len(rec)
                    else:
                        choices = [i for i in range(len(self.queue)) if i != self.current_index]
                        self.current_index = random.choice(choices)
                else:
                    choices = [i for i in range(len(self.queue)) if i != self.current_index]
                    self.current_index = random.choice(choices)
            elif len(self.queue) == 1 and self.auto_recommend:
                seed_id = str((self.current_track or {}).get("id") or "")
                rec = await self._fetch_auto_recommend_batch(seed_song_id=seed_id, limit=6)
                if rec:
                    self.queue.extend(rec)
                    self.queue = self.queue[-self.MAX_QUEUE_SIZE :]
                    self._queue_version += 1
                    appended_rec = len(rec)
                    self.current_index = len(self.queue) - len(rec)
                else:
                    self.current_index = 0
                    replayed_same = True
            else:
                next_idx = self.current_index + 1
                if next_idx >= len(self.queue):
                    if self.auto_recommend:
                        seed_id = str((self.current_track or {}).get("id") or "")
                        rec = await self._fetch_auto_recommend_batch(seed_song_id=seed_id, limit=6)
                        if rec:
                            self.queue.extend(rec)
                            self.queue = self.queue[-self.MAX_QUEUE_SIZE :]
                            self._queue_version += 1
                            appended_rec = len(rec)
                            self.current_index = len(self.queue) - len(rec)
                        else:
                            self.current_index = 0
                    else:
                        self.current_index = 0
                else:
                    self.current_index = next_idx

            if self._is_stub_track(self.queue[self.current_index]):
                await self._hydrate_queue_indices([self.current_index])
            track = self.queue[self.current_index]
            if str(track.get("id") or "") == cur_before_id:
                replayed_same = True
            self.is_playing = True
            self.position_sec = 0.0
            self.duration_sec = float(track.get("duration_sec") or 0.0)
            self.position_updated_at = time.time()
            self.last_activity_at = time.time()
            effective_actor = "自动连播" if ended_naturally else actor
            self.last_action_by = effective_actor
            if ended_naturally and replayed_same and self.play_mode == "repeat_one":
                self.last_action_note = f"单曲循环重播《{track.get('name')}》"
            elif appended_rec > 0:
                self.last_action_note = f"已自动续播推荐歌曲《{track.get('name')}》"
            elif ended_naturally:
                self.last_action_note = f"播完自动切到下一首《{track.get('name')}》"
            else:
                self.last_action_note = f"{actor}切到了下一首《{track.get('name')}》"
            self._record_action_log(
                actor=effective_actor,
                action="auto_next" if ended_naturally else "next",
                summary=self.last_action_note,
                track=track,
            )
            self._record_history(track)
            await self._prepare_current_track_assets()
            self._save_state()

        await self.broadcast_state(
            event_type="track_change",
            extra={
                "command": "next",
                "actor": effective_actor,
                "ended_naturally": ended_naturally,
                "replay": replayed_same,
                "appended_recommend": appended_rec,
            },
        )
        return {
            "ok": True,
            "appended_recommend": appended_rec,
            "replay": replayed_same,
            "state": self.build_snapshot(include_lyrics=False),
        }

    async def prev_track(self, *, actor: str = "用户") -> dict[str, Any]:
        async with self._lock:
            if not self.queue:
                return {"ok": False, "error": "播放列表为空"}
            if self.current_index > 0:
                self.current_index -= 1
            else:
                self.current_index = len(self.queue) - 1
            if self._is_stub_track(self.queue[self.current_index]):
                await self._hydrate_queue_indices([self.current_index])
            track = self.queue[self.current_index]
            self.is_playing = True
            self.position_sec = 0.0
            self.duration_sec = float(track.get("duration_sec") or 0.0)
            self.position_updated_at = time.time()
            self.last_activity_at = time.time()
            self.last_action_by = actor
            self.last_action_note = f"{actor}切回了上一首《{track.get('name')}》"
            self._record_action_log(
                actor=actor,
                action="prev",
                summary=self.last_action_note,
                track=track,
            )
            self._record_history(track)
            await self._prepare_current_track_assets()
            self._save_state()

        await self.broadcast_state(event_type="track_change", extra={"command": "prev", "actor": actor})
        return {"ok": True, "state": self.build_snapshot(include_lyrics=False)}

    # ================= 生成注入到 LLM 的实时上下文 =================

    def build_llm_context_block(self, *, inject_when_paused: bool = True) -> str:
        track = self.current_track
        if not track:
            return ""
        now = time.time()
        if not self.is_playing:
            if not inject_when_paused:
                return ""
            if self.last_activity_at and (now - self.last_activity_at) > 2700:
                return ""

        pos = self.estimated_position_sec()
        dur = self.effective_duration_sec()
        status_label = "正在播放" if self.is_playing else "已暂停"
        lyric_win = self.get_lyric_window(
            pos,
            before=self.lyric_context_before,
            after=self.lyric_context_after,
        )

        # 近期操作记录（按 bot_visible_log_minutes 与 bot_visible_log_max_items 过滤）
        recent_logs = self.get_action_logs(
            within_minutes=self.bot_visible_log_minutes,
            limit=self.bot_visible_log_max_items,
        )
        recent_actions_lines: list[str] = []
        for row in recent_logs:
            t_str = row.get("time_text") or format_log_time(row.get("ts", now))
            plat_str = row.get("platform_label") or ""
            plat_prefix = f"[{plat_str}] " if plat_str else ""
            summary = row.get("summary") or f"{row.get('actor')}执行了{row.get('action')}"
            recent_actions_lines.append(f"- [{t_str}] {plat_prefix}{summary}")
        recent_actions_text = "\n".join(recent_actions_lines)
        recent_actions_block = (
            f"近期操作记录（最近 {self.bot_visible_log_minutes} 分钟）：\n{recent_actions_text}\n"
            if recent_actions_lines
            else ""
        )

        next_tracks = [
            t
            for t in self.queue[self.current_index + 1 : self.current_index + 4]
            if not self._is_stub_track(t)
        ]
        upcoming_text = "、".join(f"《{t.get('name')}》({t.get('artist')})" for t in next_tracks)
        upcoming_block = f"接下来待播：{upcoming_text}\n" if upcoming_text else ""

        lyrics_text = ""
        lyrics_block = ""
        if lyric_win.get("instrumental"):
            lyrics_text = "纯音乐 / 暂无时间轴歌词"
            lyrics_block = "当前歌词：纯音乐 / 暂无时间轴歌词\n"
        elif lyric_win.get("nearby"):
            l_rows: list[str] = []
            for row in lyric_win["nearby"]:
                marker = "▶ " if row["is_current"] else "  "
                text = row["text"]
                if row.get("ttext"):
                    text += f" / {row['ttext']}"
                l_rows.append(f"{marker}[{row['time']}] {text}")
            lyrics_text = "\n".join(l_rows)
            lyrics_block = (
                f"当前附近实时歌词（前 {self.lyric_context_before} 句 / 后 {self.lyric_context_after} 句）：\n"
                f"{lyrics_text}\n"
            )

        album = str(track.get("album") or "")
        vars_map = _SafeFormatDict(
            status_label=status_label,
            platform=self.platform,
            platform_label=self.platform_label,
            online_clients=len(self._ws_clients),
            track_name=str(track.get("name") or ""),
            track_artist=str(track.get("artist") or ""),
            track_album=album,
            track_album_part=f"（专辑：{album}）" if album else "",
            track_id=str(track.get("id") or ""),
            position=format_mmss(pos),
            duration=format_mmss(dur),
            auto_recommend_text="已开启" if self.auto_recommend else "已关闭",
            play_mode=self.play_mode,
            queue_total=len(self.queue),
            last_action=self.last_action_note or "暂无",
            recent_actions=recent_actions_text or "暂无近期操作记录",
            recent_actions_block=recent_actions_block,
            upcoming=upcoming_text or "暂无待播曲目",
            upcoming_block=upcoming_block,
            lyrics=lyrics_text or "暂无歌词",
            lyrics_block=lyrics_block,
            lyric_before=self.lyric_context_before,
            lyric_after=self.lyric_context_after,
            bot_log_minutes=self.bot_visible_log_minutes,
        )

        custom_tpl = str(self.custom_context_prompt or "").strip()
        if custom_tpl:
            try:
                rendered = custom_tpl.format_map(vars_map).strip()
            except Exception as exc:
                logger.warning(f"[MusicTogether] 自定义听歌视角模板渲染失败，回退默认模板: {exc}")
                rendered = DEFAULT_CONTEXT_PROMPT_TEMPLATE.format_map(vars_map).strip()
            if "<music_together_live_status>" not in rendered:
                rendered = f"<music_together_live_status>\n{rendered}\n</music_together_live_status>"
            return rendered

        return DEFAULT_CONTEXT_PROMPT_TEMPLATE.format_map(vars_map).strip()
