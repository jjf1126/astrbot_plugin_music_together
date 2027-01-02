"""QQ 音乐异步客户端（搜索、歌单、每日30首、猜你喜欢电台、相似推荐、歌词、多音质音频直链、QQ 扫码登录 & Cookie 登录）。"""
from __future__ import annotations

import base64
import html
import json
import random
import re
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import aiohttp

from .netease_client import (
    DEFAULT_UA,
    QUALITY_LABELS,
    _mime_type_for_audio,
    parse_cookie_str,
    parse_lrc_lines,
    serialize_cookie_dict,
)
from .qq_qrc import decrypt_qrc_hex, parse_qrc_lines

# QQ 音乐原生音质档位定义（按从高到低排列，用于前端展示与校验）
QQ_QUALITY_OPTIONS: tuple[tuple[str, str], ...] = (
    ("master", "臻品母带"),
    ("atmos_2", "臻品全景声"),
    ("hires", "Hi-Res"),
    ("lossless", "SQ 无损"),
    ("exhigh", "HQ 高品质"),
    ("higher", "标准音质"),
    ("standard", "流畅音质"),
)

QQ_QUALITY_LABELS: dict[str, str] = {
    "master": "臻品母带",
    "atmos_2": "臻品全景声",
    "atmos_51": "臻品音质",
    "hires": "Hi-Res",
    "lossless": "SQ 无损",
    "exhigh": "HQ 高品质",
    "higher": "标准音质",
    "standard": "流畅音质",
    "trial": "试听片段",
}

# QQ 音乐音质名 -> (文件名前缀, 扩展名, 参考码率, 规范档位名)
# 说明：
#   AI00 (臻品母带 FLAC), Q000 (臻品全景声 FLAC), Q001 (臻品音质 FLAC),
#   RS01 (Hi-Res FLAC), F000 (SQ 无损 FLAC),
#   M800 (HQ 高品质 320k MP3), M500 (标准 128k MP3), C400 (流畅 96k M4A)
#   RS02 (试听片段 MP3，用于 VIP 曲目未登录/无绿钻时的试听兜底)
QQ_QUALITY_SPECS: dict[str, tuple[str, str, int, str]] = {
    "master": ("AI00", "flac", 1920000, "master"),
    "atmos_2": ("Q000", "flac", 1411000, "atmos_2"),
    "atmos_51": ("Q001", "flac", 1411000, "atmos_51"),
    "hires": ("RS01", "flac", 1411000, "hires"),
    "lossless": ("F000", "flac", 999000, "lossless"),
    "exhigh": ("M800", "mp3", 320000, "exhigh"),
    "higher": ("M500", "mp3", 128000, "higher"),
    "standard": ("C400", "m4a", 96000, "standard"),
}

QQ_QUALITY_FALLBACK: dict[str, tuple[str, ...]] = {
    "master": ("master", "hires", "lossless", "exhigh", "higher", "standard"),
    "atmos_2": ("atmos_2", "atmos_51", "lossless", "exhigh", "higher", "standard"),
    "atmos_51": ("atmos_51", "atmos_2", "lossless", "exhigh", "higher", "standard"),
    "hires": ("hires", "lossless", "exhigh", "higher", "standard"),
    "lossless": ("lossless", "exhigh", "higher", "standard"),
    "exhigh": ("exhigh", "higher", "standard"),
    "higher": ("higher", "standard"),
    "standard": ("standard", "higher"),
}

# 兼容网易云/常用别名映射到 QQ 音乐原生档位
_QQ_QUALITY_ALIAS: dict[str, str] = {
    "master": "master",
    "jymaster": "master",
    "atmos": "atmos_2",
    "atmos_2": "atmos_2",
    "sky": "atmos_2",
    "atmos_51": "atmos_51",
    "jyeffect": "atmos_51",
    "hires": "hires",
    "hi-res": "hires",
    "lossless": "lossless",
    "sq": "lossless",
    "flac": "lossless",
    "exhigh": "exhigh",
    "hq": "exhigh",
    "320": "exhigh",
    "higher": "higher",
    "128": "higher",
    "standard": "standard",
    "low": "standard",
    "96": "standard",
}


def normalize_qq_quality(level: str | None, default: str = "lossless") -> str:
    val = str(level or "").strip().lower()
    if val in _QQ_QUALITY_ALIAS:
        return _QQ_QUALITY_ALIAS[val]
    return default


def compute_qq_gtk(key: str) -> int:
    h = 5381
    for ch in str(key or ""):
        h += (h << 5) + ord(ch)
    return h & 0x7FFFFFFF


def compute_ptqrtoken(qrsig: str) -> int:
    e = 0
    for ch in str(qrsig or ""):
        e += (e << 5) + ord(ch)
    return e & 0x7FFFFFFF


def _clean_uin(raw: str) -> str:
    val = str(raw or "").strip()
    if val.startswith(("o", "O")):
        val = val[1:]
    val = val.lstrip("0")
    return val if val.isdigit() else "0"


def _qq_album_cover(album_mid: str) -> str:
    amid = str(album_mid or "").strip()
    if not amid:
        return ""
    return f"https://y.gtimg.cn/music/photo_new/T002R500x500M000{amid}.jpg"


def normalize_qq_track(raw: dict[str, Any], *, source: str = "") -> dict[str, Any]:
    """将 QQ 音乐不同接口返回的曲目字典标准化为与网易云一致的统一结构。"""
    mid = str(raw.get("mid") or raw.get("songmid") or "").strip()
    num_id = str(raw.get("id") or raw.get("songid") or "").strip()
    track_id = mid or num_id

    name = html.unescape(str(raw.get("title") or raw.get("name") or raw.get("songname") or "未知歌曲").strip())
    subtitle = html.unescape(str(raw.get("subtitle") or "").strip())
    if subtitle and subtitle not in name:
        name = f"{name}（{subtitle}）"

    singers = raw.get("singer") or []
    artists = " / ".join(
        html.unescape(str(s.get("name") or s.get("title") or "").strip())
        for s in singers
        if isinstance(s, dict) and (s.get("name") or s.get("title"))
    )

    album_obj = raw.get("album") if isinstance(raw.get("album"), dict) else {}
    album_name = html.unescape(
        str(album_obj.get("title") or album_obj.get("name") or raw.get("albumname") or "").strip()
    )
    album_mid = str(album_obj.get("mid") or raw.get("albummid") or "").strip()
    cover = _qq_album_cover(album_mid)
    if not cover:
        pic = str(raw.get("cover") or raw.get("pic") or "").strip()
        if pic.startswith("http://"):
            pic = "https://" + pic[7:]
        cover = pic

    interval = int(raw.get("interval") or 0)
    duration_ms = interval * 1000 if interval > 0 else int(raw.get("duration_ms") or 0)

    file_obj = raw.get("file") if isinstance(raw.get("file"), dict) else {}
    media_mid = str(
        file_obj.get("media_mid")
        or raw.get("strMediaMid")
        or raw.get("media_mid")
        or mid
    ).strip()

    pay_obj = raw.get("pay") if isinstance(raw.get("pay"), dict) else {}
    pay_play = int(pay_obj.get("pay_play") or pay_obj.get("payplay") or 0)

    return {
        "id": track_id,
        "song_mid": mid or track_id,
        "song_id": num_id,
        "media_mid": media_mid or mid or track_id,
        "platform": "qq",
        "name": name,
        "artist": artists or "未知歌手",
        "album": album_name,
        "cover": cover,
        "duration_ms": duration_ms,
        "duration_sec": round(duration_ms / 1000.0, 2) if duration_ms else 0.0,
        "fee": pay_play,
        "vip": pay_play > 0,
        "source": source,
    }


