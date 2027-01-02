"""Apple Music 异步客户端 + 本地原生 Wrapper 守护管理 + ALAC/AAC 流解密 + 纯 Python Widevine 兜底。

支持两种完整播放模式（按登录状态自动选择，无需手工切换）：
1. 原生无损模式（Apple Wrapper，可选）：
   - 在 chroot 沙箱内运行原生 arm64 wrapper（无需外置 Docker）
   - 支持网页表单输入 Apple ID + 密码与 6 位 2FA 双重验证码（仅走本地内存/文件，不回显密码）
   - 登录成功后自动保存会话并读取 STOREFRONT_ID / MUSIC_TOKEN，守护进程常驻监听本地解密端口与 m3u8 端口
   - 播放时按目标音质选择最高可用 ALAC 音轨（Hi-Res 24bit/192kHz、24bit/96kHz、16bit/48kHz、16bit/44.1kHz）或回退 AAC，流式通过本地解密端口还原为标准无加密 m4a，再用 ffmpeg 封装 faststart 或无损转封装给网页浏览器直接播放（兼容 Chrome/Safari/Firefox/Edge）
2. 跨平台零依赖网页 Token 模式（media-user-token + 纯 Python Widevine L3）：
   - 适用于 x86_64 / arm64 / Windows / macOS / Docker 等任意服务器，无需 Apple Wrapper 即可开箱即用
   - 仅需粘贴 music.apple.com 的 media-user-token，即可同步个人资料库、歌单、歌词、红心，并通过 Apple webPlayback + Widevine L3 解密完整 256kbps AAC 曲目
   - 若两者均未登录，亦可回退试听 Apple Music 官方预览流
"""
from __future__ import annotations

import asyncio
import base64
import html
import json
import os
import random
import re
import shutil
import socket
import struct
import subprocess
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import aiohttp

from astrbot.api import logger

from .apple_widevine import (
    APPLE_BROWSER_UA,
    APPLE_WEB_PLAYBACK_URL,
    APPLE_WEB_SONG_FLAVOR,
    APPLE_WIDEVINE_KEY_SYSTEM,
    APPLE_WIDEVINE_LICENSE_URL,
    WidevineL3CDM,
    build_widevine_pssh_from_key_id,
    decrypt_cenc_fmp4,
    parse_widevine_media_playlist,
)
from .netease_client import DEFAULT_UA, _mime_type_for_audio

APPLE_API_HOST = "https://amp-api.music.apple.com"
APPLE_WEB_ORIGIN = "https://music.apple.com"
APPLE_ITUNES_UA = (
    "iTunes/12.11.3 (Windows; Microsoft Windows 10 x64 Professional Edition "
    "(Build 19041); x64) AppleWebKit/7611.1022.4001.1 (dt:2)"
)
APPLE_PREFETCH_KEY = "skd://itunes.apple.com/P000000000/s1/e1"
APPLE_PREFETCH_TRACK_ID = "0"

APPLE_QUALITY_OPTIONS: tuple[tuple[str, str], ...] = (
    ("hires", "高解析度无损 · 24bit/192kHz"),
    ("lossless", "无损 · 24bit/48kHz"),
    ("exhigh", "高质量 · AAC 256kbps"),
)

APPLE_QUALITY_LABELS: dict[str, str] = {
    "hires": "高解析度无损",
    "lossless": "无损 ALAC",
    "exhigh": "高质量 AAC",
    "standard": "高质量 AAC",
    "trial": "预览试听",
}

_APPLE_QUALITY_ALIAS: dict[str, str] = {
    "jymaster": "hires",
    "master": "hires",
    "sky": "hires",
    "atmos_2": "hires",
    "atmos_51": "hires",
    "jyeffect": "hires",
    "hires": "hires",
    "hi-res": "hires",
    "alac_hires": "hires",
    "lossless": "lossless",
    "alac": "lossless",
    "sq": "lossless",
    "flac": "lossless",
    "exhigh": "exhigh",
    "hq": "exhigh",
    "aac": "exhigh",
    "higher": "exhigh",
    "standard": "exhigh",
    "trial": "exhigh",
    "preview": "exhigh",
}

_TOKEN_RE = re.compile(rb"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{20,}")
_INDEX_JS_RE = re.compile(rb"/assets/index(?:-legacy)?[~\-][A-Za-z0-9_\-]+\.js")
_SKD_RE = re.compile(r'"(skd?://[^"]*)"')


_APPLE_STOREFRONT_NUMERIC_MAP: dict[str, str] = {
    "143441": "us",
    "143442": "fr",
    "143443": "de",
    "143444": "gb",
    "143445": "at",
    "143446": "be",
    "143447": "fi",
    "143448": "gr",
    "143449": "ie",
    "143450": "it",
    "143451": "lu",
    "143452": "nl",
    "143453": "pt",
    "143454": "es",
    "143455": "ca",
    "143456": "se",
    "143457": "no",
    "143458": "dk",
    "143459": "ch",
    "143460": "au",
    "143461": "nz",
    "143462": "jp",
    "143463": "hk",
    "143464": "sg",
    "143465": "cn",
    "143466": "kr",
    "143467": "in",
    "143468": "mx",
    "143469": "ru",
    "143470": "tw",
    "143471": "vn",
    "143472": "za",
    "143473": "my",
    "143474": "ph",
    "143475": "th",
    "143476": "id",
    "143477": "pk",
    "143478": "pl",
    "143479": "sa",
    "143480": "tr",
    "143481": "ae",
    "143503": "br",
    "143505": "ar",
}


def normalize_apple_storefront(raw: str | None) -> str:
    """将 Apple Wrapper 写入的数字区服 ID（如 143480-2,31）或两位国别码统一规范为小写两位代码。"""
    text = str(raw or "").strip().lower()
    if not text:
        return ""
    if re.fullmatch(r"[a-z]{2}", text):
        return text
    m_num = re.match(r"^(\d{6})\b", text)
    if m_num:
        return _APPLE_STOREFRONT_NUMERIC_MAP.get(m_num.group(1), "")
    return ""


def normalize_apple_quality(level: str | None, default: str = "lossless") -> str:
    val = str(level or "").strip().lower()
    if val in _APPLE_QUALITY_ALIAS:
        return _APPLE_QUALITY_ALIAS[val]
    return default


def _format_artwork_url(raw_url: str, size: int = 500) -> str:
    url = str(raw_url or "").strip()
    if not url:
        return ""
    return url.replace("{w}", str(size)).replace("{h}", str(size)).replace("{f}", "jpg")


def _parse_ttml_time_to_ms(raw: str) -> int:
    text = str(raw or "").strip()
    if not text:
        return 0
    if text.endswith("ms"):
        try:
            return int(float(text[:-2]))
        except ValueError:
            return 0
    if text.endswith("s"):
        try:
            return int(round(float(text[:-1]) * 1000))
        except ValueError:
            return 0
    parts = text.split(":")
    try:
        if len(parts) == 3:
            h, m, s = int(parts[0]), int(parts[1]), float(parts[2])
            return int(round((h * 3600 + m * 60 + s) * 1000))
        if len(parts) == 2:
            m, s = int(parts[0]), float(parts[1])
            return int(round((m * 60 + s) * 1000))
        return int(round(float(parts[0]) * 1000))
    except ValueError:
        return 0


def parse_ttml_lyrics(ttml_xml: str) -> list[dict[str, Any]]:
    """将 Apple Music TTML 歌词（支持逐行与逐字 span 拼接）解析为标准时间轴行列表。

    同时保留每行的精确结束时间（end_ms / end_sec）与逐字时间片段（words），
    让前端与桌面悬浮歌词在间奏、尾奏或长停顿处能够准确贴合实际唱词进度。
    """
    xml_text = str(ttml_xml or "").strip()
    if not xml_text:
        return []
    try:
        root = ET.fromstring(xml_text)
    except Exception:
        return []

    lines: list[dict[str, Any]] = []
    for elem in root.iter():
        tag = elem.tag.split("}")[-1].lower()
        if tag != "p":
            continue
        begin = elem.attrib.get("begin") or ""
        end_attr = elem.attrib.get("end") or ""
        t_ms = _parse_ttml_time_to_ms(begin)
        end_ms = _parse_ttml_time_to_ms(end_attr) if end_attr else 0

        # 提取主歌词与可能的嵌套翻译/背景和声，并收集逐字 span 时间片
        parts: list[str] = []
        trans_parts: list[str] = []
        word_spans: list[dict[str, Any]] = []

        def _append_part(raw_piece: str, w_begin: int | None = None, w_end: int | None = None) -> None:
            if not raw_piece:
                return
            parts.append(raw_piece)
            if w_begin is not None:
                clean_w = html.unescape(raw_piece)
                if clean_w.strip():
                    we = w_end if (w_end is not None and w_end > w_begin) else w_begin
                    word_spans.append(
                        {
                            "start_ms": w_begin,
                            "end_ms": we,
                            "start_sec": round(w_begin / 1000.0, 3),
                            "end_sec": round(we / 1000.0, 3),
                            "text": clean_w,
                        }
                    )

        if elem.text and elem.text.strip():
            _append_part(elem.text)
        for child in elem:
            ctag = child.tag.split("}")[-1].lower()
            role = ""
            for ak, av in child.attrib.items():
                if ak.endswith("role"):
                    role = str(av or "").strip().lower()
            ctext = "".join(child.itertext())
            if role in ("x-translation", "translation"):
                if ctext.strip():
                    trans_parts.append(ctext.strip())
            elif ctag == "span" and role == "x-bg":
                bg_txt = ctext.strip()
                if bg_txt:
                    _append_part(f" {bg_txt}")
            else:
                if ctext:
                    cb = child.attrib.get("begin") or ""
                    ce = child.attrib.get("end") or ""
                    if cb:
                        wb = _parse_ttml_time_to_ms(cb)
                        we = _parse_ttml_time_to_ms(ce) if ce else wb
                        _append_part(ctext, wb, we)
                    else:
                        _append_part(ctext)
            if child.tail:
                _append_part(child.tail)

        main_text = re.sub(r"\s+", " ", "".join(parts)).strip()
        trans_text = re.sub(r"\s+", " ", " ".join(trans_parts)).strip()
        if not main_text:
            continue

        if word_spans:
            last_w_end = max(w["end_ms"] for w in word_spans)
            if end_ms <= t_ms and last_w_end > t_ms:
                end_ms = last_w_end

        row: dict[str, Any] = {
            "time_ms": t_ms,
            "time_sec": round(t_ms / 1000.0, 3),
            "text": html.unescape(main_text),
            "ttext": html.unescape(trans_text),
        }
        if end_ms > t_ms:
            row["end_ms"] = end_ms
            row["end_sec"] = round(end_ms / 1000.0, 3)
        if len(word_spans) >= 2:
            # 清理相邻未标 end_ms 的词段
            for idx_w, w in enumerate(word_spans):
                if w["end_ms"] <= w["start_ms"]:
                    if idx_w + 1 < len(word_spans) and word_spans[idx_w + 1]["start_ms"] > w["start_ms"]:
                        w["end_ms"] = word_spans[idx_w + 1]["start_ms"]
                    elif end_ms > w["start_ms"]:
                        w["end_ms"] = end_ms
                    else:
                        w["end_ms"] = w["start_ms"] + 250
                    w["end_sec"] = round(w["end_ms"] / 1000.0, 3)
            row["words"] = word_spans
        lines.append(row)
    lines.sort(key=lambda x: x["time_ms"])
    return lines


def normalize_apple_track(raw: dict[str, Any], *, source: str = "", storefront: str = "cn") -> dict[str, Any]:
    """将 Apple Music Catalog / Library 歌曲对象标准化为统一曲目结构。"""
    attrs = raw.get("attributes") if isinstance(raw.get("attributes"), dict) else raw
    play_params = attrs.get("playParams") if isinstance(attrs.get("playParams"), dict) else {}
    catalog_id = str(play_params.get("catalogId") or "").strip()
    raw_id = str(raw.get("id") or play_params.get("id") or "").strip()
    track_id = catalog_id or raw_id

    name = html.unescape(str(attrs.get("name") or raw.get("name") or "未知歌曲").strip())
    artist = html.unescape(str(attrs.get("artistName") or raw.get("artist") or "未知歌手").strip())
    album = html.unescape(str(attrs.get("albumName") or raw.get("album") or "").strip())

    artwork = attrs.get("artwork") if isinstance(attrs.get("artwork"), dict) else {}
    cover = _format_artwork_url(str(artwork.get("url") or raw.get("cover") or ""), size=500)

    duration_ms = int(attrs.get("durationInMillis") or raw.get("duration_ms") or 0)
    previews = attrs.get("previews") if isinstance(attrs.get("previews"), list) else []
    preview_url = ""
    if previews and isinstance(previews[0], dict):
        preview_url = str(previews[0].get("url") or "").strip()

    audio_traits = [str(x) for x in (attrs.get("audioTraits") or []) if x]
    has_hires = "hi-res-lossless" in audio_traits
    has_lossless = "lossless" in audio_traits or has_hires

    return {
        "id": track_id,
        "catalog_id": catalog_id or track_id,
        "library_id": raw_id if raw_id != track_id else "",
        "platform": "apple",
        "storefront": storefront,
        "name": name,
        "artist": artist,
        "album": album,
        "cover": cover,
        "duration_ms": duration_ms,
        "duration_sec": round(duration_ms / 1000.0, 2) if duration_ms else 0.0,
        "preview_url": preview_url,
        "audio_traits": audio_traits,
        "has_lossless": has_lossless,
        "has_hires": has_hires,
        "fee": 1,
        "vip": True,
        "source": source,
    }


