"""一起听歌插件测试：加密、LRC 歌词解析、状态机与自动推荐续播、FastAPI 端点及真实网易云接口连通性。"""
from __future__ import annotations

import asyncio
import json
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
    cfg_path = Path("/AstrBot/data/config/astrbot_plugin_link_context_parser_config.json")
    cookie = ""
    if cfg_path.exists():
        cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        cookie = str(((cfg.get("cookies") or {}).get("netease_music_cookies")) or "").strip()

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

    cfg_path = Path("/AstrBot/data/config/astrbot_plugin_link_context_parser_config.json")
    cookie = ""
    if cfg_path.exists():
        cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        cookie = str(((cfg.get("cookies") or {}).get("qq_music_cookies")) or "").strip()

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


@pytest.mark.asyncio
async def test_action_logs_custom_prompt_lyric_range_and_auto_next(tmp_path: Path):
    """验证操作日志留存与可见窗口、自定义视角提示词与歌词范围、以及双平台自动连播/防重入/单曲循环。"""
    import time as _time

    room = MusicRoomService(
        data_dir=tmp_path,
        default_quality="lossless",
        auto_recommend_enabled=True,
        import_cookie_from_link_parser=False,
        action_log_retention_minutes=60,
        bot_visible_log_minutes=15,
        lyric_context_before=1,
        lyric_context_after=3,
    )
    sample_lyrics = {
        "song_id": "s1",
        "lines": [
            {"time_ms": 0, "time_sec": 0.0, "text": "第一句", "ttext": ""},
            {"time_ms": 10000, "time_sec": 10.0, "text": "第二句", "ttext": ""},
            {"time_ms": 20000, "time_sec": 20.0, "text": "第三句当前", "ttext": ""},
            {"time_ms": 30000, "time_sec": 30.0, "text": "第四句", "ttext": ""},
            {"time_ms": 40000, "time_sec": 40.0, "text": "第五句", "ttext": ""},
            {"time_ms": 50000, "time_sec": 50.0, "text": "第六句", "ttext": ""},
            {"time_ms": 60000, "time_sec": 60.0, "text": "第七句超界", "ttext": ""},
        ],
        "instrumental": False,
    }
    for plat in ("netease", "qq"):
        room.clients[plat].get_lyrics = AsyncMock(return_value=sample_lyrics)
        room.clients[plat].get_song_url = AsyncMock(
            return_value={"ok": True, "song_id": "s1", "url": "https://example.com/1.mp3", "level": "lossless", "br": 999000, "is_trial": False, "type": "flac"}
        )
        room.clients[plat].get_similar_songs = AsyncMock(
            return_value=[
                {"id": f"{plat}_rec1", "name": f"{plat}推荐曲", "artist": "歌手R", "album": "", "cover": "", "duration_sec": 200.0, "vip": False}
            ]
        )
        room.clients[plat].get_personal_fm = AsyncMock(return_value=[])
        room.clients[plat].get_daily_recommend = AsyncMock(return_value=[])

    # 1) 写入一条 40 分钟前（在保留期内但超出 Bot 15 分钟可见窗口）和一条 90 分钟前（超出保留期）的日志
    now = _time.time()
    room.action_logs.append(
        {
            "id": "old_40m",
            "ts": now - 40 * 60,
            "time_text": "20:00:00",
            "datetime_text": "2026-12-25 20:00:00",
            "actor": "测试助手",
            "action": "play_track",
            "summary": "测试助手点了《四十分钟前的歌》",
            "platform": "netease",
            "platform_label": "网易云音乐",
            "track_id": "old1",
            "track_name": "四十分钟前的歌",
        }
    )
    room.action_logs.append(
        {
            "id": "expired_90m",
            "ts": now - 90 * 60,
            "time_text": "19:00:00",
            "datetime_text": "2026-12-25 19:00:00",
            "actor": "网页端",
            "action": "next",
            "summary": "网页端切到了《九十分钟前过期歌》",
            "platform": "netease",
            "platform_label": "网易云音乐",
            "track_id": "old2",
            "track_name": "九十分钟前过期歌",
        }
    )

    t1 = {"id": "s1", "name": "测试曲一", "artist": "歌手一", "album": "专一", "cover": "", "duration_sec": 180.0, "vip": False}
    await room.play_track(t1, actor="测试助手")
    await room.seek(21.0, actor="网页端")

    # 过期 90 分钟的日志应被自动清理；40 分钟前的仍在全部日志中，但不在 Bot 15 分钟可见视角里
    all_logs = room.get_action_logs(limit=50)
    summaries_all = [x["summary"] for x in all_logs]
    assert any("四十分钟前的歌" in s for s in summaries_all)
    assert not any("九十分钟前过期歌" in s for s in summaries_all)
    assert any("测试助手点了《测试曲一》" in s for s in summaries_all)
    assert any("网页端把进度调到了" in s for s in summaries_all)

    ctx = room.build_llm_context_block()
    assert "测试助手点了《测试曲一》" in ctx
    assert "四十分钟前的歌" not in ctx
    # 歌词范围：前 1 句（第二句）、当前（第三句当前）、后 3 句（第四、五、六句）；第一句与第七句不出现
    assert "第一句" not in ctx
    assert "第二句" in ctx
    assert "▶ [00:20] 第三句当前" in ctx
    assert "第六句" in ctx
    assert "第七句超界" not in ctx

    # 2) 自定义提示词模板生效，且自动包裹标签
    room.update_runtime_preferences(
        lyric_context_before=0,
        lyric_context_after=1,
        custom_context_prompt="【自定义】正在放《{track_name}》({position}/{duration})\n歌词:\n{lyrics}\n记录:\n{recent_actions}",
    )
    custom_ctx = room.build_llm_context_block()
    assert custom_ctx.startswith("<music_together_live_status>")
    assert "【自定义】正在放《测试曲一》" in custom_ctx
    assert "第二句" not in custom_ctx
    assert "第三句当前" in custom_ctx
    assert "第四句" in custom_ctx
    assert "第五句" not in custom_ctx

    # 3) 单曲循环自然播完返回 replay=True；随机/顺序单曲队列在开启自动续播时自动补入推荐并切歌；多端防重入生效
    await room.set_modes(play_mode="repeat_one", actor="网页端")
    rep = await room.next_track(actor="网页端", ended_naturally=True, expected_song_id="s1")
    assert rep["ok"] is True and rep["replay"] is True
    assert room.current_track["id"] == "s1"

    # 切到 shuffle 模式且队列只有 1 首时，自然播完也应自动补推荐并跳到新歌
    await room.set_modes(play_mode="shuffle", actor="网页端")
    room._last_natural_end_at = 0.0
    nxt_ne = await room.next_track(actor="网页端", ended_naturally=True, expected_song_id="s1")
    assert nxt_ne["ok"] is True and nxt_ne["appended_recommend"] >= 1
    assert room.current_track["id"] == "netease_rec1"

    # 多端重复上报旧 song_id="s1" 的 ended 应被 deduped，不会跳过刚切到的新歌
    dup = await room.next_track(actor="网页端", ended_naturally=True, expected_song_id="s1")
    assert dup["ok"] is True and dup.get("deduped") is True
    assert room.current_track["id"] == "netease_rec1"

    # 切到 QQ 音乐，验证同样能自动补推荐连播
    await room.switch_platform("qq", actor="网页端")
    t_qq = {"id": "qq1", "name": "QQ测试曲", "artist": "歌手Q", "album": "", "cover": "", "duration_sec": 210.0, "vip": False}
    await room.play_track(t_qq, actor="网页端")
    room._last_natural_end_at = 0.0
    nxt_qq = await room.next_track(actor="网页端", ended_naturally=True, expected_song_id="qq1")
    assert nxt_qq["ok"] is True and nxt_qq["appended_recommend"] >= 1
    assert room.current_track["id"] == "qq_rec1"


