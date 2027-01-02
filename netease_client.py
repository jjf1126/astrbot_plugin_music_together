"""网易云音乐异步客户端（weapi / eapi 加密 + 扫码登录 + 歌单/日推/私人漫游/相似推荐/歌词/音频流）。"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import time
from typing import Any

import aiohttp
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

try:
    import qrcode
except ImportError:  # pragma: no cover
    qrcode = None

# 网易云标准 WEAPI / EAPI 常量
WEAPI_PRESET_KEY = b"0CoJUm6Qyw8W8jud"
WEAPI_IV = b"0102030405060708"
WEAPI_MODULUS = int(
    "00e0b509f6259df8642dbc35662901477df22677ec152b5ff68ace615bb7b725"
    "152b3ab17a876aea8a5aa76d2e417629ec4ee341f56135fccf695280104e0312"
    "ecbda92557c93870114af6c9d05c4f7f0c3685b7a46bee255932575cce10b424"
    "d813cfe4875d3e82047b97ddef52741d546b8e289dc6935b3ece0462db0a22b8e7",
    16,
)
WEAPI_PUBKEY = 0x10001
EAPI_KEY = b"e82ckenh8dichen8"
BASE62 = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)


QUALITY_LEVELS: tuple[str, ...] = (
    "jymaster",
    "sky",
    "jyeffect",
    "hires",
    "lossless",
    "exhigh",
    "higher",
    "standard",
)

QUALITY_LABELS: dict[str, str] = {
    "jymaster": "超清母带",
    "sky": "沉浸环绕声",
    "jyeffect": "高清环绕声",
    "hires": "Hi-Res",
    "lossless": "SQ 无损",
    "exhigh": "极高音质",
    "higher": "较高音质",
    "standard": "标准音质",
    "outer": "标准外链",
}

QUALITY_FALLBACK_CHAIN: dict[str, tuple[str, ...]] = {
    "jymaster": ("jymaster", "hires", "lossless", "exhigh", "higher", "standard"),
    "sky": ("sky", "lossless", "exhigh", "higher", "standard"),
    "jyeffect": ("jyeffect", "lossless", "exhigh", "higher", "standard"),
    "hires": ("hires", "lossless", "exhigh", "higher", "standard"),
    "lossless": ("lossless", "exhigh", "higher", "standard"),
    "exhigh": ("exhigh", "higher", "standard"),
    "higher": ("higher", "standard"),
    "standard": ("standard",),
}

_LOSSLESS_LIKE_LEVELS = {"jymaster", "sky", "jyeffect", "hires", "lossless"}


def normalize_quality_level(level: str | None, default: str = "lossless") -> str:
    val = str(level or "").strip().lower()
    if val in QUALITY_FALLBACK_CHAIN:
        return val
    return default


def _encode_type_for_level(level: str) -> str:
    return "flac" if level in _LOSSLESS_LIKE_LEVELS else "mp3"


def _mime_type_for_audio(audio_type: str, fallback: str = "audio/mpeg") -> str:
    ext = str(audio_type or "").strip().lower().lstrip(".")
    mapping = {
        "flac": "audio/flac",
        "mp3": "audio/mpeg",
        "m4a": "audio/mp4",
        "aac": "audio/aac",
        "ogg": "audio/ogg",
        "wav": "audio/wav",
    }
    return mapping.get(ext, fallback)


def _aes_cbc_b64(text: str, key: bytes) -> str:
    cipher = AES.new(key, AES.MODE_CBC, WEAPI_IV)
    encrypted = cipher.encrypt(pad(text.encode("utf-8"), 16))
    return base64.b64encode(encrypted).decode("ascii")


def _rsa_encrypt(text: str) -> str:
    reversed_bytes = text[::-1].encode("utf-8")
    rs = pow(int.from_bytes(reversed_bytes, "big"), WEAPI_PUBKEY, WEAPI_MODULUS)
    return format(rs, "x").zfill(256)


def weapi_encrypt(payload: dict[str, Any]) -> dict[str, str]:
    text = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    secret_key = "".join(BASE62[b % 62] for b in os.urandom(16))
    first = _aes_cbc_b64(text, WEAPI_PRESET_KEY)
    params = _aes_cbc_b64(first, secret_key.encode("ascii"))
    enc_sec_key = _rsa_encrypt(secret_key)
    return {"params": params, "encSecKey": enc_sec_key}


def eapi_encrypt(url_path: str, payload: dict[str, Any]) -> dict[str, str]:
    text = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    message = f"nobody{url_path}use{text}md5forencrypt"
    digest = hashlib.md5(message.encode("utf-8")).hexdigest()
    data = f"{url_path}-36cd479b6b5-{text}-36cd479b6b5-{digest}"
    cipher = AES.new(EAPI_KEY, AES.MODE_ECB)
    encrypted = cipher.encrypt(pad(data.encode("utf-8"), 16))
    return {"params": encrypted.hex().upper()}


def parse_cookie_str(raw: str) -> dict[str, str]:
    result: dict[str, str] = {}
    text = str(raw or "").strip()
    if text.lower().startswith("cookie:"):
        text = text[7:].strip()
    if not text:
        return result
    if text.startswith(("{", "[")):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                for k, v in obj.items():
                    if isinstance(k, str) and not isinstance(v, (dict, list)):
                        result[k.strip()] = str(v).strip()
                return result
            if isinstance(obj, list):
                for item in obj:
                    if isinstance(item, dict) and item.get("name"):
                        result[str(item["name"]).strip()] = str(item.get("value", "")).strip()
                return result
        except Exception:
            pass
    for seg in re.split(r"[;\r\n]+", text):
        seg = seg.strip()
        if "=" not in seg:
            continue
        k, v = seg.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k:
            result[k] = v
    return result


def serialize_cookie_dict(cookies: dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookies.items() if k and v is not None)


def parse_yrc_lines(raw_yrc: str, raw_tlyric: str = "") -> list[dict[str, Any]]:
    """解析网易云 YRC 逐字歌词，返回带精确 end_ms 与 words 的时间轴行列表。"""
    if not raw_yrc or not raw_yrc.strip():
        return []
    line_re = re.compile(r"^\[(\d+),(\d+)\](.*)$")
    word_re = re.compile(r"\((\d+),(\d+),\d+\)([^(]*)")

    # 复用 LRC 翻译匹配
    t_lines = parse_lrc_lines(raw_tlyric) if raw_tlyric else []
    trans_map = {item["time_ms"]: item["text"] for item in t_lines}
    trans_times = sorted(trans_map.keys())

    def _find_trans(t_ms: int) -> str:
        if t_ms in trans_map:
            return trans_map[t_ms]
        best = ""
        best_diff = 400
        for tt in trans_times:
            diff = abs(tt - t_ms)
            if diff <= best_diff:
                best_diff = diff
                best = trans_map[tt]
            elif tt > t_ms + best_diff:
                break
        return best

    lines: list[dict[str, Any]] = []
    for raw_line in raw_yrc.splitlines():
        s = raw_line.strip()
        if not s or s.startswith("{"):
            continue
        m = line_re.match(s)
        if not m:
            continue
        start_ms = int(m.group(1))
        dur_ms = int(m.group(2))
        body = m.group(3)
        end_ms = start_ms + max(0, dur_ms)

        words: list[dict[str, Any]] = []
        text_parts: list[str] = []
        for wm in word_re.finditer(body):
            w_start = int(wm.group(1))
            w_dur = int(wm.group(2))
            w_txt = wm.group(3)
            if not w_txt:
                continue
            text_parts.append(w_txt)
            w_end = w_start + max(1, w_dur)
            words.append(
                {
                    "start_ms": w_start,
                    "end_ms": w_end,
                    "start_sec": round(w_start / 1000.0, 3),
                    "end_sec": round(w_end / 1000.0, 3),
                    "text": w_txt,
                }
            )
        full_text = "".join(text_parts).strip()
        if not full_text:
            continue
        if words:
            last_w_end = max(w["end_ms"] for w in words)
            if last_w_end > end_ms:
                end_ms = last_w_end
        ttext = _find_trans(start_ms)
        if ttext == full_text:
            ttext = ""
        row: dict[str, Any] = {
            "time_ms": start_ms,
            "time_sec": round(start_ms / 1000.0, 3),
            "text": full_text,
            "ttext": ttext,
        }
        if end_ms > start_ms:
            row["end_ms"] = end_ms
            row["end_sec"] = round(end_ms / 1000.0, 3)
        if len(words) >= 2:
            # 清理异常首字把整段前奏/间奏都包进自身时长的情况（例如赵雷《画》中 (154420,39560,0)我(193980,360,0)没）
            first_w = words[0]
            second_w = words[1]
            if (first_w["end_ms"] - first_w["start_ms"]) > 5000 and second_w["start_ms"] > first_w["start_ms"] + 4000:
                fixed_start = max(first_w["start_ms"], second_w["start_ms"] - 650)
                first_w["start_ms"] = fixed_start
                first_w["start_sec"] = round(fixed_start / 1000.0, 3)
                if start_ms < fixed_start - 3000:
                    start_ms = fixed_start
            row["words"] = words
        row["time_ms"] = start_ms
        row["time_sec"] = round(start_ms / 1000.0, 3)
        lines.append(row)
    lines.sort(key=lambda x: x["time_ms"])
    return lines


def parse_lrc_lines(raw_lrc: str, raw_tlyric: str = "") -> list[dict[str, Any]]:
    """解析 LRC 时间轴歌词与中文翻译，返回按时间升序排列的列表。

    保留原 LRC 中空行时间戳作为上一句歌词的精确结束时间（end_ms / end_sec），
    避免间奏或尾奏留白把上一句的进度染色无限拉长。
    """
    ts_re = re.compile(r"\[(\d{1,3}):(\d{2})(?:\.(\d{1,3}))?\]")

    def _extract(raw: str) -> tuple[dict[int, str], list[int]]:
        mapping: dict[int, str] = {}
        blank_marks: list[int] = []
        if not raw:
            return mapping, blank_marks
        for line in raw.splitlines():
            matches = list(ts_re.finditer(line))
            if not matches:
                continue
            body = ts_re.sub("", line).strip()
            for m in matches:
                mins = int(m.group(1))
                secs = int(m.group(2))
                frac = m.group(3) or "0"
                if len(frac) == 1:
                    ms = int(frac) * 100
                elif len(frac) == 2:
                    ms = int(frac) * 10
                else:
                    ms = int(frac[:3])
                total_ms = (mins * 60 + secs) * 1000 + ms
                if body:
                    mapping[total_ms] = body
                else:
                    blank_marks.append(total_ms)
        return mapping, sorted(set(blank_marks))

    main_map, blank_marks = _extract(raw_lrc)
    trans_map, _ = _extract(raw_tlyric)
    trans_times = sorted(trans_map.keys())

    def _find_trans(t_ms: int) -> str:
        if t_ms in trans_map:
            return trans_map[t_ms]
        best = ""
        best_diff = 350
        for tt in trans_times:
            diff = abs(tt - t_ms)
            if diff <= best_diff:
                best_diff = diff
                best = trans_map[tt]
            elif tt > t_ms + best_diff:
                break
        return best

    sorted_times = sorted(main_map.keys())
    lines: list[dict[str, Any]] = []
    for idx_t, t_ms in enumerate(sorted_times):
        text = main_map[t_ms]
        ttext = _find_trans(t_ms)
        if ttext == text:
            ttext = ""
        row: dict[str, Any] = {
            "time_ms": t_ms,
            "time_sec": round(t_ms / 1000.0, 3),
            "text": text,
            "ttext": ttext,
        }
        next_t_ms = sorted_times[idx_t + 1] if idx_t + 1 < len(sorted_times) else None
        # 若本句之后、下一句之前存在空时间戳行，则将其作为本句的显式结束时间
        for bm in blank_marks:
            if bm > t_ms + 300 and (next_t_ms is None or bm < next_t_ms):
                row["end_ms"] = bm
                row["end_sec"] = round(bm / 1000.0, 3)
                break
        lines.append(row)
    return lines


def normalize_track(raw: dict[str, Any], source: str = "search") -> dict[str, Any]:
    """将网易云多种接口返回的单曲结构统一为标准曲目字典。"""
    song_id = str(raw.get("id") or "").strip()
    name = str(raw.get("name") or "").strip() or "未知曲目"
    aliases = raw.get("alia") or raw.get("alias") or []
    alias = str(aliases[0]).strip() if aliases else ""
    artists_raw = raw.get("ar") or raw.get("artists") or []
    artists = [str(a.get("name") or "").strip() for a in artists_raw if isinstance(a, dict) and a.get("name")]
    artist_str = " / ".join(artists) if artists else "未知歌手"
    album_raw = raw.get("al") or raw.get("album") or {}
    album_name = str(album_raw.get("name") or "").strip()
    cover = str(album_raw.get("picUrl") or raw.get("cover") or "").strip()
    if cover.startswith("http://"):
        cover = "https://" + cover[7:]
    duration_ms = int(raw.get("dt") or raw.get("duration") or 0)
    fee = int(raw.get("fee") or 0)
    return {
        "id": song_id,
        "name": name,
        "alias": alias,
        "artist": artist_str,
        "album": album_name,
        "cover": cover,
        "duration_ms": duration_ms,
        "duration_sec": round(duration_ms / 1000.0, 2) if duration_ms else 0.0,
        "fee": fee,
        "vip": fee == 1,
        "source": source,
    }


def make_qr_data_url(content: str) -> str:
    if qrcode is None:
        return ""
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=2,
    )
    qr.add_data(content)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#111827", back_color="#ffffff")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{b64}"


class NeteaseClient:
    """网易云音乐异步 API 封装。"""

    def __init__(self, cookie: str = "") -> None:
        self.cookies: dict[str, str] = parse_cookie_str(cookie)
        self._session: aiohttp.ClientSession | None = None
        self._lyric_cache: dict[str, dict[str, Any]] = {}
        self._url_cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
        self._playlist_meta_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._track_detail_cache: dict[str, dict[str, Any]] = {}

    def set_cookie(self, raw_cookie: str) -> str:
        self.cookies = parse_cookie_str(raw_cookie)
        self._url_cache.clear()
        return self.cookie_string

    def merge_cookie_headers(self, set_cookie_headers: list[str]) -> bool:
        changed = False
        for header in set_cookie_headers:
            first_part = header.split(";", 1)[0].strip()
            if "=" not in first_part:
                continue
            k, v = first_part.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k and v and self.cookies.get(k) != v:
                self.cookies[k] = v
                changed = True
        return changed

    @property
    def cookie_string(self) -> str:
        return serialize_cookie_dict(self.cookies)

    @property
    def has_login_cookie(self) -> bool:
        return bool(self.cookies.get("MUSIC_U"))

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=20)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    def _build_headers(self, *, mobile: bool = False, extra_cookies: dict[str, str] | None = None) -> dict[str, str]:
        merged = dict(self.cookies)
        merged.setdefault("os", "pc")
        merged.setdefault("appver", "3.0.18.203152")
        if extra_cookies:
            merged.update(extra_cookies)
        headers = {
            "User-Agent": DEFAULT_UA,
            "Referer": "https://music.163.com/",
            "Origin": "https://music.163.com",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        if mobile:
            headers["User-Agent"] = (
                "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"
            )
        ck = serialize_cookie_dict(merged)
        if ck:
            headers["Cookie"] = ck
        return headers

    async def weapi_post(
        self,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        capture_cookies: bool = False,
        extra_cookies: dict[str, str] | None = None,
    ) -> tuple[dict[str, Any], list[str]]:
        session = await self._get_session()
        data = dict(payload or {})
        csrf = self.cookies.get("__csrf", "")
        data.setdefault("csrf_token", csrf)
        url = f"https://music.163.com/weapi/{path.lstrip('/')}"
        if csrf:
            url = f"{url}?csrf_token={csrf}"
        encrypted = weapi_encrypt(data)
        headers = self._build_headers(extra_cookies=extra_cookies)
        async with session.post(url, data=encrypted, headers=headers) as resp:
            text = await resp.text(errors="ignore")
            set_cookies = resp.headers.getall("Set-Cookie", []) if capture_cookies else []
            try:
                parsed = json.loads(text)
            except Exception:
                parsed = {"code": resp.status, "raw": text[:300]}
            return parsed, set_cookies

    async def eapi_post(
        self,
        api_path: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        session = await self._get_session()
        data = dict(payload or {})
        header_obj = {
            "osver": "14.2",
            "deviceId": self.cookies.get("sDeviceId", "astrbot-music-together"),
            "appver": "8.9.70",
            "versioncode": "140",
            "mobilename": "",
            "buildver": str(int(time.time())),
            "resolution": "1920x1080",
            "__csrf": self.cookies.get("__csrf", ""),
            "os": "pc",
            "channel": "",
            "requestId": f"{int(time.time() * 1000)}_{os.urandom(2).hex()}",
        }
        if self.cookies.get("MUSIC_U"):
            header_obj["MUSIC_U"] = self.cookies["MUSIC_U"]
        data["header"] = json.dumps(header_obj, separators=(",", ":"))
        eapi_url = f"https://interface3.music.163.com/eapi/{api_path.lstrip('/').removeprefix('api/')}"
        norm_path = api_path if api_path.startswith("/") else f"/{api_path}"
        encrypted = eapi_encrypt(norm_path, data)
        headers = self._build_headers()
        async with session.post(eapi_url, data=encrypted, headers=headers) as resp:
            text = await resp.text(errors="ignore")
            try:
                return json.loads(text)
            except Exception:
                return {"code": resp.status, "raw": text[:300]}

    # ================= 登录与账号信息 =================

    async def qr_create(self) -> dict[str, Any]:
        res, _ = await self.weapi_post("login/qrcode/unikey", {"type": 1})
        key = str(res.get("unikey") or "").strip()
        if not key:
            return {"ok": False, "error": f"获取二维码 key 失败: {res}"}
        qr_url = f"https://music.163.com/login?codekey={key}"
        return {
            "ok": True,
            "key": key,
            "qr_url": qr_url,
            "qr_image": make_qr_data_url(qr_url),
        }

    async def qr_check(self, key: str) -> dict[str, Any]:
        res, set_cookies = await self.weapi_post(
            "login/qrcode/client/login",
            {"type": 1, "key": key},
            capture_cookies=True,
        )
        code = int(res.get("code") or 0)
        cookie_updated = False
        if code == 803 and set_cookies:
            cookie_updated = self.merge_cookie_headers(set_cookies)
            self._url_cache.clear()
        status_map = {
            800: "二维码已过期，请刷新",
            801: "等待扫码中",
            802: "已扫码，请在网易云 App 确认登录",
            803: "登录成功",
        }
        return {
            "ok": code in (801, 802, 803),
            "code": code,
            "message": status_map.get(code, str(res.get("message") or f"状态码 {code}")),
            "cookie_updated": cookie_updated,
            "logged_in": code == 803,
        }

    async def get_account_status(self) -> dict[str, Any]:
        if not self.has_login_cookie:
            return {"logged_in": False, "profile": None}
        res, _ = await self.weapi_post("w/nuser/account/get", {})
        profile = res.get("profile")
        account = res.get("account") or {}
        if not isinstance(profile, dict) or not profile.get("userId"):
            return {"logged_in": False, "profile": None}
        avatar = str(profile.get("avatarUrl") or "")
        if avatar.startswith("http://"):
            avatar = "https://" + avatar[7:]
        return {
            "logged_in": True,
            "profile": {
                "user_id": str(profile.get("userId")),
                "nickname": str(profile.get("nickname") or ""),
                "avatar": avatar,
                "vip_type": int(profile.get("vipType") or account.get("vipType") or 0),
                "signature": str(profile.get("signature") or ""),
            },
        }

    # ================= 搜索、歌单、推荐 =================

    async def search_songs(self, keyword: str, limit: int = 20, offset: int = 0) -> list[dict[str, Any]]:
        kw = str(keyword or "").strip()
        if not kw:
            return []
        res, _ = await self.weapi_post(
            "cloudsearch/get/web",
            {
                "s": kw,
                "type": 1,
                "limit": max(1, min(50, int(limit))),
                "offset": max(0, int(offset)),
                "total": True,
            },
        )
        result_obj = res.get("result") if isinstance(res, dict) else None
        songs = (result_obj.get("songs") if isinstance(result_obj, dict) else None) or []
        if not songs:
            # 备用公开接口（eapi 与 api/cloudsearch/pc）
            try:
                eapi_res = await self.eapi_post(
                    "/api/cloudsearch/pc",
                    {"s": kw, "type": 1, "limit": max(1, min(50, int(limit))), "offset": max(0, int(offset)), "total": True},
                )
                er = eapi_res.get("result") if isinstance(eapi_res, dict) else None
                songs = (er.get("songs") if isinstance(er, dict) else None) or []
            except Exception:
                songs = []
        if not songs:
            session = await self._get_session()
            async with session.get(
                "https://music.163.com/api/cloudsearch/pc",
                params={"s": kw, "type": 1, "limit": limit, "offset": offset},
                headers={"User-Agent": DEFAULT_UA, "Referer": "https://music.163.com/"},
            ) as resp:
                if resp.status == 200:
                    data = json.loads(await resp.text(errors="ignore"))
                    dr = data.get("result") if isinstance(data, dict) else None
                    songs = (dr.get("songs") if isinstance(dr, dict) else None) or []
        return [normalize_track(s, source="search") for s in songs if isinstance(s, dict) and s.get("id")]

    async def get_song_detail(self, song_ids: list[str]) -> list[dict[str, Any]]:
        clean_ids = [str(x).strip() for x in song_ids if str(x).strip().isdigit()]
        if not clean_ids:
            return []
        missing = [sid for sid in dict.fromkeys(clean_ids) if sid not in self._track_detail_cache]
        for start in range(0, len(missing), 200):
            chunk = missing[start : start + 200]
            res, _ = await self.weapi_post(
                "v3/song/detail",
                {"c": json.dumps([{"id": int(sid)} for sid in chunk], separators=(",", ":"))},
            )
            songs = res.get("songs") or []
            for s in songs:
                if isinstance(s, dict) and s.get("id"):
                    norm = normalize_track(s, source="detail")
                    self._track_detail_cache[norm["id"]] = norm
            if len(self._track_detail_cache) > 8000:
                # 简单淘汰最旧的缓存，避免长期驻留内存无限增长
                for old_key in list(self._track_detail_cache.keys())[:2000]:
                    self._track_detail_cache.pop(old_key, None)

        ordered: list[dict[str, Any]] = []
        for sid in clean_ids:
            item = self._track_detail_cache.get(sid)
            if item:
                ordered.append(dict(item))
        return ordered

    async def get_user_playlists(self, user_id: str, limit: int = 50) -> list[dict[str, Any]]:
        uid = str(user_id or "").strip()
        if not uid.isdigit():
            return []
        res, _ = await self.weapi_post(
            "user/playlist",
            {"uid": int(uid), "limit": limit, "offset": 0, "includeVideo": False},
        )
        items = res.get("playlist") or []
        playlists: list[dict[str, Any]] = []
        for pl in items:
            if not isinstance(pl, dict) or not pl.get("id"):
                continue
            cover = str(pl.get("coverImgUrl") or "")
            if cover.startswith("http://"):
                cover = "https://" + cover[7:]
            creator = pl.get("creator") or {}
            playlists.append(
                {
                    "id": str(pl.get("id")),
                    "name": str(pl.get("name") or "未命名歌单"),
                    "cover": cover,
                    "track_count": int(pl.get("trackCount") or 0),
                    "creator": str(creator.get("nickname") or ""),
                    "mine": str(creator.get("userId") or "") == uid,
                    "special_type": int(pl.get("specialType") or 0),
                }
            )
        return playlists

    async def get_playlist_overview(self, playlist_id: str, *, force_refresh: bool = False) -> dict[str, Any]:
        """拉取歌单元信息 + 全部 track_ids（不截断），并缓存已有详情，支持超大歌单秒开。"""
        pid = str(playlist_id or "").strip()
        if not pid.isdigit():
            return {"playlist": None, "track_ids": [], "initial_tracks": {}}

        cached = self._playlist_meta_cache.get(pid)
        if not force_refresh and cached and (time.time() - cached[0]) < 300:
            return cached[1]

        res, _ = await self.weapi_post(
            "v6/playlist/detail",
            {"id": int(pid), "n": 1000, "s": 0},
        )
        pl = res.get("playlist") or {}
        tracks_raw = pl.get("tracks") or []
        initial_tracks: dict[str, dict[str, Any]] = {}
        for t in tracks_raw:
            if isinstance(t, dict) and t.get("id"):
                norm = normalize_track(t, source="playlist")
                initial_tracks[norm["id"]] = norm
                self._track_detail_cache[norm["id"]] = norm

        track_ids = [
            str(item.get("id"))
            for item in (pl.get("trackIds") or [])
            if isinstance(item, dict) and item.get("id")
        ]
        if not track_ids and initial_tracks:
            track_ids = list(initial_tracks.keys())

        cover = str(pl.get("coverImgUrl") or "")
        if cover.startswith("http://"):
            cover = "https://" + cover[7:]

        total_count = len(track_ids) or int(pl.get("trackCount") or len(initial_tracks))
        overview = {
            "playlist": {
                "id": str(pl.get("id") or pid),
                "name": str(pl.get("name") or "歌单"),
                "cover": cover,
                "track_count": total_count,
                "description": str(pl.get("description") or ""),
            },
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
        """分页读取歌单轻信息（歌名/歌手/专辑/封面/时长）；all_tracks=True 时可拉全整张歌单。"""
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

        missing_ids = [
            sid for sid in target_ids
            if sid not in initial_tracks and sid not in self._track_detail_cache
        ]
        if missing_ids:
            await self.get_song_detail(missing_ids)

        tracks: list[dict[str, Any]] = []
        for sid in target_ids:
            item = initial_tracks.get(sid) or self._track_detail_cache.get(sid)
            if item:
                t = dict(item)
                t["source"] = "playlist"
                tracks.append(t)

        has_more = (off + len(target_ids)) < total
        return {
            "playlist": pl_meta,
            "tracks": tracks,
            "total": total,
            "offset": off,
            "limit": eff_limit,
            "has_more": has_more,
        }

    async def get_daily_recommend(self) -> list[dict[str, Any]]:
        if not self.has_login_cookie:
            return await self.get_personalized_new_songs(limit=25)
        res, _ = await self.weapi_post("v3/discovery/recommend/songs", {})
        daily = ((res.get("data") or {}).get("dailySongs")) or []
        if daily:
            tracks: list[dict[str, Any]] = []
            for item in daily:
                if not isinstance(item, dict):
                    continue
                t = normalize_track(item, source="daily")
                reason = str(item.get("reason") or "").strip()
                if reason:
                    t["reason"] = reason
                tracks.append(t)
            return tracks
        return await self.get_personalized_new_songs(limit=25)

    async def get_personal_fm(self) -> list[dict[str, Any]]:
        if self.has_login_cookie:
            res, _ = await self.weapi_post("v1/radio/get", {})
            data = res.get("data") or []
            if isinstance(data, list) and data:
                return [normalize_track(s, source="fm") for s in data if isinstance(s, dict) and s.get("id")]
        return await self.get_personalized_new_songs(limit=12)

    async def get_similar_songs(self, song_id: str) -> list[dict[str, Any]]:
        sid = str(song_id or "").strip()
        if not sid.isdigit():
            return []
        res, _ = await self.weapi_post("v1/discovery/simiSong", {"songid": int(sid), "limit": 15, "offset": 0})
        songs = res.get("songs") or []
        return [normalize_track(s, source="simi") for s in songs if isinstance(s, dict) and s.get("id")]

    async def get_personalized_new_songs(self, limit: int = 20) -> list[dict[str, Any]]:
        res, _ = await self.weapi_post("personalized/newsong", {"type": "recommend", "limit": limit, "areaId": 0})
        items = res.get("result") or []
        tracks: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            song = item.get("song") or item
            if isinstance(song, dict) and song.get("id"):
                tracks.append(normalize_track(song, source="recommend"))
        return tracks

    async def get_recommend_playlists(self, limit: int = 12) -> list[dict[str, Any]]:
        res, _ = await self.weapi_post("personalized/playlist", {"limit": limit, "total": True, "n": 1000})
        items = res.get("result") or []
        out: list[dict[str, Any]] = []
        for pl in items:
            if not isinstance(pl, dict) or not pl.get("id"):
                continue
            cover = str(pl.get("picUrl") or pl.get("coverImgUrl") or "")
            if cover.startswith("http://"):
                cover = "https://" + cover[7:]
            out.append(
                {
                    "id": str(pl.get("id")),
                    "name": str(pl.get("name") or ""),
                    "cover": cover,
                    "track_count": int(pl.get("trackCount") or 0),
                    "play_count": int(pl.get("playCount") or 0),
                }
            )
        return out

    async def get_liked_song_ids(self, user_id: str) -> set[str]:
        """获取当前网易云账号的“我喜欢的音乐”曲目 ID 集合。"""
        uid = str(user_id or "").strip()
        if not self.has_login_cookie or not uid.isdigit():
            return set()
        try:
            res, _ = await self.weapi_post("song/like/get", {"uid": int(uid)})
            ids = res.get("ids") or []
            if ids:
                return {str(x) for x in ids if x is not None}
        except Exception:
            pass
        # 回退：从用户歌单中定位 specialType=5 的“我喜欢的音乐”歌单
        try:
            pls = await self.get_user_playlists(uid, limit=20)
            like_pl = next((p for p in pls if int(p.get("special_type") or 0) == 5), None)
            if like_pl and like_pl.get("id"):
                ov = await self.get_playlist_overview(str(like_pl["id"]))
                tids = ov.get("track_ids") or []
                return {str(x) for x in tids if x}
        except Exception:
            pass
        return set()

    async def like_song(self, song_id: str, like: bool = True) -> dict[str, Any]:
        sid = str(song_id or "").strip()
        if not self.has_login_cookie or not sid.isdigit():
            return {"ok": False, "error": "需要先登录网易云账号"}
        res, _ = await self.weapi_post("radio/like", {"trackId": int(sid), "like": bool(like), "alg": "itembased", "time": 25})
        ok = int(res.get("code") or 0) == 200
        return {"ok": ok, "code": res.get("code"), "liked": bool(like)}

    # ================= 歌词与播放音频流 =================

    async def get_lyrics(self, song_id: str) -> dict[str, Any]:
        sid = str(song_id or "").strip()
        if not sid.isdigit():
            return {"song_id": sid, "lines": [], "raw_lrc": "", "raw_tlyric": ""}
        if sid in self._lyric_cache:
            return self._lyric_cache[sid]
        res: dict[str, Any] = {}
        try:
            res = await self.eapi_post(
                "/api/song/lyric/v1",
                {"id": int(sid), "cp": False, "tv": 0, "lv": 0, "rv": 0, "kv": 0, "yv": 0, "ytv": 0, "yrv": 0},
            )
        except Exception:
            res = {}
        if not res or (not (res.get("yrc") or {}).get("lyric") and not (res.get("lrc") or {}).get("lyric")):
            res, _ = await self.weapi_post(
                "song/lyric/new",
                {"id": int(sid), "cp": False, "tv": 0, "lv": 0, "rv": 0, "kv": 0, "yv": 0, "ytv": 0, "yrv": 0},
            )
        if not res or (not (res.get("lrc") or {}).get("lyric") and not (res.get("yrc") or {}).get("lyric")):
            res, _ = await self.weapi_post(
                "song/lyric",
                {"id": int(sid), "lv": -1, "kv": -1, "tv": -1, "rv": -1},
            )
        raw_lrc = str((res.get("lrc") or {}).get("lyric") or "")
        raw_tlyric = str((res.get("tlyric") or {}).get("lyric") or "")
        raw_yrc = str((res.get("yrc") or {}).get("lyric") or "")
        raw_ytlrc = str((res.get("ytlrc") or {}).get("lyric") or "")
        lines = parse_yrc_lines(raw_yrc, raw_ytlrc or raw_tlyric) if raw_yrc else []
        if not lines:
            lines = parse_lrc_lines(raw_lrc, raw_tlyric)
        payload = {
            "song_id": sid,
            "lines": lines,
            "raw_lrc": raw_lrc,
            "raw_tlyric": raw_tlyric,
            "instrumental": bool(res.get("nolyric")) or (not lines and not raw_lrc.strip() and not raw_yrc.strip()),
        }
        if len(self._lyric_cache) > 120:
            self._lyric_cache.clear()
        self._lyric_cache[sid] = payload
        return payload

    async def _request_song_url_once(self, sid: str, level: str) -> dict[str, Any] | None:
        encode_type = _encode_type_for_level(level)

        # 优先使用 eapi v1 接口，可携带登录态获取 VIP / 无损 / Hi-Res 完整音质
        try:
            eapi_res = await self.eapi_post(
                "/api/song/enhance/player/url/v1",
                {"ids": f"[{sid}]", "level": level, "encodeType": encode_type},
            )
            data_list = eapi_res.get("data") or []
            if data_list and isinstance(data_list[0], dict) and data_list[0].get("url"):
                item = data_list[0]
                return {
                    "url": str(item.get("url") or ""),
                    "br": int(item.get("br") or 0),
                    "type": str(item.get("type") or encode_type).lower(),
                    "level": str(item.get("level") or level).lower(),
                    "is_trial": bool(item.get("freeTrialInfo")),
                }
        except Exception:
            pass

        # 次选 weapi player/url/v1
        try:
            w_res, _ = await self.weapi_post(
                "song/enhance/player/url/v1",
                {"ids": [int(sid)], "level": level, "encodeType": encode_type},
            )
            data_list = w_res.get("data") or []
            if data_list and isinstance(data_list[0], dict) and data_list[0].get("url"):
                item = data_list[0]
                return {
                    "url": str(item.get("url") or ""),
                    "br": int(item.get("br") or 0),
                    "type": str(item.get("type") or encode_type).lower(),
                    "level": str(item.get("level") or level).lower(),
                    "is_trial": bool(item.get("freeTrialInfo")),
                }
        except Exception:
            pass

        return None

    async def get_song_url(
        self,
        song_id: str,
        level: str = "lossless",
        *,
        auto_downgrade: bool = True,
    ) -> dict[str, Any]:
        sid = str(song_id or "").strip()
        if not sid.isdigit():
            return {"ok": False, "error": "无效歌曲 ID"}

        requested_level = normalize_quality_level(level, default="lossless")
        cache_key = (sid, requested_level)
        now = time.time()
        cached = self._url_cache.get(cache_key)
        if cached and now - cached[0] < 480:
            return cached[1]

        chain = QUALITY_FALLBACK_CHAIN.get(requested_level, (requested_level,)) if auto_downgrade else (requested_level,)

        best_candidate: dict[str, Any] | None = None
        fallback_trial: dict[str, Any] | None = None

        for idx, lv in enumerate(chain):
            cand = await self._request_song_url_once(sid, lv)
            if not cand or not cand.get("url"):
                continue

            # 完整版（非试听）直接作为最高可用音质采用；
            # 若高音质返回的是试听片段而低档可能也不给完整版，先记录首条试听兜底，继续往下找是否有完整版
            if not cand.get("is_trial"):
                best_candidate = cand
                break
            if fallback_trial is None:
                fallback_trial = cand
            # 如果第一档返回的是试听片段且已经降到较低档位，通常该曲就是 VIP 试听曲，继续试 exhigh/standard 确认无完整版
            if idx == len(chain) - 1:
                break

        picked = best_candidate or fallback_trial
        url_str = ""
        br = 0
        audio_type = "mp3"
        is_trial = False
        actual_level = requested_level

        if picked:
            url_str = str(picked.get("url") or "")
            br = int(picked.get("br") or 0)
            audio_type = str(picked.get("type") or "mp3").lower()
            actual_level = str(picked.get("level") or requested_level).lower()
            is_trial = bool(picked.get("is_trial", False))

        # 兜底经典外链
        if not url_str:
            url_str = f"https://music.163.com/song/media/outer/url?id={sid}.mp3"
            actual_level = "outer"
            audio_type = "mp3"

        if url_str.startswith("http://"):
            url_str = "https://" + url_str[7:]

        downgraded = actual_level != requested_level and actual_level != "outer"
        result = {
            "ok": bool(url_str),
            "song_id": sid,
            "url": url_str,
            "br": br,
            "type": audio_type,
            "mime_type": _mime_type_for_audio(audio_type),
            "requested_level": requested_level,
            "level": actual_level,
            "level_label": QUALITY_LABELS.get(actual_level, actual_level),
            "downgraded": downgraded,
            "is_trial": is_trial,
        }
        if result["ok"]:
            self._url_cache[cache_key] = (now, result)
        return result
