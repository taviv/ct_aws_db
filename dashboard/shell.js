/* ==========================================================================
   Shared shell, Chart.js editorial theme, and export utilities
   ========================================================================== */
(function (global) {
  const NAV_ITEMS = [
    { id: 'overview',    href: 'dashboard.html',            label: 'Overview' },
    { id: 'regulatory',  href: 'dashboard_regulatory.html', label: 'Regulatory Approvals' },
    { id: 'benchmarks',  href: 'dashboard_benchmarks.html', label: 'Benchmarks' },
    { id: 'duration',    href: 'dashboard_duration.html',   label: 'Trial Duration' },
    { id: 'explorer',    href: 'dashboard_trials.html',     label: 'Trial Explorer' },
    { id: 'methods',     href: 'dashboard_methods.html',    label: 'Data & Methods' },
  ];

  const PALETTE = {
    teal:       '#0f766e',
    tealLight:  '#14b8a6',
    tealSoft:   'rgba(15, 118, 110, 0.16)',
    amber:      '#d97706',
    amberSoft:  'rgba(217, 119, 6, 0.18)',
    slate:      '#64748b',
    slateSoft:  'rgba(100, 116, 139, 0.18)',
    crimson:    '#b91c1c',
    crimsonSoft:'rgba(185, 28, 28, 0.16)',
    navy:       '#1e3a8a',
    cerulean:   '#0284c7',
    purple:     '#6d28d9',
    ink:        '#14181f',
    grid:       '#ece8e1',
    tick:       '#525b68',
  };

  function esc(v) {
    return String(v == null ? '' : v)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function fmtNum(n) {
    if (n == null || Number.isNaN(Number(n))) return '—';
    return Number(n).toLocaleString('en-US');
  }

  function fmtPct(num, den, digits = 1) {
    if (!den) return '0.0%';
    return ((Number(num || 0) / Number(den)) * 100).toFixed(digits) + '%';
  }

  function renderShell({ activeTab, title, subtitle, eyebrow = 'Dagan Tech · Clinical Trials Database', rightHtml = '' }) {
    const navLinks = NAV_ITEMS.map((item) => {
      const cls = item.id === activeTab ? ' class="active"' : '';
      return `<a href="${item.href}"${cls}>${esc(item.label)}</a>`;
    }).join('');

    const researchActive = activeTab === 'research' ? ' active' : '';
    const headerHtml = `
      <header class="ct-masthead">
        <div class="ct-masthead-inner">
          <div>
            <div class="ct-brand-eyebrow"><span class="dot"></span>${esc(eyebrow)}</div>
            <h1>${esc(title)}</h1>
            ${subtitle ? `<p class="ct-masthead-sub">${esc(subtitle)}</p>` : ''}
          </div>
          <div class="ct-masthead-meta">
            <span class="ct-snapshot-pill" id="ct-snapshot-pill">Snapshot: loading…</span>
            ${rightHtml}
          </div>
        </div>
      </header>
      <div class="ct-nav-wrap">
        <nav class="ct-nav" aria-label="Primary">
          ${navLinks}
          <span class="nav-spacer"></span>
          <a href="dashboard_research.html" class="nav-research${researchActive}">
            Research Notes <span class="nav-badge">Blog</span>
          </a>
        </nav>
      </div>
    `;

    const footerHtml = `
      <footer class="ct-footer">
        <div class="ct-footer-inner">
          <span><strong>Clinical Trials Analytics</strong> · Open database built from ClinicalTrials.gov v2, FDA Drugs@FDA, EMA, Health Canada, PubMed &amp; CDC WONDER.</span>
          <span><a href="dashboard_methods.html#cite">Cite &amp; API Access</a> · <a href="dashboard_research.html">Research Notes</a></span>
        </div>
      </footer>
    `;

    const mount = document.getElementById('ct-shell-top');
    if (mount) mount.innerHTML = headerHtml;
    const fmount = document.getElementById('ct-shell-footer');
    if (fmount) fmount.innerHTML = footerHtml;

    // Fetch snapshot metadata lazily if not already populated by page
    fetch('data/overview.json', { cache: 'default' })
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => {
        if (!d) return;
        const pill = document.getElementById('ct-snapshot-pill');
        if (!pill) return;
        const dt = d.generated_at ? new Date(d.generated_at).toISOString().slice(0, 10) : '';
        pill.textContent = dt ? `Snapshot ${dt}` : `Run ${d.run_id || ''}`;
        pill.title = `Run ID: ${d.run_id || 'unknown'}`;
      })
      .catch(() => {});
  }

  function applyChartDefaults() {
    if (!global.Chart) return;
    const d = global.Chart.defaults;
    d.font.family = "'IBM Plex Sans', -apple-system, BlinkMacSystemFont, sans-serif";
    d.font.size = 12;
    d.color = PALETTE.tick;
    d.borderColor = PALETTE.grid;
    if (d.plugins && d.plugins.tooltip) {
      d.plugins.tooltip.backgroundColor = '#111827';
      d.plugins.tooltip.titleColor = '#ffffff';
      d.plugins.tooltip.bodyColor = '#e5e7eb';
      d.plugins.tooltip.padding = 10;
      d.plugins.tooltip.cornerRadius = 6;
    }
    if (d.plugins && d.plugins.legend && d.plugins.legend.labels) {
      d.plugins.legend.labels.usePointStyle = true;
      d.plugins.legend.labels.boxWidth = 8;
      d.plugins.legend.labels.padding = 14;
    }
  }

  function exportChartPng(canvasId, filename) {
    const canvas = document.getElementById(canvasId);
    if (!canvas) return;
    const out = document.createElement('canvas');
    out.width = canvas.width;
    out.height = canvas.height;
    const ctx = out.getContext('2d');
    ctx.fillStyle = '#ffffff';
    ctx.fillRect(0, 0, out.width, out.height);
    ctx.drawImage(canvas, 0, 0);
    const link = document.createElement('a');
    link.download = (filename || canvasId) + '.png';
    link.href = out.toDataURL('image/png', 1.0);
    link.click();
  }

  function exportCsv(filename, columns, rows) {
    const escapeCell = (v) => {
      const s = String(v == null ? '' : v);
      return /[",\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
    };
    const lines = [columns.map(escapeCell).join(',')];
    for (const r of rows) {
      lines.push(r.map(escapeCell).join(','));
    }
    const blob = new Blob([lines.join('\n')], { type: 'text/csv;charset=utf-8;' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename.endsWith('.csv') ? filename : filename + '.csv';
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  global.CTShell = {
    PALETTE,
    esc,
    fmtNum,
    fmtPct,
    renderShell,
    applyChartDefaults,
    exportChartPng,
    exportCsv,
  };
})(window);