class QQMusicClient:
    """无外部依赖的 QQ 音乐异步客户端，与 NeteaseClient 保持统一接口协议。"""

    PLATFORM = "qq"
    PLATFORM_LABEL = "QQ音乐"
    STREAM_REFERER = "https://y.qq.com/"

    def __init__(self, cookie: str = "") -> None:
        self._cookies: dict[str, str] = {}
        self._session: aiohttp.ClientSession | None = None
        self._url_cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
        self._lyric_cache: dict[str, dict[str, Any]] = {}
        self._track_detail_cache: dict[str, dict[str, Any]] = {}
        self._playlist_meta_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._qr_sessions: dict[str, dict[str, Any]] = {}
        self._guid = str(random.randint(1000000000, 9999999999))
        self._last_refresh_attempt_at: float = 0.0
        self.set_cookie(cookie)

    def set_cookie(self, raw_cookie: str) -> None:
        parsed = parse_cookie_str(raw_cookie)
        self._cookies = parsed
        self._url_cache.clear()
        self._playlist_meta_cache.clear()
        # 优先复用 Cookie 中的 pgv_pvid 作为 guid（避免随机 guid 触发 QQ 音乐 104009 invalidq 风控）
        pvid = str(parsed.get("pgv_pvid") or "").strip()
        if pvid.isdigit() and 6 <= len(pvid) <= 16:
            self._guid = pvid

    @property
    def can_refresh_musickey(self) -> bool:
        return bool(
            self.uin != "0"
            and (
                self._cookies.get("psrf_qqrefresh_token")
                or self._cookies.get("wxrefresh_token")
            )
            and (
                self._cookies.get("psrf_qqopenid")
                or self._cookies.get("wxopenid")
            )
        )

    def is_musickey_likely_expired(self, *, max_age_sec: int = 230000) -> bool:
        """QQ 音乐 qm_keyst/qqmusic_key 通常 72 小时(259200s)过期，超过约 64 小时即提前续签。"""
        ct_raw = str(self._cookies.get("psrf_musickey_createtime") or "").strip()
        if not ct_raw.isdigit():
            return False
        ct = int(ct_raw)
        if ct <= 0:
            return False
        return (time.time() - ct) >= max_age_sec

    async def refresh_musickey(self, *, force: bool = False) -> dict[str, Any]:
        """使用 Cookie 中的 psrf_qqrefresh_token / psrf_qqopenid 静默续签 qm_keyst 与 qqmusic_key。"""
        if not self.can_refresh_musickey:
            return {"ok": False, "error": "缺少 refresh_token 或 openid，无法自动续签"}
        now = time.time()
        if not force and (now - self._last_refresh_attempt_at) < 45.0:
            return {"ok": False, "error": "刚刚已尝试续签，跳过频繁重试"}
        self._last_refresh_attempt_at = now

        is_wx = bool(self._cookies.get("wxrefresh_token") and self._cookies.get("wxopenid")) and not bool(
            self._cookies.get("psrf_qqrefresh_token")
        )
        openid = str(self._cookies.get("wxopenid") if is_wx else self._cookies.get("psrf_qqopenid") or "").strip()
        access_token = str(self._cookies.get("psrf_qqaccess_token") or "").strip()
        refresh_token = str(
            self._cookies.get("wxrefresh_token") if is_wx else self._cookies.get("psrf_qqrefresh_token") or ""
        ).strip()
        login_mode = 1 if is_wx else 2
        try:
            musicid = int(self.uin) if self.uin.isdigit() else 0
        except Exception:
            musicid = 0

        try:
            res = await self.musicu_post(
                {
                    "req_0": {
                        "module": "music.login.LoginServer",
                        "method": "Login",
                        "param": {
                            "openid": openid,
                            "access_token": access_token,
                            "refresh_token": refresh_token,
                            "musicid": musicid,
                            "musickey": self.auth_key,
                            "refresh_key": "",
                            "loginMode": login_mode,
                        },
                    }
                }
            )
        except Exception as exc:
            return {"ok": False, "error": f"续签请求失败: {exc}"}

        req0 = res.get("req_0") or {}
        data = req0.get("data") or {}
        new_key = str(data.get("musickey") or "").strip()
        if int(req0.get("code", -1)) != 0 or not new_key:
            return {
                "ok": False,
                "error": str(data.get("errMsg") or data.get("errtip") or f"续签返回异常(code={req0.get('code')})"),
            }

        self._cookies["qm_keyst"] = new_key
        self._cookies["qqmusic_key"] = new_key
        create_ts = int(data.get("musickeyCreateTime") or int(time.time()))
        self._cookies["psrf_musickey_createtime"] = str(create_ts)
        if data.get("refresh_token"):
            if is_wx:
                self._cookies["wxrefresh_token"] = str(data["refresh_token"])
            else:
                self._cookies["psrf_qqrefresh_token"] = str(data["refresh_token"])
        if data.get("access_token") and not is_wx:
            self._cookies["psrf_qqaccess_token"] = str(data["access_token"])
        if data.get("encryptUin"):
            self._cookies["euin"] = str(data["encryptUin"])
        if data.get("musicid"):
            self._cookies["uin"] = str(data["musicid"])
        self._url_cache.clear()
        self._playlist_meta_cache.clear()
        return {
            "ok": True,
            "musickey": new_key,
            "musickey_create_time": create_ts,
            "key_expires_in": int(data.get("keyExpiresIn") or 259200),
            "cookie": self.cookie_string,
        }

    @property
    def cookie_string(self) -> str:
        return serialize_cookie_dict(self._cookies)

    @property
    def uin(self) -> str:
        raw = self._cookies.get("uin") or self._cookies.get("p_uin") or self._cookies.get("wxuin") or "0"
        return _clean_uin(raw)

    @property
    def auth_key(self) -> str:
        return (
            self._cookies.get("qm_keyst")
            or self._cookies.get("qqmusic_key")
            or self._cookies.get("p_skey")
            or self._cookies.get("skey")
            or ""
        )

    @property
    def g_tk(self) -> int:
        return compute_qq_gtk(self.auth_key)

    @property
    def has_login_cookie(self) -> bool:
        return bool(self.auth_key and (self.uin != "0" or self._cookies.get("wxopenid") or self._cookies.get("euin")))

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=20, sock_connect=10, sock_read=15)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    def _headers(self, *, referer: str = "https://y.qq.com/", extra: dict[str, str] | None = None) -> dict[str, str]:
        h = {
            "User-Agent": DEFAULT_UA,
            "Referer": referer,
            "Origin": "https://y.qq.com",
        }
        if self._cookies:
            h["Cookie"] = self.cookie_string
        if extra:
            h.update(extra)
        return h

    def _comm_payload(self, *, ct: int = 24, cv: int | str = 0) -> dict[str, Any]:
        comm: dict[str, Any] = {
            "ct": ct,
            "cv": cv,
            "uin": self.uin,
            "format": "json",
            "inCharset": "utf-8",
            "outCharset": "utf-8",
            "platform": "yqq.json",
            "g_tk": self.g_tk,
            "g_tk_new_20200303": self.g_tk,
        }
        if self.auth_key:
            comm["authst"] = self.auth_key
            comm["qq"] = self.uin
            login_type = str(self._cookies.get("tmeLoginType") or self._cookies.get("login_type") or "2").strip()
            comm["tmeLoginType"] = int(login_type) if login_type.isdigit() else 2
        return comm

    async def musicu_post(self, modules: dict[str, Any], *, ct: int = 24, cv: int | str = 0) -> dict[str, Any]:
        session = await self._get_session()
        payload = {"comm": self._comm_payload(ct=ct, cv=cv), **modules}
        async with session.post(
            "https://u.y.qq.com/cgi-bin/musicu.fcg",
            json=payload,
            headers=self._headers(extra={"Content-Type": "application/json;charset=UTF-8"}),
        ) as resp:
            text = await resp.text(errors="ignore")
            try:
                return json.loads(text)
            except Exception:
                return {}

    async def _c_get_json(self, url: str, params: dict[str, Any]) -> dict[str, Any]:
        session = await self._get_session()
        async with session.get(url, params=params, headers=self._headers()) as resp:
            text = await resp.text(errors="ignore")
            text = text.strip()
            # 兼容偶发 JSONP 包裹
            if text.startswith("callback(") and text.endswith(")"):
                text = text[9:-1]
            try:
                return json.loads(text)
            except Exception:
                return {}

    # ================= 登录状态 & QQ 扫码登录 =================

    async def get_account_status(self) -> dict[str, Any]:
        if not self.has_login_cookie:
            return {"logged_in": False, "profile": None}

        nick = ""
        avatar = f"https://q1.qlogo.cn/g?b=qq&nk={self.uin}&s=100" if self.uin != "0" else ""
        verified = False

        # 方式 1：通过创建歌单接口获取用户真实昵称（验证 Cookie 有效）
        if self.uin != "0":
            try:
                res = await self._c_get_json(
                    "https://c.y.qq.com/rsc/fcgi-bin/fcg_user_created_diss",
                    {
                        "hostuin": self.uin,
                        "sin": "0",
                        "size": "10",
                        "format": "json",
                        "g_tk": str(self.g_tk),
                        "loginUin": self.uin,
                        "hostUin": "0",
                    },
                )
                if int(res.get("code", -1)) == 0:
                    data = res.get("data") or {}
                    nick = str(data.get("hostname") or "").strip()
                    verified = True
            except Exception:
                pass

        # 方式 2：通过 musicu PlaylistBaseRead 验证账号可用性
        if not verified:
            try:
                res = await self.musicu_post(
                    {
                        "self_pl": {
                            "module": "music.musicasset.PlaylistBaseRead",
                            "method": "GetPlaylistByUin",
                            "param": {"uin": self.uin},
                        }
                    }
                )
                sp = res.get("self_pl") or {}
                if int(sp.get("code", -1)) == 0 and isinstance(sp.get("data"), dict):
                    verified = True
                    v_pl = (sp.get("data") or {}).get("v_playlist") or []
                    for item in v_pl:
                        if isinstance(item, dict) and item.get("nick"):
                            nick = str(item.get("nick")).strip()
                            break
            except Exception:
                pass

        if not verified:
            return {"logged_in": False, "profile": None}

        return {
            "logged_in": True,
            "profile": {
                "user_id": self.uin,
                "nickname": nick or f"QQ用户 {self.uin}",
                "avatar": avatar,
                "vip_type": 0,
                "platform": "qq",
            },
        }

    async def qr_create(self) -> dict[str, Any]:
        """创建 QQ 音乐 QQ 扫码登录二维码（ptlogin2）。"""
        # 清理超过 10 分钟的过期扫码会话
        now = time.time()
        for k in list(self._qr_sessions.keys()):
            if now - self._qr_sessions[k].get("created_at", 0) > 600:
                self._qr_sessions.pop(k, None)

        session = await self._get_session()
        params = {
            "appid": "716027609",
            "e": "2",
            "l": "M",
            "s": "3",
            "d": "72",
            "v": "4",
            "t": str(random.random()),
            "daid": "383",
            "pt_3rd_aid": "100497308",
        }
        headers = {
            "User-Agent": DEFAULT_UA,
            "Referer": "https://xui.ptlogin2.qq.com/",
        }
        try:
            async with session.get("https://ssl.ptlogin2.qq.com/ptqrshow", params=params, headers=headers) as resp:
                img_bytes = await resp.read()
                qrsig = ""
                if "qrsig" in resp.cookies:
                    qrsig = resp.cookies["qrsig"].value
                if not qrsig:
                    for raw_hdr in resp.headers.getall("Set-Cookie", []):
                        m = re.search(r"qrsig=([^;]+)", raw_hdr)
                        if m:
                            qrsig = m.group(1)
                            break
                if resp.status != 200 or not img_bytes or not qrsig:
                    return {"ok": False, "error": "QQ 音乐二维码生成失败，请改用粘贴 Cookie 登录"}
        except Exception as exc:
            return {"ok": False, "error": f"QQ 音乐二维码请求失败: {exc}"}

        key = f"qq_{int(now * 1000)}_{random.randint(1000, 9999)}"
        self._qr_sessions[key] = {"qrsig": qrsig, "created_at": now}
        b64_img = "data:image/png;base64," + base64.b64encode(img_bytes).decode("ascii")
        return {
            "ok": True,
            "key": key,
            "qr_image": b64_img,
            "hint": "请使用手机 QQ 扫一扫登录 QQ 音乐（或展开下方直接粘贴 QQ 音乐网页 Cookie）",
        }

    async def qr_check(self, key: str) -> dict[str, Any]:
        """轮询 QQ 扫码状态，扫码确认后自动换取 QQ 音乐完整登录态 Cookie。"""
        info = self._qr_sessions.get(str(key or ""))
        if not info:
            return {"ok": True, "code": 800, "message": "二维码已过期，请刷新", "logged_in": False}

        qrsig = info["qrsig"]
        ptqrtoken = compute_ptqrtoken(qrsig)
        session = await self._get_session()

        u1 = (
            "https://graph.qq.com/oauth2.0/login_jump"
        )
        params = {
            "u1": u1,
            "ptqrtoken": str(ptqrtoken),
            "ptredirect": "0",
            "h": "1",
            "t": "1",
            "g": "1",
            "from_ui": "1",
            "ptlang": "2052",
            "action": f"0-0-{int(time.time() * 1000)}",
            "js_ver": "20102616",
            "js_type": "1",
            "pt_uistyle": "40",
            "aid": "716027609",
            "daid": "383",
            "pt_3rd_aid": "100497308",
            "has_onekey": "1",
        }
        headers = {
            "User-Agent": DEFAULT_UA,
            "Referer": "https://xui.ptlogin2.qq.com/",
            "Cookie": f"qrsig={qrsig}",
        }
        try:
            async with session.get("https://ssl.ptlogin2.qq.com/ptqrlogin", params=params, headers=headers) as resp:
                text = await resp.text(errors="ignore")
                raw_set_cookies = resp.headers.getall("Set-Cookie", [])
        except Exception as exc:
            return {"ok": False, "code": 0, "message": f"轮询失败: {exc}", "logged_in": False}

        m = re.search(r"ptuiCB\((.*)\)", text, re.S)
        if not m:
            return {"ok": True, "code": 801, "message": "等待扫码中…", "logged_in": False}

        parts = re.findall(r"'([^']*)'", m.group(1))
        status_code = parts[0] if len(parts) > 0 else ""
        check_url = parts[2] if len(parts) > 2 else ""
        msg = parts[4] if len(parts) > 4 else ""

        if status_code == "66":
            return {"ok": True, "code": 801, "message": "请使用手机 QQ 扫描二维码", "logged_in": False}
        if status_code == "67":
            return {"ok": True, "code": 802, "message": "已扫码，请在手机 QQ 上点击确认登录", "logged_in": False}
        if status_code == "65":
            self._qr_sessions.pop(key, None)
            return {"ok": True, "code": 800, "message": "二维码已过期，请刷新", "logged_in": False}
        if status_code != "0":
            return {"ok": True, "code": 800, "message": msg or f"扫码状态异常({status_code})", "logged_in": False}

        # 登录确认：顺着 check_url -> OAuth authorize -> QQ 音乐 fcg_music_login 拿 qm_keyst
        collected: dict[str, str] = {}

        def _harvest(hdrs: list[str]) -> None:
            for line in hdrs:
                seg = line.split(";", 1)[0].strip()
                if "=" in seg:
                    ck_k, ck_v = seg.split("=", 1)
                    if ck_k.strip() and ck_v.strip():
                        collected[ck_k.strip()] = ck_v.strip()

        _harvest(raw_set_cookies)

        try:
            # Step A: 访问 check_sig 拿 graph.qq.com p_skey / p_uin
            if check_url:
                async with session.get(
                    check_url,
                    headers={"User-Agent": DEFAULT_UA, "Cookie": serialize_cookie_dict(collected)},
                    allow_redirects=False,
                ) as r1:
                    _harvest(r1.headers.getall("Set-Cookie", []))

            p_skey = collected.get("p_skey") or ""
            g_tk_oauth = compute_qq_gtk(p_skey)
            auth_data = {
                "response_type": "code",
                "client_id": "100497308",
                "redirect_uri": "https://y.qq.com/portal/wx_redirect.html?login_type=1&surl=https%3A%2F%2Fy.qq.com%2F",
                "scope": "get_user_info,get_app_friends",
                "state": "state",
                "switch": "",
                "from_ptlogin": "1",
                "src": "1",
                "update_auth": "1",
                "openapi": "1010_1030",
                "g_tk": str(g_tk_oauth),
                "auth_time": str(int(time.time() * 1000)),
                "ui": "979D48F3-6CE2-4E9B-9D8C-45A68E7F5B21",
            }
            code_val = ""
            async with session.post(
                "https://graph.qq.com/oauth2.0/authorize",
                data=urlencode(auth_data),
                headers={
                    "User-Agent": DEFAULT_UA,
                    "Referer": "https://graph.qq.com/oauth2.0/show",
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Cookie": serialize_cookie_dict(collected),
                },
                allow_redirects=False,
            ) as r2:
                _harvest(r2.headers.getall("Set-Cookie", []))
                loc = r2.headers.get("Location") or ""
                if loc:
                    qs = parse_qs(urlparse(loc).query)
                    code_val = (qs.get("code") or [""])[0]

            if code_val:
                login_payload = {
                    "comm": {
                        "g_tk": g_tk_oauth,
                        "platform": "yqq",
                        "ct": 24,
                        "cv": 0,
                    },
                    "req": {
                        "module": "QQConnectLogin.LoginServer",
                        "method": "QQLogin",
                        "param": {"code": code_val},
                    },
                }
                async with session.post(
                    "https://u.y.qq.com/cgi-bin/musicu.fcg",
                    json=login_payload,
                    headers={
                        "User-Agent": DEFAULT_UA,
                        "Referer": "https://y.qq.com/",
                        "Origin": "https://y.qq.com",
                        "Content-Type": "application/json;charset=UTF-8",
                        "Cookie": serialize_cookie_dict(collected),
                    },
                ) as r3:
                    _harvest(r3.headers.getall("Set-Cookie", []))
                    try:
                        j3 = json.loads(await r3.text(errors="ignore"))
                        rd = (j3.get("req") or {}).get("data") or {}
                        if rd.get("musickey"):
                            collected["qm_keyst"] = str(rd["musickey"])
                            collected["qqmusic_key"] = str(rd["musickey"])
                        if rd.get("musickeyCreateTime"):
                            collected["psrf_musickey_createtime"] = str(rd["musickeyCreateTime"])
                        if rd.get("musicid"):
                            collected["uin"] = str(rd["musicid"])
                        if rd.get("euin"):
                            collected["euin"] = str(rd["euin"])
                        if rd.get("openid"):
                            collected["psrf_qqopenid"] = str(rd["openid"])
                        if rd.get("unionid"):
                            collected["psrf_qqunionid"] = str(rd["unionid"])
                        if rd.get("access_token"):
                            collected["psrf_qqaccess_token"] = str(rd["access_token"])
                        if rd.get("refresh_token"):
                            collected["psrf_qqrefresh_token"] = str(rd["refresh_token"])
                    except Exception:
                        pass
        except Exception as exc:
            self._qr_sessions.pop(key, None)
            return {"ok": False, "code": 800, "message": f"换取 QQ 音乐凭证失败，请改用粘贴 Cookie: {exc}", "logged_in": False}

        self._qr_sessions.pop(key, None)
        if collected.get("qm_keyst") or collected.get("qqmusic_key"):
            collected["tmeLoginType"] = "2"
            collected["login_type"] = "1"
            self.set_cookie(serialize_cookie_dict(collected))
            return {"ok": True, "code": 803, "message": "QQ 音乐登录成功！", "logged_in": True}

        return {
            "ok": True,
            "code": 800,
            "message": "QQ 授权已完成，但未换取到 qm_keyst，请刷新二维码重试或直接粘贴网页 Cookie",
            "logged_in": False,
        }

    # ================= 搜索、详情、歌单与推荐 =================

    async def search_songs(self, keyword: str, limit: int = 25, offset: int = 0) -> list[dict[str, Any]]:
        kw = str(keyword or "").strip()
        if not kw:
            return []
        num = max(1, min(50, int(limit or 25)))
        page = max(1, (int(offset or 0) // num) + 1)

        songs_raw: list[dict[str, Any]] = []
        # 优先使用稳定免签的 client_search_cp (new_json=1 返回完整 album/file/pay)
        try:
            res = await self._c_get_json(
                "https://c.y.qq.com/soso/fcgi-bin/client_search_cp",
                {
                    "w": kw,
                    "p": str(page),
                    "n": str(num),
                    "format": "json",
                    "cr": "1",
                    "new_json": "1",
                    "t": "0",
                },
            )
            songs_raw = (((res.get("data") or {}).get("song")) or {}).get("list") or []
        except Exception:
            songs_raw = []

        # 兜底 smartbox
        if not songs_raw:
            try:
                res2 = await self._c_get_json(
                    "https://c.y.qq.com/splcloud/fcgi-bin/smartbox_new.fcg",
                    {"key": kw, "format": "json"},
                )
                items = ((res2.get("data") or {}).get("song") or {}).get("itemlist") or []
                for it in items:
                    if isinstance(it, dict) and it.get("mid"):
                        songs_raw.append(
                            {
                                "id": it.get("id"),
                                "mid": it.get("mid"),
                                "name": it.get("name"),
                                "singer": [{"name": it.get("singer") or ""}],
                            }
                        )
            except Exception:
                songs_raw = []

        tracks: list[dict[str, Any]] = []
        for s in songs_raw:
            if isinstance(s, dict) and (s.get("mid") or s.get("songmid") or s.get("id")):
                norm = normalize_qq_track(s, source="search")
                self._track_detail_cache[norm["id"]] = norm
                tracks.append(norm)
        return tracks[:num]

    async def get_song_detail(self, song_ids: list[str]) -> list[dict[str, Any]]:
        clean_ids = [str(x).strip() for x in song_ids if str(x).strip()]
        if not clean_ids:
            return []

        missing = [sid for sid in dict.fromkeys(clean_ids) if sid not in self._track_detail_cache]
        for sid in missing[:40]:
            try:
                is_num = sid.isdigit()
                params = (
                    {"songid": sid, "tmpl": "v2.0", "format": "json"}
                    if is_num
                    else {"songmid": sid, "tmpl": "v2.0", "format": "json"}
                )
                data = await self._c_get_json("https://c.y.qq.com/v8/fcg-bin/fcg_play_single_song.fcg", params)
                items = data.get("data") or []
                if items and isinstance(items[0], dict):
                    norm = normalize_qq_track(items[0], source="detail")
                    self._track_detail_cache[sid] = norm
                    if norm["id"] != sid:
                        self._track_detail_cache[norm["id"]] = norm
                    continue

                # 兜底 musicu pf_song_detail_svr
                mu_param = {"song_id": int(sid), "song_mid": ""} if is_num else {"song_mid": sid, "song_id": 0}
                mu = await self.musicu_post(
                    {
                        "detail": {
                            "module": "music.pf_song_detail_svr",
                            "method": "get_song_detail_yqq",
                            "param": mu_param,
                        }
                    }
                )
                ti = ((mu.get("detail") or {}).get("data") or {}).get("track_info")
                if isinstance(ti, dict) and (ti.get("mid") or ti.get("id")):
                    norm = normalize_qq_track(ti, source="detail")
                    self._track_detail_cache[sid] = norm
                    if norm["id"] != sid:
                        self._track_detail_cache[norm["id"]] = norm
            except Exception:
                continue

        if len(self._track_detail_cache) > 8000:
            for old_key in list(self._track_detail_cache.keys())[:2000]:
                self._track_detail_cache.pop(old_key, None)

        ordered: list[dict[str, Any]] = []
        for sid in clean_ids:
            item = self._track_detail_cache.get(sid)
            if item:
                ordered.append(dict(item))
        return ordered

    async def get_user_playlists(self, user_id: str, limit: int = 50) -> list[dict[str, Any]]:
        uid = _clean_uin(user_id or self.uin)
        if uid == "0":
            return []

        playlists: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        # 1. 通过 musicu PlaylistBaseRead 拉取“我喜欢”及自建歌单
        try:
            res = await self.musicu_post(
                {
                    "self_pl": {
                        "module": "music.musicasset.PlaylistBaseRead",
                        "method": "GetPlaylistByUin",
                        "param": {"uin": uid},
                    }
                }
            )
            v_pl = ((res.get("self_pl") or {}).get("data") or {}).get("v_playlist") or []
            for pl in v_pl:
                if not isinstance(pl, dict):
                    continue
                tid = str(pl.get("tid") or "").strip()
                if not tid or tid == "0" or tid in seen_ids:
                    continue
                seen_ids.add(tid)
                cover = str(pl.get("bigpicUrl") or pl.get("picUrl") or "").strip()
                if cover.startswith("http://"):
                    cover = "https://" + cover[7:]
                playlists.append(
                    {
                        "id": tid,
                        "name": html.unescape(str(pl.get("dirName") or "未命名歌单")),
                        "cover": cover,
                        "track_count": int(pl.get("songNum") or 0),
                        "creator": str(pl.get("nick") or "我创建的歌单"),
                        "mine": True,
                        "platform": "qq",
                    }
                )
        except Exception:
            pass

        # 2. 补充 c.y.qq.com 自建歌单列表
        try:
            cr = await self._c_get_json(
                "https://c.y.qq.com/rsc/fcgi-bin/fcg_user_created_diss",
                {
                    "hostuin": uid,
                    "sin": "0",
                    "size": str(max(10, min(50, limit))),
                    "format": "json",
                    "g_tk": str(self.g_tk),
                    "loginUin": uid,
                    "hostUin": "0",
                },
            )
            host_name = str((cr.get("data") or {}).get("hostname") or "").strip()
            for pl in ((cr.get("data") or {}).get("disslist")) or []:
                if not isinstance(pl, dict):
                    continue
                tid = str(pl.get("tid") or "").strip()
                if not tid or tid == "0" or tid in seen_ids:
                    continue
                seen_ids.add(tid)
                cover = str(pl.get("diss_cover") or "").strip()
                if cover.startswith("http://"):
                    cover = "https://" + cover[7:]
                playlists.append(
                    {
                        "id": tid,
                        "name": html.unescape(str(pl.get("diss_name") or "未命名歌单")),
                        "cover": cover,
                        "track_count": int(pl.get("song_cnt") or 0),
                        "creator": host_name or "我创建的歌单",
                        "mine": True,
                        "platform": "qq",
                    }
                )
        except Exception:
            pass

        # 3. 补充收藏歌单（zlib 压缩响应兼容）
        try:
            session = await self._get_session()
            async with session.get(
                "https://c.y.qq.com/fav/fcgi-bin/fcg_get_profile_order_asset.fcg",
                params={
                    "format": "json",
                    "inCharset": "utf8",
                    "outCharset": "utf-8",
                    "cid": "205360956",
                    "userid": uid,
                    "reqtype": "3",
                    "sin": "0",
                    "ein": str(max(10, min(50, limit))),
                    "g_tk": str(self.g_tk),
                    "loginUin": uid,
                },
                headers=self._headers(),
            ) as resp:
                raw_bytes = await resp.read()
                if raw_bytes.startswith(b"\x00\x00\x00\x00\x00x"):
                    import zlib

                    text = zlib.decompress(raw_bytes[5:]).decode("utf-8", errors="ignore")
                else:
                    text = raw_bytes.decode("utf-8", errors="ignore")
                fav_res = json.loads(text)
                for pl in ((fav_res.get("data") or {}).get("cdlist")) or []:
                    if not isinstance(pl, dict):
                        continue
                    tid = str(pl.get("dissid") or "").strip()
                    if not tid or tid == "0" or tid in seen_ids:
                        continue
                    seen_ids.add(tid)
                    cover = str(pl.get("logo") or "").strip()
                    if cover.startswith("http://"):
                        cover = "https://" + cover[7:]
                    playlists.append(
                        {
                            "id": tid,
                            "name": html.unescape(str(pl.get("dissname") or "收藏歌单")),
                            "cover": cover,
                            "track_count": int(pl.get("songnum") or 0),
                            "creator": str(pl.get("nickname") or "收藏歌单"),
                            "mine": False,
                            "platform": "qq",
                        }
                    )
        except Exception:
            pass

        return playlists[:limit]

    async def get_recommend_playlists(self, limit: int = 12) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        try:
            res = await self.musicu_post(
                {
                    "rec_pl": {
                        "module": "playlist.HotRecommendServer",
                        "method": "get_new_hot_recommend",
                        "param": {"cmd": 0, "page": 0, "size": max(6, min(30, limit))},
                    },
                    "daily_feed": {
                        "module": "music.recommend.RecommendFeed",
                        "method": "get_recommend_feed",
                        "param": {"direction": 0, "page": 1, "v_cache": [], "v_uniq": [], "s_num": 0},
                    },
                }
            )
            grids = ((res.get("rec_pl") or {}).get("data") or {}).get("grids") or []
            for g in grids:
                if not isinstance(g, dict):
                    continue
                pid = str(g.get("id") or "").strip()
                if not pid or not pid.isdigit() or pid in seen:
                    continue
                seen.add(pid)
                cover = str(g.get("picurl") or "").strip()
                if cover.startswith("http://"):
                    cover = "https://" + cover[7:]
                out.append(
                    {
                        "id": pid,
                        "name": html.unescape(str(g.get("title") or "推荐歌单")),
                        "cover": cover,
                        "track_count": int(g.get("songnum") or 30),
                        "play_count": int(g.get("listeners") or 0),
                        "creator": str((g.get("creator") or {}).get("nick") or "QQ音乐推荐"),
                        "platform": "qq",
                    }
                )

            shelves = ((res.get("daily_feed") or {}).get("data") or {}).get("v_shelf") or []
            for sh in shelves:
                for niche in (sh.get("v_niche") or []):
                    for card in (niche.get("v_card") or []):
                        if not isinstance(card, dict):
                            continue
                        pid = str(card.get("id") or "").strip()
                        title = html.unescape(str(card.get("title") or "").strip())
                        if not pid or not pid.isdigit() or not title or pid in seen:
                            continue
                        seen.add(pid)
                        cover = str(card.get("cover") or "").strip()
                        if cover.startswith("http://"):
                            cover = "https://" + cover[7:]
                        out.append(
                            {
                                "id": pid,
                                "name": title,
                                "cover": cover,
                                "track_count": 30,
                                "play_count": int(card.get("cnt") or 0),
                                "creator": "QQ音乐精选",
                                "platform": "qq",
                            }
                        )
        except Exception:
            pass
        return out[:limit]

    async def get_playlist_overview(self, playlist_id: str, *, force_refresh: bool = False) -> dict[str, Any]:
        pid = str(playlist_id or "").strip()
        if not pid.isdigit():
            return {"playlist": None, "track_ids": [], "initial_tracks": {}}

        cached = self._playlist_meta_cache.get(pid)
        if not force_refresh and cached and (time.time() - cached[0]) < 300:
            return cached[1]

        pl_meta: dict[str, Any] | None = None
        initial_tracks: dict[str, dict[str, Any]] = {}
        track_ids: list[str] = []

        # 优先 musicu uniform_get_Dissinfo（支持私人每日30首、我喜欢与大容量歌单分页拉全）
        try:
            song_begin = 0
            page_size = 500
            total_num = 0
            for _ in range(10):
                res = await self.musicu_post(
                    {
                        "pl": {
                            "module": "music.srfDissInfo.aiDissInfo",
                            "method": "uniform_get_Dissinfo",
                            "param": {
                                "disstid": int(pid),
                                "enc_host_uin": "",
                                "tag": 1,
                                "userinfo": 1,
                                "song_begin": song_begin,
                                "song_num": page_size,
                            },
                        }
                    }
                )
                data = (res.get("pl") or {}).get("data") or {}
                dirinfo = data.get("dirinfo") or {}
                songlist = data.get("songlist") or []
                if pl_meta is None and dirinfo:
                    cover = str(dirinfo.get("picurl") or "").strip()
                    if cover.startswith("http://"):
                        cover = "https://" + cover[7:]
                    total_num = int(dirinfo.get("songnum") or len(songlist))
                    pl_meta = {
                        "id": str(dirinfo.get("id") or pid),
                        "name": html.unescape(str(dirinfo.get("title") or "QQ音乐歌单")),
                        "cover": cover,
                        "track_count": total_num,
                        "description": html.unescape(str(dirinfo.get("desc") or "")),
                        "platform": "qq",
                    }
                if not songlist:
                    break
                for item in songlist:
                    if isinstance(item, dict) and (item.get("mid") or item.get("id")):
                        norm = normalize_qq_track(item, source="playlist")
                        tid = norm["id"]
                        if tid not in initial_tracks:
                            track_ids.append(tid)
                        initial_tracks[tid] = norm
                        self._track_detail_cache[tid] = norm
                song_begin += len(songlist)
                if len(songlist) < page_size or (total_num and song_begin >= total_num):
                    break
        except Exception:
            pass

        # 兜底旧版 c.y.qq.com 歌单接口
        if not track_ids:
            try:
                data = await self._c_get_json(
                    "https://c.y.qq.com/qzone/fcg-bin/fcg_ucc_getcdinfo_byids_cp.fcg",
                    {
                        "type": "1",
                        "json": "1",
                        "utf8": "1",
                        "onlysong": "0",
                        "disstid": pid,
                        "format": "json",
                    },
                )
                cdlist = data.get("cdlist") or []
                if cdlist:
                    cd = cdlist[0]
                    cover = str(cd.get("logo") or "").strip()
                    if cover.startswith("http://"):
                        cover = "https://" + cover[7:]
                    songlist = cd.get("songlist") or []
                    for item in songlist:
                        if isinstance(item, dict) and (item.get("songmid") or item.get("songid")):
                            norm = normalize_qq_track(item, source="playlist")
                            tid = norm["id"]
                            if tid not in initial_tracks:
                                track_ids.append(tid)
                            initial_tracks[tid] = norm
                            self._track_detail_cache[tid] = norm
                    pl_meta = {
                        "id": pid,
                        "name": html.unescape(str(cd.get("dissname") or "QQ音乐歌单")),
                        "cover": cover,
                        "track_count": int(cd.get("total_song_num") or len(track_ids)),
                        "description": html.unescape(str(cd.get("desc") or "")),
                        "platform": "qq",
                    }
            except Exception:
                pass

        if not pl_meta:
            return {"playlist": None, "track_ids": [], "initial_tracks": {}}

        pl_meta["track_count"] = max(len(track_ids), int(pl_meta.get("track_count") or 0))
        overview = {
            "playlist": pl_meta,
            "track_ids": track_ids,
            "initial_tracks": initial_tracks,
        }
        self._playlist_meta_cache[pid] = (time.time(), overview)
        return overview

    async def get_playlist_tracks(
        self,
        playlist_id: str,
        limit: int = 100,
        offset: int = 0,
        *,
        all_tracks: bool = False,
    ) -> dict[str, Any]:
        overview = await self.get_playlist_overview(playlist_id)
        pl_meta = overview.get("playlist")
        track_ids: list[str] = overview.get("track_ids") or []
        initial_tracks: dict[str, dict[str, Any]] = overview.get("initial_tracks") or {}
        if not pl_meta:
            return {"playlist": None, "tracks": [], "total": 0, "offset": 0, "limit": limit, "has_more": False}

        total = len(track_ids)
        off = max(0, int(offset or 0))
        if all_tracks or int(limit or 0) <= 0:
            target_ids = track_ids[off:]
            eff_limit = len(target_ids)
        else:
            eff_limit = max(1, min(500, int(limit)))
            target_ids = track_ids[off : off + eff_limit]

        tracks: list[dict[str, Any]] = []
        for sid in target_ids:
            item = initial_tracks.get(sid) or self._track_detail_cache.get(sid)
            if item:
                t = dict(item)
                t["source"] = "playlist"
                tracks.append(t)

        return {
            "playlist": pl_meta,
            "tracks": tracks,
            "total": total,
            "offset": off,
            "limit": eff_limit,
            "has_more": (off + len(target_ids)) < total,
        }

    async def get_daily_recommend(self) -> list[dict[str, Any]]:
        """获取 QQ 音乐「每日30首 / 今日私享」；无结果时自动回退到最新推荐与热歌榜。"""
        daily_pid = ""
        try:
            res = await self.musicu_post(
                {
                    "daily_feed": {
                        "module": "music.recommend.RecommendFeed",
                        "method": "get_recommend_feed",
                        "param": {"direction": 0, "page": 1, "v_cache": [], "v_uniq": [], "s_num": 0},
                    },
                    "rec_pl": {
                        "module": "playlist.HotRecommendServer",
                        "method": "get_new_hot_recommend",
                        "param": {"cmd": 0, "page": 0, "size": 6},
                    },
                }
            )
            shelves = ((res.get("daily_feed") or {}).get("data") or {}).get("v_shelf") or []
            for sh in shelves:
                for niche in (sh.get("v_niche") or []):
                    for card in (niche.get("v_card") or []):
                        title = str(card.get("title") or "")
                        cid = str(card.get("id") or "")
                        if cid.isdigit() and ("每日" in title or "私享" in title):
                            daily_pid = cid
                            break
                    if daily_pid:
                        break
                if daily_pid:
                    break

            if not daily_pid:
                grids = ((res.get("rec_pl") or {}).get("data") or {}).get("grids") or []
                for g in grids:
                    gid = str(g.get("id") or "")
                    title = str(g.get("title") or "")
                    if gid.isdigit() and ("每日" in title or "私享" in title):
                        daily_pid = gid
                        break
        except Exception:
            pass

        if daily_pid:
            ov = await self.get_playlist_overview(daily_pid)
            ids = ov.get("track_ids") or []
            imap = ov.get("initial_tracks") or {}
            tracks = []
            for sid in ids[:30]:
                if sid in imap:
                    t = dict(imap[sid])
                    t["source"] = "daily"
                    tracks.append(t)
            if tracks:
                return tracks

        return await self.get_personalized_new_songs(limit=25)

    async def get_personal_fm(self) -> list[dict[str, Any]]:
        """获取 QQ 音乐「猜你喜欢」电台 (id=99)。"""
        try:
            res = await self.musicu_post(
                {
                    "radio": {
                        "module": "pf.radiosvr",
                        "method": "GetRadiosonglist",
                        "param": {"id": 99, "firstplay": 1, "num": 15},
                    }
                }
            )
            tracks_raw = ((res.get("radio") or {}).get("data") or {}).get("track_list") or []
            tracks = []
            for s in tracks_raw:
                if isinstance(s, dict) and (s.get("mid") or s.get("id")):
                    norm = normalize_qq_track(s, source="fm")
                    self._track_detail_cache[norm["id"]] = norm
                    tracks.append(norm)
            if tracks:
                return tracks
        except Exception:
            pass
        return await self.get_personalized_new_songs(limit=15)

    async def get_similar_songs(self, song_id: str) -> list[dict[str, Any]]:
        sid = str(song_id or "").strip()
        if not sid:
            return []

        num_id = ""
        if sid.isdigit():
            num_id = sid
        else:
            cached = self._track_detail_cache.get(sid)
            if cached and str(cached.get("song_id") or "").isdigit():
                num_id = str(cached["song_id"])
            else:
                details = await self.get_song_detail([sid])
                if details and str(details[0].get("song_id") or "").isdigit():
                    num_id = str(details[0]["song_id"])

        if not num_id.isdigit():
            return []

        try:
            res = await self.musicu_post(
                {
                    "simi": {
                        "module": "music.recommend.TrackRelationServer",
                        "method": "GetSimilarSongs",
                        "param": {"songid": int(num_id)},
                    }
                }
            )
            vec = ((res.get("simi") or {}).get("data") or {}).get("vecSong") or []
            tracks: list[dict[str, Any]] = []
            for item in vec:
                if not isinstance(item, dict):
                    continue
                tr = item.get("track") or item
                if isinstance(tr, dict) and (tr.get("mid") or tr.get("id")):
                    norm = normalize_qq_track(tr, source="simi")
                    self._track_detail_cache[norm["id"]] = norm
                    tracks.append(norm)
            return tracks
        except Exception:
            return []

    async def get_personalized_new_songs(self, limit: int = 20) -> list[dict[str, Any]]:
        tracks: list[dict[str, Any]] = []
        try:
            res = await self.musicu_post(
                {
                    "new_song": {
                        "module": "newsong.NewSongServer",
                        "method": "get_new_song_info",
                        "param": {"type": 5},
                    },
                    "toplist": {
                        "module": "musicToplist.ToplistInfoServer",
                        "method": "GetDetail",
                        "param": {"topId": 26, "offset": 0, "num": max(15, limit)},
                    },
                }
            )
            raw_list = ((res.get("new_song") or {}).get("data") or {}).get("songlist") or []
            if not raw_list:
                raw_list = ((res.get("toplist") or {}).get("data") or {}).get("songInfoList") or []
            for s in raw_list:
                if isinstance(s, dict) and (s.get("mid") or s.get("id")):
                    norm = normalize_qq_track(s, source="recommend")
                    self._track_detail_cache[norm["id"]] = norm
                    tracks.append(norm)
        except Exception:
            pass
        return tracks[:limit]

    async def get_liked_song_ids(self, user_id: str = "") -> set[str]:
        """获取当前 QQ 音乐账号“我喜欢”(dirid=201) 的歌曲 ID 集合（同时收录 songmid 与数字 songId）。"""
        uid = _clean_uin(user_id or self.uin)
        if not self.has_login_cookie or uid == "0":
            return set()
        liked_tid = ""
        try:
            res = await self.musicu_post(
                {
                    "self_pl": {
                        "module": "music.musicasset.PlaylistBaseRead",
                        "method": "GetPlaylistByUin",
                        "param": {"uin": uid},
                    }
                }
            )
            v_pl = ((res.get("self_pl") or {}).get("data") or {}).get("v_playlist") or []
            for pl in v_pl:
                if not isinstance(pl, dict):
                    continue
                if int(pl.get("dirId") or pl.get("dirid") or 0) == 201 or "我喜欢" in str(pl.get("dirName") or ""):
                    tid = str(pl.get("tid") or "").strip()
                    if tid and tid != "0":
                        liked_tid = tid
                        break
        except Exception:
            pass
        if not liked_tid:
            return set()

        ids: set[str] = set()
        try:
            ov = await self.get_playlist_overview(liked_tid)
            for mid in ov.get("track_ids") or []:
                s = str(mid or "").strip()
                if s:
                    ids.add(s)
            for k, trk in (ov.get("initial_tracks") or {}).items():
                if k:
                    ids.add(str(k))
                if isinstance(trk, dict):
                    for field in ("id", "song_mid", "song_id"):
                        val = str(trk.get(field) or "").strip()
                        if val:
                            ids.add(val)
        except Exception:
            pass
        return ids

    async def like_song(self, song_id: str, like: bool = True) -> dict[str, Any]:
        """收藏/取消收藏到 QQ 音乐“我喜欢”(dirid=201)。"""
        if not self.has_login_cookie:
            return {"ok": False, "error": "请先登录 QQ 音乐账号"}
        sid = str(song_id or "").strip()
        num_id = sid if sid.isdigit() else ""
        if not num_id:
            cached = self._track_detail_cache.get(sid)
            if cached and str(cached.get("song_id") or "").isdigit():
                num_id = str(cached["song_id"])
            else:
                details = await self.get_song_detail([sid])
                if details and str(details[0].get("song_id") or "").isdigit():
                    num_id = str(details[0]["song_id"])
        if not num_id.isdigit():
            return {"ok": False, "error": "无法定位该歌曲数字 ID"}

        try:
            res = await self.musicu_post(
                {
                    "like": {
                        "module": "music.musicasset.PlaylistDetailWrite",
                        "method": "AddSonglist" if like else "DelSonglist",
                        "param": {
                            "dirId": 201,
                            "v_songInfo": [{"songType": 0, "songId": int(num_id)}],
                        },
                    }
                }
            )
            code = int((res.get("like") or {}).get("code", -1))
            if code == 0:
                return {"ok": True, "liked": bool(like)}
            return {"ok": False, "error": f"QQ 音乐红心操作返回异常 (code={code})，可检查登录凭证是否过期"}
        except Exception as exc:
            return {"ok": False, "error": f"红心请求失败: {exc}"}

    # ================= 歌词与音频直链（支持自动音质降级 + VIP 试听兜底） =================

    async def _fetch_qrc_lyrics(self, songmid: str, numeric_song_id: int = 0) -> tuple[list[dict[str, Any]], str, str]:
        """调用 music.musichallSong.PlayLyricInfo.GetPlayLyricInfo 拉取 QQ 音乐 QRC 逐字歌词并解密。"""
        param: dict[str, Any] = {
            "songMID": songmid,
            "qrc": 1,
            "trans": 1,
            "roma": 0,
            "crypt": 1,
            "lrc_t": 0,
            "qrc_t": 0,
            "trans_t": 0,
            "roma_t": 0,
        }
        if numeric_song_id > 0:
            param["songID"] = numeric_song_id
        try:
            res = await self.musicu_post(
                {
                    "req_1": {
                        "module": "music.musichallSong.PlayLyricInfo",
                        "method": "GetPlayLyricInfo",
                        "param": param,
                    }
                }
            )
            data = ((res.get("req_1") or {}).get("data")) or {}
            enc_lyric = str(data.get("lyric") or "").strip()
            enc_trans = str(data.get("trans") or "").strip()
            if not enc_lyric:
                return [], "", ""
            dec_qrc = decrypt_qrc_hex(enc_lyric)
            dec_trans = ""
            if enc_trans:
                try:
                    dec_trans = decrypt_qrc_hex(enc_trans)
                except Exception:
                    dec_trans = ""
            lines = parse_qrc_lines(dec_qrc, dec_trans)
            if lines:
                return lines, dec_qrc, dec_trans
        except Exception:
            pass
        return [], "", ""

    async def get_lyrics(self, song_id: str) -> dict[str, Any]:
        sid = str(song_id or "").strip()
        if not sid:
            return {"song_id": sid, "lines": [], "raw_lrc": "", "raw_tlyric": "", "instrumental": False}
        if sid in self._lyric_cache:
            return self._lyric_cache[sid]

        songmid = sid
        numeric_id = int(sid) if sid.isdigit() else 0
        cached = self._track_detail_cache.get(sid)
        if isinstance(cached, dict):
            if cached.get("song_mid"):
                songmid = str(cached["song_mid"])
            raw_num = str(cached.get("song_id") or "").strip()
            if not numeric_id and raw_num.isdigit():
                numeric_id = int(raw_num)
        if sid.isdigit() or not numeric_id:
            try:
                details = await self.get_song_detail([sid])
                if details:
                    if details[0].get("song_mid"):
                        songmid = str(details[0]["song_mid"])
                    raw_num = str(details[0].get("song_id") or "").strip()
                    if not numeric_id and raw_num.isdigit():
                        numeric_id = int(raw_num)
            except Exception:
                pass

        # 优先尝试 QQ 音乐原生 QRC 逐字歌词，失败或无逐字时回退标准逐行 LRC
        lines, raw_qrc, raw_tlyric = await self._fetch_qrc_lyrics(songmid, numeric_song_id=numeric_id)
        raw_lrc = raw_qrc
        if not lines:
            raw_lrc = ""
            raw_tlyric = ""
            try:
                ldata = await self._c_get_json(
                    "https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg",
                    {"songmid": songmid, "format": "json", "nobase64": "1"},
                )
                raw_lrc = str(ldata.get("lyric") or "")
                raw_tlyric = str(ldata.get("trans") or "")
                if raw_lrc and "[" not in raw_lrc and len(raw_lrc) > 20:
                    try:
                        raw_lrc = base64.b64decode(raw_lrc).decode("utf-8", errors="ignore")
                    except Exception:
                        pass
                if raw_tlyric and "[" not in raw_tlyric and len(raw_tlyric) > 20:
                    try:
                        raw_tlyric = base64.b64decode(raw_tlyric).decode("utf-8", errors="ignore")
                    except Exception:
                        pass
                raw_lrc = html.unescape(raw_lrc)
                raw_tlyric = html.unescape(raw_tlyric)
            except Exception:
                pass
            lines = parse_lrc_lines(raw_lrc, raw_tlyric)

        # 过滤 QQ 音乐纯音乐提示语
        instrumental = False
        if not lines or (len(lines) <= 2 and any("纯音乐" in (x.get("text") or "") for x in lines)):
            instrumental = True
        payload = {
            "song_id": sid,
            "lines": lines,
            "raw_lrc": raw_lrc,
            "raw_tlyric": raw_tlyric,
            "instrumental": instrumental,
        }
        if len(self._lyric_cache) > 120:
            self._lyric_cache.clear()
        self._lyric_cache[sid] = payload
        return payload

    async def _resolve_mids(self, song_id: str) -> tuple[str, str]:
        sid = str(song_id or "").strip()
        cached = self._track_detail_cache.get(sid)
        if cached and cached.get("song_mid"):
            smid = str(cached["song_mid"])
            mmid = str(cached.get("media_mid") or smid)
            return smid, mmid
        details = await self.get_song_detail([sid])
        if details:
            smid = str(details[0].get("song_mid") or sid)
            mmid = str(details[0].get("media_mid") or smid)
            return smid, mmid
        return sid, sid

    async def _batch_vkey_query(
        self,
        songmid: str,
        filenames: list[str],
    ) -> tuple[str, list[dict[str, Any]], int]:
        """一次 musicu 请求批量探测多个音质文件名的可用直链（节省 RTT）。"""
        count = len(filenames)
        res = await self.musicu_post(
            {
                "req_0": {
                    "module": "music.vkey.GetVkey",
                    "method": "UrlGetVkey",
                    "param": {
                        "guid": self._guid,
                        "songmid": [songmid] * count,
                        "songtype": [0] * count,
                        "filename": filenames,
                        "uin": self.uin,
                        "loginflag": 1,
                        "platform": "20",
                    },
                }
            }
        )
        req0 = res.get("req_0") or {}
        d0 = req0.get("data") or {}
        retcode = int(d0.get("retcode") if d0.get("retcode") is not None else req0.get("code", 0))
        sips = [s for s in (d0.get("sip") or []) if isinstance(s, str) and s.startswith("http")]
        sip = sips[0] if sips else "https://ws.stream.qqmusic.qq.com/"
        return sip, (d0.get("midurlinfo") or []), retcode

    async def get_song_url(
        self,
        song_id: str,
        level: str = "lossless",
        *,
        auto_downgrade: bool = True,
    ) -> dict[str, Any]:
        sid = str(song_id or "").strip()
        if not sid:
            return {"ok": False, "error": "无效歌曲 ID"}

        requested_level = normalize_qq_quality(level, default="lossless")
        cache_key = (sid, requested_level)
        now = time.time()
        cached = self._url_cache.get(cache_key)
        if cached and now - cached[0] < 480:
            return cached[1]

        # 若 musickey 已接近或超过 72 小时有效期，先静默续签一次避免掉成试听片段
        refreshed_cookie = False
        if self.can_refresh_musickey and self.is_musickey_likely_expired():
            rf = await self.refresh_musickey()
            refreshed_cookie = bool(rf.get("ok"))

        songmid, media_mid = await self._resolve_mids(sid)
        chain = QQ_QUALITY_FALLBACK.get(requested_level, ("lossless", "exhigh", "higher", "standard")) if auto_downgrade else (requested_level,)

        # 构造待探测文件名列表（含完整版多音质 + 最后一项 RS02 试听兜底）
        candidates: list[tuple[str, str, str, int, bool]] = []
        seen_fn: set[str] = set()
        for lv in chain:
            spec = QQ_QUALITY_SPECS.get(lv)
            if not spec:
                continue
            prefix, ext, br, out_lv = spec
            fn = f"{prefix}{media_mid}.{ext}"
            if fn not in seen_fn:
                seen_fn.add(fn)
                candidates.append((fn, ext, out_lv, br, False))
            # 当 media_mid 与 songmid 不同且为高/低音质时，补一个 songmid 变体避免错配
            if media_mid != songmid:
                fn2 = f"{prefix}{songmid}.{ext}"
                if fn2 not in seen_fn:
                    seen_fn.add(fn2)
                    candidates.append((fn2, ext, out_lv, br, False))

        # 试听兜底（RS02 + songmid / media_mid）
        for trial_mid in dict.fromkeys([songmid, media_mid]):
            tfn = f"RS02{trial_mid}.mp3"
            if tfn not in seen_fn:
                seen_fn.add(tfn)
                candidates.append((tfn, "mp3", "trial", 128000, True))

        def _pick_from_infos(
            sip_val: str,
            infos_val: list[dict[str, Any]],
        ) -> tuple[str, str, str, int, bool, bool]:
            """返回 (url, ext, level, br, is_trial, has_auth_denied)。"""
            p_url = ""
            p_ext = "mp3"
            p_level = requested_level
            p_br = 0
            p_trial = False
            auth_denied = False

            info_by_fn = {str(m.get("filename") or ""): m for m in infos_val if isinstance(m, dict)}
            t_fallback: tuple[str, str, str, int] | None = None

            for idx, (fn, ext, out_lv, br, is_trial) in enumerate(candidates):
                m = info_by_fn.get(fn) or (infos_val[idx] if idx < len(infos_val) and isinstance(infos_val[idx], dict) else None)
                if not m:
                    continue
                if not is_trial and int(m.get("result") or 0) in (104003, 1000):
                    auth_denied = True
                purl = str(m.get("purl") or "").strip()
                if not purl:
                    continue
                full_url = purl if purl.startswith("http") else (sip_val.rstrip("/") + "/" + purl.lstrip("/"))
                if not is_trial:
                    p_url = full_url
                    p_ext = ext
                    p_level = out_lv
                    p_br = br
                    p_trial = False
                    break
                elif t_fallback is None:
                    t_fallback = (full_url, ext, out_lv, br)

            if not p_url and t_fallback:
                p_url, p_ext, p_level, p_br = t_fallback
                p_trial = True
            return p_url, p_ext, p_level, p_br, p_trial, auth_denied

        sip, infos, retcode = await self._batch_vkey_query(songmid, [c[0] for c in candidates])
        picked_url, picked_ext, picked_level, picked_br, picked_trial, auth_denied = _pick_from_infos(sip, infos)

        # 若完整版鉴权失败(104003/1000/104009)或仅落到试听，且持有 refresh_token，自动静默续签 musickey 后重试一次
        if (not picked_url or picked_trial) and not refreshed_cookie and self.can_refresh_musickey and (
            retcode in (1000, 104003, 104009) or auth_denied or picked_trial
        ):
            rf = await self.refresh_musickey(force=True)
            if rf.get("ok"):
                refreshed_cookie = True
                sip2, infos2, _ = await self._batch_vkey_query(songmid, [c[0] for c in candidates])
                u2, e2, l2, b2, t2, _ = _pick_from_infos(sip2, infos2)
                if u2 and (not t2 or not picked_url):
                    picked_url, picked_ext, picked_level, picked_br, picked_trial = u2, e2, l2, b2, t2

        downgraded = bool(picked_url) and (picked_level != requested_level)
        result = {
            "ok": bool(picked_url),
            "song_id": sid,
            "url": picked_url,
            "br": picked_br,
            "type": picked_ext,
            "mime_type": _mime_type_for_audio(picked_ext),
            "requested_level": requested_level,
            "level": picked_level,
            "level_label": QQ_QUALITY_LABELS.get(picked_level, QUALITY_LABELS.get(picked_level, picked_level)),
            "downgraded": downgraded,
            "is_trial": picked_trial,
            "cookie_refreshed": refreshed_cookie,
            "platform": "qq",
        }
        if not picked_url:
            result["error"] = "QQ 音乐暂未返回可用音源（该曲可能需要绿钻会员或重新更新 QQ 音乐登录 Cookie）"
        else:
            if len(self._url_cache) > 200:
                self._url_cache.clear()
            self._url_cache[cache_key] = (now, result)
        return result
