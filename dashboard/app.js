"use strict";

// Read-only. Every request is a GET, against either demo-data.json or the demo
// database's public read policies (demo/public_read.sql).

const TABLES = {
  account_snapshot: "select=snapshot_date,nav,cash,gross_position_value&order=snapshot_date.desc&limit=30",
  positions_snapshot: "select=snapshot_date,symbol,asset_class,market_value,quantity&order=snapshot_date.desc&limit=100",
  rule_breaches: "select=rule,subject,severity,observed,threshold,status,first_seen&order=first_seen.desc",
  theme_map: "select=symbol,theme,weight",
  exit_conditions: "select=symbol,thesis,invalidation",
  rules_config: "select=key,num_value",
};

const RULES = [
  ["1", "Single holding", "WARN above 15% of NAV, ACTION above 20%"],
  ["2", "Theme exposure", "ACTION above the theme's cap, WARN from 6/7 of it"],
  ["3", "Written exit condition", "Every holding needs one"],
  ["4", "Options", "Puts fully cash-secured, long premium at most 2%"],
  ["5", "Cash", "ACTION below zero, WARN below 5% of NAV"],
  ["6", "Theme mapping", "Every holding belongs to a theme"],
];

const ICONS = {
  OK: ["Clear", "var(--good)", "M3 8.5l3.2 3.2L13 4.8"],
  WARN: ["Warn", "var(--warning)", "M8 2v7M8 12v1.5"],
  ACTION: ["Action", "var(--critical)", "M4 4l8 8M12 4l-8 8"],
};

const SVG = "http://www.w3.org/2000/svg";
const usd = (n) => "$" + Math.round(n).toLocaleString("en-US");
const pct = (n) => (n * 100).toFixed(1) + "%";
const day = (iso) =>
  new Date(iso + "T00:00:00Z").toLocaleDateString("en-GB", {
    day: "numeric",
    month: "short",
    year: "numeric",
    timeZone: "UTC",
  });

// Values go in as text nodes, never as markup.
function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attrs)) node.setAttribute(name, value);
  node.append(...children);
  return node;
}

function svg(tag, attrs, text) {
  const node = document.createElementNS(SVG, tag);
  for (const [name, value] of Object.entries(attrs)) node.setAttribute(name, value);
  if (text) node.textContent = text;
  return node;
}

function status(severity) {
  const [label, color, path] = ICONS[severity];
  const icon = svg("svg", { viewBox: "0 0 16 16", "aria-hidden": "true" });
  icon.append(
    svg("path", { d: path, fill: "none", stroke: color, "stroke-width": 2.5, "stroke-linecap": "round" }),
  );
  return el("span", { class: "status" }, icon, label);
}

function table(headings, rows) {
  const cell = (tag, value, numeric) => el(tag, numeric ? { class: "num" } : {}, value);
  return el(
    "table",
    {},
    el("thead", {}, el("tr", {}, ...headings.map(([name, numeric]) => cell("th", name, numeric)))),
    el("tbody", {}, ...rows.map((row) => el("tr", {}, ...row.map((v, i) => cell("td", v, headings[i][1]))))),
  );
}

async function load() {
  const { supabaseUrl, publishableKey } = window.DEMO_CONFIG;
  if (!supabaseUrl) return fetchJson("demo-data.json");
  const entries = await Promise.all(
    Object.entries(TABLES).map(async ([name, query]) => [
      name,
      await fetchJson(`${supabaseUrl}/rest/v1/${name}?${query}`, { headers: { apikey: publishableKey } }),
    ]),
  );
  return Object.fromEntries(entries);
}

async function fetchJson(url, options) {
  const response = await fetch(url, options);
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.json();
}

function describe(breach) {
  const observed = Number(breach.observed);
  const threshold = Number(breach.threshold);
  if (["1", "2", "5b"].includes(breach.rule)) return [pct(observed), pct(threshold)];
  if (breach.rule === "4d") return [pct(observed), pct(threshold)];
  if (["4a", "5a"].includes(breach.rule)) return [usd(observed), usd(threshold)];
  return [String(observed), String(threshold)];
}

