// aiomoqt-relay clients: IPs, what they publish and subscribe, from /stats/peers.json.
// Names come from clients: text only, never HTML.
'use strict';

const {$, el, svgEl, none, fmt, niceMax, SERIES} = Dash;
let report = null;

const when = (t) => none(t) ? '—' : new Date(t * 1000).toISOString().slice(0, 16).replace('T', ' ');
const dayLabel = (t) => new Date(t * 1000).toLocaleDateString('en-US',
  {month: 'short', day: 'numeric', timeZone: 'UTC'});
const dayEpoch = (d) => Date.parse(`${d}T00:00:00Z`) / 1000;

const SHOWN = 3;
const TOP_SHOWN = 15;
// Rows drawn per table until "show all"; the filter still searches every row.
const ROWS_SHOWN = 200;
const showAll = new Set();

// The first SHOWN namespaces, the rest of the sample behind a toggle.
function nsList(side) {
  if (!side || !side.n) return '—';
  const line = (s) => el('div', {title: `${s.tracks} track(s) · last ${when(s.last)}`},
    el('code', {}, s.namespace));
  const out = side.sample.slice(0, SHOWN).map(line);
  const rest = side.sample.slice(SHOWN).map(line);
  const unlisted = side.n - side.sample.length;
  if (unlisted > 0) rest.push(el('div', {}, `${unlisted} more not listed`));
  if (rest.length) out.push(el('details', {}, el('summary', {}, `+${side.n - SHOWN} more`), ...rest));
  return out;
}

function fill(id, rows, cols, emptyText) {
  const body = $(id).tBodies[0];
  body.replaceChildren(...(rows.length ? rows
    : [el('tr', {}, el('td', {colspan: cols, class: 'empty'}, emptyText))]));
}

// Draws the first ROWS_SHOWN of `items`, then a row offering the rest.
function fillCapped(id, items, cols, toRow, emptyText) {
  const n = showAll.has(id) ? items.length : Math.min(items.length, ROWS_SHOWN);
  const rows = items.slice(0, n).map(toRow);
  if (n < items.length) {
    const more = el('button', {type: 'button'}, `show all ${fmt.num(items.length)}`);
    more.addEventListener('click', () => { showAll.add(id); renderTables(); });
    rows.push(el('tr', {}, el('td', {colspan: cols, class: 'empty more'},
      `Showing ${fmt.num(n)} of ${fmt.num(items.length)}. Filter to narrow, or `, more)));
  }
  fill(id, rows, cols, emptyText);
}

function cell(content, attrs) {
  const td = el('td', attrs || {});
  td.append(...(Array.isArray(content) ? content : [content]));
  return td;
}

const localTag = () => el('span', {class: 'tag'}, 'local');

// The private pages' CSP refuses style attributes; colors and widths go through CSSOM.
function styled(e, props) {
  Object.assign(e.style, props);
  return e;
}

function legend(container, series, kind) {
  container.replaceChildren(...series.map((s) => el('span', {class: 'key'},
    styled(el('i', {class: `key-${kind}`}), {background: s.color}), s.name)));
}

// -- charts -----------------------------------------------------------------

// A bar with its top corners rounded, anchored to the baseline.
function barPath(x, y, w, h, r) {
  r = Math.max(0, Math.min(r, w / 2, h));
  return `M${x},${y + h}V${y + r}Q${x},${y} ${x + r},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + h}Z`;
}

function axisY(svg, pad, w, y, max, format) {
  for (const f of [0, 0.5, 1]) {
    const gy = y(max * f);
    svg.append(svgEl('line', {class: f ? 'grid' : 'baseline', x1: pad.l, x2: w - pad.r, y1: gy, y2: gy}));
    const label = svgEl('text', {class: 'axis', x: pad.l - 8, y: gy + 4, 'text-anchor': 'end'});
    label.textContent = format(max * f);
    svg.append(label);
  }
}

