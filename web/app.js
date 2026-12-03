const $ = (s) => document.querySelector(s);
const store = {
  get(k, d) { try { const v = localStorage.getItem(k); return v === null ? d : JSON.parse(v); } catch { return d; } },
  set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch {} },
};

const state = {
  meta: null,
  account: store.get("account", ""),     // "" = 全部账户
  range: store.get("range", "ytd"),
  custom: store.get("custom", { start: "", end: "" }),
  view: "month",                          // month | year
  metric: store.get("metric", "pnl"),     // pnl | ret
  cursor: null,                           // 当前查看的月份 Date(yyyy, mm, 1)
  selected: null,                         // 选中的日期 "YYYY-MM-DD"
  daily: new Map(),
  months: new Map(),
  years: new Map(),
  route: "home",                          // home | ranking | orders
  topMode: "win",                         // 首页 Top5：win | loss
  rankMode: "win",                        // 排行榜页：win | loss
  rankDesc: true,                         // 排行榜页排序：按绝对值从大到小
  orders: { q: "", side: "", asset: "", offset: 0, total: 0, list: [], open: null },
};
const PAGE_SIZE = 50;

// ---------- 格式化 ----------
function fmtMoney(v, { sign = true, compact = true } = {}) {
  if (v == null || isNaN(v)) return "--";
  const s = sign && v > 0 ? "+" : v < 0 ? "-" : "";
  const a = Math.abs(v);
  if (compact && a >= 1e8) return `${s}${(a / 1e8).toFixed(2)} 亿`;
  if (compact && a >= 1e4) return `${s}${(a / 1e4).toFixed(2)} 万`;
  if (compact && a >= 1e3) return `${s}${(a / 1e3).toFixed(2)}K`;
  return `${s}${a.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}
function fmtFull(v, sign = true) {
  if (v == null || isNaN(v)) return "--";
  const s = sign && v > 0 ? "+" : "";
  return s + v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}
function fmtPct(v) {
  if (v == null || isNaN(v)) return "--";
  return `${v > 0 ? "+" : ""}${(v * 100).toFixed(2)}%`;
}
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const cls = (v) => (v > 0 ? "up" : v < 0 ? "down" : "");
const tone = (v, pending) => (pending ? "" : cls(v));   // 待核对的数字不用涨跌色，免得看成真的赚了
const pad = (n) => String(n).padStart(2, "0");
const iso = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
const accountName = (id) => {
  const a = state.meta?.accounts.find((x) => x.id === id);
  return a?.alias ? `${a.alias} (${id})` : id;
};

// ---------- API ----------
async function api(path, opts) {
  const res = await fetch(path, opts);
  if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || res.statusText);
  return res.json();
}
const acctParam = () => (state.account ? `accounts=${encodeURIComponent(state.account)}` : "");

async function loadMeta() {
  state.meta = await api("/api/meta");
  const m = state.meta;
  document.querySelectorAll(".ccy").forEach((el) => (el.textContent = m.display_currency));
  $("#updated").textContent = m.last_date ? `数据更新至：${m.last_date.replaceAll("-", ".")}` : "暂无数据";
  const lf = m.last_fetch;
  $("#footInfo").textContent = lf ? `上次拉取 ${lf.at.replace("T", " ")} ${lf.ok ? "✓" : "✗"}` : "";

  const banner = $("#banner");
  if (m.demo) {
    banner.textContent = "演示模式：当前显示的是模拟数据。";
  } else if (!m.configured) {
    banner.textContent = "尚未配置 IBKR_FLEX_TOKEN / IBKR_FLEX_QUERY_ID，请参照 README 填写 .env 后重启服务。";
  } else if (!m.last_date) {
    banner.textContent = "还没有数据，点击右上角刷新按钮从 IBKR 拉取。";
  } else if (lf && !lf.ok) {
    banner.textContent = `上次拉取失败：${lf.message}`;
  } else banner.textContent = "";
  banner.classList.toggle("hidden", !banner.textContent);
  $("#refreshBtn").classList.toggle("spinning", m.fetching);

  if (state.account && !m.accounts.some((a) => a.id === state.account)) state.account = "";
  const chips = [{ id: "", label: "全部账户" }, ...m.accounts.map((a) => ({ id: a.id, label: a.alias || a.id }))];
  $("#accountChips").innerHTML = chips
    .map((c) => `<button data-acct="${c.id}" class="${c.id === state.account ? "active" : ""}">${c.label}</button>`)
    .join("");
  $("#accountChips").classList.toggle("hidden", m.accounts.length < 2);
  renderIssues();
}

// ---------- 数据问题 ----------
const KIND_NAMES = { nav: "每日净值", cash: "银行出入金", transfer: "账户划转", trades: "成交记录" };
const SECTION_HINTS = {
  nav: "Net Asset Value (NAV) in Base，字段 Select All",
  cash: "Cash Transactions（Deposits & Withdrawals、Detail），字段 Select All",
  transfer: "Transfers，字段 Select All",
  trades: "Trades（Execution），字段 Select All",
};
const KIND_EFFECTS = {
  nav: "这些日期的收益可能缺失或不是最新，和出入金对不上的日子已标为「待核对」。",
  cash: "这段收益可能把入金算成盈利，已标为「待核对」。",
  transfer: "这段收益可能把转入算成盈利，已标为「待核对」。",
  trades: "订单和盈亏排行可能不全，收益日历不受影响。",
};
const fmtRanges = (ranges) => {
  const all = ranges.map(([s, e]) => (s === e ? s : `${s} ~ ${e}`));
  return all.length > 4 ? `${all.slice(0, 4).join("、")} 等 ${all.length} 段` : all.join("、");
};
const isFlow = (kind) => kind === "cash" || kind === "transfer";

function issueHtml(x) {
  const acct = state.meta.accounts.find((a) => a.id === x.account_id);
  const who = state.meta.accounts.length > 1 ? `${esc(acct?.alias || x.account_id)}：` : "";
  const kind = KIND_NAMES[x.kind];
  if (x.dismissable) {
    const what = `${x.date} 的一笔${kind}${x.amount == null ? "" : ` ${fmtFull(x.amount)} ${esc(acct?.currency || "")}`}`;
    const title = x.reason === "skipped" ? `${what}没有导入` : `${what}可能重复入账`;
    const why = x.reason === "skipped" ? "它在报表区间之外，分不清是新的一笔，还是某笔旧记录的更正。"
      : "它可能是某笔旧记录的更正，旧的那笔也许该撤掉。";
    return `<div class="issue"><b>${who}${title}</b>
      <p>${why}${isFlow(x.kind) ? `涉及 ${fmtRanges(x.ranges)}，这些日期的收益已标为「待核对」。` : ""}请对照 IBKR 的报表核对。</p>
      <button class="btn" data-issue="${x.id}">已核对，不再提示</button></div>`;
  }
  const title = x.ranges.length ? `${kind}没有更新：${fmtRanges(x.ranges)}` : `${kind}这次没能更新`;
  const effect = x.ranges.length ? KIND_EFFECTS[x.kind] : "已有数据保持不变，目前没有新的日期受影响。";
  const fix = x.reason === "gap" ? "最近的报表没有覆盖到这些日期，请导出包含它们的 XML，用 app.fetch --file 导入。"
    : `${x.reason === "missing" ? "报表里没有这部分" : "报表里的明细读不全"}，请在 Flex Query 中检查 ${SECTION_HINTS[x.kind]}，再点右上角刷新。`;
  return `<div class="issue"><b>${who}${title}</b><p>${effect}${fix}</p></div>`;
}

function renderIssues() {
  const list = (state.meta.issues || []).filter((x) => !state.account || x.account_id === state.account);
  $("#issues").innerHTML = list.map(issueHtml).join("");
  $("#issues").classList.toggle("hidden", !list.length);
}

async function loadData() {
  const q = acctParam();
  const [daily, months, years] = await Promise.all([
    api(`/api/daily?${q}`),
    api(`/api/periods?by=month&${q}`),
    api(`/api/periods?by=year&${q}`),
  ]);
  state.daily = new Map(daily.rows.map((r) => [r.date, r]));
  state.months = new Map(months.map((r) => [r.period, r]));
  state.years = new Map(years.map((r) => [r.period, r]));
  if (daily.fx_missing.length) {
    const b = $("#banner");
    b.textContent = `缺少汇率：${daily.fx_missing.join(", ")}，请在 Flex Query 中勾选 Conversion Rates。`;
    b.classList.remove("hidden");
  }
  if (!state.cursor) {
    const last = state.meta.last_date ? new Date(state.meta.last_date + "T00:00") : new Date();
    state.cursor = new Date(last.getFullYear(), last.getMonth(), 1);
  }
}

// ---------- 区间汇总 ----------
function rangeBounds() {
  const last = state.meta?.last_date ? new Date(state.meta.last_date + "T00:00") : new Date();
  const d = new Date(last);
  switch (state.range) {
    case "1m": d.setMonth(d.getMonth() - 1); return [iso(d), iso(last)];
    case "6m": d.setMonth(d.getMonth() - 6); return [iso(d), iso(last)];
    case "1y": d.setFullYear(d.getFullYear() - 1); return [iso(d), iso(last)];
    case "ytd": return [`${last.getFullYear()}-01-01`, iso(last)];
    case "custom": return [state.custom.start || "", state.custom.end || ""];
    default: return ["", ""];
  }
}

// 查询用的区间："近 N 月" 的起点当天不算，区间从起点的下一天开始
function queryBounds() {
  let [start, end] = rangeBounds();
  if (["1m", "6m", "1y"].includes(state.range)) {
    const s = new Date(start + "T00:00"); s.setDate(s.getDate() + 1); start = iso(s);
  }
  return [start, end];
}
function rangeQuery() {
  const [start, end] = queryBounds();
  return [acctParam(), start && `start=${start}`, end && `end=${end}`].filter(Boolean).join("&");
}
const RANGE_NAMES = { "1m": "近1月", "6m": "近6月", ytd: "本年", "1y": "近1年", all: "全部", custom: "区间" };

function renderRangeChips() {
  document.querySelectorAll("#rangeChips button").forEach((b) => b.classList.toggle("active", b.dataset.range === state.range));
  $("#customRange").classList.toggle("hidden", state.range !== "custom");
  $("#customStart").value = state.custom.start;
  $("#customEnd").value = state.custom.end;
  document.querySelectorAll(".range-name").forEach((el) => (el.textContent = RANGE_NAMES[state.range]));
}

async function renderSummary() {
  const s = await api(`/api/summary?${rangeQuery()}`);

  const set = (id, html, c = "") => { const el = $(id); el.innerHTML = html; el.className = c; };
  $("#rangePending").textContent = s?.pending_days ? `含 ${s.pending_days} 天待核对` : "";
  $("#rangePending").classList.toggle("hidden", !s?.pending_days);
  if (!s) {
    $("#rangeLabel").textContent = "该区间没有数据";
    ["#sumPnl", "#sumRet", "#winDays", "#lossDays", "#bestDay", "#worstDay", "#netFlow", "#endNav"].forEach((id) => set(id, "--"));
    $("#spark").innerHTML = "";
    return;
  }
  $("#rangeLabel").textContent = `${s.start} ~ ${s.end} · ${s.days} 个交易日`;
  set("#sumPnl", fmtFull(s.pnl), "big " + tone(s.pnl, s.pending_days));
  set("#sumRet", fmtPct(s.twr), "mid " + tone(s.twr, s.pending_days));
  set("#winDays", `${s.win_days} <small>${((s.win_days / s.days) * 100).toFixed(0)}%</small>`);
  set("#lossDays", `${s.loss_days}`);
  set("#bestDay", `${fmtMoney(s.best.pnl)} <small>${s.best.date.slice(5)}${s.best.pending ? " 待核对" : ""}</small>`, tone(s.best.pnl, s.best.pending));
  set("#worstDay", `${fmtMoney(s.worst.pnl)} <small>${s.worst.date.slice(5)}${s.worst.pending ? " 待核对" : ""}</small>`, tone(s.worst.pnl, s.worst.pending));
  set("#netFlow", fmtMoney(s.net_flow));
  set("#endNav", fmtMoney(s.end_nav, { sign: false }));
  renderSpark(s.start, s.end);
}

function renderSpark(start, end) {
  const svg = $("#spark");
  const rows = [...state.daily.values()].filter((r) => r.date >= start && r.date <= end);
  if (rows.length < 2) { svg.innerHTML = ""; return; }
  const W = 500, H = 56;
  // 收益：累计盈亏；收益率：累计 TWR
  let acc = 0, g = 1;
  const pts = [0, ...rows.map((r) => (state.metric === "ret" ? (g *= 1 + (r.ret || 0)) - 1 : (acc += r.pnl)))];
  const min = Math.min(...pts), max = Math.max(...pts), span = max - min || 1;
  const x = (i) => (i / (pts.length - 1)) * W;
  const y = (v) => H - 4 - ((v - min) / span) * (H - 8);
  const line = pts.map((v, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join("");
  const color = rows.some((r) => r.pending) ? "var(--muted)" : pts[pts.length - 1] >= 0 ? "var(--up)" : "var(--down)";
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  svg.innerHTML = `
    <line x1="0" x2="${W}" y1="${y(0)}" y2="${y(0)}" stroke="var(--line)" stroke-dasharray="3 3" vector-effect="non-scaling-stroke"/>
    <path d="${line}L${W},${H}L0,${H}Z" fill="${color}" opacity=".12"/>
    <path d="${line}" fill="none" stroke="${color}" stroke-width="1.8" vector-effect="non-scaling-stroke"/>`;
}

// ---------- 日历 ----------
function cellStyle(v, maxAbs) {
  if (v == null || v === 0) return "";
  const t = Math.min(Math.abs(v) / (maxAbs || 1), 1);
  const alpha = (0.14 + 0.3 * Math.sqrt(t)).toFixed(3);
  return `background: rgba(var(${v > 0 ? "--up-bg" : "--down-bg"}), ${alpha})`;
}
const cellValue = (r) => (state.metric === "pnl" ? fmtMoney(r.pnl) : fmtPct(r.ret));
const metricOf = (r) => (state.metric === "pnl" ? r.pnl : r.ret);

function renderCalendar() {
  document.querySelectorAll("#viewSeg button").forEach((b) => b.classList.toggle("active", b.dataset.v === state.view));
  document.querySelectorAll("#metricSeg button").forEach((b) => b.classList.toggle("active", b.dataset.v === state.metric));
  const y = state.cursor.getFullYear(), m = state.cursor.getMonth();
  const cal = $("#calendar");

  if (state.view === "month") {
    $("#periodText").textContent = `${y}/${pad(m + 1)}`;
    $("#monthInput").value = `${y}-${pad(m + 1)}`;
    $("#monthInput").classList.remove("hidden");
    $("#yearInput").classList.add("hidden");

    const first = new Date(y, m, 1).getDay();
    const days = new Date(y, m + 1, 0).getDate();
    const rows = [];
    for (let d = 1; d <= days; d++) rows.push(state.daily.get(`${y}-${pad(m + 1)}-${pad(d)}`));
    const maxAbs = Math.max(0, ...rows.filter((r) => r && !r.pending).map((r) => Math.abs(metricOf(r) || 0)));
    const today = iso(new Date());

    let html = "日一二三四五六".split("").map((w) => `<div class="wd">${w}</div>`).join("");
    for (let i = 0; i < first; i++) html += `<div class="cell empty"></div>`;
    for (let d = 1; d <= days; d++) {
      const key = `${y}-${pad(m + 1)}-${pad(d)}`;
      const r = rows[d - 1];
      const c = ["cell", r && "has", r?.pending && "pending", key === today && "today", key === state.selected && "sel"].filter(Boolean).join(" ");
      html += r
        ? `<div class="${c}" data-date="${key}" style="${r.pending ? "" : cellStyle(metricOf(r), maxAbs)}"><span class="d">${pad(d)}</span><span class="v ${tone(metricOf(r), r.pending)}">${cellValue(r)}</span>${r.pending ? `<span class="p">待核对</span>` : ""}</div>`
        : `<div class="${c}"><span class="d">${pad(d)}</span></div>`;
    }
    cal.innerHTML = `<div class="grid">${html}</div>`;
    renderTotal(state.months.get(`${y}-${pad(m + 1)}`), "本月");
  } else {
    $("#periodText").textContent = `${y}`;
    const years = [...state.years.keys()];
    const opts = new Set([...years, String(y)]);
    $("#yearInput").innerHTML = [...opts].sort().map((v) => `<option ${v == y ? "selected" : ""}>${v}</option>`).join("");
    $("#yearInput").classList.remove("hidden");
    $("#monthInput").classList.add("hidden");

    const months = Array.from({ length: 12 }, (_, i) => state.months.get(`${y}-${pad(i + 1)}`));
    const maxAbs = Math.max(0, ...months.filter((r) => r && !r.pending_days).map((r) => Math.abs(metricOf(r) || 0)));
    cal.innerHTML = `<div class="year-grid">${months.map((r, i) => r
      ? `<div class="cell has${r.pending_days ? " pending" : ""}" data-month="${i}" style="${r.pending_days ? "" : cellStyle(metricOf(r), maxAbs)}"><span class="d">${i + 1}月</span><span class="v ${tone(metricOf(r), r.pending_days)}">${cellValue(r)}</span>${r.pending_days ? `<span class="p">待核对</span>` : ""}</div>`
      : `<div class="cell" data-month="${i}"><span class="d">${i + 1}月</span></div>`).join("")}</div>`;
    renderTotal(state.years.get(String(y)), "全年");
  }
  renderDayDetail();
}

function renderTotal(p, label) {
  $("#periodTotal").innerHTML = p
    ? `<span>${label}盈亏 <b class="${tone(p.pnl, p.pending_days)}">${fmtFull(p.pnl)}</b></span>${p.pending_days ? `<span class="tag-pending">含 ${p.pending_days} 天待核对</span>` : ""}<span>收益率 <b class="${tone(p.ret, p.pending_days)}">${fmtPct(p.ret)}</b></span>`
    : `<span class="label">${label}暂无数据</span>`;
}

function renderDayDetail() {
  const box = $("#dayDetail");
  const r = state.selected && state.view === "month" && state.daily.get(state.selected);
  if (!r) { box.classList.add("hidden"); return; }
  const accts = Object.entries(r.accounts);
  box.innerHTML = `
    <h3>${state.selected}</h3>
    ${r.pending ? `<div class="tag-pending">待核对：净值和出入金可能对不上，盈亏不一定准</div>` : ""}
    <div class="row"><span>当日盈亏</span><b class="${tone(r.pnl, r.pending)}">${fmtFull(r.pnl)}</b></div>
    <div class="row"><span>当日收益率</span><b class="${tone(r.ret, r.pending)}">${fmtPct(r.ret)}</b></div>
    <div class="row"><span>总资产</span><b>${fmtFull(r.nav, false)}</b></div>
    ${r.flow ? `<div class="row"><span>当日净入金（已剔除）</span><b>${fmtFull(r.flow)}</b></div>` : ""}
    ${accts.length > 1 ? accts.map(([id, a]) => `
      <div class="row"><span>${accountName(id)}</span><span>${a.pending ? `<small class="tag-pending">待核对</small> ` : ""}<b class="${tone(a.pnl, a.pending)}">${fmtFull(a.pnl)}</b> <small class="${tone(a.ret, a.pending)}">${fmtPct(a.ret)}</small></span></div>`).join("") : ""}`;
  box.classList.remove("hidden");
}

// ---------- 事件 ----------
function bind() {
  $("#accountChips").addEventListener("click", async (e) => {
    const b = e.target.closest("button"); if (!b) return;
    state.account = b.dataset.acct; store.set("account", state.account);
    document.querySelectorAll("#accountChips button").forEach((x) => x.classList.toggle("active", x === b));
    renderIssues();
    await loadData(); renderCalendar(); renderView();
  });
  $("#issues").addEventListener("click", async (e) => {
    const b = e.target.closest("[data-issue]"); if (!b) return;
    b.disabled = true;
    try {
      await api(`/api/issues/${b.dataset.issue}/dismiss`, { method: "POST" });
      await loadMeta(); await loadData(); renderCalendar(); renderView();
    } catch (err) { b.disabled = false; alert(err.message); }
  });
  $("#rangeChips").addEventListener("click", (e) => {
    const b = e.target.closest("button"); if (!b) return;
    state.range = b.dataset.range; store.set("range", state.range);
    if (state.range === "custom" && !state.custom.start) {
      const [s, en] = [state.meta.first_date || "", state.meta.last_date || ""];
      state.custom = { start: s, end: en };
    }
    renderView();
  });
  $("#customApply").addEventListener("click", () => {
    state.custom = { start: $("#customStart").value, end: $("#customEnd").value };
    store.set("custom", state.custom); renderView();
  });
  $("#viewSeg").addEventListener("click", (e) => {
    const b = e.target.closest("button"); if (!b) return;
    state.view = b.dataset.v; renderCalendar();
  });
  $("#metricSeg").addEventListener("click", (e) => {
    const b = e.target.closest("button"); if (!b) return;
    state.metric = b.dataset.v; store.set("metric", state.metric); renderCalendar(); renderSummary();
  });
  const shift = (n) => {
    const c = state.cursor;
    state.cursor = state.view === "month" ? new Date(c.getFullYear(), c.getMonth() + n, 1) : new Date(c.getFullYear() + n, c.getMonth(), 1);
    renderCalendar();
  };
  $("#prevBtn").addEventListener("click", () => shift(-1));
  $("#nextBtn").addEventListener("click", () => shift(1));
  $("#monthInput").addEventListener("change", (e) => {
    const [y, m] = e.target.value.split("-").map(Number);
    if (y && m) { state.cursor = new Date(y, m - 1, 1); renderCalendar(); }
  });
  $("#yearInput").addEventListener("change", (e) => {
    state.cursor = new Date(Number(e.target.value), state.cursor.getMonth(), 1); renderCalendar();
  });
  $("#calendar").addEventListener("click", (e) => {
    const day = e.target.closest("[data-date]");
    if (day) { state.selected = state.selected === day.dataset.date ? null : day.dataset.date; renderCalendar(); return; }
    const mon = e.target.closest("[data-month]");
    if (mon) { state.cursor = new Date(state.cursor.getFullYear(), Number(mon.dataset.month), 1); state.view = "month"; renderCalendar(); }
  });
  // 手机上左右滑动切换月份/年份
  let x0 = null;
  $("#calendar").addEventListener("touchstart", (e) => (x0 = e.touches[0].clientX), { passive: true });
  $("#calendar").addEventListener("touchend", (e) => {
    if (x0 == null) return;
    const dx = e.changedTouches[0].clientX - x0; x0 = null;
    if (Math.abs(dx) > 60) shift(dx < 0 ? 1 : -1);
  });

  const redUp = store.get("redUp", false);
  $("#redUp").checked = redUp; document.body.classList.toggle("red-up", redUp);
  $("#redUp").addEventListener("change", (e) => { store.set("redUp", e.target.checked); document.body.classList.toggle("red-up", e.target.checked); });

  const segBind = (id, key, fn) => $(id).addEventListener("click", (e) => {
    const b = e.target.closest("button"); if (!b) return;
    state[key] = b.dataset.v; fn();
  });
  segBind("#topSeg", "topMode", () => renderTop(state.rankingCache));
  segBind("#rankSeg", "rankMode", () => renderRankPage(state.rankingCache));
  $("#rankSort").addEventListener("click", () => { state.rankDesc = !state.rankDesc; renderRankPage(state.rankingCache); });

  let timer;
  $("#orderSearch").addEventListener("input", (e) => {
    clearTimeout(timer);
    timer = setTimeout(() => { state.orders.q = e.target.value.trim(); loadOrders(); }, 250);
  });
  $("#orderSide").addEventListener("change", (e) => { state.orders.side = e.target.value; loadOrders(); });
  $("#orderAsset").addEventListener("change", (e) => { state.orders.asset = e.target.value; loadOrders(); });
  $("#orderMore").addEventListener("click", () => loadOrders(true));
  $("#orderList").addEventListener("click", (e) => {
    const row = e.target.closest("[data-oid]"); if (!row) return;
    state.orders.open = state.orders.open === row.dataset.oid ? null : row.dataset.oid;
    renderOrderList();
  });

  $("#refreshBtn").addEventListener("click", async () => {
    try {
      await api("/api/refresh", { method: "POST" });
      $("#refreshBtn").classList.add("spinning");
      pollFetch();
    } catch (err) { alert(err.message); }
  });
}

async function pollFetch() {
  await new Promise((r) => setTimeout(r, 3000));
  await loadMeta();
  if (state.meta.fetching) return pollFetch();
  await loadData(); renderCalendar(); renderView();
}

// ---------- 路由 ----------
const ROUTES = {
  home: { title: "资产盈亏分析", view: "#homeView" },
  ranking: { title: "盈亏排行榜", view: "#rankingView" },
  orders: { title: "订单查询", view: "#ordersView" },
};

async function renderView() {
  const prev = state.route;
  state.route = { "#/ranking": "ranking", "#/orders": "orders" }[location.hash] || "home";
  const r = ROUTES[state.route];
  Object.values(ROUTES).forEach((x) => $(x.view).classList.toggle("hidden", x !== r));
  $("#pageTitle").textContent = r.title;
  document.querySelectorAll("#tabbar a").forEach((el) => el.classList.toggle("active", el.dataset.route === state.route));
  if (prev !== state.route) window.scrollTo(0, 0);
  renderRangeChips();
  if (state.route === "home") {
    await Promise.all([renderSummary(), loadRanking()]);
  } else if (state.route === "ranking") {
    await loadRanking();
  } else {
    await loadOrders();
  }
}

// ---------- 已实现盈亏排行 ----------
const NO_TRADES_HINT = "还没有成交记录。请在 Flex Query 中勾选 Trades（Execution）并重新拉取，详见 README。";

// 快速切换筛选条件时，只采用最后一次请求的结果
const latest = { ranking: 0, orders: 0 };

async function loadRanking() {
  const seq = ++latest.ranking;
  const data = await api(`/api/ranking?${rangeQuery()}`);
  if (seq !== latest.ranking) return;
  state.rankingCache = data;
  if (state.route === "home") renderTop(state.rankingCache);
  else renderRankPage(state.rankingCache);
}

function rankItems(data, mode) {
  const items = (data?.items || []).filter((i) => (mode === "win" ? i.pnl > 0 : i.pnl < 0));
  return mode === "win" ? items : items.reverse();   // 亏损：亏得最多的排前面
}

function rankItemHtml(item, i, maxAbs, numbered) {
  const w = maxAbs ? Math.max(6, (Math.abs(item.pnl) / maxAbs) * 100) : 0;
  const no = numbered ? `<span class="no n${i + 1}">${i + 1}</span>` : "";
  return `<div class="rank-item">
    <div class="bar ${cls(item.pnl)}" style="width:${w.toFixed(1)}%"></div>
    ${no}
    <div class="info"><div>${esc(item.name)}</div><div class="code"><span class="mkt">${esc(item.market)}</span>${esc(item.code)}</div></div>
    <span class="val ${cls(item.pnl)}">${fmtFull(item.pnl)}</span>
  </div>`;
}

function renderTop(data) {
  document.querySelectorAll("#topSeg button").forEach((b) => b.classList.toggle("active", b.dataset.v === state.topMode));
  const all = data?.items || [];
  const best = all[0]?.pnl > 0 ? all[0] : null;
  const worst = all.at(-1)?.pnl < 0 ? all.at(-1) : null;
  const vs = $("#versus");
  if (best || worst) {
    const a = Math.abs(best?.pnl || 0), b = Math.abs(worst?.pnl || 0);
    const share = best && worst ? Math.min(0.72, Math.max(0.28, a / (a + b))) : best ? 1 : 0;
    vs.innerHTML = (best ? `<div class="w" style="flex:${share}"><span>${esc(best.code.length > 8 ? best.name : best.code)}.${esc(best.market)}</span><b>${fmtFull(best.pnl)}</b></div>` : "")
      + (worst ? `<div class="l" style="flex:${1 - share}"><span>${esc(worst.code.length > 8 ? worst.name : worst.code)}.${esc(worst.market)}</span><b>${fmtFull(worst.pnl)}</b></div>` : "");
    vs.classList.remove("hidden");
  } else vs.classList.add("hidden");

  const items = rankItems(data, state.topMode).slice(0, 5);
  const maxAbs = Math.max(0, ...items.map((i) => Math.abs(i.pnl)));
  $("#topList").innerHTML = items.length
    ? items.map((it, i) => rankItemHtml(it, i, maxAbs, true)).join("")
    : `<div class="empty-hint">${state.meta.has_trades ? "该区间没有" + (state.topMode === "win" ? "盈利" : "亏损") + "的平仓记录" : NO_TRADES_HINT}</div>`;
}

function renderRankPage(data) {
  document.querySelectorAll("#rankSeg button").forEach((b) => b.classList.toggle("active", b.dataset.v === state.rankMode));
  const [start, end] = queryBounds();
  const lo = start || data?.first_trade, hi = end || data?.last_trade;
  const fmtCn = (d) => (d ? `${+d.slice(0, 4)} 年 ${+d.slice(5, 7)} 月 ${+d.slice(8, 10)} 日` : "");
  $("#rankRange").textContent = lo ? `${fmtCn(lo)} - ${fmtCn(hi)}` : "";
  $("#rankSortIcon").textContent = state.rankDesc ? "▼" : "▲";

  let items = rankItems(data, state.rankMode);
  if (!state.rankDesc) items = [...items].reverse();
  const maxAbs = Math.max(0, ...items.map((i) => Math.abs(i.pnl)));
  $("#rankList").innerHTML = items.length
    ? items.map((it, i) => rankItemHtml(it, i, maxAbs, false)).join("")
    : `<div class="empty-hint">${state.meta.has_trades ? "该区间没有记录" : NO_TRADES_HINT}</div>`;
  const sum = items.reduce((a, i) => a + i.pnl, 0);
  $("#rankTotal").innerHTML = items.length
    ? `<span>${state.rankMode === "win" ? "盈利" : "亏损"}合计（${items.length} 个标的）</span><b class="${cls(sum)}">${fmtFull(sum)}</b>`
    : "";
  $("#rankTotal").classList.toggle("hidden", !items.length);
}

// ---------- 订单查询 ----------
const fmtPrice = (v) => (Math.abs(v) < 1 ? v.toFixed(4) : v.toFixed(2));
const fmtQty = (v) => v.toLocaleString("en-US", { maximumFractionDigits: 4 });

async function loadOrders(append = false) {
  const o = state.orders;
  const offset = append ? o.offset + PAGE_SIZE : 0;
  const params = new URLSearchParams(rangeQuery());
  if (o.q) params.set("q", o.q);
  if (o.side) params.set("side", o.side);
  if (o.asset) params.set("asset", o.asset);
  params.set("offset", offset); params.set("limit", PAGE_SIZE);
  const seq = ++latest.orders;
  const res = await api(`/api/orders?${params}`);
  if (seq !== latest.orders) return;
  o.offset = offset;
  o.total = res.total;
  o.list = append ? [...o.list, ...res.orders] : res.orders;
  renderOrderList();
}

function renderOrderList() {
  const o = state.orders;
  $("#orderCount").textContent = o.total ? `共 ${o.total} 笔` : "";
  $("#orderMore").classList.toggle("hidden", o.list.length >= o.total);
  if (!o.list.length) {
    $("#orderList").innerHTML = `<div class="empty-hint">${state.meta.has_trades ? "没有符合条件的订单" : NO_TRADES_HINT}</div>`;
    return;
  }
  $("#orderList").innerHTML = o.list.map((x) => {
    const opt = x.asset === "OPT" || x.asset === "FOP";
    const buy = x.side === "BUY";
    const detail = o.open === x.id ? `<div class="order-detail">
        <div><span>账户</span><span>${esc(accountName(x.account_id))}</span></div>
        <div><span>开/平仓</span><span>${x.open_close.includes("C") ? "平仓" : x.open_close.includes("O") ? "开仓" : "--"}</span></div>
        <div><span>成交金额</span><span>${fmtFull(x.amount, false)} ${esc(x.currency)}</span></div>
        <div><span>佣金</span><span>${fmtFull(x.commission, false)}</span></div>
        <div><span>已实现盈亏</span><span class="${cls(x.realized)}">${x.realized ? fmtFull(x.realized) : "--"}</span></div>
        <div><span>成交笔数</span><span>${x.fills}${x.last_date !== x.date ? `（至 ${x.last_date}）` : ""}</span></div>
        ${x.trade_date && x.trade_date !== x.date ? `<div><span>计入交易日</span><span>${esc(x.trade_date)}</span></div>` : ""}
        <div><span>订单类型</span><span>${esc(x.order_type || "--")}</span></div>
        <div><span>交易所</span><span>${esc(x.exchange || "--")}</span></div>
      </div>` : "";
    return `<div class="order-row item" data-oid="${esc(x.id)}">
      <div><div class="t1">${esc(x.name)}</div><div class="t2"><span class="mkt">${esc(x.market)}</span>${esc(x.code)}</div></div>
      <div class="r"><div class="t1">${fmtQty(x.quantity)}${opt ? " 张" : ""}</div><div class="t2 mono">${fmtPrice(x.avg_price)}</div></div>
      <div class="r"><div class="t1 ${buy ? "up" : "down"}">${buy ? "买入" : "卖出"}</div><div class="t2">已成交</div></div>
      <div class="r"><div class="t1 mono date">${x.date.replaceAll("-", ".")}</div><div class="t2 mono">${esc(x.time)}</div></div>
      ${detail}
    </div>`;
  }).join("");
}

// 支持通过 URL 参数打开指定视图，例如 ?view=year&metric=ret&range=1y&day=2026-09-11
function applyUrlParams() {
  const p = new URLSearchParams(location.search);
  if (["month", "year"].includes(p.get("view"))) state.view = p.get("view");
  if (["pnl", "ret"].includes(p.get("metric"))) state.metric = p.get("metric");
  if (["1m", "6m", "ytd", "1y", "all"].includes(p.get("range"))) state.range = p.get("range");
  const day = p.get("day");
  if (/^\d{4}-\d{2}-\d{2}$/.test(day || "")) {
    state.selected = day;
    state.cursor = new Date(+day.slice(0, 4), +day.slice(5, 7) - 1, 1);
  }
}

(async function init() {
  bind();
  applyUrlParams();
  try {
    await loadMeta();
    await loadData();
    renderCalendar();
    window.addEventListener("hashchange", renderView);
    await renderView();
    if (state.meta.fetching) pollFetch();
  } catch (err) {
    $("#banner").textContent = `加载失败：${err.message}`;
    $("#banner").classList.remove("hidden");
  }
})();
