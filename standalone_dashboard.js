(() => {
  window.addEventListener('hashchange', () => {
    if (location.hash) location.reload();
  });
  const fragment = location.hash.slice(1);
  if (fragment) {
    sessionStorage.setItem('cyrene-token', fragment);
    history.replaceState(null, '', location.pathname);
  }
  const token = sessionStorage.getItem('cyrene-token');
  const api = '/astrbot_plugin_cyrene_memory/';
  async function request(relative, method, body) {
    const response = await fetch(api + relative, {
      method,
      headers: {'Authorization': 'Bearer ' + (token || ''), 'Content-Type': 'application/json'},
      body: body === undefined ? undefined : JSON.stringify(body)
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error);
    return data;
  }
  window.AstrBotPluginPage = {
    apiGet: (path, params) => request(path + '?' + new URLSearchParams(params), 'GET'),
    apiPost: (path, body) => request(path, 'POST', body)
  };
})();