// Tooltip and crosshair or column highlight for the bin under the pointer; arrow keys step.
function hover(fig, c) {
  const svg = fig.querySelector('svg');
  let tip = fig.querySelector('.chart-tip');
  if (!tip) {
    tip = el('div', {class: 'chart-tip', role: 'status', hidden: true});
    fig.append(tip);
  }
  svg.setAttribute('tabindex', '0');
  svg._c = c;
  if (svg._hover) return;
  svg._hover = true;
  let index = null;
  const show = (i) => {
    const c = svg._c;
    if (!c || !c.n) return;
    index = Math.max(0, Math.min(c.n - 1, i));
    c.mark(index);
    tip.replaceChildren(el('div', {class: 'tip-time'}, c.title(index)), ...c.rows(index));
    tip.hidden = false;
    const r = svg.getBoundingClientRect();
    const px = r.width * c.cx(index) / c.w;
    tip.style.left = `${Math.round(px + (px > r.width * 0.6 ? -tip.offsetWidth - 12 : 12))}px`;
    tip.style.top = `${Math.round(r.top - fig.getBoundingClientRect().top + 8)}px`;
  };
  const hide = () => {
    tip.hidden = true;
    index = null;
    if (svg._c) svg._c.mark(null);
  };
  svg.addEventListener('pointermove', (ev) => {
    const c = svg._c;
    if (!c || !c.n) return;
    const r = svg.getBoundingClientRect();
    show(c.at((ev.clientX - r.left) * c.w / r.width));
  });
  svg.addEventListener('pointerleave', hide);
  svg.addEventListener('blur', hide);
  svg.addEventListener('focus', () => svg._c && show(svg._c.n - 1));
  svg.addEventListener('keydown', (ev) => {
    if (index === null) return;
    if (ev.key === 'ArrowLeft') show(index - 1);
    else if (ev.key === 'ArrowRight') show(index + 1);
    else return;
    ev.preventDefault();
  });
}

const tipRow = (value, color, name, kind = 'line') => el('div', {class: 'tip-row'},
  el('b', {}, value), styled(el('i', {class: `key-${kind}`}), {background: color}), name);

/**
 * A time chart of bins starting at `t` (epoch s), `step` s wide: lines, or bars
 * (stacked when opts.stacked). series: [{name, values, color}].
 */
