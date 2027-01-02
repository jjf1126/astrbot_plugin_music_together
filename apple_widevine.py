"""纯 Python Widevine L3 CDM + ISO BMFF (CENC/CBCS) 音频流解密模块。

用于在未启用或不可用原生 Apple Wrapper 时，仅凭 Apple Music 网页版
`media-user-token` 获取并解密完整 256kbps AAC (28:ctrp256) 音频流：
1. 零第三方二进制 / 零 protobuf 依赖，仅使用标准库与插件已安装的 `pycryptodome`；
2. 完整实现 Widevine LicenseRequest 构造、RSA-PSS(SHA-1) 签名、
   RSA-OAEP(SHA-1) 会话密钥解包、AES-CMAC 密钥派生、AES-CBC 内容密钥解包；
3. 完整实现 ISO BMFF fragmented MP4 的 `cenc`（AES-128-CTR）与 `cbcs`（AES-128-CBC pattern）
   逐样本解密、去 `sinf` 与 `enca -> mp4a` 还原，支持明文与加密分段混排。
"""
from __future__ import annotations

import base64
import os
import re
import struct
import time
from typing import Any
from urllib.parse import urljoin

from Crypto.Cipher import AES, PKCS1_OAEP
from Crypto.Hash import CMAC, SHA1
from Crypto.PublicKey import RSA
from Crypto.Signature import pss
from Crypto.Util import Counter
from Crypto.Util.Padding import unpad

APPLE_WEB_PLAYBACK_URL = "https://play.music.apple.com/WebObjects/MZPlay.woa/wa/webPlayback"
APPLE_WIDEVINE_LICENSE_URL = "https://play.itunes.apple.com/WebObjects/MZPlay.woa/wa/acquireWebPlaybackLicense"
APPLE_WIDEVINE_KEY_SYSTEM = "com.widevine.alpha"
APPLE_WEB_SONG_FLAVOR = "28:ctrp256"
APPLE_WEB_ORIGIN = "https://music.apple.com"
APPLE_WEB_REFERER = "https://music.apple.com/"
APPLE_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)

# 公开社区 Widevine L3 通用测试设备凭据（与 zhaarey/apple-music-downloader 内置默认设备一致）
DEFAULT_WIDEVINE_PRIVATE_KEY_PEM = (
    "-----BEGIN RSA PRIVATE KEY-----\n"
    "MIIEpAIBAAKCAQEA2bO3yvFwNnIHsbDl3MTjKdDsiBWsuZWOGVxInFWAVMp+nffG\n"
    "YlquTKpJurEry95yprcRB3hYhvA5ghsACidcWPDEPVqqRZ7YXLevyUA+Sn2Jxpvt\n"
    "OcwyFHbSwruNxprWOkHCT774O4L/wJUt5x2C4iFCrJByjw0omN8u+EHdavvH7ZPn\n"
    "b3/EZp/cpZa9/+HOkutvBHBvaPp18F8JQhzUQ9MwLuDFTr+QLDB5+Y57Je2tNYDK\n"
    "xD1K+Ed5Ja0A4OKhPKIwPwPre0nt5scjLba3LSAKtKxiGqFtWO4U7Tf1YrdjJv2o\n"
    "9o8Sf8qcnbpzvQ4KwFqehuJnB7+W7mdJJw12PQIDAQABAoIBACE32wOMc6LbI3Fp\n"
    "nKljIYZv6qeZJxHqUBRukGXKZhqKC2fvNsYrMA1irn1eK2CgQL5PkLmjE18DqMLB\n"
    "e/AQsXagxlDWVMTqx/jdzmTW+KpFHZDAmiIHllypBN/R3oA/gBDDl/KzIQ1zn7Kz\n"
    "EJ4DUsVObe4G3HQXfepVo8Udx7tbB7X6wHe2kEgFyY3lPdvubik0C4t4ipSD79y7\n"
    "SfW7XVA5XUQmqN4U2kWM0uSwzd4BA7hqyScJsygf6KgpMWPS2xFZEZQRUpYcBH48\n"
    "E7YqNrrlYP3yaQ+9Jx56kKS0mvv3vUXS7AfUbU8CiHwD9I3BGwswEUueOGGVeXbx\n"
    "tFF8s8ECgYEA97BDcL/bt+r3qJF0dxtMB5ZngJbFx9RdsblYepVpblr2UfxnFttO\n"
    "PoNSKa4W36HuDsun49dkaoABJWdtZs2Hy6q+xvEgozvhMaBVE3spnWnzCT1yTMYL\n"
    "G02uDEl0dPiTg116bVElaswtqMXvnnpbOTMTe7Ig9sWiUW/GH9RM+N8CgYEA4QHb\n"
    "+OA0BfczbVQP9B+plt4mAuu4BDm4GPwq1yXOWo3Ct8Ik+HeY1hqOObpfyQMAza+E\n"
    "e/kP6W8vXpiElGrmiUbTXK4Rzmf+yYeOrvl3D80bFq4GtDNAIQD3jpj6zjlT+Gzw\n"
    "I501gRx5iPl4fSccRSdpoeri7F9ANtc6EEGFyGMCgYEAjMznWYXHGkL47BtbkIW0\n"
    "769BQSj0X4dKh8gsEusylugglDSeSbD7RrASGd175T7A/CorU2rTC3OesyubVlBJ\n"
    "/K4gaykRe5mDh1l0Y3GlE3XyEXObsSb3k1rSMOvkxsWz3X5bJR923MIaxpFWiMlX\n"
    "aCmvzqZQ9NceUZrvjpJ5+xMCgYAJa8KCESEcftUwZqykVA8Nug9tX+E8jA4hPa2t\n"
    "hG+3augUOZTCsn87t7Dsydjo2a9W7Vpmtm7sHzOkik5CyJcOeGCxKLimI8SPO5XF\n"
    "zbwmdTgFIxQ0x1CQETJMTityJwRVCnqjgxmSZlbQXWGmG9UbMCNEHEmUDAjsQuaz\n"
    "d4racQKBgQDR1Y2kalvleYGrhwcA8LTnIh0rYEfAt9YxNmTi5qDKf5QPvUP2v+WO\n"
    "fSB5coUqR8LBweHE5V8JgFt74fdLBqZV/k2z/dI0r+EQWmpZ2uPEC0Khk/Sb9iRD\n"
    "fH7at3PMusrkwZCGZ8beFEAr6icXclV08nPCNGB6WckacfzpAj8Azg==\n"
    "-----END RSA PRIVATE KEY-----"
)

