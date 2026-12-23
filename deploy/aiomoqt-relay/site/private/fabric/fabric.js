// aiomoqt-relay moq-fabric: the relay's fabric node, its links, the relays and announcements it
// knows, the tracks it carries and its events, from the control socket via /private/moq-fabric.
// Names come from peers: text only, never HTML.
'use strict';

const {$, el, none, fmt} = Dash;
const REPORT = '/private/moq-fabric';
const EVENTS = '/private/moq-fabric/events';
const POLL_MS = 5000;
// Events held, and the most listed.
const KEEP = 1000;
const SHOWN = 300;
const STATE_ORDER = ['unreachable', 'withdrawing', 'live', 'local'];
const LINK_EVENTS = new Set(['start', 'stop', 'quic_up', 'connected', 'connect_error', 'closed',
                             'dial_failed', 'metric', 'peer_op', 'node', 'node_withdrawn']);

let report = null, failure = null, eventsFailure = null, updated = null, timer = null, busy = false;
// Event log state for the node that started at `start`; `coverNs`: the first event after the
// latest gap in what was read, before which a link's 'connected' may be missing.
let start = null, next = 0, events = [], lastSeq = 0, coverNs = null, dropped = 0;
// From events: session id -> wall clock (ns) of its 'connected', -> peer name; node id -> name.
const linkUp = new Map(), seen = new Map(), seenNodes = new Map();

function reset(startNs) {
  start = startNs;
  next = 0;
  events = [];
  lastSeq = 0;
  coverNs = null;
  dropped = 0;
  linkUp.clear();
  seen.clear();
  seenNodes.clear();
}

// -- formatting ---------------------------------------------------------------

const utc = (ns) => none(ns) ? '—' : new Date(ns / 1e6).toISOString().slice(0, 19).replace('T', ' ');
const addr = (host, port) => `${String(host).includes(':') ? `[${host}]` : host}:${port}`;
const pair = (a, b, f) => `${f(a)} / ${f(b)}`;
const num = (v) => el('td', {class: 'n'}, v);
const ago = (ns) => (Date.now() * 1e6 - ns) / 1e9;

function cell(content, attrs) {
  const td = el('td', attrs || {});
  td.append(...(Array.isArray(content) ? content : [content]));
  return td;
}

const chip = (text, kind) => el('span', {class: `state state-${kind}`}, text);

// Node and link (session) ids as names, from the report, else from events.
function namesOf(r) {
  const nodes = new Map(seenNodes);
  for (const c of r.closed_sessions || []) if (c.remote_node_id && c.contact) nodes.set(c.remote_node_id, c.contact);
  for (const n of r.nodes || []) if (n.contact) nodes.set(n.node_id, n.contact);
  for (const p of r.peers || []) if (p.remote_node_id && p.contact) nodes.set(p.remote_node_id, p.contact);
  const links = new Map(seen);
  for (const c of r.closed_sessions || []) links.set(c.session, c.contact || c.peer);
  for (const p of r.peers || []) {
    if (!none(p.session)) links.set(p.session, p.contact || addr(p.host, p.port));
  }
  nodes.set(r.node_id, `${r.label} (this relay)`);
  return {
    node: (id) => nodes.get(id) || id,
    link: (sid) => none(sid) ? '—' : `#${sid}${links.has(sid) ? ` ${links.get(sid)}` : ''}`,
  };
}

const trackText = (ns, name) => name ? `${ns} / ${name}` : ns;

// How long a live link has been up; a lower bound when its start left the event log.
function upFor(p) {
  if (p.status !== 'connected') return '—';
  const up = linkUp.get(p.session);
  if (!none(up)) return fmt.duration(ago(up));
  return none(coverNs) ? '—' : `> ${fmt.duration(ago(coverNs))}`;
}

// -- tables -------------------------------------------------------------------

function fill(id, rows, cols, emptyText) {
  const q = $('q').value.trim().toLowerCase();
  const shown = q ? rows.filter((tr) => tr.textContent.toLowerCase().includes(q)) : rows;
  $(id).tBodies[0].replaceChildren(...(shown.length ? shown
    : [el('tr', {}, el('td', {colspan: cols, class: 'empty'}, q && rows.length ? 'No match.' : emptyText))]));
}

