"""QQ 音乐 QRC 逐字歌词纯 Python 解密与解析（零外部依赖，兼容标准 3DES-ECB + zlib）。"""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
import zlib
from typing import Any

from .netease_client import parse_lrc_lines

_QRC_KEY = b"!@#)(*$%123ZXC!@!@#)(NHL"
_ENCRYPT = 1
_DECRYPT = 0

# QQ 音乐云端 QRC 密文使用非标准字节序的 Triple-DES-ECB（与 QQMusicDecoder / LDDC 一致）
_SBOX = (
    (
        14, 4, 13, 1, 2, 15, 11, 8, 3, 10, 6, 12, 5, 9, 0, 7,
        0, 15, 7, 4, 14, 2, 13, 1, 10, 6, 12, 11, 9, 5, 3, 8,
        4, 1, 14, 8, 13, 6, 2, 11, 15, 12, 9, 7, 3, 10, 5, 0,
        15, 12, 8, 2, 4, 9, 1, 7, 5, 11, 3, 14, 10, 0, 6, 13,
    ),
    (
        15, 1, 8, 14, 6, 11, 3, 4, 9, 7, 2, 13, 12, 0, 5, 10,
        3, 13, 4, 7, 15, 2, 8, 15, 12, 0, 1, 10, 6, 9, 11, 5,
        0, 14, 7, 11, 10, 4, 13, 1, 5, 8, 12, 6, 9, 3, 2, 15,
        13, 8, 10, 1, 3, 15, 4, 2, 11, 6, 7, 12, 0, 5, 14, 9,
    ),
    (
        10, 0, 9, 14, 6, 3, 15, 5, 1, 13, 12, 7, 11, 4, 2, 8,
        13, 7, 0, 9, 3, 4, 6, 10, 2, 8, 5, 14, 12, 11, 15, 1,
        13, 6, 4, 9, 8, 15, 3, 0, 11, 1, 2, 12, 5, 10, 14, 7,
        1, 10, 13, 0, 6, 9, 8, 7, 4, 15, 14, 3, 11, 5, 2, 12,
    ),
    (
        7, 13, 14, 3, 0, 6, 9, 10, 1, 2, 8, 5, 11, 12, 4, 15,
        13, 8, 11, 5, 6, 15, 0, 3, 4, 7, 2, 12, 1, 10, 14, 9,
        10, 6, 9, 0, 12, 11, 7, 13, 15, 1, 3, 14, 5, 2, 8, 4,
        3, 15, 0, 6, 10, 10, 13, 8, 9, 4, 5, 11, 12, 7, 2, 14,
    ),
    (
        2, 12, 4, 1, 7, 10, 11, 6, 8, 5, 3, 15, 13, 0, 14, 9,
        14, 11, 2, 12, 4, 7, 13, 1, 5, 0, 15, 10, 3, 9, 8, 6,
        4, 2, 1, 11, 10, 13, 7, 8, 15, 9, 12, 5, 6, 3, 0, 14,
        11, 8, 12, 7, 1, 14, 2, 13, 6, 15, 0, 9, 10, 4, 5, 3,
    ),
    (
        12, 1, 10, 15, 9, 2, 6, 8, 0, 13, 3, 4, 14, 7, 5, 11,
        10, 15, 4, 2, 7, 12, 9, 5, 6, 1, 13, 14, 0, 11, 3, 8,
        9, 14, 15, 5, 2, 8, 12, 3, 7, 0, 4, 10, 1, 13, 11, 6,
        4, 3, 2, 12, 9, 5, 15, 10, 11, 14, 1, 7, 6, 0, 8, 13,
    ),
    (
        4, 11, 2, 14, 15, 0, 8, 13, 3, 12, 9, 7, 5, 10, 6, 1,
        13, 0, 11, 7, 4, 9, 1, 10, 14, 3, 5, 12, 2, 15, 8, 6,
        1, 4, 11, 13, 12, 3, 7, 14, 10, 15, 6, 8, 0, 5, 9, 2,
        6, 11, 13, 8, 1, 4, 10, 7, 9, 5, 0, 15, 14, 2, 3, 12,
    ),
    (
        13, 2, 8, 4, 6, 15, 11, 1, 10, 9, 3, 14, 5, 0, 12, 7,
        1, 15, 13, 8, 10, 3, 7, 4, 12, 5, 6, 11, 0, 14, 9, 2,
        7, 11, 4, 1, 9, 12, 14, 2, 0, 6, 10, 13, 15, 3, 5, 8,
        2, 1, 14, 7, 4, 10, 8, 13, 15, 12, 9, 0, 3, 5, 6, 11,
    ),
)

