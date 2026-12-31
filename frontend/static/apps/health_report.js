/* Health Report App */
registerApp({
  id: "health_report",
  title: "Health Reports",
  mount: (host, ctx) => {
    host.innerHTML = `<div class="ui-card">
      <h2>Monthly Health Reports</h2>
      <button id="gen">Generate now</button>
      <div id="list"></div>
    </div>`;
    const listEl = host.querySelector("#list");
    const genBtn = host.querySelector("#gen");
    async function load() {
      const r = await api.get("/api/health/report");
      const reports = r.reports || [];
      if (reports.length === 0) {
        listEl.innerHTML = "<p>No reports yet.</p>";
        return;
      }
      listEl.innerHTML = "<table class='ui-table'><thead><tr><th>ID</th><th>Generated</th><th>Actions</th></tr></thead><tbody>" +
        reports.map(rep => `<tr><td>${rep.id}</td><td>${rep.generated_at}</td><td>
          <a href="/api/health/report/${rep.id}/html" target="_blank">HTML</a> |
          <a href="/api/health/report/${rep.id}/csv" download>CSV</a> |
          <a href="/api/health/report/${rep.id}/pdf" download>PDF</a>
        </td></tr>`).join("") + "</tbody></table>";
    }
    genBtn.onclick = async () => {
      await api.post("/api/health/report/generate");
      await load();
    };
    load();
  }
});