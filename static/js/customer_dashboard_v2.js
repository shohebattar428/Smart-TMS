/**
 * Smart-TMS Customer Dashboard 2.0 Frontend Controller
 * - Theme-aware Chart.js visualizations (Monthly Activity, Spending Trend, Status Distribution)
 * - Calendar / Schedule List view switcher
 * - Inline AJAX Notification mark-read / mark-all-read synchronization
 */
(function (window, document) {
  'use strict';

  document.addEventListener('DOMContentLoaded', function () {
    // 1. Analytics Charts
    const dataEl = document.getElementById('customerAnalyticsJson');
    if (dataEl && window.SmartTMS) {
      let analytics = null;
      try {
        analytics = JSON.parse(dataEl.textContent || '{}');
      } catch (_) {
        analytics = null;
      }

      if (analytics && analytics.labels) {
        window.SmartTMS.createChart('custActivityChart', {
          type: 'bar',
          data: {
            labels: analytics.labels,
            datasets: [
              {
                label: 'Total',
                data: analytics.monthly_total || [],
                backgroundColor: 'rgba(56, 189, 248, 0.72)',
                borderRadius: 5,
              },
              {
                label: 'Delivered',
                data: analytics.monthly_completed || [],
                backgroundColor: 'rgba(16, 185, 129, 0.78)',
                borderRadius: 5,
              },
              {
                label: 'Pending',
                data: analytics.monthly_pending || [],
                backgroundColor: 'rgba(245, 158, 11, 0.75)',
                borderRadius: 5,
              },
              {
                label: 'Cancelled',
                data: analytics.monthly_cancelled || [],
                backgroundColor: 'rgba(244, 63, 94, 0.70)',
                borderRadius: 5,
              },
            ],
          },
          options: {
            maintainAspectRatio: false,
            plugins: { legend: { position: 'bottom' } },
            scales: {
              y: { beginAtZero: true, ticks: { precision: 0 } },
            },
          },
        });

        window.SmartTMS.createChart('custSpendingChart', {
          type: 'line',
          data: {
            labels: analytics.labels,
            datasets: [
              {
                label: 'Invoiced (Rs.)',
                data: analytics.monthly_invoiced || [],
                borderColor: '#38bdf8',
                backgroundColor: window.SmartTMS.createGradient('custSpendingChart', 'rgba(56,189,248,0.28)', 'rgba(56,189,248,0.02)'),
                fill: true,
                tension: 0.32,
              },
              {
                label: 'Paid (Rs.)',
                data: analytics.monthly_paid || [],
                borderColor: '#10b981',
                backgroundColor: 'transparent',
                tension: 0.32,
              },
              {
                label: 'Outstanding (Rs.)',
                data: analytics.monthly_outstanding || [],
                borderColor: '#f59e0b',
                borderDash: [4, 4],
                backgroundColor: 'transparent',
                tension: 0.32,
              },
            ],
          },
          options: {
            maintainAspectRatio: false,
            plugins: { legend: { position: 'bottom' } },
          },
        });

        const statusVals = analytics.status_values || [];
        const hasStatusData = statusVals.some((v) => v > 0);
        window.SmartTMS.createChart('custStatusChart', {
          type: 'doughnut',
          data: {
            labels: hasStatusData ? analytics.status_labels : ['No Bookings'],
            datasets: [
              {
                data: hasStatusData ? statusVals : [1],
                backgroundColor: hasStatusData
                  ? ['#f59e0b', '#38bdf8', '#818cf8', '#14b8a6', '#10b981', '#f43f5e']
                  : ['rgba(148,163,184,0.25)'],
                borderWidth: 0,
              },
            ],
          },
          options: {
            maintainAspectRatio: false,
            cutout: '64%',
            plugins: { legend: { position: 'bottom' } },
          },
        });
      }
    }

    // 2. Schedule List vs Calendar Grid Toggle
    const btnList = document.getElementById('btnScheduleListView');
    const btnCal = document.getElementById('btnScheduleCalView');
    const paneList = document.getElementById('scheduleListPane');
    const paneCal = document.getElementById('scheduleCalPane');
    if (btnList && btnCal && paneList && paneCal) {
      btnList.addEventListener('click', function () {
        paneList.classList.remove('d-none');
        paneCal.classList.add('d-none');
        btnList.classList.add('active');
        btnCal.classList.remove('active');
      });
      btnCal.addEventListener('click', function () {
        paneCal.classList.remove('d-none');
        paneList.classList.add('d-none');
        btnCal.classList.add('active');
        btnList.classList.remove('active');
      });
    }

    // 3. AJAX Notification Mark Read & Mark All Read
    const csrfInput = document.querySelector('input[name="csrfmiddlewaretoken"]');
    const csrfToken = csrfInput ? csrfInput.value : '';
    const unreadBadge = document.getElementById('custNotifUnreadBadge');

    function updateUnreadBadge(count) {
      if (!unreadBadge) return;
      unreadBadge.textContent = String(count);
      unreadBadge.classList.toggle('bg-danger', count > 0);
      unreadBadge.classList.toggle('bg-secondary', count <= 0);
    }

    document.querySelectorAll('.js-cust-mark-read-form').forEach((form) => {
      form.addEventListener('submit', function (e) {
        if (!window.fetch || !csrfToken) return;
        e.preventDefault();
        fetch(form.action, {
          method: 'POST',
          headers: {
            'X-Requested-With': 'XMLHttpRequest',
            'X-CSRFToken': csrfToken,
          },
          credentials: 'same-origin',
        })
          .then((r) => (r.ok ? r.json() : null))
          .then((res) => {
            if (!res || !res.ok) {
              form.submit();
              return;
            }
            const item = form.closest('.js-cust-notif-item');
            if (item) {
              item.classList.remove('border-info-subtle');
              const dot = item.querySelector('.js-unread-dot');
              if (dot) dot.remove();
            }
            form.remove();
            updateUnreadBadge(res.unread_count || 0);
          })
          .catch(() => form.submit());
      });
    });

    const markAllForm = document.getElementById('custMarkAllReadForm');
    if (markAllForm) {
      markAllForm.addEventListener('submit', function (e) {
        if (!window.fetch || !csrfToken) return;
        e.preventDefault();
        fetch(markAllForm.action, {
          method: 'POST',
          headers: {
            'X-Requested-With': 'XMLHttpRequest',
            'X-CSRFToken': csrfToken,
          },
          credentials: 'same-origin',
        })
          .then((r) => (r.ok ? r.json() : null))
          .then((res) => {
            if (!res || !res.ok) {
              markAllForm.submit();
              return;
            }
            document.querySelectorAll('.js-cust-mark-read-form, .js-unread-dot').forEach((el) => el.remove());
            updateUnreadBadge(0);
          })
          .catch(() => markAllForm.submit());
      });
    }
  });
})(window, document);
