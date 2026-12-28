// aiomoqt-relay dashboard: relay status, namespaces and tracks, scoped to a
// namespace, from dashboard-api's stream, or polled while it is unavailable.
// Uses Dash from common.js.
'use strict';

const {OTHER, $, el, svgEl, none, fmt} = Dash;
const PLAYER = '/g5-player/';
const PLAYER_DRAFT = '18';
const STATES = new Set(['live', 'idle', 'held', 'paused', 'ended']);
const TRACK_COLS = 8;
// Media track colors by name; other tracks take the remaining palette hues in order.
const NAMED = [[/^catalog$/i, '#d9532b'], [/audio/i, '#6fbff5'], [/video/i, '#a57be6']];
const REST = ['#199e70', '#c98500', '#d55181', '#008300', '#e66767'];
const ORDER = [...NAMED.map(([, c]) => c), ...REST];

// The selected namespace: from the URL hash, else the first one listed.
let scope = new URLSearchParams(location.hash.slice(1)).get('ns');
// Track id -> color; fixed once seen, so a track keeps it in every view.
const colors = new Map();
// The latest relay view; the relay's series and the scoped tracks with theirs
// ({t, tracks: {id: {subscribers, in_bps, out_bps}}}), 10 min of each.
let latest = null;
const hist = {t: []};
let rows = [];
let thist = {t: []};
const live = Dash.freshness();

function colorOf(id) {
  if (!colors.has(id)) {
    const name = id.split('\x1f').pop();
    const named = NAMED.find(([re]) => re.test(name));
    const used = [...colors.values()].filter((c) => REST.includes(c)).length;
    colors.set(id, named ? named[1] : (used < REST.length ? REST[used] : null));
  }
  return colors.get(id);
}

// `user`: picked on the page, so kept in the URL.
function setScope(ns, user = true) {
  if (ns === scope) return;
  scope = ns;
  if (user) history.replaceState(null, '', `#${new URLSearchParams({ns})}`);
  rows = [];
  thist = {t: []};
  if (latest) render();
  refresh();
  if (stream) openStream();
}

// -- header -------------------------------------------------------------------

function relayUrls(relay) {
  const host = location.hostname;
  return {wt: `https://${host}:${relay.port}/`,
          quic: `moqt://${host}:${relay.quic_port || relay.port}`};
}

const mib = (b) => b / 2 ** 20;

// FETCH totals from each new snapshot over the last WIN_S, for the cache gauge.
const WIN_S = 600;
const fetchWin = [];

function trackFetches(s) {
  const T = s.totals || {};
  const p = {t: s.generated, r: (s.relay || {}).started, n: T.fetches || 0,
             c: T.fetch_cache_bytes || 0, u: T.fetch_upstream_bytes || 0, k: 0};
  let last = fetchWin[fetchWin.length - 1];
  if (last && p.t === last.t) return;
  if (last && (p.r !== last.r || p.t < last.t)) fetchWin.length = 0;  // relay restarted
  last = fetchWin[fetchWin.length - 1];
  // Count rises: on older relays T.fetches sums open tracks only and falls when one ends.
  if (last) p.k = last.k + Math.max(0, p.n - last.n);
  fetchWin.push(p);
  while (fetchWin.length > 1 && p.t - fetchWin[0].t > WIN_S) fetchWin.shift();
}

// FETCH hit % of bytes, FETCH count and bytes from cache over the window when it saw a
// FETCH, with its span in minutes; otherwise since start, with min null.
function fetchWindow(T) {
  const a = fetchWin[0], b = fetchWin[fetchWin.length - 1];
  if (a && b.t - a.t >= 60) {
    const c = b.c - a.c, all = c + b.u - a.u, n = b.k - a.k;
    if (n > 0 || all > 0) {
      return {hit: all > 0 ? 100 * c / all : null, n, bytes: c, min: Math.round((b.t - a.t) / 60)};
    }
  }
  return {hit: none(T.cache_efficiency) ? null : 100 * T.cache_efficiency,
          n: T.fetches || 0, bytes: T.fetch_cache_bytes || 0, min: null};
}