@pytest.mark.asyncio
async def test_like_toggle_simi_persist_and_web_actor_nickname(tmp_path):
    """验证：1) 红心状态同步与再次点击取消；2) 相似漫游切歌后保持选中且持续按相似补歌；3) 网页操作者 QQ 昵称持久化。"""
    room = MusicRoomService(
        data_dir=tmp_path,
        import_cookie_from_link_parser=False,
        default_platform="netease",
    )
    room.clients["netease"].get_lyrics = AsyncMock(return_value={"song_id": "s1", "lines": [], "instrumental": True})
    room.clients["netease"].get_song_url = AsyncMock(
        return_value={"ok": True, "song_id": "s1", "url": "https://example.com/a.mp3", "level": "lossless", "level_label": "SQ 无损"}
    )
    room.clients["netease"].like_song = AsyncMock(
        side_effect=lambda sid, like=True: {"ok": True, "code": 200, "liked": bool(like)}
    )
    simi_calls: list[str] = []

    async def _fake_simi(sid: str):
        simi_calls.append(sid)
        if len(simi_calls) == 1:
            return [
                {"id": "simi_1", "name": "相似曲1", "artist": "歌手S", "album": "", "cover": "", "duration_sec": 190.0, "vip": False},
                {"id": "simi_2", "name": "相似曲2", "artist": "歌手S", "album": "", "cover": "", "duration_sec": 195.0, "vip": False},
            ]
        return [
            {"id": "simi_3", "name": "相似曲3", "artist": "歌手S", "album": "", "cover": "", "duration_sec": 200.0, "vip": False},
        ]

    room.clients["netease"].get_similar_songs = AsyncMock(side_effect=_fake_simi)
    room.clients["netease"].get_personal_fm = AsyncMock(return_value=[])
    room.clients["netease"].get_daily_recommend = AsyncMock(return_value=[])

    # 1) 网页操作者昵称读取设置与持久化
    assert room.get_web_actor_name() == "网页端"
    room.set_web_actor_name("测试QQ昵称", source="qq_event")
    assert room.get_web_actor_name() == "测试QQ昵称"

    seed_track = {"id": "seed_0", "name": "种子歌曲", "artist": "歌手A", "album": "", "cover": "", "duration_sec": 200.0, "vip": False}
    await room.play_track(seed_track, actor=room.get_web_actor_name())
    assert room.build_snapshot(include_lyrics=False)["current_track_liked"] is False
    assert "测试QQ昵称点了《种子歌曲》" in room.last_action_note

    # 2) 点红心 -> 已红心，再次点 -> 取消红心
    r_like = await room.set_track_like("seed_0", like=None, actor=room.get_web_actor_name())
    assert r_like["ok"] is True and r_like["liked"] is True and r_like["current_track_liked"] is True
    assert room.build_snapshot(include_lyrics=False)["current_track_liked"] is True

    r_unlike = await room.set_track_like("seed_0", like=None, actor=room.get_web_actor_name())
    assert r_unlike["ok"] is True and r_unlike["liked"] is False and r_unlike["current_track_liked"] is False
    assert room.build_snapshot(include_lyrics=False)["current_track_liked"] is False

    # 3) 开启相似漫游 -> recommend_source 保持为 simi，切歌后持续生效并在播完队列时继续拉取相似歌曲
    r_simi = await room.start_recommend_radio(mode="simi", actor=room.get_web_actor_name())
    assert r_simi["ok"] is True
    snap1 = room.build_snapshot(include_lyrics=False)
    assert snap1["recommend_source"] == "simi"
    assert snap1["simi_seed_track"]["id"] == "seed_0"
    assert room.current_track["id"] == "simi_1"

    # 切到队列第二首，相似漫游状态仍保持选中
    await room.next_track(actor=room.get_web_actor_name())
    assert room.current_track["id"] == "simi_2"
    assert room.recommend_source == "simi"

    # 再切下一首，到达队列末尾时自动按相似漫游持续补入 simi_3
    nxt = await room.next_track(actor=room.get_web_actor_name())
    assert nxt["ok"] is True and nxt["appended_recommend"] >= 1
    assert room.current_track["id"] == "simi_3"
    assert room.recommend_source == "simi"
    assert len(simi_calls) >= 2

    # 重启重载后，昵称与相似漫游状态仍保留
    room2 = MusicRoomService(data_dir=tmp_path, import_cookie_from_link_parser=False, default_platform="netease")
    assert room2.get_web_actor_name() == "测试QQ昵称"
    assert room2.recommend_source == "simi"


@pytest.mark.asyncio
async def test_apple_music_platform_and_ttml_parser(tmp_path: Path):
    """验证 Apple Music 平台切换、TTML 歌词解析、HLS 选轨与真实公开曲库连通性。"""
    from astrbot_plugin_music_together.apple_client import (
        AppleMusicClient,
        _pick_hls_variant,
        parse_ttml_lyrics,
    )

    ttml = """<?xml version="1.0" encoding="UTF-8"?>
    <tt xmlns="http://www.w3.org/ns/ttml">
      <body><div>
        <p begin="00:01.250" end="00:04.000"><span>故事的小黄花</span></p>
        <p begin="00:04.500" end="00:08.000">从出生那年就飘着</p>
      </div></body>
    </tt>"""
    parsed = parse_ttml_lyrics(ttml)
    assert len(parsed) == 2
    assert parsed[0]["time_ms"] == 1250 and parsed[0]["text"] == "故事的小黄花"
    assert parsed[1]["time_ms"] == 4500

    master_m3u8 = """#EXTM3U
#EXT-X-STREAM-INF:AVERAGE-BANDWIDTH=268000,CODECS="mp4a.40.2",AUDIO="audio-stereo-256"
aac_256.m3u8
#EXT-X-STREAM-INF:AVERAGE-BANDWIDTH=1024000,CODECS="alac",AUDIO="audio-alac-stereo-44100-16"
alac_44_16.m3u8
#EXT-X-STREAM-INF:AVERAGE-BANDWIDTH=4800000,CODECS="alac",AUDIO="audio-alac-stereo-96000-24"
alac_96_24.m3u8
#EXT-X-SESSION-KEY:METHOD=SAMPLE-AES,URI="skd://itunes.apple.com/P123456789/s1/c23"
"""
    v_hi = _pick_hls_variant(master_m3u8, "https://cdn.example.com/a/master.m3u8", requested_level="hires")
    assert v_hi["codecs"] == "alac" and v_hi["sample_rate"] == 96000 and v_hi["bit_depth"] == 24
    assert v_hi["stream_url"].endswith("alac_96_24_m.mp4")
    assert any(k.endswith("c23") for k in v_hi["keys"])

    v_cd = _pick_hls_variant(master_m3u8, "https://cdn.example.com/a/master.m3u8", requested_level="lossless")
    assert v_cd["codecs"] == "alac" and v_cd["sample_rate"] == 44100

    room = MusicRoomService(data_dir=tmp_path, import_cookie_from_link_parser=False, default_platform="netease")
    sw = await room.switch_platform("apple", actor="测试")
    assert sw["ok"] is True and sw["platform"] == "apple" and sw["platform_label"] == "Apple Music"
    snap = room.build_snapshot(include_lyrics=False)
    assert snap["platform"] == "apple"
    assert any(p["id"] == "apple" for p in snap["supported_platforms"])
    assert isinstance(snap["apple_wrapper"]["binary_ready"], bool)

    # 真实联网测试公开搜索与预览直链
    am = AppleMusicClient(cache_dir=tmp_path / "am_cache")
    try:
        songs = await am.search_songs("晴天 周杰伦", limit=3)
        assert len(songs) >= 1
        assert songs[0]["platform"] == "apple" and songs[0]["id"]
    finally:
        await am.close()


def test_apple_fastapi_routes_and_login_endpoints(tmp_path: Path):
    """通过 FastAPI TestClient 验证 Apple 切换、状态查询与登录端点路由完整可用。"""
    from fastapi.testclient import TestClient

    from astrbot_plugin_music_together.main import MusicTogetherPlugin

    class _DummyCtx:
        pass

    plugin = MusicTogetherPlugin.__new__(MusicTogetherPlugin)
    plugin.context = _DummyCtx()
    plugin.config = {"auth_enabled": False}
    plugin.plugin_dir = Path(__file__).resolve().parent
    plugin.player_html_path = plugin.plugin_dir / "web" / "player.html"
    plugin.data_dir = tmp_path
    plugin.web_port = 7230
    plugin.web_host = "127.0.0.1"
    plugin.public_base_url = ""
    plugin.room = MusicRoomService(data_dir=tmp_path, import_cookie_from_link_parser=False, default_platform="netease")
    app = plugin._create_fastapi_app()

    with TestClient(app) as client:
        r_html = client.get("/")
        assert r_html.status_code == 200
        assert '<option value="apple">Apple Music</option>' in r_html.text
        assert "appleLoginStage" in r_html.text

        r_sw = client.post("/api/platform", json={"platform": "apple"})
        assert r_sw.status_code == 200
        assert r_sw.json()["platform"] == "apple"

        r_st = client.get("/api/auth/apple/status")
        assert r_st.status_code == 200
        body = r_st.json()
        assert body["ok"] is True
        assert isinstance(body["wrapper"]["binary_ready"], bool)

        # 空账密校验应返回明确错误而不是 500
        r_bad = client.post("/api/auth/apple/login", json={"username": "", "password": ""})
        assert r_bad.status_code == 200
        assert r_bad.json()["ok"] is False

        r_2fa_bad = client.post("/api/auth/apple/2fa", json={"code": "12"})
        assert r_2fa_bad.status_code == 200
        assert r_2fa_bad.json()["ok"] is False

    from astrbot_plugin_music_together.apple_client import normalize_apple_storefront

    assert normalize_apple_storefront("143480-2,31") == "tr"
    assert normalize_apple_storefront("143465-19,29") == "cn"
    assert normalize_apple_storefront("JP") == "jp"
    assert normalize_apple_storefront("") == ""


