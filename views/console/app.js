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
  async function load() {
    try {
      const b = await waitBridge();
      if (!b) throw new Error('未检测到 AstrBot 面板通信桥');
      if (typeof b.ready === 'function') await b.ready();
      const d = await b.apiGet('state');
      const rt = d.room || {};
      document.getElementById('openPlayer').href = resolveBase(d) + '/';
      document.getElementById('stPort').textContent = String(d.web_port || 7230);
      const platLabel = rt.platform_label || (rt.platform === 'qq' ? 'QQ音乐' : '网易云音乐');
      document.getElementById('stLogin').textContent = rt.logged_in && rt.profile
        ? `${platLabel} · ${rt.profile.nickname} (${rt.profile.user_id})`
        : `${platLabel} · 未登录（打开网页扫码）`;
      document.getElementById('stTrack').textContent = rt.current_track
        ? `${rt.is_playing ? '▶ ' : '⏸ '}《${rt.current_track.name}》 - ${rt.current_track.artist} (${rt.position_text}/${rt.duration_text})`
        : '当前空闲';
      document.getElementById('stClients').textContent = `${rt.online_clients || 0} 个页面在线 / 队列 ${rt.queue_total ?? (rt.queue || []).length} 首`;

      document.getElementById('cfgPort').value = d.web_port || 7230;
      document.getElementById('cfgPublic').value = d.public_base_url || '';
      document.getElementById('cfgPlatform').value = d.default_platform || rt.platform || 'netease';
      document.getElementById('cfgQuality').value = d.default_quality || 'lossless';
      document.getElementById('cfgInject').checked = d.auto_inject_context !== false;
      document.getElementById('cfgPrivateOnly').checked = d.private_chat_only_inject !== false;
      document.getElementById('cfgAutoRec').checked = d.auto_recommend_enabled !== false;
      document.getElementById('cfgAuth').checked = !!d.auth_enabled;
      document.getElementById('cfgUser').value = d.auth_username || '';
      document.getElementById('cfgPwd').value = '';
      msg.textContent = '已加载最新状态。';
    } catch (e) {
      msg.textContent = '读取失败：' + (e.message || e);
    }
  }
  document.getElementById('btnReload').addEventListener('click', load);
  document.getElementById('btnSave').addEventListener('click', async () => {
    try {
      const b = await waitBridge();
      const payload = {
        web_port: parseInt(document.getElementById('cfgPort').value, 10) || 7230,
        public_base_url: document.getElementById('cfgPublic').value.trim(),
        default_platform: document.getElementById('cfgPlatform').value,
        default_quality: document.getElementById('cfgQuality').value,
        auto_inject_context: document.getElementById('cfgInject').checked,
        private_chat_only_inject: document.getElementById('cfgPrivateOnly').checked,
        auto_recommend_enabled: document.getElementById('cfgAutoRec').checked,
        auth_enabled: document.getElementById('cfgAuth').checked,
        auth_username: document.getElementById('cfgUser').value.trim(),
        auth_password: document.getElementById('cfgPwd').value,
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