// Cache held of its budget: GiB from 1 GiB, MiB below.
function cacheFill(held, budget) {
  const g = (b) => +(b / 2 ** 30).toFixed(2);
  return budget >= 2 ** 30 ? `${(held / 2 ** 30).toFixed(1)}/${g(budget)} GiB`
    : `${Math.round(mib(held))}/${Math.round(mib(budget))} MiB`;
}

// Cache budget: GiB from 1 GiB, MiB below.
const cacheSize = (b) => b >= 2 ** 30 ? `${+(b / 2 ** 30).toFixed(2)} GiB` : `${Math.round(mib(b))} MiB`;

const ago = (s) => s < 120 ? `${Math.round(s)} s` : `${Math.round(s / 60)} min`;

// Shallowest and deepest cache reach over watched video tracks, or null.
const videoReach = (r) => r ? `watched video reach ${ago(r[0])}–${ago(r[1])}` : null;

// The cache gauge's hover: FETCH hit over its span and since start, held of budget, video
// reach, per-track bound, evictions.
function cacheDetail(c, T, w, reach) {
  const track = none(c.track_bytes) ? `${fmt.num(c.groups)} groups / ${Math.round(mib(c.bytes))} MiB`
    : `${Math.round(mib(c.track_bytes))} MiB` + (none(c.floor_s) ? '' : `, newest ${c.floor_s} s kept`);
  const span = none(w.min) ? 'since start' : `last ${w.min} min`;
  const hit = !w.n && none(w.hit) ? 'no FETCH yet'
    : `${span}: ${fmt.plural(w.n, 'fetch', 'fetches')}, ${fmt.bytes(w.bytes)} from cache`
      + (none(w.hit) ? '' : `, ${Math.round(w.hit)}% of their bytes`);
  const since = none(w.min) || none(T.cache_efficiency) ? null
    : `since start: ${fmt.plural(T.fetches, 'fetch', 'fetches')}, ${Math.round(100 * T.cache_efficiency)}%`
      + ` from cache (${fmt.bytes(T.fetch_cache_bytes)}`
      + ` of ${fmt.bytes((T.fetch_cache_bytes || 0) + (T.fetch_upstream_bytes || 0))})`;
  return [hit, since,
          `${none(T.cache_bytes) ? '—' : cacheFill(T.cache_bytes, c.budget)} held;`
            + ' at the budget it drops the oldest group of the least recently used track',
          videoReach(reach), `per track ${track}`, fmt.plural(T.cache_evictions, 'eviction')]
    .filter(Boolean).join('\n');
}

function renderRelay(s, urls) {
  const r = s.relay, v = r.versions || {}, h = s.host || {};
  $('hostname').textContent = location.hostname;
  $('url-wt').textContent = urls.wt;
  $('url-quic').textContent = urls.quic;
  $('drafts').textContent = (r.drafts || []).join(', ');
  const badge = $('badge-version');
  badge.textContent = v.aiomoqt ? `v${v.aiomoqt}` : 'aiomoqt-relay';
  badge.title = [v.aiomoqt ? `aiomoqt ${v.aiomoqt}` : null,
                 none(r.workers) ? null : fmt.plural(r.workers, 'picoquic worker'),
                 none(r.fanout) ? null : `fanout ${r.fanout ? 'on' : 'off'}`,
                 none((r.cache || {}).budget) ? null : `${cacheSize(r.cache.budget)} cache`,
                 ...[['aiopquic', v.aiopquic], ['picoquic', v.picoquic], ['Python', v.python]]
                   .filter(([, x]) => x).map(([k, x]) => `${k} ${x}`)]
    .filter(Boolean).join(' · ');
  $('uptime').textContent = fmt.uptime(r.uptime_s)
    + (r.watchdog_s ? ` · watchdog ${r.watchdog_s}s` : '');
  $('date').textContent = fmt.date(s.generated);
  const hw = [h.cpu_model || h.arch, h.cores && `${h.cores} vCPU`,
              h.mem_total && `${(h.mem_total / 2 ** 30).toFixed(0)} GiB`].filter(Boolean);
  // Lines break only between items.
  const items = hw.flatMap((t, i) => [...(i ? [' · '] : []), el('span', {class: 'nw'}, t)]);
  $('hw').replaceChildren(...(items.length ? items : ['—']));
  $('os').textContent = h.os || '—';
}