@pytest.mark.asyncio
async def test_apple_music_dynamic_radio_and_similar_rotation(tmp_path: Path):
    """验证 Apple Music 单曲电台/个人电台动态漫游与无登录态相似歌手回退，不再每次返回相同几首。"""
    from astrbot_plugin_music_together.apple_client import AppleMusicClient

    am = AppleMusicClient(
        cookie="media-user-token=fake_token_abcdefghijklmnopqrstuvwxyz0123456789; storefront=tr",
        cache_dir=tmp_path / "am_cache",
    )

    station_calls: list[str] = []

    async def _fake_api_request(method: str, path: str, *, params=None, json_body=None, require_user_token=False, user_agent=""):
        if method == "GET" and path == "/v1/me/recommendations":
            return 200, {
                "data": [
                    {
                        "id": "rec-stations",
                        "relationships": {
                            "contents": {
                                "data": [
                                    {"id": "ra.u-personal1", "type": "stations"},
                                    {"id": "ra.q-discovery1", "type": "stations"},
                                ]
                            }
                        },
                    },
                    {
                        "id": "rec-playlists",
                        "relationships": {
                            "contents": {
                                "data": [
                                    {"id": "pl.pm-mix1", "type": "playlists"},
                                    {"id": "pl.pm-mix2", "type": "playlists"},
                                ]
                            }
                        },
                    },
                ]
            }
        if method == "GET" and path == "/v1/catalog/tr/songs/1729171454/station":
            return 200, {"data": [{"id": "ra.1729171454", "type": "stations"}]}
        if method == "POST" and path.startswith("/v1/me/stations/next-tracks/"):
            st_id = path.rsplit("/", 1)[-1]
            station_calls.append(st_id)
            seq = len(station_calls)
            return 200, {
                "data": [
                    {
                        "id": f"{seq}01",
                        "attributes": {"name": f"漫游曲{seq}-A", "artistName": f"歌手{seq}A", "durationInMillis": 200000},
                    },
                    {
                        "id": f"{seq}02",
                        "attributes": {"name": f"漫游曲{seq}-B", "artistName": f"歌手{seq}B", "durationInMillis": 210000},
                    },
                    {
                        "id": f"{seq}03",
                        "attributes": {"name": f"漫游曲{seq}-C", "artistName": f"歌手{seq}C", "durationInMillis": 220000},
                    },
                    {
                        "id": f"{seq}04",
                        "attributes": {"name": f"漫游曲{seq}-D", "artistName": f"歌手{seq}D", "durationInMillis": 230000},
                    },
                ]
            }
        if method == "GET" and "/playlists/pl.pm-" in path:
            pid = path.split("/playlists/")[1].split("/")[0]
            return 200, {
                "data": [
                    {"id": f"pl_{pid}_1", "attributes": {"name": f"{pid}曲1", "artistName": "歌手P1", "durationInMillis": 180000}},
                    {"id": f"pl_{pid}_2", "attributes": {"name": f"{pid}曲2", "artistName": "歌手P2", "durationInMillis": 190000}},
                ]
            }
        return 404, {}

    am._api_request = AsyncMock(side_effect=_fake_api_request)

    try:
        # 1) 相似漫游连续拉两次：均命中单曲电台 ra.1729171454，且每次返回新曲
        s1 = await am.get_similar_songs("1729171454")
        s2 = await am.get_similar_songs("1729171454")
        assert len(s1) == 4 and len(s2) == 4
        assert {x["id"] for x in s1}.isdisjoint({x["id"] for x in s2})

        # 2) 私人电台连续拉两次：在个人专属电台与发现电台之间轮换
        fm1 = await am.get_personal_fm()
        fm2 = await am.get_personal_fm()
        assert len(fm1) == 4 and len(fm2) == 4
        assert {x["id"] for x in fm1}.isdisjoint({x["id"] for x in fm2})
        assert "ra.u-personal1" in station_calls and "ra.q-discovery1" in station_calls

        # 3) 每日推荐：拉取 Made for You 专属歌单 + 电台补充
        daily = await am.get_daily_recommend()
        assert any(str(x["id"]).startswith("pl_pl.pm-") for x in daily)
    finally:
        await am.close()



def test_widevine_cdm_roundtrip_and_cenc_cbcs_decrypt():
    """验证纯 Python Widevine L3 CDM 签发/解包闭环 + HLS 解析 + CENC/CBCS fragmented MP4 解密。"""
    import struct
    from Crypto.Cipher import AES, PKCS1_OAEP
    from Crypto.Hash import SHA1
    from Crypto.PublicKey import RSA
    from Crypto.Signature import pss
    from Crypto.Util import Counter
    from Crypto.Util.Padding import pad

    from astrbot_plugin_music_together.apple_widevine import (
        DEFAULT_WIDEVINE_PRIVATE_KEY_PEM,
        PSSH_BOX_HEADER_SIZE,
        WidevineL3CDM,
        _pb_bytes,
        _pb_iter_fields,
        _pb_varint,
        decrypt_cenc_fmp4,
        parse_widevine_media_playlist,
    )

    cdm = WidevineL3CDM()
    fake_pssh_payload = _pb_bytes(2, b"\x01" * 16)
    fake_pssh_box = (
        struct.pack(">I4sI16sI", PSSH_BOX_HEADER_SIZE + len(fake_pssh_payload), b"pssh", 0, b"\xed\xef\x8b\xa9" + b"\x00" * 12, len(fake_pssh_payload))
        + fake_pssh_payload
    )
    signed_req, req_msg = cdm.build_license_request(fake_pssh_box)

    # 模拟 Widevine 服务端：校验 RSA-PSS 签名并用设备公钥回包加密后的 content key
    parsed = {f: v for f, _w, v in _pb_iter_fields(signed_req)}
    assert parsed[1] == 1 and parsed[2] == req_msg
    pub = RSA.import_key(DEFAULT_WIDEVINE_PRIVATE_KEY_PEM).publickey()
    pss.new(pub, salt_bytes=20).verify(SHA1.new(req_msg), parsed[3])

    session_key = b"\x02" * 16
    content_key = b"\x11\x22\x33\x44" * 4
    iv = b"\x04" * 16
    enc_session_key = PKCS1_OAEP.new(pub, hashAlgo=SHA1).encrypt(session_key)
    wrapping_key = WidevineL3CDM.derive_encryption_key(session_key, req_msg)
    wrapped_content_key = AES.new(wrapping_key, AES.MODE_CBC, iv).encrypt(pad(content_key, 16))

    key_container = (
        _pb_bytes(1, b"kid1234567890123")
        + _pb_bytes(2, iv)
        + _pb_bytes(3, wrapped_content_key)
        + _pb_varint(4, WidevineL3CDM.KEY_TYPE_CONTENT)
    )
    license_msg = _pb_bytes(3, key_container)
    signed_license = _pb_varint(1, 2) + _pb_bytes(2, license_msg) + _pb_bytes(4, enc_session_key)

    recovered = cdm.extract_content_key(req_msg, signed_license)
    assert recovered == content_key

    # 验证 HLS Media Playlist 解析（含 accessKey query 透传）
    pl_text = (
        "#EXTM3U\n"
        '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://fairplay",KEYFORMAT="com.apple.streamingkeydelivery"\n'
        '#EXT-X-KEY:METHOD=SAMPLE-AES-CTR,URI="data:text/plain;base64,AAAAPHBzc2gAAAAA",KEYFORMAT="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"\n'
        '#EXT-X-MAP:URI="init.mp4"\n'
        "#EXTINF:6.0,\n"
        "seg1.m4s\n"
    )
    pl = parse_widevine_media_playlist("https://cdn.example.com/p/stream.m3u8?accessKey=abc123", pl_text)
    assert pl["encrypted"] is True
    assert pl["key_payload_b64"] == "AAAAPHBzc2gAAAAA"
    assert pl["stream_urls"] == [
        "https://cdn.example.com/p/init.mp4?accessKey=abc123",
        "https://cdn.example.com/p/seg1.m4s?accessKey=abc123",
    ]

    # 构造最小可解析 CENC fragmented MP4 并验证解密后完全还原明文 + 去除 sinf + enca->mp4a
    def _box(btype: bytes, payload: bytes) -> bytes:
        return struct.pack(">I4s", 8 + len(payload), btype) + payload

    plain_sample = b"AAC_FRAME_PAYLOAD_" + bytes(range(32))
    sample_iv = b"\xaa\xbb\xcc\xdd\xee\xff\x00\x11"
    ctr = Counter.new(128, initial_value=int.from_bytes(sample_iv.ljust(16, b"\x00"), "big"))
    enc_sample = AES.new(content_key, AES.MODE_CTR, counter=ctr).encrypt(plain_sample)

    frma = _box(b"frma", b"mp4a")
    schm = _box(b"schm", b"\x00\x00\x00\x00" + b"cenc" + struct.pack(">I", 0x00010000))
    tenc = _box(b"tenc", b"\x00\x00\x00\x00\x00\x00\x01\x08" + (b"\x01" * 16))
    schi = _box(b"schi", tenc)
    sinf = _box(b"sinf", frma + schm + schi)
    enca = _box(b"enca", (b"\x00" * 28) + sinf)
    stsd = _box(b"stsd", struct.pack(">II", 0, 1) + enca)
    stbl = _box(b"stbl", stsd)
    minf = _box(b"minf", stbl)
    mdia = _box(b"mdia", minf)
    trak = _box(b"trak", mdia)
    trex = _box(b"trex", struct.pack(">IIIIII", 0, 1, 1, 0, len(plain_sample), 0))
    mvex = _box(b"mvex", trex)
    moov = _box(b"moov", trak + mvex)

    tfhd = _box(b"tfhd", struct.pack(">II", 0, 1))
    trun = _box(b"trun", struct.pack(">III", 0x000200, 1, len(plain_sample)))
    senc = _box(b"senc", struct.pack(">II", 0, 1) + sample_iv)
    traf = _box(b"traf", tfhd + trun + senc)
    moof = _box(b"moof", traf)
    mdat = _box(b"mdat", enc_sample)
    raw_mp4 = _box(b"ftyp", b"isom\x00\x00\x02\x00") + moov + moof + mdat

    clear_mp4 = decrypt_cenc_fmp4(raw_mp4, content_key)
    assert plain_sample in clear_mp4
    assert b"mp4a" in clear_mp4
    assert b"enca" not in clear_mp4
    assert b"sinf" not in clear_mp4
    assert b"senc" not in clear_mp4


