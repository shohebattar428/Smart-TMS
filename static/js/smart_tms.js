document.addEventListener('DOMContentLoaded', () => {
  // Mobile sidebar toggle
  const sidebar = document.getElementById('tmsSidebar');
  const toggleBtn = document.getElementById('sidebarToggleBtn');
  if (sidebar && toggleBtn) {
    toggleBtn.addEventListener('click', () => sidebar.classList.toggle('show'));
    document.addEventListener('click', (e) => {
      if (window.innerWidth < 992 && sidebar.classList.contains('show')) {
        if (!sidebar.contains(e.target) && !toggleBtn.contains(e.target)) {
          sidebar.classList.remove('show');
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
    let hasStroke = false;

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
      hasStroke = true;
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
        hasStroke = false;
        if (hiddenInput) hiddenInput.value = '';
      });
    }
  });
});