function linkRows(r) {
  return (r.peers || []).map((p) => el('tr', {title: p.remote_node_id ? `node ${p.remote_node_id}` : ''},
    cell(p.contact || (p.identified ? '—' : 'not identified')),
    cell(el('code', {}, addr(p.host, p.port))),
    cell(p.origin),
    cell(chip(p.status, p.status === 'connected' ? 'live' : 'warn')),
    num(none(p.srtt_us) ? '—' : fmt.ms(p.srtt_us / 1000)),
    cell(p.alpn || '—'),
    num(upFor(p)),
    num(pair(p.tx_objects, p.rx_objects, fmt.num)),
    num(pair(p.tx_bytes, p.rx_bytes, fmt.bytes)),
    num(pair(p.tx_streams, p.rx_streams, fmt.num)),
    num(pair(p.subscribe_tracks, p.publishes, fmt.num)),
    num(pair(p.node_metric, p.remote_metric, fmt.num))));
}

function relayRows(r, names) {
  return (r.nodes || []).map((n) => el('tr', {},
    cell(n.contact || '—'), cell(el('code', {}, n.node_id)),
    cell(n.best_peer ? [`${names.link(n.best_session)} `, el('code', {}, n.best_peer)] : '—'),
    num(fmt.num(n.path_metric)), num(fmt.num(n.hops))));
}

function onFabric(r) {
  return (r.tracks || []).filter((t) => t.fabric !== 'none' || (t.served_to || []).length);
}

function trackRows(r, names) {
  return onFabric(r).map((t) => {
    const fed = t.fabric !== 'none';
    const to = (t.served_to || []).map((x) =>
      el('div', {}, `${names.link(x.session)} · ${fmt.plural(x.objects_sent, 'object')}`));
    return el('tr', {title: `hash ${t.fullname_hash}`},
      cell(el('code', {}, trackText(t.namespace, t.name))),
      cell(chip(fed ? t.fabric : 'served', fed && t.fabric === 'subscribed' ? 'live' : 'idle')),
      cell(fed ? names.link(t.feed_session) : '—'),
      cell(to.length ? to : '—'),
      num(fmt.num(t.local_viewers)), num(fmt.num(t.objects_in)));
  });
}

function announceState(a) {
  if (a.state === 'local') return chip('published here', 'idle');
  if (a.state === 'live') return chip('live', 'live');
  if (a.state === 'withdrawing') {
    return chip(none(a.grace_s) ? 'withdrawing' : `withdrawing, ${a.grace_s.toFixed(1)} s left`, 'warn');
  }
  return chip(a.state, a.state === 'unreachable' ? 'warn' : 'idle');
}

function announceRows(r, names) {
  const rank = (a) => {
    const i = STATE_ORDER.indexOf(a.state);
    return i < 0 ? STATE_ORDER.length : i;
  };
  return (r.announces || []).slice()
    .sort((a, b) => rank(a) - rank(b) || trackText(a.namespace, a.name).localeCompare(trackText(b.namespace, b.name)))
    .map((a) => el('tr', {title: `scope ${a.scope} · encoding ${a.encoding}`},
      cell(el('code', {}, trackText(a.namespace, a.name))), cell(a.kind), cell(names.node(a.source)),
      cell(announceState(a)),
      cell(a.learned_on.length ? a.learned_on.map(names.link).join(', ') : '—')));
}

function subscribeRows(r, names) {
  return (r.subscribes || []).map((s) => el('tr', {title: `hash ${s.fullname_hash} · scope ${s.scope}`},
    cell(el('code', {}, trackText(s.namespace, s.name))), cell(names.node(s.source)),
    cell(s.learned_on.length ? s.learned_on.map(names.link).join(', ') : '—')));
}

function closedRows(r) {
  return (r.closed_sessions || []).slice().sort((a, b) => (b.closed_unix_ns || 0) - (a.closed_unix_ns || 0))
    .map((c) => el('tr', {title: c.remote_node_id ? `node ${c.remote_node_id} · link #${c.session}` : `link #${c.session}`},
      cell(c.contact || '—'), cell(el('code', {}, c.peer || '—')), cell(c.origin),
      cell(utc(c.up_unix_ns)), cell(utc(c.closed_unix_ns)),
      num(none(c.closed_unix_ns) || none(c.up_unix_ns) ? '—'
        : fmt.duration((c.closed_unix_ns - c.up_unix_ns) / 1e9)),
      cell(c.reason || '—'),
      num(pair(c.tx_objects, c.rx_objects, fmt.num)), num(fmt.bytes(c.rx_bytes))));
}

// -- events -------------------------------------------------------------------