@pytest.mark.asyncio
async def test_apple_widevine_live_aac_decrypt_when_token_present(tmp_path: Path):
    """验证真实 Apple Music media-user-token 下（显式绕过本地 wrapper）纯 Python Widevine L3 能否解密出完整可播放 AAC。"""
    import subprocess
    import shutil
    from astrbot_plugin_music_together.apple_client import AppleMusicClient

    # 读取本机已有 wrapper 的 MUSIC_TOKEN 仅用于只读连通性测试（不暴露、不落盘到仓库）
    real_token_file = (
        Path(__file__).resolve().parent
        / "data"
        / "apple_wrapper"
        / "rootfs"
        / "data"
        / "data"
        / "com.apple.android.music"
        / "files"
        / "MUSIC_TOKEN"
    )
    if not real_token_file.exists():
        pytest.skip("本机无可用 Apple MUSIC_TOKEN，跳过真机 Widevine 实测")
    mut = real_token_file.read_text(encoding="utf-8", errors="ignore").strip()
    if len(mut) < 30:
        pytest.skip("MUSIC_TOKEN 为空，跳过真机 Widevine 实测")

    # 故意把 wrapper_dir 指到空目录，且关掉端口检测，模拟没有 arm64 wrapper 运行的 x86_64/Windows 用户
    am = AppleMusicClient(
        cookie=f"media-user-token={mut}",
        wrapper_dir=tmp_path / "empty_wrapper",
        cache_dir=tmp_path / "wv_cache",
    )
    am.wrapper.decrypt_port = 19991
    am.wrapper.m3u8_port = 19992
    try:
        assert am.wrapper.binary_ready is False
        assert am.wrapper.is_daemon_ready() is False
        # 使用当前曲目做纯 Widevine 通道实测（关闭自动降级，失败时直接暴露根因）
        res = await am.get_song_url("1637433390", level="lossless", auto_downgrade=False)
        assert res["ok"] is True, f"Widevine 解密失败: {res}"
        assert res.get("engine") == "widevine", f"未命中 widevine 通道: {res}"
        assert res.get("is_trial") is False
        assert res.get("type") == "m4a"
        lp = Path(res["local_path"])
        assert lp.exists() and lp.stat().st_size > 500_000

        ffprobe_bin = shutil.which("ffprobe")
        if ffprobe_bin:
            out = subprocess.check_output(
                [ffprobe_bin, "-v", "error", "-show_entries", "format=duration:stream=codec_name,bit_rate", "-of", "json", str(lp)],
                timeout=20,
            )
            probe = json.loads(out.decode("utf-8"))
            dur = float((probe.get("format") or {}).get("duration") or 0)
            codecs = [s.get("codec_name") for s in (probe.get("streams") or [])]
            assert dur > 120.0, f"解码时长异常（可能是试听片段）: {dur}s"
            assert "aac" in codecs
        ffmpeg_bin = shutil.which("ffmpeg")
        if ffmpeg_bin:
            # 验证整首 AAC 音频帧能被 ffmpeg 零报错完整解码，排除解密花音/错密钥
            dec = subprocess.run(
                [ffmpeg_bin, "-v", "error", "-i", str(lp), "-f", "null", "-"],
                capture_output=True,
                timeout=30,
            )
            assert dec.returncode == 0, f"AAC 解码出错: {dec.stderr.decode('utf-8', errors='ignore')}"
            assert not dec.stderr.strip(), f"AAC 解码存在坏帧警告: {dec.stderr.decode('utf-8', errors='ignore')[:200]}"
    finally:
        await am.close()


@pytest.mark.asyncio
async def test_apple_legacy_m4p_skips_download_and_falls_back_to_widevine(tmp_path: Path):
    """老版无 HLS 仅返 .m4p 的曲目应直接跳过下载整包二进制并无缝切换至 Widevine 通道。"""
    from astrbot_plugin_music_together.apple_client import AppleMusicClient

    am = AppleMusicClient(
        cookie="media-user-token=dummy_token_for_unit_test_1234567890",
        wrapper_dir=tmp_path / "empty_wrapper",
        cache_dir=tmp_path / "cache",
    )
    am.wrapper.is_daemon_ready = lambda: True  # type: ignore[method-assign]
    am.wrapper.fetch_master_playlist_url = AsyncMock(  # type: ignore[method-assign]
        return_value="https://streamingaudio.itunes.apple.com/test/mzaf_123.lwhq.aac.a.m4p?accessKey=abc"
    )
    fake_wv = {
        "ok": True,
        "song_id": "1055299676",
        "local_path": "",
        "url": "file:///tmp/fake.m4a",
        "requested_level": "lossless",
        "level": "exhigh",
        "level_label": "高质量 AAC 256kbps",
        "downgraded": True,
        "br": 256000,
        "is_trial": False,
        "type": "m4a",
        "mime_type": "audio/mp4",
        "engine": "widevine",
    }
    am._decrypt_widevine_aac_to_local_file = AsyncMock(return_value=fake_wv)  # type: ignore[method-assign]
    try:
        res = await am.get_song_url("1055299676", level="lossless", auto_downgrade=True)
        assert res["ok"] is True
        assert res["engine"] == "widevine"
        assert res["is_trial"] is False
        am._decrypt_widevine_aac_to_local_file.assert_awaited_once_with("1055299676", "lossless")
    finally:
        await am.close()


