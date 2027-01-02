(function () {
  const msg = document.getElementById('msg');
  function getBridge() { return window.AstrBotPluginView || window.AstrBotPluginPage || null; }
  async function waitBridge() {
    for (let i = 0; i < 40; i++) {
      const b = getBridge();
      if (b) return b;
      await new Promise((r) => setTimeout(r, 100));
    }
    return getBridge();
  }
  function resolveBase(d) {
    let base = String(d.public_base_url || '').trim().replace(/\/+$/, '');
    if (!base) {
      let host = '127.0.0.1';
      try { host = window.location.hostname || '127.0.0.1'; } catch (_) {}
      base = `http://${host}:${d.web_port || 7230}`;
    }
    return base;
  }
  const CONSOLE_QUALITY_OPTIONS = {
    netease: [
      ['jymaster', '超清母带 (jymaster)'],
      ['sky', '沉浸环绕声 (sky)'],
      ['jyeffect', '高清环绕声 (jyeffect)'],
      ['hires', 'Hi-Res (hires)'],
      ['lossless', 'SQ 无损 (lossless · 默认)'],
      ['exhigh', '极高音质 (exhigh)'],
      ['higher', '较高音质 (higher)'],
      ['standard', '标准音质 (standard)'],
    ],
    qq: [
      ['master', '臻品母带 (master)'],
      ['atmos_2', '臻品全景声 (atmos_2)'],
      ['hires', 'Hi-Res (hires)'],
      ['lossless', 'SQ 无损 (lossless · 默认)'],
      ['exhigh', 'HQ 高品质 (exhigh)'],
      ['higher', '标准音质 (higher)'],
      ['standard', '流畅音质 (standard)'],
    ],
    apple: [
      ['hires', '高解析度无损 · 24bit/192kHz (hires)'],
      ['lossless', '无损 ALAC · 24bit/48kHz (lossless · 默认)'],
      ['exhigh', '高质量 · AAC 256kbps (exhigh)'],
    ],
  };

  function renderConsoleQualities(plat, selected) {
    const sel = document.getElementById('cfgQuality');
    const opts = CONSOLE_QUALITY_OPTIONS[plat] || CONSOLE_QUALITY_OPTIONS.netease;
    sel.innerHTML = opts.map(([v, label]) => `<option value="${v}">${label}</option>`).join('');
    sel.value = opts.some(([v]) => v === selected) ? selected : 'lossless';
  }

  document.getElementById('cfgPlatform').addEventListener('change', (ev) => {
    renderConsoleQualities(ev.target.value, document.getElementById('cfgQuality').value);
  });

  async function load() {
    try {
      const b = await waitBridge();
      if (!b) throw new Error('未检测到 AstrBot 面板通信桥');
      if (typeof b.ready === 'function') await b.ready();
      const d = await b.apiGet('state');
      const rt = d.room || {};
      document.getElementById('openPlayer').href = resolveBase(d) + '/';
      document.getElementById('stPort').textContent = String(d.web_port || 7230);
      const platLabel = rt.platform_label || (rt.platform === 'qq' ? 'QQ音乐' : (rt.platform === 'apple' ? 'Apple Music' : '网易云音乐'));
      document.getElementById('stLogin').textContent = rt.logged_in && rt.profile
        ? `${platLabel} · ${rt.profile.nickname} (${rt.profile.user_id})`
        : `${platLabel} · 未登录（打开网页扫码）`;
      document.getElementById('stTrack').textContent = rt.current_track
        ? `${rt.is_playing ? '▶ ' : '⏸ '}《${rt.current_track.name}》 - ${rt.current_track.artist} (${rt.position_text}/${rt.duration_text})`
        : '当前空闲';
      document.getElementById('stClients').textContent = `${rt.online_clients || 0} 个页面在线 / 队列 ${rt.queue_total ?? (rt.queue || []).length} 首`;

      document.getElementById('cfgPort').value = d.web_port || 7230;
      document.getElementById('cfgPublic').value = d.public_base_url || '';
      const activePlat = d.default_platform || rt.platform || 'netease';
      document.getElementById('cfgPlatform').value = activePlat;
      renderConsoleQualities(activePlat, d.default_quality || 'lossless');
      document.getElementById('cfgSyncLinkParser').checked = d.import_cookie_from_link_parser !== false;
      document.getElementById('cfgInject').checked = d.auto_inject_context !== false;
      document.getElementById('cfgPrivateOnly').checked = d.private_chat_only_inject !== false;
      document.getElementById('cfgAutoRec').checked = d.auto_recommend_enabled !== false;
      document.getElementById('cfgAuth').checked = !!d.auth_enabled;
      document.getElementById('cfgUser').value = d.auth_username || '';
      document.getElementById('cfgPwd').value = '';
      document.getElementById('cfgWebActorQQ').value = d.web_actor_qq || '';
      const ovEl = document.getElementById('cfgWebActorOverride');
      ovEl.value = d.web_actor_name_override || '';
      ovEl.placeholder = `当前生效：${d.resolved_web_actor_name || '网页端'}`;
      document.getElementById('cfgLogRetention').value = String(d.action_log_retention_minutes ?? 1440);
      document.getElementById('cfgBotLogMins').value = String(d.bot_visible_log_minutes ?? 30);
      document.getElementById('cfgBotLogMax').value = String(d.bot_visible_log_max_items ?? 10);
      document.getElementById('cfgLyricBefore').value = String(d.lyric_context_before ?? 2);
      document.getElementById('cfgLyricAfter').value = String(d.lyric_context_after ?? 2);
      document.getElementById('cfgAudioCacheTtl').value = String(d.audio_cache_ttl_hours ?? 24);
      document.getElementById('cfgAudioCacheMax').value = String(d.audio_cache_max_files ?? 24);
      const cacheSt = d.audio_cache_stats || {};
      const cacheMb = ((cacheSt.total_bytes || 0) / (1024 * 1024)).toFixed(1);
      document.getElementById('cfgAudioCacheSummary').textContent = `当前音频缓存：${cacheSt.audio_files ?? 0} 首音频 / ${cacheSt.meta_files ?? 0} 个元数据，共约 ${cacheMb} MB`;
      document.getElementById('cfgCustomPrompt').value = d.custom_context_prompt || '';
      window.__mtDefaultPrompt = d.default_context_prompt || '';
      msg.textContent = '已加载最新状态。';
    } catch (e) {
      msg.textContent = '读取失败：' + (e.message || e);
    }
  }
  document.getElementById('btnReload').addEventListener('click', load);
  document.getElementById('btnFillDefaultTpl').addEventListener('click', () => {
    if (window.__mtDefaultPrompt) {
      document.getElementById('cfgCustomPrompt').value = window.__mtDefaultPrompt;
      msg.textContent = '已填入默认视角模板，修改后点击保存设置即可生效。';
    }
  });
  document.getElementById('btnClearCache').addEventListener('click', async () => {
    try {
      const b = await waitBridge();
      const res = await b.apiPost('cache_clear', { clear_all: true });
      const mb = ((res.freed_bytes || 0) / (1024 * 1024)).toFixed(1);
      msg.textContent = `已清理 ${res.removed_audio || 0} 首音频缓存、${res.removed_meta || 0} 个残留记录，释放 ${mb} MB。`;
      await load();
    } catch (e) {
      msg.textContent = '清理缓存失败：' + (e.message || e);
    }
  });
  document.getElementById('btnSave').addEventListener('click', async () => {
    try {
      const b = await waitBridge();
      const payload = {
        web_port: parseInt(document.getElementById('cfgPort').value, 10) || 7230,
        public_base_url: document.getElementById('cfgPublic').value.trim(),
        default_platform: document.getElementById('cfgPlatform').value,
        default_quality: document.getElementById('cfgQuality').value,
        import_cookie_from_link_parser: document.getElementById('cfgSyncLinkParser').checked,
        auto_inject_context: document.getElementById('cfgInject').checked,
        private_chat_only_inject: document.getElementById('cfgPrivateOnly').checked,
        auto_recommend_enabled: document.getElementById('cfgAutoRec').checked,
        auth_enabled: document.getElementById('cfgAuth').checked,
        auth_username: document.getElementById('cfgUser').value.trim(),
        auth_password: document.getElementById('cfgPwd').value,
        web_actor_qq: document.getElementById('cfgWebActorQQ').value.trim(),
        web_actor_name_override: document.getElementById('cfgWebActorOverride').value.trim(),
        action_log_retention_minutes: parseInt(document.getElementById('cfgLogRetention').value, 10) || 0,
        bot_visible_log_minutes: parseInt(document.getElementById('cfgBotLogMins').value, 10) || 0,
        bot_visible_log_max_items: parseInt(document.getElementById('cfgBotLogMax').value, 10) || 10,
        lyric_context_before: parseInt(document.getElementById('cfgLyricBefore').value, 10) || 0,
        lyric_context_after: parseInt(document.getElementById('cfgLyricAfter').value, 10) || 0,
        audio_cache_ttl_hours: parseInt(document.getElementById('cfgAudioCacheTtl').value, 10) || 0,
        audio_cache_max_files: parseInt(document.getElementById('cfgAudioCacheMax').value, 10) || 0,
        custom_context_prompt: document.getElementById('cfgCustomPrompt').value,
      };
      await b.apiPost('settings', payload);
      msg.textContent = '设置已保存。';
      await load();
    } catch (e) {
      msg.textContent = '保存失败：' + (e.message || e);
    }
  });
  load();
})();