function groupOf(kind) {
  if (LINK_EVENTS.has(kind)) return 'link';
  if (/^announce/.test(kind)) return 'announce';
  if (/^(subscribe|sns|hop)/.test(kind)) return 'subscribe';
  return '';
}

function eventTrack(ev) {
  if (ev.track) return ev.track;
  if (Array.isArray(ev.ns)) return [...ev.ns, ...(ev.name ? [ev.name] : [])].join('/');
  return '';
}

function eventDetail(ev, names) {
  const parts = [];
  const track = eventTrack(ev);
  if (track) parts.push(track + (ev.namespace === true ? ' (namespace)' : ''));
  if (ev.source) parts.push(`from ${names.node(ev.source)}`);
  if (ev.kind === 'quic_up') parts.push(`${ev.origin} ${ev.alpn || ''}`.trim());
  if (ev.kind === 'connected' || ev.kind === 'node') {
    parts.push(`node ${ev.contact || ev.node} · ${ev.type} · metric ${ev.metric}`);
  }
  if (ev.kind === 'metric') parts.push(`metric ${ev.was} → ${ev.metric}`);
  if (ev.kind === 'peer_op') {
    parts.push(ev.op === 'metric' ? `metric ${ev.metric} for ${ev.peer}`
      : `${ev.op} ${ev.peer}${none(ev.metric) ? '' : ` (metric ${ev.metric})`}`);
  }
  if (Array.isArray(ev.nodes)) parts.push(`sns ${ev.sns} → ${ev.nodes.map(names.node).join(', ') || 'none'}`);
  if (!none(ev.code)) parts.push(`code ${ev.code}`);
  for (const k of ['error', 'note']) if (ev[k]) parts.push(ev[k]);
  return parts.join(' · ');
}

// Rows of the events held that pass the kind and text filters, newest first, at most SHOWN.
function eventRows(names) {
  const kind = $('kind').value;
  const q = $('q').value.trim().toLowerCase();
  const rows = [];
  // Newest first, building rows only until SHOWN match.
  for (let i = events.length - 1; i >= 0 && rows.length < SHOWN; i--) {
    const ev = events[i];
    if (kind && groupOf(ev.kind) !== kind) continue;
    const tr = el('tr', {title: JSON.stringify(ev)},
      num(ev.event_seq), cell(utc(ev.t_unix_ns)), cell(ev.kind),
      cell(!none(ev.session) ? names.link(ev.session) : (ev.peer || '—')),
      cell(eventDetail(ev, names), {class: 'detail'}));
    if (!q || tr.textContent.toLowerCase().includes(q)) rows.push(tr);
  }
  $('events-scope').textContent = `${fmt.num(rows.length)} shown, newest first`
    + (dropped ? ` · the relay no longer holds its first ${fmt.num(dropped)}` : '');
  return rows;
}

function addEvents(list) {
  for (const ev of list) {
    if (ev.event_seq !== lastSeq + 1) coverNs = ev.t_unix_ns;
    lastSeq = ev.event_seq;
    if (!none(ev.session)) {
      if (ev.kind === 'connected') linkUp.set(ev.session, ev.t_unix_ns);
      if (ev.remote_contact || ev.peer) seen.set(ev.session, ev.remote_contact || ev.peer);
    }
    if (ev.remote_node && ev.remote_contact) seenNodes.set(ev.remote_node, ev.remote_contact);
  }
  events.push(...list);
  if (events.length > KEEP) events = events.slice(-KEEP);
}

// Pages of events after `next` until caught up with `latest`. A fresh page starts at the
// latest KEEP, the most it holds, so a long-running relay costs one request, not one per 1000.
async function loadEvents(latest) {
  if (next === 0) next = Math.max(0, latest - KEEP);
  for (let i = 0; i < 20 && next < latest; i++) {
    const page = await getJSON(`${EVENTS}?since=${next}`);
    if (page.start_unix_ns !== start) return;
    dropped = page.dropped || 0;
    if (!page.events.length) break;
    addEvents(page.events);
    next = page.next;
  }
}

// -- page ---------------------------------------------------------------------

function setTile(key, value, sub, title) {
  const t = document.querySelector(`.tile[data-key="${key}"]`);
  t.querySelector('.value').textContent = value;
  t.querySelector('.sub').textContent = sub || '';
  t.title = title || sub || '';
}