function timeChart(fig, t, step, series, opts = {}) {
  const svg = fig.querySelector('svg');
  const format = opts.fmt || fmt.num;
  const kind = opts.bars ? 'area' : 'line';
  const key = fig.querySelector('.legend');
  if (key) {
    if (series.length > 1) legend(key, series, kind);
    else key.replaceChildren();
  }
  const w = Math.max(240, svg.clientWidth || 600);
  const h = Math.max(120, svg.clientHeight || 180);
  const pad = {l: 64, r: 12, t: 10, b: 22};
  const iw = w - pad.l - pad.r, ih = h - pad.t - pad.b;
  svg.setAttribute('viewBox', `0 0 ${w} ${h}`);
  svg.replaceChildren();
  const n = t.length;
  const span = n ? t[n - 1] + step - t[0] : 1;
  const x = (i) => pad.l + iw * (t[i] - t[0]) / span;
  const bw = iw * step / span;
  const totals = t.map((_, i) => series.reduce((a, s) => a + (s.values[i] || 0), 0));
  const peak = opts.stacked ? Math.max(0, ...totals)
    : Math.max(0, ...series.flatMap((s) => s.values.filter((v) => !none(v))));
  const max = niceMax(peak) || 1;
  const y = (v) => pad.t + ih * (1 - Math.min(Math.max(v, 0), max) / max);
  axisY(svg, pad, w, y, max, format);

  // Day labels at UTC midnights, at least 64 px apart.
  const perDay = iw * 86400 / span;
  const every = [1, 2, 3, 7, 14, 30].find((d) => d * perDay >= 64) || 30;
  const firstDay = Math.ceil(t[0] / 86400) * 86400;
  let k = 0;
  for (let d = firstDay; n && d <= t[n - 1]; d += 86400, k++) {
    if (k % every) continue;
    const lx = pad.l + iw * (d - t[0]) / span;
    const label = svgEl('text', {class: 'axis', x: lx, y: h - 6, 'text-anchor': 'middle'});
    label.textContent = dayLabel(d);
    svg.append(label);
  }

  const hl = svgEl('rect', {class: 'col-hl', y: pad.t, height: ih, width: Math.max(bw, 2), visibility: 'hidden'});
  svg.append(hl);
  if (opts.bars) {
    const gap = bw > 4 ? 2 : bw > 2 ? 1 : 0;
    t.forEach((_, i) => {
      let base = 0;
      const top = series.reduce((j, s, sj) => (s.values[i] > 0 ? sj : j), -1);
      series.forEach((s, sj) => {
        const v = s.values[i] || 0;
        if (v <= 0) return;
        const y1 = y(base + v), y0 = y(base);
        svg.append(styled(svgEl('path', {class: 'bar',
          d: barPath(x(i) + gap / 2, y1, Math.max(bw - gap, 0.8), Math.max(y0 - y1 - (sj < top ? 1 : 0), 0.5),
                     sj === top ? 4 : 0)}), {fill: s.color}));
        base += v;
      });
    });
  } else {
    for (const s of series) {
      let d = '';
      s.values.forEach((v, i) => {
        if (none(v)) return;
        d += `${d ? 'L' : 'M'}${(x(i) + bw / 2).toFixed(1)},${y(v).toFixed(1)}`;
      });
      svg.append(styled(svgEl('path', {class: 'line', d}), {stroke: s.color}));
    }
  }
  const cross = svgEl('line', {class: 'crosshair', y1: pad.t, y2: pad.t + ih, visibility: 'hidden'});
  svg.append(cross);

  const title = (i) => step >= 86400 ? `${dayLabel(t[i])} (UTC)`
    : `${dayLabel(t[i])} ${new Date(t[i] * 1000).toISOString().slice(11, 13)}:00–${
      new Date((t[i] + step) * 1000).toISOString().slice(11, 13)}:00 UTC`;
  hover(fig, {
    n, w, title,
    cx: (i) => x(i) + bw / 2,
    at: (px) => Math.floor((px - pad.l) / iw * n),
    mark: (i) => {
      const on = i !== null;
      if (opts.bars) {
        hl.setAttribute('visibility', on ? 'visible' : 'hidden');
        if (on) hl.setAttribute('x', x(i));
      } else {
        cross.setAttribute('visibility', on ? 'visible' : 'hidden');
        if (on) {
          cross.setAttribute('x1', x(i) + bw / 2);
          cross.setAttribute('x2', x(i) + bw / 2);
        }
      }
    },
    rows: (i) => {
      const rows = (opts.stacked ? series.slice().reverse() : series)
        .map((s) => tipRow(format(s.values[i]), s.color, s.name, kind));
      if (opts.stacked && series.length > 1) {
        rows.push(el('div', {class: 'tip-row total'}, el('b', {}, format(totals[i])), 'total'));
      }
      return rows;
    },
  });
}

