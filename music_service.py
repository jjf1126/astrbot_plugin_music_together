"""一起听歌实时状态机与多平台（网易云音乐 / QQ音乐）推荐续播服务。"""
from __future__ import annotations

import asyncio
import json
import random
import re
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


def format_paused_time(ts: float, *, now: float | None = None) -> str:
    """将暂停时间戳格式化为清晰易读的本地时间（当天显示 HH:MM:SS，跨天附带日期）。"""
    try:
        val = float(ts or 0.0)
        if val <= 0:
            return ""
        dt = datetime.fromtimestamp(val)
        cur_dt = datetime.fromtimestamp(float(now if now is not None else time.time()))
        if dt.date() == cur_dt.date():
            return dt.strftime("%H:%M:%S")
        if dt.year == cur_dt.year:
            return dt.strftime("%m-%d %H:%M:%S")
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def format_duration_ago(seconds: float) -> str:
    """将持续秒数格式化为简明中文时长（如 3 分钟、2 小时 15 分钟、1 天 3 小时）。"""
    sec = max(0, int(seconds or 0))
    if sec < 60:
        return f"{sec} 秒"
    mins, _ = divmod(sec, 60)
    if mins < 60:
        return f"{mins} 分钟"
    hours, rem_mins = divmod(mins, 60)
    if hours < 24:
        return f"{hours} 小时 {rem_mins} 分钟" if rem_mins else f"{hours} 小时"
    days, rem_hours = divmod(hours, 24)
    return f"{days} 天 {rem_hours} 小时" if rem_hours else f"{days} 天"