# ==================== ISO BMFF (M4S -> ALAC M4A) 解析与原地解密写回 ====================

@dataclass
class _BoxLoc:
    offset: int
    size: int
    box_type: bytes
    header_size: int

    @property
    def payload_offset(self) -> int:
        return self.offset + self.header_size

    @property
    def end_offset(self) -> int:
        return self.offset + self.size


@dataclass
class _EncryptedSample:
    data: bytes
    desc_index: int
    duration: int = 0


def _iter_boxes(buf: bytes | bytearray, start: int = 0, end: int | None = None):
    if end is None:
        end = len(buf)
    cursor = start
    while cursor + 8 <= end:
        (size_field,) = struct.unpack_from(">I", buf, cursor)
        btype = bytes(buf[cursor + 4 : cursor + 8])
        if size_field == 1:
            if cursor + 16 > end:
                return
            (size_field,) = struct.unpack_from(">Q", buf, cursor + 8)
            hdr_size = 16
        elif size_field == 0:
            yield _BoxLoc(cursor, end - cursor, btype, 8)
            return
        else:
            hdr_size = 8
        if size_field < hdr_size or cursor + size_field > end:
            return
        yield _BoxLoc(cursor, size_field, btype, hdr_size)
        cursor += size_field


def _container_child_range(box: _BoxLoc) -> tuple[int, int]:
    start = box.payload_offset
    if box.box_type == b"stsd":
        start += 8  # version/flags + entry_count
    return start, box.end_offset


def _find_path_all(buf: bytes | bytearray, path: list[bytes], start: int = 0, end: int | None = None) -> list[_BoxLoc]:
    if end is None:
        end = len(buf)
    if not path:
        return []
    target = path[0]
    rest = path[1:]
    out: list[_BoxLoc] = []
    for box in _iter_boxes(buf, start, end):
        if box.box_type != target:
            continue
        if not rest:
            out.append(box)
        else:
            cs, ce = _container_child_range(box)
            out.extend(_find_path_all(buf, rest, cs, ce))
    return out


def _find_path_first(buf: bytes | bytearray, path: list[bytes], start: int = 0, end: int | None = None) -> _BoxLoc | None:
    res = _find_path_all(buf, path, start, end)
    return res[0] if res else None


def _parse_trex(buf: bytes, box: _BoxLoc) -> dict[str, int]:
    p = box.payload_offset + 4
    tid, dsd, dur, sz, flg = struct.unpack_from(">IIIII", buf, p)
    return {
        "track_id": tid,
        "default_sample_description_index": dsd,
        "default_sample_duration": dur,
        "default_sample_size": sz,
        "default_sample_flags": flg,
    }


def _parse_tfhd(buf: bytes, box: _BoxLoc) -> dict[str, int | None]:
    (flags_word,) = struct.unpack_from(">I", buf, box.payload_offset)
    flags = flags_word & 0x00FFFFFF
    cur = box.payload_offset + 4
    (track_id,) = struct.unpack_from(">I", buf, cur)
    cur += 4
    base_data_offset = None
    if flags & 0x000001:
        (base_data_offset,) = struct.unpack_from(">Q", buf, cur)
        cur += 8
    sd_index = None
    if flags & 0x000002:
        (sd_index,) = struct.unpack_from(">I", buf, cur)
        cur += 4
    default_dur = None
    if flags & 0x000008:
        (default_dur,) = struct.unpack_from(">I", buf, cur)
        cur += 4
    default_size = None
    if flags & 0x000010:
        (default_size,) = struct.unpack_from(">I", buf, cur)
        cur += 4
    default_flags = None
    if flags & 0x000020:
        (default_flags,) = struct.unpack_from(">I", buf, cur)
        cur += 4
    return {
        "flags": flags,
        "track_id": track_id,
        "base_data_offset": base_data_offset,
        "sample_description_index": sd_index,
        "default_sample_duration": default_dur,
        "default_sample_size": default_size,
        "default_sample_flags": default_flags,
    }


def _parse_trun(buf: bytes, box: _BoxLoc) -> tuple[int, list[tuple[int | None, int | None]]]:
    (flags_word,) = struct.unpack_from(">I", buf, box.payload_offset)
    flags = flags_word & 0x00FFFFFF
    cur = box.payload_offset + 4
    (sample_count,) = struct.unpack_from(">I", buf, cur)
    cur += 4
    if flags & 0x000001:  # data_offset
        cur += 4
    if flags & 0x000004:  # first_sample_flags
        cur += 4
    entries: list[tuple[int | None, int | None]] = []
    for _ in range(sample_count):
        dur = None
        sz = None
        if flags & 0x000100:
            (dur,) = struct.unpack_from(">I", buf, cur)
            cur += 4
        if flags & 0x000200:
            (sz,) = struct.unpack_from(">I", buf, cur)
            cur += 4
        if flags & 0x000400:
            cur += 4
        if flags & 0x000800:
            cur += 4
        entries.append((sz, dur))
    return flags, entries


def _extract_encrypted_samples(raw_m4s: bytes) -> list[_EncryptedSample]:
    trex_box = _find_path_first(raw_m4s, [b"moov", b"mvex", b"trex"])
    trex = _parse_trex(raw_m4s, trex_box) if trex_box else None
    samples: list[_EncryptedSample] = []

    top_boxes = list(_iter_boxes(raw_m4s))
    for i, box in enumerate(top_boxes):
        if box.box_type != b"moof":
            continue
        next_box = top_boxes[i + 1] if (i + 1) < len(top_boxes) else None
        if next_box is None or next_box.box_type != b"mdat":
            continue

        tfhd_box = _find_path_first(raw_m4s, [b"traf", b"tfhd"], box.payload_offset, box.end_offset)
        tfhd = _parse_tfhd(raw_m4s, tfhd_box) if tfhd_box else {}
        sd_idx = tfhd.get("sample_description_index")
        if sd_idx is None and trex:
            sd_idx = trex.get("default_sample_description_index")
        desc_index = max(0, int(sd_idx) - 1) if sd_idx and int(sd_idx) > 0 else 0

        mdat_cursor = next_box.payload_offset
        for trun_box in _find_path_all(raw_m4s, [b"traf", b"trun"], box.payload_offset, box.end_offset):
            _flags, entries = _parse_trun(raw_m4s, trun_box)
            for entry_size, entry_dur in entries:
                sz = entry_size
                if sz is None:
                    sz = tfhd.get("default_sample_size") or (trex.get("default_sample_size") if trex else 0) or 0
                dur = entry_dur
                if dur is None:
                    dur = tfhd.get("default_sample_duration") or (trex.get("default_sample_duration") if trex else 0) or 0
                if sz <= 0 or mdat_cursor + sz > next_box.end_offset:
                    raise ValueError(f"M4S sample 越界: size={sz}, cursor={mdat_cursor}, end={next_box.end_offset}")
                samples.append(_EncryptedSample(data=raw_m4s[mdat_cursor : mdat_cursor + sz], desc_index=desc_index, duration=int(dur)))
                mdat_cursor += sz
    return samples


def _patch_decrypted_m4s(raw_m4s: bytes, decrypted_samples: list[bytes], codec_fourcc: bytes = b"alac") -> bytes:
    """将解密后的 sample 原地写回 fragmented MP4，剥离 sinf、重命名 enca -> alac/mp4a，并中和 senc/saiz/saio。"""
    output = bytearray(raw_m4s)
    pt_iter = iter(decrypted_samples)
    snapshot = bytes(output)

    trex_box = _find_path_first(snapshot, [b"moov", b"mvex", b"trex"])
    trex = _parse_trex(snapshot, trex_box) if trex_box else None

    top_boxes = list(_iter_boxes(snapshot))
    for i, box in enumerate(top_boxes):
        if box.box_type != b"moof":
            continue
        next_box = top_boxes[i + 1] if (i + 1) < len(top_boxes) else None
        if next_box is None or next_box.box_type != b"mdat":
            continue
        tfhd_box = _find_path_first(snapshot, [b"traf", b"tfhd"], box.payload_offset, box.end_offset)
        tfhd = _parse_tfhd(snapshot, tfhd_box) if tfhd_box else {}
        mdat_cursor = next_box.payload_offset
        for trun_box in _find_path_all(snapshot, [b"traf", b"trun"], box.payload_offset, box.end_offset):
            _flags, entries = _parse_trun(snapshot, trun_box)
            for entry_size, _dur in entries:
                sz = entry_size
                if sz is None:
                    sz = tfhd.get("default_sample_size") or (trex.get("default_sample_size") if trex else 0) or 0
                plain = next(pt_iter)
                if len(plain) != sz:
                    raise ValueError(f"解密后 sample 长度不一致: expected={sz}, got={len(plain)}")
                output[mdat_cursor : mdat_cursor + sz] = plain
                mdat_cursor += sz

    # 修补 moov.trak.mdia.minf.stbl.stsd 中的 enca
    stsd_path = [b"moov", b"trak", b"mdia", b"minf", b"stbl", b"stsd"]
    ancestors: list[_BoxLoc] = []
    cs, ce = 0, len(output)
    for t in stsd_path:
        found = None
        for cand in _iter_boxes(output, cs, ce):
            if cand.box_type == t:
                found = cand
                break
        if found is None:
            raise ValueError(f"M4S 缺少 {t!r} box")
        ancestors.append(found)
        cs, ce = _container_child_range(found)

    stsd_box = ancestors[-1]
    entry_cursor = stsd_box.payload_offset + 8
    end_of_stsd = stsd_box.end_offset
    total_sinf_removed = 0
    patched_any = False

    while entry_cursor + 8 <= end_of_stsd:
        (entry_size,) = struct.unpack_from(">I", output, entry_cursor)
        if entry_size < 36 or entry_cursor + entry_size > end_of_stsd:
            break
        entry_type = bytes(output[entry_cursor + 4 : entry_cursor + 8])
        if entry_type != b"enca":
            entry_cursor += entry_size
            continue

        # 自动从 sinf.frma 读取原始编解码四字符码（alac / mp4a / ec-3 等）
        actual_codec = codec_fourcc
        sinf_loc: _BoxLoc | None = None
        for child in _iter_boxes(output, entry_cursor + 36, entry_cursor + entry_size):
            if child.box_type == b"sinf":
                sinf_loc = child
                frma = _find_path_first(output, [b"frma"], child.payload_offset, child.end_offset)
                if frma and frma.end_offset - frma.payload_offset >= 4:
                    fmt = bytes(output[frma.payload_offset : frma.payload_offset + 4])
                    if len(fmt) == 4 and fmt.isascii():
                        actual_codec = fmt
                break

        this_removed = 0
        if sinf_loc is not None:
            this_removed = sinf_loc.size
            del output[sinf_loc.offset : sinf_loc.offset + this_removed]
            struct.pack_into(">I", output, entry_cursor, entry_size - this_removed)
            total_sinf_removed += this_removed
            end_of_stsd -= this_removed

        output[entry_cursor + 4 : entry_cursor + 8] = actual_codec
        patched_any = True
        entry_cursor += entry_size - this_removed

    if not patched_any:
        raise ValueError("M4S stsd 中未找到 enca 加密音轨")

    if total_sinf_removed:
        for parent in ancestors:
            struct.pack_into(">I", output, parent.offset, parent.size - total_sinf_removed)

    # 中和 traf 里的 senc/saiz/saio 加密元数据盒
    enc_types = {b"senc", b"saiz", b"saio"}
    snap2 = bytes(output)
    for moof_box in _iter_boxes(snap2):
        if moof_box.box_type != b"moof":
            continue
        mcs, mce = _container_child_range(moof_box)
        for traf_box in _iter_boxes(snap2, mcs, mce):
            if traf_box.box_type != b"traf":
                continue
            tcs, tce = _container_child_range(traf_box)
            for enc_box in _iter_boxes(snap2, tcs, tce):
                if enc_box.box_type in enc_types:
                    output[enc_box.offset + 4 : enc_box.offset + 8] = b"free"
                    plen = enc_box.size - enc_box.header_size
                    output[enc_box.payload_offset : enc_box.offset + enc_box.size] = b"\x00" * plen

    return bytes(output)


