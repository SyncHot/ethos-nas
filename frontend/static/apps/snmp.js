/* SNMP config UI */
export function render(container, ctx) {
  container.innerHTML = `
    <div class="ui-card">
      <h2>SNMP</h2>
      <p>Configure net-snmp community strings, views and traps.</p>
      <div id="snmp-status"></div>
      <form id="snmp-form">
        <label>Enabled
          <input type="checkbox" id="snmp-enabled">
        </label>
        <div id="communities"></div>
        <button type="submit">Save</button>
      </form>
    </div>
  `;
  const statusEl = container.querySelector('#snmp-status');
  const form = container.querySelector('#snmp-form');
  const enabledCb = container.querySelector('#snmp-enabled');
  const communitiesEl = container.querySelector('#communities');

  async function load() {
    const cfg = await ctx.apiJsonFetch('/api/snmp/config');
    enabledCb.checked = cfg.enabled;
    communitiesEl.innerHTML = '';
    (cfg.community_strings || []).forEach((c, i) => {
      const row = document.createElement('div');
      row.innerHTML = `
        <input placeholder="name" value="${c.name}" data-idx="${i}" data-field="name">
        <label>RO <input type="checkbox" ${c.ro ? 'checked' : ''} data-idx="${i}" data-field="ro"></label>
      `;
      communitiesEl.appendChild(row);
    });
    statusEl.textContent = 'Current config loaded';
  }
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const payload = { enabled: enabledCb.checked, community_strings: [] };
    document.querySelectorAll('#communities input[data-field="name"]').forEach(inp => {
      const idx = inp.dataset.idx;
      const roCb = document.querySelector(`#communities input[data-field="ro"][data-idx="${idx}"]`);
      payload.community_strings.push({ name: inp.value, ro: roCb.checked });
    });
    await ctx.apiJsonFetch('/api/snmp/config', { method: 'POST', body: JSON.stringify(payload) });
    ctx.notify.toast('SNMP config saved', 'success');
    load();
  });
  load();
}