class _SafeFormatDict(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


DEFAULT_CONTEXT_PROMPT_TEMPLATE = """<music_together_live_status>
当前一起听歌状态：{status_label}（平台：{platform_label} ｜ 网页在线端：{online_clients}）
当前曲目：《{track_name}》 - {track_artist}{track_album_part}
当前播放进度：{position} / {duration}（曲目ID：{track_id}）
播放设置：自动推荐续播{auto_recommend_text} ｜ 模式：{play_mode} ｜ 队列共 {queue_total} 首
最近操作：{last_action}
{recent_actions_block}{upcoming_block}{lyrics_block}提示：若状态为「已暂停」，请结合暂停具体时间判断对方是刚刚暂停还是早已结束听歌，不要把很久前暂停的歌误当成正在听或刚中途停下；正在播放时可以自然聊聊歌曲与当前唱到的歌词；如需切换平台(网易云/QQ音乐/Apple Music)、查完整歌词/歌单/搜歌/点歌/切歌/暂停或开启推荐漫游，请直接调用 music_together_* 工具。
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
        audio_cache_ttl_hours: int = 24,
        audio_cache_max_files: int = 24,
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
        self.audio_cache_ttl_hours: int = max(0, min(8760, int(audio_cache_ttl_hours if audio_cache_ttl_hours is not None else 24)))
        self.audio_cache_max_files: int = max(0, min(500, int(audio_cache_max_files if audio_cache_max_files is not None else 24)))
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
            "apple": AppleMusicClient(
                cache_dir=self.data_dir / "apple_audio_cache",
                audio_cache_ttl_hours=self.audio_cache_ttl_hours,
                audio_cache_max_files=self.audio_cache_max_files,
            ),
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
        self.paused_at: float = 0.0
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
        self._cross_lyric_cache: dict[str, dict[str, Any]] = {}
        self.current_stream_meta: dict[str, Any] = {}
        self._queue_version: int = 0

        self._lock = asyncio.Lock()
        self._ws_clients: set[Any] = set()
        self._state_version: int = 0
        self._next_track_plan: dict[str, Any] | None = None
        self._preloaded_key: str = ""
        self._preload_inflight_key: str = ""
        self._preload_task: asyncio.Task | None = None
        self._last_ws_disconnect_at: float = 0.0
        self._ever_had_ws_client: bool = False
        self._last_client_progress_at: float = 0.0
        self._client_buffering: bool = False
        self._client_buffering_since: float = 0.0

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
        audio_cache_ttl_hours: int | None = None,
        audio_cache_max_files: int | None = None,
    ) -> dict[str, Any]:
        pruned = False
        cache_changed = False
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
        if audio_cache_ttl_hours is not None:
            self.audio_cache_ttl_hours = max(0, min(8760, int(audio_cache_ttl_hours)))
            cache_changed = True
        if audio_cache_max_files is not None:
            self.audio_cache_max_files = max(0, min(500, int(audio_cache_max_files)))
            cache_changed = True
        if cache_changed:
            apple_client = self.clients.get("apple")
            if apple_client is not None and hasattr(apple_client, "configure_audio_cache"):
                apple_client.configure_audio_cache(
                    ttl_hours=self.audio_cache_ttl_hours,
                    max_files=self.audio_cache_max_files,
                )
            self.cleanup_audio_cache(clear_all=False)
        if pruned:
            self._prune_action_logs()
            self._save_action_logs()
        return self.get_runtime_preferences()

    def get_audio_cache_stats(self) -> dict[str, Any]:
        apple_client = self.clients.get("apple")
        if apple_client is not None and hasattr(apple_client, "get_audio_cache_stats"):
            return apple_client.get_audio_cache_stats()
        return {
            "audio_files": 0,
            "meta_files": 0,
            "total_bytes": 0,
            "ttl_hours": self.audio_cache_ttl_hours,
            "max_files": self.audio_cache_max_files,
        }

    def cleanup_audio_cache(self, *, clear_all: bool = False, now: float | None = None) -> dict[str, Any]:
        apple_client = self.clients.get("apple")
        if apple_client is None or not hasattr(apple_client, "prune_audio_cache"):
            return {"removed_audio": 0, "removed_meta": 0, "freed_bytes": 0, "stats": self.get_audio_cache_stats()}
        protect: set[str] = set()
        # 无论自动清理还是手动清理，都默认保护正在播放与已预加载的下一首音频，避免把当前播放中的文件删掉导致播到一半卡顿/重解密
        if self.platform == "apple":
            if self.current_track:
                sid = str(self.current_track.get("id") or "").strip()
                if sid:
                    protect.add(sid)
            up = self.get_upcoming_preload_info()
            if up and up.get("id"):
                protect.add(str(up["id"]).strip())
        res = apple_client.prune_audio_cache(
            clear_all=clear_all,
            protect_song_ids=protect,
            now=now,
        )
        return {**res, "stats": apple_client.get_audio_cache_stats()}

    def get_runtime_preferences(self) -> dict[str, Any]:
        return {
            "action_log_retention_minutes": self.action_log_retention_minutes,
            "bot_visible_log_minutes": self.bot_visible_log_minutes,
            "bot_visible_log_max_items": self.bot_visible_log_max_items,
            "lyric_context_before": self.lyric_context_before,
            "lyric_context_after": self.lyric_context_after,
            "custom_context_prompt": self.custom_context_prompt,
            "default_context_prompt": DEFAULT_CONTEXT_PROMPT_TEMPLATE,
            "audio_cache_ttl_hours": self.audio_cache_ttl_hours,
            "audio_cache_max_files": self.audio_cache_max_files,
            "audio_cache_stats": self.get_audio_cache_stats(),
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
            saved_paused_at = float(data.get("paused_at") or 0.0)
            saved_last_activity_at = float(data.get("last_activity_at") or 0.0)
            saved_updated_at = float(data.get("updated_at") or 0.0)
            if saved_paused_at > 0:
                self.paused_at = saved_paused_at
            elif saved_last_activity_at > 0:
                self.paused_at = saved_last_activity_at
            elif saved_updated_at > 0 and self.current_track:
                self.paused_at = saved_updated_at
            if saved_last_activity_at > 0:
                self.last_activity_at = saved_last_activity_at
            elif self.paused_at > 0:
                self.last_activity_at = self.paused_at
            saved_last_action_by = str(data.get("last_action_by") or "").strip()
            saved_last_action_note = str(data.get("last_action_note") or "").strip()
            if saved_last_action_by:
                self.last_action_by = saved_last_action_by
            if saved_last_action_note:
                self.last_action_note = saved_last_action_note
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
                "paused_at": self.paused_at,
                "last_activity_at": self.last_activity_at,
                "last_action_by": self.last_action_by,
                "last_action_note": self.last_action_note,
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
            now_ts = time.time()
            self.is_playing = False
            self.paused_at = now_ts
            self.platform = target
            self.default_quality = self.platform_qualities.get(
                target, normalize_platform_quality(target, self.default_quality, default="lossless")
            )
            self.sync_cookies_from_link_parser(platform=target)
            self._restore_platform_bucket(target)
            self.current_lyrics = {"song_id": "", "lines": [], "instrumental": False}
            self.current_stream_meta = {}
            self.last_activity_at = now_ts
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

    def has_active_client(self) -> bool:
        return bool(self._ws_clients)

    def should_freeze_progress(self, now: float | None = None) -> bool:
        """若曾有在线客户端连接过但当前已全部断线，或在线客户端正在缓冲/弱网停滞，则冻结服务端估算进度与自动推进，避免房间空跑或中途误切歌。"""
        if not self.is_playing:
            return True
        if self._ws_clients:
            if self._client_buffering:
                return True
            ts = time.time() if now is None else float(now)
            # 若在线客户端已超过 8 秒未上报播放进度（例如音频卡在缓冲或后台网络抖动），暂停自由估算，避免进度跑飞并误切歌
            if self._last_client_progress_at > 0 and (ts - self._last_client_progress_at) > 8.0:
                return True
            return False
        if not self._ever_had_ws_client:
            return False
        ts = time.time() if now is None else float(now)
        # 断线后立刻不再推进
        if self._last_ws_disconnect_at > 0 and (ts - self._last_ws_disconnect_at) >= 0.0:
            return True
        return True

    def can_server_auto_advance(self, now: float | None = None) -> bool:
        """判断当前是否允许服务端兜底自动切歌：必须有活跃客户端、客户端未在缓冲、且距最后一次有效进度上报未超时。"""
        if not self.is_playing or not self.has_active_client():
            return False
        if self._client_buffering:
            return False
        dur = self.effective_duration_sec()
        if dur <= 2.0:
            return False
        ts = time.time() if now is None else float(now)
        # 如果客户端最近上报的真实播放位置离结尾还差超过 12 秒，说明客户端并未播到歌尾（大概率卡在缓冲或网络停滞），绝不能由服务端越权切歌
        if self._last_client_progress_at > 0:
            since_report = ts - self._last_client_progress_at
            if since_report > 10.0 and float(self.position_sec or 0.0) < max(0.0, dur - 12.0):
                return False
        elif float(self.position_sec or 0.0) <= 0.1 and (ts - float(self.position_updated_at or ts)) >= dur:
            # 切歌后客户端一直没回报过任何真实播放进度（一直加载失败或缓冲中），不要空跑整首歌后误切
            return False
        raw_elapsed = float(self.position_sec or 0.0) + max(
            0.0, ts - float(self.position_updated_at or ts)
        )
        return raw_elapsed >= dur + 3.0

    def estimated_position_sec(self) -> float:
        pos = float(self.position_sec or 0.0)
        if self.is_playing and not self.should_freeze_progress():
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
            "paused_at": 0.0 if self.is_playing else self.paused_at,
            "paused_at_text": "" if self.is_playing else format_paused_time(self.paused_at),
            "paused_at_datetime": "" if self.is_playing else format_log_datetime(self.paused_at),
            "paused_duration_text": (
                ""
                if self.is_playing or not self.paused_at
                else format_duration_ago(max(0.0, time.time() - self.paused_at))
            ),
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
            "upcoming_preload": self.get_upcoming_preload_info(),
            "queue": queue_payload,
            "queue_total": total_q,
            "queue_window_offset": queue_window_offset,
            "history": self.history[:20],
        }
        if include_lyrics:
            snap["lyrics"] = self.current_lyrics
        return snap

    def register_ws(self, ws: Any) -> None:
        was_empty = not self._ws_clients
        self._ws_clients.add(ws)
        self._ever_had_ws_client = True
        self._last_ws_disconnect_at = 0.0
        # 断线冻结期间重新连上时，刷新位置基准时间戳，避免把断线空窗期一次性累加进当前进度
        if was_empty and self.is_playing:
            self.position_updated_at = time.time()
            self._client_buffering = False
            self._client_buffering_since = 0.0

    def unregister_ws(self, ws: Any) -> None:
        self._ws_clients.discard(ws)
        if not self._ws_clients and self._ever_had_ws_client:
            now_ts = time.time()
            # 在最后一个客户端断线的瞬间定格当前进度，防止断网期间服务端空跑进度或自动切歌
            if self.is_playing:
                if not self._client_buffering and not (
                    self._last_client_progress_at > 0 and (now_ts - self._last_client_progress_at) > 8.0
                ):
                    pos = float(self.position_sec or 0.0) + max(0.0, now_ts - float(self.position_updated_at or now_ts))
                    dur = self.effective_duration_sec()
                    if dur > 0:
                        pos = min(pos, dur)
                    self.position_sec = round(max(0.0, pos), 2)
                self.position_updated_at = now_ts
            self._last_ws_disconnect_at = now_ts
            self._client_buffering = False
            self._client_buffering_since = 0.0

    def _reset_client_progress_tracking(self) -> None:
        self._last_client_progress_at = 0.0
        self._client_buffering = False
        self._client_buffering_since = 0.0

    def _invalidate_next_preload_plan(self) -> None:
        self._next_track_plan = None
        self._preloaded_key = ""

    def _plan_next_track_locked(self, *, ended_naturally: bool = True) -> dict[str, Any] | None:
        """在不改变当前播放的前提下，确定接下来要播的下一首计划（供提前预加载与正式切歌复用）。"""
        if not self.queue:
            return None
        cur = self.current_track
        cur_id = str((cur or {}).get("id") or "")
        if ended_naturally and self.play_mode == "repeat_one":
            if 0 <= self.current_index < len(self.queue):
                return {
                    "platform": self.platform,
                    "from_index": self.current_index,
                    "from_song_id": cur_id,
                    "play_mode": self.play_mode,
                    "queue_version": self._queue_version,
                    "target_index": self.current_index,
                    "target_id": cur_id,
                    "replay": True,
                }
            return None

        # 如果已有针对当前曲目且队列版本/播放模式未变的预选计划，直接复用，保证预加载的那首就是马上要切的那首
        plan = self._next_track_plan
        if (
            isinstance(plan, dict)
            and plan.get("platform") == self.platform
            and plan.get("from_index") == self.current_index
            and plan.get("from_song_id") == cur_id
            and plan.get("play_mode") == self.play_mode
            and plan.get("queue_version") == self._queue_version
        ):
            t_idx = int(plan.get("target_index", -1))
            if 0 <= t_idx < len(self.queue) and str(self.queue[t_idx].get("id") or "") == str(plan.get("target_id") or ""):
                return plan

        target_idx = -1
        if self.play_mode == "shuffle" and len(self.queue) > 1:
            recent_set = {str(h.get("id") or "") for h in self.history[: max(len(self.queue), 12)]}
            unheard = [
                i
                for i in range(len(self.queue))
                if i != self.current_index and str(self.queue[i].get("id") or "") not in recent_set
            ]
            if unheard:
                target_idx = random.choice(unheard)
            elif not self.auto_recommend:
                choices = [i for i in range(len(self.queue)) if i != self.current_index]
                if choices:
                    target_idx = random.choice(choices)
            else:
                return None  # 需要拉取新一轮自动推荐，交由 preload_upcoming_track 异步补队列后再锁定
        elif len(self.queue) == 1:
            if self.auto_recommend:
                return None
            target_idx = 0
        else:
            nxt = self.current_index + 1
            if nxt >= len(self.queue):
                if self.auto_recommend:
                    return None
                target_idx = 0
            else:
                target_idx = nxt

        if target_idx < 0 or target_idx >= len(self.queue):
            return None
        target_track = self.queue[target_idx]
        new_plan = {
            "platform": self.platform,
            "from_index": self.current_index,
            "from_song_id": cur_id,
            "play_mode": self.play_mode,
            "queue_version": self._queue_version,
            "target_index": target_idx,
            "target_id": str(target_track.get("id") or ""),
            "replay": (str(target_track.get("id") or "") == cur_id),
        }
        self._next_track_plan = new_plan
        return new_plan

    def get_upcoming_preload_info(self) -> dict[str, Any] | None:
        """返回已锁定且可供前端提前缓冲的下一首摘要。"""
        plan = self._next_track_plan
        if not isinstance(plan, dict):
            return None
        cur = self.current_track
        cur_id = str((cur or {}).get("id") or "")
        if (
            plan.get("platform") != self.platform
            or plan.get("from_index") != self.current_index
            or plan.get("from_song_id") != cur_id
            or plan.get("play_mode") != self.play_mode
            or plan.get("queue_version") != self._queue_version
        ):
            return None
        t_idx = int(plan.get("target_index", -1))
        if not (0 <= t_idx < len(self.queue)):
            return None
        t = self.queue[t_idx]
        tid = str(t.get("id") or "")
        if not tid or tid != str(plan.get("target_id") or ""):
            return None
        t_plat = normalize_platform(t.get("platform"), default=self.platform)
        req_q = self.platform_qualities.get(t_plat, self.default_quality)
        key = f"{t_plat}:{tid}:{req_q}"
        return {
            "id": tid,
            "platform": t_plat,
            "name": str(t.get("name") or ""),
            "artist": str(t.get("artist") or ""),
            "quality": req_q,
            "index": t_idx,
            "ready": (self._preloaded_key == key),
            "replay": bool(plan.get("replay")),
            "local_only": bool(t.get("local_only")),
        }

    async def preload_upcoming_track(self) -> dict[str, Any]:
        """当当前歌曲快播完时，提前确定下一首并预热音源、Apple无损解密缓存与逐字歌词，再通知前端预缓冲。"""
        target_track: dict[str, Any] | None = None
        target_plat = self.platform
        target_quality = self.default_quality
        preload_key = ""
        queue_appended = False

        async with self._lock:
            cur = self.current_track
            if not cur or not self.is_playing:
                return {"ok": False, "skipped": "not_playing"}
            plan = self._plan_next_track_locked(ended_naturally=True)
            if plan is None and self.auto_recommend:
                seed_id = str(cur.get("id") or "")
                rec = await self._fetch_auto_recommend_batch(seed_song_id=seed_id, limit=6)
                if rec:
                    self.queue.extend(rec)
                    self.queue = self.queue[-self.MAX_QUEUE_SIZE :]
                    self._queue_version += 1
                    queue_appended = True
                    plan = self._plan_next_track_locked(ended_naturally=True)
            if not plan:
                return {"ok": False, "skipped": "no_plan"}
            if plan.get("replay"):
                return {"ok": True, "skipped": "replay_same"}
            t_idx = int(plan.get("target_index", -1))
            if not (0 <= t_idx < len(self.queue)):
                return {"ok": False, "skipped": "invalid_index"}
            if self._is_stub_track(self.queue[t_idx]):
                await self._hydrate_queue_indices([t_idx])
            target_track = dict(self.queue[t_idx])
            tid = str(target_track.get("id") or "")
            if not tid:
                return {"ok": False, "skipped": "empty_id"}
            target_plat = normalize_platform(target_track.get("platform"), default=self.platform)
            target_quality = self.platform_qualities.get(target_plat, self.default_quality)
            preload_key = f"{target_plat}:{tid}:{target_quality}"
            if self._preloaded_key == preload_key or self._preload_inflight_key == preload_key:
                return {"ok": True, "already_ready": self._preloaded_key == preload_key, "upcoming": self.get_upcoming_preload_info()}
            self._preload_inflight_key = preload_key

        try:
            client = self.get_client(target_plat)
            tid = str(target_track.get("id") or "")
            if target_plat == "qq" and isinstance(client, QQMusicClient) and tid not in client._track_detail_cache:
                client._track_detail_cache[tid] = dict(target_track)
            if not target_track.get("local_only"):
                await asyncio.gather(
                    self.get_enhanced_lyrics(target_plat, tid, track=target_track),
                    client.get_song_url(tid, level=target_quality),
                    return_exceptions=True,
                )
            async with self._lock:
                self._preloaded_key = preload_key
                info = self.get_upcoming_preload_info()
            if queue_appended:
                await self.broadcast_state(event_type="state", extra={"preloaded": info})
            elif info:
                await self.broadcast_state(event_type="preload_ready", extra={"upcoming": info})
            return {"ok": True, "upcoming": info}
        finally:
            if self._preload_inflight_key == preload_key:
                self._preload_inflight_key = ""

    def schedule_upcoming_preload_if_needed(self, *, lead_sec: float = 35.0) -> bool:
        """在歌曲临近结束时（默认剩余 <= 35 秒，Apple Music 等需解密平台提前 45 秒）触发后台预热下一首。"""
        if not self.is_playing or self.should_freeze_progress():
            return False
        cur = self.current_track
        if not cur:
            return False
        dur = self.effective_duration_sec()
        if dur <= 12.0:
            return False
        pos = self.estimated_position_sec()
        remaining = dur - pos
        effective_lead = max(lead_sec, 45.0) if self.platform == "apple" else lead_sec
        if remaining > effective_lead or remaining < 0.8:
            return False
        if self._preload_task and not self._preload_task.done():
            return False
        up = self.get_upcoming_preload_info()
        if up and up.get("ready"):
            return False
        try:
            loop = asyncio.get_running_loop()
            self._preload_task = loop.create_task(self.preload_upcoming_track())
            return True
        except RuntimeError:
            return False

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

    @staticmethod
    def _lyrics_has_word_timing(lyrics: dict[str, Any] | None) -> bool:
        if not isinstance(lyrics, dict):
            return False
        lines = lyrics.get("lines")
        if not isinstance(lines, list) or not lines:
            return False
        return any(isinstance(line, dict) and isinstance(line.get("words"), list) and len(line["words"]) >= 2 for line in lines)

    @staticmethod
    def _clean_match_title(raw: str) -> str:
        s = str(raw or "").strip().lower()
        # 去掉常见括号附注（如 (《沧元图3》动画...) / （Live）/ [伴奏]）
        s = re.sub(r"[\(（\[【][^\)）\]】]{1,80}[\)）\]】]", " ", s)
        # 去掉中文书名号及常见标点空白
        s = re.sub(r"[《》<>\"'‘’“”·•・,，。!！?？:：;；/\\\-_|~～\s]+", "", s)
        return s

    @staticmethod
    def _clean_match_artist(raw: str) -> set[str]:
        s = str(raw or "").strip().lower()
        if not s:
            return set()
        parts = re.split(r"[/、,&，;；]+|\b(?:feat\.?|ft\.?|x)\b", s)
        out: set[str] = set()
        for p in parts:
            cleaned = re.sub(r"[\(（\[【][^\)）\]】]{1,40}[\)）\]】]", "", p)
            cleaned = re.sub(r"[\s·•・\-_'\".]+", "", cleaned)
            if cleaned:
                out.add(cleaned)
        return out

    @classmethod
    def _score_cross_platform_candidate(
        cls,
        target_name: str,
        target_artist: str,
        target_dur_sec: float,
        cand: dict[str, Any],
    ) -> float:
        cand_name_raw = str(cand.get("name") or "")
        cand_artist_raw = str(cand.get("artist") or "")
        t_title = cls._clean_match_title(target_name)
        c_title = cls._clean_match_title(cand_name_raw)
        if not t_title or not c_title:
            return -1.0

        # 排除明显不匹配的版本（目标不含伴奏/DJ/Live/翻唱/钢琴版/纯音乐，而候选包含）
        t_lower = str(target_name or "").lower()
        c_lower = cand_name_raw.lower()
        for tag in ("伴奏", "instrumental", "karaoke", "dj版", "dj ", " live", "(live", "（live", "纯音乐", "钢琴版", "cover", "翻唱"):
            if tag in c_lower and tag not in t_lower:
                return -1.0

        title_score = 0.0
        if c_title == t_title:
            title_score = 60.0
        elif t_title in c_title or c_title in t_title:
            shorter = min(len(t_title), len(c_title))
            longer = max(len(t_title), len(c_title))
            if shorter >= 2 and shorter / longer >= 0.5:
                title_score = 45.0 * (shorter / longer)
            else:
                return -1.0
        else:
            return -1.0

        score = title_score
        t_artists = cls._clean_match_artist(target_artist)
        c_artists = cls._clean_match_artist(cand_artist_raw)
        if t_artists and c_artists:
            matched_artist = False
            for ta in t_artists:
                for ca in c_artists:
                    if ta == ca or (min(len(ta), len(ca)) >= 2 and (ta in ca or ca in ta)):
                        matched_artist = True
                        break
                if matched_artist:
                    break
            if matched_artist:
                score += 30.0
            else:
                # 英文拼音译名（如 Apple 的 "Xuan Shang" vs 国内的 "玄觞"）允许靠曲名精确+时长相近通过，仅轻微扣分
                t_is_ascii = all(ord(ch) < 128 for ch in "".join(t_artists))
                c_is_ascii = all(ord(ch) < 128 for ch in "".join(c_artists))
                if t_is_ascii != c_is_ascii:
                    score += 8.0
                else:
                    score -= 12.0

        cand_dur = float(cand.get("duration_sec") or 0.0)
        if not cand_dur and cand.get("duration_ms"):
            cand_dur = float(cand.get("duration_ms") or 0.0) / 1000.0
        if target_dur_sec > 20 and cand_dur > 20:
            diff = abs(target_dur_sec - cand_dur)
            if diff <= 1.5:
                score += 24.0
            elif diff <= 3.0:
                score += 18.0
            elif diff <= 6.0:
                score += 8.0
            elif diff <= 10.0:
                score += 1.0
            elif diff > 12.0:
                return -1.0
        elif target_dur_sec > 20 and cand_dur <= 20:
            # 候选未提供时长时稍作扣分，优先让已核对时长的同版排在前面
            score -= 6.0

        return score

    @staticmethod
    def _estimate_lyric_alignment_offset(
        base_lines: list[dict[str, Any]],
        cand_lines: list[dict[str, Any]],
    ) -> tuple[float, int, float]:
        """对比原平台与补词平台的相同歌词行，计算时间偏移中位数（秒）、匹配行数与去偏移后的离散误差中位数（MAD，秒）。"""
        if not base_lines or not cand_lines:
            return 0.0, 0, 999.0

        def _norm_line(t: str) -> str:
            return re.sub(r"[\s,，。!！?？:：;；·•\-—~～'\"‘’“”()（）\[\]【】]+", "", str(t or "").lower())

        cand_map: dict[str, list[float]] = {}
        for cl in cand_lines:
            key = _norm_line(cl.get("text", ""))
            if len(key) >= 4:
                cand_map.setdefault(key, []).append(float(cl.get("time_sec") or 0.0))

        diffs: list[float] = []
        for bl in base_lines:
            key = _norm_line(bl.get("text", ""))
            if len(key) < 4 or key not in cand_map:
                continue
            bt = float(bl.get("time_sec") or 0.0)
            best_dt = min((bt - ct for ct in cand_map[key]), key=lambda d: abs(d))
            if abs(best_dt) <= 12.0:
                diffs.append(best_dt)

        if not diffs:
            return 0.0, 0, 999.0
        diffs.sort()
        median_dt = diffs[len(diffs) // 2]
        abs_devs = sorted(abs(d - median_dt) for d in diffs)
        mad_sec = abs_devs[len(abs_devs) // 2]
        # 仅保留 <=0.08s 的极小误差不微移；此前 0.35s 阈值会导致逐字进度肉眼可感偏移
        if abs(median_dt) <= 0.08:
            return 0.0, len(diffs), round(mad_sec, 3)
        return round(median_dt, 3), len(diffs), round(mad_sec, 3)

    @staticmethod
    def _estimate_word_timing_coverage(lyrics: dict[str, Any] | None) -> float:
        """计算逐字歌词覆盖率（带有效 words 的非空歌词行占比），用于优先选择更完整的逐字源。"""
        if not isinstance(lyrics, dict):
            return 0.0
        lines = [ln for ln in (lyrics.get("lines") or []) if isinstance(ln, dict) and str(ln.get("text") or "").strip()]
        if not lines:
            return 0.0
        word_lines = sum(1 for ln in lines if isinstance(ln.get("words"), list) and len(ln["words"]) >= 2)
        return word_lines / len(lines)

    @staticmethod
    def _align_word_lines_to_base_lines(
        base_lines: list[dict[str, Any]],
        cand_lyrics: dict[str, Any],
        global_offset_sec: float,
    ) -> dict[str, Any]:
        """先应用全局偏移，再对与原平台精确匹配但存在轻微局部漂移的歌词行按行做小幅校准。"""
        shifted = MusicRoomService._shift_lyrics_timing(cand_lyrics, global_offset_sec)
        if not base_lines:
            return shifted

        def _norm_line(t: str) -> str:
            return re.sub(r"[\s,，。!！?？:：;；·•\-—~～'\"‘’“”()（）\[\]【】]+", "", str(t or "").lower())

        base_map: dict[str, list[float]] = {}
        for bl in base_lines:
            key = _norm_line(bl.get("text", ""))
            if len(key) >= 4:
                base_map.setdefault(key, []).append(float(bl.get("time_sec") or 0.0))

        aligned_lines: list[dict[str, Any]] = []
        for row in shifted.get("lines") or []:
            if not isinstance(row, dict):
                continue
            new_row = dict(row)
            key = _norm_line(row.get("text", ""))
            if len(key) >= 4 and key in base_map:
                ct = float(row.get("time_sec") or 0.0)
                best_dt = min((bt - ct for bt in base_map[key]), key=lambda d: abs(d))
                # 若单行在全局偏移后仍有 0.12s ~ 1.8s 的局部偏差，按该行起点微调，同时保持该行内部逐字相对时长不变
                if 0.12 <= abs(best_dt) <= 1.8:
                    delta_ms = int(round(best_dt * 1000))
                    t_ms = max(0, int(row.get("time_ms") or round(ct * 1000)) + delta_ms)
                    new_row["time_ms"] = t_ms
                    new_row["time_sec"] = round(t_ms / 1000.0, 3)
                    if row.get("end_ms") or row.get("end_sec"):
                        e_ms = max(t_ms, int(row.get("end_ms") or round(float(row.get("end_sec") or 0.0) * 1000)) + delta_ms)
                        new_row["end_ms"] = e_ms
                        new_row["end_sec"] = round(e_ms / 1000.0, 3)
                    if isinstance(row.get("words"), list):
                        new_words: list[dict[str, Any]] = []
                        for w in row["words"]:
                            if not isinstance(w, dict):
                                continue
                            nw = dict(w)
                            ws_ms = max(0, int(w.get("start_ms") or round(float(w.get("start_sec") or 0.0) * 1000)) + delta_ms)
                            we_ms = max(ws_ms, int(w.get("end_ms") or round(float(w.get("end_sec") or 0.0) * 1000)) + delta_ms)
                            nw["start_ms"] = ws_ms
                            nw["end_ms"] = we_ms
                            nw["start_sec"] = round(ws_ms / 1000.0, 3)
                            nw["end_sec"] = round(we_ms / 1000.0, 3)
                            new_words.append(nw)
                        new_row["words"] = new_words
            aligned_lines.append(new_row)
        out = dict(shifted)
        out["lines"] = aligned_lines
        return out

    @staticmethod
    def _shift_lyrics_timing(lyrics: dict[str, Any], offset_sec: float) -> dict[str, Any]:
        if abs(offset_sec) <= 0.05:
            return lyrics
        offset_ms = int(round(offset_sec * 1000))
        shifted_lines: list[dict[str, Any]] = []
        for row in lyrics.get("lines") or []:
            if not isinstance(row, dict):
                continue
            new_row = dict(row)
            t_ms = max(0, int(row.get("time_ms") or round(float(row.get("time_sec") or 0.0) * 1000)) + offset_ms)
            new_row["time_ms"] = t_ms
            new_row["time_sec"] = round(t_ms / 1000.0, 3)
            if row.get("end_ms") or row.get("end_sec"):
                e_ms = max(t_ms, int(row.get("end_ms") or round(float(row.get("end_sec") or 0.0) * 1000)) + offset_ms)
                new_row["end_ms"] = e_ms
                new_row["end_sec"] = round(e_ms / 1000.0, 3)
            if isinstance(row.get("words"), list):
                new_words: list[dict[str, Any]] = []
                for w in row["words"]:
                    if not isinstance(w, dict):
                        continue
                    nw = dict(w)
                    ws_ms = max(0, int(w.get("start_ms") or round(float(w.get("start_sec") or 0.0) * 1000)) + offset_ms)
                    we_ms = max(ws_ms, int(w.get("end_ms") or round(float(w.get("end_sec") or 0.0) * 1000)) + offset_ms)
                    nw["start_ms"] = ws_ms
                    nw["end_ms"] = we_ms
                    nw["start_sec"] = round(ws_ms / 1000.0, 3)
                    nw["end_sec"] = round(we_ms / 1000.0, 3)
                    new_words.append(nw)
                new_row["words"] = new_words
            shifted_lines.append(new_row)
        out = dict(lyrics)
        out["lines"] = shifted_lines
        return out

    async def get_enhanced_lyrics(
        self,
        platform: str,
        song_id: str,
        *,
        track: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """获取歌词；若 Apple Music 仅返回逐行歌词或无歌词，自动跨平台向 QQ音乐 / 网易云补全逐字或时间轴歌词。"""
        plat = normalize_platform(platform, default=self.platform)
        sid = str(song_id or "").strip()
        if not sid:
            return {"song_id": sid, "lines": [], "instrumental": False}

        cache_key = f"{plat}:{sid}"
        cached = self._cross_lyric_cache.get(cache_key)
        if cached is not None:
            return cached

        client = self.get_client(plat)
        base_lyrics = await client.get_lyrics(sid)
        if not isinstance(base_lyrics, dict):
            base_lyrics = {"song_id": sid, "lines": [], "instrumental": False}

        # 已有逐字歌词或明确为纯音乐，直接返回
        if self._lyrics_has_word_timing(base_lyrics) or base_lyrics.get("instrumental"):
            return base_lyrics

        # 仅在 Apple Music 缺逐字/无歌词时跨平台兜底，减少多余请求
        if plat != "apple":
            return base_lyrics

        meta = dict(track) if isinstance(track, dict) else None
        if not meta:
            if self.current_track and str(self.current_track.get("id") or "") == sid:
                meta = dict(self.current_track)
            else:
                for q_item in self.queue:
                    if str(q_item.get("id") or "") == sid and q_item.get("name"):
                        meta = dict(q_item)
                        break
        if not meta and hasattr(client, "_track_detail_cache") and sid in client._track_detail_cache:
            meta = dict(client._track_detail_cache[sid])
        if not meta and hasattr(client, "get_song_detail"):
            try:
                details = await asyncio.wait_for(client.get_song_detail([sid]), timeout=4.0)
                if details:
                    meta = dict(details[0])
            except Exception:
                meta = None

        target_name = str((meta or {}).get("name") or "").strip()
        target_artist = str((meta or {}).get("artist") or "").strip()
        target_dur = float((meta or {}).get("duration_sec") or 0.0)
        if not target_dur and (meta or {}).get("duration_ms"):
            target_dur = float((meta or {}).get("duration_ms") or 0.0) / 1000.0
        # 若队列/详情未带时长，尝试从当前播放器已知时长补齐，避免跳过时长核对
        if target_dur <= 20 and self.current_track and str(self.current_track.get("id") or "") == sid and self.duration_sec > 20:
            target_dur = float(self.duration_sec)

        if not target_name:
            return base_lyrics

        base_lines = base_lyrics.get("lines") or []
        clean_title_query = re.sub(r"[\(（\[【][^\)）\]】]{1,80}[\)）\]】]", " ", target_name).strip() or target_name
        # 优先用纯歌名搜，避免 Apple Music 的英文拼音歌手名（如 Xuan Shang）导致中文平台搜索为空
        search_queries = [clean_title_query]
        if target_artist and not all(ord(ch) < 128 for ch in target_artist.replace(" ", "")):
            search_queries.insert(0, f"{clean_title_query} {target_artist}".strip())

        best_word_payload: dict[str, Any] | None = None
        best_word_rank: float = -1e9
        best_line_payload: dict[str, Any] | None = None
        best_line_rank: float = -1e9

        async def _probe_platform(
            fallback_plat: str,
        ) -> tuple[tuple[float, dict[str, Any]] | None, tuple[float, dict[str, Any]] | None]:
            fb_client = self.clients.get(fallback_plat)
            if fb_client is None or not hasattr(fb_client, "search_songs") or not hasattr(fb_client, "get_lyrics"):
                return None, None
            scored_candidates: list[tuple[float, dict[str, Any]]] = []
            seen_ids: set[str] = set()
            for q in search_queries:
                try:
                    results = await asyncio.wait_for(fb_client.search_songs(q, limit=6), timeout=4.5)
                except Exception:
                    results = []
                for cand in results or []:
                    cid = str(cand.get("id") or "").strip()
                    if not cid or cid in seen_ids:
                        continue
                    seen_ids.add(cid)
                    sc = self._score_cross_platform_candidate(target_name, target_artist, target_dur, cand)
                    if sc >= 55.0:
                        scored_candidates.append((sc, cand))
                if scored_candidates and max(s for s, _ in scored_candidates) >= 85.0:
                    break
            if not scored_candidates:
                return None, None
            scored_candidates.sort(key=lambda item: item[0], reverse=True)

            word_best: tuple[float, dict[str, Any]] | None = None
            line_best: tuple[float, dict[str, Any]] | None = None
            for sc, cand in scored_candidates[:4]:
                cid = str(cand.get("id") or "").strip()
                cand_dur = float(cand.get("duration_sec") or 0.0)
                if not cand_dur and cand.get("duration_ms"):
                    cand_dur = float(cand.get("duration_ms") or 0.0) / 1000.0
                if cand_dur <= 20 and hasattr(fb_client, "get_song_detail"):
                    try:
                        c_details = await asyncio.wait_for(fb_client.get_song_detail([cid]), timeout=3.0)
                        if c_details:
                            cand_dur = float(c_details[0].get("duration_sec") or 0.0)
                            if not cand_dur and c_details[0].get("duration_ms"):
                                cand_dur = float(c_details[0].get("duration_ms") or 0.0) / 1000.0
                    except Exception:
                        pass
                dur_diff = abs(target_dur - cand_dur) if (target_dur > 20 and cand_dur > 20) else None
                try:
                    fb_lrc = await asyncio.wait_for(fb_client.get_lyrics(cid), timeout=6.0)
                except Exception:
                    continue
                fb_lines = (fb_lrc or {}).get("lines") or []
                if len(fb_lines) < 3:
                    continue

                # 过滤候选词最后一行超出目标歌曲总时长过多的异常错位版本
                if target_dur > 20:
                    last_line_sec = max(float(ln.get("time_sec") or 0.0) for ln in fb_lines if isinstance(ln, dict))
                    if last_line_sec > target_dur + 3.0 and not base_lines:
                        continue

                # 若原平台已有逐行歌词：校验文本重叠度、时长一致性与时间轴拟合离散度，拒绝不同编曲/版本
                offset_sec = 0.0
                mad_sec = 0.0
                if base_lines:
                    offset_sec, matched_cnt, mad_sec = self._estimate_lyric_alignment_offset(base_lines, fb_lines)
                    min_needed = min(3, max(1, len(base_lines) // 4))
                    if matched_cnt < min_needed:
                        continue
                    # 去全局偏移后若各行离散误差中位数仍 > 1.2s，说明拍速或间奏结构不一致，不硬贴逐字
                    if mad_sec > 1.2:
                        continue
                    # 时长差超过 5s 且时间轴又有明显离散时，放弃跨平台替换，宁可保留原平台准确逐行
                    if dur_diff is not None and dur_diff > 5.0 and mad_sec > 0.45:
                        continue
                    adjusted = self._align_word_lines_to_base_lines(base_lines, fb_lrc, offset_sec)
                else:
                    # 原平台无歌词兜底时，严格限制时长差异（<= 3.5s）避免抓到前奏/尾奏差异过大的异版导致全曲偏移
                    if dur_diff is not None and dur_diff > 3.5:
                        continue
                    adjusted = self._shift_lyrics_timing(fb_lrc, offset_sec)

                normalized = dict(adjusted)
                normalized["song_id"] = sid
                normalized["lyric_source"] = fallback_plat
                normalized["lyric_source_song_id"] = cid
                if dur_diff is not None:
                    normalized["lyric_duration_diff_sec"] = round(dur_diff, 2)
                if base_lines:
                    normalized["lyric_align_offset_sec"] = round(offset_sec, 3)
                    normalized["lyric_align_mad_sec"] = round(mad_sec, 3)

                # 综合排序分：候选匹配分 + 时长贴合度 + 逐字覆盖率 - 离散误差惩罚
                rank_score = sc
                if dur_diff is not None:
                    rank_score -= dur_diff * 4.5
                if base_lines:
                    rank_score -= mad_sec * 18.0
                if self._lyrics_has_word_timing(normalized):
                    coverage = self._estimate_word_timing_coverage(normalized)
                    rank_score += coverage * 20.0
                    if word_best is None or rank_score > word_best[0]:
                        word_best = (rank_score, normalized)
                    # 若当前已是极佳匹配（时长贴合且逐字完整、离散度低），直接早停，避免多余请求
                    if (
                        (dur_diff is None or dur_diff <= 1.5)
                        and (not base_lines or mad_sec <= 0.2)
                        and coverage >= 0.7
                    ):
                        break
                elif not base_lines:
                    if line_best is None or rank_score > line_best[0]:
                        line_best = (rank_score, normalized)
            return word_best, line_best

        try:
            qq_res, ne_res = await asyncio.gather(
                _probe_platform("qq"),
                _probe_platform("netease"),
                return_exceptions=True,
            )
            for res in (qq_res, ne_res):
                if isinstance(res, Exception) or not isinstance(res, tuple):
                    continue
                w_hit, l_hit = res
                if w_hit is not None and w_hit[0] > best_word_rank:
                    best_word_rank, best_word_payload = w_hit
                if l_hit is not None and l_hit[0] > best_line_rank:
                    best_line_rank, best_line_payload = l_hit
        except Exception as exc:
            logger.debug(f"[MusicTogether] Apple Music 跨平台补词失败({sid}): {exc}")

        final_lyrics = best_word_payload or (best_line_payload if not base_lines else None) or base_lyrics
        if len(self._cross_lyric_cache) > 160:
            self._cross_lyric_cache.clear()
        self._cross_lyric_cache[cache_key] = final_lyrics
        return final_lyrics

    async def _prepare_current_track_assets(self) -> None:
        self._invalidate_next_preload_plan()
        self._reset_client_progress_tracking()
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
        track_plat = normalize_platform(track.get("platform"), default=self.platform)
        client = self.get_client(track_plat)
        # 播放前顺手检测链接解析插件是否刷新了保活 Cookie
        self.sync_cookies_from_link_parser(platform=track_plat)
        # 若曲目携带 media_mid，同步预热到 QQ 客户端缓存，避免二次查详情
        if track_plat == "qq" and isinstance(client, QQMusicClient) and sid not in client._track_detail_cache:
            client._track_detail_cache[sid] = dict(track)

        if not self.duration_sec and track.get("duration_sec"):
            self.duration_sec = float(track.get("duration_sec") or 0.0)

        # 若客户端本地播放（跳过服务器音频流），可直接在 track 元数据里携带本地歌词；否则仍按常规拉取在线歌词与音源元信息
        inline_lyrics = track.get("_local_lyrics")
        req_quality = self.platform_qualities.get(track_plat, self.default_quality)
        if track.get("local_only"):
            if isinstance(inline_lyrics, dict) and (inline_lyrics.get("lines") or inline_lyrics.get("instrumental")):
                self.current_lyrics = inline_lyrics
            else:
                try:
                    self.current_lyrics = await self.get_enhanced_lyrics(track_plat, sid, track=track)
                except Exception:
                    self.current_lyrics = {"song_id": sid, "lines": [], "instrumental": False}
            lv_label = str(track.get("quality_label") or track.get("level_label") or "设备本地")
            self.current_stream_meta = {
                "song_id": sid,
                "platform": track_plat,
                "ok": True,
                "error": "",
                "requested_level": req_quality,
                "level": str(track.get("level") or ""),
                "level_label": lv_label,
                "downgraded": False,
                "br": int(track.get("br") or 0),
                "is_trial": False,
                "type": str(track.get("type") or "audio"),
                "mime_type": str(track.get("mime_type") or "audio/mpeg"),
                "from_device_local": True,
            }
            return

        lyrics_task = self.get_enhanced_lyrics(track_plat, sid, track=track)
        url_task = client.get_song_url(sid, level=req_quality)
        lyrics, stream_info = await asyncio.gather(lyrics_task, url_task)
        if stream_info.get("cookie_refreshed"):
            self.persist_refreshed_platform_cookie(track_plat)
        self.current_lyrics = lyrics
        self.current_stream_meta = {
            "song_id": sid,
            "platform": track_plat,
            "ok": bool(stream_info.get("ok", True)),
            "error": str(stream_info.get("error") or ""),
            "requested_level": stream_info.get("requested_level", req_quality),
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
            self.paused_at = 0.0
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
        preserve_platform: bool = False,
    ) -> dict[str, Any]:
        async with self._lock:
            sid = str(track.get("id") or "").strip()
            if not sid:
                return {"ok": False, "error": "曲目缺少有效 ID"}

            track = dict(track)
            if preserve_platform and track.get("platform"):
                track["platform"] = normalize_platform(track.get("platform"), default=self.platform)
            else:
                track["platform"] = self.platform

            def _track_key(item: dict[str, Any]) -> tuple[str, str]:
                return (
                    normalize_platform(item.get("platform"), default=self.platform),
                    str(item.get("id") or ""),
                )

            cur_key = _track_key(track)
            if replace_queue:
                new_q = [track]
                if extra_tracks:
                    seen = {cur_key}
                    for item in extra_tracks:
                        tid = str(item.get("id") or "")
                        if not tid:
                            continue
                        copy_item = dict(item)
                        if preserve_platform and copy_item.get("platform"):
                            copy_item["platform"] = normalize_platform(copy_item.get("platform"), default=self.platform)
                        else:
                            copy_item["platform"] = self.platform
                        ikey = _track_key(copy_item)
                        if ikey not in seen:
                            seen.add(ikey)
                            new_q.append(copy_item)
                self.queue = new_q[: self.MAX_QUEUE_SIZE]
                self.current_index = 0
                self._queue_version += 1
            else:
                existing_idx = next((i for i, t in enumerate(self.queue) if _track_key(t) == cur_key), -1)
                if existing_idx >= 0:
                    self.current_index = existing_idx
                    self.queue[existing_idx] = track
                else:
                    insert_pos = self.current_index + 1 if 0 <= self.current_index < len(self.queue) else len(self.queue)
                    self.queue.insert(insert_pos, track)
                    self.current_index = insert_pos
                    self._queue_version += 1
                if extra_tracks:
                    seen = {_track_key(t) for t in self.queue}
                    added_extra = False
                    for item in extra_tracks:
                        tid = str(item.get("id") or "")
                        if not tid:
                            continue
                        copy_item = dict(item)
                        if preserve_platform and copy_item.get("platform"):
                            copy_item["platform"] = normalize_platform(copy_item.get("platform"), default=self.platform)
                        else:
                            copy_item["platform"] = self.platform
                        ikey = _track_key(copy_item)
                        if ikey not in seen:
                            seen.add(ikey)
                            self.queue.append(copy_item)
                            added_extra = True
                    if added_extra:
                        self._queue_version += 1
                self.queue = self.queue[: self.MAX_QUEUE_SIZE]

            self.is_playing = True
            self.paused_at = 0.0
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
            self.paused_at = 0.0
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
        preserve_platform: bool = False,
    ) -> dict[str, Any]:
        added = 0
        auto_started = False
        async with self._lock:
            def _tkey(item: dict[str, Any]) -> tuple[str, str]:
                return (
                    normalize_platform(item.get("platform"), default=self.platform),
                    str(item.get("id") or ""),
                )

            seen = {_tkey(t) for t in self.queue}
            insert_at = self.current_index + 1 if (play_next and 0 <= self.current_index < len(self.queue)) else len(self.queue)
            for item in tracks:
                tid = str(item.get("id") or "")
                if not tid:
                    continue
                copy_item = dict(item)
                if preserve_platform and copy_item.get("platform"):
                    copy_item["platform"] = normalize_platform(copy_item.get("platform"), default=self.platform)
                else:
                    copy_item["platform"] = self.platform
                key = _tkey(copy_item)
                if key in seen:
                    continue
                seen.add(key)
                self.queue.insert(insert_at, copy_item)
                insert_at += 1
                added += 1
            self.queue = self.queue[: self.MAX_QUEUE_SIZE]
            if added:
                self._queue_version += 1
            if self.current_index < 0 and self.queue:
                self.current_index = 0
                self.is_playing = True
                self.paused_at = 0.0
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
                self.paused_at = time.time()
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
                self.paused_at = time.time()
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
            now_ts = time.time()
            was_playing = self.is_playing
            self.is_playing = bool(playing)
            if self.is_playing:
                self.paused_at = 0.0
                self._client_buffering = False
                self._client_buffering_since = 0.0
            elif was_playing or not self.paused_at:
                self.paused_at = now_ts
            self.position_updated_at = now_ts
            self.last_activity_at = now_ts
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
            self._client_buffering = False
            self._client_buffering_since = 0.0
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
                self._invalidate_next_preload_plan()
                changed_notes.append(f"播放模式改为{mode_labels.get(play_mode, play_mode)}")
            if auto_recommend is not None and bool(auto_recommend) != self.auto_recommend:
                self.auto_recommend = bool(auto_recommend)
                self._invalidate_next_preload_plan()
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
        buffering: bool | None = None,
    ) -> None:
        """接收前端网页定时上报的真实播放进度与缓冲状态。"""
        async with self._lock:
            cur = self.current_track
            cur_plat = normalize_platform((cur or {}).get("platform"), default=self.platform)
            if platform:
                req_plat = normalize_platform(platform, default=self.platform)
                if req_plat != self.platform and req_plat != cur_plat:
                    return
            if song_id and cur and str(cur.get("id")) != str(song_id):
                return
            now_ts = time.time()
            if position_sec is not None:
                self.position_sec = max(0.0, round(float(position_sec), 2))
                self.position_updated_at = now_ts
            if duration_sec is not None and float(duration_sec) > 0:
                self.duration_sec = round(float(duration_sec), 2)
                if cur and not cur.get("duration_sec"):
                    cur["duration_sec"] = self.duration_sec
            if buffering is not None:
                self._client_buffering = bool(buffering)
                if self._client_buffering:
                    if not self._client_buffering_since:
                        self._client_buffering_since = now_ts
                    self.position_updated_at = now_ts
                else:
                    self._client_buffering_since = 0.0
                    self._last_client_progress_at = now_ts
            elif position_sec is not None and (is_playing is None or bool(is_playing)):
                self._client_buffering = False
                self._client_buffering_since = 0.0
                self._last_client_progress_at = now_ts
            if is_playing is not None:
                next_playing = bool(is_playing)
                was_playing = self.is_playing
                self.is_playing = next_playing
                if next_playing:
                    self.paused_at = 0.0
                    self.last_activity_at = now_ts
                elif was_playing:
                    # 仅在从播放转为暂停的瞬间记录暂停时间与活动时间；持续处于暂停态的心跳不再刷新，避免覆盖真实暂停时间
                    self.paused_at = now_ts
                    self.last_activity_at = now_ts
                    self._save_state()
                elif not self.paused_at:
                    self.paused_at = now_ts
                    self._save_state()
            elif self.is_playing:
                self.last_activity_at = now_ts
        self.schedule_upcoming_preload_if_needed()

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

            # 优先复用本首临近结束时已经提前锁定的下一首计划（确保 shuffle 预加载与实际切换完全一致）
            planned = self._next_track_plan
            planned_valid = (
                isinstance(planned, dict)
                and planned.get("platform") == self.platform
                and planned.get("from_index") == self.current_index
                and planned.get("from_song_id") == cur_before_id
                and planned.get("play_mode") == self.play_mode
                and planned.get("queue_version") == self._queue_version
                and (not (ended_naturally and self.play_mode == "repeat_one"))
                and 0 <= int(planned.get("target_index", -1)) < len(self.queue)
                and str(self.queue[int(planned["target_index"])].get("id") or "") == str(planned.get("target_id") or "")
            )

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
            elif planned_valid:
                self.current_index = int(planned["target_index"])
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
                elif self.auto_recommend:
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
            self.paused_at = 0.0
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
            self.paused_at = 0.0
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
        pause_ref_ts = self.paused_at or self.last_activity_at
        if not self.is_playing:
            if not inject_when_paused:
                return ""
            if pause_ref_ts and (now - pause_ref_ts) > 2700:
                return ""

        pos = self.estimated_position_sec()
        dur = self.effective_duration_sec()
        paused_time_text = ""
        paused_datetime_text = ""
        paused_duration_text = ""
        if self.is_playing:
            status_label = "正在播放"
        else:
            if pause_ref_ts:
                paused_time_text = format_paused_time(pause_ref_ts, now=now)
                paused_datetime_text = format_log_datetime(pause_ref_ts)
                paused_duration_text = format_duration_ago(max(0.0, now - pause_ref_ts))
                status_label = f"已暂停（暂停于 {paused_time_text}，已暂停 {paused_duration_text}）"
            else:
                status_label = "已暂停"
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
            paused_at=paused_time_text or "未暂停",
            paused_at_datetime=paused_datetime_text or "未暂停",
            paused_duration=paused_duration_text or "0 秒",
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