function renderTiles(r, names) {
  const peers = r.peers || [], nodes = r.nodes || [], anns = r.announces || [];
  const subs = r.subscribes || [], tracks = onFabric(r);
  const count = (list, f) => list.filter(f).length;
  const by = (s) => count(anns, (a) => a.state === s);
  setTile('node', r.label, `${r.node_type} · metric ${fmt.num(r.metric)} · ${r.listen}`,
          `node ${r.node_id} · started ${utc(r.start_unix_ns)} UTC`);
  setTile('links', fmt.num(count(peers, (p) => p.status === 'connected')),
          `of ${fmt.num(peers.length)} · ${fmt.num((r.closed_sessions || []).length)} closed`);
  const direct = count(nodes, (n) => n.hops <= 1);
  setTile('relays', fmt.num(nodes.length),
          [`${fmt.num(direct)} direct`, nodes.length > direct ? `${fmt.num(nodes.length - direct)} further` : '']
            .filter(Boolean).join(' · '),
          nodes.map((n) => names.node(n.node_id)).join(', '));
  setTile('announces', fmt.num(anns.length),
          [`${fmt.num(by('local'))} here`, `${fmt.num(by('live'))} learned`,
           by('withdrawing') ? `${fmt.num(by('withdrawing'))} withdrawing` : '',
           by('unreachable') ? `${fmt.num(by('unreachable'))} unreachable` : ''].filter(Boolean).join(' · '));
  const mine = count(subs, (s) => s.source === r.node_id);
  setTile('subscribes', fmt.num(subs.length), `${fmt.num(mine)} here · ${fmt.num(subs.length - mine)} learned`);
  setTile('tracks', fmt.num(tracks.length),
          `${fmt.num(count(tracks, (t) => t.fabric !== 'none'))} in · `
            + `${fmt.num(count(tracks, (t) => (t.served_to || []).length))} out`);
}

function render() {
  const banner = $('unavailable');
  banner.hidden = failure === null && eventsFailure === null;
  banner.textContent = failure !== null ? `No fabric report: ${failure}.`
    : eventsFailure !== null ? `No fabric events: ${eventsFailure}.` : '';
  document.body.classList.toggle('stale', failure !== null && report !== null);
  if (!report) return;
  const r = report, names = namesOf(r);
  renderTiles(r, names);
  $('generated').textContent = `updated ${utc(updated * 1e6).slice(11)} UTC · node up `
    + `${fmt.duration(ago(r.start_unix_ns))} · ${fmt.plural(r.latest_event, 'event')}`;
  fill('t-links', linkRows(r), 12, 'No links.');
  fill('t-relays', relayRows(r, names), 5, 'No relays.');
  const tracks = trackRows(r, names);
  $('fabric-tracks-scope').textContent = `${fmt.num(tracks.length)} of ${fmt.plural((r.tracks || []).length, 'track')} here`;
  fill('t-fabric-tracks', tracks, 6, 'No tracks on the fabric.');
  fill('t-announces', announceRows(r, names), 5, 'No announcements.');
  fill('t-subscribes', subscribeRows(r, names), 3, 'No subscriptions.');
  fill('t-closed', closedRows(r), 9, 'No closed links.');
  fill('t-events', eventRows(names), 5, $('q').value.trim() && events.length ? 'No match.' : 'No events.');
}

async function getJSON(url) {
  const res = await fetch(url, {cache: 'no-store'});
  let body = null;
  try {
    body = await res.json();
  } catch (e) {
    body = null;
  }
  if (!res.ok) {
    throw new Error(body && body.error ? body.error
      : res.status >= 502 ? `the relay is not answering (HTTP ${res.status})` : `HTTP ${res.status}`);
  }
  return body;
}

async function tick() {
  if (busy) return;
  busy = true;
  timer = null;
  try {
    const r = await getJSON(REPORT);
    if (r.start_unix_ns !== start) reset(r.start_unix_ns);
    report = r;
    updated = Date.now();
    failure = null;
    // The report's tables show while the event log loads.
    if (!events.length) render();
    try {
      await loadEvents(r.latest_event);
      eventsFailure = null;
    } catch (e) {
      console.debug('fabric events failed', e);
      eventsFailure = e.message || String(e);
    }
  } catch (e) {
    console.debug('fabric report failed', e);
    failure = e.message || String(e);
  }
  busy = false;
  render();
  if (!document.hidden) timer = setTimeout(tick, POLL_MS);
}

document.addEventListener('visibilitychange', () => {
  if (!document.hidden && timer === null) tick();
});
$('q').addEventListener('input', render);
$('kind').addEventListener('change', render);
tick();
