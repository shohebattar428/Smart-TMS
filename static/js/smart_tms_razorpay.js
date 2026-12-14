/**
 * Smart-TMS Razorpay Checkout Integration
 * Creates orders strictly via Django backend, opens Razorpay Standard Checkout using
 * only public key_id + order_id, verifies signature server-side, and shows receipt feedback.
 */
(function (window, document) {
  'use strict';

  function getCsrfToken(root) {
    const inp = (root && root.querySelector('[name=csrfmiddlewaretoken]')) ||
      document.querySelector('[name=csrfmiddlewaretoken]');
    return inp ? inp.value : '';
  }

  function showFeedbackModal(type, title, bodyHtml, reloadAfterClose) {
    const modalEl = document.getElementById('razorpayStatusModal');
    if (!modalEl || typeof bootstrap === 'undefined') {
      if (reloadAfterClose) window.location.reload();
      return;
    }
    const headerIcon = document.getElementById('rzpStatusIcon');
    const titleEl = document.getElementById('rzpStatusTitle');
    const bodyEl = document.getElementById('rzpStatusBody');

    if (headerIcon) {
      headerIcon.className = type === 'success'
        ? 'bi bi-check-circle-fill text-success fs-4 me-2'
        : 'bi bi-exclamation-octagon-fill text-danger fs-4 me-2';
    }
    if (titleEl) titleEl.textContent = title;
    if (bodyEl) bodyEl.innerHTML = bodyHtml;

    const modal = bootstrap.Modal.getOrCreateInstance(modalEl);
    if (reloadAfterClose) {
      modalEl.addEventListener('hidden.bs.modal', () => window.location.reload(), { once: true });
    }
    modal.show();
  }

  async function postJson(url, payload, csrf) {
    const res = await fetch(url, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Requested-With': 'XMLHttpRequest',
        ...(csrf ? { 'X-CSRFToken': csrf } : {}),
      },
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({}));
    return { ok: res.ok, status: res.status, data };
  }

  function setButtonLoading(btn, isLoading, loadingText) {
    if (!btn) return;
    if (isLoading) {
      btn.dataset.origHtml = btn.innerHTML;
      btn.disabled = true;
      btn.innerHTML = `<span class="spinner-border spinner-border-sm me-1" role="status"></span>${loadingText || 'Processing...'}`;
    } else {
      btn.disabled = false;
      if (btn.dataset.origHtml) {
        btn.innerHTML = btn.dataset.origHtml;
      }
    }
  }

  async function launchCheckout(opts) {
    const btn = opts.triggerBtn || null;
    const csrf = opts.csrfToken || getCsrfToken(opts.formEl);
    const endpoints = window.SMART_TMS_RAZORPAY_URLS || {};
    const createUrl = endpoints.createOrder || '/finance/razorpay/create-order/';
    const verifyUrl = endpoints.verify || '/finance/razorpay/verify/';
    const failUrl = endpoints.fail || '/finance/razorpay/fail/';

    setButtonLoading(btn, true, 'Creating Order...');

    let orderRes;
    try {
      orderRes = await postJson(createUrl, {
        target_type: opts.targetType,
        target_id: opts.targetId,
        amount: opts.amount || '',
        notes: opts.notes || '',
      }, csrf);
    } catch (err) {
      setButtonLoading(btn, false);
      showFeedbackModal('error', 'Connection Error', '<p class="small mb-0">Unable to reach the payment server. Please check your connection and try again.</p>', false);
      return;
    }

    if (!orderRes.ok || !orderRes.data.order_id) {
      setButtonLoading(btn, false);
      const errMsg = orderRes.data.error || 'Could not initiate online payment order.';
      showFeedbackModal('error', 'Payment Initialization Failed', `<p class="small mb-0">${errMsg}</p>`, false);
      return;
    }

    const order = orderRes.data;
    if (typeof window.Razorpay === 'undefined') {
      setButtonLoading(btn, false);
      showFeedbackModal(
        'error',
        'Razorpay Checkout Unavailable',
        '<p class="small mb-0">Could not load Razorpay Checkout script (<code>checkout.razorpay.com</code>). Please verify internet access or submit a manual UTR / NEFT payment reference below.</p>',
        false
      );
      return;
    }

    const rzpOptions = {
      key: order.key_id,
      amount: order.amount,
      currency: order.currency,
      name: order.name,
      description: order.description,
      order_id: order.order_id,
      prefill: order.prefill || {},
      theme: { color: '#14b8a6' },
      handler: async function (response) {
        setButtonLoading(btn, true, 'Verifying Signature...');
        try {
          const verifyRes = await postJson(verifyUrl, {
            razorpay_order_id: response.razorpay_order_id,
            razorpay_payment_id: response.razorpay_payment_id,
            razorpay_signature: response.razorpay_signature,
          }, csrf);
          setButtonLoading(btn, false);

          if (verifyRes.ok && verifyRes.data.status === 'captured') {
            const d = verifyRes.data;
            const html = `
              <div class="p-3 rounded-3 border mb-3" style="background: var(--tms-surface-subtle);">
                <div class="d-flex justify-content-between small mb-1"><span class="text-muted">Receipt No:</span><strong class="font-mono">${d.receipt_number}</strong></div>
                <div class="d-flex justify-content-between small mb-1"><span class="text-muted">Payment ID:</span><code class="font-mono">${d.payment_id}</code></div>
                <div class="d-flex justify-content-between small"><span class="text-muted">Amount Paid:</span><strong class="text-success font-mono">Rs.${d.amount}</strong></div>
              </div>
              <div class="d-flex flex-wrap gap-2">
                <a href="${d.receipt_url}" target="_blank" class="btn btn-outline-primary btn-sm"><i class="bi bi-receipt me-1"></i>View Receipt</a>
                <a href="${d.receipt_pdf_url}" class="btn btn-outline-danger btn-sm"><i class="bi bi-file-pdf me-1"></i>Download PDF</a>
              </div>
            `;
            showFeedbackModal('success', 'Payment Verified & Confirmed', html, true);
          } else {
            const errMsg = verifyRes.data.error || 'Server-side signature verification failed.';
            showFeedbackModal('error', 'Verification Failed', `<p class="small mb-0">${errMsg}</p>`, false);
          }
        } catch (err) {
          setButtonLoading(btn, false);
          showFeedbackModal('error', 'Verification Error', '<p class="small mb-0">Payment captured by gateway, but confirmation callback failed. Please refresh or contact Accounts for reconciliation.</p>', false);
        }
      },
      modal: {
        ondismiss: function () {
          setButtonLoading(btn, false);
        },
      },
    };

    const rzp = new window.Razorpay(rzpOptions);
    rzp.on('payment.failed', async function (failResp) {
      setButtonLoading(btn, false);
      const errObj = (failResp && failResp.error) || {};
      const reason = errObj.description || 'Payment failed or was cancelled.';
      try {
        await postJson(failUrl, {
          razorpay_order_id: (errObj.metadata && errObj.metadata.order_id) || order.order_id,
          razorpay_payment_id: (errObj.metadata && errObj.metadata.payment_id) || '',
          error_code: errObj.code || 'PAYMENT_FAILED',
          error_description: reason,
        }, csrf);
      } catch (_) {}
      showFeedbackModal(
        'error',
        'Payment Failed',
        `<p class="small mb-2">${reason}</p><div class="small text-muted font-mono">Order: ${order.order_id}</div>`,
        true
      );
    });

    setButtonLoading(btn, false);
    rzp.open();
  }

  document.addEventListener('DOMContentLoaded', () => {
    document.querySelectorAll('.js-razorpay-pay-form').forEach((form) => {
      form.addEventListener('submit', (e) => {
        e.preventDefault();
        const amtInput = form.querySelector('[name="amount"]');
        const amtVal = amtInput ? amtInput.value.trim() : form.dataset.defaultAmount;
        const submitBtn = form.querySelector('[type="submit"]');
        launchCheckout({
          targetType: form.dataset.targetType,
          targetId: form.dataset.targetId,
          amount: amtVal,
          formEl: form,
          triggerBtn: submitBtn,
        });
      });
    });

    document.querySelectorAll('.js-razorpay-quick-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        launchCheckout({
          targetType: btn.dataset.targetType,
          targetId: btn.dataset.targetId,
          amount: btn.dataset.amount || '',
          triggerBtn: btn,
        });
      });
    });
  });

  window.SmartTMSRazorpay = { launchCheckout };
})(window, document);
