// The relay's runtime switches: GET /private/<name> reads one, POST {"<name>": bool} sets it.
// And its drain: POST /private/drain starts it, DELETE cancels it.
'use strict';

(() => {
  const SWITCHES = {
    debug: {url: '/private/debug', label: 'Debug logging'},
    fanout: {url: '/private/fanout', label: 'Fanout'},
  };

  async function call(name, method, want) {
    // The custom header keeps cross-site forms from setting it.
    const post = method === 'POST';
    const res = await fetch(SWITCHES[name].url, {
      method, cache: 'no-store',
      headers: post ? {'X-Relay-Control': '1', 'Content-Type': 'application/json'} : {},
      body: post ? JSON.stringify({[name]: want}) : undefined,
    });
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
      call(name, on === null ? 'GET' : 'POST', !on).then(show, unavailable);
    });
    call(name, 'GET').then(show, unavailable);
  }

  async function drain(method, body) {
    const res = await fetch('/private/drain', {
      method, cache: 'no-store',
      headers: method === 'GET' ? {} : {'X-Relay-Control': '1'},
      body: body && JSON.stringify(body),
    });
    const got = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(got.error || `unavailable (${res.status})`);
    return got;
  }

  const clients = (n) => `${n} client${n === 1 ? '' : 's'}`;

  function mountDrain(root) {
    const el = (tag, props) => Object.assign(document.createElement(tag), props);
    const label = el('span', {});
    const button = el('button', {type: 'button'});
    const form = el('form', {className: 'drain-form', hidden: true});
    const uri = el('input', {type: 'text', size: 34, spellcheck: false, autocomplete: 'off',
      placeholder: 'moqt://other-relay:4433/'});
    const secs = el('input', {type: 'number', min: 1, max: 86400, value: 30, required: true});
    const note = el('p', {className: 'drain-note'});
    const warn = el('p', {className: 'drain-note drain-warn'});
    const go = el('button', {type: 'submit', className: 'drain-go'});
    const back = el('button', {type: 'button', textContent: 'Back'});
    const named = (text, input) => {
      const l = el('label', {textContent: text + ' '});
      l.append(input);
      return l;
    };
    form.append(named('Drain: send clients to', uri), named('within (s)', secs), go, back, note, warn);
    root.replaceChildren(label, button, form);

    let state = null;
    let timer = 0;
    let asked = 0;
    // Only the newest request's answer counts: a slow poll may come last.
    const ask = (method, body, bad) => {
      const mine = asked += 1;
      clearTimeout(timer);
      return drain(method, body).then(
        (got) => { if (mine === asked) show(got); },
        (err) => { if (mine === asked) bad(err); });
    };
    const explain = () => {
      const to = uri.value.trim();
      go.textContent = to ? 'Move all clients now' : 'Disconnect all clients now';
      note.textContent = to
        ? `Every publisher and viewer is told to go to ${to}. New clients are sent there too, until you cancel.`
        : 'No relay to go to: every publisher and viewer is told to leave and cannot come back until you cancel. Streams stop.';
      warn.textContent = to
        ? 'Must be a relay that carries the same streams.'
        : 'Publishers on this relay leave too. Viewers may have to reload the page, even if you cancel.';
    };
    const open = (yes) => {
      form.hidden = !yes;
      button.hidden = label.hidden = yes;
      if (yes) { explain(); uri.focus(); }
    };
    const show = (got) => {
      state = got.state;
      const on = state !== 'accepting';
      const where = got.destination ? `new clients go to ${got.destination}` : 'new clients are refused';
      label.textContent = !on ? 'Drain: off'
        : state === 'draining'
          ? `Draining: ${clients(got.sessions)} left, ${Math.ceil(got.remaining_ms / 1000)} s; ${where}`
          : `Drained: ${where}`;
      button.textContent = on ? 'Cancel drain' : 'Drain…';
      button.disabled = false;
      root.classList.toggle('on', on);
      if (on) open(false);
      clearTimeout(timer);
      if (on) timer = setTimeout(read, state === 'draining' ? 1000 : 5000);
    };
    const failed = (err) => {
      state = null;
      clearTimeout(timer);
      label.textContent = `Drain: ${(err && err.message) || 'unavailable'}`;
      button.textContent = 'Retry';
      button.disabled = false;
      root.classList.remove('on');
      open(false);
    };
    const read = () => ask('GET', undefined, failed);
    button.addEventListener('click', () => {
      if (state === 'accepting') { open(true); return; }
      button.disabled = true;
      if (state === null) read(); else ask('DELETE', undefined, failed);
    });
    back.addEventListener('click', () => open(false));
    uri.addEventListener('input', explain);
    form.addEventListener('submit', (ev) => {
      ev.preventDefault();
      go.disabled = true;
      ask('POST', {destination: uri.value.trim(), timeout_ms: Math.round(secs.value * 1000)},
        (err) => { note.textContent = `Not started: ${err.message}`; })
        .finally(() => { go.disabled = false; });
    });
    read();
  }

  for (const root of document.querySelectorAll('[data-relay-drain]')) mountDrain(root);

  for (const root of document.querySelectorAll('[data-relay-switch]')) {
    if (SWITCHES[root.dataset.relaySwitch]) mount(root, root.dataset.relaySwitch);
  }
})();
