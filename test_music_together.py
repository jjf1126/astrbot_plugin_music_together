"""一起听歌插件测试：加密、LRC 歌词解析、状态机与自动推荐续播、FastAPI 端点及真实网易云接口连通性。"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

PLUGINS_ROOT = str(Path(__file__).resolve().parent.parent)
if PLUGINS_ROOT not in sys.path:
    sys.path.insert(0, PLUGINS_ROOT)

from astrbot_plugin_music_together.netease_client import (
    NeteaseClient,
    eapi_encrypt,
    normalize_track,
    parse_cookie_str,
    parse_lrc_lines,
    weapi_encrypt,
)
from astrbot_plugin_music_together.music_service import MusicRoomService


def test_encrypt_and_cookie_parse():
    w = weapi_encrypt({"s": "稻香", "type": 1})
    assert "params" in w and "encSecKey" in w
    assert len(w["encSecKey"]) == 256

    e = eapi_encrypt("/api/song/enhance/player/url/v1", {"ids": "[186016]", "level": "exhigh"})
    assert "params" in e and len(e["params"]) > 32

    ck = parse_cookie_str("Cookie: MUSIC_U=abc123; __csrf=xyz999")
    assert ck["MUSIC_U"] == "abc123"
    assert ck["__csrf"] == "xyz999"


def test_parse_lrc_with_translation():
    raw = "[00:01.50]First line\n[00:05.20]Second line\n"
    trans = "[00:01.50]第一句\n[00:05.35]第二句\n"
    lines = parse_lrc_lines(raw, trans)
    assert len(lines) == 2
    assert lines[0]["text"] == "First line"
    assert lines[0]["ttext"] == "第一句"
    assert lines[1]["ttext"] == "第二句"


def test_normalize_track():
    t = normalize_track(
        {
            "id": 123456,
            "name": "测试歌",
            "ar": [{"name": "歌手A"}, {"name": "歌手B"}],
            "al": {"name": "测试专辑", "picUrl": "http://p1.music.126.net/a.jpg"},
            "dt": 215000,
            "fee": 1,
        }
    )
    assert t["id"] == "123456"
    assert t["artist"] == "歌手A / 歌手B"
    assert t["cover"].startswith("https://")
    assert t["vip"] is True
    assert t["duration_sec"] == 215.0


@pytest.mark.asyncio
async def test_room_auto_recommend_and_context(tmp_path: Path):
    room = MusicRoomService(
        data_dir=tmp_path,
        default_quality="exhigh",
        auto_recommend_enabled=True,
        import_cookie_from_link_parser=False,
    )
    room.client.get_lyrics = AsyncMock(
        return_value={
            "song_id": "101",
            "lines": [
                {"time_ms": 0, "time_sec": 0.0, "text": "前奏慢慢响起", "ttext": ""},
                {"time_ms": 12000, "time_sec": 12.0, "text": "今晚的风很轻", "ttext": ""},
                {"time_ms": 24000, "time_sec": 24.0, "text": "星光落进眼睛", "ttext": ""},
            ],
            "instrumental": False,
        }
    )
    room.client.get_song_url = AsyncMock(
        return_value={"ok": True, "song_id": "101", "url": "https://example.com/a.mp3", "level": "exhigh", "br": 320000, "is_trial": False, "type": "mp3"}
    )
    room.client.get_similar_songs = AsyncMock(
        return_value=[
            {"id": "202", "name": "相似推荐歌", "artist": "歌手B", "album": "专辑B", "cover": "", "duration_sec": 190.0, "vip": False}
        ]
    )
    room.client.get_personal_fm = AsyncMock(return_value=[])
    room.client.get_daily_recommend = AsyncMock(return_value=[])

    t1 = {"id": "101", "name": "第一首歌", "artist": "歌手A", "album": "专辑A", "cover": "", "duration_sec": 180.0, "vip": False}
    await room.play_track(t1, actor="测试")
    await room.seek(13.0, actor="测试")

    ctx = room.build_llm_context_block()
    assert "第一首歌" in ctx
    assert "今晚的风很轻" in ctx
    assert "▶ [" in ctx

    # 队列仅一首，播完下一首应自动拉取相似推荐
    nxt = await room.next_track(actor="测试", ended_naturally=True)
    assert nxt["ok"] is True
    assert nxt["appended_recommend"] >= 1
    assert room.current_track["id"] == "202"


@pytest.mark.asyncio
async def test_quality_default_lossless_and_auto_downgrade(tmp_path: Path):
    """默认无损；无权限/无无损音源时自动降级取最高可用完整音质，且支持实时切换。"""
    room = MusicRoomService(
        data_dir=tmp_path,
        import_cookie_from_link_parser=False,
    )
    assert room.default_quality == "lossless"

    # 模拟：请求 lossless 返回空，降级到 exhigh 时拿到完整音源
    async def fake_request(sid: str, level: str):
        if level == "lossless":
            return None
        if level == "exhigh":
            return {"url": "https://example.com/exhigh.mp3", "br": 320000, "type": "mp3", "level": "exhigh", "is_trial": False}
        return {"url": "https://example.com/std.mp3", "br": 128000, "type": "mp3", "level": "standard", "is_trial": False}

    room.client._request_song_url_once = fake_request  # type: ignore[method-assign]
    info = await room.client.get_song_url("101", level="lossless")
    assert info["ok"] is True
    assert info["requested_level"] == "lossless"
    assert info["level"] == "exhigh"
    assert info["downgraded"] is True
    assert info["mime_type"] == "audio/mpeg"

    # 模拟：无损返回试听片段，降级到 standard 拿到完整版时应选完整版
    room.client._url_cache.clear()
    async def fake_request_trial(sid: str, level: str):
        if level in ("lossless", "exhigh", "higher"):
            return {"url": f"https://example.com/{level}_trial.mp3", "br": 320000, "type": "mp3", "level": level, "is_trial": True}
        return {"url": "https://example.com/std_full.mp3", "br": 128000, "type": "mp3", "level": "standard", "is_trial": False}

    room.client._request_song_url_once = fake_request_trial  # type: ignore[method-assign]
    info2 = await room.client.get_song_url("102", level="lossless")
    assert info2["level"] == "standard"
    assert info2["is_trial"] is False
    assert info2["downgraded"] is True

    # 切换音质接口应更新状态并持久化
    res = await room.set_modes(quality="hires", actor="测试")
    assert res["ok"] is True
    assert res["quality"] == "hires"
    assert room.default_quality == "hires"


@pytest.mark.asyncio
async def test_live_netease_connectivity():
    """真实联网验证网易云搜索、歌词、音频直链与复用 Cookie 账号态。"""
    cookie = os.environ.get("NETEASE_TEST_COOKIE", "").strip()

    client = NeteaseClient(cookie=cookie)
    try:
        songs = await client.search_songs("稻香 周杰伦", limit=3)
        assert len(songs) >= 1
        sid = songs[0]["id"]

        lrc = await client.get_lyrics(sid)
        assert isinstance(lrc.get("lines"), list)

        url_info = await client.get_song_url(sid, level="lossless")
        assert url_info.get("ok") is True and str(url_info.get("url", "")).startswith("https://")
        assert url_info.get("requested_level") == "lossless"

        simi = await client.get_similar_songs(sid)
        assert isinstance(simi, list)

        if client.has_login_cookie:
            acc = await client.get_account_status()
            assert "logged_in" in acc
            daily = await client.get_daily_recommend()
            assert len(daily) >= 1
            fm = await client.get_personal_fm()
            assert len(fm) >= 1
            print(
                f"[LIVE OK] logged_in={acc['logged_in']} nick={(acc.get('profile') or {}).get('nickname')} "
                f"song={songs[0]['name']} url_level={url_info.get('level')} trial={url_info.get('is_trial')} "
                f"lrc_lines={len(lrc.get('lines') or [])} daily={len(daily)} fm={len(fm)} simi={len(simi)}"
            )
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_platform_switch_and_persist_last_used(tmp_path: Path):
    """切换平台时独立保存各自队列与进度，重启后默认恢复上次使用的平台。"""
    room = MusicRoomService(
        data_dir=tmp_path,
        import_cookie_from_link_parser=False,
        default_platform="netease",
    )
    assert room.platform == "netease"

    room.clients["netease"].get_lyrics = AsyncMock(return_value={"song_id": "101", "lines": [], "instrumental": False})
    room.clients["netease"].get_song_url = AsyncMock(
        return_value={"ok": True, "song_id": "101", "url": "https://example.com/101.mp3", "level": "lossless", "br": 999000, "is_trial": False, "type": "flac"}
    )
    room.clients["qq"].get_lyrics = AsyncMock(return_value={"song_id": "003aAYrm3GE0Ac", "lines": [], "instrumental": False})
    room.clients["qq"].get_song_url = AsyncMock(
        return_value={"ok": True, "song_id": "003aAYrm3GE0Ac", "url": "https://example.com/qq.mp3", "level": "higher", "br": 128000, "is_trial": False, "type": "mp3"}
    )

    await room.play_track({"id": "101", "name": "网易云曲目", "artist": "歌手A", "duration_sec": 200.0}, actor="测试")
    assert room.current_track["id"] == "101"

    sw = await room.switch_platform("qq", actor="测试")
    assert sw["ok"] is True
    assert room.platform == "qq"
    assert room.current_track is None

    await room.play_track({"id": "003aAYrm3GE0Ac", "name": "稻香", "artist": "周杰伦", "duration_sec": 223.0}, actor="测试")
    assert room.current_track["id"] == "003aAYrm3GE0Ac"

    # 切回网易云应恢复之前的队列
    await room.switch_platform("netease", actor="测试")
    assert room.platform == "netease"
    assert room.current_track["id"] == "101"

    # 再切到 QQ 音乐后重新实例化，应默认直接进入 QQ 音乐并保留队列
    await room.switch_platform("qq", actor="测试")
    room2 = MusicRoomService(
        data_dir=tmp_path,
        import_cookie_from_link_parser=False,
        default_platform="netease",
    )
    assert room2.platform == "qq"
    assert room2.current_track is not None
    assert room2.current_track["id"] == "003aAYrm3GE0Ac"


@pytest.mark.asyncio
async def test_live_qq_music_connectivity():
    """真实联网验证 QQ 音乐搜索、歌词、每日30首、猜你喜欢、相似歌曲、个人歌单与音频直链。"""
    from astrbot_plugin_music_together.qq_client import QQMusicClient

    cookie = os.environ.get("QQ_MUSIC_TEST_COOKIE", "").strip()

    client = QQMusicClient(cookie=cookie)
    try:
        songs = await client.search_songs("稻香 周杰伦", limit=5)
        assert len(songs) >= 1
        sid = songs[0]["id"]
        assert songs[0]["platform"] == "qq"

        lrc = await client.get_lyrics(sid)
        assert isinstance(lrc.get("lines"), list) and len(lrc["lines"]) > 5

        url_info = await client.get_song_url(sid, level="lossless")
        assert url_info.get("ok") is True and str(url_info.get("url", "")).startswith("http")

        simi = await client.get_similar_songs(sid)
        assert len(simi) >= 1

        daily = await client.get_daily_recommend()
        assert len(daily) >= 1

        fm = await client.get_personal_fm()
        assert len(fm) >= 1

        rec_pl = await client.get_recommend_playlists(limit=6)
        assert len(rec_pl) >= 1

        if client.has_login_cookie:
            acc = await client.get_account_status()
            assert acc["logged_in"] is True
            mine = await client.get_user_playlists(str(acc["profile"]["user_id"]))
            assert len(mine) >= 1
            pl_detail = await client.get_playlist_tracks(mine[0]["id"], limit=20)
            assert pl_detail.get("playlist") is not None
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_link_parser_cookie_auto_sync_and_platform_quality(tmp_path: Path):
    """验证链接解析插件保活 Cookie 自动同步（含更新覆盖与手动优先保护）及双平台独立音质体系。"""
    import os
    import time

    # 模拟 AstrBot 目录结构: tmp_path/plugin_data/astrbot_plugin_music_together 与 tmp_path/config/...
    data_dir = tmp_path / "plugin_data" / "astrbot_plugin_music_together"
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    link_cfg = cfg_dir / "astrbot_plugin_link_context_parser_config.json"

    link_cfg.write_text(
        json.dumps(
            {
                "cookies": {
                    "qq_music_cookies": "uin=10001; qm_keyst=KEY_V1; qqmusic_key=KEY_V1",
                    "netease_music_cookies": "MUSIC_U=N_V1; __csrf=c1",
                }
            }
        ),
        encoding="utf-8",
    )

    room = MusicRoomService(
        data_dir=data_dir,
        default_platform="qq",
        default_quality="master",
        import_cookie_from_link_parser=True,
    )
    assert room.clients["qq"].auth_key == "KEY_V1"
    assert "MUSIC_U=N_V1" in room.clients["netease"].cookie_string

    # 验证双平台音质独立划分与标签
    snap_qq = room.build_snapshot(include_lyrics=False)
    assert snap_qq["quality"] == "master"
    assert snap_qq["quality_label"] == "臻品母带"
    qq_vals = [o["value"] for o in snap_qq["quality_options"]]
    assert "master" in qq_vals and "atmos_2" in qq_vals and "jymaster" not in qq_vals

    await room.switch_platform("netease", actor="测试")
    snap_ne = room.build_snapshot(include_lyrics=False)
    assert snap_ne["quality"] == "jymaster"
    assert snap_ne["quality_label"] == "超清母带"
    ne_vals = [o["value"] for o in snap_ne["quality_options"]]
    assert "jymaster" in ne_vals and "sky" in ne_vals

    # 模拟链接解析插件后台保活刷新了更新的 QQ 音乐 Cookie
    future_ts = time.time() + 10.0
    link_cfg.write_text(
        json.dumps(
            {
                "cookies": {
                    "qq_music_cookies": "uin=10001; qm_keyst=KEY_V2; qqmusic_key=KEY_V2",
                    "netease_music_cookies": "MUSIC_U=N_V1; __csrf=c1",
                }
            }
        ),
        encoding="utf-8",
    )
    os.utime(link_cfg, (future_ts, future_ts))

    sync_res = room.sync_cookies_from_link_parser()
    assert sync_res["ok"] is True
    assert sync_res["synced"] == ["qq"]
    assert room.clients["qq"].auth_key == "KEY_V2"

    # 若本地手动写入了更新的 Cookie，旧文件时间戳变动不应倒退覆盖
    room.clients["qq"].set_cookie("uin=10001; qm_keyst=KEY_MANUAL; qqmusic_key=KEY_MANUAL")
    room.save_auth("qq", source="manual", updated_at=future_ts + 20.0)
    os.utime(link_cfg, (future_ts + 5.0, future_ts + 5.0))
    sync_res2 = room.sync_cookies_from_link_parser()
    assert sync_res2["synced"] == []
    assert room.clients["qq"].auth_key == "KEY_MANUAL"