def _pick_hls_variant(master_text: str, master_url: str, *, requested_level: str = "lossless") -> dict[str, Any]:
    """从 Apple Music Enhanced HLS Master Playlist 选择匹配目标音质的音轨与 SKD 密钥列表。"""
    lines = [ln.strip() for ln in str(master_text or "").splitlines()]
    variants: list[dict[str, Any]] = []

    def _parse_attrs(attr_str: str) -> dict[str, str]:
        out: dict[str, str] = {}
        for m in re.finditer(r'([A-Z0-9\-]+)=("[^"]*"|[^,]*)', attr_str):
            out[m.group(1)] = m.group(2).strip('"')
        return out

    for idx, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF:"):
            continue
        attrs = _parse_attrs(line[len("#EXT-X-STREAM-INF:") :])
        uri = ""
        for j in range(idx + 1, min(len(lines), idx + 4)):
            if lines[j] and not lines[j].startswith("#"):
                uri = lines[j]
                break
        if not uri:
            continue
        codecs = attrs.get("CODECS", "").strip().lower()
        audio_id = attrs.get("AUDIO", "").strip()
        bw = int(attrs.get("AVERAGE-BANDWIDTH") or attrs.get("BANDWIDTH") or 0)
        sr = 0
        bd = 0
        parts = audio_id.split("-")
        if len(parts) >= 2 and parts[-2].isdigit() and parts[-1].isdigit():
            sr = int(parts[-2])
            bd = int(parts[-1])
        variants.append(
            {
                "codecs": codecs,
                "audio": audio_id,
                "bandwidth": bw,
                "sample_rate": sr,
                "bit_depth": bd,
                "uri": urljoin(master_url, uri),
            }
        )

    if not variants:
        raise ValueError("HLS Master Playlist 中没有可用音轨")

    alac_vars = [v for v in variants if v["codecs"] == "alac"]
    alac_vars.sort(key=lambda v: (v["sample_rate"], v["bit_depth"], v["bandwidth"]), reverse=True)
    aac_vars = [v for v in variants if "mp4a" in v["codecs"]]
    aac_vars.sort(key=lambda v: v["bandwidth"], reverse=True)

    chosen: dict[str, Any] | None = None
    actual_level = requested_level
    if requested_level == "hires":
        chosen = alac_vars[0] if alac_vars else None
        if chosen and chosen["sample_rate"] <= 48000:
            actual_level = "lossless"
    elif requested_level == "lossless":
        cd_alac = [v for v in alac_vars if v["sample_rate"] <= 48000]
        chosen = cd_alac[0] if cd_alac else (alac_vars[-1] if alac_vars else None)
        actual_level = "lossless"
    else:
        chosen = aac_vars[0] if aac_vars else None
        actual_level = "exhigh"

    if chosen is None:
        if alac_vars:
            chosen = alac_vars[0]
            actual_level = "hires" if chosen["sample_rate"] > 48000 else "lossless"
        elif aac_vars:
            chosen = aac_vars[0]
            actual_level = "exhigh"
        else:
            chosen = variants[0]
            actual_level = "exhigh"

    v_uri = chosen["uri"]
    stream_url = (v_uri[: -len(".m3u8")] + "_m.mp4") if v_uri.endswith(".m3u8") else (v_uri + "_m.mp4")

    keys: list[str] = [APPLE_PREFETCH_KEY]
    seen = {APPLE_PREFETCH_KEY}
    for m in _SKD_RE.finditer(master_text):
        u = m.group(1)
        if u in seen:
            continue
        if chosen["codecs"] == "alac":
            if u.endswith("c23") or u.endswith("c6"):
                keys.append(u)
                seen.add(u)
        else:
            keys.append(u)
            seen.add(u)
    if len(keys) == 1:
        for m in _SKD_RE.finditer(master_text):
            u = m.group(1)
            if u not in seen:
                keys.append(u)
                seen.add(u)

    return {
        **chosen,
        "stream_url": stream_url,
        "keys": keys,
        "actual_level": actual_level,
    }


# ==================== 本地原生 Apple Wrapper 守护与交互式登录管理器 ====================