// 270° sweep from lower left (225°) clockwise to lower right (-45°).
const G = {cx: 60, cy: 58, r: 42, tick: 52, from: 225, sweep: 270};

function polar(r, deg) {
  const a = deg * Math.PI / 180;
  return `${(G.cx + r * Math.cos(a)).toFixed(2)},${(G.cy - r * Math.sin(a)).toFixed(2)}`;
}

function arc(r, f0, f1) {
  const a0 = G.from - G.sweep * f0, a1 = G.from - G.sweep * f1;
  const large = G.sweep * (f1 - f0) > 180 ? 1 : 0;
  return `M${polar(r, a0)}A${r},${r} 0 ${large} 1 ${polar(r, a1)}`;
}

const level = (pct) => pct >= 90 ? 'high' : pct >= 75 ? 'warn-level' : 'ok';

// Amber and red past 75% and 90%; `plain`: no bands, always green.
function drawGauge(svg, pct, plain = false) {
  const lv = plain ? () => 'ok' : level;
  svg.replaceChildren(svgEl('path', {class: 'g-track', d: arc(G.r, 0, 1)}),
                      ...(plain ? [] : [
                        svgEl('path', {class: 'g-tick warn-level', d: arc(G.tick, 0.75, 0.9)}),
                        svgEl('path', {class: 'g-tick high', d: arc(G.tick, 0.9, 1)})]));
  const text = svgEl('text', {class: `g-value ${none(pct) ? '' : lv(pct)}`, x: G.cx,
                              y: G.cy + 8, 'text-anchor': 'middle', stroke: 'none'});
  text.textContent = none(pct) ? '—' : `${Math.round(pct)}%`;
  if (!none(pct)) {
    const f = Math.min(Math.max(pct, 0), 100) / 100;
    svg.append(svgEl('path', {class: `g-arc ${lv(pct)}`, d: arc(G.r, 0, Math.max(f, 0.004))}));
  }
  svg.append(text);
}

// Cache: share of FETCH bytes served from it; FETCH count and bytes on hover.
function renderGauges(s) {
  const h = s.host || {}, T = s.totals || {}, c = s.relay.cache;
  const pct = (used, total) => (none(used) || !total) ? null : 100 * used / total;
  drawGauge($('gauge-cpu'), h.cpu);
  drawGauge($('gauge-ram'), pct(h.mem_used, h.mem_total));
  drawGauge($('gauge-disk'), pct(h.disk_used, h.disk_total));
  const fig = $('fig-cache');
  fig.hidden = !c || none(c.budget);
  if (fig.hidden) return;
  trackFetches(s);
  const w = fetchWindow(T);
  drawGauge($('gauge-cache'), w.hit, true);
  fig.title = cacheDetail(c, T, w, s.track_summary.video_reach);
}

// -- tiles ----------------------------------------------------------------------

// `value`, `sub`: text, or an array of text and nodes.
function setTile(key, value, sub, title) {
  const t = document.querySelector(`.tile[data-key="${key}"]`);
  t.querySelector('.value').replaceChildren(...[].concat(value));
  t.querySelector('.sub').replaceChildren(...[].concat(sub || ''));
  if (title) t.title = title;
}

// In and out side by side, each above its sparkline key.
function setPair(key, rateIn, rateOut, title) {
  setTile(key, [el('span', {}, fmt.rate(rateIn)), el('span', {}, fmt.rate(rateOut))],
          [el('span', {}, el('i', {class: 'key-area s1'}), 'in'),
           el('span', {}, el('i', {class: 'key-area s0'}), 'out')], title);
}

// Bytes skipped over the 10-minute history.
function skipped(h) {
  const d = (h.shed_bytes || []).filter(v => !none(v));
  return d.length ? Math.max(d[d.length - 1] - d[0], 0) : 0;
}