DEFAULT_WIDEVINE_CLIENT_ID_B64 = (
    "CAESmgsK3QMIAhIQeeRrycR5oAnVvSCrdzFrTxivgsKlBiKOAjCCAQoCggEBANmzt8rxcDZyB7Gw5dzE4ynQ7IgVrLmVjhlc"
    "SJxVgFTKfp33xmJarkyqSbqxK8vecqa3EQd4WIbwOYIbAAonXFjwxD1aqkWe2Fy3r8lAPkp9icab7TnMMhR20sK7jcaa1jpB"
    "wk+++DuC/8CVLecdguIhQqyQco8NKJjfLvhB3Wr7x+2T529/xGaf3KWWvf/hzpLrbwRwb2j6dfBfCUIc1EPTMC7gxU6/kCw"
    "wefmOeyXtrTWAysQ9SvhHeSWtAODioTyiMD8D63tJ7ebHIy22ty0gCrSsYhqhbVjuFO039WK3Yyb9qPaPEn/KnJ26c70OCs"
    "BanobiZwe/lu5nSScNdj0CAwEAASjwIkgBUqoBCAEQABqBAQQZhh0LPs5wmuuobaJofVK1k0DjvnNhqvOMfGw0Zlzum4aTAv"
    "asMiyWfhjo/+xmHtsRvK3ek9EOdIB1e2c5azFuScAMS2n7ZGzqA8XBb+UPM46FUeGt7o1jDm/AysaZt4U6Ji8wXl41dWA9kF"
    "/iIK7uThSmb+mhspLLYo3AUiu2hiIgFm8idU4+UvSfVB4JveJ+hqeNbpYuNWkrxlbj9DDjWgYSgAIemDQcy+RKUwwGq59Nha"
    "xYSH3hxSHGCkhcXnjNC0OeV5gBdJQl7uqN90lkF3JxnlvYF3mhux7pZR5jii4KaNG6+vZXEq21irNMnoSxwIlzvpMov7xOvQ"
    "WVm00K+xDkO20ncTC1ClXpmAAHyDXmMeTrzvCLo7tc3USbaImlIWAX92saZojzJ3n9gc+cjBKGqz2AgcsFCigSZ5vpLtz/wE"
    "k5PxIGKJ6OWjEy4D5HZG0p2MYyhM84fUh3TOfuexK1ceWrOfPxCbxSPRi9w0BEaDmixt/K4mIalUFTBJsWxtE6ww38UmFLkt"
    "WoMM8+QLnhxe6jmuVpuchdLtnMPnkAs6XjGrQFCq4CCAESEGnj6Ji7LD+4o7MoHYT4jBQYjtW+kQUijgIwggEKAoIBAQDY9u"
    "m1ifBRIOmkPtDZTqH+CZUBbb0eK0Cn3NHFf8MFUDzPEz+emK/OTub/hNxCJCao//pP5L8tRNUPFDrrvCBMo7Rn+iUb+mA/2y"
    "XiJ6ivqcN9Cu9i5qOU1ygon9SWZRsujFFB8nxVreY5Lzeq0283zn1Cg1stcX4tOHT7utPzFG/ReDFQt0O/GLlzVwB0d1sn3S"
    "KMO4XLjhZdncrtF9jljpg7xjMIlnWJUqxDo7TQkTytJmUl0kcM7bndBLerAdJFGaXc6oSY4eNy/IGDluLCQR3KZEQsy/mLeV"
    "1ggQ44MFr7XOM+rd+4/314q/deQbjHqjWFuVr8iIaKbq+R63ShAgMBAAEo8CISgAMii2Mw6z+Qs1bvvxGStie9tpcgoO2uAt"
    "5Zvv0CDXvrFlwnSbo+qR71Ru2IlZWVSbN5XYSIDwcwBzHjY8rNr3fgsXtSJty425djNQtF5+J2jrAhf3Q2m7EI5aohZGpD2E"
    "0cr+dVj9o8x0uJR2NWR8FVoVQSXZpad3M/4QzBLNto/tz+UKyZwa7Sc/eTQc2+ZcDS3ZEO3lGRsH864Kf/cEGvJRBBqcpJXK"
    "fG+ItqEW1AAPptjuggzmZEzRq5xTGf6or+bXrKjCpBS9G1SOyvCNF1k5z6lG8KsXhgQxL6ADHMoulxvUIihyPY5MpimdXfUd"
    "EQ5HA2EqNiNVNIO4qP007jW51yAeThOry4J22xs8RdkIClOGAauLIl0lLA4flMzW+VfQl5xYxP0E5tuhn0h+844DslU8ZF7U"
    "1dU2QprIApffXD9wgAACk26Rggy8e96z8i86/+YYyZQkc9hIdCAERrgEYCEbByzONrdRDs1MrS/ch1moV5pJv63BIKvQHGvL"
    "kaFgoMY29tcGFueV9uYW1lEgZHb29nbGUaIQoKbW9kZWxfbmFtZRITQU9TUCBvbiBJQSBFbXVsYXRvchoYChFhcmNoaXRlY3"
    "R1cmVfbmFtZRIDeDg2Gh4KC2RldmljZV9uYW1lEg9nZW5lcmljX3g4Nl9hcm0aIgoMcHJvZHVjdF9uYW1lEhJzZGtfZ3Bob2"
    "5lX3g4Nl9hcm0aZAoKYnVpbGRfaW5mbxJWZ29vZ2xlL3Nka19ncGhvbmVfeDg2X2FybS9nZW5lcmljX3g4Nl9hcm06OS9QU1"
    "IxLjE4MDcyMC4xMjIvNjczNjc0Mjp1c2VyZGVidWcvZGV2LWtleXMaHgoUd2lkZXZpbmVfY2RtX3ZlcnNpb24SBjE0LjAuMB"
    "okCh9vZW1fY3J5cHRvX3NlY3VyaXR5X3BhdGNoX2xldmVsEgEwMg4QASAAKA0wAEAASABQAA=="
)

