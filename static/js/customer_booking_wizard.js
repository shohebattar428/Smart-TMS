/**
 * Smart-TMS Customer Booking Configuration Wizard & Live Authoritative Pricing Client
 * - Drives the 4-step booking experience with inline validation
 * - Fetches authoritative server Decimal quotes, eligible vehicles & priority feasibility
 * - Provides vehicle side-by-side comparison and Leaflet pickup/delivery pin helper
 */
(function (window, document) {
  'use strict';

  function esc(val) {
    const d = document.createElement('div');
    d.textContent = val == null ? '' : String(val);
    return d.innerHTML;
  }

  function formatINR(val) {
    const n = Number(val || 0);
    if (!Number.isFinite(n)) return '0.00';
    return n.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  document.addEventListener('DOMContentLoaded', function () {
    const form = document.getElementById('customerBookingWizardForm');
    if (!form) return;

    const quoteUrl = form.dataset.quoteUrl;
    const stepInput = document.getElementById('wizardCurrentStepInput');
    const stepPanels = document.querySelectorAll('.js-wizard-panel');
    const stepTabs = document.querySelectorAll('.js-wizard-step-tab');
    const validationAlert = document.getElementById('wizardStepError');
    const vehicleGrid = document.getElementById('wizardVehicleGrid');
    const excludedNote = document.getElementById('wizardExcludedVehiclesNote');
    const selectedVehicleInput = document.getElementById('idRequestedVehicle');
    const priorityGrid = document.getElementById('wizardPriorityGrid');
    const selectedPriorityInput = document.getElementById('idDeliveryPriority');
    const compareBar = document.getElementById('wizardCompareBar');
    const compareCount = document.getElementById('wizardCompareCount');
    const compareBtn = document.getElementById('wizardOpenCompareBtn');
    const compareBody = document.getElementById('wizardCompareModalBody');

    let currentStep = Math.min(Math.max(Number(stepInput.value || 1), 1), 4);
    let latestVehicles = [];
    let latestPriorities = [];
    let latestPricing = null;
    let compareIds = new Set();
    let quoteTimer = null;

    function showError(msg) {
      if (!validationAlert) return;
      if (!msg) {
        validationAlert.classList.add('d-none');
        validationAlert.textContent = '';
      } else {
        validationAlert.textContent = msg;
        validationAlert.classList.remove('d-none');
        validationAlert.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      }
    }

    function validateStep(stepNum) {
      showError('');
      if (stepNum === 1) {
        const pickup = (form.querySelector('[name="pickup_address"]').value || '').trim();
        const delivery = (form.querySelector('[name="delivery_address"]').value || '').trim();
        const material = (form.querySelector('[name="material_description"]').value || '').trim();
        const weight = form.querySelector('[name="weight"]').value;
        const qty = form.querySelector('[name="quantity"]').value;
        const pDate = form.querySelector('[name="pickup_date"]').value;
        const dDate = form.querySelector('[name="expected_delivery_date"]').value;

        if (!pickup || !delivery || !material) {
          showError('Please fill in Pickup Location, Delivery Location, and Material / Goods Description.');
          return false;
        }
        if (weight === '' || Number(weight) < 0 || qty === '' || Number(qty) <= 0) {
          showError('Weight must be 0 or greater, and Quantity must be greater than 0.');
          return false;
        }
        if (pDate && dDate && dDate < pDate) {
          showError('Expected Delivery Date cannot be earlier than Pickup Date.');
          return false;
        }
      }
      if (stepNum === 3) {
        const chosenCode = selectedPriorityInput.value || 'standard';
        const match = latestPriorities.find((p) => p.code === chosenCode);
        if (match && !match.available) {
          showError(match.unavailable_reason || 'Selected delivery preference is unavailable. Choose an available option.');
          return false;
        }
      }
      return true;
    }

    function goToStep(stepNum) {
      currentStep = Math.min(Math.max(Number(stepNum), 1), 4);
      stepInput.value = String(currentStep);

      stepPanels.forEach((panel) => {
        const pStep = Number(panel.dataset.step);
        panel.classList.toggle('d-none', pStep !== currentStep);
      });

      stepTabs.forEach((tab) => {
        const tStep = Number(tab.dataset.step);
        tab.classList.remove('active', 'done');
        if (tStep < currentStep) tab.classList.add('done');
        if (tStep === currentStep) tab.classList.add('active');
      });

      if (currentStep === 4) {
        populateSummary();
      }
      window.scrollTo({ top: 0, behavior: 'smooth' });
    }

    document.querySelectorAll('.js-wizard-next').forEach((btn) => {
      btn.addEventListener('click', function () {
        if (!validateStep(currentStep)) return;
        const target = Number(this.dataset.nextStep || currentStep + 1);
        goToStep(target);
      });
    });

    document.querySelectorAll('.js-wizard-prev').forEach((btn) => {
      btn.addEventListener('click', function () {
        showError('');
        goToStep(Number(this.dataset.prevStep || currentStep - 1));
      });
    });

    stepTabs.forEach((tab) => {
      tab.addEventListener('click', function () {
        const target = Number(this.dataset.step);
        if (target > currentStep && !validateStep(currentStep)) return;
        goToStep(target);
      });
    });

    document.querySelectorAll('.js-summary-edit').forEach((btn) => {
      btn.addEventListener('click', function () {
        goToStep(Number(this.dataset.editStep || 1));
      });
    });

    function collectQuoteParams() {
      const params = new URLSearchParams();
      const fields = [
        'pickup_date',
        'expected_delivery_date',
        'pickup_lat',
        'pickup_lng',
        'delivery_lat',
        'delivery_lng',
        'estimated_distance_km',
        'goods_category',
        'weight',
        'weight_unit',
        'cargo_volume_cbm',
        'extra_stops_count',
        'delivery_priority',
        'requested_vehicle',
      ];
      fields.forEach((name) => {
        const el = form.querySelector(`[name="${name}"]`);
        if (el && el.value !== undefined) {
          params.set(name, el.value);
        }
      });
      ['is_fragile', 'loading_required', 'unloading_required'].forEach((chk) => {
        const el = form.querySelector(`[name="${chk}"]`);
        params.set(chk, el && el.checked ? '1' : '0');
      });
      return params;
    }

    function renderPricingSidebar(pricing) {
      latestPricing = pricing;
      const statusBadge = document.getElementById('quoteStatusBadge');
      const unconfNote = document.getElementById('quoteUnconfiguredAlert');
      const minTag = document.getElementById('quoteMinChargeAppliedTag');

      if (!pricing.pricing_configured) {
        if (statusBadge) {
          statusBadge.className = 'badge bg-warning-subtle text-warning-emphasis';
          statusBadge.textContent = 'Quote Pending Tariff';
        }
        if (unconfNote) unconfNote.classList.remove('d-none');
      } else {
        if (statusBadge) {
          statusBadge.className = 'badge bg-info-subtle text-info-emphasis';
          statusBadge.textContent = 'Estimated Tariff';
        }
        if (unconfNote) unconfNote.classList.add('d-none');
      }

      if (minTag) {
        minTag.classList.toggle('d-none', !pricing.min_charge_applied);
      }

      const mapIds = {
        quoteBaseTransport: pricing.transport_charges,
        quotePrioritySurcharge: pricing.priority_surcharge,
        quoteLoading: pricing.loading_charges,
        quoteUnloading: pricing.unloading_charges,
        quoteHandling: pricing.handling_charges,
        quoteExtraStops: pricing.extra_stop_charges,
        quoteTolls: pricing.estimated_toll_charges,
        quoteDiscount: pricing.discount_amount,
        quoteSubtotal: pricing.subtotal,
        quoteTax: pricing.tax_amount,
        quoteEstimatedTotal: pricing.estimated_total,
      };
      Object.keys(mapIds).forEach((id) => {
        const el = document.getElementById(id);
        if (el) el.textContent = 'Rs.' + formatINR(mapIds[id]);
      });
      const taxRateLabel = document.getElementById('quoteTaxRateLabel');
      if (taxRateLabel) taxRateLabel.textContent = pricing.tax_rate_percent || '0.00';

      const discountRow = document.getElementById('quoteDiscountRow');
      if (discountRow) discountRow.classList.toggle('d-none', Number(pricing.discount_amount || 0) <= 0);
    }

    function renderVehicleCards(vehicles, excludedCount) {
      latestVehicles = vehicles || [];
      if (excludedNote) {
        if (excludedCount > 0) {
          excludedNote.textContent = `${excludedCount} fleet vehicle(s) hidden because they exceed cargo capacity, are on maintenance/trip, or conflict with your schedule.`;
          excludedNote.classList.remove('d-none');
        } else {
          excludedNote.classList.add('d-none');
        }
      }

      const selectedId = String(selectedVehicleInput.value || '');
      if (selectedId && !latestVehicles.some((v) => String(v.id) === selectedId)) {
        selectedVehicleInput.value = '';
      }

      if (!vehicleGrid) return;
      if (!latestVehicles.length) {
        vehicleGrid.innerHTML = `
          <div class="col-12">
            <div class="alert alert-info mb-0 small">
              <i class="bi bi-info-circle me-1"></i>
              No specific eligible vehicle matches these exact criteria right now, or fleet capacity is fully allocated.
              You can proceed with <strong>Dispatch Best Match</strong> so operations assigns a suitable vehicle after confirmation.
            </div>
          </div>`;
        updateCompareBar();
        return;
      }

      vehicleGrid.innerHTML = latestVehicles
        .map((v) => {
          const isSel = String(v.id) === String(selectedVehicleInput.value || '');
          const isCmp = compareIds.has(String(v.id));
          const imgHtml = v.image_url
            ? `<img src="${esc(v.image_url)}" alt="${esc(v.name)}" class="rounded-3 object-fit-cover" style="width:72px;height:56px;">`
            : `<div class="rounded-3 d-flex align-items-center justify-content-center border" style="width:72px;height:56px;background:var(--tms-surface-subtle);"><i class="bi bi-truck fs-4 text-info"></i></div>`;
          const priceHtml = v.pricing_configured
            ? `<div class="fw-bold fs-6 font-mono text-info">Rs.${formatINR(v.estimated_total)}</div>
               <div class="text-muted" style="font-size:0.75rem;">Base Rs.${formatINR(v.base_rate)} + Rs.${formatINR(v.per_km_rate)}/km</div>`
            : `<div class="badge bg-warning-subtle text-warning-emphasis">Tariff Pending Dispatch Quote</div>`;
          const etaHtml = v.estimated_hours
            ? `<span class="badge bg-secondary-subtle text-body-secondary">~${esc(v.estimated_hours)} hrs</span>`
            : '';

          return `
            <div class="col-md-6">
              <div class="card h-100 js-vehicle-card ${isSel ? 'border-info shadow-sm' : ''}" data-vehicle-id="${esc(v.id)}">
                <div class="card-body d-flex flex-column justify-content-between p-3">
                  <div>
                    <div class="d-flex gap-3 align-items-start mb-2">
                      ${imgHtml}
                      <div class="flex-grow-1 min-w-0">
                        <div class="d-flex justify-content-between align-items-start gap-2">
                          <h6 class="fw-bold mb-0 text-truncate">${esc(v.name)}</h6>
                          <span class="badge bg-success-subtle text-success-emphasis flex-shrink-0">Available</span>
                        </div>
                        <div class="small text-muted">${esc(v.vehicle_type_label)} &middot; ${esc(v.body_type)}</div>
                        <div class="small text-muted font-mono">Unit ${esc(v.masked_registration)}</div>
                      </div>
                    </div>
                    <div class="d-flex flex-wrap gap-1 mb-2">
                      <span class="badge bg-primary-subtle text-primary-emphasis">${esc(v.capacity_tons)} T (${esc(v.capacity_kg)} kg)</span>
                      ${v.cargo_volume_cbm ? `<span class="badge bg-secondary-subtle text-body-secondary">${esc(v.cargo_volume_cbm)} CBM</span>` : ''}
                      ${etaHtml}
                    </div>
                    <div class="small text-muted mb-2"><i class="bi bi-box-seam me-1"></i>${esc(v.suitable_goods)}</div>
                  </div>
                  <div class="pt-2 border-top d-flex justify-content-between align-items-end gap-2">
                    <div>${priceHtml}</div>
                    <div class="d-flex align-items-center gap-2">
                      <label class="form-check form-check-inline small m-0">
                        <input type="checkbox" class="form-check-input js-compare-chk" value="${esc(v.id)}" ${isCmp ? 'checked' : ''}>
                        <span class="form-check-label">Compare</span>
                      </label>
                      <button type="button" class="btn btn-sm ${isSel ? 'btn-info text-dark fw-semibold' : 'btn-outline-info'} js-select-vehicle" data-vehicle-id="${esc(v.id)}">
                        ${isSel ? '<i class="bi bi-check-lg me-1"></i>Selected' : 'Select'}
                      </button>
                    </div>
                  </div>
                </div>
              </div>
            </div>`;
        })
        .join('');

      vehicleGrid.querySelectorAll('.js-select-vehicle').forEach((btn) => {
        btn.addEventListener('click', function () {
          const id = String(this.dataset.vehicleId || '');
          selectedVehicleInput.value = selectedVehicleInput.value === id ? '' : id;
          refreshQuote();
        });
      });

      vehicleGrid.querySelectorAll('.js-compare-chk').forEach((chk) => {
        chk.addEventListener('change', function () {
          const id = String(this.value);
          if (this.checked) {
            if (compareIds.size >= 3) {
              this.checked = false;
              showError('You can compare up to 3 vehicles side-by-side.');
              return;
            }
            compareIds.add(id);
          } else {
            compareIds.delete(id);
          }
          updateCompareBar();
        });
      });

      updateCompareBar();
    }

    function updateCompareBar() {
      if (!compareBar || !compareCount) return;
      compareCount.textContent = String(compareIds.size);
      compareBar.classList.toggle('d-none', compareIds.size < 2);
    }

    if (compareBtn && compareBody) {
      compareBtn.addEventListener('click', function () {
        const picked = latestVehicles.filter((v) => compareIds.has(String(v.id)));
        if (picked.length < 2) return;
        compareBody.innerHTML = `
          <div class="table-responsive">
            <table class="table table-sm align-middle mb-0 small">
              <thead>
                <tr>
                  <th>Attribute</th>
                  ${picked.map((v) => `<th>${esc(v.name)}<div class="text-muted fw-normal">${esc(v.vehicle_type_label)}</div></th>`).join('')}
                </tr>
              </thead>
              <tbody>
                <tr><td>Body Type</td>${picked.map((v) => `<td>${esc(v.body_type)}</td>`).join('')}</tr>
                <tr><td>Capacity</td>${picked.map((v) => `<td>${esc(v.capacity_tons)} T (${esc(v.capacity_kg)} kg)</td>`).join('')}</tr>
                <tr><td>Cargo Volume</td>${picked.map((v) => `<td>${v.cargo_volume_cbm ? esc(v.cargo_volume_cbm) + ' CBM' : '-'}</td>`).join('')}</tr>
                <tr><td>Base Rate</td>${picked.map((v) => `<td class="font-mono">Rs.${formatINR(v.base_rate)}</td>`).join('')}</tr>
                <tr><td>Rate / KM</td>${picked.map((v) => `<td class="font-mono">Rs.${formatINR(v.per_km_rate)}</td>`).join('')}</tr>
                <tr><td>Min Booking Charge</td>${picked.map((v) => `<td class="font-mono">Rs.${formatINR(v.min_booking_charge)}</td>`).join('')}</tr>
                <tr><td>Est. Transit Time</td>${picked.map((v) => `<td>${v.estimated_hours ? '~' + esc(v.estimated_hours) + ' hrs' : 'Pending distance'}</td>`).join('')}</tr>
                <tr><td>Early / Express</td>${picked.map((v) => `<td>${v.supports_early ? 'Early OK' : 'No Early'} / ${v.supports_express ? 'Express OK' : 'No Express'}</td>`).join('')}</tr>
                <tr class="fw-bold"><td>Estimated Total</td>${picked.map((v) => `<td class="font-mono text-info">${v.pricing_configured ? 'Rs.' + formatINR(v.estimated_total) : 'Pending quote'}</td>`).join('')}</tr>
              </tbody>
            </table>
          </div>`;
        if (window.bootstrap) {
          bootstrap.Modal.getOrCreateInstance(document.getElementById('wizardCompareModal')).show();
        }
      });
    }

    function renderPriorityCards(priorities) {
      latestPriorities = priorities || [];
      if (!priorityGrid) return;
      const chosen = String(selectedPriorityInput.value || 'standard');

      priorityGrid.innerHTML = latestPriorities
        .map((p) => {
          const isSel = p.code === chosen;
          const badge = p.available
            ? `<span class="badge bg-success-subtle text-success-emphasis">Available</span>`
            : `<span class="badge bg-danger-subtle text-danger">Unavailable</span>`;
          const surcharge = Number(p.surcharge || 0) > 0 ? `+Rs.${formatINR(p.surcharge)}` : 'Standard Rate';
          const eta = p.estimated_hours
            ? `<div class="small text-info mt-1"><i class="bi bi-clock me-1"></i>~${esc(p.estimated_hours)} hrs &middot; Est. ${esc(p.estimated_delivery_display)}</div>`
            : `<div class="small text-muted mt-1">${esc(p.estimated_delivery_display)}</div>`;
          const reason = p.unavailable_reason
            ? `<div class="small ${p.available ? 'text-warning' : 'text-danger'} mt-2"><i class="bi bi-exclamation-triangle me-1"></i>${esc(p.unavailable_reason)}</div>`
            : '';

          return `
            <div class="col-md-6">
              <div class="card h-100 js-priority-card ${isSel ? 'border-info shadow-sm' : ''} ${!p.available ? 'opacity-75' : ''}" data-priority="${esc(p.code)}" style="cursor:${p.available ? 'pointer' : 'not-allowed'};">
                <div class="card-body p-3">
                  <div class="d-flex justify-content-between align-items-start gap-2 mb-1">
                    <h6 class="fw-bold mb-0">${esc(p.label)}</h6>
                    ${badge}
                  </div>
                  <div class="small fw-semibold font-mono text-primary mb-1">${surcharge}</div>
                  <div class="small text-muted">${esc(p.description)}</div>
                  ${eta}
                  ${reason}
                  <div class="mt-2 pt-2 border-top text-end">
                    <button type="button" class="btn btn-sm ${isSel ? 'btn-info text-dark fw-semibold' : 'btn-outline-info'} js-select-priority" data-priority="${esc(p.code)}" ${!p.available ? 'disabled' : ''}>
                      ${isSel ? '<i class="bi bi-check-circle me-1"></i>Selected' : 'Choose'}
                    </button>
                  </div>
                </div>
              </div>
            </div>`;
        })
        .join('');

      priorityGrid.querySelectorAll('.js-select-priority').forEach((btn) => {
        btn.addEventListener('click', function () {
          selectedPriorityInput.value = this.dataset.priority;
          refreshQuote();
        });
      });
    }

    function populateSummary() {
      const val = (name) => (form.querySelector(`[name="${name}"]`) ? form.querySelector(`[name="${name}"]`).value : '');
      const textSel = (name) => {
        const el = form.querySelector(`[name="${name}"]`);
        return el && el.selectedIndex >= 0 ? el.options[el.selectedIndex].text : '';
      };

      const setTxt = (id, t) => {
        const el = document.getElementById(id);
        if (el) el.textContent = t || '-';
      };

      setTxt('sumPickup', val('pickup_address'));
      setTxt('sumDelivery', val('delivery_address'));
      setTxt('sumPickupDate', [val('pickup_date'), val('pickup_time_slot')].filter(Boolean).join(' '));
      setTxt('sumExpectedDate', val('expected_delivery_date') || 'Auto-estimated');
      setTxt('sumDistance', val('estimated_distance_km') ? val('estimated_distance_km') + ' km' : 'Pending dispatch measurement');
      setTxt('sumGoods', `${val('material_description')} (${textSel('goods_category')})`);
      setTxt('sumWeightQty', `${val('weight')} ${val('weight_unit')} / Qty ${val('quantity')}${val('cargo_volume_cbm') ? ' / ' + val('cargo_volume_cbm') + ' CBM' : ''}`);

      const veh = latestVehicles.find((v) => String(v.id) === String(selectedVehicleInput.value || ''));
      setTxt('sumVehicle', veh ? `${veh.name} (${veh.vehicle_type_label}, ${veh.capacity_tons} T)` : 'Dispatch Best-Match Assignment');

      const prio = latestPriorities.find((p) => p.code === (selectedPriorityInput.value || 'standard'));
      setTxt('sumPriority', prio ? `${prio.label}${prio.estimated_delivery_display ? ' — ' + prio.estimated_delivery_display : ''}` : 'Standard Delivery');

      setTxt('sumInstructions', val('special_instructions') || 'None');
      if (latestPricing) {
        setTxt('sumTotalCost', latestPricing.pricing_configured ? 'Rs.' + formatINR(latestPricing.estimated_total) : 'Pending Dispatch Quote');
      }
    }

    function refreshQuote() {
      const spinner = document.getElementById('quoteSpinner');
      if (spinner) spinner.classList.remove('d-none');
      const params = collectQuoteParams();

      fetch(`${quoteUrl}?${params.toString()}`, { credentials: 'same-origin' })
        .then((res) => res.json())
        .then((data) => {
          if (data.pricing) renderPricingSidebar(data.pricing);
          if (data.vehicles) renderVehicleCards(data.vehicles, data.excluded_vehicles_count || 0);
          if (data.priorities) renderPriorityCards(data.priorities);
          if (currentStep === 4) populateSummary();
        })
        .catch(() => {})
        .finally(() => {
          if (spinner) spinner.classList.add('d-none');
        });
    }

    function scheduleQuoteRefresh() {
      clearTimeout(quoteTimer);
      quoteTimer = setTimeout(refreshQuote, 240);
    }

    form.querySelectorAll('input, select, textarea').forEach((el) => {
      if (el.name === 'terms_accepted' || el.type === 'hidden') return;
      el.addEventListener('change', scheduleQuoteRefresh);
      if (el.type === 'number' || el.type === 'text') {
        el.addEventListener('input', scheduleQuoteRefresh);
      }
    });

    const clearVehBtn = document.getElementById('wizardClearVehicleBtn');
    if (clearVehBtn) {
      clearVehBtn.addEventListener('click', function () {
        selectedVehicleInput.value = '';
        refreshQuote();
      });
    }

    // Optional Leaflet route coordinate picker in Step 1
    const pinMapToggle = document.getElementById('wizardTogglePinMap');
    const pinMapBox = document.getElementById('wizardPinMapBox');
    let pickerMap = null;
    let pickupMarker = null;
    let deliveryMarker = null;

    if (pinMapToggle && pinMapBox && window.L) {
      pinMapToggle.addEventListener('click', function () {
        pinMapBox.classList.toggle('d-none');
        if (!pinMapBox.classList.contains('d-none') && !pickerMap) {
          pickerMap = L.map('wizardRouteMap', { zoomControl: true }).setView([20.5937, 78.9629], 5);
          const OsmLayer = L.TileLayer.extend({
            createTile: function (coords, done) {
              const tile = L.TileLayer.prototype.createTile.call(this, coords, done);
              if (tile && 'referrerPolicy' in tile) tile.referrerPolicy = 'strict-origin-when-cross-origin';
              return tile;
            },
          });
          new OsmLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
            maxZoom: 19,
            attribution: '&copy; OpenStreetMap contributors',
          }).addTo(pickerMap);

          let mode = 'pickup';
          document.querySelectorAll('input[name="mapPinTarget"]').forEach((r) => {
            r.addEventListener('change', function () {
              mode = this.value;
            });
          });

          pickerMap.on('click', function (e) {
            const lat = e.latlng.lat.toFixed(6);
            const lng = e.latlng.lng.toFixed(6);
            if (mode === 'pickup') {
              form.querySelector('[name="pickup_lat"]').value = lat;
              form.querySelector('[name="pickup_lng"]').value = lng;
              if (pickupMarker) pickerMap.removeLayer(pickupMarker);
              pickupMarker = L.marker([lat, lng]).addTo(pickerMap).bindPopup('Pickup Pin').openPopup();
            } else {
              form.querySelector('[name="delivery_lat"]').value = lat;
              form.querySelector('[name="delivery_lng"]').value = lng;
              if (deliveryMarker) pickerMap.removeLayer(deliveryMarker);
              deliveryMarker = L.marker([lat, lng]).addTo(pickerMap).bindPopup('Delivery Pin').openPopup();
            }

            const pLat = Number(form.querySelector('[name="pickup_lat"]').value);
            const pLng = Number(form.querySelector('[name="pickup_lng"]').value);
            const dLat = Number(form.querySelector('[name="delivery_lat"]').value);
            const dLng = Number(form.querySelector('[name="delivery_lng"]').value);
            if (pLat && pLng && dLat && dLng) {
              const rad = Math.PI / 180;
              const a =
                Math.sin(((dLat - pLat) * rad) / 2) ** 2 +
                Math.cos(pLat * rad) * Math.cos(dLat * rad) * Math.sin(((dLng - pLng) * rad) / 2) ** 2;
              const km = (2 * 6371 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a))).toFixed(2);
              form.querySelector('[name="estimated_distance_km"]').value = km;
            }
            refreshQuote();
          });
        }
        if (pickerMap) {
          setTimeout(() => pickerMap.invalidateSize(), 150);
        }
      });
    }

    goToStep(currentStep);
    refreshQuote();
  });
})(window, document);
