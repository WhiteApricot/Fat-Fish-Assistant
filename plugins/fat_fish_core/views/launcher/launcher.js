(async () => {
  const fragment = location.hash;
  history.replaceState(null, '', location.pathname);
  if (!fragment.startsWith('#ffa-login=')) {
    const status = document.getElementById('status');
    const token = localStorage.getItem('token');
    status.textContent = '正在读取肥鱼助手健康状态…';
    try {
      if (!token) throw new Error();
      const response = await fetch('/api/v1/plugins/extensions/fat_fish_core/status', {
        headers: {Authorization: 'Bearer ' + token}, cache: 'no-store'
      });
      const result = await response.json();
      if (!response.ok || result.status !== 'ok') throw new Error();
      const labels = {true:'正常', false:'未就绪', ready:'已就绪', disabled:'已关闭',
                      starting:'启动中', unavailable:'暂不可用'};
      status.textContent = '肥鱼助手 · 健康概览';
      for (const [key, name] of Object.entries({core_ready:'核心', memory_status:'长期记忆',
          connected:'QQ 连接', identity_matches:'账号核验', reminders:'提醒', forwards:'合并转发'})) {
        const row = document.createElement('p');
        row.textContent = name + '　' + (labels[result.data[key]] || '等待状态更新');
        document.body.appendChild(row);
      }
    } catch {
      status.textContent = '暂时无法读取健康状态，请检查管理登录状态和核心服务。';
      const link = document.createElement('a');
      link.href = '/#/auth/login';
      link.textContent = '登录 AstrBot';
      document.body.appendChild(link);
    }
    return;
  }
  try {
    if (location.hostname !== '127.0.0.1' || !fragment.startsWith('#ffa-login=')) throw new Error();
    const state = JSON.parse(decodeURIComponent(fragment.slice(11)));
    if (!state.token || !state.user || state.expires * 1000 < Date.now() || state.expires * 1000 > Date.now() + 61000) throw new Error();
    const response = await fetch('/api/platform/stats', {headers: {Authorization: 'Bearer ' + state.token}, cache: 'no-store'});
    if (!response.ok || (await response.json()).status !== 'ok') throw new Error();
    localStorage.setItem('token', state.token);
    localStorage.setItem('user', state.user);
    const upgrade = !!state.password_upgrade_required, md5 = !!state.md5_pwd_hint;
    const change = !!state.change_pwd_hint || (md5 && !upgrade);
    for (const [key, value] of Object.entries({change_pwd_hint: change, md5_pwd_hint: md5 && !upgrade, password_upgrade_required: upgrade})) {
      if (value) localStorage.setItem(key, 'true'); else localStorage.removeItem(key);
    }
    location.replace(change || upgrade ? '/#/auth/setup' : '/#/dashboard/default');
  } catch (_) {
    document.getElementById('status').textContent = '自动登录链接已失效，请重新启动设置入口，或手动登录。';
    const link = document.createElement('a'); link.href = '/#/auth/login'; link.textContent = '手动登录 AstrBot'; document.body.appendChild(link);
  }
})();
