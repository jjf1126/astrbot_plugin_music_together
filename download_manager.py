"""一起听歌 · 本地已下载曲库管理模块（下载 / 缓存音频与歌词封面 / 按曲目或歌单持久化存储）。"""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import aiohttp

from astrbot.api import logger

_AUDIO_EXT_TO_MIME: dict[str, str] = {
    ".flac": "audio/flac",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".wav": "audio/wav",
    ".opus": "audio/opus",
}

_MIME_TO_EXT: dict[str, str] = {
    "audio/flac": ".flac",
    "audio/x-flac": ".flac",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/aac": ".aac",
    "audio/ogg": ".ogg",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/opus": ".opus",
}


def sanitize_filename(raw: str, fallback: str = "track") -> str:
    text = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", str(raw or "")).strip(" .")
    if len(text) > 120:
        text = text[:120].rstrip(" .")
    return text or fallback


def guess_audio_ext(audio_type: str = "", mime_type: str = "", url: str = "") -> str:
    t = str(audio_type or "").strip().lower().lstrip(".")
    if t and f".{t}" in _AUDIO_EXT_TO_MIME:
        return f".{t}"
    mt = str(mime_type or "").split(";", 1)[0].strip().lower()
    if mt in _MIME_TO_EXT:
        return _MIME_TO_EXT[mt]
    clean_url = str(url or "").split("?", 1)[0].lower()
    for ext in _AUDIO_EXT_TO_MIME:
        if clean_url.endswith(ext):
            return ext
    return ".mp3"


def mime_for_ext(ext: str, fallback: str = "audio/mpeg") -> str:
    return _AUDIO_EXT_TO_MIME.get(str(ext or "").strip().lower(), fallback)


def build_content_disposition(filename: str) -> str:
    safe_ascii = re.sub(r"[^A-Za-z0-9._ -]+", "_", filename).strip() or "audio"
    encoded = quote(filename, safe="")
    return f'attachment; filename="{safe_ascii}"; filename*=UTF-8\'\'{encoded}'


def format_file_size(num_bytes: int) -> str:
    n = max(0, int(num_bytes or 0))
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    if n < 1024 * 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    return f"{n / (1024 * 1024 * 1024):.2f} GB"