@pytest.mark.asyncio
async def test_paused_time_tracking_and_context_expiry(tmp_path: Path):
    """暂停时应准确记录暂停时间、持久化并在上下文中显示；暂停心跳不覆盖暂停时间且超过 45 分钟不再注入。"""
    import time as _time

    room = MusicRoomService(
        data_dir=tmp_path,
        import_cookie_from_link_parser=False,
    )
    room.client.get_lyrics = AsyncMock(return_value={"song_id": "p1", "lines": [], "instrumental": False})
    room.client.get_song_url = AsyncMock(
        return_value={"ok": True, "song_id": "p1", "url": "https://example.com/p1.mp3", "level": "lossless", "br": 900000, "is_trial": False, "type": "mp3"}
    )

    track = {"id": "p1", "name": "暂停测试曲", "artist": "测试歌手", "album": "测试专辑", "cover": "", "duration_sec": 240.0, "vip": False}
    await room.play_track(track, actor="阿离")
    assert room.is_playing is True
    assert room.paused_at == 0.0

    await room.set_playing(False, actor="阿离")
    assert room.is_playing is False
    assert room.paused_at > 0

    # 暂停态下的前端心跳不应刷新 paused_at 或 last_activity_at
    old_ts = _time.time() - 600
    room.paused_at = old_ts
    room.last_activity_at = old_ts
    await room.sync_from_client(position_sec=65.0, duration_sec=240.0, is_playing=False, song_id="p1", platform="netease")
    assert room.paused_at == old_ts
    assert room.last_activity_at == old_ts

    # 10 分钟前暂停：仍可注入，且显示具体暂停时间与已暂停时长
    ctx = room.build_llm_context_block(inject_when_paused=True)
    assert "已暂停（暂停于" in ctx
    assert "已暂停 10 分钟" in ctx

    snap = room.build_snapshot(include_lyrics=False)
    assert snap["paused_at"] == old_ts
    assert snap["paused_at_text"]
    assert "10 分钟" in snap["paused_duration_text"]

    # 持久化恢复后也应保留暂停时间
    room._save_state()
    room2 = MusicRoomService(data_dir=tmp_path, import_cookie_from_link_parser=False)
    assert room2.is_playing is False
    assert abs(room2.paused_at - old_ts) < 0.01

    # 超过 45 分钟（2700 秒）后不应再被当成正在听歌注入上下文
    room.paused_at = _time.time() - 3600
    room.last_activity_at = room.paused_at
    assert room.build_llm_context_block(inject_when_paused=True) == ""

    # 恢复播放后清空 paused_at
    await room.set_playing(True, actor="阿离")
    assert room.is_playing is True
    assert room.paused_at == 0.0
    assert "正在播放" in room.build_llm_context_block(inject_when_paused=True)


@pytest.mark.asyncio
async def test_client_local_library_zero_server_storage(tmp_path: Path):
    """确认不向服务器落盘持久化下载，仅提供直连流式导出、独立歌词接口，并支持客户端本机曲目跨平台同步与滚动歌词。"""
    from fastapi.testclient import TestClient
    from astrbot_plugin_music_together.main import MusicTogetherPlugin

    src_audio = tmp_path / "src_sample.flac"
    src_audio.write_bytes(b"fLaC" + b"\x00" * 4096)

    room = MusicRoomService(
        data_dir=tmp_path / "room_data",
        import_cookie_from_link_parser=False,
    )
    assert not hasattr(room, "downloads")
    assert not (tmp_path / "room_data" / "downloads").exists()

    sample_lyrics = {
        "song_id": "am_9001",
        "lines": [
            {"time_ms": 0, "time_sec": 0.0, "text": "本机缓存第一句", "ttext": ""},
            {"time_ms": 8000, "time_sec": 8.0, "text": "本机播放也有滚动歌词", "ttext": ""},
        ],
        "instrumental": False,
    }
    room.clients["apple"].get_lyrics = AsyncMock(return_value=sample_lyrics)
    room.clients["apple"].get_song_url = AsyncMock(
        return_value={
            "ok": True,
            "song_id": "am_9001",
            "url": "",
            "local_path": str(src_audio),
            "level": "hires",
            "level_label": "高解析度无损",
            "br": 1920000,
            "is_trial": False,
            "type": "flac",
            "mime_type": "audio/flac",
        }
    )

    plugin = MusicTogetherPlugin.__new__(MusicTogetherPlugin)
    plugin.config = {"auth_enabled": False}
    plugin.room = room
    plugin.web_port = 7230
    plugin.player_html_path = Path(__file__).resolve().parent / "web" / "player.html"
    plugin._resolve_web_actor_name = AsyncMock(return_value="阿离")  # type: ignore[method-assign]
    app = plugin._create_fastapi_app()

    with TestClient(app) as client:
        # 1. 服务器端持久化下载路由已移除
        assert client.get("/api/downloads").status_code == 404

        # 2. 客户端下载时拉取音频流（带音质头）与独立歌词接口，不写服务器 downloads 目录
        r_stream = client.get("/api/stream/am_9001?platform=apple")
        assert r_stream.status_code == 200
        assert r_stream.headers.get("x-audio-type") == "flac"
        assert r_stream.headers.get("x-audio-level") == "hires"
        assert r_stream.content.startswith(b"fLaC")

        r_dl = client.get("/api/stream/am_9001?platform=apple&download=true&filename=星夜协奏曲")
        assert r_dl.status_code == 200
        assert "attachment;" in r_dl.headers.get("content-disposition", "")

        r_lrc = client.get("/api/lyrics/am_9001?platform=apple")
        assert r_lrc.status_code == 200
        assert len(r_lrc.json()["lyrics"]["lines"]) == 2

        # 3. 客户端发起本机已存曲目播放（含 inline _local_lyrics），即便跳过上游音频请求也能正常同步滚动歌词与跨平台进度
        room.clients["apple"].get_song_url = AsyncMock(side_effect=RuntimeError("should not fetch stream"))
        r_play = client.post(
            "/api/play",
            json={
                "preserve_platform": True,
                "track": {
                    "id": "am_9001",
                    "platform": "apple",
                    "name": "星夜协奏曲",
                    "artist": "测试乐团",
                    "duration_sec": 210.0,
                    "local_only": True,
                    "quality_label": "本机 · 高解析度无损",
                    "_local_lyrics": sample_lyrics,
                },
            },
        )
        assert r_play.status_code == 200
        assert room.current_track["platform"] == "apple"
        assert room.current_stream_meta["from_device_local"] is True
        assert len(room.current_lyrics["lines"]) == 2

        await room.sync_from_client(position_sec=9.0, duration_sec=210.0, is_playing=True, song_id="am_9001", platform="apple")
        assert room.position_sec == 9.0
        assert not (tmp_path / "room_data" / "downloads").exists()


def test_player_html_js_syntax():
    """校验 player.html 内嵌 JS 的语法完整性与无残留旧服务器端下载接口调用。"""
    import re
    import shutil
    import subprocess

    html_text = (Path(__file__).resolve().parent / "web" / "player.html").read_text(encoding="utf-8")
    assert "/api/downloads" not in html_text
    assert "mt_device_music_library_v1" in html_text
    m = re.search(r"<script>([\s\S]*)</script>", html_text)
    assert m is not None
    js_code = m.group(1)
    node_bin = shutil.which("node")
    if node_bin:
        proc = subprocess.run(
            [node_bin, "--check"],
            input=js_code,
            text=True,
            capture_output=True,
            check=False,
        )
        assert proc.returncode == 0, f"player.html JS 语法检查失败: {proc.stderr}"


def test_web_auth_enabled_index_and_stream_token(tmp_path: Path):
    """开启外层登录保护时，登录后访问 / 应注入 __MT_STREAM_TOKEN__，且携带 _mt_token 可不带 Cookie 通过鉴权。"""
    from fastapi.testclient import TestClient

    from astrbot_plugin_music_together.main import MusicTogetherPlugin

    class _DummyCtx:
        pass

    plugin = MusicTogetherPlugin.__new__(MusicTogetherPlugin)
    plugin.context = _DummyCtx()
    plugin.config = {
        "auth_enabled": True,
        "auth_username": "tester",
        "auth_password": "secret",
    }
    plugin.plugin_dir = Path(__file__).resolve().parent
    plugin.player_html_path = plugin.plugin_dir / "web" / "player.html"
    plugin.data_dir = tmp_path
    plugin.web_port = 7230
    plugin.web_host = "127.0.0.1"
    plugin.public_base_url = ""
    plugin.room = MusicRoomService(data_dir=tmp_path, import_cookie_from_link_parser=False, default_platform="netease")
    app = plugin._create_fastapi_app()

    with TestClient(app) as client:
        r_login = client.post("/_auth/login", json={"username": "tester", "password": "secret", "remember": True})
        assert r_login.status_code == 200
        r_idx = client.get("/")
        assert r_idx.status_code == 200
        assert "window.__MT_STREAM_TOKEN__" in r_idx.text

        r_tok = client.get("/api/stream-token")
        assert r_tok.status_code == 200
        tok = r_tok.json()["token"]
        assert tok

    # 无 Cookie 的新客户端，携带 _mt_token 应通过外层鉴权（模拟原生 App 下载器）
    with TestClient(app) as anon_client:
        assert anon_client.get("/api/state").status_code == 401
        r_ok = anon_client.get(f"/api/state?_mt_token={tok}")
        assert r_ok.status_code == 200