function render(data) {
  const history = [...data.account_snapshot].sort((a, b) => (a.snapshot_date < b.snapshot_date ? -1 : 1));
  const today = history[history.length - 1];
  if (!today) throw new Error("no snapshots");
  const nav = Number(today.nav);
  const open = data.rule_breaches.filter((b) => b.status === "OPEN");
  const positions = data.positions_snapshot.filter((p) => p.snapshot_date === today.snapshot_date);
  const worst = (match) => {
    const found = open.filter(match).map((b) => b.severity);
    return found.includes("ACTION") ? "ACTION" : found.length ? "WARN" : "OK";
  };
  const fill = (id, ...nodes) => document.getElementById(id).replaceChildren(...nodes);

  document.getElementById("asof").textContent = `Sample snapshot for ${day(today.snapshot_date)}. Read-only: it reports breaches and cannot trade.`;

  fill(
    "totals",
    ...[
      ["Net asset value", usd(nav)],
      ["Cash", `${usd(today.cash)} (${pct(today.cash / nav)})`],
      ["Open breaches", String(open.length)],
    ].map(([name, value]) => el("div", { class: "tile" }, el("div", { class: "muted" }, name), el("div", { class: "value" }, value))),
  );

  fill(
    "breaches",
    open.length
      ? el(
          "div",
          { class: "scroll" },
          table(
            [["Status"], ["Rule"], ["Subject"], ["Observed", true], ["Limit", true], ["Since"]],
            [...open]
              .sort((a, b) => (a.severity === b.severity ? 0 : a.severity === "ACTION" ? -1 : 1))
              .map((b) => [status(b.severity), `Rule ${b.rule}`, b.subject, ...describe(b), day(b.first_seen)]),
          ),
        )
      : el("p", {}, "None. Every rule is clear."),
  );

  fill(
    "rules",
    ...RULES.map(([id, name, summary]) =>
      el(
        "div",
        { class: "tile" },
        el("p", {}, el("strong", {}, `${id}. ${name}`)),
        el("p", { class: "muted" }, summary),
        status(worst((b) => b.rule.startsWith(id))),
      ),
    ),
  );

  const stock = positions.filter((p) => p.asset_class !== "OPT");
  const value = Object.fromEntries(stock.map((p) => [p.symbol, Number(p.market_value)]));
  const exposure = {};
  for (const { symbol, theme, weight } of data.theme_map) {
    if (symbol in value) exposure[theme] = (exposure[theme] || 0) + (value[symbol] * weight) / nav;
  }
  const caps = Object.fromEntries(
    data.rules_config
      .filter((row) => row.key.startsWith("theme_cap."))
      .map((row) => [row.key.slice("theme_cap.".length), Number(row.num_value)]),
  );
  const scale = 1.1 * Math.max(...Object.values(caps), ...Object.values(exposure));
  fill(
    "themes",
    ...Object.entries(caps)
      .sort(([a], [b]) => (exposure[b] || 0) - (exposure[a] || 0))
      .map(([theme, cap]) => {
        const share = exposure[theme] || 0;
        const level = worst((b) => b.rule === "2" && b.subject === theme);
        const bar = el("div", { class: `fill ${level}` });
        bar.style.width = `${(100 * share) / scale}%`;
        const mark = el("div", { class: "cap" });
        mark.style.left = `${(100 * cap) / scale}%`;
        const label = el("div", { class: "num" }, `${pct(share)} of ${pct(cap)} cap`);
        const row = el("div", { class: "meter" }, el("div", {}, theme), el("div", { class: "bar" }, bar, mark), label);
        row.title = `${theme}: ${pct(share)} of NAV, cap ${pct(cap)}`;
        return row;
      }),
  );

  fill("trend", ...trend(history));

  const themes = {};
  for (const { symbol, theme } of data.theme_map) (themes[symbol] ||= []).push(theme);
  const exits = Object.fromEntries(data.exit_conditions.map((row) => [row.symbol, row.invalidation]));
  fill(
    "positions",
    table(
      [["Symbol"], ["Theme"], ["Value", true], ["% of NAV", true], ["Exit condition"]],
      [...positions]
        .sort((a, b) => b.market_value - a.market_value)
        .map((p) => [
          p.symbol,
          (themes[p.symbol] || ["Unmapped"]).join(" + "),
          usd(p.market_value),
          pct(p.market_value / nav),
          exits[p.symbol] || "Missing",
        ]),
    ),
  );
}