class DownloadLibrary:
    """管理服务器本地永久保存的已下载音乐文件、歌词与元数据索引。"""

    def __init__(self, data_dir: Path) -> None:
        self.base_dir = Path(data_dir) / "downloads"
        self.audio_dir = self.base_dir / "audio"
        self.lyrics_dir = self.base_dir / "lyrics"
        self.index_file = self.base_dir / "index.json"
        self.audio_dir.mkdir(parents=True, exist_ok=True)
        self.lyrics_dir.mkdir(parents=True, exist_ok=True)
        self._entries: dict[str, dict[str, Any]] = {}
        self._inflight: dict[str, asyncio.Task] = {}
        self._load_index()

    @staticmethod
    def make_key(platform: str, song_id: str) -> str:
        p = str(platform or "netease").strip().lower() or "netease"
        s = str(song_id or "").strip()
        return f"{p}:{s}"

    def _safe_stem(self, platform: str, song_id: str) -> str:
        p = re.sub(r"[^a-z0-9_-]+", "", str(platform or "netease").lower()) or "netease"
        s = re.sub(r"[^A-Za-z0-9._-]+", "_", str(song_id or "").strip())
        return f"{p}__{s}"

    def _load_index(self) -> None:
        if not self.index_file.exists():
            self._entries = {}
            return
        try:
            raw = json.loads(self.index_file.read_text(encoding="utf-8"))
            items = raw.get("items") if isinstance(raw, dict) else raw
            loaded: dict[str, dict[str, Any]] = {}
            if isinstance(items, dict):
                iter_rows = list(items.values())
            elif isinstance(items, list):
                iter_rows = items
            else:
                iter_rows = []
            for row in iter_rows:
                if not isinstance(row, dict):
                    continue
                plat = str(row.get("platform") or "").strip().lower()
                sid = str(row.get("id") or "").strip()
                fname = str(row.get("audio_file") or "").strip()
                if not plat or not sid or not fname:
                    continue
                audio_path = self.audio_dir / fname
                if not audio_path.exists() or not audio_path.is_file():
                    continue
                key = self.make_key(plat, sid)
                row_copy = dict(row)
                row_copy["key"] = key
                row_copy["file_size"] = int(audio_path.stat().st_size)
                row_copy["file_size_text"] = format_file_size(row_copy["file_size"])
                loaded[key] = row_copy
            self._entries = loaded
        except Exception as exc:
            logger.warning(f"[MusicTogether] 读取已下载曲库索引失败: {exc}")
            self._entries = {}

    def _save_index(self) -> None:
        try:
            self.base_dir.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": 1,
                "updated_at": time.time(),
                "items": list(self._entries.values()),
            }
            tmp_file = self.index_file.with_suffix(".json.tmp")
            tmp_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp_file.replace(self.index_file)
        except Exception as exc:
            logger.debug(f"[MusicTogether] 保存已下载曲库索引失败: {exc}")

    def get_entry(self, platform: str, song_id: str) -> dict[str, Any] | None:
        key = self.make_key(platform, song_id)
        entry = self._entries.get(key)
        if not entry:
            return None
        audio_path = self.audio_dir / str(entry.get("audio_file") or "")
        if not audio_path.exists() or not audio_path.is_file():
            self._entries.pop(key, None)
            self._save_index()
            return None
        return dict(entry)

    def get_audio_path(self, platform: str, song_id: str) -> tuple[Path, dict[str, Any]] | None:
        entry = self.get_entry(platform, song_id)
        if not entry:
            return None
        p = self.audio_dir / str(entry["audio_file"])
        if not p.exists() or not p.is_file():
            return None
        return p, entry

    def get_lyrics(self, platform: str, song_id: str) -> dict[str, Any] | None:
        entry = self.get_entry(platform, song_id)
        if not entry:
            return None
        lfile = str(entry.get("lyrics_file") or "").strip()
        if not lfile:
            return None
        lp = self.lyrics_dir / lfile
        if not lp.exists() or not lp.is_file():
            return None
        try:
            data = json.loads(lp.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        return None

    def is_downloaded(self, platform: str, song_id: str) -> bool:
        return self.get_entry(platform, song_id) is not None

    def downloaded_keys(self, platform: str | None = None) -> list[str]:
        p_filter = str(platform or "").strip().lower()
        out: list[str] = []
        for key, row in self._entries.items():
            if p_filter and row.get("platform") != p_filter:
                continue
            if (self.audio_dir / str(row.get("audio_file") or "")).exists():
                out.append(key)
        return out

    def list_entries(self, *, platform: str | None = None, query: str = "") -> list[dict[str, Any]]:
        p_filter = str(platform or "").strip().lower()
        q = str(query or "").strip().lower()
        rows: list[dict[str, Any]] = []
        dirty = False
        for key, row in list(self._entries.items()):
            audio_path = self.audio_dir / str(row.get("audio_file") or "")
            if not audio_path.exists() or not audio_path.is_file():
                self._entries.pop(key, None)
                dirty = True
                continue
            if p_filter and p_filter != "all" and row.get("platform") != p_filter:
                continue
            if q:
                hay = f"{row.get('name', '')} {row.get('artist', '')} {row.get('album', '')}".lower()
                if q not in hay:
                    continue
            item = dict(row)
            sz = int(audio_path.stat().st_size)
            item["file_size"] = sz
            item["file_size_text"] = format_file_size(sz)
            item["downloaded"] = True
            rows.append(item)
        if dirty:
            self._save_index()
        rows.sort(key=lambda x: float(x.get("downloaded_at") or 0.0), reverse=True)
        return rows

    def stats(self, *, platform: str | None = None) -> dict[str, Any]:
        items = self.list_entries(platform=platform)
        total_bytes = sum(int(x.get("file_size") or 0) for x in items)
        return {
            "count": len(items),
            "total_bytes": total_bytes,
            "total_size_text": format_file_size(total_bytes),
        }

    def delete_entry(self, platform: str, song_id: str) -> dict[str, Any]:
        key = self.make_key(platform, song_id)
        entry = self._entries.pop(key, None)
        if not entry:
            return {"ok": False, "error": "本地未找到这首已下载曲目"}
        audio_file = str(entry.get("audio_file") or "").strip()
        if audio_file:
            ap = self.audio_dir / audio_file
            try:
                if ap.exists():
                    ap.unlink()
            except Exception:
                pass
        lyrics_file = str(entry.get("lyrics_file") or "").strip()
        if lyrics_file:
            lp = self.lyrics_dir / lyrics_file
            try:
                if lp.exists():
                    lp.unlink()
            except Exception:
                pass
        self._save_index()
        return {"ok": True, "deleted": entry}

    def make_download_filename(self, entry: dict[str, Any]) -> str:
        name = sanitize_filename(str(entry.get("name") or entry.get("id") or "song"))
        artist = sanitize_filename(str(entry.get("artist") or ""), fallback="")
        ext = str(entry.get("ext") or ".mp3")
        if not ext.startswith("."):
            ext = "." + ext
        if artist and artist != "未知歌手":
            return f"{name} - {artist}{ext}"
        return f"{name}{ext}"

    def to_track_dict(self, entry: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": str(entry.get("id") or ""),
            "platform": str(entry.get("platform") or "netease"),
            "name": str(entry.get("name") or "未知曲目"),
            "artist": str(entry.get("artist") or "未知歌手"),
            "album": str(entry.get("album") or ""),
            "cover": str(entry.get("cover") or ""),
            "duration_ms": int(entry.get("duration_ms") or round(float(entry.get("duration_sec") or 0.0) * 1000)),
            "duration_sec": float(entry.get("duration_sec") or 0.0),
            "fee": int(entry.get("fee") or 0),
            "vip": bool(entry.get("vip", False)),
            "song_mid": str(entry.get("song_mid") or ""),
            "media_mid": str(entry.get("media_mid") or ""),
            "source": "downloaded",
            "downloaded": True,
            "download_key": str(entry.get("key") or self.make_key(entry.get("platform", "netease"), entry.get("id", ""))),
            "quality_label": str(entry.get("level_label") or ""),
            "file_size_text": str(entry.get("file_size_text") or ""),
        }

    async def save_track_from_source(
        self,
        *,
        platform: str,
        track: dict[str, Any],
        stream_info: dict[str, Any],
        lyrics: dict[str, Any] | None = None,
        referer: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        plat = str(platform or track.get("platform") or "netease").strip().lower() or "netease"
        sid = str(track.get("id") or "").strip()
        if not sid:
            return {"ok": False, "error": "曲目缺少有效 ID"}

        key = self.make_key(plat, sid)
        if not force:
            existing = self.get_entry(plat, sid)
            if existing:
                return {"ok": True, "already_exists": True, "entry": existing}

        if key in self._inflight and not self._inflight[key].done():
            return await self._inflight[key]

        async def _run() -> dict[str, Any]:
            self.audio_dir.mkdir(parents=True, exist_ok=True)
            self.lyrics_dir.mkdir(parents=True, exist_ok=True)

            local_src = str(stream_info.get("local_path") or "").strip()
            audio_url = str(stream_info.get("url") or "").strip()
            audio_type = str(stream_info.get("type") or "").strip()
            mime_type = str(stream_info.get("mime_type") or "").strip()

            stem = self._safe_stem(plat, sid)
            ext = guess_audio_ext(audio_type=audio_type, mime_type=mime_type, url=local_src or audio_url)
            target_name = f"{stem}{ext}"
            target_path = self.audio_dir / target_name
            tmp_path = self.audio_dir / f"{stem}.downloading"

            # 清理同曲旧扩展名文件（例如从 mp3 升级重新下载为 flac）
            old_entry = self._entries.get(key)
            old_audio_file = str((old_entry or {}).get("audio_file") or "")

            try:
                if local_src and Path(local_src).exists() and Path(local_src).is_file():
                    src_p = Path(local_src)
                    if src_p.suffix.lower() in _AUDIO_EXT_TO_MIME:
                        ext = src_p.suffix.lower()
                        target_name = f"{stem}{ext}"
                        target_path = self.audio_dir / target_name
                    await asyncio.to_thread(shutil.copy2, str(src_p), str(tmp_path))
                    mime_type = mime_type or mime_for_ext(ext)
                elif audio_url and not audio_url.startswith("file://"):
                    headers = {
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/128.0.0.0 Safari/537.36",
                    }
                    if referer:
                        headers["Referer"] = referer
                    timeout = aiohttp.ClientTimeout(total=300, sock_connect=20, sock_read=45)
                    async with aiohttp.ClientSession(timeout=timeout) as session:
                        async with session.get(audio_url, headers=headers, allow_redirects=True) as resp:
                            if resp.status >= 400:
                                return {"ok": False, "error": f"音频下载失败（HTTP {resp.status}）"}
                            raw_ctype = (resp.headers.get("Content-Type") or "").strip()
                            if "text/html" in raw_ctype.lower():
                                return {"ok": False, "error": "上游返回受限页面，无法下载完整音频"}
                            if raw_ctype and not raw_ctype.lower().startswith("application/octet-stream"):
                                mime_type = raw_ctype.split(";", 1)[0].strip()
                            ext = guess_audio_ext(audio_type=audio_type, mime_type=mime_type, url=str(resp.url))
                            target_name = f"{stem}{ext}"
                            target_path = self.audio_dir / target_name
                            written = 0
                            with tmp_path.open("wb") as fp:
                                async for chunk in resp.content.iter_chunked(65536):
                                    if chunk:
                                        fp.write(chunk)
                                        written += len(chunk)
                            if written < 1024:
                                tmp_path.unlink(missing_ok=True)
                                return {"ok": False, "error": "下载到的音频文件为空或过小"}
                else:
                    return {"ok": False, "error": str(stream_info.get("error") or "无法获取该歌曲音频地址")}

                tmp_path.replace(target_path)
                if old_audio_file and old_audio_file != target_name:
                    (self.audio_dir / old_audio_file).unlink(missing_ok=True)
            except Exception as exc:
                tmp_path.unlink(missing_ok=True)
                return {"ok": False, "error": f"下载音频异常: {exc}"}

            lyrics_file = ""
            if isinstance(lyrics, dict) and (lyrics.get("lines") or lyrics.get("instrumental")):
                lyrics_file = f"{stem}.json"
                try:
                    (self.lyrics_dir / lyrics_file).write_text(
                        json.dumps(lyrics, ensure_ascii=False),
                        encoding="utf-8",
                    )
                except Exception:
                    lyrics_file = ""

            size_bytes = int(target_path.stat().st_size)
            final_mime = mime_type or mime_for_ext(ext)
            entry = {
                "key": key,
                "id": sid,
                "platform": plat,
                "name": str(track.get("name") or f"曲目 #{sid}"),
                "artist": str(track.get("artist") or "未知歌手"),
                "album": str(track.get("album") or ""),
                "cover": str(track.get("cover") or ""),
                "duration_ms": int(track.get("duration_ms") or round(float(track.get("duration_sec") or 0.0) * 1000)),
                "duration_sec": float(track.get("duration_sec") or 0.0),
                "fee": int(track.get("fee") or 0),
                "vip": bool(track.get("vip", False)),
                "song_mid": str(track.get("song_mid") or ""),
                "media_mid": str(track.get("media_mid") or ""),
                "audio_file": target_name,
                "lyrics_file": lyrics_file,
                "ext": ext,
                "type": ext.lstrip("."),
                "mime_type": final_mime,
                "level": str(stream_info.get("level") or ""),
                "level_label": str(stream_info.get("level_label") or ""),
                "br": int(stream_info.get("br") or 0),
                "is_trial": bool(stream_info.get("is_trial", False)),
                "file_size": size_bytes,
                "file_size_text": format_file_size(size_bytes),
                "downloaded_at": round(time.time(), 3),
            }
            self._entries[key] = entry
            self._save_index()
            return {"ok": True, "already_exists": False, "entry": dict(entry)}

        task = asyncio.create_task(_run())
        self._inflight[key] = task
        try:
            return await task
        finally:
            if self._inflight.get(key) is task:
                self._inflight.pop(key, None)
