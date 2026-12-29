(() => {
  const { mountShell } = window.__ethos_core || { mountShell: (p, c) => {} };
  const API = '/api/endpoint-backup';
  const listEl = document.getElementById('eb-devices');
  const genEl = document.getElementById('eb-gens');
  const restoreBtn = document.getElementById('eb-restore');

  async function api(path, opts={}) {
    const r = await fetch(API+path, {credentials:'include', ...opts});
    if (!r.ok) throw new Error(await r.text());
    return r.json();
  }

  async function loadDevices() {
    const data = await api('/devices');
    listEl.innerHTML = '';
    data.devices.forEach(d => {
      const div = document.createElement('div');
      div.className = 'ui-card';
      div.innerHTML = `<strong>${d.name}</strong><br>ID: ${d.id}<br>Status: ${d.status||'idle'}<br>Last: ${d.last_run_at||'-'}<br><button data-id="${d.id}">Run backup</button>`;
      div.querySelector('button').onclick = async () => {
        const sched = await api('/schedules').then(r=>r.schedules.find(s=>s.device_id===d.id));
        if (!sched) return alert('No schedule');
        const res = await api(`/schedules/${sched.id}/run`, {method:'POST'});
        alert('Started: '+res.generation);
        loadDevices();
      };
      listEl.appendChild(div);
    });
  }

  async function loadGens() {
    const schedules = await api('/schedules');
    if (!schedules.schedules.length) { genEl.innerHTML='No schedules'; return; }
    const s = schedules.schedules[0];
    const gens = await api(`/schedules/${s.id}/generations`);
    genEl.innerHTML = gens.generations.map(g=>`<div><input type="radio" name="gen" value="${g.generation}"> ${g.generation}</div>`).join('');
  }

  restoreBtn?.addEventListener('click', async () => {
    const sel = document.querySelector('input[name="gen"]:checked');
    if (!sel) return alert('Select generation');
    const schedules = await api('/schedules');
    const s = schedules.schedules[0];
    const target = prompt('Target folder path:');
    if (!target) return;
    await api(`/schedules/${s.id}/restore`, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({generation: sel.value, target})});
    alert('Restore started');
  });

  loadDevices();
  loadGens();
  mountShell && mountShell(document.body, {title:'Endpoint Backup'});
})();