// Vertical bars over named bins.
function histChart(fig, labels, values, noun) {
  const svg = fig.querySelector('svg');
  const w = Math.max(240, svg.clientWidth || 400);
  const h = Math.max(120, svg.clientHeight || 160);
  const pad = {l: 48, r: 8, t: 10, b: 22};
  const iw = w - pad.l - pad.r, ih = h - pad.t - pad.b;
  svg.setAttribute('viewBox', `0 0 ${w} ${h}`);
  svg.replaceChildren();
  const n = labels.length;
  const max = niceMax(Math.max(0, ...values)) || 1;
  const y = (v) => pad.t + ih * (1 - Math.min(Math.max(v, 0), max) / max);
  axisY(svg, pad, w, y, max, fmt.num);
  const slot = iw / n;
  const bw = Math.min(56, slot * 0.7);
  const cx = (i) => pad.l + slot * (i + 0.5);
  const hl = svgEl('rect', {class: 'col-hl', y: pad.t, height: ih, width: slot, visibility: 'hidden'});
  svg.append(hl);
  values.forEach((v, i) => {
    if (v > 0) {
      svg.append(styled(svgEl('path', {class: 'bar',
        d: barPath(cx(i) - bw / 2, y(v), bw, Math.max(y(0) - y(v), 0.5), 4)}), {fill: SERIES[0]}));
    }
    const label = svgEl('text', {class: 'axis', x: cx(i), y: h - 6, 'text-anchor': 'middle'});
    label.textContent = labels[i];
    svg.append(label);
  });
  const total = values.reduce((a, v) => a + v, 0);
  hover(fig, {
    n, w,
    title: (i) => labels[i],
    cx,
    at: (px) => Math.floor((px - pad.l) / slot),
    mark: (i) => {
      hl.setAttribute('visibility', i === null ? 'hidden' : 'visible');
      if (i !== null) hl.setAttribute('x', pad.l + slot * i);
    },
    rows: (i) => [el('div', {class: 'tip-row'}, el('b', {}, fmt.num(values[i])),
      `${noun} · ${total ? Math.round(100 * values[i] / total) : 0}%`)],
  });
}

// A ranked list: label, bar scaled to the first row, value, detail line. Clicking filters the tables.
function barList(id, rows, emptyText) {
  const list = $(id);
  if (!rows.length) {
    list.replaceChildren(el('li', {class: 'empty'}, emptyText));
    return;
  }
  const top = Math.max(...rows.map((r) => r.value), 1);
  list.replaceChildren(...rows.map((r) => {
    const row = el('button', {type: 'button', class: 'bl-row', title: `Filter the tables by ${r.label}`},
      el('span', {class: 'bl-label'}, el('code', {}, r.label), ...(r.local ? [localTag()] : [])),
      el('span', {class: 'bl-bar'}, styled(el('i'), {width: `${(100 * r.value / top).toFixed(1)}%`})),
      el('span', {class: 'bl-value'}, r.text),
      el('span', {class: 'bl-sub'}, r.sub));
    row.addEventListener('click', () => {
      $('q').value = r.label;
      renderTables();
      $(r.table).scrollIntoView({behavior: 'smooth', block: 'start'});
    });
    return el('li', {}, row);
  }));
}

