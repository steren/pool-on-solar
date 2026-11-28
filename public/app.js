const $ = (id) => document.getElementById(id);

function formatKw(watts) {
  if (watts === null || watts === undefined) return '—';
  const kw = Math.round((Math.abs(Number(watts)) / 1000) * 10) / 10;
  return kw === 0 ? '0 kW' : `${kw.toFixed(1)} kW`;
}

function formatSignedKw(watts) {
  if (watts === null || watts === undefined) return '—';
  const kw = Math.round((Number(watts) / 1000) * 10) / 10;
  if (kw === 0) return '0 kW';
  const sign = kw > 0 ? '+' : '−';
  return `${sign}${Math.abs(kw).toFixed(1)} kW`;
}

function formatRelativeIso(isoTs) {
  if (!isoTs) return '—';
  const ms = Date.parse(isoTs);
  if (Number.isNaN(ms)) return isoTs;
  const delta = Math.max(0, Math.floor((Date.now() - ms) / 1000));
  if (delta < 60) return `${delta}s ago`;
  if (delta < 3600) return `${Math.floor(delta / 60)}m ago`;
  if (delta < 86400) return `${Math.floor(delta / 3600)}h ${Math.floor((delta % 3600) / 60)}m ago`;
  return `${Math.floor(delta / 86400)}d ago`;
}

function formatDurationSeconds(seconds) {
  if (seconds === null || seconds === undefined) return '—';
  if (seconds <= 0) return 'Refreshing on next run';
  const total = Math.floor(seconds);
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  return hours > 0 ? `${hours}h ${minutes}m` : `${minutes}m`;
}

function formatCronSchedule(expr) {
  if (!expr) return '—';
  const parts = expr.trim().split(/\s+/);
  if (parts.length !== 5) return `Schedule: ${expr}`;
  const [minute, hour, dom, month, dow] = parts;
  if (dom === '*' && month === '*' && dow === '*') {
    if (minute === '*' && hour === '*') return 'Runs every minute';
    if (minute.startsWith('*/') && hour === '*' && /^\d+$/.test(minute.slice(2))) {
      const n = Number(minute.slice(2));
      return n === 1 ? 'Runs every minute' : `Runs every ${n} minutes`;
    }
    if (minute === '0' && hour === '*') return 'Runs every hour';
    if (minute === '0' && hour.startsWith('*/') && /^\d+$/.test(hour.slice(2))) {
      const n = Number(hour.slice(2));
      return n === 1 ? 'Runs every hour' : `Runs every ${n} hours`;
    }
    if (/^\d+$/.test(minute) && /^\d+$/.test(hour)) {
      return `Runs daily at ${hour.padStart(2, '0')}:${minute.padStart(2, '0')}`;
    }
  }
  return `Schedule: ${expr}`;
}

function setPill(el, cls, text) {
  el.className = `pill ${cls}`;
  el.textContent = text;
}

function setFlow(id, visible, pathD = null) {
  const el = $(id);
  el.classList.toggle('hidden', !visible);
  if (visible && pathD) el.setAttribute('d', pathD);
}

function renderDevices(container, devices) {
  container.replaceChildren();
  if (!devices || devices.length === 0) {
    const p = document.createElement('p');
    p.className = 'muted';
    p.textContent = 'No devices configured.';
    container.append(p);
    return;
  }
  for (const dev of devices) {
    const row = document.createElement('div');
    row.className = 'device-row';

    const name = document.createElement('span');
    name.className = 'device-name';
    name.textContent = String(dev.label || dev.key || '');

    const pill = document.createElement('span');
    if (dev.found === false) {
      setPill(pill, 'muted-pill', 'Not found');
    } else if (dev.is_on) {
      setPill(pill, 'on-pill', 'ON');
    } else {
      setPill(pill, 'off-pill', 'OFF');
    }

    row.append(name, pill);
    container.append(row);
  }
}

let currentSchedulerAction = null;

