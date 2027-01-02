import { mountShell } from '../core/ui-shell.js';
import { apiRequest } from '../core/api.js';

const API = '/api/endpoint-backup';
const listEl = document.getElementById('eb-devices');
const genEl = document.getElementById('eb-gens');
const restoreBtn = document.getElementById('eb-restore');

async function loadDevices() {
  const data = await apiRequest(`${API}/devices`);
  if (!listEl) return;
  listEl.innerHTML = '';
  data.devices.forEach(d => {
    const div = document.createElement('div');
    div.className = 'ui-card';
    const strong = document.createElement('strong');
    strong.textContent = d.name;
    div.appendChild(strong);
    const br1 = document.createElement('br');
    div.appendChild(br1);
    const idNode = document.createTextNode(`ID: ${d.id}`);
    div.appendChild(idNode);
    const br2 = document.createElement('br');
    div.appendChild(br2);
    const statusNode = document.createTextNode(`Status: ${d.status || 'idle'}`);
    div.appendChild(statusNode);
    const br3 = document.createElement('br');
    div.appendChild(br3);
    const lastNode = document.createTextNode(`Last: ${d.last_run_at || '-'}`);
    div.appendChild(lastNode);
    const br4 = document.createElement('br');
    div.appendChild(br4);
    const btn = document.createElement('button');
    btn.dataset.id = d.id;
    btn.textContent = 'Run backup';
    div.appendChild(btn);
    btn.addEventListener('click', async () => {
      const scheds = await apiRequest(`${API}/schedules`);
      const sched = scheds.schedules.find(s => s.device_id === d.id);
      if (!sched) return alert('No schedule');
      const res = await apiRequest(`${API}/schedules/${sched.id}/run`, { method: 'POST' });
      alert('Started: ' + res.generation);
      loadDevices();
    });
    listEl.appendChild(div);
  });
}

async function loadGens() {
  if (!genEl) return;
  const schedules = await apiRequest(`${API}/schedules`);
  if (!schedules.schedules.length) {
    genEl.textContent = 'No schedules';
    return;
  }
  const s = schedules.schedules[0];
  const gens = await apiRequest(`${API}/schedules/${s.id}/generations`);
  while (genEl.firstChild) genEl.removeChild(genEl.firstChild);
  gens.generations.forEach(g => {
    const wrapper = document.createElement('div');
    const input = document.createElement('input');
    input.type = 'radio';
    input.name = 'gen';
    input.value = g.generation;
    wrapper.appendChild(input);
    const textNode = document.createTextNode(' ' + g.generation);
    wrapper.appendChild(textNode);
    genEl.appendChild(wrapper);
  });
}

restoreBtn?.addEventListener('click', async () => {
  const sel = document.querySelector('input[name="gen"]:checked');
  if (!sel) return alert('Select generation');
  const schedules = await apiRequest(`${API}/schedules`);
  const s = schedules.schedules[0];
  const target = prompt('Target folder path:');
  if (!target) return;
  await apiRequest(`${API}/schedules/${s.id}/restore`, { method: 'POST', body: { generation: sel.value, target } });
  alert('Restore started');
});

mountShell(document.body, {title:'Endpoint Backup'});
loadDevices();
loadGens();