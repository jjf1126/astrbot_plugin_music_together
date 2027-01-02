"""一起听歌 · 多平台同步工作台 (网易云音乐 / QQ音乐) (astrbot_plugin_music_together)

功能一览：
1. 独立端口 FastAPI + WebSocket 网页播放器（默认 7230）：
   - 支持自由切换「网易云音乐」与「QQ音乐」，自动记住上次使用的平台，进入时默认恢复上次平台
   - 封面动态氛围背景、实时滚动歌词（点击歌词跳转）、搜歌选歌、双平台独立扫码/Cookie 登录
   - 每日推荐/每日30首、私人漫游/猜你喜欢、相似歌曲推荐电台，以及队列播完自动续播推荐歌曲
   - 后端音频流代理（按平台自动带 Referer 与 Range 分片支持，解决浏览器跨域与拖动进度条问题）
2. 实时上下文注入（@filter.on_llm_request）：
   - 在私聊对话里自动注入当前平台、当前播放曲目、进度、当前唱到的前后几句歌词与待播队列
3. 完整 LLM 工具链：
   - music_together_status: 查看实时平台、播放进度、完整/当前歌词、队列与房间网页地址
   - music_together_search: 在当前或指定平台搜索歌曲并返回候选列表
   - music_together_play: 按歌名或歌曲 ID 点歌播放（立即播放 / 插播下一首 / 加入队列）
   - music_together_control: 切换平台、暂停/继续、切歌（上一首/下一首/指定序号）、调进度、切换音质、切换循环模式与自动推荐续播
   - music_together_recommend: 开启私人漫游(猜你喜欢) / 每日推荐(每日30首) / 相似歌曲漫游，或追加推荐到队列，或查看/播放个人歌单
"""
from __future__ import annotations

import asyncio
import base64
import copy
import hmac
import json
import socket
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import aiohttp

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, StarTools, register
from astrbot.api.web import error_response, json_response
from astrbot.api.web import request as web_request

try:
    import uvicorn
    from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
    from fastapi.responses import (
        FileResponse,
        HTMLResponse,
        JSONResponse,
        Response,
        StreamingResponse,
    )
except ImportError as exc:
    raise ImportError("请确认已安装依赖: pip install fastapi uvicorn aiohttp pycryptodome qrcode pillow") from exc

from .download_manager import (
    build_content_disposition,
    guess_audio_ext,
    sanitize_filename,
)
from .music_service import (
    DEFAULT_CONTEXT_PROMPT_TEMPLATE,
    PLATFORM_LABELS,
    MusicRoomService,
    format_mmss,
    get_quality_label,
    normalize_platform,
    normalize_platform_quality,
)
from .web_auth_guard import WebAuthGuard

PLUGIN_NAME = "astrbot_plugin_music_together"

_ACTIVE_SERVER: uvicorn.Server | None = None
_ACTIVE_SERVER_TASK: asyncio.Task | None = None


def _resolve_plugin_data_dir() -> Path:
    try:
        p = Path(StarTools.get_data_dir(PLUGIN_NAME))
        p.mkdir(parents=True, exist_ok=True)
        return p
    except Exception:
        fallback = Path(__file__).resolve().parents[2] / "plugin_data" / PLUGIN_NAME
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def _const_eq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