PSSH_BOX_HEADER_SIZE = 32
WIDEVINE_SYSTEM_ID = bytes([
    0xED, 0xEF, 0x8B, 0xA9, 0x79, 0xD6, 0x4A, 0xCE,
    0xA3, 0xC8, 0x27, 0xDC, 0xD5, 0x1D, 0x21, 0xED,
])
_ATTR_RE = re.compile(r'([A-Z0-9\-]+)=("[^"]*"|[^,]*)')


def build_widevine_pssh_from_key_id(key_id_b64: str, content_id: str = "") -> bytes:
    """将 Apple HLS EXT-X-KEY 中携带的 base64 Key ID 包装为标准 Widevine v0 PSSH box。"""
    key_id = base64.b64decode(key_id_b64)
    # 如果本身已经是一个完整 pssh box，直接原样返回
    if len(key_id) >= PSSH_BOX_HEADER_SIZE and key_id[4:8] == b"pssh":
        return key_id
    # WidevineCencHeader:
    #   field 1: Algorithm = 1 (AESCTR)
    #   field 2: repeated bytes key_id
    #   field 3: string provider = ""
    #   field 4: bytes content_id = base64(content_id)
    #   field 6: string policy = ""
    cenc_header = (
        _pb_varint(1, 1)
        + _pb_bytes(2, key_id)
        + _pb_bytes(3, b"")
        + _pb_bytes(4, base64.b64encode(content_id.encode("utf-8")))
        + _pb_bytes(6, b"")
    )
    box_size = PSSH_BOX_HEADER_SIZE + len(cenc_header)
    header = struct.pack(">I4sI16sI", box_size, b"pssh", 0, WIDEVINE_SYSTEM_ID, len(cenc_header))
    return header + cenc_header


# ==================== 轻量级 Protobuf 线格式编解码 ====================

