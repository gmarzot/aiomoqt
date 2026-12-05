// The relay's runtime switches: GET /private/<name> reads one, POST toggles it.
'use strict';

(() => {
  const SWITCHES = {
    debug: {url: '/private/debug', label: 'Debug logging'},
    fanout: {url: '/private/fanout', label: 'Fanout'},
  };

  async function call(name, method) {
    // The custom header keeps cross-site forms from toggling it.
    const headers = method === 'POST' ? {'X-Relay-Control': '1'} : {};
    const res = await fetch(SWITCHES[name].url, {method, headers, cache: 'no-store'});
    const body = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(body.error || String(res.status));
    return body[name] === true;
  }

  function mount(root, name) {
    const {label: what} = SWITCHES[name];
    const label = document.createElement('span');
    const button = document.createElement('button');
    button.type = 'button';
    root.replaceChildren(label, button);
    let on = null;
    const show = (value) => {
      on = value;
      label.textContent = `${what}: ${on ? 'on' : 'off'}`;
      button.textContent = on ? 'Turn off' : 'Turn on';
      root.classList.toggle('on', on);
      button.disabled = false;
    };
    const unavailable = (err) => {
      on = null;
      // The relay's reason (409), else the bare status: unavailable.
      const why = err && err.message && !/^\d+$/.test(err.message) ? err.message : '';
      label.textContent = `${what}: ${why || 'unavailable'}`;
      button.textContent = 'Retry';
      root.classList.remove('on');
      button.disabled = false;
    };
    button.addEventListener('click', () => {
      button.disabled = true;
      call(name, on === null ? 'GET' : 'POST').then(show, unavailable);
    });
    call(name, 'GET').then(show, unavailable);
  }

  for (const root of document.querySelectorAll('[data-relay-switch]')) {
    if (SWITCHES[root.dataset.relaySwitch]) mount(root, root.dataset.relaySwitch);
  }
})();