// New drops per minute over the 10-minute history, oldest first; null without drops history.
function dropsPerMinute(h) {
  const t = h.t || [], d = h.drops;
  if (!d || !t.length) return null;
  const buckets = new Array(10).fill(0);
  for (let i = 1; i < t.length; i++) {
    if (none(d[i]) || none(d[i - 1])) continue;
    const k = 9 - Math.floor((t[t.length - 1] - t[i]) / 60);
    if (k >= 0) buckets[k] += Math.max(d[i] - d[i - 1], 0);
  }
  return buckets;
}

// A session mix's transports and drafts: "2 wt · 1 quic", "d18: 2, d22: 1".
const mixText = (m) => `${Object.entries(m.transports).map(([k, v]) => `${v} ${k}`).join(' · ')}`
  + `; by draft: ${Object.entries(m.drafts).map(([k, v]) => `d${k}: ${v}`).join(', ')}`;

function renderTiles(s) {
  const T = s.totals, pubs = s.sessions.pub, subs = s.sessions.sub, k = s.track_summary;
  const drops = dropsPerMinute(hist);
  const fabricNs = s.namespaces.filter((r) => r.fabric).length;
  const playable = s.namespaces.filter((r) => r.format && !r.fabric).length;
  const viaFabric = (n) => n ? `${fmt.num(n)} via moq-fabric` : '';
  setTile('publishers', fmt.num(T.publishers), 'publishing sessions',
          pubs.n ? mixText(pubs) : 'No publishing sessions');
  setTile('subscribers', fmt.num(T.subscribers),
          `${fmt.plural(T.subscriptions, 'subscription')} · peak ${fmt.num(T.subscribers_peak)}`,
          subs.n ? mixText(subs) : 'No subscribing sessions');
  setTile('namespaces', fmt.num(T.namespaces),
          [playable ? `${playable} playable` : '', viaFabric(fabricNs)].filter(Boolean).join(' · '),
          'Published here, and taken from other relays over moq-fabric');
  setTile('tracks', fmt.num(T.tracks), [`${fmt.num(k.live)} live`, viaFabric(k.fabric)].filter(Boolean).join(' · '));
  setTile('rtt', fmt.ms(T.rtt_p50_ms), `p99 ${fmt.ms(T.rtt_p99_ms)}`);
  const lag = T.loop_lag_ms || {};
  setTile('lag', fmt.ms(lag.p99), `p50 ${fmt.ms(lag.p50)} · send late ${fmt.ms(T.send_late_ms)}`,
          'Python loop lag; send late = how overdue the network thread\'s next wake was');
  setTile('loss', fmt.pct(T.loss_pct, 2),
          none(T.spurious_pct) ? 'delivery sessions' : `spurious ${fmt.pct(T.spurious_pct, 2)}`,
          'Packets lost toward viewers; spurious = declared lost, acknowledged later');
  setTile('drops', drops ? fmt.num(drops.reduce((a, b) => a + b, 0)) : '—',
          `${fmt.num(T.drops)} since start · ${fmt.bytes(skipped(hist))} skipped`,
          'Subscribers dropped, bars per minute; data skipped for viewers too far behind, 10 min');
  setPair('groups', T.groups_per_s, T.groups_out_per_s,
          'In = received from publishers; out = delivered to subscribers: each track\'s group rate times its subscribers');
  setPair('objects', T.objects_in_per_s, T.objects_out_per_s,
          'In = received from publishers; out = delivered to subscribers: each track\'s object rate times its subscribers');
  setTile('ingress', fmt.bps(T.ingress_bps), `media ${fmt.bps(T.media_in_bps)}`);
  setTile('egress', fmt.bps(T.egress_bps), `media ${fmt.bps(T.media_out_bps)}`);
  for (const tile of document.querySelectorAll('.tile[data-spark]')) {
    Dash.spark(tile, ...tile.dataset.spark.split(' ').map((key) => hist[key] || []));
  }
  Dash.bars(document.querySelector('.tile[data-key="drops"]'), drops || []);
}

// -- namespaces and scope -------------------------------------------------------

