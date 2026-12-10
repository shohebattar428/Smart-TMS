/**
 * Smart-TMS Frontend Experience Engine
 * - Persistent Light/Dark Theme Switcher
 * - RBAC-safe Command Palette (Ctrl+K / Cmd+K)
 * - KPI Count-Up & Progress Bar Animations
 * - Chart.js Theme-Aware Rendering & Live Resync
 * - Mobile Sidebar Drawer, Loader, Modals, Notifications & Signature Pad
 */
(function (window, document) {
  'use strict';

  const THEME_KEY = 'smart_tms_theme';
  const prefersReducedMotion =
    window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const chartRegistry = [];

  function getTheme() {
    return document.documentElement.getAttribute('data-bs-theme') || 'dark';
  }

  function applyTheme(theme) {
    const next = theme === 'light' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-bs-theme', next);
    try {
      localStorage.setItem(THEME_KEY, next);
    } catch (_) {}

    document.querySelectorAll('.js-theme-toggle').forEach((btn) => {
      const icon = btn.querySelector('i');
      const label = btn.querySelector('.js-theme-label');
      if (icon) {
        icon.className = next === 'dark' ? 'bi bi-sun-fill' : 'bi bi-moon-stars-fill';
      }
      if (label) {
        label.textContent = next === 'dark' ? 'Light' : 'Dark';
      }
      btn.setAttribute('aria-label', next === 'dark' ? 'Switch to Light Mode' : 'Switch to Dark Mode');
      btn.setAttribute('title', next === 'dark' ? 'Switch to Light Mode' : 'Switch to Dark Mode');
    });

    updateRegisteredCharts();
    document.dispatchEvent(new CustomEvent('tms:theme-changed', { detail: { theme: next } }));
  }

  function toggleTheme() {
    applyTheme(getTheme() === 'dark' ? 'light' : 'dark');
  }

  function getChartThemeTokens() {
    const dark = getTheme() === 'dark';
    return {
      dark,
      text: dark ? '#cbd5e1' : '#334155',
      muted: dark ? '#94a3b8' : '#64748b',
      grid: dark ? 'rgba(148, 163, 184, 0.11)' : 'rgba(15, 23, 42, 0.07)',
      tooltipBg: dark ? 'rgba(15, 23, 42, 0.94)' : 'rgba(255, 255, 255, 0.96)',
      tooltipText: dark ? '#f8fafc' : '#0f172a',
      tooltipBorder: dark ? 'rgba(45, 212, 191, 0.35)' : 'rgba(15, 23, 42, 0.12)',
    };
  }

  function applyThemeToChartConfig(config) {
    const t = getChartThemeTokens();
    const opts = (config.options = config.options || {});
    opts.responsive = opts.responsive !== false;
    opts.animation = prefersReducedMotion ? false : opts.animation || { duration: 650, easing: 'easeOutQuart' };

    const plugins = (opts.plugins = opts.plugins || {});
    const legend = (plugins.legend = plugins.legend || {});
    legend.labels = Object.assign({}, legend.labels || {}, {
      color: t.text,
      usePointStyle: true,
      boxWidth: 8,
      font: { family: "'Plus Jakarta Sans', 'Inter', sans-serif", size: 11 },
    });

    plugins.tooltip = Object.assign(
      {
        backgroundColor: t.tooltipBg,
        titleColor: t.tooltipText,
        bodyColor: t.text,
        borderColor: t.tooltipBorder,
        borderWidth: 1,
        padding: 10,
        cornerRadius: 8,
      },
      plugins.tooltip || {}
    );

    const chartType = config.type || 'bar';
    if (chartType !== 'doughnut' && chartType !== 'pie') {
      const scales = (opts.scales = opts.scales || {});
      Object.keys(scales).forEach((axisKey) => {
        const axis = (scales[axisKey] = scales[axisKey] || {});
        axis.ticks = Object.assign({}, axis.ticks || {}, {
          color: t.muted,
          font: { size: 11 },
        });
        axis.grid = Object.assign({}, axis.grid || {}, {
          color: t.grid,
        });
      });
      if (!scales.x) {
        scales.x = { ticks: { color: t.muted, font: { size: 11 } }, grid: { color: t.grid } };
      }
      if (!scales.y) {
        scales.y = { beginAtZero: true, ticks: { color: t.muted, font: { size: 11 } }, grid: { color: t.grid } };
      }
    }
    return config;
  }

  function updateRegisteredCharts() {
    const t = getChartThemeTokens();
    chartRegistry.forEach((chart) => {
      if (!chart || !chart.options) return;
      if (chart.options.plugins?.legend?.labels) {
        chart.options.plugins.legend.labels.color = t.text;
      }
      if (chart.options.plugins?.tooltip) {
        chart.options.plugins.tooltip.backgroundColor = t.tooltipBg;
        chart.options.plugins.tooltip.titleColor = t.tooltipText;
        chart.options.plugins.tooltip.bodyColor = t.text;
        chart.options.plugins.tooltip.borderColor = t.tooltipBorder;
      }
      if (chart.options.scales) {
        Object.values(chart.options.scales).forEach((axis) => {
          if (axis.ticks) axis.ticks.color = t.muted;
          if (axis.grid) axis.grid.color = t.grid;
        });
      }
      chart.update('none');
    });
  }

  function createChart(canvasOrId, config) {
    if (typeof Chart === 'undefined') return null;
    const canvas = typeof canvasOrId === 'string' ? document.getElementById(canvasOrId) : canvasOrId;
    if (!canvas) return null;
    applyThemeToChartConfig(config);
    const chart = new Chart(canvas, config);
    chartRegistry.push(chart);
    return chart;
  }

  function createGradient(canvasOrId, topColor, bottomColor) {
    const canvas = typeof canvasOrId === 'string' ? document.getElementById(canvasOrId) : canvasOrId;
    if (!canvas) return topColor;
    const ctx = canvas.getContext('2d');
    const grad = ctx.createLinearGradient(0, 0, 0, canvas.height || 260);
    grad.addColorStop(0, topColor);
    grad.addColorStop(1, bottomColor);
    return grad;
  }

  function animateNumericValue(el) {
    if (prefersReducedMotion || el.dataset.counted === '1') return;
    el.dataset.counted = '1';

    const raw = el.textContent.trim();
    const match = raw.match(/^([^\d\-]*)(-?\d+(?:\.\d+)?)(.*)$/);
    if (!match) return;

    const prefix = match[1] || '';
    const target = parseFloat(match[2]);
    const suffix = match[3] || '';
    if (!Number.isFinite(target) || (suffix && suffix.includes('/'))) return;

    const decimals = match[2].includes('.') ? match[2].split('.')[1].length : 0;
    const duration = 560;
    const startTime = performance.now();

    const step = (now) => {
      const progress = Math.min((now - startTime) / duration, 1);
      const eased = 1 - Math.pow(1 - progress, 3);
      const current = target * eased;
      el.textContent = prefix + current.toFixed(decimals) + suffix;
      if (progress < 1) {
        requestAnimationFrame(step);
      } else {
        el.textContent = raw;
      }
    };
    requestAnimationFrame(step);
  }

  function initCountUps() {
    const nodes = document.querySelectorAll('.kpi-value[data-countup="true"]');
    if (!nodes.length) return;
    if (prefersReducedMotion || typeof IntersectionObserver === 'undefined') {
      return;
    }
    const obs = new IntersectionObserver(
      (entries) => {
        entries.forEach((entry) => {
          if (entry.isIntersecting) {
            animateNumericValue(entry.target);
            obs.unobserve(entry.target);
          }
        });
      },
      { threshold: 0.2 }
    );
    nodes.forEach((n) => obs.observe(n));
  }

  function initProgressBars() {
    document.querySelectorAll('.tms-progress-bar[data-progress]').forEach((bar) => {
      const pct = Math.max(0, Math.min(100, parseFloat(bar.dataset.progress) || 0));
      requestAnimationFrame(() => {
        bar.style.width = pct + '%';
      });
    });
  }

  function initCommandPalette() {
    const modalEl = document.getElementById('tmsCommandModal');
    const triggerBtn = document.getElementById('tmsCmdTrigger');
    const inputEl = document.getElementById('tmsCommandInput');
    const listEl = document.getElementById('tmsCommandResults');
    if (!modalEl || !inputEl || !listEl || typeof bootstrap === 'undefined') return;

    const cmdModal = new bootstrap.Modal(modalEl);
    let selectedIndex = 0;

    function buildItems() {
      const items = [];
      document.querySelectorAll('#tmsSidebar a.nav-link').forEach((link) => {
        const clone = link.cloneNode(true);
        clone.querySelectorAll('.badge').forEach((b) => b.remove());
        const title = clone.textContent.trim().replace(/\s+/g, ' ');
        const iconClass = link.querySelector('i')?.className || 'bi bi-arrow-right-short';
        items.push({ title, href: link.getAttribute('href'), iconClass, type: 'Navigate' });
      });
      items.push({
        title: getTheme() === 'dark' ? 'Switch to Light Mode' : 'Switch to Dark Mode',
        action: 'toggle-theme',
        iconClass: getTheme() === 'dark' ? 'bi bi-sun-fill' : 'bi bi-moon-stars-fill',
        type: 'Preference',
      });
      return items;
    }

    function renderResults(query) {
      const q = (query || '').trim().toLowerCase();
      const all = buildItems();
      const filtered = q ? all.filter((i) => i.title.toLowerCase().includes(q)) : all.slice(0, 10);
      selectedIndex = 0;
      listEl.innerHTML = '';

      if (!filtered.length) {
        listEl.innerHTML = '<div class="text-center text-muted py-4 small">No matching destination found.</div>';
        return;
      }

      filtered.forEach((item, idx) => {
        const el = document.createElement('button');
        el.type = 'button';
        el.className = 'list-group-item list-group-item-action d-flex justify-content-between align-items-center py-2 px-3 rounded-2 border-0 mb-1' + (idx === 0 ? ' active' : '');
        el.innerHTML = `<span class="d-flex align-items-center gap-2"><i class="${item.iconClass}"></i><span>${item.title}</span></span><span class="badge bg-secondary-subtle text-secondary">${item.type}</span>`;
        el.addEventListener('click', () => {
          cmdModal.hide();
          if (item.action === 'toggle-theme') {
            toggleTheme();
          } else if (item.href) {
            window.location.href = item.href;
          }
        });
        listEl.appendChild(el);
      });
    }

    function openPalette() {
      inputEl.value = '';
      renderResults('');
      cmdModal.show();
    }

    if (triggerBtn) triggerBtn.addEventListener('click', openPalette);
    modalEl.addEventListener('shown.bs.modal', () => inputEl.focus());
    inputEl.addEventListener('input', () => renderResults(inputEl.value));
    inputEl.addEventListener('keydown', (e) => {
      const rows = Array.from(listEl.querySelectorAll('button.list-group-item'));
      if (!rows.length) return;
      if (e.key === 'ArrowDown') {
        e.preventDefault();
        rows[selectedIndex]?.classList.remove('active');
        selectedIndex = (selectedIndex + 1) % rows.length;
        rows[selectedIndex]?.classList.add('active');
        rows[selectedIndex]?.scrollIntoView({ block: 'nearest' });
      } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        rows[selectedIndex]?.classList.remove('active');
        selectedIndex = (selectedIndex - 1 + rows.length) % rows.length;
        rows[selectedIndex]?.classList.add('active');
        rows[selectedIndex]?.scrollIntoView({ block: 'nearest' });
      } else if (e.key === 'Enter') {
        e.preventDefault();
        rows[selectedIndex]?.click();
      }
    });

    document.addEventListener('keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        openPalette();
      }
    });
  }

  document.addEventListener('DOMContentLoaded', () => {
    applyTheme(getTheme());

    document.querySelectorAll('.js-theme-toggle').forEach((btn) => {
      btn.addEventListener('click', toggleTheme);
    });

    // Mobile sidebar toggle + backdrop
    const sidebar = document.getElementById('tmsSidebar');
    const toggleBtn = document.getElementById('sidebarToggleBtn');
    const backdrop = document.getElementById('tmsSidebarBackdrop');
    const closeMobileSidebar = () => {
      sidebar?.classList.remove('show');
      backdrop?.classList.remove('show');
    };
    if (sidebar && toggleBtn) {
      toggleBtn.addEventListener('click', () => {
        const opening = !sidebar.classList.contains('show');
        sidebar.classList.toggle('show', opening);
        backdrop?.classList.toggle('show', opening);
      });
      backdrop?.addEventListener('click', closeMobileSidebar);
      document.addEventListener('click', (e) => {
        if (window.innerWidth < 992 && sidebar.classList.contains('show')) {
          if (!sidebar.contains(e.target) && !toggleBtn.contains(e.target)) {
            closeMobileSidebar();
          }
        }
      });
    }

    // Loading indicator on non-AJAX form submit
    const loader = document.getElementById('tmsLoader');
    window.addEventListener('pageshow', () => {
      if (loader) loader.style.display = 'none';
    });
    document.querySelectorAll('form[data-loading="true"]').forEach((form) => {
      form.addEventListener('submit', () => {
        if (loader) loader.style.display = 'flex';
      });
    });

    // Reusable confirm modal for destructive actions
    const confirmModalEl = document.getElementById('confirmActionModal');
    if (confirmModalEl && typeof bootstrap !== 'undefined') {
      const modal = new bootstrap.Modal(confirmModalEl);
      const msgEl = document.getElementById('confirmActionMessage');
      const confirmForm = document.getElementById('confirmActionForm');
      document.querySelectorAll('[data-confirm-url]').forEach((btn) => {
        btn.addEventListener('click', (e) => {
          e.preventDefault();
          confirmForm.setAttribute('action', btn.dataset.confirmUrl);
          msgEl.textContent = btn.dataset.confirmMessage || 'Are you sure you want to proceed?';
          modal.show();
        });
      });
    }

    // Password reveal buttons
    document.querySelectorAll('.js-toggle-password').forEach((btn) => {
      btn.addEventListener('click', () => {
        const target = document.getElementById(btn.dataset.target);
        if (!target) return;
        const hidden = target.type === 'password';
        target.type = hidden ? 'text' : 'password';
        const ic = btn.querySelector('i');
        if (ic) ic.className = hidden ? 'bi bi-eye-slash' : 'bi bi-eye';
      });
    });

    // AJAX notification mark-read
    document.querySelectorAll('.js-mark-notif-read').forEach((btn) => {
      btn.addEventListener('click', async (e) => {
        e.preventDefault();
        const url = btn.dataset.url;
        const csrf = document.querySelector('[name=csrfmiddlewaretoken]')?.value;
        try {
          const res = await fetch(url, {
            method: 'POST',
            headers: {
              'X-Requested-With': 'XMLHttpRequest',
              ...(csrf ? { 'X-CSRFToken': csrf } : {}),
            },
          });
          if (res.ok) {
            btn.closest('.notif-row')?.classList.remove('bg-light', 'fw-semibold');
            btn.remove();
          }
        } catch (_) {}
      });
    });

    // HTML5 Canvas Digital Signature Pad
    document.querySelectorAll('.js-signature-pad').forEach((canvas) => {
      const ctx = canvas.getContext('2d');
      const hiddenInput = document.getElementById(canvas.dataset.targetInput);
      const clearBtn = document.getElementById(canvas.dataset.clearBtn);
      let drawing = false;

      const resizeCanvas = () => {
        const rect = canvas.getBoundingClientRect();
        if (rect.width > 0) {
          canvas.width = rect.width;
          canvas.height = 160;
          ctx.strokeStyle = '#0f172a';
          ctx.lineWidth = 2;
          ctx.lineCap = 'round';
        }
      };
      resizeCanvas();

      const getPos = (evt) => {
        const rect = canvas.getBoundingClientRect();
        const point = evt.touches ? evt.touches[0] : evt;
        return { x: point.clientX - rect.left, y: point.clientY - rect.top };
      };

      const start = (evt) => {
        drawing = true;
        const pos = getPos(evt);
        ctx.beginPath();
        ctx.moveTo(pos.x, pos.y);
        evt.preventDefault();
      };
      const move = (evt) => {
        if (!drawing) return;
        const pos = getPos(evt);
        ctx.lineTo(pos.x, pos.y);
        ctx.stroke();
        if (hiddenInput) hiddenInput.value = canvas.toDataURL('image/png');
        evt.preventDefault();
      };
      const end = () => { drawing = false; };

      canvas.addEventListener('mousedown', start);
      canvas.addEventListener('mousemove', move);
      window.addEventListener('mouseup', end);
      canvas.addEventListener('touchstart', start, { passive: false });
      canvas.addEventListener('touchmove', move, { passive: false });
      window.addEventListener('touchend', end);

      if (clearBtn) {
        clearBtn.addEventListener('click', () => {
          ctx.clearRect(0, 0, canvas.width, canvas.height);
          if (hiddenInput) hiddenInput.value = '';
        });
      }
    });

    initCountUps();
    initProgressBars();
    initCommandPalette();
  });

  window.SmartTMSTheme = { getTheme, applyTheme, toggleTheme };
  window.SmartTMSCharts = { createChart, createGradient, getChartThemeTokens };
})(window, document);