function renderCharts() {
  const c = report && report.charts;
  $('charts').hidden = !c;
  if (!c) return;
  const view = $('local').checked ? 'all' : 'ext';
  const long = $('range').value === 'long';
  const H = c.hours, D = c.days;
  const dv = D[view];
  const dt = D.day.map(dayEpoch);
  // The short range's day bins: the last hour_days days.
  const from = long ? 0 : Math.max(0, D.day.length - (report.hour_days || 14));
  const cut = (a) => a.slice(from);
  const dts = cut(dt);
  const unit = (fig, text) => { fig.querySelector('[data-unit]').textContent = text; };

  const ips = $('c-ips');
  if (long) {
    unit(ips, 'per day');
    timeChart(ips, dts, 86400, [
      {name: 'all', values: cut(dv.ips), color: SERIES[0]},
      {name: 'publishing', values: cut(dv.pub), color: SERIES[1]},
      {name: 'subscribing', values: cut(dv.sub), color: SERIES[2]}]);
  } else {
    unit(ips, 'per hour');
    timeChart(ips, H.t, 3600, [
      {name: 'all', values: H[view].ips, color: SERIES[0]},
      {name: 'publishing', values: H[view].pub, color: SERIES[1]},
      {name: 'subscribing', values: H[view].sub, color: SERIES[2]}]);
  }
  const ses = $('c-sessions');
  if (long) {
    unit(ses, 'started per day');
    timeChart(ses, dts, 86400, [{name: 'sessions', values: cut(dv.sessions), color: SERIES[0]}], {bars: true});
  } else {
    unit(ses, 'open in each hour');
    timeChart(ses, H.t, 3600, [{name: 'sessions', values: H[view].sessions, color: SERIES[0]}]);
  }
  timeChart($('c-new'), dts, 86400, [
    {name: 'returning', values: cut(dv.ips).map((v, i) => v - cut(dv.new)[i]), color: SERIES[0]},
    {name: 'new', values: cut(dv.new), color: SERIES[1]}], {bars: true, stacked: true});
  const data = $('c-data');
  const since = c.bytes_since ? ` · counted since ${when(c.bytes_since)} UTC` : '';
  if (long) {
    unit(data, `per day${since}`);
    timeChart(data, dts, 86400, [
      {name: 'in, from clients', values: cut(dv.in), color: SERIES[0]},
      {name: 'out, to clients', values: cut(dv.out), color: SERIES[1]}], {fmt: fmt.bytes});
  } else {
    unit(data, `per hour${since}`);
    timeChart(data, H.t, 3600, [
      {name: 'in, from clients', values: H[view].in, color: SERIES[0]},
      {name: 'out, to clients', values: H[view].out, color: SERIES[1]}], {fmt: fmt.bytes});
  }
  timeChart($('c-transport'), dts, 86400, [
    {name: 'QUIC', values: cut(dv.quic), color: SERIES[0]},
    {name: 'WebTransport', values: cut(dv.wt), color: SERIES[1]}], {bars: true, stacked: true});
  timeChart($('c-draft'), dts, 86400, ['d16', 'd18', 'd20', 'd22'].map((d, i) =>
    ({name: d, values: cut(dv[d]), color: SERIES[i]})), {bars: true, stacked: true});

  const win = c.windows[long ? 'long' : 'short'];
  const hist = win.hist[view];
  histChart($('h-per-ip'), c.bins.per_ip, hist.per_ip, 'IPs');
  histChart($('h-length'), c.bins.length, hist.length, 'sessions');

  const metric = $('ip-metric').value;
  const value = (e) => metric === 'bytes' ? e.out + e.in : e[metric];
  const show = (metric === 'bytes' ? fmt.bytes : metric === 'seconds' ? fmt.duration : fmt.num);
  barList('b-ips', win.ips.filter((e) => view === 'all' || !e.local)
    .sort((a, b) => value(b) - value(a)).slice(0, TOP_SHOWN).filter((e) => value(e) > 0)
    .map((e) => ({label: e.ip, local: e.local, value: value(e), text: show(value(e)), table: 't-ips',
                  sub: [e.roles.join(' + ') || 'no role', fmt.plural(e.sessions, 'session'),
                        `${fmt.duration(e.seconds)} of sessions`, `${fmt.bytes(e.in)} in · ${fmt.bytes(e.out)} out`,
                        `last ${when(e.last)}`].join(' · ')})), 'No clients in this range.');
  const vk = view === 'all' ? 'viewers' : 'viewers_ext';
  barList('b-watched', win.watched.filter((n) => n[vk] > 0).sort((a, b) => b[vk] - a[vk])
    .slice(0, TOP_SHOWN).map((n) => ({label: n.namespace, value: n[vk], text: fmt.num(n[vk]),
      table: 't-namespaces',
      sub: n.publishers.length ? `published from ${n.publishers.join(', ')}` : 'publisher not seen'})),
    'No viewers in this range.');
  const sfx = view === 'all' ? '' : '_ext';
  barList('b-families', win.families.filter((f) => f[`ns${sfx}`] > 0)
    .sort((a, b) => b[`ns${sfx}`] - a[`ns${sfx}`]).slice(0, TOP_SHOWN)
    .map((f) => ({label: f.family, value: f[`ns${sfx}`], text: fmt.num(f[`ns${sfx}`]), table: 't-namespaces',
      sub: `${fmt.plural(f[`pubs${sfx}`], 'publisher IP')} · ${fmt.plural(f[`viewers${sfx}`], 'viewer IP')}`})),
    'No namespaces published in this range.');
}