function fill(table, rows, cols, empty) {
  table.tBodies[0].replaceChildren(...(rows.length ? rows
    : [el('tr', {}, el('td', {colspan: cols, class: 'empty'}, empty))]));
}

const num = (v) => el('td', {class: 'n'}, v);

function playLink(ns, url) {
  const q = new URLSearchParams({url, ns, v: PLAYER_DRAFT});
  return el('a', {class: 'play', href: `${PLAYER}?${q}`, target: '_blank', rel: 'noopener',
                  title: 'Play in G5 Player'}, '▶');
}

// "[h3/wt draft-18]" from a transport and draft.
function via(transport, draft) {
  if (!transport) return '';
  return `[${transport === 'wt' ? 'h3/wt' : transport}${none(draft) ? '' : ` draft-${draft}`}]`;
}

// An origin such as "wt d18" as its transport and draft.
function viaOrigin(origin) {
  const m = /^(\S+) d(\d+)$/.exec(origin || '');
  return m ? via(m[1], m[2]) : (origin ? `[${origin}]` : '');
}

function originCell(r) {
  const label = viaOrigin(r.origin);
  return el('td', {}, label ? el('span', {class: 'via'}, label) : '—');
}

// The namespace, breakable after each "/" when the cell wraps.
function nsCode(ns) {
  const parts = ns.split('/');
  return el('code', {}, ...parts.flatMap((p, i) =>
    i < parts.length - 1 ? [`${p}/`, el('wbr', {})] : [p]));
}

// The fabric's namespaces as one line of totals; `more` after namespaces listed above it.
function fabricRow(rows, more) {
  const sum = (k) => rows.reduce((n, r) => n + (r[k] || 0), 0);
  return el('tr', {class: 'fold', title: 'Namespaces this relay takes from other relays over moq-fabric'},
    el('td', {}, `${fmt.num(rows.length)}${more ? ' more' : ''} via moq-fabric`), el('td', {}),
    num(fmt.num(sum('tracks'))), num(fmt.num(sum('subscribers'))), el('td', {}),
    inOut(sum('in_bps'), sum('out_bps')), el('td', {}));
}

function renderNamespaces(rows, fabricRows, wtUrl) {
  fill($('t-namespaces'), rows.map((r) => {
    const tr = el('tr', {class: `pick${r.namespace === scope ? ' selected' : ''}`, tabindex: '0',
                         title: `${fmt.bytes(r.bytes_out)} delivered`},
      el('td', {class: 'ns'}, nsCode(r.namespace)),
      originCell(r),
      num(fmt.num(r.tracks)), num(fmt.num(r.subscribers)), num(fmt.num(r.peak)),
      inOut(r.in_bps, r.out_bps),
      el('td', {class: 'n'}, r.format ? playLink(r.namespace, wtUrl) : ''));
    tr.dataset.ns = r.namespace;
    return tr;
  }).concat(fabricRows.length ? [fabricRow(fabricRows, rows.length > 0)] : []), 7, 'No namespaces.');
}

// -- tracks: charts and table ---------------------------------------------------

function seriesFor(tracks, field) {
  const series = [];
  let other = null;
  for (const r of tracks) {
    const hist = (thist.tracks || {})[r.id];
    if (!hist) continue;
    const color = colorOf(r.id);
    if (color) {
      series.push({name: r.name, values: hist[field], color});
    } else {
      other = other ? other.map((v, i) => (none(v) && none(hist[field][i]) ? null
        : (v || 0) + (hist[field][i] || 0))) : hist[field].slice();
    }
  }
  series.sort((a, b) => ORDER.indexOf(a.color) - ORDER.indexOf(b.color));
  if (other) series.push({name: 'Other', values: other, color: OTHER});
  return series;
}

function renderTrackCharts(tracks) {
  const t = thist.t;
  const subs = seriesFor(tracks, 'subscribers');
  const egress = seriesFor(tracks, 'out_bps');
  Dash.legend($('legend-subs'), subs);
  Dash.legend($('legend-egress'), egress);
  Dash.chart($('chart-subs'), t, subs,
             {labels: true, fmt: (v) => none(v) ? '—' : fmt.num(Math.round(v))});
  Dash.chart($('chart-egress'), t, egress, {labels: true, fmt: fmt.bps});
}