def test_lyric_end_time_and_word_timing_parsers():
    """校验 Apple TTML 逐字与结束时间、LRC 空行结束时间及网易云 YRC 解析，确保间奏/尾奏不拖慢进度。"""
    from astrbot_plugin_music_together.apple_client import parse_ttml_lyrics
    from astrbot_plugin_music_together.netease_client import parse_lrc_lines, parse_yrc_lines

    ttml = """<?xml version="1.0" encoding="UTF-8"?>
    <tt xmlns="http://www.w3.org/ns/ttml">
      <body><div>
        <p begin="00:10.000" end="00:13.500">
          <span begin="00:10.000" end="00:11.000">今夜</span>
          <span begin="00:12.000" end="00:13.500">有风</span>
        </p>
        <p begin="00:45.000" end="00:48.000">尾声之后是长尾奏</p>
      </div></body>
    </tt>"""
    t_lines = parse_ttml_lyrics(ttml)
    assert len(t_lines) == 2
    assert t_lines[0]["end_ms"] == 13500
    assert t_lines[0]["end_sec"] == 13.5
    assert len(t_lines[0]["words"]) == 2
    assert t_lines[0]["words"][0]["end_sec"] == 11.0
    assert t_lines[0]["words"][1]["start_sec"] == 12.0
    assert t_lines[1]["end_sec"] == 48.0

    raw_lrc = "[00:10.00]第一句歌词\n[00:14.20]\n[00:35.00]间奏后的第二句\n[00:39.50]"
    l_lines = parse_lrc_lines(raw_lrc)
    assert len(l_lines) == 2
    assert l_lines[0]["end_sec"] == 14.2
    assert l_lines[1]["end_sec"] == 39.5

    raw_yrc = "[10000,3200](10000,800,0)星(10800,1200,0)辰(12200,1000,0)落"
    y_lines = parse_yrc_lines(raw_yrc)
    assert len(y_lines) == 1
    assert y_lines[0]["text"] == "星辰落"
    assert y_lines[0]["end_sec"] == 13.2
    assert len(y_lines[0]["words"]) == 3
    assert y_lines[0]["words"][2]["start_sec"] == 12.2

    from astrbot_plugin_music_together.qq_qrc import parse_qrc_lines

    raw_qrc = '<QrcInfos><LyricInfo><Lyric_1 LyricContent="[12000,2600]月(12000,600)亮(12600,800)照(13400,1200)"/></LyricInfo></QrcInfos>'
    q_lines = parse_qrc_lines(raw_qrc, "[00:12.00]Moonlight shines")
    assert len(q_lines) == 1
    assert q_lines[0]["text"] == "月亮照"
    assert q_lines[0]["ttext"] == "Moonlight shines"
    assert q_lines[0]["end_sec"] == 14.6
    assert len(q_lines[0]["words"]) == 3
    assert q_lines[0]["words"][1]["start_sec"] == 12.6


@pytest.mark.asyncio
async def test_live_qq_qrc_and_netease_yrc_word_lyrics():
    """真实联网校验 QQ 音乐 QRC 逐字解密与网易云 eapi YRC 逐字歌词。"""
    from astrbot_plugin_music_together.qq_client import QQMusicClient

    qq = QQMusicClient()
    ne = NeteaseClient()
    try:
        q_lrc = await qq.get_lyrics("0039MnYb0qxYhV")
        assert len(q_lrc["lines"]) > 10
        assert any(isinstance(line.get("words"), list) and len(line["words"]) >= 2 for line in q_lrc["lines"])

        n_lrc = await ne.get_lyrics("202369")
        assert len(n_lrc["lines"]) > 10
        assert any(isinstance(line.get("words"), list) and len(line["words"]) >= 2 for line in n_lrc["lines"])
    finally:
        await qq.close()
        await ne.close()