@register(
    PLUGIN_NAME,
    "Alkaid",
    "网易云 / QQ音乐 / Apple Music 三平台一起听歌独立网页与同步工具：自由切换并记住上次平台、实时歌词滚动、搜歌选歌、每日推荐/私人漫游自动续播与 AI 实时感知切歌",
    "1.4.0",
    "https://github.com/jjf1126/astrbot_plugin_music_together",
)
class MusicTogetherPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig = None):
        super().__init__(context)
        self.config = config if config is not None else {}
        self._ensure_valid_config()

        self.plugin_dir = Path(__file__).resolve().parent
        self.player_html_path = self.plugin_dir / "web" / "player.html"
        use_plugin_data = bool(self.config.get("use_plugin_data_dir", True))
        self.data_dir = _resolve_plugin_data_dir() if use_plugin_data else (self.plugin_dir / "data")
        self.data_dir.mkdir(parents=True, exist_ok=True)

        self.web_port = self._parse_port(self.config.get("web_port", 7230), 7230)
        self.web_host = str(self.config.get("web_host", "0.0.0.0") or "0.0.0.0").strip()
        self.public_base_url = str(self.config.get("public_base_url", "") or "").strip().rstrip("/")

        default_plat = normalize_platform(self.config.get("default_platform", "netease"), default="netease")
        self.room = MusicRoomService(
            data_dir=self.data_dir,
            default_quality=normalize_platform_quality(
                default_plat, self.config.get("default_quality", "lossless"), default="lossless"
            ),
            auto_recommend_enabled=bool(self.config.get("auto_recommend_enabled", True)),
            import_cookie_from_link_parser=bool(self.config.get("import_cookie_from_link_parser", True)),
            default_platform=default_plat,
            action_log_retention_minutes=self._parse_int_range(
                self.config.get("action_log_retention_minutes", 1440), 1440, 0, 525600
            ),
            bot_visible_log_minutes=self._parse_int_range(
                self.config.get("bot_visible_log_minutes", 30), 30, 0, 525600
            ),
            bot_visible_log_max_items=self._parse_int_range(
                self.config.get("bot_visible_log_max_items", 10), 10, 1, 50
            ),
            lyric_context_before=self._parse_int_range(
                self.config.get("lyric_context_before", 2), 2, 0, 30
            ),
            lyric_context_after=self._parse_int_range(
                self.config.get("lyric_context_after", 2), 2, 0, 30
            ),
            custom_context_prompt=str(self.config.get("custom_context_prompt", "") or ""),
            audio_cache_ttl_hours=self._parse_int_range(
                self.config.get("audio_cache_ttl_hours", 24), 24, 0, 8760
            ),
            audio_cache_max_files=self._parse_int_range(
                self.config.get("audio_cache_max_files", 24), 24, 0, 500
            ),
        )

        self.app = self._create_fastapi_app()
        self._stream_session: aiohttp.ClientSession | None = None
        self.server: uvicorn.Server | None = None
        self._server_task: asyncio.Task | None = None
        self._init_task: asyncio.Task | None = None
        self._cookie_sync_task: asyncio.Task | None = None
        self._auto_advance_task: asyncio.Task | None = None
        self._register_web_apis()

        try:
            loop = asyncio.get_running_loop()
            self._server_task = loop.create_task(self._start_server())
            self._init_task = loop.create_task(self._startup_refresh())
            self._cookie_sync_task = loop.create_task(self._cookie_sync_loop())
            self._auto_advance_task = loop.create_task(self._auto_advance_loop())
        except RuntimeError:
            self._server_task = None
            self._init_task = None
            self._cookie_sync_task = None
            self._auto_advance_task = None

        logger.info(
            f"[MusicTogether] 一起听歌插件初始化完成 | 端口: {self.web_port} | 默认平台: {self.room.platform_label} | 数据目录: {self.data_dir}"
        )

    # ================= 配置管理 =================

    def _ensure_valid_config(self) -> None:
        defaults: dict[str, Any] = {
            "web_port": 7230,
            "web_host": "0.0.0.0",
            "public_base_url": "",
            "auth_enabled": False,
            "auth_username": "",
            "auth_password": "",
            "auto_inject_context": True,
            "inject_when_paused": True,
            "private_chat_only_inject": True,
            "web_actor_qq": "",
            "web_actor_name_override": "",
            "action_log_retention_minutes": 1440,
            "bot_visible_log_minutes": 30,
            "bot_visible_log_max_items": 10,
            "lyric_context_before": 2,
            "lyric_context_after": 2,
            "custom_context_prompt": "",
            "default_platform": "netease",
            "default_quality": "lossless",
            "auto_recommend_enabled": True,
            "import_cookie_from_link_parser": True,
            "use_plugin_data_dir": True,
            "audio_cache_ttl_hours": 24,
            "audio_cache_max_files": 24,
        }
        updates = {k: v for k, v in defaults.items() if k not in self.config}
        if updates:
            self._persist_updates(updates)

    def _persist_updates(self, updates: dict[str, Any]) -> None:
        for k, v in updates.items():
            self.config[k] = copy.deepcopy(v)
        save_fn = getattr(self.config, "save_config", None)
        if callable(save_fn):
            try:
                save_fn(updates)
            except TypeError:
                save_fn()
            except Exception as exc:
                logger.error(f"[MusicTogether] 保存配置失败: {exc}")

    @staticmethod
    def _parse_port(raw: Any, fallback: int = 7230) -> int:
        try:
            val = int(raw)
            if 1 <= val <= 65535:
                return val
        except (TypeError, ValueError):
            pass
        return fallback

    @staticmethod
    def _parse_int_range(raw: Any, fallback: int, min_val: int, max_val: int) -> int:
        try:
            if raw is None or raw == "":
                return fallback
            val = int(raw)
            return max(min_val, min(max_val, val))
        except (TypeError, ValueError):
            return fallback

    def _resolve_bot_actor_name(self, event: AstrMessageEvent | None) -> str:
        """动态识别当前调用工具的 Bot 名称，支持多 Bot / 多人设环境。"""
        if event is None:
            return "Bot"
        bot_uin = ""
        try:
            bot_uin = str(event.get_self_id() or "").strip()
        except Exception:
            bot_uin = ""

        account_id = ""
        try:
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            if ":" in umo:
                account_id = umo.split(":", 1)[0].strip()
        except Exception:
            account_id = ""
        if not account_id:
            getter = getattr(event, "get_platform_id", None)
            if callable(getter):
                try:
                    account_id = str(getter() or "").strip()
                except Exception:
                    pass

        # 1) 优先从关系图谱插件读取已配置的角色昵称（最贴合多 Bot 称呼）
        try:
            get_all_stars = getattr(self.context, "get_all_stars", None)
            if callable(get_all_stars):
                for star_meta in get_all_stars() or []:
                    inst = getattr(star_meta, "star_cls", None)
                    if inst is None or not hasattr(inst, "get_graph_manager"):
                        continue
                    gm = inst.get_graph_manager()
                    nodes = (gm.get_graph() or {}).get("nodes") or []
                    for node in nodes:
                        if not isinstance(node, dict) or not node.get("is_bot"):
                            continue
                        n_uin = str(node.get("uin") or "").strip()
                        n_acc = str(node.get("account_id") or "").strip()
                        if (bot_uin and n_uin and n_uin == bot_uin) or (
                            account_id and n_acc and n_acc == account_id
                        ):
                            nick = str(node.get("nickname") or "").strip()
                            if nick:
                                return nick
        except Exception:
            pass

        # 2) 从当前会话绑定的 Persona ID 推断（去掉文件夹路径前缀）
        try:
            pm = getattr(self.context, "persona_manager", None)
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            if pm is not None and umo:
                for fn_name in ("get_selected_persona", "get_current_persona"):
                    fn = getattr(pm, fn_name, None)
                    if callable(fn):
                        p = fn(umo)
                        pid = str(getattr(p, "persona_id", "") or "").strip()
                        if pid:
                            short = pid.split("/")[-1].strip()
                            if short and short.lower() not in ("default", "none"):
                                return short
        except Exception:
            pass

        # 3) 从 AstrBot 平台实例的账号配置/登录昵称推断
        try:
            platforms = getattr(getattr(self.context, "platform_manager", None), "platform_insts", []) or []
            for plat in platforms:
                cfg = getattr(plat, "config", None)
                meta = plat.meta() if callable(getattr(plat, "meta", None)) else None
                pid = str(getattr(meta, "id", "") or (cfg.get("id") if isinstance(cfg, dict) else "") or "").strip()
                if account_id and pid and pid == account_id:
                    if isinstance(cfg, dict):
                        for k in ("nickname", "name", "display_name"):
                            v = str(cfg.get(k) or "").strip()
                            if v:
                                return v
        except Exception:
            pass

        if account_id:
            return f"Bot({account_id})"
        if bot_uin:
            return f"Bot({bot_uin})"
        return "Bot"

    def _lookup_relation_graph_user_name(self, uin: str) -> str:
        """若安装了关系图谱插件，尝试按 QQ 号读取对应人物昵称。"""
        target_uin = str(uin or "").strip()
        if not target_uin:
            return ""
        try:
            get_all_stars = getattr(self.context, "get_all_stars", None)
            if callable(get_all_stars):
                for star_meta in get_all_stars() or []:
                    inst = getattr(star_meta, "star_cls", None) or getattr(star_meta, "instance", None)
                    if inst is None or not hasattr(inst, "get_graph_manager"):
                        continue
                    gm = inst.get_graph_manager()
                    nodes = (gm.get_graph() or {}).get("nodes") or []
                    for node in nodes:
                        if not isinstance(node, dict) or node.get("is_bot"):
                            continue
                        if str(node.get("uin") or "").strip() == target_uin:
                            nick = str(node.get("nickname") or node.get("name") or "").strip()
                            if nick:
                                return nick
        except Exception:
            pass
        return ""

    async def _fetch_qq_nickname_by_uin(self, uin: str) -> str:
        """通过已接入的 QQ 平台接口（好友列表 / 陌生人资料）读取对应 QQ 号的实时昵称。"""
        target_uin = str(uin or "").strip()
        if not target_uin.isdigit():
            return ""
        try:
            platforms = getattr(getattr(self.context, "platform_manager", None), "platform_insts", []) or []
            for plat in platforms:
                bot = getattr(plat, "bot", None)
                if bot is None:
                    continue
                # 1) 查陌生人/用户公开资料（get_stranger_info）
                get_stranger = getattr(bot, "get_stranger_info", None)
                if callable(get_stranger):
                    try:
                        info = await get_stranger(user_id=int(target_uin))
                        if isinstance(info, dict):
                            nick = str(info.get("nickname") or info.get("nick") or "").strip()
                            if nick:
                                return nick
                    except Exception:
                        pass
                # 2) 回退查好友列表（get_friend_list）
                get_friends = getattr(bot, "get_friend_list", None)
                if callable(get_friends):
                    try:
                        friends = await get_friends()
                        if isinstance(friends, list):
                            for item in friends:
                                if isinstance(item, dict) and str(item.get("user_id") or "").strip() == target_uin:
                                    nick = str(item.get("nickname") or item.get("remark") or "").strip()
                                    if nick:
                                        return nick
                    except Exception:
                        pass
        except Exception:
            pass
        return ""

    def _capture_user_nickname_from_event(self, event: AstrMessageEvent | None) -> str:
        """从实时会话事件里读取并缓存当前聊天对象的 QQ 昵称（无硬编码，多用户通用）。"""
        if event is None:
            return ""
        override = str(self.config.get("web_actor_name_override", "") or "").strip()
        if override:
            self.room.set_web_actor_name(override, source="override")
            return override

        sender_id = ""
        try:
            sender_id = str(event.get_sender_id() or "").strip()
        except Exception:
            sender_id = ""

        target_qq = str(self.config.get("web_actor_qq", "") or "").strip()
        # 如果用户显式指定了对应 QQ 号，仅在该 QQ 发消息时更新（或由启动查询按指定 QQ 读取）
        if target_qq and sender_id and sender_id != target_qq:
            return ""

        nick = ""
        try:
            sn = str(event.get_sender_name() or "").strip()
            if sn and sn != sender_id:
                nick = sn
        except Exception:
            pass

        if not nick:
            try:
                msg_obj = getattr(event, "message_obj", None)
                sender = getattr(msg_obj, "sender", None)
                if sender is not None:
                    raw_nick = str(getattr(sender, "nickname", "") or getattr(sender, "card", "") or "").strip()
                    if raw_nick and raw_nick != sender_id:
                        nick = raw_nick
            except Exception:
                pass

        if not nick and sender_id:
            nick = self._lookup_relation_graph_user_name(sender_id)

        if nick:
            self.room.set_web_actor_name(nick, source="qq_event")
            return nick
        return ""

    async def _resolve_web_actor_name(self, *, force_qq_lookup: bool = False) -> str:
        """动态解析网页端操作者昵称：手动覆写 > 指定 QQ 实时昵称 > 最近私聊自动读取的 QQ 昵称 > 回退『网页端』。"""
        override = str(self.config.get("web_actor_name_override", "") or "").strip()
        if override:
            self.room.set_web_actor_name(override, source="override")
            return override

        target_qq = str(self.config.get("web_actor_qq", "") or "").strip()
        if target_qq and (force_qq_lookup or not self.room.web_actor_name or self.room.web_actor_source != f"qq:{target_qq}"):
            qq_nick = await self._fetch_qq_nickname_by_uin(target_qq)
            if not qq_nick:
                qq_nick = self._lookup_relation_graph_user_name(target_qq)
            if qq_nick:
                self.room.set_web_actor_name(qq_nick, source=f"qq:{target_qq}")
                return qq_nick

        cached = self.room.get_web_actor_name(fallback="")
        if cached:
            return cached

        # 若既未配置指定 QQ，也还没收到私聊事件，但当前已登录 QQ 音乐且存在 uin，尝试查一次对应 QQ 昵称
        qq_prof = self.room.profiles.get("qq") or {}
        qq_uin = str(qq_prof.get("user_id") or "").strip()
        if qq_uin.isdigit():
            qq_nick = await self._fetch_qq_nickname_by_uin(qq_uin)
            if not qq_nick:
                qq_nick = str(qq_prof.get("nickname") or "").strip()
                if qq_nick.startswith("QQ用户 "):
                    qq_nick = ""
            if qq_nick:
                self.room.set_web_actor_name(qq_nick, source="qq_music_uin")
                return qq_nick

        return "网页端"

    def _current_web_actor_label(self) -> str:
        override = str(self.config.get("web_actor_name_override", "") or "").strip()
        if override:
            return override
        return self.room.get_web_actor_name(fallback="网页端")

    def _apply_preference_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        updates: dict[str, Any] = {}
        pref_kwargs: dict[str, Any] = {}
        if "action_log_retention_minutes" in payload:
            val = self._parse_int_range(
                payload.get("action_log_retention_minutes"),
                self.room.action_log_retention_minutes,
                0,
                525600,
            )
            updates["action_log_retention_minutes"] = val
            pref_kwargs["action_log_retention_minutes"] = val
        if "bot_visible_log_minutes" in payload:
            val = self._parse_int_range(
                payload.get("bot_visible_log_minutes"),
                self.room.bot_visible_log_minutes,
                0,
                525600,
            )
            updates["bot_visible_log_minutes"] = val
            pref_kwargs["bot_visible_log_minutes"] = val
        if "bot_visible_log_max_items" in payload:
            val = self._parse_int_range(
                payload.get("bot_visible_log_max_items"),
                self.room.bot_visible_log_max_items,
                1,
                50,
            )
            updates["bot_visible_log_max_items"] = val
            pref_kwargs["bot_visible_log_max_items"] = val
        if "lyric_context_before" in payload:
            val = self._parse_int_range(
                payload.get("lyric_context_before"),
                self.room.lyric_context_before,
                0,
                30,
            )
            updates["lyric_context_before"] = val
            pref_kwargs["lyric_context_before"] = val
        if "lyric_context_after" in payload:
            val = self._parse_int_range(
                payload.get("lyric_context_after"),
                self.room.lyric_context_after,
                0,
                30,
            )
            updates["lyric_context_after"] = val
            pref_kwargs["lyric_context_after"] = val
        if "custom_context_prompt" in payload:
            tpl = str(payload.get("custom_context_prompt") or "")
            updates["custom_context_prompt"] = tpl
            pref_kwargs["custom_context_prompt"] = tpl
        if "audio_cache_ttl_hours" in payload:
            val = self._parse_int_range(
                payload.get("audio_cache_ttl_hours"),
                self.room.audio_cache_ttl_hours,
                0,
                8760,
            )
            updates["audio_cache_ttl_hours"] = val
            pref_kwargs["audio_cache_ttl_hours"] = val
        if "audio_cache_max_files" in payload:
            val = self._parse_int_range(
                payload.get("audio_cache_max_files"),
                self.room.audio_cache_max_files,
                0,
                500,
            )
            updates["audio_cache_max_files"] = val
            pref_kwargs["audio_cache_max_files"] = val
        if "web_actor_qq" in payload:
            updates["web_actor_qq"] = str(payload.get("web_actor_qq") or "").strip()
        if "web_actor_name_override" in payload:
            ov = str(payload.get("web_actor_name_override") or "").strip()
            updates["web_actor_name_override"] = ov
            if ov:
                self.room.set_web_actor_name(ov, source="override")
            elif self.room.web_actor_source == "override":
                self.room.web_actor_name = ""
                self.room.web_actor_source = "default"
                self.room._save_state()
        if pref_kwargs:
            self.room.update_runtime_preferences(**pref_kwargs)
        return updates

    def _get_player_url(self) -> str:
        if self.public_base_url:
            return self.public_base_url
        return f"http://127.0.0.1:{self.web_port}"

    def _get_public_settings(self) -> dict[str, Any]:
        return {
            "web_port": self.web_port,
            "web_host": self.web_host,
            "public_base_url": self.public_base_url,
            "player_url": self._get_player_url(),
            "auth_enabled": bool(self.config.get("auth_enabled", False)),
            "auth_username": str(self.config.get("auth_username", "") or ""),
            "auth_password_set": bool(self.config.get("auth_password", "")),
            "auto_inject_context": bool(self.config.get("auto_inject_context", True)),
            "inject_when_paused": bool(self.config.get("inject_when_paused", True)),
            "private_chat_only_inject": bool(self.config.get("private_chat_only_inject", True)),
            "web_actor_qq": str(self.config.get("web_actor_qq", "") or ""),
            "web_actor_name_override": str(self.config.get("web_actor_name_override", "") or ""),
            "resolved_web_actor_name": self._current_web_actor_label(),
            "action_log_retention_minutes": self.room.action_log_retention_minutes,
            "bot_visible_log_minutes": self.room.bot_visible_log_minutes,
            "bot_visible_log_max_items": self.room.bot_visible_log_max_items,
            "lyric_context_before": self.room.lyric_context_before,
            "lyric_context_after": self.room.lyric_context_after,
            "custom_context_prompt": self.room.custom_context_prompt,
            "default_context_prompt": DEFAULT_CONTEXT_PROMPT_TEMPLATE,
            "audio_cache_ttl_hours": self.room.audio_cache_ttl_hours,
            "audio_cache_max_files": self.room.audio_cache_max_files,
            "audio_cache_stats": self.room.get_audio_cache_stats(),
            "default_platform": self.room.platform,
            "default_quality": normalize_platform_quality(
                self.room.platform, self.room.default_quality, default="lossless"
            ),
            "auto_recommend_enabled": bool(self.config.get("auto_recommend_enabled", True)),
            "import_cookie_from_link_parser": bool(self.config.get("import_cookie_from_link_parser", True)),
            "room": self.room.build_snapshot(include_lyrics=False),
        }

    def _check_basic_auth(self, request: Request) -> bool:
        if not bool(self.config.get("auth_enabled", False)):
            return True
        user = str(self.config.get("auth_username", "") or "")
        pwd = str(self.config.get("auth_password", "") or "")
        if not user and not pwd:
            return True
        auth = request.headers.get("authorization", "")
        if not auth.lower().startswith("basic "):
            return False
        try:
            decoded = base64.b64decode(auth[6:].strip()).decode("utf-8")
            u, p = decoded.split(":", 1)
            return _const_eq(u, user) and _const_eq(p, pwd)
        except Exception:
            return False

    # ================= FastAPI 独立播放器服务 =================

    def _create_fastapi_app(self) -> FastAPI:
        app = FastAPI(title="AstrBot Music Together (NetEase / QQ Music)")

        self.auth_guard = WebAuthGuard(
            realm="Music Together",
            title="一起听歌 · 双平台播放器",
            subtitle="验证后将长期记住当前设备，下次打开直接进入听歌房间。",
            cookie_name="mt_web_auth",
            accent="#ff5d73",
            get_credentials=lambda: (
                bool(self.config.get("auth_enabled", False)),
                str(self.config.get("auth_username", "") or ""),
                str(self.config.get("auth_password", "") or ""),
            ),
            exempt_paths=("/health", "/sw.js"),
        )
        self.auth_guard.attach(app)

        @app.get("/sw.js")
        async def service_worker_js():
            sw_code = (
                "const CACHE_NAME = 'mt-offline-shell-v12';\n"
                "self.addEventListener('install', (e) => { self.skipWaiting(); });\n"
                "self.addEventListener('activate', (e) => {\n"
                "  e.waitUntil(\n"
                "    caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))))\n"
                "      .then(() => self.clients.claim())\n"
                "  );\n"
                "});\n"
                "self.addEventListener('fetch', (e) => {\n"
                "  const req = e.request;\n"
                "  if (req.method !== 'GET') return;\n"
                "  const url = new URL(req.url);\n"
                "  if (url.origin !== self.location.origin) return;\n"
                "  if (url.pathname === '/__native_local_audio__' || url.pathname === '/__native_custom_bg__') return;\n"
                "  if (req.mode === 'navigate' || url.pathname === '/' || url.pathname === '/index.html') {\n"
                "    e.respondWith(\n"
                "      fetch(req).then((resp) => {\n"
                "        if (resp && resp.ok && resp.type === 'basic') {\n"
                "          const ct = (resp.headers.get('content-type') || '').toLowerCase();\n"
                "          const finalPath = resp.url ? new URL(resp.url).pathname : url.pathname;\n"
                "          if (ct.includes('text/html') && !finalPath.startsWith('/_auth/')) {\n"
                "            const copy = resp.clone();\n"
                "            caches.open(CACHE_NAME).then((c) => c.put('/', copy)).catch(() => {});\n"
                "          }\n"
                "        }\n"
                "        return resp;\n"
                "      }).catch(() => caches.match('/'))\n"
                "    );\n"
                "  }\n"
                "});\n"
            )
            return Response(
                content=sw_code,
                media_type="application/javascript; charset=utf-8",
                headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
            )

        @app.get("/health")
        async def health():
            return {
                "ok": True,
                "port": self.web_port,
                "platform": self.room.platform,
                "platform_label": self.room.platform_label,
                "logged_in": self.room.logged_in,
            }

        @app.get("/", response_class=HTMLResponse)
        async def index():
            if not self.player_html_path.exists():
                return HTMLResponse("<h1>Player template missing</h1>", status_code=500)
            html_text = self.player_html_path.read_text(encoding="utf-8")
            stream_token = self.auth_guard.issue_session_token(ttl_seconds=30 * 86400)
            if stream_token:
                inject_tag = f"<script>window.__MT_STREAM_TOKEN__={json.dumps(stream_token)};</script>"
                if "</head>" in html_text:
                    html_text = html_text.replace("</head>", inject_tag + "\n</head>", 1)
                else:
                    html_text = inject_tag + html_text
            return HTMLResponse(
                html_text,
                headers={"Cache-Control": "no-cache, must-revalidate"},
            )

        @app.get("/api/stream-token")
        async def api_stream_token():
            token = self.auth_guard.issue_session_token(ttl_seconds=30 * 86400)
            return JSONResponse({"ok": True, "token": token})

        @app.get("/api/state")
        async def api_state():
            return JSONResponse(self.room.build_snapshot(include_lyrics=True))

        @app.post("/api/platform")
        async def api_switch_platform(request: Request):
            body = await request.json()
            plat = str((body or {}).get("platform") or "").strip()
            actor = await self._resolve_web_actor_name()
            res = await self.room.switch_platform(plat, actor=actor)
            if res.get("ok") and res.get("platform"):
                self._persist_updates({"default_platform": res["platform"]})
            return res

        @app.get("/api/llm-preview")
        async def api_llm_preview():
            inject_enabled = bool(self.config.get("auto_inject_context", True))
            inject_when_paused = bool(self.config.get("inject_when_paused", True))
            private_only = bool(self.config.get("private_chat_only_inject", True))
            block = self.room.build_llm_context_block(inject_when_paused=inject_when_paused)
            return JSONResponse(
                {
                    "ok": True,
                    "platform": self.room.platform,
                    "platform_label": self.room.platform_label,
                    "inject_enabled": inject_enabled,
                    "inject_when_paused": inject_when_paused,
                    "private_chat_only_inject": private_only,
                    "will_inject": bool(inject_enabled and block),
                    "context_block": block,
                    "preferences": self.room.get_runtime_preferences(),
                    "web_actor_qq": str(self.config.get("web_actor_qq", "") or ""),
                    "web_actor_name_override": str(self.config.get("web_actor_name_override", "") or ""),
                    "resolved_web_actor_name": await self._resolve_web_actor_name(),
                    "server_time": time.time(),
                }
            )

        @app.get("/api/logs")
        async def api_logs(limit: int = 100, within_minutes: int | None = None):
            return JSONResponse(
                {
                    "ok": True,
                    "logs": self.room.get_action_logs(within_minutes=within_minutes, limit=limit),
                    "total": len(self.room.action_logs),
                    "retention_minutes": self.room.action_log_retention_minutes,
                    "bot_visible_log_minutes": self.room.bot_visible_log_minutes,
                    "bot_visible_log_max_items": self.room.bot_visible_log_max_items,
                }
            )

        @app.post("/api/logs/clear")
        async def api_logs_clear():
            cleared = self.room.clear_action_logs()
            await self.room.broadcast_state(event_type="state")
            return JSONResponse({"ok": True, "cleared": cleared})

        @app.post("/api/cache/clear")
        async def api_cache_clear(request: Request):
            try:
                body = await request.json()
            except Exception:
                body = {}
            clear_all = bool(body.get("clear_all", True)) if isinstance(body, dict) else True
            res = self.room.cleanup_audio_cache(clear_all=clear_all)
            return JSONResponse({"ok": True, **res})

        @app.get("/api/preferences")
        async def api_get_preferences():
            return JSONResponse(
                {
                    "ok": True,
                    "preferences": self.room.get_runtime_preferences(),
                    "auto_inject_context": bool(self.config.get("auto_inject_context", True)),
                    "inject_when_paused": bool(self.config.get("inject_when_paused", True)),
                    "private_chat_only_inject": bool(self.config.get("private_chat_only_inject", True)),
                    "web_actor_qq": str(self.config.get("web_actor_qq", "") or ""),
                    "web_actor_name_override": str(self.config.get("web_actor_name_override", "") or ""),
                    "resolved_web_actor_name": await self._resolve_web_actor_name(),
                }
            )

        @app.post("/api/preferences")
        async def api_save_preferences(request: Request):
            body = await request.json()
            if not isinstance(body, dict):
                raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
            updates = self._apply_preference_payload(body)
            if updates:
                self._persist_updates(updates)
            resolved_actor = await self._resolve_web_actor_name(force_qq_lookup=("web_actor_qq" in updates))
            await self.room.broadcast_state(event_type="state")
            return JSONResponse(
                {
                    "ok": True,
                    "preferences": self.room.get_runtime_preferences(),
                    "web_actor_qq": str(self.config.get("web_actor_qq", "") or ""),
                    "web_actor_name_override": str(self.config.get("web_actor_name_override", "") or ""),
                    "resolved_web_actor_name": resolved_actor,
                    "context_block": self.room.build_llm_context_block(
                        inject_when_paused=bool(self.config.get("inject_when_paused", True))
                    ),
                }
            )

        @app.get("/api/search")
        async def api_search(q: str = "", limit: int = 25):
            songs = await self.room.client.search_songs(q, limit=limit)
            return {"ok": True, "platform": self.room.platform, "query": q, "songs": songs}

        @app.get("/api/discover")
        async def api_discover():
            daily = await self.room.client.get_daily_recommend()
            return {
                "ok": True,
                "platform": self.room.platform,
                "platform_label": self.room.platform_label,
                "logged_in": self.room.logged_in,
                "daily": daily,
            }

        @app.get("/api/playlists")
        async def api_playlists():
            mine: list[dict[str, Any]] = []
            if self.room.logged_in and self.room.profile and self.room.profile.get("user_id"):
                mine = await self.room.client.get_user_playlists(str(self.room.profile["user_id"]))
            rec = await self.room.client.get_recommend_playlists(limit=12)
            seen = {p["id"] for p in mine}
            merged = mine + [p for p in rec if p["id"] not in seen]
            return {
                "ok": True,
                "platform": self.room.platform,
                "platform_label": self.room.platform_label,
                "logged_in": self.room.logged_in,
                "playlists": merged,
            }

        @app.get("/api/playlist/{playlist_id}")
        async def api_playlist_detail(
            playlist_id: str,
            limit: int = 100,
            offset: int = 0,
            all_tracks: bool = False,
        ):
            data = await self.room.client.get_playlist_tracks(
                playlist_id,
                limit=limit,
                offset=offset,
                all_tracks=all_tracks,
            )
            return {"ok": True, "platform": self.room.platform, **data}

        @app.post("/api/playlist/{playlist_id}/play")
        async def api_playlist_play_all(playlist_id: str, request: Request):
            body = await request.json() if request.headers.get("content-length") not in (None, "0") else {}
            start_song_id = str((body or {}).get("start_song_id") or "").strip()
            actor = await self._resolve_web_actor_name()
            return await self.room.play_playlist_all(
                playlist_id,
                start_song_id=start_song_id,
                actor=actor,
            )

        @app.get("/api/queue")
        async def api_queue_slice(offset: int = 0, limit: int = 80):
            return await self.room.get_queue_slice(offset=offset, limit=limit)

        @app.post("/api/play")
        async def api_play(request: Request):
            body = await request.json()
            track = body.get("track")
            song_id = str(body.get("song_id") or "").strip()
            if not track and song_id:
                details = await self.room.client.get_song_detail([song_id])
                track = details[0] if details else None
            if not isinstance(track, dict) or not track.get("id"):
                raise HTTPException(status_code=400, detail="缺少有效曲目信息")
            extra_tracks = body.get("extra_tracks") if isinstance(body.get("extra_tracks"), list) else None
            actor = await self._resolve_web_actor_name()
            return await self.room.play_track(
                track,
                actor=actor,
                replace_queue=bool(body.get("replace_queue", False)),
                extra_tracks=extra_tracks,
                preserve_platform=bool(body.get("preserve_platform", False)),
            )

        @app.post("/api/queue/add")
        async def api_queue_add(request: Request):
            body = await request.json()
            tracks = body.get("tracks") or []
            if not isinstance(tracks, list):
                raise HTTPException(status_code=400, detail="tracks 必须是列表")
            actor = await self._resolve_web_actor_name()
            return await self.room.enqueue_tracks(
                tracks,
                play_next=bool(body.get("play_next", False)),
                actor=actor,
                preserve_platform=bool(body.get("preserve_platform", False)),
            )

        @app.post("/api/queue/remove")
        async def api_queue_remove(request: Request):
            body = await request.json()
            actor = await self._resolve_web_actor_name()
            return await self.room.remove_from_queue(int(body.get("index", -1)), actor=actor)

        @app.post("/api/queue/clear")
        async def api_queue_clear(request: Request):
            body = await request.json()
            actor = await self._resolve_web_actor_name()
            return await self.room.clear_queue(keep_current=bool(body.get("keep_current", True)), actor=actor)

        @app.post("/api/control/play")
        async def api_ctrl_play():
            actor = await self._resolve_web_actor_name()
            return await self.room.set_playing(True, actor=actor)

        @app.post("/api/control/pause")
        async def api_ctrl_pause():
            actor = await self._resolve_web_actor_name()
            return await self.room.set_playing(False, actor=actor)

        @app.post("/api/control/next")
        async def api_ctrl_next(request: Request):
            body = await request.json() if request.headers.get("content-length") not in (None, "0") else {}
            actor = await self._resolve_web_actor_name()
            return await self.room.next_track(
                actor=actor,
                ended_naturally=bool((body or {}).get("ended_naturally", False)),
                expected_song_id=str((body or {}).get("expected_song_id") or "").strip(),
            )

        @app.post("/api/control/prev")
        async def api_ctrl_prev():
            actor = await self._resolve_web_actor_name()
            return await self.room.prev_track(actor=actor)

        @app.post("/api/control/play_index")
        async def api_ctrl_play_index(request: Request):
            body = await request.json()
            actor = await self._resolve_web_actor_name()
            return await self.room.play_index(int(body.get("index", -1)), actor=actor)

        @app.post("/api/control/seek")
        async def api_ctrl_seek(request: Request):
            body = await request.json()
            actor = await self._resolve_web_actor_name()
            return await self.room.seek(float(body.get("position_sec", 0.0)), actor=actor)

        @app.post("/api/control/mode")
        async def api_ctrl_mode(request: Request):
            body = await request.json()
            actor = await self._resolve_web_actor_name()
            res = await self.room.set_modes(
                play_mode=body.get("play_mode"),
                auto_recommend=body.get("auto_recommend"),
                recommend_source=body.get("recommend_source"),
                quality=body.get("quality"),
                actor=actor,
            )
            if body.get("quality"):
                q = normalize_platform_quality(self.room.platform, body.get("quality"), default="")
                if q:
                    self._persist_updates({"default_quality": q})
            return res

        @app.post("/api/radio/start")
        async def api_radio_start(request: Request):
            body = await request.json()
            mode = str(body.get("mode") or "fm")
            actor = await self._resolve_web_actor_name()
            return await self.room.start_recommend_radio(mode=mode, actor=actor, replace_queue=True)

        @app.post("/api/radio/append")
        async def api_radio_append():
            seed_id = str((self.room.current_track or {}).get("id") or "")
            rec = await self.room._fetch_auto_recommend_batch(seed_song_id=seed_id, limit=6)
            return await self.room.enqueue_tracks(rec, play_next=False, actor="推荐补曲")

        @app.post("/api/like")
        async def api_like(request: Request):
            body = await request.json()
            actor = await self._resolve_web_actor_name()
            raw_like = body.get("like")
            like_val = None if raw_like is None else bool(raw_like)
            return await self.room.set_track_like(
                str(body.get("song_id") or ""),
                like=like_val,
                actor=actor,
            )

        # ---- 双平台扫码 / Cookie 登录 ----

        @app.post("/api/auth/qr/create")
        async def api_qr_create(request: Request):
            body = await request.json() if request.headers.get("content-length") not in (None, "0") else {}
            plat = normalize_platform((body or {}).get("platform"), default=self.room.platform)
            res = await self.room.get_client(plat).qr_create()
            res["platform"] = plat
            res["platform_label"] = PLATFORM_LABELS.get(plat, plat)
            return res

        @app.get("/api/auth/qr/check")
        async def api_qr_check(key: str = "", platform: str = ""):
            plat = normalize_platform(platform, default=self.room.platform) if platform else self.room.platform
            res = await self.room.get_client(plat).qr_check(key)
            if res.get("logged_in"):
                await self.room.refresh_account(platform=plat, source="qr")
            res["platform"] = plat
            return res

        @app.post("/api/auth/cookie")
        async def api_auth_cookie(request: Request):
            body = await request.json()
            plat = normalize_platform((body or {}).get("platform"), default=self.room.platform)
            return await self.room.set_cookie_and_verify(str(body.get("cookie") or ""), platform=plat, source="manual")

        @app.post("/api/auth/sync-link-parser")
        async def api_auth_sync_link_parser(request: Request):
            body = await request.json() if request.headers.get("content-length") not in (None, "0") else {}
            plat = normalize_platform((body or {}).get("platform"), default=self.room.platform)
            sync_res = self.room.sync_cookies_from_link_parser(platform=plat, force=True)
            if not sync_res.get("available"):
                return {"ok": False, "error": "未检测到链接解析插件配置文件"}
            acc = await self.room.refresh_account(platform=plat)
            if plat == self.room.platform and self.room.current_track:
                async with self.room._lock:
                    await self.room._prepare_current_track_assets()
                await self.room.broadcast_state(event_type="state")
            return {
                "ok": True,
                "platform": plat,
                "synced": sync_res.get("synced") or [],
                "logged_in": acc.get("logged_in", False),
                "profile": acc.get("profile"),
            }

        @app.post("/api/auth/logout")
        async def api_auth_logout(request: Request):
            body = await request.json() if request.headers.get("content-length") not in (None, "0") else {}
            plat = normalize_platform((body or {}).get("platform"), default=self.room.platform)
            return await self.room.logout(platform=plat)

        # ---- Apple Music 原生无损引擎登录与 2FA 校验（纯本地，不落盘密码） ----

        @app.get("/api/auth/apple/status")
        async def api_auth_apple_status():
            client = self.room.get_client("apple")
            w_status = client.wrapper.get_status() if hasattr(client, "wrapper") else {"binary_ready": False, "state": "idle"}
            prof = self.room.profiles.get("apple")
            sf = str((prof or {}).get("storefront") or getattr(client, "storefront", "") or w_status.get("storefront") or "cn").strip().lower()
            if isinstance(w_status, dict) and sf:
                w_status = {**w_status, "storefront": sf}
            return {
                "ok": True,
                "logged_in": bool(self.room.logged_in_map.get("apple", False)),
                "profile": prof,
                "wrapper": w_status,
            }

        @app.post("/api/auth/apple/login")
        async def api_auth_apple_login(request: Request):
            body = await request.json()
            username = str((body or {}).get("username") or "").strip()
            password = str((body or {}).get("password") or "")
            client = self.room.get_client("apple")
            if not hasattr(client, "wrapper"):
                return {"ok": False, "error": "当前版本未启用 Apple Music 原生引擎"}
            res = await client.wrapper.start_login(username, password)
            if res.get("daemon_ready"):
                acc = await self.room.refresh_account(platform="apple", source="apple_wrapper")
                res["logged_in"] = acc.get("logged_in", False)
                res["profile"] = acc.get("profile")
            return res

        @app.post("/api/auth/apple/2fa")
        async def api_auth_apple_2fa(request: Request):
            body = await request.json()
            code = str((body or {}).get("code") or "").strip()
            client = self.room.get_client("apple")
            if not hasattr(client, "wrapper"):
                return {"ok": False, "error": "当前版本未启用 Apple Music 原生引擎"}
            res = await client.wrapper.submit_2fa_code(code)
            if res.get("daemon_ready"):
                acc = await self.room.refresh_account(platform="apple", source="apple_wrapper")
                res["logged_in"] = acc.get("logged_in", False)
                res["profile"] = acc.get("profile")
            return res

        @app.post("/api/auth/apple/start")
        async def api_auth_apple_start():
            client = self.room.get_client("apple")
            if not hasattr(client, "wrapper"):
                return {"ok": False, "error": "当前版本未启用 Apple Music 原生引擎"}
            res = await client.wrapper.start_existing_session()
            if res.get("daemon_ready"):
                acc = await self.room.refresh_account(platform="apple", source="apple_wrapper")
                res["logged_in"] = acc.get("logged_in", False)
                res["profile"] = acc.get("profile")
            return res

        # ---- 歌词与曲目详情查询（供设备本地缓存下载时随音频一并拉取，不占服务器磁盘） ----

        @app.get("/api/lyrics/{song_id}")
        async def api_track_lyrics(song_id: str, platform: str = ""):
            plat = normalize_platform(platform, default=self.room.platform) if platform else self.room.platform
            self.room.sync_cookies_from_link_parser(platform=plat)
            lyrics = await self.room.get_enhanced_lyrics(plat, song_id)
            return JSONResponse({"ok": True, "platform": plat, "song_id": song_id, "lyrics": lyrics})

        # ---- 音频流代理（纯转发流媒体与无损解密直出，不向服务器持久化下载文件；支持 download=true 直存设备） ----

        def _get_stream_session() -> aiohttp.ClientSession:
            if self._stream_session is None or self._stream_session.closed:
                connector = aiohttp.TCPConnector(
                    limit=32,
                    limit_per_host=12,
                    ttl_dns_cache=300,
                    keepalive_timeout=60,
                    enable_cleanup_closed=True,
                )
                timeout = aiohttp.ClientTimeout(total=None, sock_connect=12, sock_read=30)
                self._stream_session = aiohttp.ClientSession(connector=connector, timeout=timeout)
            return self._stream_session

        @app.get("/api/stream/{song_id}")
        async def api_stream(
            song_id: str,
            request: Request,
            quality: str = "",
            platform: str = "",
            download: bool = False,
            filename: str = "",
        ):
            plat = normalize_platform(platform, default=self.room.platform) if platform else self.room.platform
            self.room.sync_cookies_from_link_parser(platform=plat)
            client = self.room.get_client(plat)
            plat_default_q = self.room.platform_qualities.get(plat, self.room.default_quality)
            req_level = normalize_platform_quality(plat, quality, default=plat_default_q) if quality else plat_default_q
            info = await client.get_song_url(song_id, level=req_level, auto_downgrade=True)
            if info.get("cookie_refreshed"):
                self.room.persist_refreshed_platform_cookie(plat)
            level_label = str(info.get("level_label") or get_quality_label(plat, info.get("level")) or "")
            audio_type = str(info.get("type") or "").strip().lower()

            def _make_extra_headers(mime_str: str, fallback_url: str = "") -> dict[str, str]:
                hdrs: dict[str, str] = {
                    "Accept-Ranges": "bytes",
                    "X-Audio-Level": str(info.get("level") or ""),
                    "X-Audio-Type": audio_type or guess_audio_ext(mime_type=mime_str, url=fallback_url).lstrip("."),
                    "X-Audio-Bitrate": str(int(info.get("br") or 0)),
                    "X-Accel-Buffering": "no",
                }
                if level_label:
                    hdrs["X-Audio-Level-Label"] = quote(level_label, safe="")
                if download:
                    ext = guess_audio_ext(audio_type=audio_type, mime_type=mime_str, url=fallback_url)
                    base_name = sanitize_filename(filename or song_id, fallback=song_id or "song")
                    if not base_name.lower().endswith(ext):
                        base_name = f"{base_name}{ext}"
                    hdrs["Content-Disposition"] = build_content_disposition(base_name)
                else:
                    hdrs["Cache-Control"] = "private, max-age=300"
                return hdrs

            local_path = str(info.get("local_path") or "").strip()
            if local_path:
                lp = Path(local_path)
                if lp.exists() and lp.is_file():
                    mime = str(info.get("mime_type") or "audio/flac")
                    return FileResponse(str(lp), media_type=mime, headers=_make_extra_headers(mime, str(lp)))
            audio_url = str(info.get("url") or "")
            if not audio_url or audio_url.startswith("file://"):
                raise HTTPException(
                    status_code=404,
                    detail=str(info.get("error") or "无法获取该歌曲音频地址"),
                )

            referer = getattr(client, "STREAM_REFERER", "https://y.qq.com/" if plat == "qq" else "https://music.163.com/")
            upstream_headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/128.0.0.0 Safari/537.36",
                "Referer": referer,
                "Connection": "keep-alive",
            }
            range_hdr = request.headers.get("range")
            if range_hdr and not download:
                upstream_headers["Range"] = range_hdr

            session = _get_stream_session()
            try:
                resp = await session.get(audio_url, headers=upstream_headers, allow_redirects=True)
            except Exception as exc:
                raise HTTPException(status_code=502, detail=f"上游音频连接失败: {exc}")

            if resp.status >= 400:
                status_code = resp.status
                resp.release()
                raise HTTPException(status_code=status_code, detail="音频资源不可用或版权受限")

            raw_ctype = (resp.headers.get("Content-Type") or "").strip()
            if "text/html" in raw_ctype.lower():
                resp.release()
                raise HTTPException(status_code=403, detail="该歌曲需要 VIP 权限或暂无音源")

            fallback_mime = str(info.get("mime_type") or "audio/mpeg")
            if not raw_ctype or raw_ctype.lower().startswith("application/octet-stream"):
                ctype = fallback_mime
            else:
                ctype = raw_ctype

            out_headers: dict[str, str] = _make_extra_headers(ctype, str(resp.url))
            for h in ("Content-Length", "Content-Range"):
                if resp.headers.get(h):
                    out_headers[h] = resp.headers[h]

            async def _gen():
                try:
                    async for chunk in resp.content.iter_chunked(262144):
                        yield chunk
                except (asyncio.CancelledError, GeneratorExit):
                    raise
                except Exception as exc:
                    logger.debug(f"[MusicTogether] 音频流传输中断: {exc}")
                finally:
                    resp.release()

            return StreamingResponse(_gen(), status_code=resp.status, media_type=ctype, headers=out_headers)

        @app.post("/api/preload/next")
        async def api_preload_next():
            return await self.room.preload_upcoming_track()

        # ---- WebSocket 双向实时同步 ----

        @app.websocket("/ws")
        async def ws_endpoint(ws: WebSocket):
            if not self.auth_guard.check_websocket(ws):
                await ws.close(code=1008, reason="Authentication required")
                return
            await ws.accept()
            self.room.register_ws(ws)

            async def _server_keepalive():
                try:
                    while True:
                        await asyncio.sleep(20.0)
                        await ws.send_json({"type": "pong", "ts": time.time()})
                except Exception:
                    return

            keepalive_task = asyncio.create_task(_server_keepalive())
            try:
                await ws.send_json({"type": "init", "state": self.room.build_snapshot(include_lyrics=True)})
                while True:
                    msg = await ws.receive_json()
                    if not isinstance(msg, dict):
                        continue
                    mtype = msg.get("type")
                    if mtype == "progress":
                        await self.room.sync_from_client(
                            position_sec=msg.get("position_sec"),
                            duration_sec=msg.get("duration_sec"),
                            is_playing=msg.get("is_playing"),
                            song_id=msg.get("song_id"),
                            platform=msg.get("platform"),
                            buffering=msg.get("buffering"),
                        )
                    elif mtype == "preload_next":
                        self.room.schedule_upcoming_preload_if_needed(lead_sec=45.0)
                    elif mtype == "ping":
                        await ws.send_json({"type": "pong", "ts": time.time()})
            except WebSocketDisconnect:
                pass
            except Exception as exc:
                logger.debug(f"[MusicTogether] WS 连接关闭: {exc}")
            finally:
                keepalive_task.cancel()
                self.room.unregister_ws(ws)

        return app

    # ================= 实时对话上下文注入 =================

    @filter.on_llm_request(priority=85)
    async def on_llm_request_inject_music_status(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        is_private = True
        try:
            is_private = bool(event.is_private_chat())
        except Exception:
            is_private = True
        if is_private:
            self._capture_user_nickname_from_event(event)
        if not bool(self.config.get("auto_inject_context", True)):
            return
        if bool(self.config.get("private_chat_only_inject", True)) and not is_private:
            return

        block = self.room.build_llm_context_block(
            inject_when_paused=bool(self.config.get("inject_when_paused", True))
        )
        if not block:
            return
        current_sys = getattr(req, "system_prompt", "") or ""
        if "<music_together_live_status>" in current_sys:
            return
        req.system_prompt = f"{current_sys}\n\n{block}".strip()

    # ================= LLM 工具：实时读进度/歌词 + 切平台/搜歌/点歌/切歌/推荐 =================

    @filter.llm_tool(name="music_together_status")
    async def tool_music_status(self, event: AstrMessageEvent, include_full_lyrics: bool = False) -> str:
        """查询当前「一起听歌」同步播放器（支持网易云音乐 / QQ音乐 / Apple Music）的实时状态：当前平台、当前歌曲、精确播放进度、正在唱到的歌词、待播队列、自动推荐状态和听歌网页链接。

        Args:
            include_full_lyrics(boolean): 是否返回整首歌的完整歌词文本（默认 false，仅返回当前进度前后歌词）
        """
        snap = self.room.build_snapshot(include_lyrics=False)
        track = snap.get("current_track")
        url = self._get_player_url()
        plat_label = snap.get("platform_label") or self.room.platform_label
        login_desc = (
            f"已登录{plat_label}：{snap['profile']['nickname']}"
            if snap.get("logged_in") and snap.get("profile")
            else f"未登录{plat_label}（可在网页右上角登录）"
        )
        lines = [
            f"一起听歌网页：{url}",
            f"当前平台：{plat_label}（支持在网易云音乐 / QQ音乐 / Apple Music 间自由切换）",
            f"账号状态：{login_desc} ｜ 网页在线端：{snap.get('online_clients', 0)}",
            f"播放模式：{snap.get('play_mode')} ｜ 首选音质：{snap.get('quality_label', snap.get('quality'))}（实际：{(snap.get('stream_meta') or {}).get('level_label') or (snap.get('stream_meta') or {}).get('level') or '-'}） ｜ 自动推荐续播：{'开启' if snap.get('auto_recommend') else '关闭'}（来源：{snap.get('recommend_source')}）",
        ]
        if not track:
            lines.append("当前状态：空闲（尚未播放歌曲）")
            return "\n".join(lines)

        if snap["is_playing"]:
            status_desc = "正在播放"
        elif snap.get("paused_at_text"):
            dur_part = f"，已暂停 {snap['paused_duration_text']}" if snap.get("paused_duration_text") else ""
            status_desc = f"已暂停（暂停于 {snap['paused_at_text']}{dur_part}）"
        else:
            status_desc = "已暂停"
        lines.append(
            f"当前曲目：{status_desc} 《{track['name']}》 - {track['artist']}"
            + (f"（专辑：{track['album']}）" if track.get("album") else "")
        )
        lines.append(f"实时进度：{snap['position_text']} / {snap['duration_text']}（song_id={track['id']}）")
        if snap.get("last_action_note"):
            lines.append(f"最近操作：{snap['last_action_note']}")

        recent_logs = self.room.get_action_logs(
            within_minutes=self.room.bot_visible_log_minutes,
            limit=self.room.bot_visible_log_max_items,
        )
        if recent_logs:
            lines.append(f"近期操作记录（最近 {self.room.bot_visible_log_minutes} 分钟）：")
            for row in recent_logs:
                t_str = row.get("time_text") or ""
                p_str = f"[{row.get('platform_label')}] " if row.get("platform_label") else ""
                lines.append(f"- [{t_str}] {p_str}{row.get('summary') or ''}")

        lyric_win = snap.get("lyric_window") or {}
        if include_full_lyrics:
            all_lines = (self.room.current_lyrics or {}).get("lines") or []
            if all_lines:
                joined = "\n".join(f"[{format_mmss(x['time_sec'])}] {x['text']}" for x in all_lines[:120])
                lines.append(f"完整时间轴歌词：\n{joined}")
            else:
                lines.append("歌词：暂无歌词或纯音乐")
        elif lyric_win.get("nearby"):
            lines.append("当前附近实时歌词：")
            for row in lyric_win["nearby"]:
                prefix = "▶ " if row["is_current"] else "  "
                t = row["text"] + (f" / {row['ttext']}" if row.get("ttext") else "")
                lines.append(f"{prefix}[{row['time']}] {t}")

        queue = snap.get("queue") or []
        queue_total = int(snap.get("queue_total") or len(queue))
        cur_idx = int(snap.get("current_index", -1))
        if queue_total:
            lines.append(f"当前队列（共 {queue_total} 首，当前第 {cur_idx + 1} 首）：")
            start = max(0, cur_idx)
            for idx in range(start, min(len(self.room.queue), start + 8)):
                t = self.room.queue[idx]
                mark = "▶" if idx == cur_idx else " "
                t_name = t.get("name") or f"曲目 #{t.get('id')}"
                t_artist = t.get("artist") or "-"
                lines.append(f"{mark} [{idx}] 《{t_name}》 - {t_artist} (id={t['id']})")
        return "\n".join(lines)

    @filter.llm_tool(name="music_together_search")
    async def tool_music_search(
        self,
        event: AstrMessageEvent,
        query: str,
        limit: int = 8,
        platform: str = "",
    ) -> str:
        """在当前平台（或指定平台：netease/qq/apple）搜索歌曲，返回带歌曲 ID、歌手和专辑的候选列表，方便你挑选并调用 music_together_play 播放。

        Args:
            query(string): 搜索关键词（歌名、歌手名或歌词片段）
            limit(number): 返回条数，默认 8，最大 15
            platform(string): 可选平台：netease（网易云）/ qq（QQ音乐）/ apple（Apple Music）；留空默认使用当前激活平台
        """
        plat = normalize_platform(platform, default=self.room.platform) if platform else self.room.platform
        plat_label = PLATFORM_LABELS.get(plat, plat)
        songs = await self.room.get_client(plat).search_songs(query, limit=max(1, min(15, int(limit or 8))))
        if not songs:
            return f"在{plat_label}没有搜到和「{query}」相关的歌曲。"
        rows = [f"{plat_label}搜索「{query}」结果（共 {len(songs)} 首）："]
        for i, s in enumerate(songs, 1):
            vip = " [VIP]" if s.get("vip") else ""
            dur = format_mmss(s.get("duration_sec", 0))
            rows.append(f"{i}. 《{s['name']}》 - {s['artist']}{vip} | 专辑:{s['album'] or '-'} | 时长:{dur} | song_id={s['id']}")
        return "\n".join(rows)

    @filter.llm_tool(name="music_together_play")
    async def tool_music_play(
        self,
        event: AstrMessageEvent,
        query: str = "",
        song_id: str = "",
        mode: str = "now",
        platform: str = "",
    ) -> str:
        """在「一起听歌」网页中点歌并实时同步给网页端播放。支持网易云音乐、QQ 音乐与 Apple Music；若传入 platform 会自动先切到该平台并记住。

        Args:
            query(string): 歌名或“歌名 歌手”，当未传 song_id 时自动搜索并选最匹配的歌曲
            song_id(string): 可选，歌曲 ID（从 music_together_search 获取）
            mode(string): 播放方式：now（立即切到这首播放，默认）/ next（插播到下一首）/ append（加入队列末尾）
            platform(string): 可选平台：netease（网易云）/ qq（QQ音乐）/ apple（Apple Music）；留空使用当前平台
        """
        actor = self._resolve_bot_actor_name(event)
        if str(platform or "").strip():
            target_p = normalize_platform(platform, default="")
            if target_p and target_p != self.room.platform:
                await self.room.switch_platform(target_p, actor=actor)
                self._persist_updates({"default_platform": target_p})

        track: dict[str, Any] | None = None
        sid = str(song_id or "").strip()
        if sid:
            details = await self.room.client.get_song_detail([sid])
            track = details[0] if details else None
        if track is None and str(query or "").strip():
            songs = await self.room.client.search_songs(query, limit=5)
            track = songs[0] if songs else None
        if track is None:
            return f"在{self.room.platform_label}没找到可播放的歌曲（query={query!r}, song_id={song_id!r}）。"

        mode_norm = str(mode or "now").strip().lower()
        if mode_norm in ("next", "append"):
            res = await self.room.enqueue_tracks([track], play_next=(mode_norm == "next"), actor=actor)
            if res.get("auto_started"):
                return f"已在{self.room.platform_label}点播《{track['name']}》 - {track['artist']}（song_id={track['id']}），网页端已同步开始播放。"
            pos_desc = "下一首插播" if mode_norm == "next" else "队列末尾"
            return f"已把《{track['name']}》 - {track['artist']} 加入{self.room.platform_label}{pos_desc}（当前队列共 {res.get('queue_len')} 首）。"

        res = await self.room.play_track(track, actor=actor)
        if not res.get("ok"):
            return f"切歌失败：{res.get('error')}"
        return (
            f"已在{self.room.platform_label}切到《{track['name']}》 - {track['artist']}（song_id={track['id']}），"
            f"网页端正在实时同步播放并加载滚动歌词。"
        )

    @filter.llm_tool(name="music_together_control")
    async def tool_music_control(
        self,
        event: AstrMessageEvent,
        action: str,
        value: str = "",
    ) -> str:
        """控制「一起听歌」播放器：切换音乐平台(platform)、暂停、继续、上一首、下一首、切到队列指定序号、调整播放进度、切换音质、切换循环模式或开关自动推荐续播。

        Args:
            action(string): 操作类型：platform / play / pause / next / prev / play_index / seek / quality / play_mode / auto_recommend / remove / clear_queue
            value(string): 可选参数：platform 时填 netease / qq / apple；play_index 或 remove 时填队列索引（0起）；seek 时填秒数或 mm:ss；quality 填 jymaster/master/hires/lossless/exhigh/higher/standard；play_mode 填 sequence/repeat_one/shuffle；auto_recommend 填 on/off
        """
        act = str(action or "").strip().lower()
        val = str(value or "").strip().lower()
        actor = self._resolve_bot_actor_name(event)

        if act == "platform":
            res = await self.room.switch_platform(val, actor=actor)
            if not res.get("ok"):
                return str(res.get("error") or "切换平台失败")
            self._persist_updates({"default_platform": res["platform"]})
            return f"已切换到 {res['platform_label']}，并设为下次打开时的默认平台。"
        if act == "play":
            res = await self.room.set_playing(True, actor=actor)
            cur = self.room.current_track
            return f"已继续播放《{cur['name']}》 - {cur['artist']}。" if res.get("ok") and cur else f"操作失败：{res.get('error')}"
        if act == "pause":
            await self.room.set_playing(False, actor=actor)
            return "已暂停播放，网页端已同步暂停。"
        if act == "next":
            res = await self.room.next_track(actor=actor)
            cur = self.room.current_track
            if not res.get("ok") or not cur:
                return f"切下一首失败：{res.get('error')}"
            extra = f"（顺便自动补入了 {res['appended_recommend']} 首推荐歌曲）" if res.get("appended_recommend") else ""
            return f"已切到下一首：《{cur['name']}》 - {cur['artist']}{extra}。"
        if act == "prev":
            res = await self.room.prev_track(actor=actor)
            cur = self.room.current_track
            return f"已切回上一首：《{cur['name']}》 - {cur['artist']}。" if res.get("ok") and cur else f"切上一首失败：{res.get('error')}"
        if act == "play_index":
            try:
                idx = int(val)
            except ValueError:
                return "play_index 需要传入数字索引（从 0 开始）。"
            res = await self.room.play_index(idx, actor=actor)
            cur = self.room.current_track
            return f"已切到队列第 {idx + 1} 首：《{cur['name']}》 - {cur['artist']}。" if res.get("ok") and cur else f"切换失败：{res.get('error')}"
        if act == "seek":
            sec = 0.0
            try:
                if ":" in val:
                    parts = val.split(":")
                    sec = int(parts[0]) * 60 + float(parts[1])
                else:
                    sec = float(val)
            except ValueError:
                return "seek 参数格式应为秒数（如 90）或 mm:ss（如 01:30）。"
            res = await self.room.seek(sec, actor=actor)
            return f"已将进度调整到 {format_mmss(res.get('position_sec', sec))}。"
        if act == "quality":
            q = normalize_platform_quality(self.room.platform, val, default="")
            if not q:
                if self.room.platform == "qq":
                    return "QQ音乐音质支持：master（臻品母带）、atmos_2（臻品全景声）、hires（Hi-Res）、lossless（SQ无损）、exhigh（HQ高品质）、higher（标准音质）、standard（流畅音质）。"
                if self.room.platform == "apple":
                    return "Apple Music 音质支持：hires（高解析度无损 · 24bit/192kHz）、lossless（无损 · 24bit/48kHz）、exhigh（高质量 · AAC 256kbps）。"
                return "网易云音质支持：jymaster（超清母带）、sky（沉浸环绕声）、jyeffect（高清环绕声）、hires（Hi-Res）、lossless（SQ无损）、exhigh（极高）、higher（较高）、standard（标准）。"
            res = await self.room.set_modes(quality=q, actor=actor)
            self._persist_updates({"default_quality": q})
            meta = res.get("stream_meta") or {}
            actual = meta.get("level_label") or get_quality_label(self.room.platform, str(meta.get("level") or ""))
            extra = f"（当前曲目实际回退到：{actual}）" if meta.get("downgraded") and actual else ""
            return f"首选音质已切换为 {get_quality_label(self.room.platform, q)}{extra}。"
        if act == "play_mode":
            if val not in ("sequence", "repeat_one", "shuffle"):
                return "play_mode 仅支持 sequence（顺序）、repeat_one（单曲循环）、shuffle（随机）。"
            await self.room.set_modes(play_mode=val, actor=actor)
            return f"播放模式已切换为 {val}。"
        if act == "auto_recommend":
            flag = val in ("1", "true", "on", "yes", "开启", "开")
            await self.room.set_modes(auto_recommend=flag, actor=actor)
            return f"队列播完自动推荐续播已{'开启' if flag else '关闭'}。"
        if act == "remove":
            try:
                idx = int(val)
            except ValueError:
                return "remove 需要传入数字索引（从 0 开始）。"
            res = await self.room.remove_from_queue(idx, actor=actor)
            return f"已从队列移除《{res['removed']['name']}》。" if res.get("ok") else f"移除失败：{res.get('error')}"
        if act == "clear_queue":
            await self.room.clear_queue(keep_current=True, actor=actor)
            return "已保留当前曲目并清空队列里的其余歌曲。"
        return f"不支持的操作类型: {action}"

    @filter.llm_tool(name="music_together_recommend")
    async def tool_music_recommend(
        self,
        event: AstrMessageEvent,
        action: str = "fm",
        playlist_id: str = "",
    ) -> str:
        """开启当前平台（网易云音乐 / QQ音乐 / Apple Music）的自动推荐播放或操作个人歌单：私人漫游/猜你喜欢(fm)、每日推荐/每日30首(daily)、按当前歌相似漫游(simi)、追加几首推荐到队列(append)、列出歌单(list_playlists)或播放指定歌单(play_playlist)。

        Args:
            action(string): fm / daily / simi / append / list_playlists / play_playlist
            playlist_id(string): action=play_playlist 时传入歌单 ID
        """
        act = str(action or "fm").strip().lower()
        actor = self._resolve_bot_actor_name(event)
        plat_label = self.room.platform_label
        if act in ("fm", "daily", "simi"):
            res = await self.room.start_recommend_radio(mode=act, actor=actor, replace_queue=True)
            if not res.get("ok"):
                return f"开启推荐失败：{res.get('error')}"
            cur = self.room.current_track or {}
            mode_name = (
                ("每日30首" if self.room.platform == "qq" else "每日推荐")
                if act == "daily"
                else ("相似漫游" if act == "simi" else ("猜你喜欢电台" if self.room.platform == "qq" else "私人漫游"))
            )
            return (
                f"已开启{plat_label}{mode_name}，"
                f"当前正在播放《{cur.get('name')}》 - {cur.get('artist')}，队列共 {len(self.room.queue)} 首，播完会自动继续补推荐歌。"
            )
        if act == "append":
            seed = str((self.room.current_track or {}).get("id") or "")
            rec = await self.room._fetch_auto_recommend_batch(seed_song_id=seed, limit=6)
            res = await self.room.enqueue_tracks(rec, play_next=False, actor=actor)
            names = "、".join(f"《{t['name']}》" for t in rec[:6])
            return f"已往{plat_label}队列补入 {res.get('added', 0)} 首推荐歌曲：{names}。"
        if act == "list_playlists":
            pls: list[dict[str, Any]] = []
            if self.room.logged_in and self.room.profile:
                pls = await self.room.client.get_user_playlists(str(self.room.profile["user_id"]), limit=20)
            if not pls:
                pls = await self.room.client.get_recommend_playlists(limit=10)
            if not pls:
                return f"暂时没有读取到{plat_label}歌单。"
            lines = [f"可用{plat_label}歌单："]
            for p in pls[:15]:
                lines.append(f"- {p['name']}（{p['track_count']} 首） | playlist_id={p['id']}")
            return "\n".join(lines)
        if act == "play_playlist":
            pid = str(playlist_id or "").strip()
            if not pid:
                return "请先通过 list_playlists 获取有效的 playlist_id。"
            if self.room.platform != "apple" and not pid.isdigit():
                return "请先通过 list_playlists 获取有效的数字 playlist_id。"
            res = await self.room.play_playlist_all(pid, actor=actor)
            if not res.get("ok"):
                return f"歌单 {pid} 播放失败：{res.get('error') or '没有读取到可播放歌曲'}"
            pl = res.get("playlist") or {}
            cur = res.get("current_track") or {}
            loaded = int(res.get("loaded_count") or len(self.room.queue))
            return (
                f"已在{plat_label}开始播放歌单《{pl.get('name', pid)}》（全部共载入 {loaded} 首），"
                f"首曲为《{cur.get('name', '')}》 - {cur.get('artist', '')}。"
            )
        return f"不支持的推荐操作: {action}"

    def _register_web_apis(self) -> None:
        register_fn = getattr(self.context, "register_web_api", None)
        if not callable(register_fn):
            return
        routes = (
            ("state", self.web_api_state, ["GET"], "获取一起听歌插件状态与设置"),
            ("settings", self.web_api_settings, ["POST"], "保存一起听歌插件设置"),
            ("cache_clear", self.web_api_cache_clear, ["POST"], "手动清理服务端音频缓存"),
        )
        for path, handler, methods, desc in routes:
            try:
                register_fn(f"/{PLUGIN_NAME}/{path}", handler, methods, desc)
            except Exception as exc:
                logger.error(f"[MusicTogether] 注册 Web API /{PLUGIN_NAME}/{path} 失败: {exc}")

    async def web_api_state(self):
        try:
            return json_response(self._get_public_settings())
        except Exception as exc:
            return error_response(f"获取状态失败: {exc}", status_code=500)

    async def web_api_settings(self):
        try:
            payload = await web_request.json(default={})
            if not isinstance(payload, dict):
                return error_response("请求体必须是 JSON 对象", status_code=400)
            updates: dict[str, Any] = {}
            need_restart = False
            if "web_port" in payload:
                new_port = self._parse_port(payload.get("web_port"), self.web_port)
                if new_port != self.web_port:
                    self.web_port = new_port
                    updates["web_port"] = new_port
                    need_restart = True
            if "public_base_url" in payload:
                pub = str(payload.get("public_base_url") or "").strip().rstrip("/")
                self.public_base_url = pub
                updates["public_base_url"] = pub
            if "default_platform" in payload:
                plat = normalize_platform(payload.get("default_platform"), default="")
                if plat:
                    updates["default_platform"] = plat
                    if plat != self.room.platform:
                        await self.room.switch_platform(plat, actor="控制台")
            if "default_quality" in payload:
                q = normalize_platform_quality(self.room.platform, payload.get("default_quality"), default="")
                if q:
                    updates["default_quality"] = q
                    await self.room.set_modes(quality=q, actor="控制台")
            for bk in (
                "auto_inject_context",
                "inject_when_paused",
                "private_chat_only_inject",
                "auto_recommend_enabled",
                "import_cookie_from_link_parser",
                "auth_enabled",
            ):
                if bk in payload:
                    updates[bk] = bool(payload[bk])
            if "auto_recommend_enabled" in updates:
                self.room.auto_recommend = updates["auto_recommend_enabled"]
            if "import_cookie_from_link_parser" in updates:
                self.room.import_cookie_from_link_parser = updates["import_cookie_from_link_parser"]
                if self.room.import_cookie_from_link_parser:
                    self.room.sync_cookies_from_link_parser()
            if "auth_username" in payload:
                updates["auth_username"] = str(payload.get("auth_username") or "").strip()
            if "auth_password" in payload:
                raw_pwd = str(payload.get("auth_password") or "")
                if raw_pwd == "CLEAR":
                    updates["auth_password"] = ""
                elif raw_pwd != "":
                    updates["auth_password"] = raw_pwd
            pref_updates = self._apply_preference_payload(payload)
            if pref_updates:
                updates.update(pref_updates)
            if updates:
                self._persist_updates(updates)
            if "web_actor_qq" in updates or "web_actor_name_override" in updates:
                await self._resolve_web_actor_name(force_qq_lookup=("web_actor_qq" in updates))
                await self.room.broadcast_state(event_type="state")
            if need_restart:
                self._server_task = asyncio.create_task(self._start_server())
            return json_response({"ok": True, "restarted": need_restart, "settings": self._get_public_settings()})
        except Exception as exc:
            return error_response(f"保存设置失败: {exc}", status_code=500)

    async def web_api_cache_clear(self):
        try:
            payload = await web_request.json(default={})
            clear_all = bool(payload.get("clear_all", True)) if isinstance(payload, dict) else True
            res = self.room.cleanup_audio_cache(clear_all=clear_all)
            return json_response({"ok": True, **res, "settings": self._get_public_settings()})
        except Exception as exc:
            return error_response(f"清理缓存失败: {exc}", status_code=500)

    # ================= 生命周期与快捷聊天指令 =================

    @filter.on_astrbot_loaded()
    async def on_loaded(self):
        if self._server_task is None or self._server_task.done():
            self._server_task = asyncio.create_task(self._start_server())
        if self._init_task is None or self._init_task.done():
            self._init_task = asyncio.create_task(self._startup_refresh())
        if self._cookie_sync_task is None or self._cookie_sync_task.done():
            self._cookie_sync_task = asyncio.create_task(self._cookie_sync_loop())
        if self._auto_advance_task is None or self._auto_advance_task.done():
            self._auto_advance_task = asyncio.create_task(self._auto_advance_loop())

    async def _auto_advance_loop(self):
        """后台兜底自动切歌 + 临近播完自动预加载下一首。
        重要：当所有前端客户端均离线（online_clients == 0）时，冻结自动推进，防止断网重连期间房间自行空跑进度与切歌。
        """
        while True:
            try:
                await asyncio.sleep(2.0)
                if not self.room.is_playing:
                    continue
                if not self.room.has_active_client():
                    continue
                cur = self.room.current_track
                if not cur:
                    continue
                dur = self.room.effective_duration_sec()
                if dur <= 2.0:
                    continue
                # 歌曲临近结束时提前在服务端预热下一首音源/Apple无损解密/逐字歌词，并推送给前端预缓冲
                self.room.schedule_upcoming_preload_if_needed()
                # 仅在客户端处于正常连续播放（非缓冲停滞、非失联超时）且确实播到歌尾后，服务端才兜底推进到下一首
                if self.room.can_server_auto_advance():
                    await self.room.next_track(
                        actor="自动连播",
                        ended_naturally=True,
                        expected_song_id=str(cur.get("id") or ""),
                    )
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.debug(f"[MusicTogether] 后台自动切歌守护异常: {exc}")

    async def _cookie_sync_loop(self):
        """后台定期轮询链接解析插件配置变化，并维护网易云 / QQ 音乐 / Apple Music 三平台账号与会话保活。"""
        keepalive_tick = 0
        while True:
            try:
                await asyncio.sleep(60.0)
                keepalive_tick += 1

                # 1) 同步链接解析插件刷新后的网易云 / QQ 音乐 Cookie
                if self.room.import_cookie_from_link_parser:
                    res = self.room.sync_cookies_from_link_parser()
                    synced = res.get("synced") or []
                    for plat in synced:
                        try:
                            await self.room.refresh_account(platform=plat)
                            if plat == self.room.platform and self.room.current_track:
                                async with self.room._lock:
                                    await self.room._prepare_current_track_assets()
                                await self.room.broadcast_state(event_type="state")
                        except Exception as exc:
                            logger.debug(f"[MusicTogether] 自动同步后刷新 {plat} 账号态失败: {exc}")

                # 2) QQ 音乐 musickey 提前静默续签与每 30 分钟会话巡检
                qq_client = self.room.clients.get("qq")
                if qq_client is not None and qq_client.has_login_cookie:
                    try:
                        if getattr(qq_client, "can_refresh_musickey", False) and qq_client.is_musickey_likely_expired():
                            r_qq = await qq_client.refresh_musickey()
                            if r_qq.get("ok"):
                                self.room.persist_refreshed_platform_cookie("qq")
                                await self.room.refresh_account(platform="qq")
                        elif keepalive_tick % 30 == 0:
                            await qq_client.get_account_status()
                    except Exception as exc:
                        logger.debug(f"[MusicTogether] QQ 音乐保活检测异常: {exc}")

                # 3) 网易云每 30 分钟轻触账号接口保活
                ne_client = self.room.clients.get("netease")
                if ne_client is not None and ne_client.has_login_cookie and keepalive_tick % 30 == 0:
                    try:
                        await ne_client.get_account_status()
                    except Exception as exc:
                        logger.debug(f"[MusicTogether] 网易云保活检测异常: {exc}")

                # 4) Apple Music 保活：若已保存登录态但 wrapper 守护意外退出则自动拉起；每 30 分钟轻触一次 storefront 保持会话活跃
                apple_client = self.room.clients.get("apple")
                if apple_client is not None and hasattr(apple_client, "wrapper"):
                    try:
                        w = apple_client.wrapper
                        if w.has_saved_session() and not w.is_daemon_ready() and w.state not in ("logging_in", "waiting_2fa"):
                            await w.start_existing_session()
                            await self.room.refresh_account(platform="apple")
                        elif keepalive_tick % 30 == 0 and apple_client.has_login_cookie:
                            await apple_client.get_account_status()
                    except Exception as exc:
                        logger.debug(f"[MusicTogether] Apple Music 保活检测异常: {exc}")

                # 5) 定期按自定义时长/数量上限清理服务端音频缓存（每 10 分钟巡检一次）
                if keepalive_tick % 10 == 0:
                    try:
                        res_prune = self.room.cleanup_audio_cache(clear_all=False)
                        if res_prune.get("removed_audio") or res_prune.get("removed_meta"):
                            freed_mb = float(res_prune.get("freed_bytes") or 0) / (1024 * 1024)
                            logger.info(
                                f"[MusicTogether] 自动清理音频缓存：删除 {res_prune.get('removed_audio', 0)} 首音频、"
                                f"{res_prune.get('removed_meta', 0)} 个残留元数据，释放 {freed_mb:.1f} MB"
                            )
                    except Exception as exc:
                        logger.debug(f"[MusicTogether] 自动清理音频缓存异常: {exc}")
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.debug(f"[MusicTogether] 链接解析 Cookie 同步轮询异常: {exc}")

    async def _startup_refresh(self):
        await asyncio.sleep(1.0)
        try:
            self.room.cleanup_audio_cache(clear_all=False)
            await self.room.refresh_all_accounts()
            await self._resolve_web_actor_name(force_qq_lookup=bool(str(self.config.get("web_actor_qq", "") or "").strip()))
            if self.room.current_track:
                await self.room._prepare_current_track_assets()
        except Exception as exc:
            logger.debug(f"[MusicTogether] 启动刷新账号状态失败: {exc}")

    async def _start_server(self):
        global _ACTIVE_SERVER, _ACTIVE_SERVER_TASK
        if _ACTIVE_SERVER is not None:
            _ACTIVE_SERVER.should_exit = True
        if _ACTIVE_SERVER_TASK is not None and not _ACTIVE_SERVER_TASK.done():
            try:
                await asyncio.wait_for(_ACTIVE_SERVER_TASK, timeout=2.5)
            except Exception:
                _ACTIVE_SERVER_TASK.cancel()

        config = uvicorn.Config(
            app=self.app,
            host=self.web_host,
            port=self.web_port,
            log_level="warning",
            ws_ping_interval=20.0,
            ws_ping_timeout=45.0,
        )
        self.server = uvicorn.Server(config)
        self.server.install_signal_handlers = lambda: None
        _ACTIVE_SERVER = self.server
        _ACTIVE_SERVER_TASK = asyncio.current_task()

        for _ in range(8):
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    s.bind((self.web_host, self.web_port))
                break
            except OSError:
                await asyncio.sleep(0.4)

        try:
            logger.info(f"[MusicTogether] 一起听歌网页服务已启动: http://{self.web_host}:{self.web_port}")
            await self.server.serve()
        except asyncio.CancelledError:
            pass
        except SystemExit:
            logger.warning(f"[MusicTogether] 端口 {self.web_port} 已被占用，跳过重复绑定")
        except Exception as exc:
            logger.error(f"[MusicTogether] Web 服务启动异常: {exc}")

    async def terminate(self):
        global _ACTIVE_SERVER, _ACTIVE_SERVER_TASK
        if self._auto_advance_task and not self._auto_advance_task.done():
            self._auto_advance_task.cancel()
        if self._cookie_sync_task and not self._cookie_sync_task.done():
            self._cookie_sync_task.cancel()
        if self._init_task and not self._init_task.done():
            self._init_task.cancel()
        if self._stream_session is not None and not self._stream_session.closed:
            try:
                await self._stream_session.close()
            except Exception:
                pass
            self._stream_session = None
        if self.server is not None:
            self.server.should_exit = True
        if self._server_task and not self._server_task.done():
            try:
                await asyncio.wait_for(self._server_task, timeout=2.5)
            except Exception:
                self._server_task.cancel()
        if _ACTIVE_SERVER is self.server:
            _ACTIVE_SERVER = None
        if _ACTIVE_SERVER_TASK is self._server_task:
            _ACTIVE_SERVER_TASK = None
        await self.room.close_all_clients()
        logger.info("[MusicTogether] 一起听歌 Web 服务已停止")

    @filter.command_group("music")
    def music_group(self):
        """一起听歌快捷指令组"""
        pass

    @music_group.command("panel")
    async def cmd_panel(self, event: AstrMessageEvent):
        """查看一起听歌网页地址与实时播放状态"""
        snap = self.room.build_snapshot(include_lyrics=False)
        cur = snap.get("current_track")
        plat_label = snap.get("platform_label") or self.room.platform_label
        if cur:
            if snap["is_playing"]:
                p_status = "▶ 正在播放"
            elif snap.get("paused_at_text"):
                dur_part = f"，已暂停 {snap['paused_duration_text']}" if snap.get("paused_duration_text") else ""
                p_status = f"⏸ 已暂停（暂停于 {snap['paused_at_text']}{dur_part}）"
            else:
                p_status = "⏸ 已暂停"
            track_line = f"{p_status}：《{cur['name']}》 - {cur['artist']} ({snap['position_text']}/{snap['duration_text']})"
        else:
            track_line = "当前暂无播放"
        yield event.plain_result(
            f"♪ 一起听歌房（当前：{plat_label}）\n"
            f"- 网页地址：{self._get_player_url()}\n"
            f"- 账号状态：{'已登录 (' + snap['profile']['nickname'] + ')' if snap.get('logged_in') and snap.get('profile') else '未登录（网页右上角可扫码或粘贴 Cookie）'}\n"
            f"- {track_line}\n"
            f"- 自动推荐续播：{'已开启' if snap.get('auto_recommend') else '已关闭'}（队列 {snap.get('queue_total', len(snap.get('queue') or []))} 首）"
        )