const inOut = (i, o) => el('td', {class: 'n', title: `in ${fmt.bps(i)} · out ${fmt.bps(o)}`},
  `${fmt.bpsShort(i)} / ${fmt.bpsShort(o)}`);

// Everything the row leaves out, for its hover text.
function trackDetail(r) {
  const now = Date.now() / 1000;
  const T = (latest && latest.totals) || {};
  const lines = [
    `${r.namespace} / ${r.name}`,
    `peak ${fmt.num(r.peak)} subscribers · ${fmt.bytes(r.bytes_out)} delivered · `
      + `${fmt.plural(r.fetches, 'fetch', 'fetches')} · ${fmt.plural(r.drops, 'drop')}`,
    `cache ${none(r.cache_seconds) ? '' : r.cache_seconds.toFixed(1) + ' s, '}`
      + `${fmt.num(r.cache_groups)} groups, ${fmt.bytes(r.cache_bytes)}`
      + (r.largest ? ` · largest ${r.largest[0]} · ${r.largest[1]}` : ''),
    ...(none(T.cache_budget) ? [] : [
      `relay cache ${fmt.bytes(T.cache_bytes)} of ${fmt.bytes(T.cache_budget)} · `
        + fmt.plural(T.cache_evictions, 'eviction')]),
    `from ${viaOrigin(r.origin) || '—'} · RTT up ${fmt.ms(r.rtt_up_ms)}, down p50 ${fmt.ms(r.rtt_down_ms)}`,
  ];
  const subs = r.subscriber_list || [];
  if (subs.length) {
    lines.push('subscribers:');
    for (const x of subs.slice(0, 12)) {
      lines.push(`  ${via(x.transport, x.draft) || '—'} · ${fmt.ms(x.rtt_ms)} · ${x.forward ? 'forwarding' : 'paused'}`
        + (none(x.since) ? '' : ` · ${fmt.duration(now - x.since)}`));
    }
    if (r.subscribers > 12) lines.push(`  … ${fmt.num(r.subscribers - 12)} more`);
  }
  return lines.join('\n');
}

// `format`: the namespace's MSF format, shown on its catalog track.
function trackRow(r, format) {
  const state = STATES.has(r.state) ? r.state : 'idle';
  const color = colorOf(r.id) || OTHER;
  const name = [el('code', {}, r.name)];
  if (format && r.name === 'catalog') name.push(el('span', {class: 'format'}, ` (${format})`));
  return el('tr', {title: trackDetail(r)},
    el('td', {}, el('i', {class: 'key-line', style: `background:${color}`}), ...name),
    num(fmt.num(r.subscribers)), num(fmt.num(r.peak)),
    num(fmt.rate(r.groups_per_s)), num(fmt.rate(r.objects_per_s)),
    inOut(r.in_bps, r.out_bps),
    num(fmt.ms(r.latency_ms)),
    el('td', {}, el('span', {class: `state state-${state}`}, state)));
}

function renderTracks(tracks, format, folded) {
  $('tracks-scope').textContent = scope || '';
  fill($('t-tracks'), tracks.map((r) => trackRow(r, format)), TRACK_COLS,
       scope !== null ? 'No tracks in this namespace.'
         : folded ? 'No namespaces published here.' : 'No namespaces.');
}

// -- page -----------------------------------------------------------------------

function render() {
  const s = latest;
  const urls = relayUrls(s.relay);
  renderRelay(s, urls);
  renderGauges(s);
  renderTiles(s);
  const here = s.namespaces.filter((r) => !r.fabric);
  renderNamespaces(here, s.namespaces.filter((r) => r.fabric), urls.wt);
  for (const r of rows) colorOf(r.id);
  renderTrackCharts(rows);
  renderTracks(rows, (here.find((r) => r.namespace === scope) || {}).format,
               s.namespaces.some((r) => r.fabric));
}

// -- data -----------------------------------------------------------------------

