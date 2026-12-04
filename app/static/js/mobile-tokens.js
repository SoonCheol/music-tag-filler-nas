'use strict';
(() => {
  const $ = id => document.getElementById(id);
  const endpoint = '/api/mobile-token-admin';
  let busy = false;
  async function request(method = 'GET', suffix = '', body) {
    const response = await fetch(endpoint + suffix, {
      method, credentials: 'same-origin', cache: 'no-store', redirect: 'error',
      headers: {'X-Requested-With': 'MetaFill-Token-Admin', 'Content-Type': 'application/json'},
      ...(body === undefined ? {} : {body: JSON.stringify(body)})
    });
    const data = await response.json().catch(() => null);
    if (!response.ok || !data) throw new Error('요청 실패 (HTTP ' + response.status + ')');
    return data;
  }
  async function refresh() {
    const data = await request();
    $('legacy').hidden = !data.legacy_enabled;
    $('tokens').replaceChildren();
    if (!data.tokens.length) $('tokens').textContent = '발급된 토큰이 없습니다.';
    for (const entry of data.tokens) {
      const row = document.createElement('div'); row.className = 'row';
      const label = document.createElement('span'); label.textContent = entry.name;
      const date = document.createElement('small'); date.textContent = new Date(entry.created_at).toLocaleString();
      label.append(date);
      const remove = document.createElement('button'); remove.textContent = '삭제'; remove.type = 'button';
      remove.addEventListener('click', async () => {
        if (busy || !confirm('이 토큰을 삭제하면 해당 토큰으로 연결한 앱은 다시 연결해야 합니다. 삭제할까요?')) return;
        busy = true; remove.disabled = true;
        try {
          await request('DELETE', '/' + encodeURIComponent(entry.id));
          if ($('token').dataset.id === entry.id) { $('token').value = ''; $('issued').hidden = true; }
          await refresh(); $('status').textContent = '토큰을 삭제했습니다.';
        } catch (error) { $('status').textContent = error.message; }
        finally { busy = false; remove.disabled = false; }
      });
      row.append(label, remove); $('tokens').append(row);
    }
  }
  $('create').addEventListener('click', async () => {
    if (busy) return;
    busy = true; $('create').disabled = true;
    try {
      const data = await request('POST', '', {name: $('name').value.trim()});
      $('token').value = data.token; $('token').dataset.id = data.id; $('issued').hidden = false;
      $('status').textContent = '토큰을 생성했습니다. 복사하여 앱에 붙여넣으세요.';
      await refresh();
    } catch (error) { $('status').textContent = error.message; }
    finally { busy = false; $('create').disabled = false; }
  });
  $('copy').addEventListener('click', async () => {
    const field = $('token');
    if (!field.value) return;
    try {
      if (!navigator.clipboard) throw new Error('clipboard unavailable');
      await navigator.clipboard.writeText(field.value);
      $('status').textContent = '복사했습니다. 앱에 붙여넣으세요.';
    } catch (_) {
      field.focus(); field.select(); field.setSelectionRange(0, field.value.length);
      $('status').textContent = document.execCommand('copy') ? '복사했습니다.' : '선택된 토큰을 길게 눌러 복사하세요.';
    }
  });
  refresh().catch(error => { $('status').textContent = error.message; $('create').disabled = true; });
})();