def _encode_varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _pb_varint(field_num: int, value: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(value)


def _pb_bytes(field_num: int, data: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(data)) + data


def _decode_varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    n = len(buf)
    while pos < n:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
        if shift > 70:
            raise ValueError("protobuf varint 溢出")
    raise ValueError("protobuf varint 提前截断")


def _pb_iter_fields(buf: bytes):
    """遍历 protobuf 消息的全部字段，产出 (field_num, wire_type, value)。"""
    pos = 0
    n = len(buf)
    while pos < n:
        tag, pos = _decode_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            val, pos = _decode_varint(buf, pos)
            yield field_num, wire_type, val
        elif wire_type == 1:
            if pos + 8 > n:
                raise ValueError("protobuf fixed64 截断")
            yield field_num, wire_type, buf[pos : pos + 8]
            pos += 8
        elif wire_type == 2:
            length, pos = _decode_varint(buf, pos)
            if pos + length > n:
                raise ValueError("protobuf length-delimited 截断")
            yield field_num, wire_type, buf[pos : pos + length]
            pos += length
        elif wire_type == 5:
            if pos + 4 > n:
                raise ValueError("protobuf fixed32 截断")
            yield field_num, wire_type, buf[pos : pos + 4]
            pos += 4
        else:
            raise ValueError(f"不支持的 protobuf wire_type: {wire_type}")


# ==================== Widevine L3 CDM ====================

class WidevineL3CDM:
    """无 protobuf 编译依赖的 Widevine L3 CDM（构造 LicenseRequest + 解密 License 密钥）。"""

    KEY_TYPE_SIGNING = 1
    KEY_TYPE_CONTENT = 2

    def __init__(
        self,
        private_key_pem: str = DEFAULT_WIDEVINE_PRIVATE_KEY_PEM,
        client_id_bytes: bytes | None = None,
    ) -> None:
        self._rsa_key = RSA.import_key(private_key_pem)
        self._client_id = (
            client_id_bytes
            if client_id_bytes is not None
            else base64.b64decode(DEFAULT_WIDEVINE_CLIENT_ID_B64)
        )

    @staticmethod
    def _new_session_id() -> bytes:
        hex_part = os.urandom(8).hex().upper().encode("ascii")
        return hex_part + b"01" + (b"0" * 14)

    @staticmethod
    def _extract_pssh_payload(pssh: bytes) -> bytes:
        if len(pssh) < PSSH_BOX_HEADER_SIZE:
            raise ValueError(f"PSSH 长度不足: {len(pssh)}")
        # 标准 ISO BMFF pssh box（偏移 4..8 为 b"pssh"）直接跳过 32 字节头
        if pssh[4:8] == b"pssh":
            return pssh[PSSH_BOX_HEADER_SIZE:]
        return pssh

    def build_license_request(self, pssh: bytes) -> tuple[bytes, bytes]:
        """返回 (signed_license_request_bytes, raw_license_request_msg_bytes)。"""
        pssh_payload = self._extract_pssh_payload(pssh)
        session_id = self._new_session_id()
        now_ts = int(time.time())
        nonce = int.from_bytes(os.urandom(4), "big")

        # LicenseRequest.ContentIdentification.WidevinePsshData (field 1 of ContentIdentification)
        #   field 1: bytes pssh_data (WidevineCencHeader serialized bytes)
        #   field 2: enum license_type = 1 (STREAMING / DEFAULT)
        #   field 3: bytes request_id = session_id (32 bytes)
        cenc_id = (
            _pb_bytes(1, pssh_payload)
            + _pb_varint(2, 1)
            + _pb_bytes(3, session_id)
        )
        content_id = _pb_bytes(1, cenc_id)

        # LicenseRequest:
        #   field 1: ClientIdentification client_id
        #   field 2: ContentIdentification content_id
        #   field 3: RequestType type = 1 (NEW)
        #   field 4: int64/uint32 request_time
        #   field 6: ProtocolVersion protocol_version = 21 (CURRENT / VERSION_2_1)
        #   field 7: uint32 key_control_nonce
        request_msg = (
            _pb_bytes(1, self._client_id)
            + _pb_bytes(2, content_id)
            + _pb_varint(3, 1)
            + _pb_varint(4, now_ts)
            + _pb_varint(6, 21)
            + _pb_varint(7, nonce)
        )

        # RSA-PSS (SHA-1, salt_length = hash_size = 20)
        digest = SHA1.new(request_msg)
        signer = pss.new(self._rsa_key, salt_bytes=20)
        signature = signer.sign(digest)

        # SignedMessage (SignedLicenseRequest):
        #   field 1: type = 1 (LICENSE_REQUEST)
        #   field 2: msg = request_msg
        #   field 3: signature = signature
        signed_req = (
            _pb_varint(1, 1)
            + _pb_bytes(2, request_msg)
            + _pb_bytes(3, signature)
        )
        return signed_req, request_msg

    @staticmethod
    def derive_encryption_key(session_key: bytes, request_msg: bytes) -> bytes:
        """AES-CMAC(session_key, 0x01 || 'ENCRYPTION' || 0x00 || request_msg || uint32be(128))。"""
        context = b"\x01ENCRYPTION\x00" + request_msg + b"\x00\x00\x00\x80"
        cobj = CMAC.new(session_key, ciphermod=AES)
        cobj.update(context)
        return cobj.digest()

    def decrypt_license_keys(self, request_msg: bytes, license_response: bytes) -> list[dict[str, Any]]:
        """解包 SignedMessage(LICENSE)，返回 [{'id': bytes, 'type': int, 'value': bytes}, ...]。"""
        license_msg_bytes = b""
        enc_session_key = b""
        for fnum, wtype, val in _pb_iter_fields(license_response):
            if fnum == 2 and wtype == 2:
                license_msg_bytes = val
            elif fnum == 4 and wtype == 2:
                enc_session_key = val

        if not license_msg_bytes or not enc_session_key:
            raise ValueError("Widevine 许可响应缺少 msg 或 session_key")

        oaep = PKCS1_OAEP.new(self._rsa_key, hashAlgo=SHA1)
        session_key = oaep.decrypt(enc_session_key)
        enc_key = self.derive_encryption_key(session_key, request_msg)

        keys: list[dict[str, Any]] = []
        for fnum, wtype, val in _pb_iter_fields(license_msg_bytes):
            if fnum != 3 or wtype != 2:
                continue
            kid = b""
            iv = b""
            wrapped_key = b""
            key_type = 0
            for kf, kw, kv in _pb_iter_fields(val):
                if kf == 1 and kw == 2:
                    kid = kv
                elif kf == 2 and kw == 2:
                    iv = kv
                elif kf == 3 and kw == 2:
                    wrapped_key = kv
                elif kf == 4 and kw == 0:
                    key_type = int(kv)
            if not iv or not wrapped_key:
                continue
            if len(iv) != 16 or (len(wrapped_key) % 16) != 0:
                continue
            plain = unpad(AES.new(enc_key, AES.MODE_CBC, iv).decrypt(wrapped_key), 16)
            keys.append({"id": kid, "type": key_type, "value": plain})
        return keys

    def extract_content_key(self, request_msg: bytes, license_response: bytes) -> bytes:
        keys = self.decrypt_license_keys(request_msg, license_response)
        content_key = b""
        for k in keys:
            if k["type"] == self.KEY_TYPE_CONTENT:
                content_key = k["value"]
        if not content_key:
            raise ValueError("Widevine 许可中不包含 CONTENT 类型内容密钥")
        return content_key


# ==================== HLS Media Playlist 解析 ====================

def parse_widevine_media_playlist(playlist_url: str, playlist_text: str) -> dict[str, Any]:
    """解析 Apple Music 256kbps AAC 媒体播放列表，提取 Widevine Key URI 与分段 URL 列表。"""
    key_uri = ""
    fallback_key_uri = ""
    has_any_key = False
    init_uri = ""
    segments: list[str] = []

    for raw_line in str(playlist_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-KEY:"):
            attrs = {m.group(1): m.group(2).strip('"') for m in _ATTR_RE.finditer(line[len("#EXT-X-KEY:") :])}
            method = attrs.get("METHOD", "").upper()
            if method and method != "NONE":
                has_any_key = True
                uri = attrs.get("URI", "")
                kf = attrs.get("KEYFORMAT", "").lower()
                if "edef8ba9-79d6-4ace-a3c8-27dcd51d21ed" in kf or "widevine" in kf:
                    key_uri = uri
                elif uri:
                    fallback_key_uri = uri
        elif line.startswith("#EXT-X-MAP:"):
            attrs = {m.group(1): m.group(2).strip('"') for m in _ATTR_RE.finditer(line[len("#EXT-X-MAP:") :])}
            if attrs.get("URI"):
                init_uri = urljoin(playlist_url, attrs["URI"])
        elif not line.startswith("#"):
            segments.append(urljoin(playlist_url, line))

    chosen_key_uri = key_uri or fallback_key_uri
    if has_any_key and not chosen_key_uri:
        raise ValueError("播放列表声明了加密但未找到可用的 Widevine Key URI")
    if not init_uri:
        raise ValueError("播放列表缺少 EXT-X-MAP 初始化分片")

    key_payload = ""
    if chosen_key_uri:
        if "," not in chosen_key_uri:
            raise ValueError(f"无效的 Widevine Key URI: {chosen_key_uri[:48]}")
        _, key_payload = chosen_key_uri.split(",", 1)

    # 某些 Apple CDN 链接在 query 带 accessKey，确保相对 URI 继承 query
    if "?" in playlist_url:
        q = playlist_url.split("?", 1)[1]
        if "?" not in init_uri:
            init_uri = f"{init_uri}?{q}"
        segments = [f"{u}?{q}" if "?" not in u else u for u in segments]

    return {
        "key_uri": chosen_key_uri,
        "key_payload_b64": key_payload,
        "encrypted": bool(key_payload),
        "init_url": init_uri,
        "segment_urls": segments,
        "stream_urls": [init_uri] + segments,
    }


# ==================== ISO BMFF (CENC / CBCS) 解密器 ====================

def _iter_mp4_boxes(buf: bytes | bytearray, start: int = 0, end: int | None = None):
    if end is None:
        end = len(buf)
    cur = start
    while cur + 8 <= end:
        (sz,) = struct.unpack_from(">I", buf, cur)
        btype = bytes(buf[cur + 4 : cur + 8])
        if sz == 1:
            if cur + 16 > end:
                return
            (sz,) = struct.unpack_from(">Q", buf, cur + 8)
            hdr = 16
        elif sz == 0:
            yield cur, end - cur, btype, 8
            return
        else:
            hdr = 8
        if sz < hdr or cur + sz > end:
            return
        yield cur, sz, btype, hdr
        cur += sz


def _find_child(buf: bytes | bytearray, target: bytes, start: int, end: int):
    for off, sz, bt, hdr in _iter_mp4_boxes(buf, start, end):
        if bt == target:
            return off, sz, bt, hdr
    return None


def _parse_tenc(buf: bytes | bytearray, payload_off: int, end_off: int) -> dict[str, Any]:
    """解析 sinf.schi.tenc：支持 version 0 与 version 1（pattern + constant IV）。"""
    if payload_off + 24 > end_off:
        return {}
    version = buf[payload_off]
    # payload_off + 4: reserved(1), byte5(crypt<<4 | skip for v1), is_protected(1), per_sample_iv_size(1), kid(16)
    crypt_skip = buf[payload_off + 5]
    crypt_byte_block = (crypt_skip >> 4) & 0x0F if version >= 1 else 0
    skip_byte_block = crypt_skip & 0x0F if version >= 1 else 0
    is_protected = buf[payload_off + 6]
    per_sample_iv_size = buf[payload_off + 7]
    kid = bytes(buf[payload_off + 8 : payload_off + 24])
    constant_iv = b""
    if per_sample_iv_size == 0 and payload_off + 25 <= end_off:
        civ_len = buf[payload_off + 24]
        if payload_off + 25 + civ_len <= end_off:
            constant_iv = bytes(buf[payload_off + 25 : payload_off + 25 + civ_len])
    return {
        "version": version,
        "crypt_byte_block": crypt_byte_block,
        "skip_byte_block": skip_byte_block,
        "is_protected": is_protected,
        "per_sample_iv_size": per_sample_iv_size,
        "kid": kid,
        "constant_iv": constant_iv,
    }


def _parse_senc(buf: bytes | bytearray, payload_off: int, end_off: int, iv_size: int) -> list[tuple[bytes, list[tuple[int, int]]]]:
    """解析 traf.senc，返回每个 sample 的 (iv, [(clear_bytes, enc_bytes), ...])。"""
    if payload_off + 8 > end_off:
        return []
    (flags_word,) = struct.unpack_from(">I", buf, payload_off)
    flags = flags_word & 0x00FFFFFF
    use_subsamples = bool(flags & 0x000002)
    (sample_count,) = struct.unpack_from(">I", buf, payload_off + 4)
    cur = payload_off + 8
    entries: list[tuple[bytes, list[tuple[int, int]]]] = []
    for _ in range(sample_count):
        if cur + iv_size > end_off:
            break
        iv = bytes(buf[cur : cur + iv_size]) if iv_size > 0 else b""
        cur += iv_size
        subs: list[tuple[int, int]] = []
        if use_subsamples:
            if cur + 2 > end_off:
                break
            (sub_count,) = struct.unpack_from(">H", buf, cur)
            cur += 2
            for _ in range(sub_count):
                if cur + 6 > end_off:
                    break
                clear_len, enc_len = struct.unpack_from(">HI", buf, cur)
                cur += 6
                subs.append((clear_len, enc_len))
        entries.append((iv, subs))
    return entries


def _parse_sample_sizes_from_traf(
    buf: bytes | bytearray,
    traf_start: int,
    traf_end: int,
    trex_default_size: int,
) -> list[int]:
    tfhd = _find_child(buf, b"tfhd", traf_start, traf_end)
    default_size = trex_default_size
    if tfhd is not None:
        off, sz, _, hdr = tfhd
        p = off + hdr
        (flags_word,) = struct.unpack_from(">I", buf, p)
        flags = flags_word & 0x00FFFFFF
        c = p + 8
        if flags & 0x000001:
            c += 8
        if flags & 0x000002:
            c += 4
        if flags & 0x000008:
            c += 4
        if flags & 0x000010:
            (default_size,) = struct.unpack_from(">I", buf, c)

    sizes: list[int] = []
    for off, sz, bt, hdr in _iter_mp4_boxes(buf, traf_start, traf_end):
        if bt != b"trun":
            continue
        p = off + hdr
        (flags_word,) = struct.unpack_from(">I", buf, p)
        flags = flags_word & 0x00FFFFFF
        (count,) = struct.unpack_from(">I", buf, p + 4)
        c = p + 8
        if flags & 0x000001:
            c += 4
        if flags & 0x000004:
            c += 4
        for _ in range(count):
            if flags & 0x000100:
                c += 4
            if flags & 0x000200:
                (entry_sz,) = struct.unpack_from(">I", buf, c)
                c += 4
            else:
                entry_sz = default_size
            if flags & 0x000400:
                c += 4
            if flags & 0x000800:
                c += 4
            sizes.append(int(entry_sz))
    return sizes


def _decrypt_block_cenc(data: bytes, key: bytes, iv: bytes, subsamples: list[tuple[int, int]]) -> bytes:
    """AES-128-CTR 解密（CENC 规范：8 字节 IV 右补 8 字节 0 作为 128 位初始计数器）。"""
    iv16 = iv.ljust(16, b"\x00")[:16]
    init_val = int.from_bytes(iv16, "big")
    ctr = Counter.new(128, initial_value=init_val)
    cipher = AES.new(key, AES.MODE_CTR, counter=ctr)
    if not subsamples:
        return cipher.decrypt(data)
    out = bytearray()
    pos = 0
    for clear_len, enc_len in subsamples:
        out.extend(data[pos : pos + clear_len])
        pos += clear_len
        if enc_len:
            out.extend(cipher.decrypt(data[pos : pos + enc_len]))
            pos += enc_len
    if pos < len(data):
        out.extend(data[pos:])
    return bytes(out)


def _decrypt_cbcs_range(data: bytes, key: bytes, iv: bytes, crypt_blocks: int, skip_blocks: int) -> bytes:
    """AES-128-CBC pattern 解密（CBCS 规范：音频常为 full-sample 0:0，尾部不足 16 字节保持明文）。"""
    iv16 = iv.ljust(16, b"\x00")[:16]
    n = len(data)
    full_len = (n // 16) * 16
    if full_len == 0:
        return data
    # crypt=0 & skip=0 表示全部完整 16 字节块连续 CBC 解密（CENC 3rd Ed. §10.4.2）
    if crypt_blocks == 0 and skip_blocks == 0:
        cipher = AES.new(key, AES.MODE_CBC, iv16)
        return cipher.decrypt(data[:full_len]) + data[full_len:]

    out = bytearray(data)
    cipher = AES.new(key, AES.MODE_CBC, iv16)
    pos = 0
    c_bytes = max(1, crypt_blocks) * 16
    s_bytes = skip_blocks * 16
    while pos + 16 <= full_len:
        chunk_len = min(c_bytes, full_len - pos)
        out[pos : pos + chunk_len] = cipher.decrypt(bytes(out[pos : pos + chunk_len]))
        pos += chunk_len + s_bytes
    return bytes(out)


def _decrypt_block_cbcs(
    data: bytes,
    key: bytes,
    iv: bytes,
    subsamples: list[tuple[int, int]],
    crypt_blocks: int,
    skip_blocks: int,
) -> bytes:
    if not subsamples:
        return _decrypt_cbcs_range(data, key, iv, crypt_blocks, skip_blocks)
    out = bytearray()
    pos = 0
    for clear_len, enc_len in subsamples:
        out.extend(data[pos : pos + clear_len])
        pos += clear_len
        if enc_len:
            out.extend(_decrypt_cbcs_range(data[pos : pos + enc_len], key, iv, crypt_blocks, skip_blocks))
            pos += enc_len
    if pos < len(data):
        out.extend(data[pos:])
    return bytes(out)


def decrypt_cenc_fmp4(raw_mp4: bytes, key: bytes) -> bytes:
    """将 Widevine 加密的 fragmented MP4（支持 cenc / cbcs）原地解密为标准明文 MP4。"""
    if len(key) != 16:
        raise ValueError(f"AES-128 内容密钥长度必须为 16 字节，实际 {len(key)}")
    output = bytearray(raw_mp4)
    snapshot = bytes(output)

    # 1) 读取 trex 默认样本大小
    trex_default_size = 0
    moov = _find_child(snapshot, b"moov", 0, len(snapshot))
    if moov is None:
        raise ValueError("MP4 缺少 moov box")
    mvex = _find_child(snapshot, b"mvex", moov[0] + moov[3], moov[0] + moov[1])
    if mvex is not None:
        trex = _find_child(snapshot, b"trex", mvex[0] + mvex[3], mvex[0] + mvex[1])
        if trex is not None and trex[0] + trex[3] + 20 <= trex[0] + trex[1]:
            _, _, _, trex_default_size, _ = struct.unpack_from(">IIIII", snapshot, trex[0] + trex[3] + 4)

    # 2) 从 moov.trak.mdia.minf.stbl.stsd 中定位 sinf，提取 scheme(cenc/cbcs)、tenc 参数与原始编解码四字符码
    stsd_path = (b"moov", b"trak", b"mdia", b"minf", b"stbl", b"stsd")
    ancestors: list[tuple[int, int, bytes, int]] = []
    cs, ce = 0, len(output)
    for target in stsd_path:
        found = _find_child(output, target, cs, ce)
        if found is None:
            raise ValueError(f"MP4 缺少 {target!r} box")
        ancestors.append(found)
        cs = found[0] + found[3] + (8 if target == b"stsd" else 0)
        ce = found[0] + found[1]

    scheme = b"cenc"
    tenc_info: dict[str, Any] = {"per_sample_iv_size": 8, "constant_iv": b"", "crypt_byte_block": 0, "skip_byte_block": 0}

    stsd_off, stsd_sz, _, stsd_hdr = ancestors[-1]
    entry_cur = stsd_off + stsd_hdr + 8
    stsd_end = stsd_off + stsd_sz
    sinf_removals: list[tuple[int, int, int, bytes]] = []  # (entry_cur, entry_size, sinf_off, sinf_sz, actual_codec)

    while entry_cur + 8 <= stsd_end:
        (entry_sz,) = struct.unpack_from(">I", output, entry_cur)
        if entry_sz < 36 or entry_cur + entry_sz > stsd_end:
            break
        entry_type = bytes(output[entry_cur + 4 : entry_cur + 8])
        if entry_type == b"enca":
            actual_codec = b"mp4a"
            sinf = _find_child(output, b"sinf", entry_cur + 36, entry_cur + entry_sz)
            if sinf is not None:
                s_off, s_sz, _, s_hdr = sinf
                frma = _find_child(output, b"frma", s_off + s_hdr, s_off + s_sz)
                if frma is not None and frma[1] - frma[3] >= 4:
                    fmt = bytes(output[frma[0] + frma[3] : frma[0] + frma[3] + 4])
                    if len(fmt) == 4 and fmt.isascii():
                        actual_codec = fmt
                schm = _find_child(output, b"schm", s_off + s_hdr, s_off + s_sz)
                if schm is not None and schm[1] - schm[3] >= 8:
                    scheme = bytes(output[schm[0] + schm[3] + 4 : schm[0] + schm[3] + 8])
                schi = _find_child(output, b"schi", s_off + s_hdr, s_off + s_sz)
                if schi is not None:
                    tenc = _find_child(output, b"tenc", schi[0] + schi[3], schi[0] + schi[1])
                    if tenc is not None:
                        tenc_info = _parse_tenc(output, tenc[0] + tenc[3], tenc[0] + tenc[1])
                sinf_removals.append((entry_cur, entry_sz, s_off, s_sz, actual_codec))
            else:
                output[entry_cur + 4 : entry_cur + 8] = actual_codec
        entry_cur += entry_sz

    # 3) 先解密所有 moof+mdat 分片（偏移尚未因删除 sinf 发生变化）
    iv_size = int(tenc_info.get("per_sample_iv_size", 8))
    const_iv = bytes(tenc_info.get("constant_iv") or b"")
    crypt_blocks = int(tenc_info.get("crypt_byte_block") or 0)
    skip_blocks = int(tenc_info.get("skip_byte_block") or 0)

    top_boxes = list(_iter_mp4_boxes(snapshot))
    for i, (off, sz, bt, hdr) in enumerate(top_boxes):
        if bt != b"moof":
            continue
        if i + 1 >= len(top_boxes) or top_boxes[i + 1][2] != b"mdat":
            continue
        mdat_off, mdat_sz, _, mdat_hdr = top_boxes[i + 1]
        mdat_cur = mdat_off + mdat_hdr
        mdat_end = mdat_off + mdat_sz

        for t_off, t_sz, t_bt, t_hdr in _iter_mp4_boxes(snapshot, off + hdr, off + sz):
            if t_bt != b"traf":
                continue
            traf_start = t_off + t_hdr
            traf_end = t_off + t_sz
            sample_sizes = _parse_sample_sizes_from_traf(snapshot, traf_start, traf_end, trex_default_size)
            senc = _find_child(snapshot, b"senc", traf_start, traf_end)
            if senc is None:
                # 某些流开头的分片为明文（无 senc box），直接跳过推进 mdat 游标
                mdat_cur += sum(sample_sizes)
                continue
            senc_entries = _parse_senc(snapshot, senc[0] + senc[3], senc[0] + senc[1], iv_size)
            for idx, sample_sz in enumerate(sample_sizes):
                if mdat_cur + sample_sz > mdat_end:
                    raise ValueError(f"MP4 sample 越界: cursor={mdat_cur}, size={sample_sz}, end={mdat_end}")
                if idx < len(senc_entries):
                    iv, subs = senc_entries[idx]
                    eff_iv = iv if iv else const_iv
                    if eff_iv:
                        raw_sample = bytes(snapshot[mdat_cur : mdat_cur + sample_sz])
                        if scheme == b"cbcs":
                            plain = _decrypt_block_cbcs(raw_sample, key, eff_iv, subs, crypt_blocks, skip_blocks)
                        else:
                            plain = _decrypt_block_cenc(raw_sample, key, eff_iv, subs)
                        output[mdat_cur : mdat_cur + sample_sz] = plain
                mdat_cur += sample_sz

            # 中和 senc/saiz/saio，避免 ffmpeg/浏览器误判为仍加密
            for c_off, c_sz, c_bt, c_hdr in _iter_mp4_boxes(snapshot, traf_start, traf_end):
                if c_bt in (b"senc", b"saiz", b"saio"):
                    output[c_off + 4 : c_off + 8] = b"free"
                    output[c_off + c_hdr : c_off + c_sz] = b"\x00" * (c_sz - c_hdr)

    # 中和顶层或 moov 下的 pssh box（改为 free，不改变文件偏移）
    for p_off, p_sz, p_bt, p_hdr in _iter_mp4_boxes(snapshot, moov[0] + moov[3], moov[0] + moov[1]):
        if p_bt == b"pssh":
            output[p_off + 4 : p_off + 8] = b"free"
            output[p_off + p_hdr : p_off + p_sz] = b"\x00" * (p_sz - p_hdr)

    # 4) 最后倒序移除 stsd 中的 sinf 并更新祖先 box 大小（同时把 enca 改回 mp4a/alac）
    total_removed = 0
    for entry_cur, entry_sz, s_off, s_sz, actual_codec in reversed(sinf_removals):
        output[entry_cur + 4 : entry_cur + 8] = actual_codec
        del output[s_off : s_off + s_sz]
        struct.pack_into(">I", output, entry_cur, entry_sz - s_sz)
        total_removed += s_sz

    if total_removed:
        for a_off, a_sz, _, _ in ancestors:
            struct.pack_into(">I", output, a_off, a_sz - total_removed)

    return bytes(output)