let stream = null;
let streamFailed = -Infinity;
// After the stream fails, polls for this long before trying it again.
const STREAM_RETRY_MS = 30000;

const lastT = (h) => (h.t.length ? h.t[h.t.length - 1] : 0);

// A relay view: the scope moves to the first namespace when its own is gone.
function accept(r) {
  live.answer(r.generated);
  latest = r;
  const here = r.namespaces.filter((n) => !n.fabric);
  if (!here.some((n) => n.namespace === scope)) setScope(here.length ? here[0].namespace : null, false);
}

// GETs what changed since the samples held: the first load, catching up after
// a gap, and polling while the stream is unavailable.
async function load() {
  try {
    const r = await Dash.get(`/api/relay?since=${lastT(hist)}`);
    Dash.merge(hist, r.history, true);
    accept(r);
    if (scope !== null) {
      const q = new URLSearchParams({ns: scope, limit: 500, since: lastT(thist)});
      const t = await Dash.get(`/api/tracks?${q}`);
      if (t.ns === scope) {
        rows = t.items;
        Dash.merge(thist, t.history, true);
      }
    }
    render();
  } catch (e) {
    console.debug('dashboard update failed', e);
    live.fail();
  }
}

let busy = false, again = false;
async function refresh() {
  if (busy) {
    again = true;
    return;
  }
  busy = true;
  try {
    do {
      again = false;
      await load();
    } while (again);
  } finally {
    busy = false;
  }
}

// A stream event: the relay view and the scoped tracks, each with its last few samples.
function onEvent(u) {
  let gap = !hist.t.length || !Dash.merge(hist, u.relay.history);
  accept(u.relay);
  const t = u.tracks;
  if (t && t.ns === scope) {
    rows = t.items;
    gap = !thist.t.length || !Dash.merge(thist, t.history) || gap;
  }
  render();
  // A gap stays until filled: the next event retries it.
  if (gap && !busy) refresh();
}

function openStream() {
  if (stream) stream.close();
  stream = null;
  if (!window.EventSource) return;
  const es = new EventSource(`/api/relay/stream${scope === null ? '' : `?${new URLSearchParams({ns: scope})}`}`);
  stream = es;
  es.onmessage = (ev) => { if (es === stream) onEvent(JSON.parse(ev.data)); };
  es.addEventListener('ping', () => { if (es === stream) live.answer(); });
  es.onerror = () => {
    if (es !== stream) return;
    live.fail();
    if (es.readyState === EventSource.CLOSED) {
      stream = null;
      streamFailed = performance.now();
    }
  };
}

function toast(target, text) {
  const t = $('toast');
  const box = target.getBoundingClientRect();
  t.textContent = text;
  t.style.left = `${Math.round(box.left)}px`;
  t.style.top = `${Math.round(box.bottom + 6)}px`;
  t.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { t.hidden = true; }, 1200);
}

function copyText(target) {
  const select = () => {
    const range = document.createRange();
    range.selectNodeContents(target);
    getSelection().removeAllRanges();
    getSelection().addRange(range);
    toast(target, 'Press ⌘C / Ctrl+C');
  };
  if (navigator.clipboard) {
    navigator.clipboard.writeText(target.textContent).then(() => toast(target, 'Copied'), select);
  } else {
    select();
  }
}

function activate(target) {
  const copy = target.closest('.copyable');
  if (copy) return copyText(copy);
  const pick = target.closest('tr.pick');
  if (pick && !target.closest('a')) setScope(pick.dataset.ns);
}

document.addEventListener('click', (ev) => activate(ev.target));
document.addEventListener('keydown', (ev) => {
  if ((ev.key === 'Enter' || ev.key === ' ') && ev.target.closest
      && ev.target.closest('.copyable, tr.pick')) {
    ev.preventDefault();
    activate(ev.target);
  }
});

let resizeTimer = null;
window.addEventListener('resize', () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => latest && render(), 150);
});

refresh().then(openStream);
setInterval(() => {
  if (stream || busy) return;
  refresh();
  if (performance.now() - streamFailed > STREAM_RETRY_MS) openStream();
}, 2000);
