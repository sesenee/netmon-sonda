(() => {
  let currentPeriod = '24h';
  let currentTab = 'overview';
  let lastOverview = null;
  let hoverIdx = -1;
  let timelineHoverX = null;

  const $ = (id) => document.getElementById(id);
  const esc = (s) =>
    String(s ?? '').replace(/[&<>"']/g, (c) => ({
      '&': '&amp;',
      '<': '&lt;',
      '>': '&gt;',
      '"': '&quot;',
      "'": '&#39;',
    }[c]));

  const STATUS_LABELS = {
    ok: 'V pořádku',
    local_network: 'Lokální síť (router)',
    isp_outage: 'Výpadek ISP',
    dns_failure: 'Výpadek DNS',
    degraded: 'Degradace / packet loss',
  };

  function statusBadge(st) {
    const lbl = esc(STATUS_LABELS[st] || st);
    if (st === 'ok') return `<span class="badge b-ok">${lbl}</span>`;
    if (st === 'isp_outage' || st === 'dns_failure') return `<span class="badge b-err">${lbl}</span>`;
    if (st === 'local_network') return `<span class="badge b-info">${lbl}</span>`;
    return `<span class="badge b-warn">${lbl}</span>`;
  }

  function toast(msg, kind = 'info', duration = 4500) {
    const el = $('toast');
    el.className = 'toast' + (kind && kind !== 'info' ? ` toast-${kind}` : '');
    el.textContent = msg;
    el.style.display = 'block';
    clearTimeout(toast._t);
    toast._t = setTimeout(() => { el.style.display = 'none'; }, duration);
  }
  $('toast').addEventListener('click', () => { $('toast').style.display = 'none'; });

  async function api(url, opts) {
    const r = await fetch(url, opts);
    const data = await r.json();
    if (!r.ok || data.ok === false) {
      throw new Error(data.error || `HTTP ${r.status}`);
    }
    return data;
  }

  function fmtMs(v) {
    return (v === null || v === undefined) ? 'DOWN' : `${Number(v).toFixed(1)} ms`;
  }

  function fmtLoss(v) {
    return (v === null || v === undefined) ? '–' : `${Number(v).toFixed(1)} % loss`;
  }

  function fmtCzTime(iso) {
    if (!iso) return '–';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleString('cs-CZ');
  }

  function fmtAxisTime(tsSec, spanSec) {
    const d = new Date(tsSec * 1000);
    const hh = String(d.getHours()).padStart(2, '0');
    const mm = String(d.getMinutes()).padStart(2, '0');
    if (spanSec <= 86400 * 1.1) return `${hh}:${mm}`;
    return `${d.getDate()}.${d.getMonth() + 1}. ${hh}:${mm}`;
  }

  function showTooltip(clientX, clientY, html) {
    const tt = $('chartTooltip');
    if (!tt) return;
    tt.innerHTML = html;
    tt.style.display = 'block';
    const r = tt.getBoundingClientRect();
    let left = clientX + 14;
    let top = clientY - r.height - 14;
    if (left + r.width > window.innerWidth - 10) left = clientX - r.width - 14;
    if (left < 8) left = 8;
    if (top < 8) top = clientY + 16;
    tt.style.left = `${left}px`;
    tt.style.top = `${top}px`;
  }

  function hideTooltip() {
    const tt = $('chartTooltip');
    if (tt) tt.style.display = 'none';
  }

  /* ==================== GRAFY (OFFLINE-SAFE CANVAS) ==================== */
  function drawTimelineChart(data) {
    const canvas = $('timelineChart');
    if (!canvas || !data || !data.stats) return;
    const rect = canvas.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    const W = Math.max(300, Math.floor(rect.width));
    const H = Math.max(82, Math.floor(rect.height));
    canvas.width = W * dpr;
    canvas.height = H * dpr;
    const ctx = canvas.getContext('2d');
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, W, H);

    const pad = { top: 10, right: 16, bottom: 26, left: 16 };
    const cw = W - pad.left - pad.right;
    const barY = pad.top;
    const barH = H - pad.top - pad.bottom;

    const tsStart = data.stats.ts_start;
    const tsEnd = Math.max(tsStart + 60, data.stats.ts_end);
    const span = tsEnd - tsStart;

    ctx.fillStyle = 'rgba(34, 197, 94, 0.25)';
    ctx.fillRect(pad.left, barY, cw, barH);
    ctx.strokeStyle = 'rgba(34, 197, 94, 0.45)';
    ctx.lineWidth = 1;
    ctx.strokeRect(pad.left, barY, cw, barH);

    for (const p of (data.chart_points || [])) {
      if (p.status === 'ok') continue;
      const x = pad.left + ((p.ts - tsStart) / span) * cw;
      if (x < pad.left || x > pad.left + cw) continue;
      ctx.fillStyle = p.status === 'local_network'
        ? '#38bdf8'
        : (p.status === 'isp_outage' || p.status === 'dns_failure' ? '#ef4444' : '#f59e0b');
      ctx.fillRect(Math.max(pad.left, x - 1.5), barY, 3, barH);
    }

    for (const inc of (data.incidents || [])) {
      const x1 = pad.left + Math.max(0, (inc.start_ts - tsStart) / span) * cw;
      const x2 = pad.left + Math.min(1, (inc.end_ts - tsStart) / span) * cw;
      if (x2 < pad.left || x1 > pad.left + cw) continue;
      ctx.fillStyle = inc.status === 'local_network'
        ? '#38bdf8'
        : (inc.status === 'isp_outage' || inc.status === 'dns_failure' ? '#ef4444' : '#f59e0b');
      ctx.fillRect(x1, barY, Math.max(3, x2 - x1), barH);
    }

    ctx.fillStyle = '#8f9bb3';
    ctx.font = '11px ui-monospace, monospace';
    ctx.textAlign = 'center';
    const ticks = 6;
    for (let i = 0; i <= ticks; i++) {
      const x = pad.left + (i / ticks) * cw;
      ctx.fillText(fmtAxisTime(tsStart + (i / ticks) * span, span), x, H - 8);
    }

    if (timelineHoverX !== null && timelineHoverX >= pad.left && timelineHoverX <= pad.left + cw) {
      ctx.strokeStyle = '#ffffff';
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.moveTo(timelineHoverX, barY - 2);
      ctx.lineTo(timelineHoverX, barY + barH + 2);
      ctx.stroke();
    }
  }

  function drawLineChart(canvasId, points, series, yMaxFixed) {
    const canvas = $(canvasId);
    if (!canvas) return;
    const rect = canvas.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    const W = Math.max(280, Math.floor(rect.width));
    const H = Math.max(220, Math.floor(rect.height));
    canvas.width = W * dpr;
    canvas.height = H * dpr;
    const ctx = canvas.getContext('2d');
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, W, H);

    const pad = { top: 14, right: 14, bottom: 26, left: 44 };
    const cw = W - pad.left - pad.right;
    const ch = H - pad.top - pad.bottom;

    if (!points || points.length === 0) {
      ctx.fillStyle = '#8f9bb3';
      ctx.font = '13px system-ui, sans-serif';
      ctx.textAlign = 'center';
      ctx.fillText('Pro zvolené období zatím nejsou žádná data', W / 2, H / 2);
      return;
    }

    let yMax = yMaxFixed || 10;
    if (!yMaxFixed) {
      for (const s of series) {
        for (const p of points) {
          const v = p[s.key];
          if (typeof v === 'number' && v > yMax) yMax = v;
        }
      }
      yMax = Math.ceil(yMax * 1.15);
    }

    ctx.strokeStyle = 'rgba(143, 155, 179, 0.16)';
    ctx.lineWidth = 1;
    ctx.fillStyle = '#8f9bb3';
    ctx.font = '11px ui-monospace, monospace';
    ctx.textAlign = 'right';
    for (let i = 0; i <= 4; i++) {
      const y = pad.top + (i / 4) * ch;
      const val = yMax * (1 - i / 4);
      ctx.beginPath();
      ctx.moveTo(pad.left, y);
      ctx.lineTo(pad.left + cw, y);
      ctx.stroke();
      ctx.fillText(yMaxFixed ? `${Math.round(val)}%` : `${val.toFixed(0)}`, pad.left - 6, y + 4);
    }

    const tsStart = points[0].ts;
    const tsEnd = Math.max(tsStart + 1, points[points.length - 1].ts);
    const span = tsEnd - tsStart;

    ctx.textAlign = 'center';
    for (let i = 0; i <= 4; i++) {
      const x = pad.left + (i / 4) * cw;
      ctx.fillText(fmtAxisTime(tsStart + (i / 4) * span, span), x, H - 7);
    }

    for (const s of series) {
      ctx.strokeStyle = s.color;
      ctx.lineWidth = 1.8;
      ctx.beginPath();
      let started = false;
      for (let i = 0; i < points.length; i++) {
        const v = points[i][s.key];
        if (v === null || v === undefined || Number.isNaN(v)) {
          started = false;
          continue;
        }
        const x = pad.left + ((points[i].ts - tsStart) / span) * cw;
        const y = pad.top + (1 - Math.min(v, yMax) / yMax) * ch;
        if (!started) {
          ctx.moveTo(x, y);
          started = true;
        } else {
          ctx.lineTo(x, y);
        }
      }
      ctx.stroke();
    }

    if (hoverIdx >= 0 && hoverIdx < points.length) {
      const p = points[hoverIdx];
      const x = pad.left + ((p.ts - tsStart) / span) * cw;
      ctx.strokeStyle = 'rgba(255,255,255,0.45)';
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(x, pad.top);
      ctx.lineTo(x, pad.top + ch);
      ctx.stroke();
    }
  }

  function redrawCharts() {
    if (!lastOverview) return;
    drawTimelineChart(lastOverview);
    drawLineChart('latencyChart', lastOverview.chart_points, [
      { key: 'external_avg_ms', color: '#a855f7' },
      { key: 'gateway_avg_ms', color: '#38bdf8' },
    ], null);
    drawLineChart('lossChart', lastOverview.chart_points, [
      { key: 'external_loss_pct', color: '#ef4444' },
      { key: 'gateway_loss_pct', color: '#38bdf8' },
    ], 100);
  }

  function attachChartHover(canvasId) {
    const canvas = $(canvasId);
    if (!canvas) return;
    canvas.addEventListener('mousemove', (e) => {
      if (!lastOverview || !lastOverview.chart_points.length) return;
      const rect = canvas.getBoundingClientRect();
      const padLeft = 44;
      const padRight = 14;
      const relX = e.clientX - rect.left - padLeft;
      const cw = rect.width - padLeft - padRight;
      if (relX < 0 || relX > cw) {
        hoverIdx = -1;
        hideTooltip();
        redrawCharts();
        return;
      }
      const pts = lastOverview.chart_points;
      const idx = Math.max(0, Math.min(pts.length - 1, Math.round((relX / cw) * (pts.length - 1))));
      hoverIdx = idx;
      const p = pts[idx];
      showTooltip(
        e.clientX,
        e.clientY,
        `<div class="tt-time">${esc(fmtCzTime(p.ts_iso))}</div>
         <div class="tt-row"><span>Stav:</span><strong>${esc(STATUS_LABELS[p.status] || p.status)}</strong></div>
         <div class="tt-row"><span>Brána (router):</span><span>${fmtMs(p.gateway_avg_ms)} (${p.gateway_loss_pct}%)</span></div>
         <div class="tt-row"><span>Externí cíle:</span><span>${fmtMs(p.external_avg_ms)} (${p.external_loss_pct}%)</span></div>
         <div class="tt-row"><span>DNS:</span><span>${p.dns_ok ? 'OK' : 'FAIL'}</span></div>`
      );
      redrawCharts();
    });
    canvas.addEventListener('mouseleave', () => {
      hoverIdx = -1;
      hideTooltip();
      redrawCharts();
    });
  }

  function attachTimelineHover() {
    const canvas = $('timelineChart');
    if (!canvas) return;
    canvas.addEventListener('mousemove', (e) => {
      if (!lastOverview || !lastOverview.stats) return;
      const rect = canvas.getBoundingClientRect();
      const padLeft = 16;
      const padRight = 16;
      const cw = rect.width - padLeft - padRight;
      const x = e.clientX - rect.left;
      timelineHoverX = x;
      if (x < padLeft || x > padLeft + cw) {
        hideTooltip();
        drawTimelineChart(lastOverview);
        return;
      }
      const tsStart = lastOverview.stats.ts_start;
      const tsEnd = Math.max(tsStart + 60, lastOverview.stats.ts_end);
      const t = tsStart + ((x - padLeft) / cw) * (tsEnd - tsStart);
      const inc = (lastOverview.incidents || []).find((i) => t >= i.start_ts && t <= i.end_ts);
      const dtStr = new Date(t * 1000).toLocaleString('cs-CZ');
      const body = inc
        ? `<div class="tt-row"><span>Incident:</span><strong>${esc(inc.status_label)}</strong></div>
           <div class="tt-row"><span>Trvání:</span><span>${esc(inc.duration_human)}</span></div>
           <div class="tt-row"><span>Max ztráta:</span><span>${inc.max_loss_pct}%</span></div>`
        : `<div class="tt-row"><span>Stav:</span><span style="color:#86efac">V pořádku</span></div>`;
      showTooltip(e.clientX, e.clientY, `<div class="tt-time">${esc(dtStr)}</div>${body}`);
      drawTimelineChart(lastOverview);
    });
    canvas.addEventListener('mouseleave', () => {
      timelineHoverX = null;
      hideTooltip();
      if (lastOverview) drawTimelineChart(lastOverview);
    });
  }

  /* ==================== LOAD OVERVIEW ==================== */
  function setHopState(nodeId, msId, lossId, state, msText, lossText, badgeCls) {
    const node = $(nodeId);
    if (node) node.className = `hop-node ${state}`;
    if ($(msId)) $(msId).textContent = msText;
    if ($(lossId)) {
      $(lossId).textContent = lossText;
      $(lossId).className = `hop-loss badge ${badgeCls}`;
    }
  }

  async function loadOverview() {
    try {
      const data = await api(`/api/overview?period=${encodeURIComponent(currentPeriod)}`);
      lastOverview = data;
      const st = data.stats;
      const latest = data.latest;

      $('hdrGwIp').textContent = data.packet_path.gateway_ip;
      $('ip-router').textContent = data.packet_path.gateway_ip;
      $('hdrUpdated').textContent = `aktualizováno ${new Date().toLocaleTimeString('cs-CZ')}`;
      $('badgeEvents').textContent = st.isp_incidents_count + st.local_incidents_count;
      $('btnCsvQuick').href = `/api/report/csv?period=${encodeURIComponent(currentPeriod)}`;

      const banner = $('statusBanner');
      if (!latest) {
        banner.className = 'status-banner status-warn';
        $('statusTitle').textContent = 'Zatím žádná naměřená data';
        $('statusSub').textContent = 'Klikni na „Změřit teď“ nebo spusť netmon.py / demo.py.';
        $('ageBadge').textContent = 'Stáří: –';
      } else {
        $('liveTimestamp').textContent = `Poslední měření: ${fmtCzTime(latest.ts)}`;
        $('ageBadge').textContent = `Stáří: ${latest.age_s} s`;
        if (latest.status === 'ok') {
          banner.className = 'status-banner status-ok';
          $('statusTitle').textContent = '✅ Připojení je v pořádku';
        } else if (latest.status === 'degraded') {
          banner.className = 'status-banner status-warn';
          $('statusTitle').textContent = '⚠️ Degradované spojení / zvýšená ztrátovost paketů';
        } else {
          banner.className = 'status-banner status-err';
          $('statusTitle').textContent = `🚨 ${latest.status_label}`;
        }
        $('statusSub').textContent = latest.note || 'Monitoring běží.';

        // Packet path nodes
        const gwDown = latest.gateway_loss_pct >= 100;
        const gwWarn = latest.gateway_loss_pct > 0 && !gwDown;
        setHopState(
          'node-router', 'ms-router', 'loss-router',
          gwDown ? 'err' : (gwWarn ? 'warn' : 'ok'),
          fmtMs(latest.gateway_avg_ms),
          fmtLoss(latest.gateway_loss_pct),
          gwDown ? 'b-err' : (gwWarn ? 'b-warn' : 'b-ok')
        );

        const extDown = latest.external_loss_pct >= 100;
        const extWarn = latest.external_loss_pct > 0 && !extDown;
        setHopState(
          'node-wan', 'ms-wan', 'loss-wan',
          extDown ? 'err' : (extWarn ? 'warn' : 'ok'),
          fmtMs(latest.external_avg_ms),
          fmtLoss(latest.external_loss_pct),
          extDown ? 'b-err' : (extWarn ? 'b-warn' : 'b-ok')
        );

        setHopState(
          'node-dns', 'ms-dns', 'loss-dns',
          latest.dns_ok ? 'ok' : 'err',
          latest.dns_latency_ms !== null ? `${Number(latest.dns_latency_ms).toFixed(1)} ms` : (latest.dns_ok ? 'OK' : 'FAIL'),
          latest.dns_ok ? 'Překlad OK' : 'Chyba DNS',
          latest.dns_ok ? 'b-ok' : 'b-err'
        );
      }

      // KPI cards
      $('kpiDowntime').textContent = st.total_downtime_human;
      $('kpiAvailability').textContent = `Dostupnost: ${st.availability_pct.toFixed(2)} % (${st.ok_count}/${st.total_checks})`;
      $('kpiIspInc').textContent = `${st.isp_incidents_count}×`;
      $('kpiOutageDetail').textContent = `Úplné výpadky ISP: ${st.isp_outage_count}× · Traceroute: ${st.traceroutes_count}×`;
      $('kpiExtMs').textContent = st.ext_avg_ms !== null ? `${st.ext_avg_ms.toFixed(1)} ms` : 'n/a';
      $('kpiGwMs').textContent = st.gw_avg_ms !== null ? `Domácí brána: ${st.gw_avg_ms.toFixed(1)} ms` : 'Domácí brána: n/a';
      $('kpiIspShare').textContent = st.total_problems ? `${st.isp_share_pct.toFixed(0)} %` : '0 %';
      $('kpiLanDetail').textContent = `Domácí LAN incidenty: ${st.local_incidents_count}× (${st.local_downtime_human})`;

      // Verdict & fault split
      $('verdictText').textContent = st.verdict_title;
      $('splitIsp').style.width = `${st.isp_share_pct}%`;
      $('splitLan').style.width = `${st.local_share_pct}%`;
      $('splitIspLbl').textContent = `ISP / DNS / packet loss: ${st.isp_share_pct.toFixed(1)} %`;
      $('splitLanLbl').textContent = `Domácí LAN: ${st.local_share_pct.toFixed(1)} %`;

      const catRows = Object.entries(st.status_counts || {})
        .sort((a, b) => b[1] - a[1])
        .map(([k, v]) => `<tr><td>${statusBadge(k)}</td><td style="text-align:right" class="mono">${v}×</td></tr>`)
        .join('');
      $('catTableBody').innerHTML = catRows || '<tr><td colspan="2" class="muted">Bez dat</td></tr>';

      // Incident chips (max 8 newest)
      const chips = (data.incidents || []).slice(0, 8).map((inc) => {
        const cls = inc.status === 'local_network' ? 'inc-lan' : ((inc.status === 'isp_outage' || inc.status === 'dns_failure') ? 'inc-err' : '');
        return `<span class="inc-chip ${cls}"><strong>${esc(inc.start_str)}</strong> ${esc(inc.status_label)} · ${esc(inc.duration_human)}</span>`;
      }).join('');
      $('incidentChips').innerHTML = chips || '<span class="muted">Žádné zaznamenané incidenty v tomto období.</span>';

      // Hourly bars
      const maxH = Math.max(1, ...st.hourly_isp.map((v, idx) => v + st.hourly_local[idx]));
      $('hourBars').innerHTML = st.hourly_isp.map((v, hr) => {
        const total = v + st.hourly_local[hr];
        const pct = total ? Math.max(8, Math.round((total / maxH) * 100)) : 0;
        const hh = String(hr).padStart(2, '0');
        return `<div class="hbar-col" title="${hh}:00 – ${total} problémových měření">
          <div class="hbar ${total ? '' : 'zero'}" style="height:${total ? pct : 4}%"></div>
          <div class="hbar-lbl">${hr % 2 === 0 ? hh : ''}</div>
        </div>`;
      }).join('');

      $('longestOutageBox').textContent = st.longest_incident
        ? `Nejdelší incident: ${st.longest_incident.label} dne ${st.longest_incident.start} (${st.longest_incident.duration})`
        : 'Žádné výpadky ve sledovaném období.';

      $('chartPointsLabel').textContent = `${data.chart_points.length} vykreslených bodů (${st.total_checks} měření)`;
      redrawCharts();
    } catch (err) {
      toast(`Chyba načtení přehledu: ${err.message}`, 'err');
    }
  }

  /* ==================== EVENTS & TRACEROUTES ==================== */
  async function loadEvents() {
    try {
      const status = $('evStatus').value;
      const search = $('evSearch').value.trim();
      const q = new URLSearchParams({ period: currentPeriod, status, search });
      const data = await api(`/api/events?${q.toString()}`);

      $('evCountInfo').textContent = `Nalezeno ${data.total_incidents} incidentů (zobrazeno max 200).`;
      $('eventsTbody').innerHTML = data.incidents.length
        ? data.incidents.map((inc) => `
          <tr>
            <td class="mono">${esc(inc.start_str)}</td>
            <td class="mono">${esc(inc.end_str)}</td>
            <td class="mono">${esc(inc.duration_human)}</td>
            <td>${statusBadge(inc.status)}</td>
            <td class="mono">${inc.samples}×</td>
            <td class="mono">${inc.max_loss_pct}%</td>
            <td>${esc(inc.note)}</td>
          </tr>`).join('')
        : '<tr><td colspan="7" class="muted">Žádné incidenty neodpovídají filtru.</td></tr>';

      $('traceroutesBox').innerHTML = data.traceroutes.length
        ? data.traceroutes.map((t) => `
          <div>
            <strong>${esc(t.ts)}</strong> · cíl <span class="mono">${esc(t.target)}</span> · ${esc(t.trigger_label)}
            <pre class="trace-pre">${esc(t.output)}</pre>
          </div>`).join('')
        : '<div class="muted">Zatím žádné uložené traceroute výpisy pro toto období.</div>';
    } catch (err) {
      toast(`Chyba načtení událostí: ${err.message}`, 'err');
    }
  }

  /* ==================== REPORT ==================== */
  async function loadReportSummary() {
    const period = $('repPeriod').value;
    const customer = $('repCustomer').value.trim();
    const isp = $('repIsp').value.trim();
    const address = $('repAddress').value.trim();
    const q = new URLSearchParams({ period, customer, isp, address });

    $('btnDownPdf').href = `/api/report/pdf?${q.toString()}`;
    $('btnDownCsv').href = `/api/report/csv?period=${encodeURIComponent(period)}`;

    try {
      const data = await api(`/api/report/summary?${q.toString()}`);
      $('repSummaryStrip').innerHTML =
        `<strong>${esc(data.verdict_title)}</strong><br>${esc(data.verdict_text)}`;
      $('repFullText').value = data.full_text;
      $('repShortText').value = data.short_text;
      $('repShortLen').textContent = data.short_text.length;
    } catch (err) {
      toast(`Chyba reportu: ${err.message}`, 'err');
    }
  }

  /* ==================== EVENT BINDINGS ==================== */
  document.querySelectorAll('#periodPills .pill').forEach((btn) => {
    btn.addEventListener('click', () => {
      document.querySelectorAll('#periodPills .pill').forEach((b) => b.classList.remove('active'));
      btn.classList.add('active');
      currentPeriod = btn.dataset.period;
      loadOverview();
      if (currentTab === 'events') loadEvents();
    });
  });

  document.querySelectorAll('#mainTabs .tab').forEach((btn) => {
    btn.addEventListener('click', () => {
      document.querySelectorAll('#mainTabs .tab').forEach((b) => b.classList.remove('active'));
      document.querySelectorAll('.tab-pane').forEach((p) => p.classList.remove('active'));
      btn.classList.add('active');
      currentTab = btn.dataset.tab;
      $(`tab-${currentTab}`).classList.add('active');
      if (currentTab === 'overview') redrawCharts();
      if (currentTab === 'events') loadEvents();
      if (currentTab === 'report') loadReportSummary();
    });
  });

  $('btnRefresh').addEventListener('click', () => {
    loadOverview();
    if (currentTab === 'events') loadEvents();
  });

  $('btnProbeNow').addEventListener('click', async () => {
    const btn = $('btnProbeNow');
    btn.disabled = true;
    try {
      const res = await api('/api/probe/now', { method: 'POST' });
      toast(`Měření dokončeno: ${res.status_label}`, res.status === 'ok' ? 'ok' : 'warn');
      await loadOverview();
    } catch (err) {
      toast(`Chyba měření: ${err.message}`, 'err');
    } finally {
      btn.disabled = false;
    }
  });

  $('btnFilterEvents').addEventListener('click', loadEvents);
  $('btnRefreshEvents').addEventListener('click', loadEvents);
  $('btnGenReport').addEventListener('click', loadReportSummary);
  $('repPeriod').addEventListener('change', loadReportSummary);

  $('btnCopyFull').addEventListener('click', async () => {
    await navigator.clipboard.writeText($('repFullText').value);
    toast('Plný text reklamace zkopírován do schránky.', 'ok');
  });
  $('btnCopyShort').addEventListener('click', async () => {
    await navigator.clipboard.writeText($('repShortText').value);
    toast('Krátký text pro chat zkopírován do schránky.', 'ok');
  });

  // Network tests
  $('pingTargetPreset').addEventListener('change', () => {
    $('pingCustomWrap').style.display = $('pingTargetPreset').value === 'custom' ? 'flex' : 'none';
  });

  $('btnRunPing').addEventListener('click', async () => {
    const btn = $('btnRunPing');
    const preset = $('pingTargetPreset').value;
    const target = preset === 'custom' ? $('pingTargetCustom').value.trim() : preset;
    const count = parseInt($('pingCount').value, 10) || 10;
    btn.disabled = true;
    $('pingResultBox').textContent = 'Měřím ping…';
    try {
      const r = await api('/api/tests/ping', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ target, count }),
      });
      $('pingResultBox').innerHTML = r.reachable
        ? `<div class="advice-box">Cíl <strong class="mono">${esc(r.target)}</strong>: ${r.received}/${r.sent} paketů (ztráta <strong>${r.loss_pct}%</strong>) · min ${r.min_ms} ms / avg <strong>${r.avg_ms} ms</strong> / max ${r.max_ms} ms</div>`
        : `<div class="advice-box" style="border-color:var(--err)">Cíl <strong class="mono">${esc(r.target)}</strong> nedostupný (${r.loss_pct}% ztráta) · ${esc(r.error || '')}</div>`;
    } catch (err) {
      $('pingResultBox').textContent = `Chyba: ${err.message}`;
    } finally {
      btn.disabled = false;
    }
  });

  $('btnRunTrace').addEventListener('click', async () => {
    const btn = $('btnRunTrace');
    const target = $('traceTarget').value.trim();
    const max_hops = parseInt($('traceHops').value, 10) || 12;
    btn.disabled = true;
    $('traceResultBox').textContent = 'Spouštím traceroute (může trvat několik sekund)…';
    try {
      const r = await api('/api/tests/traceroute', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ target, max_hops }),
      });
      $('traceResultBox').innerHTML = `<pre class="trace-pre">${esc(r.output)}</pre>`;
    } catch (err) {
      $('traceResultBox').textContent = `Chyba: ${err.message}`;
    } finally {
      btn.disabled = false;
    }
  });

  $('btnRunDns').addEventListener('click', async () => {
    const btn = $('btnRunDns');
    btn.disabled = true;
    $('dnsResultBox').textContent = 'Testuji DNS servery…';
    try {
      const r = await api('/api/tests/dns', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ domain: 'seznam.cz' }),
      });
      $('dnsResultBox').innerHTML = `<table><thead><tr><th>Server</th><th>Stav</th><th>Odezva</th></tr></thead><tbody>` +
        r.results.map((x) => `<tr><td>${esc(x.name)}</td><td>${x.ok ? '<span class="badge b-ok">OK</span>' : '<span class="badge b-err">FAIL</span>'}</td><td class="mono">${x.latency_ms !== null ? `${x.latency_ms} ms` : '–'}</td></tr>`).join('') +
        `</tbody></table>`;
    } catch (err) {
      $('dnsResultBox').textContent = `Chyba: ${err.message}`;
    } finally {
      btn.disabled = false;
    }
  });

  $('btnRunSpeed').addEventListener('click', async () => {
    const btn = $('btnRunSpeed');
    btn.disabled = true;
    $('speedResultBox').textContent = 'Stahuji testovací soubor…';
    try {
      const r = await api('/api/tests/speed', { method: 'POST' });
      $('speedResultBox').innerHTML = `<div class="advice-box">Rychlost stahování: <strong>${r.download_mbps} Mbit/s</strong> (${r.duration_s} s)</div>`;
    } catch (err) {
      $('speedResultBox').textContent = `Chyba: ${err.message}`;
    } finally {
      btn.disabled = false;
    }
  });

  attachChartHover('latencyChart');
  attachChartHover('lossChart');
  attachTimelineHover();
  window.addEventListener('resize', redrawCharts);

  loadOverview();
  setInterval(() => {
    if (currentTab === 'overview') loadOverview();
  }, 15000);
})();
