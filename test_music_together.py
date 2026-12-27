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