function renderTables() {
  if (!report) return;
  const q = $('q').value.trim().toLowerCase();
  const hit = (...xs) => !q || xs.some((x) => String(x).toLowerCase().includes(q));
  const nsOf = (side) => side.sample.map((s) => s.namespace);
  fillCapped('t-ips', report.ips.filter((p) => hit(p.ip, ...nsOf(p.pub), ...nsOf(p.sub))), 8, (p) => el('tr', {},
    cell([el('code', {}, p.ip), ...(p.local ? [localTag()] : [])]), cell(p.roles.join(' + ') || '—'),
    cell(fmt.num(p.sessions), {class: 'n'}), cell(when(p.first)), cell(when(p.last)),
    cell([p.transports.join(', '), p.drafts.length ? ` · d${p.drafts.join('/')}` : ''].join('') || '—'),
    cell(nsList(p.pub)), cell(nsList(p.sub))), q ? 'No match.' : 'No clients.');

  fillCapped('t-namespaces', report.namespaces.filter((n) => hit(n.namespace, ...n.publishers, ...n.sub_sample)), 6,
    (n) => el('tr', {},
      cell(el('code', {}, n.namespace)),
      cell(n.publishers.length ? n.publishers.map((ip) => el('div', {}, el('code', {}, ip))) : '—'),
      cell(fmt.num(n.tracks), {class: 'n'}),
      cell(fmt.num(n.subscribers), {class: 'n', title: n.sub_sample.join('\n')}),
      cell(when(n.first)), cell(when(n.last))), q ? 'No match.' : 'No namespaces.');

  const D = report.charts && report.charts.days;
  const di = D ? new Map(D.day.map((d, i) => [d, i])) : new Map();
  const at = (key, day) => { const i = di.get(day); return i === undefined ? null : D.all[key][i]; };
  fill('t-days', report.days.slice(0, 90).map((d) => el('tr', {},
    cell(d.day), cell(fmt.num(d.ips), {class: 'n'}), cell(fmt.num(at('new', d.day)), {class: 'n'}),
    cell(fmt.num(d.pub_ips), {class: 'n'}), cell(fmt.num(d.sub_ips), {class: 'n'}),
    cell(fmt.num(d.sessions), {class: 'n'}),
    cell(`${fmt.num(at('quic', d.day))} / ${fmt.num(at('wt', d.day))}`, {class: 'n'}),
    cell(fmt.num(d.namespaces), {class: 'n'}),
    cell(at('out', d.day) || at('in', d.day)
      ? `${fmt.bytes(at('out', d.day))} / ${fmt.bytes(at('in', d.day))}` : '—', {class: 'n'}))),
  9, 'No days.');
}

function render() {
  if (!report) return;
  const today = report.days[0] || {};
  for (const [key, v] of [['ips', today.ips], ['pub_ips', today.pub_ips], ['sub_ips', today.sub_ips],
                          ['sessions', today.sessions], ['namespaces', today.namespaces],
                          ['all', report.ip_count]]) {
    document.querySelector(`.tile[data-key="${key}"] .value`).textContent = fmt.num(v);
  }
  document.querySelector('.tile[data-key="all"] .sub').textContent = `${report.retain_days} days of detail`;
  $('generated').textContent = `report ${when(report.generated)} UTC · sampled every ${report.interval_s} s`;
  renderCharts();
  renderTables();
}

async function load() {
  try {
    const r = await fetch('/stats/peers.json', {cache: 'no-store'});
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    report = await r.json();
    $('unavailable').hidden = true;
    render();
  } catch (e) {
    console.debug('clients report failed', e);
    $('unavailable').hidden = report !== null;
  } finally {
    setTimeout(load, 60000);
  }
}

let typing = null;
$('q').addEventListener('input', () => {
  clearTimeout(typing);
  typing = setTimeout(renderTables, 150);
});
for (const id of ['range', 'local', 'ip-metric']) $(id).addEventListener('change', renderCharts);
let resizing = null;
window.addEventListener('resize', () => {
  clearTimeout(resizing);
  resizing = setTimeout(renderCharts, 150);
});
load();