class AppleWrapperManager:
    """管理本地原生 arm64 Apple Music Wrapper 进程（支持网页输入 Apple ID 与 6 位 2FA 验证码）。"""

    BASE_DIR_IN_ROOTFS = "/data/data/com.apple.android.music/files"

    def __init__(
        self,
        *,
        wrapper_dir: Path,
        host: str = "127.0.0.1",
        decrypt_port: int = 10020,
        m3u8_port: int = 20020,
        account_port: int = 30020,
    ) -> None:
        self.wrapper_dir = Path(wrapper_dir)
        self.rootfs_dir = self.wrapper_dir / "rootfs"
        self.files_dir = self.rootfs_dir / "data" / "data" / "com.apple.android.music" / "files"
        self.host = host
        self.decrypt_port = int(decrypt_port)
        self.m3u8_port = int(m3u8_port)
        self.account_port = int(account_port)

        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task | None = None
        self._lock = asyncio.Lock()

        # 登录状态机：idle | logging_in | waiting_2fa | ready | error
        self.state: str = "idle"
        self.message: str = ""
        self.last_error: str = ""
        self.dialog_title: str = ""
        self.dialog_message: str = ""
        self.login_email_hint: str = ""
        self.started_at: float = 0.0
        self.recent_logs: list[str] = []

    @property
    def binary_ready(self) -> bool:
        return (self.rootfs_dir / "system" / "bin" / "main").exists()

    @property
    def kvs_db_path(self) -> Path:
        return self.files_dir / "mpl_db" / "kvs.sqlitedb"

    @property
    def music_token_path(self) -> Path:
        return self.files_dir / "MUSIC_TOKEN"

    @property
    def storefront_path(self) -> Path:
        return self.files_dir / "STOREFRONT_ID"

    @property
    def twofa_file_path(self) -> Path:
        return self.files_dir / "2fa.txt"

    def read_music_token(self) -> str:
        try:
            if self.music_token_path.exists():
                return self.music_token_path.read_text(encoding="utf-8", errors="ignore").strip()
        except Exception:
            pass
        return ""

    def read_storefront(self) -> str:
        try:
            if self.storefront_path.exists():
                raw = self.storefront_path.read_text(encoding="utf-8", errors="ignore").strip()
                norm = normalize_apple_storefront(raw)
                if norm:
                    return norm
        except Exception:
            pass
        return ""

    def has_saved_session(self) -> bool:
        return self.music_token_path.exists() or self.kvs_db_path.exists()

    def _is_port_open(self, port: int) -> bool:
        try:
            with socket.create_connection((self.host, port), timeout=0.6):
                return True
        except OSError:
            return False

    def is_daemon_ready(self) -> bool:
        return self._is_port_open(self.decrypt_port) and self._is_port_open(self.m3u8_port)

    def _append_log(self, line: str) -> None:
        text = str(line or "").strip()
        if not text:
            return
        # 脱敏：防止任何意外输出凭据
        if "Music-Token:" in text:
            text = text[:42] + "..."
        self.recent_logs.append(text)
        if len(self.recent_logs) > 40:
            self.recent_logs = self.recent_logs[-40:]

    def get_status(self) -> dict[str, Any]:
        daemon_ready = self.is_daemon_ready()
        if daemon_ready and self.state != "ready":
            self.state = "ready"
            self.message = "原生无损引擎已就绪"
        elif not daemon_ready and self.state == "ready":
            if not (self._proc and self._proc.returncode is None):
                self.state = "idle"
                self.message = "原生无损引擎未启动"
        return {
            "binary_ready": self.binary_ready,
            "state": self.state,
            "daemon_ready": daemon_ready,
            "has_saved_session": self.has_saved_session(),
            "has_music_token": bool(self.read_music_token()),
            "storefront": self.read_storefront() or "",
            "message": self.message,
            "last_error": self.last_error,
            "dialog_title": self.dialog_title,
            "dialog_message": self.dialog_message,
            "login_email_hint": self.login_email_hint,
            "decrypt_port": self.decrypt_port,
            "m3u8_port": self.m3u8_port,
        }

    def _ensure_rootfs_dev(self) -> None:
        dev_dir = self.rootfs_dir / "dev"
        dev_dir.mkdir(parents=True, exist_ok=True)
        for name, major, minor in (("null", 1, 3), ("zero", 1, 5), ("random", 1, 8), ("urandom", 1, 9)):
            p = dev_dir / name
            if not p.exists():
                try:
                    os.mknod(str(p), 0o666 | 0o020000, os.makedev(major, minor))
                except Exception:
                    pass
        self.files_dir.mkdir(parents=True, exist_ok=True)
        (self.files_dir / "mpl_db").mkdir(parents=True, exist_ok=True)

    def _build_chroot_launcher_args(self, *, login_arg: str = "", use_2fa_file: bool = False) -> list[str]:
        """构建在 chroot 中启动 /system/bin/main 的 Python 子进程参数（不将密码暴露在文件里）。"""
        main_args = [
            "/system/bin/main",
            "-H",
            self.host,
            "-D",
            str(self.decrypt_port),
            "-M",
            str(self.m3u8_port),
            "-A",
            str(self.account_port),
        ]
        if login_arg:
            main_args.extend(["-L", login_arg])
        if use_2fa_file:
            main_args.append("-F")

        code = (
            "import json, os, sys\n"
            "rootfs = sys.argv[1]\n"
            "args = json.loads(os.environ.pop('AM_WRAPPER_ARGS'))\n"
            "os.chdir(rootfs)\n"
            "os.chroot('.')\n"
            "os.chdir('/')\n"
            "os.execve('/system/bin/main', args, {'PATH': '/system/bin', 'ANDROID_ROOT': '/system'})\n"
        )
        return [
            shutil.which("python3") or "python3",
            "-c",
            code,
            str(self.rootfs_dir),
        ], main_args

    async def stop(self) -> None:
        async with self._lock:
            await self._stop_locked()

    async def _stop_locked(self) -> None:
        if self._reader_task and not self._reader_task.done():
            self._reader_task.cancel()
            try:
                await self._reader_task
            except Exception:
                pass
        self._reader_task = None
        if self._proc and self._proc.returncode is None:
            try:
                self._proc.terminate()
                try:
                    await asyncio.wait_for(self._proc.wait(), timeout=2.5)
                except TimeoutError:
                    self._proc.kill()
                    await self._proc.wait()
            except Exception:
                pass
        self._proc = None

    async def _watch_output(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        try:
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="ignore").strip()
                if not line:
                    continue
                if line.startswith("WARNING: linker:"):
                    continue
                self._append_log(line)

                if "2FA: true" in line or "Enter your 2FA code" in line or "Waiting for input" in line:
                    self.state = "waiting_2fa"
                    self.message = "苹果已向你的受信任设备发送 6 位双重验证码，请在下方输入"
                elif "Code file detected" in line:
                    self.state = "logging_in"
                    self.message = "已提交验证码，正在完成苹果认证…"
                elif "dialogHandler:" in line:
                    m_title = re.search(r"title:\s*([^,}]+)", line)
                    m_msg = re.search(r"message:\s*([^}]+)", line)
                    if m_title:
                        self.dialog_title = m_title.group(1).strip()
                    if m_msg:
                        self.dialog_message = m_msg.group(1).strip()
                elif "account info cached successfully" in line or f"listening {self.host}:{self.decrypt_port}" in line:
                    self.state = "ready"
                    self.last_error = ""
                    self.message = "Apple Music 原生无损引擎已登录并就绪"
                elif "login failed" in line.lower():
                    self.state = "error"
                    detail = self.dialog_message or self.dialog_title or "账号密码或双重验证码不正确，请核对后重试"
                    self.last_error = detail
                    self.message = f"登录失败：{detail}"
                elif "Failed to get 2FA Code" in line:
                    self.state = "error"
                    self.last_error = "等待双重验证码超时（60秒），请重新发起登录"
                    self.message = self.last_error

            rc = await proc.wait()
            if self._proc is proc:
                if self.state in ("logging_in", "waiting_2fa"):
                    self.state = "error"
                    if not self.last_error:
                        self.last_error = self.dialog_message or f"认证进程已退出 (code={rc})"
                    self.message = f"登录未完成：{self.last_error}"
                elif self.state == "ready" and not self.is_daemon_ready():
                    self.state = "idle"
                    self.message = f"无损引擎已停止 (code={rc})"
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.debug(f"[AppleWrapper] 日志监控异常: {exc}")

    async def start_existing_session(self) -> dict[str, Any]:
        """若已有保存的登录会话，直接启动常驻无损引擎（不重新登录）。"""
        async with self._lock:
            if self.is_daemon_ready():
                self.state = "ready"
                self.message = "原生无损引擎已就绪"
                return {"ok": True, **self.get_status()}
            if not self.binary_ready:
                return {"ok": False, "error": "服务器缺少 Apple Wrapper 二进制文件"}
            if not self.has_saved_session():
                return {"ok": False, "error": "尚未完成 Apple ID 登录"}

            await self._stop_locked()
            self._ensure_rootfs_dev()
            cmd, main_args = self._build_chroot_launcher_args()
            env = dict(os.environ)
            env["AM_WRAPPER_ARGS"] = json.dumps(main_args, ensure_ascii=False)
            self.state = "logging_in"
            self.last_error = ""
            self.message = "正在唤醒本地 Apple Music 原生无损引擎…"
            self.started_at = time.time()

            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
            )
            self._reader_task = asyncio.create_task(self._watch_output(self._proc))

        # 等待监听端口就绪（最多 12 秒）
        for _ in range(24):
            await asyncio.sleep(0.5)
            if self.is_daemon_ready():
                self.state = "ready"
                self.message = "原生无损引擎已就绪"
                return {"ok": True, **self.get_status()}
            if self._proc and self._proc.returncode is not None:
                break

        return {"ok": self.is_daemon_ready(), **self.get_status()}

    async def start_login(self, username: str, password: str) -> dict[str, Any]:
        """用 Apple ID 账号密码发起本地登录；密码仅通过内存环境变量传入子进程，不落盘不打印。"""
        user = str(username or "").strip()
        pwd = str(password or "")
        if not user or not pwd:
            return {"ok": False, "error": "请填写完整的 Apple ID 和密码"}
        if not self.binary_ready:
            return {"ok": False, "error": "服务器尚未部署 Apple Wrapper 运行环境"}

        async with self._lock:
            await self._stop_locked()
            self._ensure_rootfs_dev()
            try:
                if self.twofa_file_path.exists():
                    self.twofa_file_path.unlink()
            except Exception:
                pass

            masked = user
            if "@" in user:
                name_part, dom = user.split("@", 1)
                masked = (name_part[:2] + "***@" + dom) if len(name_part) > 2 else ("***@" + dom)
            self.login_email_hint = masked
            self.state = "logging_in"
            self.last_error = ""
            self.dialog_title = ""
            self.dialog_message = ""
            self.message = "正在连接苹果认证服务器…"
            self.started_at = time.time()

            cmd, main_args = self._build_chroot_launcher_args(login_arg=f"{user}:{pwd}", use_2fa_file=True)
            env = dict(os.environ)
            env["AM_WRAPPER_ARGS"] = json.dumps(main_args, ensure_ascii=False)
            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
            )
            self._reader_task = asyncio.create_task(self._watch_output(self._proc))

        # 稍微等待 4 秒，方便前端一次请求就能看到是否已弹出 2FA 或迅速报错
        for _ in range(16):
            await asyncio.sleep(0.25)
            if self.state in ("waiting_2fa", "ready", "error"):
                break
            if self.is_daemon_ready():
                self.state = "ready"
                self.message = "Apple Music 原生无损引擎已登录并就绪"
                break

        return {"ok": self.state != "error", **self.get_status()}

    async def submit_2fa_code(self, code: str) -> dict[str, Any]:
        """将 6 位双重验证码写入临时文件交给正在等待的 wrapper（wrapper 读取后立即删除）。"""
        clean = re.sub(r"\D+", "", str(code or ""))
        if len(clean) != 6:
            return {"ok": False, "error": "请输入 6 位数字双重验证码"}
        if not (self._proc and self._proc.returncode is None):
            return {"ok": False, "error": "登录会话已结束，请重新点击登录"}

        self._ensure_rootfs_dev()
        self.twofa_file_path.write_text(clean, encoding="ascii")
        self.state = "logging_in"
        self.message = "验证码已提交，正在验证并初始化无损会话…"

        for _ in range(40):
            await asyncio.sleep(0.5)
            if self.is_daemon_ready():
                self.state = "ready"
                self.message = "Apple Music 原生无损引擎已登录并就绪"
                return {"ok": True, **self.get_status()}
            if self.state == "error" or (self._proc and self._proc.returncode is not None):
                break

        return {"ok": self.is_daemon_ready(), **self.get_status()}

    async def clear_session(self) -> None:
        """退出原生会话并清理本地认证文件。"""
        async with self._lock:
            await self._stop_locked()
            for fname in ("MUSIC_TOKEN", "STOREFRONT_ID", "2fa.txt"):
                p = self.files_dir / fname
                if p.exists():
                    try:
                        p.unlink()
                    except Exception:
                        pass
            for sub in ("accounts.sqlitedb", "accounts.sqlitedb-wal", "accounts.sqlitedb-shm", "cookies.sqlitedb", "cookies.sqlitedb-wal", "cookies.sqlitedb-shm"):
                p = self.files_dir / sub
                if p.exists():
                    try:
                        p.unlink()
                    except Exception:
                        pass
            mpl_dir = self.files_dir / "mpl_db"
            if mpl_dir.exists():
                for child in list(mpl_dir.iterdir()):
                    try:
                        if child.is_file():
                            child.unlink()
                    except Exception:
                        pass
            self.state = "idle"
            self.message = "已清除原生无损会话"
            self.last_error = ""
            self.login_email_hint = ""

    async def fetch_master_playlist_url(self, adam_id: str, timeout: float = 35.0) -> str:
        """通过本地 m3u8 端口（20020）向原生 wrapper 请求该歌曲的 Enhanced HLS Master Playlist 地址。"""
        sid = str(adam_id or "").strip()
        if not sid.isdigit():
            raise ValueError(f"无效的 Apple Music 曲目 ID: {sid!r}")
        if not self.is_daemon_ready():
            await self.start_existing_session()
        if not self.is_daemon_ready():
            raise RuntimeError("原生无损引擎尚未登录或未就绪")

        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.m3u8_port),
            timeout=10.0,
        )
        try:
            payload = bytes([len(sid)]) + sid.encode("ascii")
            writer.write(payload)
            await writer.drain()
            raw = await asyncio.wait_for(reader.readline(), timeout=timeout)
            line = raw.decode("utf-8", errors="replace").strip()
            if not line or not line.startswith("http"):
                raise RuntimeError("原生引擎未返回有效的 HLS 地址（可能账号无有效订阅或曲目不可用）")
            return line
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    def _decrypt_samples_sync(self, track_id: str, keys: list[str], samples: list[_EncryptedSample]) -> list[bytes]:
        """同步通过本地 TCP 端口（10020）批量流水线解密所有音频 sample（在线程池运行）。"""
        if not samples:
            return []
        sock = socket.create_connection((self.host, self.decrypt_port), timeout=60.0)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.settimeout(120.0)

        def _recv_exact(n: int) -> bytes:
            buf = bytearray()
            while len(buf) < n:
                chunk = sock.recv(min(n - len(buf), 262144))
                if not chunk:
                    raise ConnectionError(f"无损解密连接提前中断 ({len(buf)}/{n})")
                buf.extend(chunk)
            return bytes(buf)

        out: list[bytes] = []
        current_desc: int | None = None
        try:
            for s in samples:
                if s.desc_index != current_desc:
                    if current_desc is not None:
                        sock.sendall(b"\x00\x00\x00\x00")
                    if s.desc_index >= len(keys):
                        raise IndexError(f"密钥索引越界: {s.desc_index}/{len(keys)}")
                    key_uri = keys[s.desc_index]
                    tid = APPLE_PREFETCH_TRACK_ID if key_uri == APPLE_PREFETCH_KEY else track_id
                    tid_b = tid.encode("ascii")
                    kuri_b = key_uri.encode("utf-8")
                    sock.sendall(bytes([len(tid_b)]) + tid_b + bytes([len(kuri_b)]) + kuri_b)
                    current_desc = s.desc_index
                sock.sendall(struct.pack("<I", len(s.data)))
                sock.sendall(s.data)
                out.append(_recv_exact(len(s.data)))
            sock.sendall(b"\x00\x00\x00\x00\x00")
            return out
        finally:
            try:
                sock.close()
            except Exception:
                pass

    async def decrypt_samples(self, track_id: str, keys: list[str], samples: list[_EncryptedSample]) -> list[bytes]:
        return await asyncio.to_thread(self._decrypt_samples_sync, track_id, keys, samples)


# ==================== Apple Music 统一客户端（与 NeteaseClient / QQMusicClient 同协议） ====================

class _NoHlsLegacyAudioError(RuntimeError):
    """原生 Wrapper 仅返回老版非 HLS 有损音频（如 .m4p），应直接交由 Widevine AAC 通道处理。"""