function trend(history) {
  const [W, H, L, R, T, B] = [900, 220, 60, 12, 14, 28];
  const values = history.map((row) => Number(row.nav));
  const step = 20000;
  const low = Math.floor(Math.min(...values) / step) * step;
  const high = Math.ceil(Math.max(...values) / step) * step || low + step;
  const x = (i) => L + ((W - L - R) * i) / Math.max(1, values.length - 1);
  const y = (v) => T + ((H - T - B) * (high - v)) / Math.max(1, high - low);

  const chart = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Net asset value by day" });
  for (let v = low; v <= high; v += step) {
    chart.append(svg("line", { x1: L, x2: W - R, y1: y(v), y2: y(v), stroke: "var(--line)" }));
    chart.append(svg("text", { x: L - 8, y: y(v) + 4, "text-anchor": "end" }, `$${v / 1000}K`));
  }
  chart.append(svg("text", { x: L, y: H - 6 }, day(history[0].snapshot_date)));
  chart.append(svg("text", { x: W - R, y: H - 6, "text-anchor": "end" }, day(history[history.length - 1].snapshot_date)));
  chart.append(
    svg("polyline", {
      points: values.map((v, i) => `${x(i)},${y(v)}`).join(" "),
      fill: "none",
      stroke: "var(--accent)",
      "stroke-width": 2,
      "stroke-linejoin": "round",
    }),
  );
  const cross = svg("line", { y1: T, y2: H - B, stroke: "var(--muted)", visibility: "hidden" });
  const dot = svg("circle", { r: 4, fill: "var(--accent)", stroke: "var(--surface)", "stroke-width": 2, visibility: "hidden" });
  chart.append(cross, dot);

  const tip = el("div", { class: "tip", hidden: "" });
  const box = el("div", { class: "chart" }, chart, tip);
  box.addEventListener("pointermove", (event) => {
    const rect = chart.getBoundingClientRect();
    const at = ((event.clientX - rect.left) / rect.width) * W;
    const i = Math.min(values.length - 1, Math.max(0, Math.round(((at - L) / (W - L - R)) * (values.length - 1))));
    cross.setAttribute("x1", x(i));
    cross.setAttribute("x2", x(i));
    dot.setAttribute("cx", x(i));
    dot.setAttribute("cy", y(values[i]));
    for (const node of [cross, dot]) node.setAttribute("visibility", "visible");
    tip.textContent = `${day(history[i].snapshot_date)}: ${usd(values[i])}`;
    tip.hidden = false;
    const left = (x(i) / W) * rect.width;
    tip.style.left = `${Math.max(0, Math.min(rect.width - tip.offsetWidth, left - tip.offsetWidth / 2))}px`;
  });
  box.addEventListener("pointerleave", () => {
    tip.hidden = true;
    for (const node of [cross, dot]) node.setAttribute("visibility", "hidden");
  });

  const rows = [...history].reverse().map((row) => [day(row.snapshot_date), usd(row.nav), usd(row.cash)]);
  const list = el(
    "details",
    {},
    el("summary", {}, "Show as a table"),
    table([["Date"], ["Net asset value", true], ["Cash", true]], rows),
  );
  return [box, list];
}

load()
  .then(render)
  .catch((error) => {
    document.getElementById("asof").textContent = `Could not load the demo data (${error.message}).`;
  });