@pytest.mark.asyncio
async def test_apple_music_cross_platform_word_lyrics_fallback(tmp_path: Path):
    """校验 Apple Music 仅有逐行或无歌词时，自动借 QQ / 网易云补全逐字与对齐偏移，且误匹配歌曲不会覆盖原词。"""
    room = MusicRoomService(data_dir=tmp_path, import_cookie_from_link_parser=False)
    try:
        # 1) Apple 仅逐行，QQ 有逐字且整体比 Apple 晚 2.0s -> 应自动对齐偏移并保留原 song_id
        apple_line_only = {
            "song_id": "1512550707",
            "lines": [
                {"time_ms": 24800, "time_sec": 24.8, "end_ms": 30800, "end_sec": 30.8, "text": "人若初见 泪雨不怨", "ttext": ""},
                {"time_ms": 31900, "time_sec": 31.9, "end_ms": 37100, "end_sec": 37.1, "text": "故人心却缱绻纸鸢", "ttext": ""},
                {"time_ms": 38900, "time_sec": 38.9, "end_ms": 44900, "end_sec": 44.9, "text": "这一生为谁而恋", "ttext": ""},
            ],
            "instrumental": False,
        }
        qq_word_lrc = {
            "song_id": "qq_nalan",
            "lines": [
                {
                    "time_ms": 26800,
                    "time_sec": 26.8,
                    "end_ms": 32800,
                    "end_sec": 32.8,
                    "text": "人若初见 泪雨不怨",
                    "ttext": "",
                    "words": [
                        {"start_ms": 26800, "end_ms": 28000, "start_sec": 26.8, "end_sec": 28.0, "text": "人若"},
                        {"start_ms": 28000, "end_ms": 32800, "start_sec": 28.0, "end_sec": 32.8, "text": "初见"},
                    ],
                },
                {"time_ms": 33900, "time_sec": 33.9, "end_ms": 39100, "end_sec": 39.1, "text": "故人心却缱绻纸鸢", "ttext": ""},
                {"time_ms": 40900, "time_sec": 40.9, "end_ms": 46900, "end_sec": 46.9, "text": "这一生为谁而恋", "ttext": ""},
            ],
            "instrumental": False,
        }
        room.clients["apple"].get_lyrics = AsyncMock(return_value=apple_line_only)
        room.clients["qq"].search_songs = AsyncMock(
            return_value=[{"id": "qq_nalan", "name": "纳兰", "artist": "银临", "duration_sec": 220.0}]
        )
        room.clients["qq"].get_lyrics = AsyncMock(return_value=qq_word_lrc)
        room.clients["netease"].search_songs = AsyncMock(return_value=[])

        merged = await room.get_enhanced_lyrics(
            "apple",
            "1512550707",
            track={"id": "1512550707", "name": "纳兰", "artist": "Yin Lin", "duration_sec": 219.5},
        )
        assert merged["song_id"] == "1512550707"
        assert merged["lyric_source"] == "qq"
        assert len(merged["lines"][0]["words"]) == 2
        # 时间已按 -2.0s 对齐回 Apple 音频
        assert abs(merged["lines"][0]["time_sec"] - 24.8) < 0.05
        assert abs(merged["lines"][0]["words"][0]["start_sec"] - 24.8) < 0.05

        # 2) Apple 无歌词，网易云有逐字歌词 -> 应补齐
        room.clients["apple"].get_lyrics = AsyncMock(return_value={"song_id": "1681471773", "lines": [], "instrumental": False})
        room.clients["qq"].search_songs = AsyncMock(return_value=[])
        room.clients["netease"].search_songs = AsyncMock(
            return_value=[{"id": "ne_mxyx", "name": "命悬一线", "artist": "河图", "duration_sec": 240.0}]
        )
        room.clients["netease"].get_lyrics = AsyncMock(
            return_value={
                "song_id": "ne_mxyx",
                "lines": [
                    {
                        "time_ms": 10000,
                        "time_sec": 10.0,
                        "text": "命悬一线",
                        "ttext": "",
                        "words": [
                            {"start_ms": 10000, "end_ms": 10500, "start_sec": 10.0, "end_sec": 10.5, "text": "命"},
                            {"start_ms": 10500, "end_ms": 11000, "start_sec": 10.5, "end_sec": 11.0, "text": "悬"},
                        ],
                    },
                    {"time_ms": 12000, "time_sec": 12.0, "text": "一念之间", "ttext": ""},
                    {"time_ms": 15000, "time_sec": 15.0, "text": "风起云涌", "ttext": ""},
                ],
                "instrumental": False,
            }
        )
        filled = await room.get_enhanced_lyrics(
            "apple",
            "1681471773",
            track={"id": "1681471773", "name": "命悬一线", "artist": "河图", "duration_sec": 241.0},
        )
        assert filled["song_id"] == "1681471773"
        assert filled["lyric_source"] == "netease"
        assert len(filled["lines"]) == 3
        assert len(filled["lines"][0]["words"]) == 2

        # 3) Apple 无歌词但跨平台候选时长相差超过 4s（不同剪辑/前奏版）-> 拒绝误贴，保留空词不强行错位
        room.clients["apple"].get_lyrics = AsyncMock(return_value={"song_id": "am_dur_mismatch", "lines": [], "instrumental": False})
        room.clients["qq"].search_songs = AsyncMock(
            return_value=[{"id": "qq_long_ver", "name": "旧梦", "artist": "歌手甲", "duration_sec": 220.0}]
        )
        room.clients["qq"].get_lyrics = AsyncMock(return_value=qq_word_lrc)
        room.clients["netease"].search_songs = AsyncMock(return_value=[])
        rejected_dur = await room.get_enhanced_lyrics(
            "apple",
            "am_dur_mismatch",
            track={"id": "am_dur_mismatch", "name": "旧梦", "artist": "歌手甲", "duration_sec": 210.0},
        )
        assert rejected_dur["lines"] == []
        assert "lyric_source" not in rejected_dur

        # 4) Apple 有逐行但跨平台候选与原版拍速/间奏离散度过高（MAD > 1.2s）-> 拒绝覆盖，保留原版准确逐行
        apple_base_drift = {
            "song_id": "am_mad_reject",
            "lines": [
                {"time_ms": 10000, "time_sec": 10.0, "text": "山河远阔人间烟火", "ttext": ""},
                {"time_ms": 20000, "time_sec": 20.0, "text": "无一是你无一不是你", "ttext": ""},
                {"time_ms": 30000, "time_sec": 30.0, "text": "晚风吹过旧时巷口", "ttext": ""},
                {"time_ms": 40000, "time_sec": 40.0, "text": "星辰落满半生归途", "ttext": ""},
            ],
            "instrumental": False,
        }
        qq_drifted_word = {
            "song_id": "qq_drifted",
            "lines": [
                {
                    "time_ms": 10000,
                    "time_sec": 10.0,
                    "text": "山河远阔人间烟火",
                    "ttext": "",
                    "words": [
                        {"start_ms": 10000, "end_ms": 11000, "start_sec": 10.0, "end_sec": 11.0, "text": "山河"},
                        {"start_ms": 11000, "end_ms": 12000, "start_sec": 11.0, "end_sec": 12.0, "text": "远阔"},
                    ],
                },
                {"time_ms": 23000, "time_sec": 23.0, "text": "无一是你无一不是你", "ttext": ""},
                {"time_ms": 36000, "time_sec": 36.0, "text": "晚风吹过旧时巷口", "ttext": ""},
                {"time_ms": 49000, "time_sec": 49.0, "text": "星辰落满半生归途", "ttext": ""},
            ],
            "instrumental": False,
        }
        room.clients["apple"].get_lyrics = AsyncMock(return_value=apple_base_drift)
        room.clients["qq"].search_songs = AsyncMock(
            return_value=[{"id": "qq_drifted", "name": "星辰归途", "artist": "歌手乙", "duration_sec": 200.0}]
        )
        room.clients["qq"].get_lyrics = AsyncMock(return_value=qq_drifted_word)
        room.clients["netease"].search_songs = AsyncMock(return_value=[])
        kept_base = await room.get_enhanced_lyrics(
            "apple",
            "am_mad_reject",
            track={"id": "am_mad_reject", "name": "星辰归途", "artist": "歌手乙", "duration_sec": 200.5},
        )
        assert kept_base["song_id"] == "am_mad_reject"
        assert "lyric_source" not in kept_base
        assert len(kept_base["lines"]) == 4

        # 5) 存在 0.25s 轻微整体偏移及单行 0.5s 局部漂移时，应精确对齐到原版行时间且保持字间时长
        apple_fine = {
            "song_id": "am_fine_align",
            "lines": [
                {"time_ms": 10000, "time_sec": 10.0, "text": "清风徐来水波不兴", "ttext": ""},
                {"time_ms": 20000, "time_sec": 20.0, "text": "月出东山徘徊斗牛", "ttext": ""},
                {"time_ms": 30000, "time_sec": 30.0, "text": "白露横江水光接天", "ttext": ""},
            ],
            "instrumental": False,
        }
        qq_fine = {
            "song_id": "qq_fine",
            "lines": [
                {
                    "time_ms": 10250,
                    "time_sec": 10.25,
                    "text": "清风徐来水波不兴",
                    "ttext": "",
                    "words": [
                        {"start_ms": 10250, "end_ms": 11250, "start_sec": 10.25, "end_sec": 11.25, "text": "清风"},
                        {"start_ms": 11250, "end_ms": 12250, "start_sec": 11.25, "end_sec": 12.25, "text": "徐来"},
                    ],
                },
                {
                    "time_ms": 20750,
                    "time_sec": 20.75,
                    "text": "月出东山徘徊斗牛",
                    "ttext": "",
                    "words": [
                        {"start_ms": 20750, "end_ms": 21750, "start_sec": 20.75, "end_sec": 21.75, "text": "月出"},
                        {"start_ms": 21750, "end_ms": 22750, "start_sec": 21.75, "end_sec": 22.75, "text": "东山"},
                    ],
                },
                {"time_ms": 30250, "time_sec": 30.25, "text": "白露横江水光接天", "ttext": ""},
            ],
            "instrumental": False,
        }
        room.clients["apple"].get_lyrics = AsyncMock(return_value=apple_fine)
        room.clients["qq"].search_songs = AsyncMock(
            return_value=[{"id": "qq_fine", "name": "赤壁赋", "artist": "歌手丙", "duration_sec": 180.0}]
        )
        room.clients["qq"].get_lyrics = AsyncMock(return_value=qq_fine)
        room.clients["netease"].search_songs = AsyncMock(return_value=[])
        fine_merged = await room.get_enhanced_lyrics(
            "apple",
            "am_fine_align",
            track={"id": "am_fine_align", "name": "赤壁赋", "artist": "歌手丙", "duration_sec": 180.2},
        )
        assert fine_merged["lyric_source"] == "qq"
        assert abs(fine_merged["lines"][0]["time_sec"] - 10.0) < 0.05
        assert abs(fine_merged["lines"][1]["time_sec"] - 20.0) < 0.05
        assert abs(fine_merged["lines"][1]["words"][0]["start_sec"] - 20.0) < 0.05
        assert abs(fine_merged["lines"][1]["words"][0]["end_sec"] - 21.0) < 0.05
    finally:
        for cli in room.clients.values():
            await cli.close()


@pytest.mark.asyncio
async def test_live_apple_music_cross_platform_word_lyrics(tmp_path: Path):
    """真机联网验证 Apple Music 中文曲目在仅逐行或无词时，跨平台补全 QQ/网易云逐字歌词。"""
    room = MusicRoomService(data_dir=tmp_path, import_cookie_from_link_parser=False)
    try:
        # 1) 经典热门曲目（周杰伦《晴天》）在 Apple 缺逐字时应能补出 QQ/网易云逐字歌词
        room.clients["apple"].get_lyrics = AsyncMock(return_value={"song_id": "am_qingtian", "lines": [], "instrumental": False})
        lrc = await room.get_enhanced_lyrics(
            "apple",
            "am_qingtian",
            track={
                "id": "am_qingtian",
                "name": "晴天",
                "artist": "Jay Chou",
                "duration_sec": 269.0,
            },
        )
        assert lrc["lines"]
        assert lrc.get("lyric_source") in ("qq", "netease")
        assert any(isinstance(ln.get("words"), list) and len(ln["words"]) >= 2 for ln in lrc["lines"])

        # 2) Apple 无歌词的国风曲目（《七月的烟火》）即使两家也只有逐行，也应成功补出完整歌词
        room.clients["apple"].get_lyrics = AsyncMock(return_value={"song_id": "6806771580", "lines": [], "instrumental": False})
        lrc2 = await room.get_enhanced_lyrics(
            "apple",
            "6806771580",
            track={
                "id": "6806771580",
                "name": "七月的烟火 (《沧元图3》动画柳七月官方生贺曲)",
                "artist": "Xuan Shang",
                "duration_sec": 224.0,
            },
        )
        assert len(lrc2["lines"]) > 10
        assert lrc2.get("lyric_source") in ("qq", "netease")
    finally:
        for cli in room.clients.values():
            await cli.close()