function renderSnapshot(snapshot) {
  const tesla = snapshot.tesla || {};
  const iaq = snapshot.iaqualink || {};
  const jobHealth = snapshot.job_health || {};
  const tokenHealth = snapshot.token_health || {};
  const thresholds = snapshot.thresholds || {};
  const actW = thresholds.activation_excess_power ?? 2000;
  const deactW = thresholds.deactivation_excess_power ?? 500;

  const sched = jobHealth.scheduler || {};
  const job = jobHealth.job || {};
  const schedState = sched.state;
  const jobStatus = job.status;

  if (schedState === 'ENABLED' && jobStatus !== 'failed') {
    setPill($('overall-badge'), 'on-pill', 'Active');
  } else if (schedState === 'PAUSED') {
    setPill($('overall-badge'), 'warn-pill', 'Paused');
  } else if (tesla.status === 'error' || jobStatus === 'failed') {
    setPill($('overall-badge'), 'err-pill', 'Attention');
  } else {
    setPill($('overall-badge'), 'off-pill', 'Monitoring');
  }

  const ageS = snapshot.age_seconds ?? 0;
  const ttlS = snapshot.cache_ttl_seconds ?? 60;
  const freshness = ageS < 3 ? 'Just updated' : `Updated ${ageS}s ago`;
  $('freshness-label').textContent = `${freshness} · ${ttlS}s cache`;

  if (tesla.status === 'ok') {
    $('tesla-error').classList.add('hidden');
    $('energy-hero').classList.remove('hidden');

    const solarW = Number(tesla.solar_power || 0);
    const loadW = Number(tesla.load_power || 0);
    const battW = Number(tesla.battery_power || 0);
    const gridW = Number(tesla.grid_power || 0);

    $('solar-val').textContent = formatKw(tesla.solar_power);
    $('home-val').textContent = formatKw(tesla.load_power);
    $('grid-val').textContent = formatKw(tesla.grid_power);

    const battKw = formatKw(tesla.battery_power);
    const battPct = tesla.percentage_charged;
    $('powerwall-val').textContent =
      battPct !== null && battPct !== undefined
        ? `${battKw} · ${Math.round(Number(battPct))}%`
        : battKw;

    const battCount = Number(tesla.battery_count || 0);
    $('powerwall-label').textContent =
      battCount > 1 ? `POWERWALL · ${battCount}x` : 'POWERWALL';

    setFlow('flow-solar', solarW > 50);
    setFlow('flow-home', loadW > 50);
    if (battW < -50) {
      setFlow('flow-batt', true, 'M 271 281 L 204 295');
    } else if (battW > 50) {
      setFlow('flow-batt', true, 'M 204 295 L 271 281');
    } else {
      setFlow('flow-batt', false);
    }

    if (gridW > 50) {
      setFlow('flow-grid', true, 'M 432 356 L 348 332 L 284 314 L 280 302');
    } else if (gridW < -50) {
      setFlow('flow-grid', true, 'M 280 302 L 284 314 L 348 332 L 432 356');
    } else {
      setFlow('flow-grid', false);
    }

    const excess = tesla.excess_power;
    const excessStr = formatSignedKw(excess);
    if (excess === null || excess === undefined) {
      setPill($('excess-badge'), 'off-pill', 'Excess solar unavailable');
    } else if (excess >= actW) {
      setPill($('excess-badge'), 'on-pill', `Excess ${excessStr} · Pool ready`);
    } else if (excess >= deactW) {
      setPill($('excess-badge'), 'warn-pill', `Excess ${excessStr} · Standby`);
    } else {
      setPill($('excess-badge'), 'off-pill', `Excess ${excessStr}`);
    }

    const notes = [];
    if (battW < -50) notes.push('Powerwall charging');
    else if (battW > 50) notes.push('Powerwall discharging');
    if (gridW > 50) notes.push('Importing from grid');
    else if (gridW < -50) notes.push('Exporting to grid');
    else if (tesla.grid_status) notes.push(String(tesla.grid_status));
    $('hero-sub').textContent = notes.join(' · ');
  } else {
    $('energy-hero').classList.add('hidden');
    $('tesla-error').classList.remove('hidden');
    $('tesla-error').textContent = `Tesla Energy unavailable: ${tesla.error || 'Unavailable'}`;
  }

  if (iaq.status === 'ok') {
    $('iaq-error').classList.add('hidden');
    $('iaq-grid').classList.remove('hidden');

    const temps = iaq.temperatures || {};
    const chips = $('temp-chips');
    chips.replaceChildren();
    for (const [key, label] of [
      ['pool_temp', 'Pool'],
      ['spa_temp', 'Spa'],
      ['air_temp', 'Air'],
    ]) {
      if (temps[key] !== undefined && temps[key] !== null) {
        const chip = document.createElement('span');
        chip.className = 'chip';
        chip.textContent = `${label} ${temps[key]}°`;
        chips.append(chip);
      }
    }
    chips.classList.toggle('hidden', chips.childElementCount === 0);

    renderDevices($('pool-devices'), iaq.pool || []);
    renderDevices($('light-devices'), iaq.lights || []);
  } else {
    $('iaq-grid').classList.add('hidden');
    $('temp-chips').classList.add('hidden');
    $('iaq-error').classList.remove('hidden');
    $('iaq-error').textContent = `iAquaLink unavailable: ${iaq.error || 'Unavailable'}`;
  }

  if (jobStatus === 'succeeded') {
    setPill($('job-badge'), 'on-pill', 'Succeeded');
    $('job-detail').textContent = `Last run ${formatRelativeIso(job.completed_at || job.started_at)}`;
  } else if (jobStatus === 'failed') {
    setPill($('job-badge'), 'err-pill', 'Failed');
    $('job-detail').textContent = `Last run ${formatRelativeIso(job.completed_at || job.started_at)}`;
  } else if (jobStatus === 'running') {
    setPill($('job-badge'), 'warn-pill', 'Running');
    $('job-detail').textContent = `Started ${formatRelativeIso(job.started_at)}`;
  } else if (jobStatus === 'pending') {
    setPill($('job-badge'), 'warn-pill', 'Starting');
    $('job-detail').textContent = `Started ${formatRelativeIso(job.started_at)}`;
  } else if (jobHealth.status === 'error') {
    setPill($('job-badge'), 'err-pill', 'Error');
    $('job-detail').textContent = String(jobHealth.error || 'Unavailable');
  } else {
    setPill($('job-badge'), 'off-pill', 'Waiting');
    $('job-detail').textContent = 'No scheduled runs recorded yet';
  }

  const lastActions = jobHealth.last_run_actions || [];
  const actionsEl = $('job-actions');
  if (lastActions.length > 0) {
    actionsEl.textContent = lastActions.join(' · ');
    actionsEl.classList.remove('hidden');
  } else {
    actionsEl.classList.add('hidden');
  }

  const toggleBtn = $('sched-toggle-btn');
  if (schedState === 'ENABLED') {
    setPill($('sched-badge'), 'on-pill', 'Enabled');
    toggleBtn.className = 'toggle-btn pause-btn';
    toggleBtn.textContent = 'Pause Schedule';
    currentSchedulerAction = 'pause';
  } else if (schedState === 'PAUSED') {
    setPill($('sched-badge'), 'warn-pill', 'Paused');
    toggleBtn.className = 'toggle-btn resume-btn';
    toggleBtn.textContent = 'Start Schedule';
    currentSchedulerAction = 'resume';
  } else {
    setPill($('sched-badge'), 'off-pill', 'Unknown');
    toggleBtn.className = 'toggle-btn hidden';
    currentSchedulerAction = null;
  }
  $('sched-desc').textContent = formatCronSchedule(sched.schedule);

  if (tokenHealth.status === 'ok') {
    setPill($('tok-badge'), 'on-pill', 'Valid');
    $('tok-detail').textContent =
      `Access token refreshes in ${formatDurationSeconds(tokenHealth.expires_in_seconds)}`;
  } else {
    setPill($('tok-badge'), 'err-pill', 'Error');
    $('tok-detail').textContent = String(tokenHealth.error || 'Authorize Tesla account');
  }
}