class AppleMusicClient:
    """Apple Music 异步客户端，兼容 MusicRoomService 的多平台统一协议。"""

    STREAM_REFERER = "https://music.apple.com/"

    def __init__(
        self,
        *,
        cookie: str = "",
        wrapper_dir: Path | None = None,
        cache_dir: Path | None = None,
        storefront: str = "cn",
        audio_cache_ttl_hours: int = 24,
        audio_cache_max_files: int = 24,
    ) -> None:
        self._media_user_token: str = ""
        self._storefront: str = str(storefront or "cn").strip().lower() or "cn"
        self._dev_token: str = ""
        self._dev_token_at: float = 0.0
        self._session: aiohttp.ClientSession | None = None
        self._track_detail_cache: dict[str, dict[str, Any]] = {}
        self._lyric_cache: dict[str, dict[str, Any]] = {}
        self._url_cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
        self._decrypt_locks: dict[str, asyncio.Lock] = {}
        self._personal_station_ids: list[str] = []
        self._personal_station_fetched_at: float = 0.0
        self._personal_station_cursor: int = 0
        self._personal_playlist_ids: list[str] = []
        self._personal_playlist_cursor: int = 0
        self._song_station_cache: dict[str, str] = {}
        self._simi_artist_cache: dict[str, list[str]] = {}
        self._simi_artist_cursor: dict[str, int] = {}

        default_wrapper_dir = Path(__file__).resolve().parent / "data" / "apple_wrapper"
        self.wrapper = AppleWrapperManager(wrapper_dir=wrapper_dir or default_wrapper_dir)
        self._widevine_cdm = WidevineL3CDM()
        self.cache_dir = Path(cache_dir or (Path(__file__).resolve().parent / "data" / "temp" / "apple_audio_cache"))
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.audio_cache_ttl_hours: int = max(0, min(8760, int(audio_cache_ttl_hours or 0)))
        self.audio_cache_max_files: int = max(0, min(500, int(audio_cache_max_files or 0)))

        if cookie:
            self.set_cookie(cookie)
        self._sync_from_wrapper_files()

    def _sync_from_wrapper_files(self) -> None:
        sf = self.wrapper.read_storefront()
        if sf:
            self._storefront = sf
        mt = self.wrapper.read_music_token()
        if mt and not self._media_user_token:
            self._media_user_token = mt

    @property
    def storefront(self) -> str:
        self._sync_from_wrapper_files()
        return self._storefront or "cn"

    @property
    def cookie_string(self) -> str:
        self._sync_from_wrapper_files()
        parts: list[str] = []
        if self._media_user_token:
            parts.append(f"media-user-token={self._media_user_token}")
        if self._storefront:
            parts.append(f"storefront={self._storefront}")
        return "; ".join(parts)

    @property
    def has_login_cookie(self) -> bool:
        self._sync_from_wrapper_files()
        return bool(self._media_user_token or self.wrapper.has_saved_session() or self.wrapper.is_daemon_ready())

    def set_cookie(self, raw_cookie: str) -> None:
        text = str(raw_cookie or "").strip()
        self._url_cache.clear()
        self._personal_station_ids.clear()
        self._personal_station_fetched_at = 0.0
        self._personal_playlist_ids.clear()
        self._song_station_cache.clear()
        if not text:
            self._media_user_token = ""
            return
        # 支持直接粘贴裸 media-user-token，也支持完整 Cookie 字符串或 key=value
        if "=" not in text and len(text) > 40:
            self._media_user_token = text
            return
        if text.lower().startswith("cookie:"):
            text = text[7:].strip()
        for seg in re.split(r"[;\r\n]+", text):
            seg = seg.strip()
            if "=" not in seg:
                continue
            k, v = seg.split("=", 1)
            kl = k.strip().lower()
            v = v.strip()
            if kl in ("media-user-token", "media_user_token", "mut"):
                self._media_user_token = v
            elif kl in ("storefront", "sf", "country") and v:
                self._storefront = v.lower()

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=30, sock_connect=12, sock_read=25)
            self._session = aiohttp.ClientSession(
                timeout=timeout,
                headers={"User-Agent": DEFAULT_UA, "Origin": APPLE_WEB_ORIGIN, "Referer": self.STREAM_REFERER},
            )
        return self._session

    async def close(self) -> None:
        await self.wrapper.stop()
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def get_dev_token(self, *, force_refresh: bool = False) -> str:
        """从 Apple Music 网页端自动提取公开 Bearer JWT（缓存 6 小时）。"""
        now = time.time()
        if not force_refresh and self._dev_token and (now - self._dev_token_at) < 21600:
            return self._dev_token
        sess = await self._ensure_session()
        for base in ("https://beta.music.apple.com", "https://music.apple.com"):
            try:
                async with sess.get(base + "/") as resp:
                    if resp.status >= 400:
                        continue
                    body = await resp.read()
                m_js = _INDEX_JS_RE.search(body)
                if not m_js:
                    continue
                js_path = m_js.group(0).decode("ascii")
                async with sess.get(base + js_path) as jresp:
                    if jresp.status >= 400:
                        continue
                    jbody = await jresp.read()
                m_tok = _TOKEN_RE.search(jbody)
                if m_tok:
                    self._dev_token = m_tok.group(0).decode("ascii")
                    self._dev_token_at = now
                    return self._dev_token
            except Exception as exc:
                logger.debug(f"[AppleMusic] 从 {base} 提取公开令牌失败: {exc}")
        raise RuntimeError("无法获取 Apple Music 公开访问令牌，请稍后重试")

    async def _api_request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        require_user_token: bool = False,
        user_agent: str = DEFAULT_UA,
    ) -> tuple[int, dict[str, Any]]:
        self._sync_from_wrapper_files()
        if require_user_token and not self._media_user_token:
            return 401, {}
        token = await self.get_dev_token()
        headers = {
            "Authorization": f"Bearer {token}",
            "Origin": APPLE_WEB_ORIGIN,
            "Referer": self.STREAM_REFERER,
            "User-Agent": user_agent,
        }
        if self._media_user_token:
            headers["Media-User-Token"] = self._media_user_token
        url = path if path.startswith("http") else f"{APPLE_API_HOST}{path}"
        sess = await self._ensure_session()

        async def _do_once() -> tuple[int, dict[str, Any]]:
            async with sess.request(method.upper(), url, params=params, json=json_body, headers=headers) as resp:
                status = int(resp.status)
                if status == 204:
                    return status, {}
                try:
                    data = await resp.json(content_type=None)
                    return status, data if isinstance(data, dict) else {}
                except Exception:
                    return status, {}

        status, data = await _do_once()
        if status == 401:
            token = await self.get_dev_token(force_refresh=True)
            headers["Authorization"] = f"Bearer {token}"
            status, data = await _do_once()
        return status, data

    async def _api_get(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        require_user_token: bool = False,
        user_agent: str = DEFAULT_UA,
    ) -> dict[str, Any]:
        status, data = await self._api_request(
            "GET",
            path,
            params=params,
            require_user_token=require_user_token,
            user_agent=user_agent,
        )
        return data if status < 400 else {}

    # ---------- 账号状态 & 原生登录 ----------

    async def get_account_status(self) -> dict[str, Any]:
        self._sync_from_wrapper_files()
        w_status = self.wrapper.get_status()
        if self.wrapper.has_saved_session() and not self.wrapper.is_daemon_ready():
            try:
                await self.wrapper.start_existing_session()
                self._sync_from_wrapper_files()
                w_status = self.wrapper.get_status()
            except Exception as exc:
                logger.debug(f"[AppleMusic] 自动拉起原生无损引擎失败: {exc}")

        # 校验 Media-User-Token 是否有效并获取账户区服
        sf = self._storefront or "cn"
        mut_valid = False
        if self._media_user_token:
            data = await self._api_get("/v1/me/storefront", require_user_token=True)
            rows = data.get("data") if isinstance(data, dict) else None
            if isinstance(rows, list) and rows:
                mut_valid = True
                got_sf = str(rows[0].get("id") or "").strip().lower()
                if got_sf:
                    sf = got_sf
                    self._storefront = sf

        logged_in = bool(w_status.get("daemon_ready") or mut_valid)
        if not logged_in:
            return {"logged_in": False, "profile": None, "wrapper": w_status}

        w_status = {**w_status, "storefront": sf, "widevine_ready": bool(mut_valid)}
        mode_desc = "原生无损引擎" if w_status.get("daemon_ready") else "网页 Token (AAC 256kbps)"
        email_part = f" · {w_status['login_email_hint']}" if w_status.get("login_email_hint") else ""
        return {
            "logged_in": True,
            "profile": {
                "user_id": f"apple_{sf}",
                "nickname": f"Apple Music ({sf.upper()}{email_part})",
                "avatar": "",
                "vip_type": 2 if w_status.get("daemon_ready") else 1,
                "mode": mode_desc,
                "storefront": sf,
            },
            "wrapper": w_status,
        }

    async def qr_create(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error": "Apple Music 不支持扫码登录，请直接使用下方 Apple ID 无损登录或粘贴 media-user-token",
        }

    async def qr_check(self, key: str) -> dict[str, Any]:
        return {"code": 800, "message": "Apple Music 请使用账号与双重验证码登录", "logged_in": False}

    # ---------- 搜索 & 曲目详情 ----------

    async def search_songs(self, keyword: str, limit: int = 20, offset: int = 0) -> list[dict[str, Any]]:
        kw = str(keyword or "").strip()
        if not kw:
            return []
        sf = self.storefront
        data = await self._api_get(
            f"/v1/catalog/{sf}/search",
            params={
                "term": kw,
                "types": "songs",
                "limit": max(1, min(25, int(limit or 20))),
                "offset": max(0, int(offset or 0)),
                "l": "zh-Hans",
            },
        )
        songs = (((data.get("results") or {}).get("songs") or {}).get("data")) or []
        out: list[dict[str, Any]] = []
        for raw in songs:
            t = normalize_apple_track(raw, source="search", storefront=sf)
            if t["id"]:
                self._track_detail_cache[t["id"]] = t
                out.append(t)
        return out

    async def get_song_detail(self, song_ids: list[str]) -> list[dict[str, Any]]:
        ids = [str(x).strip() for x in song_ids if str(x or "").strip()]
        if not ids:
            return []
        sf = self.storefront
        missing = [sid for sid in ids if sid not in self._track_detail_cache and sid.isdigit()]
        for i in range(0, len(missing), 50):
            batch = missing[i : i + 50]
            data = await self._api_get(
                f"/v1/catalog/{sf}/songs",
                params={"ids": ",".join(batch), "l": "zh-Hans"},
            )
            for raw in data.get("data") or []:
                t = normalize_apple_track(raw, storefront=sf)
                if t["id"]:
                    self._track_detail_cache[t["id"]] = t
        return [dict(self._track_detail_cache[sid]) for sid in ids if sid in self._track_detail_cache]

    # ---------- 歌词（TTML） ----------

    async def get_lyrics(self, song_id: str) -> dict[str, Any]:
        sid = str(song_id or "").strip()
        if not sid or not self._media_user_token:
            return {"song_id": sid, "lines": [], "instrumental": False}
        cached = self._lyric_cache.get(sid)
        if cached is not None:
            return cached
        sf = self.storefront
        for kind in ("syllable-lyrics", "lyrics"):
            data = await self._api_get(
                f"/v1/catalog/{sf}/songs/{sid}/{kind}",
                params={"l": "zh-Hans"},
                require_user_token=True,
            )
            rows = data.get("data") if isinstance(data, dict) else None
            if isinstance(rows, list) and rows:
                ttml = str(((rows[0].get("attributes") or {}).get("ttml")) or "")
                lines = parse_ttml_lyrics(ttml)
                if lines:
                    payload = {"song_id": sid, "lines": lines, "instrumental": False}
                    if len(self._lyric_cache) > 120:
                        self._lyric_cache.clear()
                    self._lyric_cache[sid] = payload
                    return payload
        return {"song_id": sid, "lines": [], "instrumental": False}

    # ---------- 推荐 / 排行榜 / 个人资料库歌单 ----------

    async def get_personalized_new_songs(self, limit: int = 20) -> list[dict[str, Any]]:
        sf = self.storefront
        data = await self._api_get(
            f"/v1/catalog/{sf}/charts",
            params={"types": "songs", "limit": max(1, min(30, int(limit or 20))), "l": "zh-Hans"},
        )
        song_charts = ((data.get("results") or {}).get("songs")) or []
        out: list[dict[str, Any]] = []
        if song_charts and isinstance(song_charts[0], dict):
            for raw in song_charts[0].get("data") or []:
                t = normalize_apple_track(raw, source="chart", storefront=sf)
                if t["id"]:
                    self._track_detail_cache[t["id"]] = t
                    out.append(t)
        return out[:limit]

    async def _discover_personal_recommendations(self, *, force_refresh: bool = False) -> tuple[list[str], list[str]]:
        """从 /v1/me/recommendations 发现个人电台、发现电台、相似艺人电台与专属推荐歌单（缓存 30 分钟）。"""
        now = time.time()
        if (
            not force_refresh
            and (self._personal_station_ids or self._personal_playlist_ids)
            and (now - self._personal_station_fetched_at) < 1800
        ):
            return list(self._personal_station_ids), list(self._personal_playlist_ids)
        if not self._media_user_token:
            return [], []

        data = await self._api_get(
            "/v1/me/recommendations",
            params={"limit": 12, "l": "zh-Hans"},
            require_user_token=True,
        )
        personal_stations: list[str] = []
        discovery_stations: list[str] = []
        other_stations: list[str] = []
        pm_playlists: list[str] = []
        other_playlists: list[str] = []
        seen_st: set[str] = set()
        seen_pl: set[str] = set()

        for group in data.get("data") or []:
            rels = ((group.get("relationships") or {}).get("contents") or {}).get("data") or []
            for item in rels:
                if not isinstance(item, dict):
                    continue
                rtype = str(item.get("type") or "").strip().lower()
                rid = str(item.get("id") or "").strip()
                if not rid:
                    continue
                if rtype == "stations" and rid not in seen_st:
                    seen_st.add(rid)
                    if rid.startswith("ra.u-"):
                        personal_stations.append(rid)
                    elif rid.startswith("ra.q-"):
                        discovery_stations.append(rid)
                    else:
                        other_stations.append(rid)
                elif rtype == "playlists" and rid not in seen_pl:
                    seen_pl.add(rid)
                    if rid.startswith("pl.pm-"):
                        pm_playlists.append(rid)
                    else:
                        other_playlists.append(rid)

        # 优先轮播个人电台(ra.u-*)与发现电台(ra.q-*)，再补充相似艺人电台
        stations = personal_stations + discovery_stations + other_stations
        playlists = pm_playlists + other_playlists
        self._personal_station_ids = stations
        self._personal_playlist_ids = playlists
        self._personal_station_fetched_at = now
        return list(stations), list(playlists)

    async def _fetch_station_next_tracks(
        self,
        station_id: str,
        *,
        limit: int = 10,
        source: str = "fm",
    ) -> list[dict[str, Any]]:
        """调用 Apple Music 官方动态电台接口 POST /v1/me/stations/next-tracks/{station_id}，每次返回新一批推荐曲目。"""
        st_id = str(station_id or "").strip()
        if not st_id or not self._media_user_token:
            return []
        status, data = await self._api_request(
            "POST",
            f"/v1/me/stations/next-tracks/{st_id}",
            params={"l": "zh-Hans", "limit": max(1, min(15, int(limit or 10)))},
            require_user_token=True,
        )
        if status >= 400 or not isinstance(data, dict):
            return []
        sf = self.storefront
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in data.get("data") or []:
            if not isinstance(raw, dict):
                continue
            t = normalize_apple_track(raw, source=source, storefront=sf)
            tid = str(t.get("id") or "")
            if tid and tid not in seen:
                seen.add(tid)
                self._track_detail_cache[tid] = t
                out.append(t)
        return out

    async def _fetch_similar_artist_tracks(self, song_id: str, *, limit: int = 10) -> list[dict[str, Any]]:
        """无登录态或单曲电台不可用时，按相似歌手接口轮换拉取多位相似艺人的热门歌。"""
        sid = str(song_id or "").strip()
        if not sid:
            return []
        sf = self.storefront
        sim_artist_ids = list(self._simi_artist_cache.get(sid) or [])
        if not sim_artist_ids:
            song_data = await self._api_get(
                f"/v1/catalog/{sf}/songs/{sid}",
                params={"include": "artists", "l": "zh-Hans"},
            )
            song_rows = song_data.get("data") or []
            song_raw = song_rows[0] if song_rows and isinstance(song_rows[0], dict) else {}
            artists = (((song_raw.get("relationships") or {}).get("artists") or {}).get("data")) or []
            artist_id = str(artists[0].get("id") or "").strip() if artists and isinstance(artists[0], dict) else ""
            if artist_id:
                sim_data = await self._api_get(
                    f"/v1/catalog/{sf}/artists/{artist_id}/view/similar-artists",
                    params={"limit": 12, "l": "zh-Hans"},
                )
                for ar in sim_data.get("data") or []:
                    aid = str(ar.get("id") or "").strip() if isinstance(ar, dict) else ""
                    if aid and aid != artist_id and aid not in sim_artist_ids:
                        sim_artist_ids.append(aid)
                if sim_artist_ids:
                    random.shuffle(sim_artist_ids)
                    self._simi_artist_cache[sid] = list(sim_artist_ids)

        out: list[dict[str, Any]] = []
        seen: set[str] = {sid}
        if sim_artist_ids:
            cursor = self._simi_artist_cursor.get(sid, 0)
            batch_artists: list[str] = []
            for i in range(min(3, len(sim_artist_ids))):
                batch_artists.append(sim_artist_ids[(cursor + i) % len(sim_artist_ids)])
            self._simi_artist_cursor[sid] = (cursor + len(batch_artists)) % len(sim_artist_ids)

            for aid in batch_artists:
                top_data = await self._api_get(
                    f"/v1/catalog/{sf}/artists/{aid}/view/top-songs",
                    params={"limit": 6, "l": "zh-Hans"},
                )
                rows = [r for r in (top_data.get("data") or []) if isinstance(r, dict)]
                random.shuffle(rows)
                picked_for_artist = 0
                for raw in rows:
                    t = normalize_apple_track(raw, source="simi", storefront=sf)
                    tid = str(t.get("id") or "")
                    if tid and tid not in seen:
                        seen.add(tid)
                        self._track_detail_cache[tid] = t
                        out.append(t)
                        picked_for_artist += 1
                        if picked_for_artist >= 3:
                            break
        return out[:limit]

    async def get_daily_recommend(self) -> list[dict[str, Any]]:
        """优先读取 Apple Music 为你推荐的专属歌单（Made for You）与个人电台；回退最近播放与热门榜。"""
        sf = self.storefront
        if self._media_user_token:
            stations, playlists = await self._discover_personal_recommendations()
            out: list[dict[str, Any]] = []
            seen: set[str] = set()

            # 1) 优先从专属推荐歌单（pl.pm-*）中轮换抽取曲目，避免每次重复同一组
            if playlists:
                idx = self._personal_playlist_cursor % len(playlists)
                self._personal_playlist_cursor += 1
                chosen_pls = [playlists[idx]]
                if len(playlists) > 1:
                    chosen_pls.append(playlists[(idx + 1) % len(playlists)])
                for pid in chosen_pls:
                    pl_data = await self._api_get(
                        f"/v1/catalog/{sf}/playlists/{pid}/tracks",
                        params={"limit": 25, "l": "zh-Hans"},
                        require_user_token=True,
                    )
                    rows = [r for r in (pl_data.get("data") or []) if isinstance(r, dict)]
                    random.shuffle(rows)
                    for raw in rows[:12]:
                        t = normalize_apple_track(raw, source="daily", storefront=sf)
                        tid = str(t.get("id") or "")
                        if tid and tid not in seen:
                            seen.add(tid)
                            self._track_detail_cache[tid] = t
                            out.append(t)

            # 2) 补充几首个人/发现电台新曲
            if stations and len(out) < 18:
                st_tracks = await self._fetch_station_next_tracks(stations[0], limit=8, source="daily")
                for t in st_tracks:
                    tid = str(t.get("id") or "")
                    if tid and tid not in seen:
                        seen.add(tid)
                        out.append(t)

            if out:
                random.shuffle(out)
                return out[:25]

            # 3) 回退最近播放
            data = await self._api_get(
                "/v1/me/recent/played/tracks",
                params={"types": "songs", "limit": 25, "l": "zh-Hans"},
                require_user_token=True,
            )
            for raw in data.get("data") or []:
                t = normalize_apple_track(raw, source="daily", storefront=sf)
                tid = str(t.get("id") or "")
                if tid and tid not in seen:
                    seen.add(tid)
                    self._track_detail_cache[tid] = t
                    out.append(t)
            if out:
                random.shuffle(out)
                return out
        return await self.get_personalized_new_songs(limit=20)

    async def get_personal_fm(self) -> list[dict[str, Any]]:
        """优先调用 Apple Music 个人专属电台 / 发现电台动态续播接口，每次都返回新一批不重复曲目。"""
        if self._media_user_token:
            stations, _ = await self._discover_personal_recommendations()
            if stations:
                # 在前 2 个核心电台（个人专属电台 + Discovery 发现电台）间轮换，丰富度最高
                pool = stations[:2] if len(stations) >= 2 else stations
                st_id = pool[self._personal_station_cursor % len(pool)]
                self._personal_station_cursor += 1
                tracks = await self._fetch_station_next_tracks(st_id, limit=10, source="fm")
                if tracks:
                    return tracks

            # 回退：随机偏移分页读取个人资料库，避免永远只返回前 25 首
            meta_data = await self._api_get(
                "/v1/me/library/songs",
                params={"limit": 25, "offset": 0, "l": "zh-Hans"},
                require_user_token=True,
            )
            total = int(((meta_data.get("meta") or {}).get("total")) or 0)
            rows = list(meta_data.get("data") or [])
            if total > 25:
                rand_offset = random.randint(0, max(0, total - 25))
                if rand_offset > 0:
                    page_data = await self._api_get(
                        "/v1/me/library/songs",
                        params={"limit": 25, "offset": rand_offset, "l": "zh-Hans"},
                        require_user_token=True,
                    )
                    if page_data.get("data"):
                        rows = list(page_data.get("data") or [])
            out: list[dict[str, Any]] = []
            for raw in rows:
                t = normalize_apple_track(raw, source="fm", storefront=self.storefront)
                if t["id"]:
                    self._track_detail_cache[t["id"]] = t
                    out.append(t)
            if out:
                random.shuffle(out)
                return out[:15]
        return await self.get_personalized_new_songs(limit=12)

    async def get_similar_songs(self, song_id: str) -> list[dict[str, Any]]:
        """优先调用 Apple Music 官方单曲电台（无限动态续播），其次用相似歌手热门曲轮换，最后兜底搜索同歌手曲目。"""
        sid = str(song_id or "").strip()
        if not sid:
            return []
        sf = self.storefront
        out: list[dict[str, Any]] = []
        seen: set[str] = {sid}

        # 1) 登录态：优先走 Apple Music 官方单曲电台 /v1/catalog/{sf}/songs/{sid}/station -> POST next-tracks
        if self._media_user_token:
            station_id = self._song_station_cache.get(sid, "")
            if not station_id:
                st_data = await self._api_get(
                    f"/v1/catalog/{sf}/songs/{sid}/station",
                    params={"l": "zh-Hans"},
                    require_user_token=True,
                )
                st_rows = st_data.get("data") or []
                if st_rows and isinstance(st_rows[0], dict):
                    station_id = str(st_rows[0].get("id") or "").strip()
                    if station_id:
                        self._song_station_cache[sid] = station_id
            if not station_id and sid.isdigit():
                station_id = f"ra.{sid}"
            if station_id:
                st_tracks = await self._fetch_station_next_tracks(station_id, limit=10, source="simi")
                for t in st_tracks:
                    tid = str(t.get("id") or "")
                    if tid and tid not in seen:
                        seen.add(tid)
                        out.append(t)
                if len(out) >= 4:
                    return out[:10]

        # 2) 回退/补充：拉取相似歌手（similar-artists）的热门曲目，跨歌手漫游
        sim_artist_tracks = await self._fetch_similar_artist_tracks(sid, limit=10)
        for t in sim_artist_tracks:
            tid = str(t.get("id") or "")
            if tid and tid not in seen:
                seen.add(tid)
                out.append(t)
        if out:
            return out[:10]

        # 3) 最终兜底：同歌手搜索并随机打散（不再永远截前 8 首）
        details = await self.get_song_detail([sid])
        track = details[0] if details else None
        if not track:
            return []
        artist = str(track.get("artist") or "").split("/")[0].strip()
        if not artist:
            return []
        found = await self.search_songs(artist, limit=25)
        rest = [t for t in found if str(t.get("id")) != sid]
        random.shuffle(rest)
        return rest[:10]

    async def get_user_playlists(self, user_id: str, limit: int = 30) -> list[dict[str, Any]]:
        if not self._media_user_token:
            return []
        data = await self._api_get(
            "/v1/me/library/playlists",
            params={"limit": max(1, min(50, int(limit or 30))), "l": "zh-Hans"},
            require_user_token=True,
        )
        out: list[dict[str, Any]] = []
        for raw in data.get("data") or []:
            attrs = raw.get("attributes") or {}
            pid = str(raw.get("id") or "").strip()
            if not pid:
                continue
            art = attrs.get("artwork") if isinstance(attrs.get("artwork"), dict) else {}
            out.append(
                {
                    "id": pid,
                    "name": html.unescape(str(attrs.get("name") or pid)),
                    "cover": _format_artwork_url(str(art.get("url") or ""), 300),
                    "track_count": int(attrs.get("trackCount") or 0),
                    "creator": "我的资料库",
                    "mine": True,
                }
            )
        return out

    async def get_recommend_playlists(self, limit: int = 12) -> list[dict[str, Any]]:
        sf = self.storefront
        data = await self._api_get(
            f"/v1/catalog/{sf}/charts",
            params={"types": "playlists", "limit": max(1, min(20, int(limit or 12))), "l": "zh-Hans"},
        )
        charts = ((data.get("results") or {}).get("playlists")) or []
        out: list[dict[str, Any]] = []
        if charts and isinstance(charts[0], dict):
            for raw in charts[0].get("data") or []:
                attrs = raw.get("attributes") or {}
                pid = str(raw.get("id") or "").strip()
                if not pid:
                    continue
                art = attrs.get("artwork") if isinstance(attrs.get("artwork"), dict) else {}
                out.append(
                    {
                        "id": pid,
                        "name": html.unescape(str(attrs.get("name") or pid)),
                        "cover": _format_artwork_url(str(art.get("url") or ""), 300),
                        "track_count": int(attrs.get("trackCount") or 0),
                        "creator": str(attrs.get("curatorName") or "Apple Music"),
                        "mine": False,
                    }
                )
        return out[:limit]

    async def get_playlist_overview(self, playlist_id: str) -> dict[str, Any]:
        pid = str(playlist_id or "").strip()
        if not pid:
            return {"playlist": None, "track_ids": [], "initial_tracks": {}}
        sf = self.storefront
        is_library = pid.startswith("p.")
        if is_library:
            meta = await self._api_get(f"/v1/me/library/playlists/{pid}", params={"l": "zh-Hans"}, require_user_token=True)
            tracks_res = await self._api_get(
                f"/v1/me/library/playlists/{pid}/tracks",
                params={"limit": 100, "l": "zh-Hans"},
                require_user_token=True,
            )
            pl_rows = meta.get("data") or []
            pl_raw = pl_rows[0] if pl_rows else {}
            track_rows = tracks_res.get("data") or []
        else:
            meta = await self._api_get(
                f"/v1/catalog/{sf}/playlists/{pid}",
                params={"include": "tracks", "l": "zh-Hans"},
            )
            pl_rows = meta.get("data") or []
            pl_raw = pl_rows[0] if pl_rows else {}
            track_rows = (((pl_raw.get("relationships") or {}).get("tracks") or {}).get("data")) or []

        attrs = pl_raw.get("attributes") or {}
        art = attrs.get("artwork") if isinstance(attrs.get("artwork"), dict) else {}
        track_ids: list[str] = []
        initial_tracks: dict[str, dict[str, Any]] = {}
        for row in track_rows:
            t = normalize_apple_track(row, source="playlist", storefront=sf)
            if t["id"]:
                self._track_detail_cache[t["id"]] = t
                track_ids.append(t["id"])
                initial_tracks[t["id"]] = t

        return {
            "playlist": {
                "id": pid,
                "name": html.unescape(str(attrs.get("name") or pid)),
                "cover": _format_artwork_url(str(art.get("url") or ""), 400),
                "track_count": len(track_ids),
            },
            "track_ids": track_ids,
            "initial_tracks": initial_tracks,
        }

    async def get_playlist_tracks_page(self, playlist_id: str, *, offset: int = 0, limit: int = 100) -> dict[str, Any]:
        ov = await self.get_playlist_overview(playlist_id)
        tids = ov.get("track_ids") or []
        init_map = ov.get("initial_tracks") or {}
        slice_ids = tids[offset : offset + limit]
        tracks = [init_map[sid] for sid in slice_ids if sid in init_map]
        return {
            "playlist": ov.get("playlist"),
            "tracks": tracks,
            "total": len(tids),
            "offset": offset,
            "limit": limit,
            "has_more": (offset + len(tracks)) < len(tids),
        }

    async def get_liked_song_ids(self, user_id: str) -> set[str]:
        """读取 Apple Music 账户中已标为「喜爱 / 星标」的曲目 ID 集合。"""
        self._sync_from_wrapper_files()
        if not self._media_user_token:
            return set()
        liked: set[str] = set()
        try:
            # 1) 遍历资料库歌曲并检查 inFavorites 扩展属性（最多翻 6 页，覆盖 600 首）
            offset = 0
            for _ in range(6):
                data = await self._api_get(
                    "/v1/me/library/songs",
                    params={"limit": 100, "offset": offset, "extend": "inFavorites", "l": "zh-Hans"},
                    require_user_token=True,
                )
                rows = data.get("data") or []
                if not rows:
                    break
                for row in rows:
                    attrs = row.get("attributes") or {}
                    if not attrs.get("inFavorites"):
                        continue
                    rid = str(row.get("id") or "").strip()
                    pp = attrs.get("playParams") if isinstance(attrs.get("playParams"), dict) else {}
                    cid = str(pp.get("catalogId") or "").strip()
                    if cid:
                        liked.add(cid)
                    if rid:
                        liked.add(rid)
                if not data.get("next") or len(rows) < 100:
                    break
                offset += len(rows)
        except Exception as exc:
            logger.debug(f"[AppleMusic] 读取喜爱歌曲集合失败: {exc}")
        return liked

    async def like_song(self, song_id: str, *, like: bool = True) -> dict[str, Any]:
        """同步 Apple Music 曲目红心/喜爱状态（使用 ratings + favorites 接口）。"""
        self._sync_from_wrapper_files()
        sid = str(song_id or "").strip()
        if not sid:
            return {"ok": False, "error": "缺少歌曲 ID"}
        if not self._media_user_token:
            return {"ok": False, "error": "需要先登录 Apple Music 账号"}

        is_lib_id = sid.startswith("i.")
        rating_kind = "library-songs" if is_lib_id else "songs"
        rating_path = f"/v1/me/ratings/{rating_kind}/{sid}"

        if like:
            # 先写 rating=1（对应 Apple Music 的喜爱/红心），再补一份 favorites 接口确保进入「喜爱的歌曲」
            st_r, _ = await self._api_request(
                "PUT",
                rating_path,
                json_body={"type": "rating", "attributes": {"value": 1}},
                require_user_token=True,
            )
            fav_key = "ids[library-songs]" if is_lib_id else "ids[songs]"
            st_f, _ = await self._api_request(
                "POST",
                "/v1/me/favorites",
                params={fav_key: sid},
                require_user_token=True,
            )
            if (200 <= st_r < 300) or (200 <= st_f < 300):
                return {"ok": True, "liked": True, "song_id": sid}
            return {
                "ok": False,
                "error": f"Apple Music 点赞失败（HTTP {st_r}/{st_f}），请检查账号登录是否有效",
            }
        else:
            st_r, _ = await self._api_request(
                "DELETE",
                rating_path,
                require_user_token=True,
            )
            if 200 <= st_r < 300 or st_r == 404:
                return {"ok": True, "liked": False, "song_id": sid}
            return {
                "ok": False,
                "error": f"Apple Music 取消红心失败（HTTP {st_r}），请检查账号登录是否有效",
            }

    # ---------- 音频解密与本地播放文件生成 ----------

    def configure_audio_cache(
        self,
        *,
        ttl_hours: int | None = None,
        max_files: int | None = None,
    ) -> None:
        if ttl_hours is not None:
            self.audio_cache_ttl_hours = max(0, min(8760, int(ttl_hours)))
        if max_files is not None:
            self.audio_cache_max_files = max(0, min(500, int(max_files)))

    def get_audio_cache_stats(self) -> dict[str, Any]:
        audio_files: list[Path] = []
        total_bytes = 0
        meta_files = 0
        try:
            if self.cache_dir.exists():
                for p in self.cache_dir.iterdir():
                    if not p.is_file():
                        continue
                    try:
                        sz = p.stat().st_size
                    except Exception:
                        sz = 0
                    total_bytes += sz
                    suf = p.suffix.lower()
                    if suf in (".flac", ".m4a") and not p.name.startswith(".tmp_"):
                        audio_files.append(p)
                    elif suf == ".json":
                        meta_files += 1
        except Exception:
            pass
        return {
            "audio_files": len(audio_files),
            "meta_files": meta_files,
            "total_bytes": total_bytes,
            "ttl_hours": self.audio_cache_ttl_hours,
            "max_files": self.audio_cache_max_files,
        }

    def _remove_cached_audio_pair(self, audio_path: Path) -> int:
        freed = 0
        for target in (audio_path, audio_path.with_suffix(".json")):
            if not target.exists():
                continue
            try:
                sz = target.stat().st_size
            except Exception:
                sz = 0
            try:
                target.unlink()
                freed += sz
            except Exception:
                pass
        return freed

    def _prune_audio_cache(
        self,
        max_files: int | None = None,
        ttl_hours: int | None = None,
        *,
        clear_all: bool = False,
        protect_song_ids: set[str] | None = None,
        now: float | None = None,
    ) -> dict[str, int]:
        removed_audio = 0
        removed_meta = 0
        freed_bytes = 0
        try:
            if not self.cache_dir.exists():
                return {"removed_audio": 0, "removed_meta": 0, "freed_bytes": 0}
            now_ts = float(now if now is not None else time.time())
            eff_max = self.audio_cache_max_files if max_files is None else max(0, int(max_files))
            eff_ttl_hours = self.audio_cache_ttl_hours if ttl_hours is None else max(0, int(ttl_hours))
            protected = {str(s).strip() for s in (protect_song_ids or set()) if str(s).strip()}

            def _is_protected(p: Path) -> bool:
                if not protected:
                    return False
                stem = p.stem
                sid = stem.split("_", 1)[0]
                return sid in protected

            audio_files: list[Path] = []
            for pat in ("*.flac", "*.m4a"):
                for p in self.cache_dir.glob(pat):
                    if p.is_file() and not p.name.startswith(".tmp_"):
                        audio_files.append(p)
            audio_files.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0.0, reverse=True)

            kept_audio: list[Path] = []
            cutoff = now_ts - eff_ttl_hours * 3600.0 if eff_ttl_hours > 0 else 0.0

            for idx, p in enumerate(audio_files):
                try:
                    mtime = p.stat().st_mtime
                except Exception:
                    continue
                if _is_protected(p):
                    kept_audio.append(p)
                    continue
                expired = bool(clear_all or (cutoff > 0 and mtime < cutoff))
                if expired:
                    freed_bytes += self._remove_cached_audio_pair(p)
                    removed_audio += 1
                    continue
                kept_audio.append(p)

            if not clear_all and eff_max > 0 and len(kept_audio) > eff_max:
                for old in kept_audio[eff_max:]:
                    if _is_protected(old):
                        continue
                    freed_bytes += self._remove_cached_audio_pair(old)
                    removed_audio += 1

            # 顺带清理没有对应音频文件的孤儿 .json 与超过 1 小时的残留 .tmp_*
            remaining_stems: set[str] = set()
            for pat in ("*.flac", "*.m4a"):
                for p in self.cache_dir.glob(pat):
                    if p.is_file() and not p.name.startswith(".tmp_"):
                        remaining_stems.add(p.stem)
            for mp in self.cache_dir.glob("*.json"):
                if not mp.is_file():
                    continue
                if mp.stem not in remaining_stems:
                    try:
                        sz = mp.stat().st_size
                    except Exception:
                        sz = 0
                    try:
                        mp.unlink()
                        removed_meta += 1
                        freed_bytes += sz
                    except Exception:
                        pass
            for tp in self.cache_dir.glob(".tmp_*"):
                if not tp.is_file():
                    continue
                try:
                    st = tp.stat()
                    if clear_all or (now_ts - st.st_mtime) > 3600.0:
                        tp.unlink()
                        freed_bytes += st.st_size
                except Exception:
                    pass

            if removed_audio > 0:
                self._url_cache = {
                    k: v
                    for k, v in self._url_cache.items()
                    if not (v[1].get("local_path") and not Path(str(v[1]["local_path"])).exists())
                }
        except Exception:
            pass
        return {
            "removed_audio": removed_audio,
            "removed_meta": removed_meta,
            "freed_bytes": freed_bytes,
        }

    def prune_audio_cache(
        self,
        *,
        clear_all: bool = False,
        protect_song_ids: set[str] | None = None,
        now: float | None = None,
    ) -> dict[str, int]:
        return self._prune_audio_cache(
            clear_all=clear_all,
            protect_song_ids=protect_song_ids,
            now=now,
        )

    async def _decrypt_to_local_file(self, song_id: str, level: str) -> dict[str, Any]:
        """调用本地原生 Wrapper 拉取加密流并解密，输出浏览器全兼容的无损 FLAC 或 M4A 文件。"""
        lock = self._decrypt_locks.setdefault(f"{song_id}:{level}", asyncio.Lock())
        async with lock:
            # 检查磁盘缓存
            for ext, mime in (("flac", "audio/flac"), ("m4a", "audio/mp4")):
                cached = self.cache_dir / f"{song_id}_{level}.{ext}"
                if cached.exists() and cached.stat().st_size > 16384:
                    try:
                        os.utime(cached, None)
                    except Exception:
                        pass
                    meta_p = self.cache_dir / f"{song_id}_{level}.json"
                    meta = {}
                    if meta_p.exists():
                        try:
                            meta = json.loads(meta_p.read_text(encoding="utf-8"))
                        except Exception:
                            meta = {}
                    return {
                        "ok": True,
                        "song_id": song_id,
                        "local_path": str(cached),
                        "url": f"file://{cached}",
                        "requested_level": level,
                        "level": meta.get("level", level),
                        "level_label": meta.get("level_label") or APPLE_QUALITY_LABELS.get(level, "ALAC 无损"),
                        "downgraded": bool(meta.get("downgraded", False)),
                        "br": int(meta.get("br") or 1411000),
                        "is_trial": False,
                        "type": ext,
                        "mime_type": mime,
                    }

            master_url = await self.wrapper.fetch_master_playlist_url(song_id)
            if ".m4p" in master_url.lower():
                raise _NoHlsLegacyAudioError(
                    "该曲目仅提供老版非 HLS 音频（m4p），自动切至 Widevine 完整 AAC 通道"
                )
            sess = await self._ensure_session()
            async with sess.get(master_url) as r:
                r.raise_for_status()
                ct = str(r.headers.get("Content-Type") or "").lower()
                if "audio/" in ct or "octet-stream" in ct:
                    raise _NoHlsLegacyAudioError(
                        f"该曲目无 HLS 播放列表（返回二进制音频流 {ct}），自动切至 Widevine 完整 AAC 通道"
                    )
                raw_master = await r.read()
                if not raw_master.lstrip().startswith(b"#EXTM3U"):
                    raise _NoHlsLegacyAudioError(
                        "该曲目返回非 M3U8 文本流（可能为老版有损音源），自动切至 Widevine 完整 AAC 通道"
                    )
                master_text = raw_master.decode("utf-8", errors="strict")

            variant = _pick_hls_variant(master_text, master_url, requested_level=level)
            async with sess.get(variant["stream_url"], timeout=aiohttp.ClientTimeout(total=120)) as r2:
                r2.raise_for_status()
                raw_m4s = await r2.read()

            samples = await asyncio.to_thread(_extract_encrypted_samples, raw_m4s)
            decrypted = await self.wrapper.decrypt_samples(song_id, variant["keys"], samples)
            codec_fourcc = b"alac" if variant["codecs"] == "alac" else b"mp4a"
            patched_bytes = await asyncio.to_thread(_patch_decrypted_m4s, raw_m4s, decrypted, codec_fourcc)

            ffmpeg_bin = shutil.which("ffmpeg")
            is_alac = variant["codecs"] == "alac"
            # Chrome/Firefox/Edge 不原生解码 ALAC，用 ffmpeg 无损转封装为 FLAC（比特级无损，零画质/音质损失，全浏览器原生可播）
            if is_alac and ffmpeg_bin:
                out_ext = "flac"
                out_mime = "audio/flac"
            else:
                out_ext = "m4a"
                out_mime = "audio/mp4"

            out_path = self.cache_dir / f"{song_id}_{level}.{out_ext}"
            tmp_in = self.cache_dir / f".tmp_{song_id}_{int(time.time() * 1000)}.m4a"
            tmp_out = self.cache_dir / f".tmp_{song_id}_{int(time.time() * 1000)}.{out_ext}"
            try:
                tmp_in.write_bytes(patched_bytes)
                if ffmpeg_bin:
                    if out_ext == "flac":
                        cmd = [ffmpeg_bin, "-y", "-loglevel", "error", "-i", str(tmp_in), "-c:a", "flac", "-compression_level", "3", str(tmp_out)]
                    else:
                        cmd = [ffmpeg_bin, "-y", "-loglevel", "error", "-i", str(tmp_in), "-c", "copy", "-movflags", "+faststart", str(tmp_out)]
                    proc = await asyncio.to_thread(subprocess.run, cmd, capture_output=True, timeout=90)
                    if proc.returncode != 0 or not tmp_out.exists():
                        raise RuntimeError(f"ffmpeg 转封装失败: {proc.stderr.decode('utf-8', errors='ignore')[:200]}")
                    tmp_out.replace(out_path)
                else:
                    tmp_in.replace(out_path)
            finally:
                for p in (tmp_in, tmp_out):
                    if p.exists():
                        try:
                            p.unlink()
                        except Exception:
                            pass

            actual_level = variant["actual_level"]
            sr = int(variant.get("sample_rate") or 0)
            bd = int(variant.get("bit_depth") or 0)
            label = APPLE_QUALITY_LABELS.get(actual_level, actual_level)
            if is_alac and sr and bd:
                khz = f"{sr / 1000:.1f}".rstrip("0").rstrip(".")
                label = f"{'高解析度无损' if sr > 48000 else '无损'} {bd}bit/{khz}kHz"

            meta = {
                "level": actual_level,
                "level_label": label,
                "downgraded": actual_level != level,
                "br": int(variant.get("bandwidth") or (1411000 if is_alac else 256000)),
                "sample_rate": sr,
                "bit_depth": bd,
            }
            try:
                (self.cache_dir / f"{song_id}_{level}.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass
            self._prune_audio_cache()

            return {
                "ok": True,
                "song_id": song_id,
                "local_path": str(out_path),
                "url": f"file://{out_path}",
                "requested_level": level,
                **meta,
                "is_trial": False,
                "type": out_ext,
                "mime_type": out_mime,
            }

    async def _decrypt_widevine_aac_to_local_file(self, song_id: str, requested_level: str) -> dict[str, Any]:
        """纯 Python Widevine L3 解密通道：仅凭 media-user-token 获取完整 256kbps AAC（跨平台免 Wrapper）。"""
        self._sync_from_wrapper_files()
        if not self._media_user_token:
            raise RuntimeError("尚未提供 Apple Music media-user-token")

        cache_tag = f"{song_id}_wv_aac"
        lock = self._decrypt_locks.setdefault(f"{song_id}:wv_aac", asyncio.Lock())
        async with lock:
            cached = self.cache_dir / f"{cache_tag}.m4a"
            if cached.exists() and cached.stat().st_size > 16384:
                try:
                    os.utime(cached, None)
                except Exception:
                    pass
                return {
                    "ok": True,
                    "song_id": song_id,
                    "local_path": str(cached),
                    "url": f"file://{cached}",
                    "requested_level": requested_level,
                    "level": "exhigh",
                    "level_label": "高质量 AAC 256kbps",
                    "downgraded": requested_level != "exhigh",
                    "br": 256000,
                    "is_trial": False,
                    "type": "m4a",
                    "mime_type": "audio/mp4",
                    "engine": "widevine",
                }

            dev_token = await self.get_dev_token()
            api_headers = {
                "Content-Type": "application/json",
                "Origin": APPLE_WEB_ORIGIN,
                "Referer": self.STREAM_REFERER,
                "User-Agent": APPLE_BROWSER_UA,
                "Authorization": f"Bearer {dev_token}",
                "x-apple-music-user-token": self._media_user_token,
                "Media-User-Token": self._media_user_token,
            }
            sess = await self._ensure_session()

            # 1) 调用 webPlayback 获取 28:ctrp256 AAC HLS 播放列表地址
            async with sess.post(
                APPLE_WEB_PLAYBACK_URL,
                headers=api_headers,
                json={"salableAdamId": str(song_id)},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                pb_data = await resp.json(content_type=None)
            song_list = pb_data.get("songList") if isinstance(pb_data, dict) else None
            if not isinstance(song_list, list) or not song_list:
                raise RuntimeError(f"Apple webPlayback 未返回曲目资产 (status={pb_data.get('status') if isinstance(pb_data, dict) else 'unknown'})")

            playlist_url = ""
            assets = song_list[0].get("assets") or []
            for asset in assets:
                if isinstance(asset, dict) and asset.get("flavor") == APPLE_WEB_SONG_FLAVOR and asset.get("URL"):
                    playlist_url = str(asset["URL"])
                    break
            if not playlist_url:
                raise RuntimeError("该曲目在 Apple 网页端未提供 28:ctrp256 Widevine 流")

            # 2) 拉取媒体播放列表并解析 Key URI 与分片 URL
            async with sess.get(playlist_url, timeout=aiohttp.ClientTimeout(total=30)) as r_pl:
                r_pl.raise_for_status()
                pl_text = await r_pl.text()
            pl = parse_widevine_media_playlist(playlist_url, pl_text)

            # 3) 若流加密，用纯 Python Widevine L3 CDM 向苹果许可服务器换取 AES-128 内容密钥
            content_key = b""
            if pl["encrypted"]:
                pssh_bytes = build_widevine_pssh_from_key_id(pl["key_payload_b64"])
                challenge, request_msg = self._widevine_cdm.build_license_request(pssh_bytes)
                lic_payload = {
                    "challenge": base64.b64encode(challenge).decode("ascii"),
                    "key-system": APPLE_WIDEVINE_KEY_SYSTEM,
                    "uri": pl["key_uri"],
                    "adamId": str(song_id),
                    "isLibrary": False,
                    "user-initiated": True,
                }
                async with sess.post(
                    APPLE_WIDEVINE_LICENSE_URL,
                    headers=api_headers,
                    json=lic_payload,
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as r_lic:
                    lic_data = await r_lic.json(content_type=None)
                if not isinstance(lic_data, dict) or lic_data.get("errorCode", 0) != 0 or lic_data.get("status", 0) != 0:
                    raise RuntimeError(
                        f"Apple Widevine 许可签发被拒绝 (errorCode={lic_data.get('errorCode') if isinstance(lic_data, dict) else 'unknown'}, "
                        f"status={lic_data.get('status') if isinstance(lic_data, dict) else 'unknown'})"
                    )
                lic_b64 = str(lic_data.get("license") or "")
                if not lic_b64:
                    raise RuntimeError("Apple Widevine 许可响应缺少 license 字段")
                content_key = self._widevine_cdm.extract_content_key(request_msg, base64.b64decode(lic_b64))

            # 4) 下载音频流（单曲播放列表里 EXT-X-MAP 本身即为整首 byte-range MP4；若存在独立分片再拼接）
            init_url = str(pl.get("init_url") or "")
            seg_urls = [u for u in (pl.get("segment_urls") or []) if u != init_url]
            if not seg_urls:
                async with sess.get(init_url, timeout=aiohttp.ClientTimeout(total=120)) as r_full:
                    r_full.raise_for_status()
                    raw_mp4 = await r_full.read()
            else:
                sem = asyncio.Semaphore(8)

                async def _dl_seg(u: str) -> bytes:
                    async with sem:
                        async with sess.get(u, timeout=aiohttp.ClientTimeout(total=90)) as r_seg:
                            r_seg.raise_for_status()
                            return await r_seg.read()

                chunks = await asyncio.gather(*(_dl_seg(u) for u in ([init_url] + seg_urls)))
                raw_mp4 = b"".join(chunks)

            # 5) CENC/CBCS 解密 + ffmpeg +faststart 重封装（若有 ffmpeg）
            clear_mp4 = (
                await asyncio.to_thread(decrypt_cenc_fmp4, raw_mp4, content_key)
                if content_key
                else raw_mp4
            )

            ffmpeg_bin = shutil.which("ffmpeg")
            out_path = self.cache_dir / f"{cache_tag}.m4a"
            tmp_in = self.cache_dir / f".tmp_{cache_tag}_{int(time.time() * 1000)}.in.m4a"
            tmp_out = self.cache_dir / f".tmp_{cache_tag}_{int(time.time() * 1000)}.out.m4a"
            try:
                tmp_in.write_bytes(clear_mp4)
                if ffmpeg_bin:
                    cmd = [ffmpeg_bin, "-y", "-loglevel", "error", "-i", str(tmp_in), "-c", "copy", "-movflags", "+faststart", str(tmp_out)]
                    proc = await asyncio.to_thread(subprocess.run, cmd, capture_output=True, timeout=90)
                    if proc.returncode == 0 and tmp_out.exists() and tmp_out.stat().st_size > 1024:
                        tmp_out.replace(out_path)
                    else:
                        tmp_in.replace(out_path)
                else:
                    tmp_in.replace(out_path)
            finally:
                for p in (tmp_in, tmp_out):
                    if p.exists():
                        try:
                            p.unlink()
                        except Exception:
                            pass

            self._prune_audio_cache()
            return {
                "ok": True,
                "song_id": song_id,
                "local_path": str(out_path),
                "url": f"file://{out_path}",
                "requested_level": requested_level,
                "level": "exhigh",
                "level_label": "高质量 AAC 256kbps",
                "downgraded": requested_level != "exhigh",
                "br": 256000,
                "is_trial": False,
                "type": "m4a",
                "mime_type": "audio/mp4",
                "engine": "widevine",
            }

    async def get_song_url(
        self,
        song_id: str,
        *,
        level: str = "lossless",
        auto_downgrade: bool = True,
    ) -> dict[str, Any]:
        sid = str(song_id or "").strip()
        req = normalize_apple_quality(level, default="lossless")
        cache_key = (sid, req)
        cached = self._url_cache.get(cache_key)
        if cached and (time.time() - cached[0]) < 600:
            info = cached[1]
            lp = info.get("local_path")
            if not lp or Path(lp).exists():
                return dict(info)

        # 1. 优先走本地原生 Wrapper 无损解密通道（支持 Hi-Res / 无损 ALAC）
        if self.wrapper.is_daemon_ready() or self.wrapper.has_saved_session():
            try:
                if not self.wrapper.is_daemon_ready():
                    await self.wrapper.start_existing_session()
                if self.wrapper.is_daemon_ready():
                    res = await self._decrypt_to_local_file(sid, req)
                    self._url_cache[cache_key] = (time.time(), res)
                    return dict(res)
            except _NoHlsLegacyAudioError as exc:
                logger.info(f"[AppleMusic] 曲目({sid})仅提供老版有损音源，跳过 HLS 并切换至 Widevine AAC 通道: {exc}")
                if not auto_downgrade:
                    return {"ok": False, "song_id": sid, "url": "", "error": str(exc)}
            except Exception as exc:
                logger.warning(f"[AppleMusic] 原生无损解密失败({sid}): {exc}")
                if not auto_downgrade:
                    return {"ok": False, "song_id": sid, "url": "", "error": str(exc)}

        # 2. 跨平台兜底通道：有 media-user-token 时，走纯 Python Widevine L3 解密完整 256kbps AAC（不依赖 arm64 wrapper）
        self._sync_from_wrapper_files()
        if self._media_user_token and sid.isdigit():
            try:
                res = await self._decrypt_widevine_aac_to_local_file(sid, req)
                self._url_cache[cache_key] = (time.time(), res)
                return dict(res)
            except Exception as exc:
                logger.warning(f"[AppleMusic] Widevine AAC 解密失败({sid}): {exc}")
                if not auto_downgrade:
                    return {"ok": False, "song_id": sid, "url": "", "error": str(exc)}

        # 3. 未登录或全部降级兜底：返回 Apple Music 官方预览试听直链
        details = await self.get_song_detail([sid])
        track = details[0] if details else {}
        preview_url = str(track.get("preview_url") or "").strip()
        if preview_url:
            info = {
                "ok": True,
                "song_id": sid,
                "url": preview_url,
                "requested_level": req,
                "level": "trial",
                "level_label": "预览试听",
                "downgraded": req != "standard",
                "br": 256000,
                "is_trial": True,
                "type": "m4a",
                "mime_type": _mime_type_for_audio("m4a", fallback="audio/mp4"),
            }
            self._url_cache[cache_key] = (time.time(), info)
            return dict(info)

        return {
            "ok": False,
            "song_id": sid,
            "url": "",
            "error": "请先在右上角粘贴 Apple Music media-user-token 或完成原生登录以播放完整曲目",
        }