def test_apple_audio_cache_ttl_and_orphan_cleanup(tmp_path: Path):
    """验证音频缓存按自定义过期时长/数量清理、保留当前播放曲目及清理孤儿元数据。"""
    import os

    room = MusicRoomService(
        data_dir=tmp_path,
        import_cookie_from_link_parser=False,
        default_platform="apple",
        audio_cache_ttl_hours=6,
        audio_cache_max_files=10,
    )
    cache_dir = room.clients["apple"].cache_dir
    now_ts = 2_000_000_000.0

    # 1) 旧缓存（10 小时前，应被按 TTL 清理）
    old_audio = cache_dir / "1001_hires.flac"
    old_meta = cache_dir / "1001_hires.json"
    old_audio.write_bytes(b"a" * 20480)
    old_meta.write_text('{"level":"hires"}', encoding="utf-8")
    os.utime(old_audio, (now_ts - 10 * 3600, now_ts - 10 * 3600))

    # 2) 新缓存（1 小时前，应保留）
    fresh_audio = cache_dir / "1002_hires.flac"
    fresh_meta = cache_dir / "1002_hires.json"
    fresh_audio.write_bytes(b"b" * 20480)
    fresh_meta.write_text('{"level":"hires"}', encoding="utf-8")
    os.utime(fresh_audio, (now_ts - 3600, now_ts - 3600))

    # 3) 正在播放的旧缓存（12 小时前，受保护不应误删）
    playing_audio = cache_dir / "1003_hires.flac"
    playing_meta = cache_dir / "1003_hires.json"
    playing_audio.write_bytes(b"c" * 20480)
    playing_meta.write_text('{"level":"hires"}', encoding="utf-8")
    os.utime(playing_audio, (now_ts - 12 * 3600, now_ts - 12 * 3600))

    # 4) 没有音频的孤儿 .json（应被清理）
    orphan_meta = cache_dir / "9999_hires.json"
    orphan_meta.write_text('{"level":"hires"}', encoding="utf-8")

    room.queue = [{"id": "1003", "name": "正在播放", "artist": "测试", "platform": "apple"}]
    room.current_index = 0

    res = room.cleanup_audio_cache(clear_all=False, now=now_ts)
    assert res["removed_audio"] == 1
    assert res["removed_meta"] == 1
    assert not old_audio.exists()
    assert not old_meta.exists()
    assert not orphan_meta.exists()
    assert fresh_audio.exists()
    assert playing_audio.exists()

    # 动态更新偏好（数量上限改成 1 且 TTL 改成 0）时立刻生效
    prefs = room.update_runtime_preferences(audio_cache_ttl_hours=0, audio_cache_max_files=1)
    assert prefs["audio_cache_ttl_hours"] == 0
    assert prefs["audio_cache_max_files"] == 1
    assert prefs["audio_cache_stats"]["audio_files"] <= 2

    # 手动全清时仍应保护当前正在播放的曲目，避免把播放中的文件删掉导致卡顿
    res_all = room.cleanup_audio_cache(clear_all=True, now=now_ts)
    assert res_all["stats"]["audio_files"] == 1
    assert playing_audio.exists()
    room.queue = []
    room.current_index = -1
    res_all_empty = room.cleanup_audio_cache(clear_all=True, now=now_ts)
    assert res_all_empty["stats"]["audio_files"] == 0
    assert res_all_empty["stats"]["meta_files"] == 0


@pytest.mark.asyncio
async def test_offline_freeze_progress_and_upcoming_preload(tmp_path: Path):
    """断线后冻结服务端估算进度不再空跑，且临近播完提前预加载并在 shuffle 下与真实切歌一致。"""
    import time as _time

    room = MusicRoomService(
        data_dir=tmp_path,
        default_quality="lossless",
        auto_recommend_enabled=False,
        import_cookie_from_link_parser=False,
    )
    room.client.get_lyrics = AsyncMock(
        side_effect=lambda sid: {"song_id": sid, "lines": [{"time_ms": 0, "time_sec": 0.0, "text": f"词-{sid}", "ttext": ""}], "instrumental": False}
    )
    room.client.get_song_url = AsyncMock(
        side_effect=lambda sid, level="lossless": {"ok": True, "song_id": sid, "url": f"https://example.com/{sid}.flac", "level": level, "br": 900000, "is_trial": False, "type": "flac"}
    )

    tracks = [
        {"id": "s1", "name": "歌1", "artist": "甲", "album": "A", "cover": "", "duration_sec": 200.0, "vip": False},
        {"id": "s2", "name": "歌2", "artist": "乙", "album": "A", "cover": "", "duration_sec": 210.0, "vip": False},
        {"id": "s3", "name": "歌3", "artist": "丙", "album": "A", "cover": "", "duration_sec": 220.0, "vip": False},
    ]
    await room.play_track(tracks[0], actor="测试", replace_queue=True, extra_tracks=tracks[1:])
    await room.set_modes(play_mode="shuffle", actor="测试")

    # 1) 客户端连上后又断线：进度应定格在断线时刻，不再随墙上时间继续增长
    dummy_ws = object()
    room.register_ws(dummy_ws)
    room.position_sec = 40.0
    room.position_updated_at = _time.time() - 5.0
    room.unregister_ws(dummy_ws)
    frozen_pos = room.position_sec
    assert frozen_pos >= 44.5
    assert room.should_freeze_progress() is True
    room.position_updated_at = _time.time() - 120.0
    assert room.estimated_position_sec() == frozen_pos

    # 2) 重新连上后刷新基准时间，不会把断线 120 秒直接叠加进去
    room.register_ws(dummy_ws)
    assert room.should_freeze_progress() is False
    assert abs(room.estimated_position_sec() - frozen_pos) < 1.5

    # 3) 预加载下一首：shuffle 下先锁定目标并预热音源与歌词，真正 next_track 时必须切到同一首
    pre = await room.preload_upcoming_track()
    assert pre["ok"] is True
    up = pre["upcoming"]
    assert up is not None and up["ready"] is True
    planned_id = up["id"]
    assert planned_id in ("s2", "s3")

    nxt = await room.next_track(actor="自动连播", ended_naturally=True, expected_song_id="s1")
    assert nxt["ok"] is True
    assert room.current_track["id"] == planned_id


@pytest.mark.asyncio
async def test_buffering_or_stalled_client_blocks_premature_server_auto_advance(tmp_path: Path):
    """客户端播放中途缓冲/卡住时，服务端必须冻结估算进度且禁止越权提前自动切歌。"""
    import time as _time

    room = MusicRoomService(
        data_dir=tmp_path,
        default_quality="lossless",
        auto_recommend_enabled=False,
        import_cookie_from_link_parser=False,
    )
    room.client.get_lyrics = AsyncMock(
        side_effect=lambda sid: {"song_id": sid, "lines": [], "instrumental": False}
    )
    room.client.get_song_url = AsyncMock(
        side_effect=lambda sid, level="lossless": {"ok": True, "song_id": sid, "url": f"https://example.com/{sid}.flac", "level": level, "br": 900000, "is_trial": False, "type": "flac"}
    )
    tracks = [
        {"id": "t1", "name": "棠梨煎雪", "artist": "银临", "album": "A", "cover": "", "duration_sec": 246.0, "vip": False},
        {"id": "t2", "name": "象王行", "artist": "关大洲", "album": "B", "cover": "", "duration_sec": 177.0, "vip": False},
    ]
    await room.play_track(tracks[0], actor="测试", replace_queue=True, extra_tracks=tracks[1:])
    dummy_ws = object()
    room.register_ws(dummy_ws)

    # 1) 正常播到 194 秒时突然进入缓冲（waiting/stalled）
    await room.sync_from_client(position_sec=194.0, duration_sec=246.0, is_playing=True, song_id="t1", platform="netease", buffering=True)
    assert room.should_freeze_progress() is True
    # 即使过去 60 秒超过总时长 246s，也不得推进进度或允许服务端自动切歌
    room.position_updated_at = _time.time() - 60.0
    assert room.estimated_position_sec() == 194.0
    assert room.can_server_auto_advance() is False

    # 2) 即使没发 buffering=True，若中途（194s，距结尾 >12s）长时间停报进度，也不得误切
    await room.sync_from_client(position_sec=194.0, duration_sec=246.0, is_playing=True, song_id="t1", platform="netease", buffering=False)
    room._last_client_progress_at = _time.time() - 60.0
    room.position_updated_at = _time.time() - 60.0
    assert room.should_freeze_progress() is True
    assert room.can_server_auto_advance() is False

    # 3) 恢复播放并接近歌尾（244s）后，允许服务端在超过总时长 +3s 后正常兜底自动切歌
    await room.sync_from_client(position_sec=244.0, duration_sec=246.0, is_playing=True, song_id="t1", platform="netease", buffering=False)
    room.position_updated_at = _time.time() - 6.0
    assert room.can_server_auto_advance() is True









