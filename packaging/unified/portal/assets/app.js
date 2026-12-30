const API = '/api/v2/commander';
const root = document.getElementById('root');
let csrf = null;
let currentPage = 'Overview';
let refreshTimer = null;
let toast = null;
let lastSpeedResult = null;
let lastDiagnostic = null;

const pages = ['Overview', 'Interfaces', 'Tools', 'Speed', 'Spectrum', 'RADIUS', 'Reports', 'Health', 'Settings'];
function element(tag, props = {}, children = []) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key === 'className') node.className = value;
    else if (key === 'text') node.textContent = String(value);
    else if (key === 'onClick') node.addEventListener('click', value);
    else if (key === 'onSubmit') node.addEventListener('submit', value);
    else node.setAttribute(key, value);
  }
  for (const child of children) node.append(child);
  return node;
}
function status(text, kind = '') { return element('span', {className: `status ${kind}`, text}); }
function card(title, children = []) { return element('section', {className: 'card'}, [element('h2', {text: title}), ...children]); }
function row(key, value) { return element('div', {className: 'kv'}, [element('span', {text: key}), element('span', {text: value})]); }
function showError(message) { toast = message; renderPage(); }
function formatBytes(bytes) {
  if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(1)} GiB`;
  if (bytes >= 1024 ** 2) return `${(bytes / 1024 ** 2).toFixed(0)} MiB`;
  return `${bytes} B`;
}
async function api(path, method = 'GET', body = undefined) {
  const headers = {'Accept': 'application/json'};
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  if (csrf && method !== 'GET') headers['X-WC-CSRF'] = csrf;
  let response;
  try {
    response = await fetch(`${API}${path}`, {method, credentials: 'same-origin', headers,
      body: body === undefined ? undefined : JSON.stringify(body)});
  } catch { throw new Error('The sensor did not answer. Check its power and your network connection, then try again.'); }
  let value;
  try { value = await response.json(); } catch { value = {}; }
  if (!response.ok) throw new Error(typeof value.detail === 'string' ? value.detail : response.status === 422
    ? 'One of the values is not valid. Check them and try again.' : 'The sensor could not finish this. Wait a moment and try again.');
  return value;
}
function input(labelText, type, name, autocomplete) {
  const id = `field-${name}`;
  return [element('label', {for: id, text: labelText}), element('input', {id, name, type, autocomplete, required: 'required'})];
}
// Signing in and first setup are on the console's own page.
function signIn() { csrf = null; location.replace('/'); }
function showApp() {
  clearTimeout(refreshTimer);
  const side = element('aside', {className: 'sidebar'});
  side.append(element('div', {className: 'brand'}, [element('img', {src: '/assets/wc-logo.png', alt: ''}), element('span', {text: 'WLAN Commander'})]));
  const nav = element('nav', {className: 'nav', 'aria-label': 'Main navigation'});
  for (const name of pages) nav.append(element('button', {className: name === currentPage ? 'active' : '', text: name, onClick: () => {currentPage = name; toast = null; showApp();}}));
  side.append(nav);
  side.append(element('div', {className: 'sidebar-foot'}, [element('span', {text: 'Local device console'}), element('button', {className: 'secondary', text: 'Sign out', onClick: async () => {
    try { await api('/auth/session', 'DELETE'); } finally { signIn(); }
  }})]));
  const main = element('main', {className: 'main'});
  main.append(element('header', {className: 'top'}, [element('div', {}, [element('h1', {text: currentPage}), element('p', {className: 'muted'}, [element('a', {href: '/', text: 'Previous console · go to the current one →'})])]), status('Connected') ]));
  if (toast) main.append(element('div', {className: 'error', text: toast}));
  root.replaceChildren(element('div', {className: 'shell'}, [side, main]));
  renderPage();
}
async function renderPage() {
  const main = document.querySelector('.main');
  if (!main) return;
  for (const node of [...main.children].slice(1)) node.remove();
  if (toast) main.append(element('div', {className: 'error', text: toast}));
  try {
    if (currentPage === 'Overview') await overview(main);
    else if (currentPage === 'Interfaces') await interfaces(main);
    else if (currentPage === 'Tools') await tools(main);
    else if (currentPage === 'Speed') await speed(main);
    else if (currentPage === 'Spectrum') await spectrum(main);
    else if (currentPage === 'RADIUS') await radius(main);
    else if (currentPage === 'Reports') await reports(main);
    else if (currentPage === 'Health') await health(main);
    else if (currentPage === 'Settings') await settings(main);
    else main.append(element('div', {className: 'empty', text: `${currentPage} is not available in this build.`}));
  } catch (error) {
    if (error.message === 'Sign in required') { signIn(); return; }
    main.append(element('div', {className: 'error', text: error.message}));
  }
  clearTimeout(refreshTimer);
  if (['Overview', 'Health', 'Tools', 'Speed'].includes(currentPage)) refreshTimer = setTimeout(renderPage, 10000);
}
async function overview(main) {
  const [cap, state, mode] = await Promise.all([api('/capabilities'), api('/health'), api('/mode')]);
  const board = card('Device', [element('div', {className: 'metric', text: cap.board}), row('Image', state.release.WC_VERSION || 'Unknown'), row('Kernel', state.release.WC_KERNEL || 'Unknown'), row('Board profile', cap.profile_verified ? 'Verified' : 'Needs attention')]);
  const radios = card('Radio interfaces', [element('div', {className: 'metric', text: cap.radios.length}), ...cap.radios.map(r => row(r.resource, r.interfaces.join(', ') || 'No interface'))]);
  const storage = card('Storage & thermal', [element('div', {className: 'metric', text: formatBytes(state.disk.free)}), element('p', {className: 'muted', text: `Free of ${formatBytes(state.disk.total)} on /data`}), ...Object.entries(state.temperatures_c).map(([key, value]) => row(key, `${value.toFixed(1)} °C`))]);
  const current = card('Current operation', [row('Mode', mode.mode || mode.current || 'Unknown'), row('Active jobs', String(cap.jobs.length)), ...cap.jobs.map(job => row(job.owner, job.resources.join(', ')))]);
  main.append(element('div', {className: 'grid'}, [board, radios, storage, current]));
  const section = element('section', {className: 'section'}, [element('h2', {text: 'Tool availability'})]);
  section.append(element('div', {className: 'grid'}, cap.tools.map(tool => card(tool.label, [status(tool.available ? 'Ready' : 'Unavailable', tool.available ? '' : 'warn'), element('p', {className: 'muted', text: tool.reason || `${tool.free_radios.length} radio(s) ready`})]))));
  main.append(section);
}
async function interfaces(main) {
  const [cap, mode] = await Promise.all([api('/capabilities'), api('/mode')]);
  main.append(card('Operating mode', [row('Current', mode.mode || mode.current || 'Unknown'), element('p', {className: 'muted', text: 'Changing mode may interrupt an active network or capture session.'})]));
  const radioCards = cap.radios.map(radio => card(radio.resource, [row('Interfaces', radio.interfaces.join(', ') || 'None'), row('Verified', radio.verified ? 'Yes' : 'No'), row('Modes', radio.modes.join(', ') || 'None'), row('Channels', String(radio.frequencies.length))]));
  main.append(element('section', {className: 'section'}, [element('h2', {text: 'Detected radios'}), element('div', {className: 'grid'}, radioCards)]));
}
async function tools(main) {
  const cap = await api('/capabilities');
  const panel = card('Managed Wi-Fi tools', [element('p', {className: 'muted', text: 'The device reserves the selected radio while a tool runs. Other clients see the same busy state.'})]);
  for (const tool of cap.tools) {
    const description = element('div', {}, [element('strong', {text: tool.label}), element('small', {text: tool.reason || `Available: ${tool.free_radios.join(', ')}`})]);
    const form = element('form', {className: 'form-grid', onSubmit: async event => {
      event.preventDefault();
      const data = new FormData(form);
      try { await api(`/tools/${tool.id}/start`, 'POST', {interface: data.get('interface'), frequency: data.get('frequency') ? Number(data.get('frequency')) : null}); toast = null; renderPage(); }
      catch (error) { showError(error.message); }
    }});
    const select = element('select', {name: 'interface', 'aria-label': `${tool.label} interface`});
    for (const radio of cap.radios.filter(r => tool.radios.includes(r.resource))) for (const iface of radio.interfaces) select.append(element('option', {value: iface, text: iface}));
    form.append(select);
    if (tool.id === 'profiler') form.append(element('input', {name: 'frequency', type: 'number', min: '2000', max: '7200', placeholder: 'Frequency MHz', required: 'required', 'aria-label': 'Frequency in MHz'}));
    const actions = element('div', {className: 'actions'}, [element('button', {className: 'primary', type: 'submit', text: 'Start', ...(tool.available ? {} : {disabled: 'disabled'})}), element('button', {className: 'secondary', type: 'button', text: 'Stop', onClick: async () => {
      try { await api(`/tools/${tool.id}/stop`, 'POST'); toast = null; renderPage(); } catch (error) { showError(error.message); }
    }})]);
    form.append(actions);
    panel.append(element('div', {className: 'tool-row'}, [description, form]));
  }
  main.append(panel);
  const diagnostics = card('Network diagnostics', [element('p', {className: 'muted', text: 'Run a bounded check from this sensor. Results stay in this browser session.'})]);
  const check = element('form', {onSubmit: async event => {
    event.preventDefault();
    const data = new FormData(check);
    try { lastDiagnostic = await api('/diagnostics/run', 'POST', {kind: data.get('kind'), target: data.get('target')}); toast = null; renderPage(); }
    catch (error) { showError(error.message); }
  }});
  const kind = element('select', {name: 'kind', 'aria-label': 'Diagnostic'});
  for (const [id, name] of [['ping', 'Ping'], ['trace', 'Traceroute'], ['dns', 'DNS lookup']]) kind.append(element('option', {value: id, text: name}));
  check.append(kind, element('input', {name: 'target', placeholder: 'Hostname or IP address', required: 'required', 'aria-label': 'Target hostname or IP'}),
    element('button', {className: 'primary', type: 'submit', text: 'Run check'}));
  diagnostics.append(check);
  if (lastDiagnostic) diagnostics.append(element('pre', {className: 'diagnostic-output', text: lastDiagnostic.output || 'No output'}));
  main.append(diagnostics);
}
async function browserSpeedTest(button) {
  button.disabled = true;
  button.textContent = 'Measuring…';
  try {
    const downStart = performance.now();
    const downResponse = await fetch(`${API}/speed/download?t=${Date.now()}`, {credentials: 'same-origin', cache: 'no-store'});
    if (!downResponse.ok) throw new Error('The download test stopped. Try again.');
    const download = await downResponse.arrayBuffer();
    const downSeconds = (performance.now() - downStart) / 1000;
    const upload = new Uint8Array(8 * 1024 * 1024);
    const upStart = performance.now();
    const upResponse = await fetch(`${API}/speed/upload`, {method: 'POST', credentials: 'same-origin',
      headers: {'X-WC-CSRF': csrf, 'Content-Type': 'application/octet-stream'}, body: upload});
    if (!upResponse.ok) throw new Error('The upload test stopped. Try again.');
    const uploaded = await upResponse.json();
    const upSeconds = (performance.now() - upStart) / 1000;
    lastSpeedResult = {download: (download.byteLength * 8 / downSeconds / 1e6).toFixed(1),
      upload: (uploaded.bytes_received * 8 / upSeconds / 1e6).toFixed(1)};
    await api('/reports/speed', 'POST', {download_mbps: Number(lastSpeedResult.download),
      upload_mbps: Number(lastSpeedResult.upload)});
    toast = null;
  } catch (error) { toast = error.message; }
  renderPage();
}
async function speed(main) {
  const [servers, interfaces] = await Promise.all([api('/servers'), api('/servers/interfaces')]);
  const browser = card('Browser LAN test', [element('p', {className: 'muted', text: 'Measure this browser’s connection to the sensor using a 16 MiB download and 8 MiB upload.'})]);
  if (lastSpeedResult) browser.append(row('Download', `${lastSpeedResult.download} Mbps`), row('Upload', `${lastSpeedResult.upload} Mbps`));
  browser.append(element('button', {className: 'primary', text: 'Run browser test', onClick: event => browserSpeedTest(event.currentTarget)}));
  main.append(browser);
  const area = element('section', {className: 'section'}, [element('h2', {text: 'LAN test servers'})]);
  const grid = element('div', {className: 'grid'});
  for (const server of servers) {
    const panel = card(server.id === 'iperf3' ? 'iPerf3' : 'xfr', [status(server.active ? 'Running' : server.installed ? 'Stopped' : 'Unavailable', server.installed ? '' : 'warn'), row('Port', String(server.port)), element('p', {className: 'muted', text: 'Manual starts stop after 15 minutes. Autostart keeps this server available after boot.'})]);
    const selector = element('select', {'aria-label': `${server.id} network interface`});
    for (const item of interfaces) selector.append(element('option', {value: item.interface, text: `${item.interface} · ${item.address}`}));
    if (server.interface) selector.value = server.interface;
    const actions = element('div', {className: 'actions'}, [
      element('button', {className: 'primary', text: 'Start', ...(server.installed && !server.active && interfaces.length ? {} : {disabled: 'disabled'}), onClick: async () => {
        try { await api(`/servers/${server.id}/start`, 'POST', {interface: selector.value}); toast = null; renderPage(); }
        catch (error) { showError(error.message); }
      }}),
      element('button', {className: 'secondary', text: 'Stop', ...(server.active ? {} : {disabled: 'disabled'}), onClick: async () => {
        try { await api(`/servers/${server.id}/stop`, 'POST'); toast = null; renderPage(); }
        catch (error) { showError(error.message); }
      }}),
      element('button', {className: 'secondary', text: server.autostart ? 'Disable autostart' : 'Enable autostart', ...(interfaces.length ? {} : {disabled: 'disabled'}), onClick: async () => {
        try { await api(`/servers/${server.id}/autostart`, 'PUT', {enabled: !server.autostart, interface: selector.value}); toast = null; renderPage(); }
        catch (error) { showError(error.message); }
      }})
    ]);
    panel.append(selector, actions); grid.append(panel);
  }
  area.append(grid); main.append(area);
}
async function reports(main) {
  const items = await api('/reports');
  if (!items.length) return main.append(element('div', {className: 'empty', text: 'No saved reports yet. Run a browser LAN test from Speed to create one.'}));
  const grid = element('div', {className: 'grid'});
  for (const item of items) {
    const panel = card('Browser LAN speed', [row('When', new Date(item.created_at).toLocaleString()),
      row('Download', `${item.download_mbps} Mbps`), row('Upload', `${item.upload_mbps} Mbps`)]);
    panel.append(element('button', {className: 'danger', text: 'Delete report', onClick: async () => {
      if (!window.confirm('Delete this speed report?')) return;
      try { await api(`/reports/${encodeURIComponent(item.id)}`, 'DELETE'); toast = null; renderPage(); }
      catch (error) { showError(error.message); }
    }}));
    grid.append(panel);
  }
  main.append(grid);
}
async function spectrum(main) {
  main.append(card('Spectrum', [element('p', {className: 'muted', text: 'Live spectrum is in the current console.'}),
    element('a', {href: '/#/spectrum', text: 'Open Spectrum →'})]));
}
async function radius(main) {
  const engines = await api('/radius');
  if (engines.conflict) main.append(element('div', {className: 'error', text: 'Both RADIUS engines are running. Stop one before using RADIUS on this sensor.'}));
  function control(engine, label) {
    const active = engines[engine].active;
    const button = element('button', {type: 'button', text: active ? `Stop ${label}` : `Use ${label}`,
      onClick: async () => {
        button.disabled = true;
        try {
          await api('/radius/run', 'POST', {enabled: !active, engine});
          renderPage();
        } catch (error) { showError(error.message); }
      }});
    button.disabled = !engines[engine].installed || (!active && engines.conflict);
    return button;
  }
  main.append(element('div', {className: 'grid'}, [
    card('CfreeRADIUS', [status(engines.cfreeradius.active ? 'Running' : engines.cfreeradius.installed ? 'Stopped' : 'Not installed', engines.cfreeradius.active ? '' : 'warn'),
      row('Selected engine', engines.selected === 'freeradius' ? 'FreeRADIUS' : engines.selected === 'cfreeradius' ? 'CfreeRADIUS' : 'Unknown'),
      row('Start after reboot', engines.autostart ? 'Enabled' : 'Disabled'),
      control('cfreeradius', 'CfreeRADIUS'),
      element('p', {className: 'muted', text: 'No NAS clients or user accounts are enabled by default. Configure them before serving a network.'})]),
    card('FreeRADIUS', [status(engines.freeradius.active ? 'Running' : engines.freeradius.installed ? 'Installed, stopped' : 'Not installed', engines.freeradius.active ? '' : 'warn'),
      control('freeradius', 'FreeRADIUS'),
      element('p', {className: 'muted', text: 'Fallback engine. Commander validates its persistent configuration before switching.'})])
  ]));
}
async function health(main) {
  const state = await api('/health');
  main.append(element('div', {className: 'grid'}, [card('Release', Object.entries(state.release).map(([key, value]) => row(key, value))), card('Storage', [row('Total', formatBytes(state.disk.total)), row('Free', formatBytes(state.disk.free))]), card('Thermal', Object.entries(state.temperatures_c).map(([key, value]) => row(key, `${value.toFixed(1)} °C`)))]));
  if (state.thermal_monitor) {
    const monitor = state.thermal_monitor;
    main.append(element('section', {className: 'section'}, [element('h2', {text: 'Thermal monitor'}),
      card('Live board telemetry', [status(monitor.stale ? 'Stale' : 'Live', monitor.stale ? 'warn' : ''),
        row('CPU use', monitor.cpu_usage_percent == null ? 'Unavailable' : `${monitor.cpu_usage_percent}%`),
        ...monitor.sensors.map(sensor => row(sensor.label, sensor.temperature_mc == null ? 'Unavailable' : `${(sensor.temperature_mc / 1000).toFixed(1)} °C`)),
        ...monitor.cooling_devices.filter(c => c.current_state != null).map(c => row(`${c.label} cooling`, `${c.current_state} / ${c.max_state}`))]) ]));
  }
}
async function settings(main) {
  const panel = card('Device account', [element('p', {className: 'muted', text: 'Changing this password also changes SSH login. All website and app API sessions end when it changes.'})]);
  const form = element('form', {onSubmit: async event => {
    event.preventDefault();
    const data = new FormData(form);
    if (data.get('new_password') !== data.get('confirm')) { showError('New passwords do not match.'); return; }
    try { await api('/auth/password', 'POST', {current_password: data.get('current_password'), new_password: data.get('new_password')}); signIn(); }
    catch (error) { showError(error.message); }
  }});
  form.append(...input('Current password', 'password', 'current_password', 'current-password'), ...input('New password (8+ characters)', 'password', 'new_password', 'new-password'), ...input('Confirm new password', 'password', 'confirm', 'new-password'), element('button', {className: 'primary', type: 'submit', text: 'Change password'}));
  panel.append(element('p', {className: 'muted', text: 'Use 12 or more characters when you can.'}));
  panel.append(form); main.append(panel);
  main.append(card('Setup guide', [element('a', {href: '/guide/usb-setup', text: 'Set up a sensor over USB'})]));
}
async function start() {
  try {
    const setup = await api('/setup/state');
    if (setup.setup_required) return signIn();
    const state = await api('/auth/session');
    csrf = state.csrf;
    showApp();
  } catch { signIn(); }
}
start();