function showAuthGate(message = '') {
  $('dashboard-main').classList.add('hidden');
  $('auth-gate').classList.remove('hidden');
  setPill($('overall-badge'), 'off-pill', 'Locked');
  $('freshness-label').textContent = 'Sign in required';
  const errEl = $('auth-error');
  if (message) {
    errEl.textContent = message;
    errEl.classList.remove('hidden');
  } else {
    errEl.classList.add('hidden');
  }
}

async function authenticate(token) {
  const resp = await fetch('/api/auth', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ token }),
  });
  return resp.ok;
}

async function loadStatus(forceRefresh = false) {
  const btn = $('refresh-btn');
  btn.disabled = true;
  try {
    const url = forceRefresh ? '/api/status?refresh=1' : '/api/status';
    const resp = await fetch(url, { headers: { Accept: 'application/json' } });
    if (resp.status === 401) {
      showAuthGate();
      return;
    }
    if (!resp.ok) {
      throw new Error(`API returned ${resp.status}`);
    }
    const snapshot = await resp.json();
    $('auth-gate').classList.add('hidden');
    $('dashboard-main').classList.remove('hidden');
    renderSnapshot(snapshot);
  } catch (err) {
    $('tesla-error').classList.remove('hidden');
    $('tesla-error').textContent = `Failed to load status: ${err.message}`;
  } finally {
    btn.disabled = false;
  }
}

$('refresh-btn').addEventListener('click', () => loadStatus(true));

$('sched-toggle-btn').addEventListener('click', async () => {
  if (!currentSchedulerAction) return;
  const btn = $('sched-toggle-btn');
  btn.disabled = true;
  try {
    const resp = await fetch(`/api/scheduler/${currentSchedulerAction}`, {
      method: 'POST',
      headers: { Accept: 'application/json' },
    });
    if (resp.status === 401) {
      showAuthGate();
      return;
    }
    if (!resp.ok) {
      const payload = await resp.json().catch(() => ({}));
      throw new Error(payload.error || `Request failed (${resp.status})`);
    }
    await loadStatus(true);
  } catch (err) {
    alert(`Failed to ${currentSchedulerAction} schedule: ${err.message}`);
  } finally {
    btn.disabled = false;
  }
});

$('auth-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const token = $('auth-token-input').value.trim();
  if (!token) return;
  const ok = await authenticate(token);
  if (ok) {
    $('auth-token-input').value = '';
    await loadStatus(false);
  } else {
    showAuthGate('Invalid access token.');
  }
});

async function init() {
  const params = new URLSearchParams(window.location.search);
  const queryToken = params.get('token');
  if (queryToken) {
    await authenticate(queryToken);
    params.delete('token');
    const clean = params.toString();
    const target = window.location.pathname + (clean ? `?${clean}` : '');
    window.history.replaceState({}, '', target);
  }
  await loadStatus(false);
}

init();