_KEY_RND_SHIFT = (1, 1, 2, 2, 2, 2, 2, 2, 1, 2, 2, 2, 2, 2, 2, 1)
_KEY_PERM_C = (
    56, 48, 40, 32, 24, 16, 8, 0, 57, 49, 41, 33, 25, 17, 9, 1,
    58, 50, 42, 34, 26, 18, 10, 2, 59, 51, 43, 35,
)
_KEY_PERM_D = (
    62, 54, 46, 38, 30, 22, 14, 6, 61, 53, 45, 37, 29, 21, 13, 5,
    60, 52, 44, 36, 28, 20, 12, 4, 27, 19, 11, 3,
)
_KEY_COMPRESSION = (
    13, 16, 10, 23, 0, 4, 2, 27, 14, 5, 20, 9, 22, 18, 11, 3,
    25, 7, 15, 6, 26, 19, 12, 1, 40, 51, 30, 36, 46, 54, 29, 39,
    50, 44, 32, 47, 43, 48, 38, 55, 33, 52, 45, 41, 49, 35, 28, 31,
)


def _bitnum(a: bytes | bytearray, b: int, c: int) -> int:
    return ((a[(b // 32) * 4 + 3 - (b % 32) // 8] >> (7 - b % 8)) & 1) << c


def _bitnum_intr(a: int, b: int, c: int) -> int:
    return ((a >> (31 - b)) & 1) << c


def _bitnum_intl(a: int, b: int, c: int) -> int:
    return ((a << b) & 0x80000000) >> c


def _sbox_bit(a: int) -> int:
    return (a & 32) | ((a & 31) >> 1) | ((a & 1) << 4)


def _initial_permutation(block: bytes | bytearray) -> tuple[int, int]:
    s0 = (
        _bitnum(block, 57, 31) | _bitnum(block, 49, 30) | _bitnum(block, 41, 29) | _bitnum(block, 33, 28)
        | _bitnum(block, 25, 27) | _bitnum(block, 17, 26) | _bitnum(block, 9, 25) | _bitnum(block, 1, 24)
        | _bitnum(block, 59, 23) | _bitnum(block, 51, 22) | _bitnum(block, 43, 21) | _bitnum(block, 35, 20)
        | _bitnum(block, 27, 19) | _bitnum(block, 19, 18) | _bitnum(block, 11, 17) | _bitnum(block, 3, 16)
        | _bitnum(block, 61, 15) | _bitnum(block, 53, 14) | _bitnum(block, 45, 13) | _bitnum(block, 37, 12)
        | _bitnum(block, 29, 11) | _bitnum(block, 21, 10) | _bitnum(block, 13, 9) | _bitnum(block, 5, 8)
        | _bitnum(block, 63, 7) | _bitnum(block, 55, 6) | _bitnum(block, 47, 5) | _bitnum(block, 39, 4)
        | _bitnum(block, 31, 3) | _bitnum(block, 23, 2) | _bitnum(block, 15, 1) | _bitnum(block, 7, 0)
    )
    s1 = (
        _bitnum(block, 56, 31) | _bitnum(block, 48, 30) | _bitnum(block, 40, 29) | _bitnum(block, 32, 28)
        | _bitnum(block, 24, 27) | _bitnum(block, 16, 26) | _bitnum(block, 8, 25) | _bitnum(block, 0, 24)
        | _bitnum(block, 58, 23) | _bitnum(block, 50, 22) | _bitnum(block, 42, 21) | _bitnum(block, 34, 20)
        | _bitnum(block, 26, 19) | _bitnum(block, 18, 18) | _bitnum(block, 10, 17) | _bitnum(block, 2, 16)
        | _bitnum(block, 60, 15) | _bitnum(block, 52, 14) | _bitnum(block, 44, 13) | _bitnum(block, 36, 12)
        | _bitnum(block, 28, 11) | _bitnum(block, 20, 10) | _bitnum(block, 12, 9) | _bitnum(block, 4, 8)
        | _bitnum(block, 62, 7) | _bitnum(block, 54, 6) | _bitnum(block, 46, 5) | _bitnum(block, 38, 4)
        | _bitnum(block, 30, 3) | _bitnum(block, 22, 2) | _bitnum(block, 14, 1) | _bitnum(block, 6, 0)
    )
    return s0, s1


def _inverse_permutation(s0: int, s1: int) -> bytearray:
    data = bytearray(8)
    data[3] = (
        _bitnum_intr(s1, 7, 7) | _bitnum_intr(s0, 7, 6) | _bitnum_intr(s1, 15, 5) | _bitnum_intr(s0, 15, 4)
        | _bitnum_intr(s1, 23, 3) | _bitnum_intr(s0, 23, 2) | _bitnum_intr(s1, 31, 1) | _bitnum_intr(s0, 31, 0)
    )
    data[2] = (
        _bitnum_intr(s1, 6, 7) | _bitnum_intr(s0, 6, 6) | _bitnum_intr(s1, 14, 5) | _bitnum_intr(s0, 14, 4)
        | _bitnum_intr(s1, 22, 3) | _bitnum_intr(s0, 22, 2) | _bitnum_intr(s1, 30, 1) | _bitnum_intr(s0, 30, 0)
    )
    data[1] = (
        _bitnum_intr(s1, 5, 7) | _bitnum_intr(s0, 5, 6) | _bitnum_intr(s1, 13, 5) | _bitnum_intr(s0, 13, 4)
        | _bitnum_intr(s1, 21, 3) | _bitnum_intr(s0, 21, 2) | _bitnum_intr(s1, 29, 1) | _bitnum_intr(s0, 29, 0)
    )
    data[0] = (
        _bitnum_intr(s1, 4, 7) | _bitnum_intr(s0, 4, 6) | _bitnum_intr(s1, 12, 5) | _bitnum_intr(s0, 12, 4)
        | _bitnum_intr(s1, 20, 3) | _bitnum_intr(s0, 20, 2) | _bitnum_intr(s1, 28, 1) | _bitnum_intr(s0, 28, 0)
    )
    data[7] = (
        _bitnum_intr(s1, 3, 7) | _bitnum_intr(s0, 3, 6) | _bitnum_intr(s1, 11, 5) | _bitnum_intr(s0, 11, 4)
        | _bitnum_intr(s1, 19, 3) | _bitnum_intr(s0, 19, 2) | _bitnum_intr(s1, 27, 1) | _bitnum_intr(s0, 27, 0)
    )
    data[6] = (
        _bitnum_intr(s1, 2, 7) | _bitnum_intr(s0, 2, 6) | _bitnum_intr(s1, 10, 5) | _bitnum_intr(s0, 10, 4)
        | _bitnum_intr(s1, 18, 3) | _bitnum_intr(s0, 18, 2) | _bitnum_intr(s1, 26, 1) | _bitnum_intr(s0, 26, 0)
    )
    data[5] = (
        _bitnum_intr(s1, 1, 7) | _bitnum_intr(s0, 1, 6) | _bitnum_intr(s1, 9, 5) | _bitnum_intr(s0, 9, 4)
        | _bitnum_intr(s1, 17, 3) | _bitnum_intr(s0, 17, 2) | _bitnum_intr(s1, 25, 1) | _bitnum_intr(s0, 25, 0)
    )
    data[4] = (
        _bitnum_intr(s1, 0, 7) | _bitnum_intr(s0, 0, 6) | _bitnum_intr(s1, 8, 5) | _bitnum_intr(s0, 8, 4)
        | _bitnum_intr(s1, 16, 3) | _bitnum_intr(s0, 16, 2) | _bitnum_intr(s1, 24, 1) | _bitnum_intr(s0, 24, 0)
    )
    return data


def _feistel(state: int, key: list[int]) -> int:
    t1 = (
        _bitnum_intl(state, 31, 0) | ((state & 0xF0000000) >> 1) | _bitnum_intl(state, 4, 5)
        | _bitnum_intl(state, 3, 6) | ((state & 0x0F000000) >> 3) | _bitnum_intl(state, 8, 11)
        | _bitnum_intl(state, 7, 12) | ((state & 0x00F00000) >> 5) | _bitnum_intl(state, 12, 17)
        | _bitnum_intl(state, 11, 18) | ((state & 0x000F0000) >> 7) | _bitnum_intl(state, 16, 23)
    )
    t2 = (
        _bitnum_intl(state, 15, 0) | ((state & 0x0000F000) << 15) | _bitnum_intl(state, 20, 5)
        | _bitnum_intl(state, 19, 6) | ((state & 0x00000F00) << 13) | _bitnum_intl(state, 24, 11)
        | _bitnum_intl(state, 23, 12) | ((state & 0x000000F0) << 11) | _bitnum_intl(state, 28, 17)
        | _bitnum_intl(state, 27, 18) | ((state & 0x0000000F) << 9) | _bitnum_intl(state, 0, 23)
    )
    l0 = ((t1 >> 24) & 0xFF) ^ key[0]
    l1 = ((t1 >> 16) & 0xFF) ^ key[1]
    l2 = ((t1 >> 8) & 0xFF) ^ key[2]
    l3 = ((t2 >> 24) & 0xFF) ^ key[3]
    l4 = ((t2 >> 16) & 0xFF) ^ key[4]
    l5 = ((t2 >> 8) & 0xFF) ^ key[5]

    out = (
        (_SBOX[0][_sbox_bit(l0 >> 2)] << 28)
        | (_SBOX[1][_sbox_bit(((l0 & 0x03) << 4) | (l1 >> 4))] << 24)
        | (_SBOX[2][_sbox_bit(((l1 & 0x0F) << 2) | (l2 >> 6))] << 20)
        | (_SBOX[3][_sbox_bit(l2 & 0x3F)] << 16)
        | (_SBOX[4][_sbox_bit(l3 >> 2)] << 12)
        | (_SBOX[5][_sbox_bit(((l3 & 0x03) << 4) | (l4 >> 4))] << 8)
        | (_SBOX[6][_sbox_bit(((l4 & 0x0F) << 2) | (l5 >> 6))] << 4)
        | _SBOX[7][_sbox_bit(l5 & 0x3F)]
    )
    return (
        _bitnum_intl(out, 15, 0) | _bitnum_intl(out, 6, 1) | _bitnum_intl(out, 19, 2)
        | _bitnum_intl(out, 20, 3) | _bitnum_intl(out, 28, 4) | _bitnum_intl(out, 11, 5)
        | _bitnum_intl(out, 27, 6) | _bitnum_intl(out, 16, 7) | _bitnum_intl(out, 0, 8)
        | _bitnum_intl(out, 14, 9) | _bitnum_intl(out, 22, 10) | _bitnum_intl(out, 25, 11)
        | _bitnum_intl(out, 4, 12) | _bitnum_intl(out, 17, 13) | _bitnum_intl(out, 30, 14)
        | _bitnum_intl(out, 9, 15) | _bitnum_intl(out, 1, 16) | _bitnum_intl(out, 7, 17)
        | _bitnum_intl(out, 23, 18) | _bitnum_intl(out, 13, 19) | _bitnum_intl(out, 31, 20)
        | _bitnum_intl(out, 26, 21) | _bitnum_intl(out, 2, 22) | _bitnum_intl(out, 8, 23)
        | _bitnum_intl(out, 18, 24) | _bitnum_intl(out, 12, 25) | _bitnum_intl(out, 29, 26)
        | _bitnum_intl(out, 5, 27) | _bitnum_intl(out, 21, 28) | _bitnum_intl(out, 10, 29)
        | _bitnum_intl(out, 3, 30) | _bitnum_intl(out, 24, 31)
    )


def _des_crypt_block(block: bytes | bytearray, subkeys: list[list[int]]) -> bytearray:
    s0, s1 = _initial_permutation(block)
    for idx in range(15):
        prev_s1 = s1
        s1 = _feistel(s1, subkeys[idx]) ^ s0
        s0 = prev_s1
    s0 = _feistel(s1, subkeys[15]) ^ s0
    return _inverse_permutation(s0, s1)


def _key_schedule(key: bytes, mode: int) -> list[list[int]]:
    schedule = [[0] * 6 for _ in range(16)]
    c = sum(_bitnum(key, _KEY_PERM_C[i], 31 - i) for i in range(28))
    d = sum(_bitnum(key, _KEY_PERM_D[i], 31 - i) for i in range(28))
    for i in range(16):
        shift = _KEY_RND_SHIFT[i]
        c = ((c << shift) | (c >> (28 - shift))) & 0xFFFFFFF0
        d = ((d << shift) | (d >> (28 - shift))) & 0xFFFFFFF0
        togen = 15 - i if mode == _DECRYPT else i
        row = schedule[togen]
        for j in range(24):
            row[j // 8] |= _bitnum_intr(c, _KEY_COMPRESSION[j], 7 - (j % 8))
        for j in range(24, 48):
            row[j // 8] |= _bitnum_intr(d, _KEY_COMPRESSION[j] - 27, 7 - (j % 8))
    return schedule


_DECRYPT_SCHEDULE: list[list[list[int]]] | None = None


def _get_decrypt_schedule() -> list[list[list[int]]]:
    global _DECRYPT_SCHEDULE
    if _DECRYPT_SCHEDULE is None:
        _DECRYPT_SCHEDULE = [
            _key_schedule(_QRC_KEY[16:24], _DECRYPT),
            _key_schedule(_QRC_KEY[8:16], _ENCRYPT),
            _key_schedule(_QRC_KEY[0:8], _DECRYPT),
        ]
    return _DECRYPT_SCHEDULE


def decrypt_qrc_hex(encrypted_hex: str) -> str:
    """将 QQ 音乐 GetPlayLyricInfo 返回的十六进制 QRC/翻译密文解密为 UTF-8 明文。"""
    text = str(encrypted_hex or "").strip()
    if not text:
        return ""
    if "[" in text and not re.fullmatch(r"[0-9a-fA-F]+", text):
        return text
    raw = bytes.fromhex(text)
    if len(raw) < 8:
        return ""
    schedule = _get_decrypt_schedule()
    out = bytearray()
    end = (len(raw) // 8) * 8
    for i in range(0, end, 8):
        blk: bytes | bytearray = raw[i : i + 8]
        for stage in schedule:
            blk = _des_crypt_block(blk, stage)
        out.extend(blk)
    return zlib.decompress(bytes(out)).decode("utf-8", errors="ignore")


def extract_qrc_lyric_content(decrypted_xml_or_text: str) -> str:
    """从解密后的 QRC XML (<QrcInfos>...<Lyric_1 LyricContent="..."/>) 中提取纯 QRC 正文。"""
    text = str(decrypted_xml_or_text or "").strip()
    if not text:
        return ""
    if "<Lyric_1" not in text and "LyricContent=" not in text:
        return text
    # 优先正则提取（QQ 音乐 QRC XML 的 LyricContent 属性内常含未转义的双引号/换行，ET.fromstring 易失败或将换行折叠成空格）
    m = re.search(r'LyricContent="([\s\S]*?)"\s*/?>', text)
    if m:
        return html.unescape(m.group(1))
    m2 = re.search(r'LyricContent="([\s\S]*)"', text)
    if m2:
        return html.unescape(m2.group(1))
    try:
        root = ET.fromstring(text)
        for elem in root.iter():
            content = elem.attrib.get("LyricContent")
            if content:
                return html.unescape(content)
    except Exception:
        pass
    return text


def parse_qrc_lines(raw_qrc: str, raw_tlyric: str = "") -> list[dict[str, Any]]:
    """解析 QQ 音乐 QRC 逐字歌词，返回与 Apple TTML / 网易云 YRC 统一结构的行列表。

    格式示例：[12340,3200]今(12340,400)夜(12740,500)有(13240,300)风(13540,900)
    """
    content = extract_qrc_lyric_content(raw_qrc)
    if not content or not content.strip():
        return []

    line_re = re.compile(r"^\[(\d+),(\d+)\](.*)$")
    word_re = re.compile(r"([^(]*?)\((\d+),(\d+)\)")

    t_lines = parse_lrc_lines(raw_tlyric) if raw_tlyric else []
    trans_map = {item["time_ms"]: item["text"] for item in t_lines}
    trans_times = sorted(trans_map.keys())

    def _find_trans(t_ms: int) -> str:
        if t_ms in trans_map:
            return trans_map[t_ms]
        best = ""
        best_diff = 450
        for tt in trans_times:
            diff = abs(tt - t_ms)
            if diff <= best_diff:
                best_diff = diff
                best = trans_map[tt]
            elif tt > t_ms + best_diff:
                break
        return best

    lines: list[dict[str, Any]] = []
    for raw_line in content.splitlines():
        s = raw_line.strip()
        if not s:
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
            w_txt = wm.group(1)
            w_start = int(wm.group(2))
            w_dur = int(wm.group(3))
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
            plain = re.sub(r"\(\d+,\d+\)", "", body).strip()
            if not plain:
                continue
            full_text = plain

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
            "text": html.unescape(full_text),
            "ttext": html.unescape(ttext),
        }
        if end_ms > start_ms:
            row["end_ms"] = end_ms
            row["end_sec"] = round(end_ms / 1000.0, 3)
        if len(words) >= 2:
            row["words"] = words
        lines.append(row)

    lines.sort(key=lambda x: x["time_ms"])
    return lines
