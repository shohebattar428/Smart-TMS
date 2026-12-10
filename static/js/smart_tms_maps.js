/**
 * Smart-TMS Shared Leaflet Map Utility
 * Handles safe initialization, coordinate validation, OSM tile policy compliance,
 * automatic fallback + layer switcher, empty-state overlays, and resize/tab visibility invalidation.
 */
(function (window) {
  'use strict';

  const DEFAULT_CENTER = [20.5937, 78.9629];
  const DEFAULT_ZOOM = 5;
  const mapRegistry = new Map();

  function isValidCoord(lat, lng) {
    const la = Number(lat);
    const ln = Number(lng);
    return (
      lat !== null &&
      lng !== null &&
      lat !== '' &&
      lng !== '' &&
      Number.isFinite(la) &&
      Number.isFinite(ln) &&
      la >= -90 &&
      la <= 90 &&
      ln >= -180 &&
      ln <= 180
    );
  }

  function escapeHtml(text) {
    const div = document.createElement('div');
    div.textContent = text == null ? '' : String(text);
    return div.innerHTML;
  }

  function showOverlayMessage(container, text, isError) {
    const wrap = container.parentElement;
    if (!wrap) return;
    const selector = isError ? '.tms-map-error-banner' : '.tms-map-overlay-msg';
    let el = wrap.querySelector(selector);
    if (!el) {
      el = document.createElement('div');
      el.className = isError
        ? 'alert alert-warning tms-map-error-banner mb-0 shadow-sm'
        : 'tms-map-overlay-msg';
      wrap.appendChild(el);
    }
    el.textContent = text;
  }

  function createReferrerAwareTileLayer(url, options) {
    const CustomTileLayer = L.TileLayer.extend({
      createTile: function (coords, done) {
        const tile = L.TileLayer.prototype.createTile.call(this, coords, done);
        if (tile && 'referrerPolicy' in tile) {
          tile.referrerPolicy = 'strict-origin-when-cross-origin';
        }
        return tile;
      },
    });
    return new CustomTileLayer(url, options);
  }

  function attachTileLayers(map, container) {
    const osmLayer = createReferrerAwareTileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
      maxZoom: 19,
      attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
    });

    const cartoFallback = createReferrerAwareTileLayer(
      'https://{s}.basemaps.cartocdn.com/rastertiles/voyager/{z}/{x}/{y}{r}.png',
      {
        maxZoom: 19,
        subdomains: 'abcd',
        attribution: '&copy; OpenStreetMap contributors &copy; CARTO',
      }
    );

    const cartoDark = createReferrerAwareTileLayer(
      'https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png',
      {
        maxZoom: 19,
        subdomains: 'abcd',
        attribution: '&copy; OpenStreetMap contributors &copy; CARTO',
      }
    );

    let switchedToFallback = false;
    let errorCount = 0;
    let fallbackErrorCount = 0;

    osmLayer.on('tileerror', () => {
      errorCount += 1;
      if (!switchedToFallback && errorCount >= 2) {
        switchedToFallback = true;
        if (map.hasLayer(osmLayer)) {
          map.removeLayer(osmLayer);
        }
        cartoFallback.addTo(map);
      }
    });

    cartoFallback.on('tileerror', () => {
      fallbackErrorCount += 1;
      if (fallbackErrorCount >= 3) {
        showOverlayMessage(
          container,
          'Map tiles could not be loaded. Check your network or firewall connection.',
          true
        );
      }
    });

    osmLayer.addTo(map);
    L.control.layers(
      {
        'OpenStreetMap': osmLayer,
        'CARTO Voyager': cartoFallback,
        'CARTO Dark Matter': cartoDark,
      },
      null,
      { position: 'topright' }
    ).addTo(map);
  }

  function ensureBaseMap(containerId) {
    const container = typeof containerId === 'string'
      ? document.getElementById(containerId)
      : containerId;

    if (!container) return null;

    if (typeof L === 'undefined') {
      container.innerHTML =
        '<div class="alert alert-danger m-3 small mb-0">Map library (Leaflet) failed to load. Please refresh the page.</div>';
      return null;
    }

    // Prevent duplicate initialization on the same container
    if (container._tmsMapInstance) {
      container._tmsMapInstance.invalidateSize();
      return container._tmsMapInstance;
    }

    let map;
    try {
      map = L.map(container, {
        center: DEFAULT_CENTER,
        zoom: DEFAULT_ZOOM,
        zoomControl: true,
      });
    } catch (err) {
      container.innerHTML =
        '<div class="alert alert-danger m-3 small mb-0">Unable to initialize map view.</div>';
      return null;
    }

    attachTileLayers(map, container);
    container._tmsMapInstance = map;
    mapRegistry.set(container.id || container, map);

    if (typeof ResizeObserver !== 'undefined') {
      const ro = new ResizeObserver(() => map.invalidateSize());
      ro.observe(container);
    }
    setTimeout(() => map.invalidateSize(), 150);

    return map;
  }

  function initRouteMap(containerId, points, options) {
    const opts = options || {};
    const container = document.getElementById(containerId);
    const map = ensureBaseMap(container);
    if (!map) return null;

    const validPoints = (Array.isArray(points) ? points : []).filter((p) =>
      isValidCoord(p.lat, p.lng)
    );

    const bounds = [];
    const latlngs = validPoints.map((p) => [Number(p.lat), Number(p.lng)]);

    if (latlngs.length > 1) {
      L.polyline(latlngs, { color: opts.lineColor || '#1d4ed8', weight: 3 }).addTo(map);
    }

    validPoints.forEach((p, idx) => {
      const ll = [Number(p.lat), Number(p.lng)];
      bounds.push(ll);
      const isLast = idx === validPoints.length - 1;
      const popup = [
        p.vehicle ? '<strong>' + escapeHtml(p.vehicle) + '</strong>' : '',
        p.trip ? 'Trip: ' + escapeHtml(p.trip) : '',
        p.recorded_at ? escapeHtml(p.recorded_at) : '',
        p.note ? escapeHtml(p.note) : '',
      ]
        .filter(Boolean)
        .join('<br>');

      if (isLast && !opts.circleMarkersOnly) {
        const marker = L.marker(ll).addTo(map);
        if (popup) marker.bindPopup(popup);
      } else {
        const dot = L.circleMarker(ll, {
          radius: isLast ? 7 : 4,
          color: isLast ? '#dc2626' : '#0d3b66',
          fillOpacity: 0.85,
        }).addTo(map);
        if (popup) dot.bindPopup(popup);
      }
    });

    if (isValidCoord(opts.pickupLat, opts.pickupLng)) {
      const pLL = [Number(opts.pickupLat), Number(opts.pickupLng)];
      L.circleMarker(pLL, { radius: 7, color: '#16a34a', fillOpacity: 0.9 })
        .addTo(map)
        .bindPopup('Pickup: ' + escapeHtml(opts.pickupLabel || 'Origin'));
      bounds.push(pLL);
    }

    if (isValidCoord(opts.deliveryLat, opts.deliveryLng)) {
      const dLL = [Number(opts.deliveryLat), Number(opts.deliveryLng)];
      L.circleMarker(dLL, { radius: 7, color: '#dc2626', fillOpacity: 0.9 })
        .addTo(map)
        .bindPopup('Destination: ' + escapeHtml(opts.deliveryLabel || 'Destination'));
      bounds.push(dLL);
    }

    if (bounds.length) {
      map.fitBounds(bounds, { padding: [25, 25], maxZoom: 13 });
    } else {
      showOverlayMessage(
        container,
        opts.emptyMessage || 'No GPS coordinates recorded yet — showing default map.',
        false
      );
    }

    return map;
  }

  function initFleetMap(containerId, markersData, options) {
    const opts = options || {};
    const container = document.getElementById(containerId);
    const map = ensureBaseMap(container);
    if (!map) return null;

    const items = Array.isArray(markersData) ? markersData : [];
    const bounds = [];

    items.forEach((m) => {
      if (!isValidCoord(m.lat, m.lng)) return;
      const pos = [Number(m.lat), Number(m.lng)];
      bounds.push(pos);

      const popupHtml = `
        <strong>${escapeHtml(m.reg)}</strong> (${escapeHtml(m.vehicle_status)})<br>
        Trip: ${escapeHtml(m.trip_id || 'Idle')} (${escapeHtml(m.trip_status)})<br>
        Driver: ${escapeHtml(m.driver || '-')}<br>
        Route: ${escapeHtml(m.pickup || '-')} &rarr; ${escapeHtml(m.destination || '-')}<br>
        Coords: ${pos[0].toFixed(5)}, ${pos[1].toFixed(5)}<br>
        Updated: ${escapeHtml(m.last_update || '-')} [${escapeHtml(m.freshness_label || '')}]
      `;
      L.marker(pos).addTo(map).bindPopup(popupHtml);

      if (Array.isArray(m.route_points)) {
        const validRoute = m.route_points.filter((pt) => Array.isArray(pt) && isValidCoord(pt[0], pt[1]));
        if (validRoute.length > 1) {
          L.polyline(validRoute, { color: '#1d4ed8', weight: 3 }).addTo(map);
        }
      }
      if (isValidCoord(m.pickup_lat, m.pickup_lng)) {
        const pLL = [Number(m.pickup_lat), Number(m.pickup_lng)];
        L.circleMarker(pLL, { radius: 6, color: '#16a34a' })
          .addTo(map)
          .bindPopup('Pickup: ' + escapeHtml(m.pickup));
        bounds.push(pLL);
      }
      if (isValidCoord(m.delivery_lat, m.delivery_lng)) {
        const dLL = [Number(m.delivery_lat), Number(m.delivery_lng)];
        L.circleMarker(dLL, { radius: 6, color: '#dc2626' })
          .addTo(map)
          .bindPopup('Destination: ' + escapeHtml(m.destination));
        bounds.push(dLL);
      }
    });

    if (bounds.length) {
      map.fitBounds(bounds, { padding: [30, 30], maxZoom: 13 });
    } else {
      showOverlayMessage(
        container,
        opts.emptyMessage || 'No GPS telemetry received yet — submit a coordinate to track vehicles on the map.',
        false
      );
    }

    return map;
  }

  function refreshAll() {
    mapRegistry.forEach((map) => map.invalidateSize());
  }

  document.addEventListener('shown.bs.tab', refreshAll);
  document.addEventListener('shown.bs.collapse', refreshAll);
  document.addEventListener('shown.bs.modal', refreshAll);
  window.addEventListener('resize', refreshAll);

  window.SmartTMSMaps = {
    isValidCoord,
    initRouteMap,
    initFleetMap,
    refreshAll,
  };
})(window);
