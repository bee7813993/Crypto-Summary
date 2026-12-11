"use strict";

// ---- テーマ初期化 ----
// 金額マスクは描画時に fmtMoney/fmtAmount が maskAmounts を参照するため、
// ここでクラス付与等の初期化は不要（フラグは宣言時に localStorage から復元）。
(function initPrefs() {
  if (localStorage.getItem("cs_theme") === "light") {
    document.documentElement.classList.add("light");
  }
})();

const CURRENCY_SYMBOL = { USD: "$", JPY: "¥", EUR: "€", GBP: "£" };
const SMALL_THRESHOLD = { USD: 0.01, EUR: 0.01, GBP: 0.01, JPY: 1 };
const PALETTE = [
  "#8957e5", "#a371f7", "#bc8cff", "#d2b3ff", "#2f81f7",
  "#39c5cf", "#3fb950", "#e3b341", "#f0883e", "#db61a2",
];
const OTHER_COLOR = "#6e7681";

const DASH_TOP = 5; // ダッシュボードのプレビュー件数（全件は専用ページ）

let allocChart = null;
let lastAssetsData = null; // /api/summary の最新結果（資産別ページの再描画用）
let showSmall = false;
let maskAmounts = localStorage.getItem("cs_mask") === "1";

// 推移グラフのインスタンスと状態
// 暗号資産アイコンURL（/api/coin-icons から取得してキャッシュ）
let _coinIcons = {};
async function _loadCoinIcons() {
  try {
    _coinIcons = await fetchJSON("/api/coin-icons");
  } catch (_) { /* ネットワーク失敗時はアイコンなしで続行 */ }
}

let _histChart = null;
let _acctHistChart = null;
let _assetHistChart = null;
let _dashHistRange = localStorage.getItem("cs_dash_range") || "90d";
let _acctHistRange = localStorage.getItem("cs_acct_range") || "90d";
let _assetHistRange = localStorage.getItem("cs_asset_range") || "90d";
// 資産詳細の推移グラフで表示する指標: "price"（価格）| "value"（評価額・既定）| "balance"（保有数）
let _assetHistMetric = ["price", "balance"].includes(localStorage.getItem("cs_asset_metric"))
  ? localStorage.getItem("cs_asset_metric") : "value";
let _acctHistName = null;
let _assetHistSymbol = null;

// ---- ユーティリティ ----

function fmtMoney(value, currency) {
  if (maskAmounts) return (CURRENCY_SYMBOL[currency] || "") + "●●●●●";
  const sym = CURRENCY_SYMBOL[currency] || "";
  const n = Number(value);
  return sym + n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

// JPY 専用: 億・万・円 単位のサブ表示用
function fmtJpy(value) {
  if (maskAmounts) return "¥●●●●●";
  const n = Math.round(Number(value));
  if (n === 0) return "0円";
  const oku = Math.floor(n / 100_000_000);
  const manPart = n % 100_000_000;
  const man = Math.floor(manPart / 10_000);
  const yen = manPart % 10_000;
  let str = "";
  if (oku > 0) str += oku + "億";
  if (man > 0) str += man + "万";
  if (yen > 0 || str === "") str += yen + "円";
  else str += "円";
  return str;
}

// 前日比。value / prevValue はどちらも文字列（Decimal 由来）または null。
// 基準が無い・0 のときは null を返し、呼び出し側で「-」を出す。
// prev が 0 になるのは売買が相殺した場合などで、null（判らない）とは別の状態。
function dayChange(value, prevValue) {
  if (value == null || prevValue == null) return null;
  const v = Number(value), p = Number(prevValue);
  if (!isFinite(v) || !isFinite(p) || p === 0) return null;
  return { diff: v - p, pct: ((v - p) / Math.abs(p)) * 100 };
}

function changeClass(diff) {
  return diff > 0 ? "chg-up" : diff < 0 ? "chg-down" : "chg-flat";
}

// 前日比の % 表記。金額と違い構成比と同じ扱いでマスクしない。
function fmtChangePct(pct) {
  return (pct >= 0 ? "+" : "-") + Math.abs(pct).toFixed(2) + "%";
}

// 前日比の金額表記。fmtMoney 経由なので金額マスクに追従する。
function fmtChangeMoney(diff, currency) {
  return (diff >= 0 ? "+" : "-") + fmtMoney(Math.abs(diff), currency);
}

// テーブルセル用: % のみ（金額は詳細トグルに出す）。基準日を tooltip に入れる。
function changeCellHtml(asset) {
  const chg = dayChange(asset.value, asset.prev_value);
  if (!chg) return '<span class="muted">-</span>';
  const title = asset.prev_date ? ` title="${escapeHtml(asset.prev_date)}"` : "";
  return `<span class="${changeClass(chg.diff)}"${title}>${fmtChangePct(chg.pct)}</span>`;
}

// 詳細トグル用: 金額 + %。
function changeDetailText(asset, currency) {
  const chg = dayChange(asset.value, asset.prev_value);
  if (!chg) return "-";
  return fmtChangeMoney(chg.diff, currency) + " (" + fmtChangePct(chg.pct) + ")";
}

// 前日比の基準日。資産ごとに欠測日が違いうるので、最も新しい基準日を代表に使う。
function prevBasisDate(assets) {
  let best = null;
  (assets || []).forEach((a) => {
    if (a.prev_date && (best === null || a.prev_date > best)) best = a.prev_date;
  });
  return best;
}

// 通貨セレクトのオプションに完全名を付与する
const _CURRENCY_LABELS = {
  ja: { USD: "USD　米ドル", JPY: "JPY　日本円", EUR: "EUR　ユーロ", GBP: "GBP　英ポンド" },
  en: { USD: "USD  US Dollar", JPY: "JPY  Japanese Yen", EUR: "EUR  Euro", GBP: "GBP  Pound Sterling" },
};
function _syncCurrencyLabels() {
  const sel = document.getElementById("currency");
  if (!sel) return;
  const labels = _CURRENCY_LABELS[_lang] || _CURRENCY_LABELS.ja;
  [...sel.options].forEach((opt) => {
    opt.textContent = labels[opt.value] || opt.value;
  });
}

function coinIconHtml(symbol) {
  const url = _coinIcons[symbol.toUpperCase()];
  if (!url) return `<span class="coin-icon-fallback">${escapeHtml(symbol.charAt(0))}</span>`;
  return `<img class="coin-icon" src="${escapeHtml(url)}" alt="${escapeHtml(symbol)}" loading="lazy">`;
}

function assetNameHtml(symbol, swatchHtml = "") {
  return `<span class="asset-name">${swatchHtml}${coinIconHtml(symbol)}<span class="asset-label">${escapeHtml(symbol)}</span></span>`;
}

function fmtAmount(value) {
  if (maskAmounts) return "●●●●●";
  return Number(value).toLocaleString(undefined, { maximumFractionDigits: 8 });
}

// ダッシュボード用: 有効数字を制限して長大な桁を抑える（既定7桁）
function fmtAmountSig(value, sig = 7) {
  if (maskAmounts) return "●●●●●";
  const n = Number(value);
  if (!isFinite(n) || n === 0) return fmtAmount(value);
  const rounded = Number(n.toPrecision(sig));
  return rounded.toLocaleString(undefined, { maximumFractionDigits: 20 });
}

// 単価用。暗号資産は 1 未満の価格（DOGE の $0.1234、SHIB の $0.00001234 など）が
// 多く、小数 2 桁では 0 に潰れるので、1 未満は有効数字 4 桁で出す
// （Asset Summary の fmtPrice に当たる。あちらは株価・基準価額向けに小数 4 桁まで）。
function fmtPrice(value, currency) {
  if (maskAmounts) return (CURRENCY_SYMBOL[currency] || "") + "●●●●●";
  const n = Number(value);
  const digits = n !== 0 && Math.abs(n) < 1
    ? { maximumSignificantDigits: 4 }
    : { maximumFractionDigits: 2 };
  return (CURRENCY_SYMBOL[currency] || "") + n.toLocaleString(undefined, digits);
}

// 軸ラベル用の短縮表記。スマホの狭い描画域で「$12,000.00」級のラベルが
// プロット幅を食い潰すのを防ぐ（JPY は億/万、他通貨は compact 表記）。
// Asset Summary の fmtMoneyShort と同じ規則。
function fmtMoneyShort(value, currency) {
  const n = Number(value);
  if (maskAmounts || !isFinite(n)) return fmtMoney(value, currency);
  const sign = n < 0 ? "−" : "";
  const abs = Math.abs(n);
  if (currency === "JPY") {
    if (abs >= 100_000_000) {
      const oku = abs / 100_000_000;
      return sign + "¥" + (oku >= 10 ? Math.round(oku).toLocaleString() : oku.toFixed(1)) + "億";
    }
    if (abs >= 10_000) return sign + "¥" + Math.round(abs / 10_000).toLocaleString() + "万";
    return fmtMoney(value, currency);
  }
  if (abs >= 10_000) {
    return sign + (CURRENCY_SYMBOL[currency] || "") +
      abs.toLocaleString(undefined, { notation: "compact", maximumFractionDigits: 1 });
  }
  return fmtMoney(value, currency);
}

// 狭い画面の縦軸用: 桁の大きい数量を「144万」「1.4M」に畳む（fmtMoneyShort の数量版）
function fmtAmountShort(value) {
  const n = Number(value);
  if (maskAmounts || !isFinite(n) || Math.abs(n) < 10_000) return fmtAmount(value);
  return n.toLocaleString(undefined, { notation: "compact", maximumFractionDigits: 1 });
}

function fmtDate(iso) {
  return new Date(iso).toLocaleString("ja-JP", {
    year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit",
  });
}

/**
 * モバイルで折りたたまれた列の詳細を展開するトグルセルを行末に追加する。
 * details: [{label: string, value: string (HTML可)}]
 */
function _appendDetailToggle(tr, details) {
  const td = document.createElement("td");
  td.className = "detail-toggle-cell";
  const btn = document.createElement("button");
  btn.className = "detail-toggle-btn";
  btn.textContent = "▶";
  btn.setAttribute("aria-expanded", "false");
  btn.addEventListener("click", () => {
    const expanded = btn.getAttribute("aria-expanded") === "true";
    btn.setAttribute("aria-expanded", String(!expanded));
    btn.textContent = expanded ? "▶" : "▼";
    const next = tr.nextElementSibling;
    if (next && next.classList.contains("detail-row")) {
      next.remove();
    } else {
      const dtr = document.createElement("tr");
      dtr.className = "detail-row";
      const dtd = document.createElement("td");
      dtd.colSpan = 99;
      dtd.innerHTML = `<dl>${details.map((d) =>
        `<dt>${d.label}</dt><dd>${d.value}</dd>`
      ).join("")}</dl>`;
      dtr.appendChild(dtd);
      tr.after(dtr);
    }
  });
  td.appendChild(btn);
  tr.appendChild(td);
}

// 年月日のみ（取引期間の表示用）。
function fmtDateOnly(iso) {
  return new Date(iso).toLocaleDateString("ja-JP", {
    year: "numeric", month: "2-digit", day: "2-digit",
  });
}

// first_ts〜last_ts を「YYYY/MM/DD 〜 YYYY/MM/DD」形式で返す（無ければ "-"）。
function fmtPeriod(firstTs, lastTs) {
  if (!firstTs || !lastTs) return "-";
  return `${fmtDateOnly(firstTs)} 〜 ${fmtDateOnly(lastTs)}`;
}

/** アプリの公開位置を基準に URL を解決する（サブパス配信への対応）。
 *
 * サーバーが index.html に <base href="/crypto/"> のような基準を差し込むので、
 * 先頭の / を落として document.baseURI 基準で解決すれば、ルート直下でも
 * サブパスでも同じコードで正しい URL になる。base はパスだけなので、
 * スキームとホストは今開いているページのものが使われる（https のページから
 * http を読みにいってしまう事故が起きない）。
 */
function apiUrl(path) {
  return new URL(String(path).replace(/^\/+/, ""), document.baseURI).toString();
}

async function fetchJSON(url) {
  const res = await fetch(apiUrl(url));
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

// 同期は成功したが一部チェーンが取れなかったときの注意書き。
// 取引が欠けたまま「成功」とだけ出すと欠落に気づけないため必ず添える。
function syncWarningHtml(warnings) {
  if (!warnings || warnings.length === 0) return "";
  const detail = escapeHtml(warnings.join(" / "));
  return `<div class="sync-detail warn">${t("status.syncWarning", { detail })}</div>`;
}

// 取引種別の表示名。英語表示時は txtype.* で翻訳し、日本語時はバックエンド由来の type_ja を使う。
function _txTypeLabel(tx) {
  if (_lang === "ja") return tx.type_ja || tx.type;
  const key = "txtype." + tx.type;
  const translated = t(key);
  return translated === key ? (tx.type_ja || tx.type) : translated;
}

function chartTheme() {
  const s = getComputedStyle(document.documentElement);
  const g = (v) => s.getPropertyValue(v).trim();
  return {
    tick: g("--text-dim"),
    grid: g("--border"),
    tooltipBg: g("--bg-elev"),
    tooltipBorder: g("--border"),
    tooltipTitle: g("--text"),
    tooltipBody: g("--text-dim"),
  };
}

// ---- テーマ切替 ----

function _syncThemeBtn() {
  const btn = document.getElementById("theme-toggle");
  if (!btn) return;
  const isLight = document.documentElement.classList.contains("light");
  btn.textContent = isLight ? "🌙" : "☀";
  btn.title = isLight ? t("toggle.toDark") : t("toggle.toLight");
}

document.getElementById("theme-toggle").addEventListener("click", () => {
  const isLight = document.documentElement.classList.toggle("light");
  localStorage.setItem("cs_theme", isLight ? "light" : "dark");
  _syncThemeBtn();
  router();
});

// ---- 金額マスク切替 ----

function _syncMaskBtn() {
  const btn = document.getElementById("mask-toggle");
  if (!btn) return;
  btn.textContent = maskAmounts ? "🔒" : "👁";
  btn.title = maskAmounts ? t("toggle.maskOff") : t("toggle.maskOn");
}

// マスクモードのときはサイドバーのGoogleアカウント情報（名前・メール・
// アバター）をぼかして個人情報を隠す。
function _syncUserMask() {
  const info = document.getElementById("user-info");
  if (!info) return;
  info.classList.toggle("masked", maskAmounts);
}

function _syncLangBtn() {
  const btn = document.getElementById("lang-toggle");
  if (!btn) return;
  btn.textContent = t("toggle.langBtn");
  btn.title = t("toggle.langTitle");
}

document.getElementById("lang-toggle").addEventListener("click", () => {
  setLang(_lang === "ja" ? "en" : "ja");
  _syncThemeBtn();
  _syncMaskBtn();
  _syncLangBtn();
  _syncCurrencyLabels();
  router();
});

document.getElementById("mask-toggle").addEventListener("click", () => {
  maskAmounts = !maskAmounts;
  localStorage.setItem("cs_mask", maskAmounts ? "1" : "0");
  _syncMaskBtn();
  _syncUserMask();
  // HTML の金額表示・グラフのテキストを再描画して一括で反映する。
  router();
});

// ---- ページナビゲーション ----

const PAGES = ["dashboard", "accounts", "assets", "transactions", "import", "admin"];

// ---- ハッシュルーター ----
// URL ハッシュに状態を全て持たせ、リロード・ブックマーク・進む/戻るで復元可能にする。
//   #dashboard
//   #accounts                         （口座一覧）
//   #accounts/detail?name=bitFlyer    （口座詳細）
//   #assets                           （資産一覧）
//   #assets/detail?name=BTC           （資産詳細）
//   #transactions?account=..&asset=..&since=..&until=..&page=2
//   #import

function _encodeParams(obj) {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(obj || {})) {
    if (v != null && v !== "") p.set(k, v);
  }
  const s = p.toString();
  return s ? "?" + s : "";
}

function buildHash(page, sub, params) {
  let h = page;
  if (sub) h += "/" + sub;
  h += _encodeParams(params);
  return h;
}

function parseHash() {
  const raw = location.hash.replace(/^#/, "");
  if (!raw) return { page: "dashboard", sub: null, params: {} };
  const qIdx = raw.indexOf("?");
  const path = qIdx >= 0 ? raw.slice(0, qIdx) : raw;
  const query = qIdx >= 0 ? raw.slice(qIdx + 1) : "";
  const [page, sub] = path.split("/");
  const params = {};
  new URLSearchParams(query).forEach((v, k) => { params[k] = v; });
  return { page: PAGES.includes(page) ? page : "dashboard", sub: sub || null, params };
}

// 現在の URL ハッシュを読み取って画面を描画する（唯一の描画起点）。
function router() {
  const { page, sub, params } = parseHash();
  activatePage(page);

  if (page === "dashboard") {
    load();
  } else if (page === "accounts") {
    if (sub === "detail" && params.name) {
      showAccountDetail(params.name);
    } else {
      showAccountsList();
      loadAccountsPage();
    }
  } else if (page === "assets") {
    if (sub === "detail" && params.name) {
      showAssetDetail(params.name);
    } else {
      showAssetsList();
      loadAssetsPage();
    }
  } else if (page === "transactions") {
    loadTransactionsPage(
      params.account || null, params.asset || null,
      params.since || null, params.until || null,
      Number(params.page) || 1,
    );
  } else if (page === "import") {
    loadImportPage();
  } else if (page === "admin") {
    loadAdminPage();
  }
}

// ハッシュを更新して描画する（pushState は popstate を発火しないので明示的に router を呼ぶ）。
function navigate(page, sub = null, params = null) {
  history.pushState(null, "", "#" + buildHash(page, sub, params));
  router();
}

document.querySelectorAll(".nav-link[data-page]").forEach((a) => {
  a.addEventListener("click", (e) => {
    e.preventDefault();
    navigate(a.dataset.page);
  });
});

// 進む/戻るは URL から状態を再構築する。
window.addEventListener("popstate", router);

function activatePage(name) {
  PAGES.forEach((p) => {
    const el = document.getElementById(`page-${p}`);
    if (el) el.classList.toggle("hidden", p !== name);
  });
  document.querySelectorAll(".nav-link[data-page]").forEach((a) => {
    a.classList.toggle("active", a.dataset.page === name);
  });
}

function navigateToAssetDetail(symbol) {
  navigate("assets", "detail", { name: symbol });
}

function navigateToAccountDetail(name) {
  navigate("accounts", "detail", { name });
}

function navigateToTransactions({ account = null, asset = null, since = null, until = null, page = 1 } = {}) {
  navigate("transactions", null, { account, asset, since, until, page: page > 1 ? page : null });
}

// ---- ダッシュボード ----

function renderWarnings(warnings) {
  const el = document.getElementById("warnings");
  if (!warnings || warnings.length === 0) {
    el.classList.add("hidden");
    el.innerHTML = "";
    return;
  }
  el.classList.remove("hidden");
  el.innerHTML = "⚠ " + warnings.map((w) => escapeHtml(w)).join("<br>⚠ ");
}

function isSmall(asset, currency) {
  if (!asset.has_price || asset.value === null) return true;
  const th = SMALL_THRESHOLD[currency] ?? 0.01;
  return Math.abs(Number(asset.value)) <= th;
}

function buildChartSlices(priced, total) {
  const slices = [];
  let otherValue = 0;
  const colorByAsset = {};

  priced.forEach((a) => {
    const v = Number(a.value);
    const pct = total > 0 ? (v / total) * 100 : 0;
    if (pct < 1) {
      otherValue += v;
    } else {
      slices.push({ label: a.asset, value: v, balance: a.balance });
    }
  });

  slices.sort((x, y) => y.value - x.value);
  slices.forEach((s, i) => {
    s.color = PALETTE[i % PALETTE.length];
    colorByAsset[s.label] = s.color;
  });

  if (otherValue > 0) {
    slices.push({ label: t("label.other"), value: otherValue, color: OTHER_COLOR });
  }
  return { slices, colorByAsset };
}

function renderSummary(data) {
  const cur = data.currency;
  const total = Number(data.total_value) || 0;

  document.getElementById("total-value").textContent = fmtMoney(data.total_value, cur);
  const jpyEl = document.getElementById("total-jpy");
  if (jpyEl) {
    if (cur === "JPY") {
      jpyEl.textContent = fmtJpy(data.total_value);
      jpyEl.classList.remove("hidden");
    } else {
      jpyEl.classList.add("hidden");
    }
  }
  document.getElementById("total-sub").textContent =
    t("dash.assetsSummary", { count: data.asset_count, priced: data.priced_count });

  const chgEl = document.getElementById("total-day-change");
  if (chgEl) {
    const chg = dayChange(data.total_value, data.total_prev_value);
    if (chg) {
      chgEl.textContent = fmtChangeMoney(chg.diff, cur) + " (" + fmtChangePct(chg.pct) + ")";
      chgEl.className = "hero-change " + changeClass(chg.diff);
      const basis = prevBasisDate(data.assets);
      chgEl.title = basis ? t("label.dayChangeBasis", { date: basis }) : "";
    } else {
      chgEl.className = "hero-change hidden";
      chgEl.textContent = "";
    }
  }
  document.getElementById("generated").textContent =
    t("status.updatedAt", { time: new Date(data.generated_at).toLocaleString() });

  const priced = data.assets.filter((a) => a.has_price && a.value !== null);
  const { slices, colorByAsset } = buildChartSlices(priced, total);

  // ダッシュボードは上位のみのプレビュー（全件・少額トグルは「資産別」ページ）
  const tbody = document.querySelector("#assets-table tbody");
  tbody.innerHTML = "";
  data.assets.slice(0, DASH_TOP).forEach((a) => {
    const pct = a.value && total > 0 ? (Number(a.value) / total) * 100 : null;
    const color = colorByAsset[a.asset] || (a.has_price ? OTHER_COLOR : "transparent");
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td class="clickable-cell" data-action="asset-detail">
        ${assetNameHtml(a.asset, `<span class="swatch" style="background:${color}"></span>`)}
      </td>
      <td class="num">${fmtAmountSig(a.balance)}</td>
      <td class="num">${a.price ? fmtMoney(a.price, cur) : '<span class="muted">-</span>'}</td>
      <td class="num">${a.value ? fmtMoney(a.value, cur) : '<span class="muted">-</span>'}</td>
      <td class="num">${changeCellHtml(a)}</td>
      <td class="num">${pct !== null ? pct.toFixed(1) + "%" : '<span class="muted">-</span>'}</td>
      <td><button class="tx-link-btn" data-asset="${escapeHtml(a.asset)}">${t("btn.txHistoryShort")}</button></td>
    `;
    tr.querySelector("[data-action='asset-detail']").addEventListener("click", () =>
      navigateToAssetDetail(a.asset));
    tr.querySelector(".tx-link-btn").addEventListener("click", (e) => {
      e.stopPropagation();
      navigateToTransactions({ asset: a.asset });
    });
    _appendDetailToggle(tr, [
      { label: t("th.price"), value: a.price ? fmtMoney(a.price, cur) : "-" },
      { label: t("th.value"), value: a.value ? fmtMoney(a.value, cur) : "-" },
      { label: t("th.dayChange"), value: changeDetailText(a, cur) },
      { label: t("th.alloc"), value: pct !== null ? pct.toFixed(1) + "%" : "-" },
    ]);
    tbody.appendChild(tr);
  });

  const moreAssets = document.getElementById("assets-more");
  if (moreAssets) {
    moreAssets.textContent = t("dash.showAllAssets");
    moreAssets.style.display = data.assets.length > DASH_TOP ? "" : "none";
  }

  renderChart(slices, cur, total);
  renderWarnings(data.warnings);
}

function renderSources(data) {
  const cur = data.currency;
  const tbody = document.querySelector("#sources-table tbody");
  tbody.innerHTML = "";
  data.sources.slice(0, DASH_TOP).forEach((s) => {
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td class="clickable-cell" data-action="account-detail">
        ${escapeHtml(s.source)} <span class="row-arrow">›</span>
      </td>
      <td class="num">${s.tx_count}</td>
      <td class="num">${fmtMoney(s.total_value, cur)}</td>
      <td><button class="tx-link-btn" data-account="${escapeHtml(s.source)}">${t("btn.txHistoryShort")}</button></td>
    `;
    tr.querySelector("[data-action='account-detail']").addEventListener("click", () =>
      navigateToAccountDetail(s.source));
    tr.querySelector(".tx-link-btn").addEventListener("click", (e) => {
      e.stopPropagation();
      navigateToTransactions({ account: s.source });
    });
    tbody.appendChild(tr);
  });

  const moreSources = document.getElementById("sources-more");
  if (moreSources) {
    moreSources.textContent = t("dash.showAllAccounts", { count: data.sources.length });
    moreSources.style.display = data.sources.length > DASH_TOP ? "" : "none";
  }
}

// ---- チャート ----

// Canvas 内に描画する画像のプリロードキャッシュ。
// crossOrigin は付けない: CoinGecko CDN は CORS ヘッダーを返さないため、
// anonymous 指定だと読み込み自体が失敗する。表示目的の drawImage は
// canvas が汚染されても問題ない（ピクセル読み取りはしないため）。
const _imgCache = new Map();
function _getImg(url) {
  if (_imgCache.has(url)) return _imgCache.get(url);
  const img = new Image();
  img.onload = () => { if (allocChart) allocChart.draw(); };
  img.src = url;
  _imgCache.set(url, img);
  return img;
}

// 円形クリップしてアイコン画像を Canvas に描画するヘルパー。
function _drawCircleIcon(ctx, img, cx, cy, r) {
  if (!img.complete || !img.naturalWidth) return;
  ctx.save();
  ctx.beginPath();
  ctx.arc(cx, cy, r, 0, Math.PI * 2);
  ctx.clip();
  ctx.drawImage(img, cx - r, cy - r, r * 2, r * 2);
  ctx.restore();
}

const centerTextPlugin = {
  id: "centerText",
  afterDraw(chart) {
    const { ctx, chartArea } = chart;
    if (!chartArea) return;
    const cx = (chartArea.left + chartArea.right) / 2;
    const cy = (chartArea.top + chartArea.bottom) / 2;
    const cur = chart.$currency;
    const total = chart.$total || 0;
    const FONT = "-apple-system, 'Noto Sans JP', sans-serif";
    const ICON_R = 14; // アイコン半径 px

    let title, sub, amount, iconUrl;
    const idx = chart.$activeIndex;
    if (idx != null && chart.data.labels[idx] != null) {
      const val = chart.data.datasets[0].data[idx];
      const pct = total > 0 ? ((val / total) * 100).toFixed(1) + "%" : "";
      title = chart.data.labels[idx];
      sub = fmtMoney(val, cur) + (pct ? `  (${pct})` : "");
      const bal = (chart.$balances || [])[idx];
      if (bal != null && bal !== "") amount = fmtAmountSig(bal) + " " + title;
      iconUrl = _coinIcons[title.toUpperCase()];
    } else {
      title = t("label.total");
      sub = fmtMoney(total, cur);
    }

    const hasIcon = !!iconUrl;
    // アイコンあり: icon → title → sub → amount の4段レイアウト
    // アイコンなし: title → sub (→ amount) の2/3段レイアウト
    const blockH = hasIcon ? (ICON_R * 2 + 4 + 17 + 6 + 19 + (amount ? 18 : 0)) : (17 + 6 + 19 + (amount ? 18 : 0));
    let top = cy - blockH / 2;

    ctx.save();
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    const th = chartTheme();
    const isLight = document.documentElement.classList.contains("light");
    const outlineColor = isLight ? "rgba(255,255,255,0.9)" : "rgba(0,0,0,0.55)";

    // テキストに縁取りを付けてドーナツ色への被りを防ぐ
    function drawOutlinedText(text, x, y, fillColor, lineW) {
      ctx.lineWidth = lineW;
      ctx.lineJoin = "round";
      ctx.strokeStyle = outlineColor;
      ctx.strokeText(text, x, y);
      ctx.fillStyle = fillColor;
      ctx.fillText(text, x, y);
    }

    if (hasIcon) {
      const img = _getImg(iconUrl);
      _drawCircleIcon(ctx, img, cx, top + ICON_R, ICON_R);
      top += ICON_R * 2 + 4;
    }

    ctx.font = `600 15px ${FONT}`;
    drawOutlinedText(title, cx, top, th.tooltipTitle, 4);
    top += 17 + 6;

    ctx.font = `700 17px ${FONT}`;
    drawOutlinedText(sub, cx, top, th.tooltipTitle, 4);
    top += 19;

    if (amount) {
      ctx.font = `500 11px ${FONT}`;
      drawOutlinedText(amount, cx, top, th.tick, 3);
    }

    ctx.restore();
  },
};

function renderChart(slices, currency, total) {
  const ctx = document.getElementById("alloc-chart");
  if (allocChart) allocChart.destroy();
  if (slices.length === 0) {
    ctx.getContext("2d").clearRect(0, 0, ctx.width, ctx.height);
    return;
  }

  allocChart = new Chart(ctx, {
    type: "doughnut",
    data: {
      labels: slices.map((s) => s.label),
      datasets: [{
        data: slices.map((s) => s.value),
        backgroundColor: slices.map((s) => s.color),
        borderWidth: 0,
        hoverOffset: 6,
      }],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      cutout: "68%",
      plugins: {
        legend: { display: false },
        tooltip: { enabled: false },
      },
      onHover(evt, elements) {
        const idx = elements.length ? elements[0].index : null;
        if (allocChart.$activeIndex !== idx) {
          allocChart.$activeIndex = idx;
          allocChart.draw();
        }
      },
    },
    plugins: [centerTextPlugin],
  });
  allocChart.$currency = currency;
  allocChart.$total = total;
  allocChart.$activeIndex = null;
  allocChart.$balances = slices.map((s) => s.balance);
}

function renderLegend(slices, currency, total) {
  const el = document.getElementById("chart-legend");
  if (!el) return;
  el.innerHTML = "";
  slices.forEach((s, i) => {
    const pct = total > 0 ? (s.value / total) * 100 : 0;
    const row = document.createElement("div");
    row.className = "legend-item";
    const balText = (s.balance != null && s.balance !== "")
      ? `<span class="legend-balance">${fmtAmountSig(s.balance)} ${escapeHtml(s.label)}</span>`
      : "";
    row.innerHTML = `
      <span class="legend-swatch" style="background:${s.color}"></span>
      ${coinIconHtml(s.label)}
      <span class="legend-name">${escapeHtml(s.label)}</span>
      <span class="legend-pct">${pct.toFixed(1)}%</span>
      <span class="legend-value">${fmtMoney(s.value, currency)}${balText}</span>
    `;
    row.addEventListener("mouseenter", () => setChartActive(i));
    row.addEventListener("mouseleave", () => setChartActive(null));
    el.appendChild(row);
  });
}

function setChartActive(idx) {
  if (!allocChart) return;
  if (allocChart.$activeIndex !== idx) {
    allocChart.$activeIndex = idx;
    allocChart.draw();
  }
}

// ---- 推移グラフ ----

// opts.metric: "value"（評価額・既定）| "balance"（保有数量）| "price"（価格）。
// balance と price は 1 資産のグラフ（資産詳細）だけ
function renderHistoryChart(canvasId, points, currency, existingChart, opts = {}) {
  const canvas = document.getElementById(canvasId);
  if (!canvas) return null;
  if (existingChart) existingChart.destroy();

  const emptyEl = canvas.parentElement.querySelector(".history-empty");

  if (!points || points.length < 2) {
    canvas.style.display = "none";
    if (emptyEl) emptyEl.classList.remove("hidden");
    return null;
  }
  canvas.style.display = "";
  if (emptyEl) emptyEl.classList.add("hidden");

  const isBalance = opts.metric === "balance";
  const isPrice = opts.metric === "price";
  const labels = points.map((p) => p.t);
  const values = points.map((p) => Number(isBalance ? p.balance : isPrice ? p.price : p.value));
  const balances = points.map((p) => (p.balance != null ? p.balance : null));

  // 狭い描画域（スマホ縦持ちなど）では日付を "MM-DD" に短縮し、本数も減らす。
  // フル表記のままだと "2026-08-17" が隣とくっついて読めない。完全な日付は
  // ツールチップで見られる。非表示中は clientWidth が 0 になるので画面幅で代用。
  // （Asset Summary の推移グラフと同じ規則）
  const wrapW = canvas.parentElement ? canvas.parentElement.clientWidth : 0;
  const narrow = (wrapW > 0 ? wrapW : window.innerWidth) < 480;
  // 縦軸の目盛りは狭い画面で短縮し、ツールチップは常に完全な表記にする
  const fmtTick = (v) => {
    if (isBalance) return narrow ? fmtAmountShort(v) : fmtAmount(v);
    if (isPrice) return fmtPrice(v, currency);
    return narrow ? fmtMoneyShort(v, currency) : fmtMoney(v, currency);
  };
  const fmtTip = (v) =>
    (isBalance ? fmtAmount(v) : isPrice ? fmtPrice(v, currency) : fmtMoney(v, currency));

  const th = chartTheme();
  return new Chart(canvas, {
    type: "line",
    data: {
      labels,
      datasets: [{
        data: values,
        borderColor: "#2f81f7",
        backgroundColor(ctx) {
          const area = ctx.chart.chartArea;
          if (!area) return "rgba(47,129,247,0.15)";
          const g = ctx.chart.ctx.createLinearGradient(0, area.top, 0, area.bottom);
          g.addColorStop(0, "rgba(47,129,247,0.25)");
          g.addColorStop(1, "rgba(47,129,247,0)");
          return g;
        },
        fill: true,
        tension: 0.3,
        // 保有数量は取引のあった日に段差で変わる。曲線でつなぐと取引の前から
        // 増減し始めたように見え、0 を割り込むこともあるので階段で描く。
        stepped: isBalance,
        pointRadius: 0,
        pointHoverRadius: 4,
        borderWidth: 2,
      }],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: "index", intersect: false },
      scales: {
        x: {
          ticks: {
            color: th.tick,
            font: { size: 11 },
            maxTicksLimit: narrow ? 4 : 8,
            maxRotation: 0,
            callback(v) {
              const label = String(this.getLabelForValue(v));
              return narrow ? label.replace(/^\d{4}-/, "") : label;
            },
          },
          grid: { color: th.grid },
          border: { display: false },
        },
        y: {
          // 保有数量は 0 からの量として見せる（軸を切ると、少しの買い増しが
          // 倍増のように見える）。評価額・価格は変動が見えるよう従来どおり自動
          beginAtZero: isBalance,
          ticks: {
            color: th.tick,
            font: { size: 11 },
            callback(v) { return fmtTick(v); },
          },
          grid: { color: th.grid },
          border: { display: false },
        },
      },
      plugins: {
        legend: { display: false },
        tooltip: {
          backgroundColor: th.tooltipBg,
          borderColor: th.tooltipBorder,
          borderWidth: 1,
          titleColor: th.tooltipTitle,
          bodyColor: th.tooltipBody,
          padding: 10,
          callbacks: {
            title: ([item]) => item.label,
            label: (item) => "  " + fmtTip(item.parsed.y),
            afterLabel: (item) => {
              if (isBalance || isPrice) return undefined;
              const bal = balances[item.dataIndex];
              return bal != null ? "  " + fmtAmount(bal) : undefined;
            },
          },
        },
      },
    },
  });
}

function _setRangeActive(tabsId, range) {
  const tabs = document.getElementById(tabsId);
  if (!tabs) return;
  tabs.querySelectorAll(".range-tab").forEach((btn) =>
    btn.classList.toggle("active", btn.dataset.range === range));
}

// グラフ（canvasId）ごとの最新リクエスト番号。レンジや指標を続けて切り替えると、
// 先に投げた遅いリクエスト（評価額は価格取得を挟む）が後から返ってきて、
// 選択中とは違う内容でグラフを上書きしてしまう。最新以外の応答は捨てる。
const _histReqSeq = {};

// opts.metric: API に渡し、応答の metric で renderHistoryChart が描き分ける
async function _fetchHistAndRender(scope, range, canvasId, loadingId, unpricedId, getRef, setRef, opts = {}) {
  const seq = (_histReqSeq[canvasId] || 0) + 1;
  _histReqSeq[canvasId] = seq;
  const isStale = () => _histReqSeq[canvasId] !== seq;

  const currency = document.getElementById("currency").value;
  const loading = document.getElementById(loadingId);
  const unpricedEl = document.getElementById(unpricedId);
  const metric = opts.metric || "value";
  if (loading) loading.classList.remove("hidden");
  try {
    const data = await fetchJSON(
      `/api/portfolio-history?scope=${encodeURIComponent(scope)}&range=${range}&currency=${currency}&metric=${metric}`
    );
    if (isStale()) return;
    // サーバーが実際に使った指標で描く（asset 以外のスコープでは value に丸められる）
    setRef(renderHistoryChart(canvasId, data.points, currency, getRef(),
      { metric: data.metric || "value" }));
    if (unpricedEl) {
      if (data.is_partial) {
        unpricedEl.textContent = t("label.historyPartial");
        unpricedEl.classList.remove("hidden");
      } else {
        unpricedEl.classList.add("hidden");
      }
    }
  } catch (e) {
    if (isStale()) return;
    console.warn("[crypto-summary] portfolio history:", e);
    setRef(renderHistoryChart(canvasId, [], currency, getRef()));
  } finally {
    if (loading && !isStale()) loading.classList.add("hidden");
  }
}

function loadDashHistoryChart(range) {
  _dashHistRange = range || _dashHistRange;
  localStorage.setItem("cs_dash_range", _dashHistRange);
  _setRangeActive("dash-range-tabs", _dashHistRange);
  return _fetchHistAndRender(
    "total", _dashHistRange,
    "history-chart", "history-loading", "history-unpriced",
    () => _histChart, (c) => { _histChart = c; }
  );
}

function loadAcctHistoryChart(name, range) {
  if (name != null) _acctHistName = name;
  if (range != null) _acctHistRange = range;
  if (!_acctHistName) return;
  localStorage.setItem("cs_acct_range", _acctHistRange);
  _setRangeActive("acct-range-tabs", _acctHistRange);
  return _fetchHistAndRender(
    `account:${_acctHistName}`, _acctHistRange,
    "acct-history-chart", "acct-history-loading", "acct-history-unpriced",
    () => _acctHistChart, (c) => { _acctHistChart = c; }
  );
}

function loadAssetHistoryChart(symbol, range, metric) {
  if (symbol != null) _assetHistSymbol = symbol;
  if (range != null) _assetHistRange = range;
  if (metric != null) _assetHistMetric = metric;
  if (!_assetHistSymbol) return;
  localStorage.setItem("cs_asset_range", _assetHistRange);
  localStorage.setItem("cs_asset_metric", _assetHistMetric);
  _setRangeActive("asset-range-tabs", _assetHistRange);
  _syncAssetMetric();
  return _fetchHistAndRender(
    `asset:${_assetHistSymbol}`, _assetHistRange,
    "asset-history-chart", "asset-history-loading", "asset-history-unpriced",
    () => _assetHistChart, (c) => { _assetHistChart = c; },
    { metric: _assetHistMetric }
  );
}

const _ASSET_METRIC_TITLE = {
  price: "label.priceHistorySection",
  value: "label.valueHistorySection",
  balance: "label.quantityHistorySection",
};

/** data-i18n ごと差し替えて文言を入れる（言語切替の applyI18n で元に戻らないように）。 */
function _setI18nText(el, key) {
  if (!el) return;
  el.setAttribute("data-i18n", key);
  el.textContent = t(key);
}

// 資産詳細の推移グラフの 価格／評価額／保有数 トグル・見出し・空のときの文言を、
// 選択中の指標に合わせる（読み込みを待たずに合わせる）。
function _syncAssetMetric() {
  document.querySelectorAll("#asset-metric-tabs [data-metric]").forEach((btn) => {
    const on = btn.dataset.metric === _assetHistMetric;
    btn.classList.toggle("active", on);
    btn.setAttribute("aria-pressed", on ? "true" : "false");
  });
  _setI18nText(document.getElementById("asset-history-title"), _ASSET_METRIC_TITLE[_assetHistMetric]);
  // 価格が無いのと取引が無いのは別の理由なので、空のときの文言も分ける
  _setI18nText(
    document.getElementById("asset-history-chart").parentElement.querySelector(".history-empty"),
    _assetHistMetric === "price" ? "label.noPriceData" : "label.noTxData"
  );
}

// ---- 口座別ページ ----

function showAccountsList() {
  document.getElementById("accounts-list-view").classList.remove("hidden");
  document.getElementById("account-detail-view").classList.add("hidden");
}

function showAccountDetail(name) {
  _currentAccountName = name;
  document.getElementById("accounts-list-view").classList.add("hidden");
  const detail = document.getElementById("account-detail-view");
  detail.classList.remove("hidden");
  document.getElementById("account-settings-panel").classList.add("hidden");
  document.getElementById("settings-result").classList.add("hidden");
  document.getElementById("account-detail-name").textContent = name;
  document.getElementById("account-tx-link").onclick = () =>
    navigateToTransactions({ account: name });
  // 別口座へ移動したらレンジをリセット
  if (_acctHistName !== name) _acctHistRange = "90d";
  loadAccountDetail(name);
  loadAcctHistoryChart(name, _acctHistRange);
}

async function loadAccountsPage() {
  const currency = document.getElementById("currency").value;
  const tbody = document.querySelector("#accounts-table tbody");
  tbody.innerHTML = `<tr><td colspan="5" class="loading">${t("label.loading")}</td></tr>`;
  try {
    const data = await fetchJSON(`/api/sources?currency=${currency}`);
    tbody.innerHTML = "";
    data.sources.forEach((s) => {
      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td class="clickable-cell" data-action="account-detail">
          ${escapeHtml(s.source)} <span class="row-arrow">›</span>
        </td>
        <td class="num">${s.tx_count}</td>
        <td class="num">${s.asset_count}</td>
        <td class="num">${fmtMoney(s.total_value, currency)}</td>
        <td><button class="tx-link-btn">${t("btn.txHistoryShort")}</button></td>
      `;
      tr.querySelector("[data-action='account-detail']").addEventListener("click", () =>
        navigateToAccountDetail(s.source));
      tr.querySelector(".tx-link-btn").addEventListener("click", (e) => {
        e.stopPropagation();
        navigateToTransactions({ account: s.source });
      });
      tbody.appendChild(tr);
    });
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="5" class="muted">${t("status.error")}${escapeHtml(e.message)}</td></tr>`;
  }
}

async function loadAccountDetail(name) {
  const currency = document.getElementById("currency").value;
  const tbody = document.querySelector("#account-assets-table tbody");
  const loading = document.getElementById("account-detail-loading");
  const walletInfo = document.getElementById("account-wallet-info");
  tbody.innerHTML = "";
  walletInfo.innerHTML = "";
  walletInfo.classList.add("hidden");
  loading.classList.remove("hidden");
  try {
    const data = await fetchJSON(
      `/api/account-assets?account=${encodeURIComponent(name)}&currency=${currency}`
    );
    loading.classList.add("hidden");
    if (data.wallets && data.wallets.length > 0) {
      const chips = data.wallets.map((w) => {
        const short = w.address.length > 20
          ? `${w.address.slice(0, 10)}…${w.address.slice(-8)}` : w.address;
        return `<span class="wallet-address-chip" title="${escapeHtml(w.address)}">
          <span class="wallet-chain-label">${escapeHtml(w.chain_label)}</span>
          <code class="wallet-addr-text">${escapeHtml(short)}</code>
          <button class="wallet-copy-btn" data-address="${escapeHtml(w.address)}" title="copy">⧉</button>
        </span>`;
      }).join("");
      walletInfo.innerHTML = `<div class="wallet-info-row"><span class="wallet-info-label">${t("label.walletAddress")}</span>${chips}</div>`;
      walletInfo.classList.remove("hidden");
      walletInfo.querySelectorAll(".wallet-copy-btn").forEach((btn) => {
        btn.addEventListener("click", () => {
          navigator.clipboard.writeText(btn.dataset.address).then(() => {
            const orig = btn.textContent;
            btn.textContent = "✓";
            setTimeout(() => { btn.textContent = orig; }, 1500);
          });
        });
      });
    }
    data.assets.forEach((a) => {
      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td>${assetNameHtml(a.asset)}</td>
        <td class="num">${fmtAmount(a.balance)}</td>
        <td class="num">${a.price ? fmtMoney(a.price, currency) : '<span class="muted">-</span>'}</td>
        <td class="num">${a.value ? fmtMoney(a.value, currency) : '<span class="muted">-</span>'}</td>
        <td><button class="tx-link-btn">${t("btn.txHistoryShort")}</button></td>
      `;
      tr.querySelector(".tx-link-btn").addEventListener("click", () =>
        navigateToTransactions({ account: name, asset: a.asset }));
      tbody.appendChild(tr);
    });
    if (data.assets.length === 0) {
      tbody.innerHTML = `<tr><td colspan="5" class="muted">${t("label.noBalance")}</td></tr>`;
    }
  } catch (e) {
    loading.classList.add("hidden");
    tbody.innerHTML = `<tr><td colspan="5" class="muted">${t("status.error")}${escapeHtml(e.message)}</td></tr>`;
  }
}

// ---- 口座設定パネル ----

let _currentAccountName = null;

document.getElementById("account-settings-btn").addEventListener("click", () => {
  const panel = document.getElementById("account-settings-panel");
  if (panel.classList.contains("hidden")) {
    openAccountSettings(_currentAccountName);
  } else {
    panel.classList.add("hidden");
  }
});

document.getElementById("settings-cancel").addEventListener("click", () => {
  document.getElementById("account-settings-panel").classList.add("hidden");
});

async function openAccountSettings(accountName) {
  const panel = document.getElementById("account-settings-panel");
  const result = document.getElementById("settings-result");
  result.classList.add("hidden");
  panel.classList.remove("hidden");

  document.getElementById("settings-display-name").value = accountName;

  try {
    const [groupData, sourcesData] = await Promise.all([
      fetchJSON("/api/account-groups"),
      fetchJSON("/api/sources?currency=USD"),
    ]);
    const thisAccount = sourcesData.sources.find((s) => s.source === accountName);
    const assignedIds = thisAccount ? thisAccount.source_ids : [];
    const otherIds = groupData.all_source_ids.filter((s) => !assignedIds.includes(s));
    renderSettingsSourceIds(assignedIds, otherIds);
  } catch (e) {
    result.className = "settings-result err";
    result.textContent = t("status.settingsLoadFail") + ": " + e.message;
    result.classList.remove("hidden");
  }
}

function renderSettingsSourceIds(assignedIds, otherIds) {
  const assignedWrap = document.getElementById("settings-source-ids");
  assignedWrap.innerHTML = "";
  assignedIds.forEach((sid) => assignedWrap.appendChild(makeSourceChip(sid, true)));
  if (assignedIds.length === 0) {
    assignedWrap.innerHTML = `<span class="muted" style="font-size:12px">${t("label.none")}</span>`;
  }

  const unassignedWrap = document.getElementById("settings-unassigned-ids");
  unassignedWrap.innerHTML = "";
  if (otherIds.length === 0) {
    unassignedWrap.innerHTML = `<span class="muted" style="font-size:12px">${t("label.none")}</span>`;
  } else {
    otherIds.forEach((sid) => unassignedWrap.appendChild(makeSourceChip(sid, false, true)));
  }
}

function makeSourceChip(sid, checked, isUnassigned = false) {
  const label = document.createElement("label");
  label.className = "source-id-chip" + (isUnassigned ? " unassigned" : "");
  const cb = document.createElement("input");
  cb.type = "checkbox";
  cb.value = sid;
  cb.checked = checked;
  cb.dataset.sid = sid;
  label.appendChild(cb);
  label.appendChild(document.createTextNode(sid));
  return label;
}

document.getElementById("settings-save").addEventListener("click", async () => {
  const result = document.getElementById("settings-result");
  result.classList.add("hidden");

  const newName = document.getElementById("settings-display-name").value.trim();
  if (!newName) {
    result.className = "settings-result err";
    result.textContent = t("status.nameRequired");
    result.classList.remove("hidden");
    return;
  }

  const checkedIds = [
    ...document.querySelectorAll("#settings-source-ids input[type=checkbox]:checked"),
    ...document.querySelectorAll("#settings-unassigned-ids input[type=checkbox]:checked"),
  ].map((cb) => cb.dataset.sid);

  try {
    const data = await fetchJSON("/api/account-groups");
    const groups = {};
    for (const [name, ids] of Object.entries(data.groups)) {
      if (name === _currentAccountName) continue;
      const remaining = ids.filter((id) => !checkedIds.includes(id));
      if (remaining.length > 0) groups[name] = remaining;
    }
    if (checkedIds.length > 0) {
      groups[newName] = checkedIds;
    }

    const resp = await fetch(apiUrl("/api/account-groups"), {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ groups }),
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);

    result.className = "settings-result ok";
    result.textContent = t("status.settingsSaved");
    result.classList.remove("hidden");

    if (newName !== _currentAccountName) {
      _currentAccountName = newName;
      document.getElementById("account-detail-name").textContent = newName;
      document.getElementById("account-tx-link").onclick = () =>
        navigateToTransactions({ account: newName });
    }

    loadAccountsPage();
    // 取引履歴フィルタ選択肢も更新
    _txAccountsLoaded = false;
    _rebuildAccountFilter();

  } catch (e) {
    result.className = "settings-result err";
    result.textContent = t("status.settingsSaveFail", { error: e.message });
    result.classList.remove("hidden");
  }
});

// ---- 資産別ページ ----

function showAssetsList() {
  document.getElementById("assets-list-view").classList.remove("hidden");
  document.getElementById("asset-detail-view").classList.add("hidden");
}

function showAssetDetail(symbol) {
  document.getElementById("assets-list-view").classList.add("hidden");
  const detail = document.getElementById("asset-detail-view");
  detail.classList.remove("hidden");
  document.getElementById("asset-detail-name").textContent = symbol;
  document.getElementById("asset-tx-link").onclick = () =>
    navigateToTransactions({ asset: symbol });
  // 別資産へ移動したらレンジをリセット
  if (_assetHistSymbol !== symbol) _assetHistRange = "90d";
  loadAssetDetail(symbol);
  loadAssetHistoryChart(symbol, _assetHistRange);
}

async function loadAssetsPage() {
  const currency = document.getElementById("currency").value;
  const tbody = document.querySelector("#all-assets-table tbody");
  tbody.innerHTML = `<tr><td colspan="8" class="loading">${t("label.loading")}</td></tr>`;
  try {
    const data = await fetchJSON(`/api/summary?currency=${currency}`);
    lastAssetsData = data;
    renderAllAssets(data, currency);
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="8" class="muted">${t("status.error")}${escapeHtml(e.message)}</td></tr>`;
  }
}

// 資産別ページの全件リスト（少額トグル・価格未対応の注記つき）を描画する。
function renderAllAssets(data, currency) {
  const total = Number(data.total_value) || 0;
  const tbody = document.querySelector("#all-assets-table tbody");
  tbody.innerHTML = "";
  let hiddenCount = 0;
  data.assets.forEach((a) => {
    const small = isSmall(a, currency);
    if (small) hiddenCount++;
    if (small && !showSmall) return;

    const pct = a.value && total > 0 ? (Number(a.value) / total) * 100 : null;
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td class="clickable-cell" data-action="asset-detail">
        ${assetNameHtml(a.asset)} <span class="row-arrow">›</span>
      </td>
      <td class="num">${fmtAmount(a.balance)}</td>
      <td class="num">${a.price ? fmtMoney(a.price, currency) : '<span class="muted">-</span>'}</td>
      <td class="num">${a.value ? fmtMoney(a.value, currency) : '<span class="muted">-</span>'}</td>
      <td class="num">${changeCellHtml(a)}</td>
      <td class="num">${pct !== null ? pct.toFixed(1) + "%" : '<span class="muted">-</span>'}</td>
      <td><button class="tx-link-btn">${t("btn.txHistoryShort")}</button></td>
    `;
    tr.querySelector("[data-action='asset-detail']").addEventListener("click", () =>
      navigateToAssetDetail(a.asset));
    tr.querySelector(".tx-link-btn").addEventListener("click", (e) => {
      e.stopPropagation();
      navigateToTransactions({ asset: a.asset });
    });
    _appendDetailToggle(tr, [
      { label: t("th.price"), value: a.price ? fmtMoney(a.price, currency) : "-" },
      { label: t("th.value"), value: a.value ? fmtMoney(a.value, currency) : "-" },
      { label: t("th.dayChange"), value: changeDetailText(a, currency) },
      { label: t("th.alloc"), value: pct !== null ? pct.toFixed(1) + "%" : "-" },
    ]);
    tbody.appendChild(tr);
  });
  if (data.assets.length === 0) {
    tbody.innerHTML = `<tr><td colspan="8" class="muted">${t("label.noData")}</td></tr>`;
  }

  const toggleBtn = document.getElementById("toggle-small");
  if (toggleBtn) {
    if (hiddenCount > 0 || showSmall) {
      toggleBtn.style.display = "";
      toggleBtn.textContent = showSmall
        ? t("label.hideSmall")
        : t("label.showSmall", { count: hiddenCount });
    } else {
      toggleBtn.style.display = "none";
    }
  }

  const unpricedEl = document.getElementById("unpriced");
  if (unpricedEl) {
    if (data.unpriced && data.unpriced.length) {
      unpricedEl.classList.remove("hidden");
      unpricedEl.textContent = t("label.unpricedAssets") + data.unpriced.join(", ");
    } else {
      unpricedEl.classList.add("hidden");
    }
  }
}

async function loadAssetDetail(symbol) {
  const currency = document.getElementById("currency").value;
  const tbody = document.querySelector("#asset-accounts-table tbody");
  const loading = document.getElementById("asset-detail-loading");
  tbody.innerHTML = "";
  loading.classList.remove("hidden");
  try {
    const data = await fetchJSON(
      `/api/asset-accounts?asset=${encodeURIComponent(symbol)}&currency=${currency}`
    );
    loading.classList.add("hidden");
    data.accounts.forEach((a) => {
      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td>${escapeHtml(a.account)}</td>
        <td class="num">${fmtAmount(a.balance)}</td>
        <td class="num">${a.value ? fmtMoney(a.value, currency) : '<span class="muted">-</span>'}</td>
        <td><button class="tx-link-btn">${t("btn.txHistoryShort")}</button></td>
      `;
      tr.querySelector(".tx-link-btn").addEventListener("click", () =>
        navigateToTransactions({ account: a.account, asset: symbol }));
      tbody.appendChild(tr);
    });
    if (data.accounts.length === 0) {
      tbody.innerHTML = `<tr><td colspan="4" class="muted">${t("label.noAccountsHere")}</td></tr>`;
    }
  } catch (e) {
    loading.classList.add("hidden");
    tbody.innerHTML = `<tr><td colspan="4" class="muted">${t("status.error")}${escapeHtml(e.message)}</td></tr>`;
  }
}

// ---- 取引履歴ページ ----

let _txAccountsLoaded = false;

// 並び順（日時の古い順／新しい順）と表示（一覧／月ごと）。Asset Summary の取引一覧と
// 同じ切替で、選んだものを覚える。並び順の既定は従来どおり新しい順
let _txOrder = localStorage.getItem("cs_tx_order") === "asc" ? "asc" : "desc";
let _txView = localStorage.getItem("cs_tx_view") === "month" ? "month" : "list";
let _txListReq = 0;              // 読み込み中に切り替えたら、古い応答では描かない
let _txMonthCtx = null;          // 開いた月を覚えている絞り込み（変わったら閉じる）
const _txMonthOpen = new Set();  // 月ごとの表示で開いている月（"YYYY-MM"）

function _syncTxViewBar() {
  const pref = { order: _txOrder, view: _txView };
  document.querySelectorAll("#tx-view-bar .range-tabs").forEach((box) => {
    box.querySelectorAll(".range-tab").forEach((b) => {
      const on = b.dataset.value === pref[box.dataset.name];
      b.classList.toggle("active", on);
      b.setAttribute("aria-pressed", String(on));
    });
  });
}

function _txFilterQuery(account, asset, since, until) {
  let q = "";
  if (account) q += `&account=${encodeURIComponent(account)}`;
  if (asset) q += `&asset=${encodeURIComponent(asset)}`;
  if (since) q += `&since=${encodeURIComponent(since)}`;
  if (until) q += `&until=${encodeURIComponent(until)}`;
  return q;
}

// 月の区切りに使うブラウザのタイムゾーン。日時は画面に現地時刻で出しているので、
// 月も同じ現地時刻で切る（UTC で切ると月末の夜の取引が翌月の日付なのに前の月に入る）
function _tzQuery() {
  let q = `tz_offset=${-new Date().getTimezoneOffset()}`;
  try {
    const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
    if (tz) q += `&tz=${encodeURIComponent(tz)}`;
  } catch (_) { /* 取れなければ tz_offset だけで区切る */ }
  return q;
}

function _fmtMonth(ym) {
  const m = /^(\d{4})-(\d{2})$/.exec(ym || "");
  if (!m) return ym || "";
  const y = Number(m[1]);
  const mo = Number(m[2]);
  return _lang === "en"
    ? new Date(Date.UTC(y, mo - 1, 1)).toLocaleString("en-US", {
      year: "numeric", month: "short", timeZone: "UTC",
    })
    : `${y}年${mo}月`;
}

// 符号付きの数量（月の増減）。金額マスク中は隠す
function _fmtSignedAmount(value) {
  if (maskAmounts) return "●●●●●";
  const n = Number(value);
  return (n > 0 ? "+" : n < 0 ? "-" : "") + fmtAmount(Math.abs(n));
}

async function _rebuildAccountFilter() {
  _txAccountsLoaded = false;
  const accSel = document.getElementById("tx-filter-account");
  [...accSel.options].forEach((o) => { if (o.value) o.remove(); });
  await _ensureAccountOptions();
}

async function _ensureAccountOptions() {
  if (_txAccountsLoaded) return;
  try {
    const sources = await fetchJSON("/api/sources?currency=USD");
    const accSel = document.getElementById("tx-filter-account");
    // clear existing non-empty options to avoid duplication
    [...accSel.options].forEach((o) => { if (o.value) o.remove(); });
    sources.sources.forEach((s) => {
      const opt = document.createElement("option");
      opt.value = s.source;
      opt.textContent = s.source;
      accSel.appendChild(opt);
    });
    _txAccountsLoaded = true;
  } catch (e) { console.warn("[crypto-summary] dropdown/options load failed:", e); }
}

async function _updateAssetDropdown(account) {
  const assetSel = document.getElementById("tx-filter-asset");
  const prevValue = assetSel.value;
  // clear all asset options except the first ("すべての資産")
  [...assetSel.options].forEach((o) => { if (o.value) o.remove(); });

  try {
    let assets;
    if (account) {
      const data = await fetchJSON(`/api/account-assets?account=${encodeURIComponent(account)}&currency=USD`);
      assets = data.assets.map((a) => a.asset).sort((x, y) => x.localeCompare(y));
    } else {
      const data = await fetchJSON("/api/summary?currency=USD");
      assets = data.assets.map((a) => a.asset).sort((x, y) => x.localeCompare(y));
    }
    assets.forEach((sym) => {
      const opt = document.createElement("option");
      opt.value = sym;
      opt.textContent = sym;
      assetSel.appendChild(opt);
    });
    // restore previous selection if still available
    if ([...assetSel.options].some((o) => o.value === prevValue)) {
      assetSel.value = prevValue;
    }
  } catch (e) { console.warn("[crypto-summary] dropdown/options load failed:", e); }
}

async function loadTransactionsPage(account, asset, since, until, page = 1) {
  const req = ++_txListReq;
  await _ensureAccountOptions();
  ensureExportFormats();
  await initTaxExportPanel();

  // 口座で絞り込まれている場合は確定申告用エクスポートの口座も合わせる
  const taxAcct = document.getElementById("tax-account");
  if (taxAcct) {
    const want = account || "";
    if ([...taxAcct.options].some((o) => o.value === want)) taxAcct.value = want;
  }

  // フィルタUIを同期
  const selAccount = document.getElementById("tx-filter-account");
  const selAsset = document.getElementById("tx-filter-asset");
  const selSince = document.getElementById("tx-filter-since");
  const selUntil = document.getElementById("tx-filter-until");

  selAccount.value = account || "";
  selSince.value = since || "";
  selUntil.value = until || "";

  // 資産ドロップダウンを口座に合わせて更新してから選択値を設定
  await _updateAssetDropdown(account || null);
  // 待つ間に次の読み込みが始まっていたら、そちらの描画を消さないよう何もしない
  if (req !== _txListReq) return;
  if (asset) {
    if (![...selAsset.options].some((o) => o.value === asset)) {
      const opt = document.createElement("option");
      opt.value = asset; opt.textContent = asset;
      selAsset.appendChild(opt);
    }
    selAsset.value = asset;
  } else {
    selAsset.value = "";
  }

  // アクティブフィルター表示
  const banner = document.getElementById("tx-active-filter");
  const parts = [];
  if (account) parts.push(t("filter.account") + `<strong>${escapeHtml(account)}</strong>`);
  if (asset) parts.push(t("filter.asset") + `<strong>${escapeHtml(asset)}</strong>`);
  if (since) parts.push(t("filter.from") + `<strong>${since}</strong>`);
  if (until) parts.push(t("filter.to") + `<strong>${until}</strong>`);
  if (parts.length) {
    banner.innerHTML = t("filter.active") + parts.join(" ／ ");
    banner.classList.remove("hidden");
  } else {
    banner.classList.add("hidden");
  }
  _syncTxViewBar();

  const tbody = document.querySelector("#tx-table tbody");
  const loading = document.getElementById("tx-loading");
  const empty = document.getElementById("tx-empty");
  tbody.innerHTML = "";
  loading.classList.remove("hidden");
  empty.classList.add("hidden");

  const filters = _txFilterQuery(account, asset, since, until);
  const reload = () => loadTransactionsPage(account, asset, since, until, page);
  try {
    if (_txView === "month") {
      await _renderTxMonths(req, { account, asset, since, until }, filters, reload);
      return;
    }
    const data = await fetchJSON(`/api/transactions?page=${page}&order=${_txOrder}${filters}`);
    if (req !== _txListReq) return;
    loading.classList.add("hidden");

    if (data.transactions.length === 0) {
      empty.classList.remove("hidden");
    } else {
      data.transactions.forEach((tx) => tbody.appendChild(_txRow(tx, reload)));
    }

    renderTxPagination(data, account, asset, since, until);
  } catch (e) {
    if (req !== _txListReq) return;
    loading.classList.add("hidden");
    tbody.innerHTML = `<tr><td colspan="8" class="muted">${t("status.error")}${escapeHtml(e.message)}</td></tr>`;
    document.getElementById("tx-pagination").innerHTML = "";
  }
}

/** 取引履歴の 1 行（一覧と月ごとで共通）。reload は削除のあとに描き直す関数。 */
function _txRow(tx, reload) {
  const tr = document.createElement("tr");
  const recv = tx.received_asset
    ? `${fmtAmount(tx.received_amount)} ${escapeHtml(tx.received_asset)}`
    : '<span class="muted">-</span>';
  const sent = tx.sent_asset
    ? `${fmtAmount(tx.sent_amount)} ${escapeHtml(tx.sent_asset)}`
    : '<span class="muted">-</span>';
  const fee = tx.fee_asset
    ? `${fmtAmount(tx.fee_amount)} ${escapeHtml(tx.fee_asset)}`
    : '<span class="muted">-</span>';
  const hash = tx.tx_hash
    ? `<span class="tx-hash" title="${escapeHtml(tx.tx_hash)}">${escapeHtml(tx.tx_hash)}</span>`
    : "";

  // 取引後残高 — 複数資産対応
  const rb = tx.running_balances || {};
  let balHtml = "";
  const rbEntries = Object.entries(rb);
  if (rbEntries.length === 0) {
    balHtml = '<span class="muted">-</span>';
  } else {
    balHtml = '<div class="bal-cell">';
    rbEntries.forEach(([sym, bal]) => {
      balHtml += `<div class="bal-entry">
        <span class="bal-asset">${escapeHtml(sym)}</span>
        <span class="bal-vals">${fmtAmount(bal.global)}<span class="bal-acct"> (${fmtAmount(bal.account)})</span></span>
      </div>`;
    });
    balHtml += "</div>";
  }

  const isManual = tx.id.startsWith("manual:");
  const delBtn = `<button class="delete-btn" title="${t("btn.delete")}" data-txid="${escapeHtml(tx.id)}" data-txdesc="${escapeHtml(fmtDate(tx.timestamp) + " " + (tx.type_ja || tx.type))}">✕</button>`;

  tr.innerHTML = `
    <td style="white-space:nowrap">${fmtDate(tx.timestamp)}</td>
    <td>${escapeHtml(tx.account)}</td>
    <td><span class="tx-type tx-type-${escapeHtml(tx.type)}">${escapeHtml(_txTypeLabel(tx))}</span></td>
    <td>${recv}</td>
    <td>${sent}</td>
    <td>${fee}</td>
    <td class="num">${balHtml}</td>
    <td style="white-space:nowrap">${tx.label ? '<span class="muted" style="font-size:12px">' + escapeHtml(tx.label) + '</span>' : ""}${hash}${delBtn}</td>
  `;

  tr.querySelector(".delete-btn").addEventListener("click", (e) => {
    e.stopPropagation();
    const btn = e.currentTarget;
    showDeleteDialog(btn.dataset.txid, btn.dataset.txdesc, reload);
  });

  _appendDetailToggle(tr, [
    { label: t("th.account"),      value: escapeHtml(tx.account) },
    { label: t("th.sent"),         value: sent },
    { label: t("th.fee"),          value: fee },
    { label: t("th.afterBalance"), value: balHtml },
  ]);

  return tr;
}

// 月ごとの表示: 月の見出しを並べ、見出しを押す（Enter・Space でも）とその月の取引を
// 開閉する（Asset Summary の取引一覧と同じ）。AS は全件を読んで画面でまとめるが、CS は
// 日次利息などで取引が多くなるので、見出しは API で集計し、行は開いた月だけ読む。
async function _renderTxMonths(req, f, filters, reload) {
  const tbody = document.querySelector("#tx-table tbody");
  const loading = document.getElementById("tx-loading");
  const empty = document.getElementById("tx-empty");
  // 開いた月は絞り込みが変わるまで覚えておく（並び順を変えても開いたまま）
  const ctx = JSON.stringify(f);
  if (ctx !== _txMonthCtx) {
    _txMonthOpen.clear();
    _txMonthCtx = ctx;
  }
  const data = await fetchJSON(`/api/transactions/months?order=${_txOrder}&${_tzQuery()}${filters}`);
  if (req !== _txListReq) return;
  loading.classList.add("hidden");
  if (!data.months.length) empty.classList.remove("hidden");

  data.months.forEach((m) => {
    const head = document.createElement("tr");
    head.className = "tx-month-row";
    head.tabIndex = 0;
    head.title = t("tx.monthToggle");
    const count = t(m.count === 1 ? "tx.monthCountOne" : "tx.monthCount", { n: m.count.toLocaleString() });
    const types = m.types.map((ty) => `${_txTypeLabel(ty)} ${ty.count}`).join("・");
    // 資産ごとの増減（単位の違う資産は足せないので分けて並べる）。資産で絞り込んで
    // いればその資産だけ、無ければその月に動いた資産すべてで、入りきらなければ折り返す
    const nets = (m.nets || []).map((n) =>
      `<span class="tx-month-net ${changeClass(Number(n.net))}">${escapeHtml(_fmtSignedAmount(n.net))} ${escapeHtml(n.asset)}</span>`
    ).join("");
    head.innerHTML = `<td colspan="9"><div class="tx-month-cell">
      <span class="tx-month-label"><span class="tx-month-chev" aria-hidden="true"></span>${escapeHtml(_fmtMonth(m.month))}</span>
      <span>${escapeHtml(count)} <span class="tx-month-types">${escapeHtml(types)}</span></span>
      ${nets ? `<span class="tx-month-nets">${nets}</span>` : ""}
    </div></td>`;
    tbody.appendChild(head);

    let rows = null;     // この月の取引の行（初めて開いたときに読む）
    let pending = null;  // 読み込み中・失敗の案内の行
    const show = (on) => {
      head.setAttribute("aria-expanded", String(on));
      head.querySelector(".tx-month-chev").textContent = on ? "▾" : "▸";
      if (pending) pending.classList.toggle("hidden", !on);
      (rows || []).forEach((tr) => {
        tr.classList.toggle("hidden", !on);
        // スマホで開いた行の詳細も一緒に隠す
        const detail = tr.nextElementSibling;
        if (detail && detail.classList.contains("detail-row")) detail.classList.toggle("hidden", !on);
      });
    };
    const load = async () => {
      if (rows) return;
      if (pending) pending.remove();
      pending = document.createElement("tr");
      pending.innerHTML = `<td colspan="9" class="loading">${t("label.loading")}</td>`;
      head.after(pending);
      try {
        const got = await fetchJSON(
          `/api/transactions?month=${m.month}&order=${_txOrder}&${_tzQuery()}${filters}`);
        if (req !== _txListReq) return;
        rows = got.transactions.map((tx) => _txRow(tx, reload));
        pending.replaceWith(...rows);
        pending = null;
      } catch (e) {
        if (req !== _txListReq) return;
        pending.innerHTML = `<td colspan="9" class="muted">${t("status.error")}${escapeHtml(e.message)}</td>`;
      }
      show(_txMonthOpen.has(m.month));
    };
    const toggle = () => {
      const on = !_txMonthOpen.has(m.month);
      if (on) _txMonthOpen.add(m.month);
      else _txMonthOpen.delete(m.month);
      show(on);
      if (on) load();
    };
    head.addEventListener("click", toggle);
    head.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        toggle();
      }
    });
    const open = _txMonthOpen.has(m.month);
    show(open);
    if (open) load();
  });

  // ページ送りはしない（件数だけ出す）
  renderTxPagination({ total: data.total, total_pages: 1, page: 1 }, f.account, f.asset, f.since, f.until);
}

function renderTxPagination(data, account, asset, since, until) {
  const el = document.getElementById("tx-pagination");
  el.innerHTML = "";
  if (data.total_pages <= 1) {
    const info = document.createElement("span");
    info.className = "page-info";
    info.textContent = t("filter.count", { count: data.total.toLocaleString() });
    el.appendChild(info);
    return;
  }

  const cur = data.page;
  const total = data.total_pages;

  if (cur > 1) {
    const btn = document.createElement("button");
    btn.textContent = "‹";
    btn.addEventListener("click", () => navigateToTransactions({ account, asset, since, until, page: cur - 1 }));
    el.appendChild(btn);
  }

  const pages = pageRange(cur, total);
  pages.forEach((p) => {
    if (p === "…") {
      const span = document.createElement("span");
      span.className = "page-info";
      span.textContent = "…";
      el.appendChild(span);
    } else {
      const btn = document.createElement("button");
      btn.textContent = p;
      if (p === cur) btn.classList.add("active");
      btn.addEventListener("click", () => navigateToTransactions({ account, asset, since, until, page: p }));
      el.appendChild(btn);
    }
  });

  if (cur < total) {
    const btn = document.createElement("button");
    btn.textContent = "›";
    btn.addEventListener("click", () => navigateToTransactions({ account, asset, since, until, page: cur + 1 }));
    el.appendChild(btn);
  }

  const info = document.createElement("span");
  info.className = "page-info";
  info.textContent = t("filter.count", { count: data.total.toLocaleString() });
  el.appendChild(info);
}

function pageRange(cur, total) {
  if (total <= 7) return Array.from({ length: total }, (_, i) => i + 1);
  const pages = [1];
  if (cur > 3) pages.push("…");
  for (let p = Math.max(2, cur - 1); p <= Math.min(total - 1, cur + 1); p++) pages.push(p);
  if (cur < total - 2) pages.push("…");
  pages.push(total);
  return pages;
}

// ---- フィルタUI変更 ----

document.getElementById("tx-filter-account").addEventListener("change", async (e) => {
  const account = e.target.value || null;
  const since = document.getElementById("tx-filter-since").value || null;
  const until = document.getElementById("tx-filter-until").value || null;
  // 口座を変えたら資産ドロップダウンを更新してから遷移
  await _updateAssetDropdown(account);
  navigateToTransactions({ account, asset: null, since, until, page: 1 });
});

document.getElementById("tx-filter-asset").addEventListener("change", (e) => {
  const asset = e.target.value || null;
  const account = document.getElementById("tx-filter-account").value || null;
  const since = document.getElementById("tx-filter-since").value || null;
  const until = document.getElementById("tx-filter-until").value || null;
  navigateToTransactions({ account, asset, since, until, page: 1 });
});

// 並び順・表示の切替。選んだものを覚え、絞り込みはそのままに 1 ページ目から描き直す
// （並び順が変わるとページ番号の指す取引も変わる）
document.querySelectorAll("#tx-view-bar .range-tabs").forEach((box) =>
  box.querySelectorAll(".range-tab").forEach((b) => b.addEventListener("click", () => {
    const name = box.dataset.name;
    const value = b.dataset.value;
    if ((name === "order" ? _txOrder : _txView) === value) return;
    if (name === "order") _txOrder = value;
    else _txView = value;
    localStorage.setItem(`cs_tx_${name}`, value);
    _syncTxViewBar();
    const { params } = parseHash();
    navigateToTransactions({
      account: params.account || null, asset: params.asset || null,
      since: params.since || null, until: params.until || null, page: 1,
    });
  })));

document.getElementById("tx-filter-since").addEventListener("change", (e) => {
  const since = e.target.value || null;
  const account = document.getElementById("tx-filter-account").value || null;
  const asset = document.getElementById("tx-filter-asset").value || null;
  const until = document.getElementById("tx-filter-until").value || null;
  navigateToTransactions({ account, asset, since, until, page: 1 });
});

document.getElementById("tx-filter-until").addEventListener("change", (e) => {
  const until = e.target.value || null;
  const account = document.getElementById("tx-filter-account").value || null;
  const asset = document.getElementById("tx-filter-asset").value || null;
  const since = document.getElementById("tx-filter-since").value || null;
  navigateToTransactions({ account, asset, since, until, page: 1 });
});

document.getElementById("tx-filter-clear").addEventListener("click", () => {
  document.getElementById("tx-filter-since").value = "";
  document.getElementById("tx-filter-until").value = "";
  navigateToTransactions({});
});

// ---- CSVエクスポート ----

let _exportFormatsLoaded = false;

async function ensureExportFormats() {
  if (_exportFormatsLoaded) return;
  const sel = document.getElementById("tx-export-format");
  try {
    const data = await fetchJSON("/api/export/formats");
    sel.innerHTML = "";
    data.formats.forEach((f) => {
      const opt = document.createElement("option");
      opt.value = f.value;
      opt.textContent = f.label;
      sel.appendChild(opt);
    });
    _exportFormatsLoaded = true;
  } catch (e) { console.warn("[crypto-summary] dropdown/options load failed:", e); }
}

document.getElementById("tx-export-btn").addEventListener("click", async () => {
  const result = document.getElementById("tx-export-result");
  result.classList.add("hidden");

  const format = document.getElementById("tx-export-format").value;
  const account = document.getElementById("tx-filter-account").value || null;
  const since = document.getElementById("tx-filter-since").value || null;
  const until = document.getElementById("tx-filter-until").value || null;

  let url = `/api/export?format=${encodeURIComponent(format)}`;
  if (account) url += `&account=${encodeURIComponent(account)}`;
  if (since) url += `&since=${encodeURIComponent(since)}`;
  if (until) url += `&until=${encodeURIComponent(until)}`;

  result.className = "settings-result ok";
  result.textContent = t("status.exportRunning");
  result.classList.remove("hidden");

  try {
    const resp = await fetch(apiUrl(url));
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      throw new Error(err.detail || `HTTP ${resp.status}`);
    }
    // ファイル名を Content-Disposition から取得
    const cd = resp.headers.get("Content-Disposition") || "";
    const m = cd.match(/filename="?([^"]+)"?/);
    const filename = m ? m[1] : `${format}.csv`;

    const blob = await resp.blob();
    const blobUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = blobUrl;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(blobUrl);

    result.className = "settings-result ok";
    result.textContent = t("status.exportDoneFile", { filename });
    result.classList.remove("hidden");
  } catch (e) {
    result.className = "settings-result err";
    result.textContent = t("status.exportFail", { error: e.message });
    result.classList.remove("hidden");
  }
});

// ---- 確定申告用エクスポートパネル ----

let _taxYear = null;
let _taxPanelLoaded = false;

async function initTaxExportPanel() {
  if (_taxPanelLoaded) return;
  _taxPanelLoaded = true;

  // 年度ボタン（今年 + 過去3年）
  const btns = document.getElementById("tax-year-btns");
  if (btns) {
    const cur = new Date().getFullYear();
    for (let y = cur; y >= cur - 3; y--) {
      const btn = document.createElement("button");
      btn.className = "tax-year-btn";
      btn.textContent = `${y}`;
      btn.dataset.year = y;
      btn.addEventListener("click", () => {
        _taxYear = y;
        btns.querySelectorAll(".tax-year-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
      });
      btns.appendChild(btn);
    }
    // デフォルト: 前年を選択
    _taxYear = cur - 1;
    btns.querySelector(`[data-year="${cur - 1}"]`)?.classList.add("active");
  }

  // 口座リスト（API から取得して複製）
  await _ensureAccountOptions();
  const taxAcct = document.getElementById("tax-account");
  const filterAcct = document.getElementById("tx-filter-account");
  if (taxAcct && filterAcct) {
    // すべての口座 option を残しつつ各口座を追加
    [...filterAcct.options].forEach((opt) => {
      if (!opt.value) return; // 「すべての口座」は既にある
      const o = document.createElement("option");
      o.value = opt.value;
      o.textContent = opt.textContent;
      taxAcct.appendChild(o);
    });
  }

  // エクスポート形式
  await ensureExportFormats();
  const taxFmt = document.getElementById("tax-format");
  const mainFmt = document.getElementById("tx-export-format");
  if (taxFmt && mainFmt) {
    taxFmt.innerHTML = mainFmt.innerHTML;
  }
}

document.getElementById("tax-export-btn").addEventListener("click", async () => {
  if (!_taxYear) return;
  const result = document.getElementById("tax-export-result");
  result.classList.add("hidden");

  const format = document.getElementById("tax-format").value;
  const account = document.getElementById("tax-account").value || null;
  const since = `${_taxYear}-01-01`;
  const until = `${_taxYear}-12-31`;

  let url = `/api/export?format=${encodeURIComponent(format)}&since=${since}&until=${until}`;
  if (account) url += `&account=${encodeURIComponent(account)}`;

  result.className = "settings-result ok";
  result.textContent = t("status.exportRunning");
  result.classList.remove("hidden");

  try {
    const resp = await fetch(apiUrl(url));
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      throw new Error(err.detail || `HTTP ${resp.status}`);
    }
    const cd = resp.headers.get("Content-Disposition") || "";
    const m = cd.match(/filename="?([^"]+)"?/);
    const filename = m ? m[1] : `${format}.csv`;
    const blob = await resp.blob();
    const blobUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = blobUrl;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(blobUrl);
    result.className = "settings-result ok";
    result.textContent = t("status.exportDoneFile", { filename });
  } catch (e) {
    result.className = "settings-result err";
    result.textContent = t("status.exportFail", { error: e.message });
  }
  result.classList.remove("hidden");
});

// ---- 手動追加フォーム ----

document.getElementById("tx-add-btn").addEventListener("click", async () => {
  const form = document.getElementById("tx-add-form");
  const isHidden = form.classList.contains("hidden");
  if (isHidden) {
    // 口座セレクトを最新化
    const accSel = document.getElementById("manual-account");
    accSel.innerHTML = "";
    try {
      const data = await fetchJSON("/api/sources?currency=USD");
      data.sources.forEach((s) => {
        const opt = document.createElement("option");
        opt.value = s.source;
        opt.textContent = s.source;
        accSel.appendChild(opt);
      });
    } catch (e) { console.warn("[crypto-summary] dropdown/options load failed:", e); }
    // デフォルト日時を今にセット
    const now = new Date();
    const local = new Date(now - now.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
    document.getElementById("manual-timestamp").value = local;
    document.getElementById("manual-result").classList.add("hidden");
  }
  form.classList.toggle("hidden");
});

document.getElementById("manual-cancel").addEventListener("click", () => {
  document.getElementById("tx-add-form").classList.add("hidden");
});

document.getElementById("manual-save").addEventListener("click", async () => {
  const result = document.getElementById("manual-result");
  result.classList.add("hidden");

  const account = document.getElementById("manual-account").value;
  const timestamp = document.getElementById("manual-timestamp").value;
  const type = document.getElementById("manual-type").value;
  const recvAsset = document.getElementById("manual-recv-asset").value.trim().toUpperCase() || null;
  const recvAmount = document.getElementById("manual-recv-amount").value || null;
  const sentAsset = document.getElementById("manual-sent-asset").value.trim().toUpperCase() || null;
  const sentAmount = document.getElementById("manual-sent-amount").value || null;
  const feeAsset = document.getElementById("manual-fee-asset").value.trim().toUpperCase() || null;
  const feeAmount = document.getElementById("manual-fee-amount").value || null;
  const label = document.getElementById("manual-label").value.trim() || null;

  if (!account || !timestamp) {
    result.className = "settings-result err";
    result.textContent = t("status.manualRequired");
    result.classList.remove("hidden");
    return;
  }

  try {
    const resp = await fetch(apiUrl("/api/transactions"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        account,
        timestamp,
        type,
        received_asset: recvAsset,
        received_amount: recvAmount,
        sent_asset: sentAsset,
        sent_amount: sentAmount,
        fee_asset: feeAsset,
        fee_amount: feeAmount,
        label,
      }),
    });
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      throw new Error(err.detail || `HTTP ${resp.status}`);
    }
    result.className = "settings-result ok";
    result.textContent = t("status.addDone");
    result.classList.remove("hidden");
    // フォームをリセット
    ["manual-recv-asset", "manual-recv-amount", "manual-sent-asset", "manual-sent-amount",
      "manual-fee-asset", "manual-fee-amount", "manual-label"].forEach((id) => {
      document.getElementById(id).value = "";
    });
    // 現在のフィルタで再ロード
    const account2 = document.getElementById("tx-filter-account").value || null;
    const asset2 = document.getElementById("tx-filter-asset").value || null;
    const since2 = document.getElementById("tx-filter-since").value || null;
    const until2 = document.getElementById("tx-filter-until").value || null;
    loadTransactionsPage(account2, asset2, since2, until2, 1);
  } catch (e) {
    result.className = "settings-result err";
    result.textContent = t("status.addFail", { error: e.message });
    result.classList.remove("hidden");
  }
});

// ---- 削除ダイアログ（取引1件 / CSVバッチ / 口座全消去 で共用） ----

let _deleteCallback = null;    // { txId, onSuccess }  — 単一取引削除
let _batchDeleteId = null;     // string               — CSVバッチ削除
let _accountClearTarget = null; // string (表示名)      — 口座全消去
let _apiDeleteSourceId = null; // string               — API口座登録削除
let _walletDeleteSourceId = null; // string            — ウォレット登録削除
let _inboxForgetPath = null;      // string            — 取り込みフォルダのファイル由来データ削除
let _pbrPurgeYear = null;      // number               — PBRクローラー同期の年次パージ

function _clearDialogState() {
  _inboxForgetPath = null;
  _deleteCallback = null;
  _batchDeleteId = null;
  _accountClearTarget = null;
  _apiDeleteSourceId = null;
  _walletDeleteSourceId = null;
  _pbrPurgeYear = null;
}

// タイトル・本文をセットしてダイアログを表示する（用途に応じてタイトルを変える）。
function _openDeleteDialog(title, msg) {
  document.getElementById("delete-dialog-title").textContent = title;
  document.getElementById("delete-dialog-msg").textContent = msg;
  document.getElementById("delete-dialog").classList.remove("hidden");
}

function showDeleteDialog(txId, desc, onSuccess) {
  _clearDialogState();
  _deleteCallback = { txId, onSuccess };
  _openDeleteDialog(t("status.txDelConfirmTitle"),
    t("status.txDelConfirmBody", { desc }));
}

function showBatchDeleteDialog(batchId, desc, batch = null) {
  _clearDialogState();
  _batchDeleteId = batchId;
  let msg = t("status.csvDelConfirmBody", { desc });
  const warning = _batchDeleteWarning(batch);
  if (warning) msg += "\n\n⚠ " + warning;
  _openDeleteDialog(t("status.csvDelConfirmTitle"), msg);
}

// PBR のバッチには、クローラー同期では戻せない期間の取引が含まれることがある。
// 削除すると資産が丸ごと欠けるため、消える前に知らせる。
function _batchDeleteWarning(batch) {
  if (!batch || !_pbrStatus || !_pbrStatus.configured) return null;
  if (!String(batch.source || "").startsWith("pbr")) return null;
  if (!batch.first_ts || !batch.existing_count) return null;

  // 同期が取り込む期間の開始日。未同期ならカバー範囲が分からないので、
  // PBR のバッチ削除は一律に注意喚起する。
  const coverFrom = ((_pbrStatus.last_sync || {}).window || {}).start;
  if (!coverFrom) return t("pbr.batchDeleteWarnUnknown");
  if (batch.first_ts >= coverFrom) return null;
  return t("pbr.batchDeleteWarn", { from: coverFrom.slice(0, 10) });
}

document.getElementById("delete-confirm").addEventListener("click", async () => {
  document.getElementById("delete-dialog").classList.add("hidden");

  // 取り込みフォルダのファイル由来データの削除
  if (_inboxForgetPath) {
    await _confirmInboxForget();
    return;
  }

  // PBRクローラー同期データの年次パージ
  if (_pbrPurgeYear) {
    const year = _pbrPurgeYear;
    _clearDialogState();
    const result = document.getElementById("pbr-sync-result");
    try {
      const resp = await fetch(apiUrl("/api/sync/pbr/purge"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ year }),
      });
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || `HTTP ${resp.status}`);
      }
      const d = await resp.json();
      result.className = "settings-result ok";
      result.textContent = t("pbr.purgeDone", { year, count: d.deleted });
      result.classList.remove("hidden");
      // 自動同期がすぐ復元しないよう、この runId は試行済みのままにする
      loadImportAccountsTable();
      loadImportBatches();
      _txAccountsLoaded = false;
      loadPbrSyncStatus();
    } catch (e) {
      result.className = "settings-result err";
      result.textContent = t("pbr.purgeFail", { error: e.message });
      result.classList.remove("hidden");
    }
    return;
  }

  // API口座登録削除
  if (_apiDeleteSourceId) {
    const sourceId = _apiDeleteSourceId;
    _clearDialogState();
    try {
      const resp = await fetch(apiUrl(`/api/account-apis/${encodeURIComponent(sourceId)}`), { method: "DELETE" });
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || `HTTP ${resp.status}`);
      }
      loadApiAccountsTable();
      const result = document.getElementById("import-api-result");
      result.className = "settings-result ok";
      result.textContent = t("status.apiDelDone", { id: sourceId });
      result.classList.remove("hidden");
    } catch (e) {
      alert(t("status.apiDelFail", { error: e.message }));
    }
    return;
  }

  // ウォレット登録削除
  if (_walletDeleteSourceId) {
    const sourceId = _walletDeleteSourceId;
    _clearDialogState();
    try {
      const resp = await fetch(apiUrl(`/api/wallets/${encodeURIComponent(sourceId)}`), { method: "DELETE" });
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || `HTTP ${resp.status}`);
      }
      loadWalletsTable();
      const result = document.getElementById("import-wallet-result");
      result.className = "settings-result ok";
      result.textContent = t("status.walletDelDone", { id: sourceId });
      result.classList.remove("hidden");
    } catch (e) {
      alert(t("status.walletDelFail", { error: e.message }));
    }
    return;
  }

  // 口座全消去
  if (_accountClearTarget) {
    const account = _accountClearTarget;
    _clearDialogState();
    try {
      const resp = await fetch(apiUrl(`/api/sources/${encodeURIComponent(account)}`), { method: "DELETE" });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const d = await resp.json();
      loadImportAccountsTable();
      loadImportBatches();
      _txAccountsLoaded = false;
      const result = document.getElementById("import-csv-result");
      result.className = "settings-result ok";
      result.textContent = t("status.txDelDone", { account, count: d.deleted });
      result.classList.remove("hidden");
    } catch (e) {
      alert(t("status.walletDelFail", { error: e.message }));
    }
    return;
  }

  // CSVバッチ削除
  if (_batchDeleteId) {
    const batchId = _batchDeleteId;
    _clearDialogState();
    try {
      const resp = await fetch(apiUrl(`/api/import/batches/${encodeURIComponent(batchId)}`), { method: "DELETE" });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const d = await resp.json();
      loadImportBatches();
      loadImportAccountsTable();
      _txAccountsLoaded = false;
      const result = document.getElementById("import-csv-result");
      result.className = "settings-result ok";
      result.textContent = t("status.deleteCount", { count: d.deleted });
      result.classList.remove("hidden");
    } catch (e) {
      alert(t("status.walletDelFail", { error: e.message }));
    }
    return;
  }

  // 単一取引削除
  if (!_deleteCallback) return;
  const { txId, onSuccess } = _deleteCallback;
  _clearDialogState();
  try {
    const resp = await fetch(apiUrl(`/api/transactions/${encodeURIComponent(txId)}`), { method: "DELETE" });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    if (onSuccess) onSuccess();
  } catch (e) {
    alert(t("status.walletDelFail", { error: e.message }));
  }
});

document.getElementById("delete-cancel").addEventListener("click", () => {
  _clearDialogState();
  document.getElementById("delete-dialog").classList.add("hidden");
});

// ダイアログ外クリックで閉じる
document.getElementById("delete-dialog").addEventListener("click", (e) => {
  if (e.target === e.currentTarget) {
    _clearDialogState();
    e.currentTarget.classList.add("hidden");
  }
});

// Esc キーでダイアログを閉じる
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  const dialog = document.getElementById("delete-dialog");
  if (!dialog.classList.contains("hidden")) {
    _clearDialogState();
    dialog.classList.add("hidden");
  }
});

// ---- インポートページ ----

let _importTabsReady = false;
let _importExchangesLoaded = false;

async function loadImportPage() {
  setupImportTabs();
  ensureImportExchanges();
  loadImportAccountsTable();
  loadImportBatches();
  loadApiAccountsTable();
  loadWalletsTable();
  loadPbrSyncStatus();
  loadInboxStatus({ autoSync: true });
}

// ---- PBR Lending クローラー連携 -------------------------------------------
//
// クローラー（PBRLending-History-Check）は別アプリで、手動ログインを挟んで
// 実行する。こちらは出力ファイルを読むだけなので、起動時に新しいクロール結果
// （runId の変化）を見つけたら自動で取り込む。取り込みは対象期間の洗い替えで
// 冪等なため、二重に走っても壊れない。

let _pbrStatus = null;           // 直近に取得した /api/sync/pbr/status
let _pbrSyncing = false;

// 状態を取得し、ナビ（クローラータブ）と同期カードの表示を更新する。
async function loadPbrSyncStatus() {
  try {
    _pbrStatus = await fetchJSON("/api/sync/pbr/status");
  } catch (e) {
    _pbrStatus = null;
  }
  _renderPbrViewerLink();
  _renderPbrSyncCard();
  _renderPrefsVisibility();
  loadSyncthing();
  return _pbrStatus;
}

// クローラー画面（PBR_VIEWER_URL）へのリンク。クロールの実行と公式 CSV の
// 手動インポートは別アプリの画面で行うので、PBR パネルから新しいタブで開く。
// URL が無い構成（クラウドなど。クロールは手元の役目）では行ごと出さない。
function _renderPbrViewerLink() {
  const row = document.getElementById("pbr-viewer-row");
  const link = document.getElementById("pbr-viewer-link");
  if (!row || !link) return;
  const show = !!(_pbrStatus && _pbrStatus.configured && _pbrStatus.viewer_url);
  row.classList.toggle("hidden", !show);
  if (show) link.href = _pbrStatus.viewer_url;
}

// クロール日時と最終同期を 1 行ずつ表示する。
function _renderPbrSyncCard() {
  const section = document.getElementById("pbr-sync-section");
  if (!section) return;
  _syncInboxSectionVisibility();
  if (!_pbrStatus || !_pbrStatus.configured) {
    section.classList.add("hidden");
    return;
  }
  section.classList.remove("hidden");

  const crawl = _pbrStatus.crawl || {};
  const lastSync = _pbrStatus.last_sync;
  const lines = [];

  if (crawl.artifact_found) {
    lines.push(escapeHtml(t("pbr.lastCrawl", {
      when: _fmtDateTime(crawl.finished_at) || "-",
      state: crawl.healthy ? t("pbr.crawlDone") : (crawl.phase || "?"),
    })));
  } else if ((crawl.viewer_files || []).length) {
    // クロール結果は無いが、手動インポートした分だけは取り込める。
    lines.push(escapeHtml(t("pbr.viewerOnly")));
  } else {
    lines.push(`<span class="status-warn">${escapeHtml(t("pbr.noArtifact"))}</span>`);
  }
  lines.push(escapeHtml(lastSync
    ? t("pbr.lastSync", { when: _fmtDateTime(lastSync.synced_at) || "-", count: lastSync.parsed })
    : t("pbr.neverSynced")));

  if (_pbrStatus.up_to_date) {
    lines.push(`<span class="status-ok">${escapeHtml(t("pbr.statusUpToDate"))}</span>`);
  } else if (crawl.settling) {
    lines.push(`<span class="status-ok">${escapeHtml(t("pbr.statusSettling"))}</span>`);
  } else if (_pbrStatus.blocked) {
    lines.push(`<span class="status-warn">${escapeHtml(t("pbr.statusUnhealthy"))}</span>`);
  } else if (_pbrStatus.has_data) {
    lines.push(`<span class="status-ok">${escapeHtml(t("pbr.statusBehind"))}</span>`);
  }
  (crawl.warnings || []).forEach((w) => {
    lines.push(`<span class="status-warn">⚠ ${escapeHtml(w)}</span>`);
  });
  if (!_pbrStatus.viewer_url) {
    // ビューアの URL が無い構成（クラウドなど）。クロールは手元で行い、
    // 結果はファイル同期で届く、という前提を明示する。
    lines.push(escapeHtml(t("pbr.viewerNotLinked")));
  }

  document.getElementById("pbr-sync-status").innerHTML = lines.join("<br>");

  const yearInput = document.getElementById("pbr-purge-year");
  if (yearInput && !yearInput.value && crawl.end_date) {
    yearInput.value = crawl.end_date.slice(0, 4);
  }
  if (lastSync && lastSync.reconciliation) _renderPbrRecon(lastSync.reconciliation);
  _renderPbrSourceFiles();
}

const _PBR_ROLE_KEY = { crawl: "pbr.roleCrawl", marker: "pbr.roleMarker", viewer: "pbr.roleViewer" };

// 取り込み元ファイルの到着状況。ファイル同期で運ぶ運用のとき、
// 何が届いていて何が来ていないかをここで確かめられる。
function _renderPbrSourceFiles() {
  const box = document.getElementById("pbr-source-details");
  const tbody = document.querySelector("#pbr-source-table tbody");
  if (!box || !tbody) return;
  const crawl = (_pbrStatus || {}).crawl;
  if (!crawl || !crawl.files) {
    box.classList.add("hidden");
    return;
  }
  document.getElementById("pbr-source-dir").textContent =
    t("pbr.sourceDir", { dir: crawl.crawl_dir || "-" });
  tbody.innerHTML = crawl.files.map((f) => `
    <tr>
      <td><code style="font-size:12px">${escapeHtml(f.name)}</code></td>
      <td>${escapeHtml(t(_PBR_ROLE_KEY[f.role] || f.role))}</td>
      <td class="${f.found ? "" : "status-warn"}">${
        f.found ? escapeHtml(_fmtDateTime(f.mtime) || "-") : escapeHtml(t("pbr.notArrived"))
      }</td>
      <td class="num">${f.found ? _fmtBytes(f.size) : "-"}</td>
    </tr>`).join("");
  box.classList.remove("hidden");
}

function _fmtBytes(n) {
  if (n == null) return "-";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

// ---- ファイル同期の相手登録（Syncthing） --------------------------------
//
// Syncthing は双方が相手を登録しないと繋がらない。片側で相手の ID を入れると
// もう片側に「承認待ち」として現れるので、そこを 1 クリックで済ませる。
// フォルダのパス・種別・除外設定はサーバー側が知っているので自動で入る。
//
// 同じパネルを PBR クローラー連携（受信先 PBR_CRAWL_DIR）と取り込みフォルダ
// （受信先 IMPORT_DIR）の 2 箇所で使うので、要素 ID の接頭辞と API を ctx で渡す。

function _makeStCtx(prefix, api, peerName, visible) {
  return { prefix, api, peerName, visible, status: null, pollTimer: null,
           query: () => "" };
}
const _stPbr = _makeStCtx("pbr-st", "/api/sync/pbr/syncthing", "PBRLending-History-Check",
  () => !!window._isAdmin && !!(_pbrStatus || {}).configured);
const _stInbox = _makeStCtx("inbox-st", "/api/inbox/syncthing", "inbox-sender",
  () => !!window._isAdmin && !!(_inboxStatus || {}).configured);

// 承認待ちは相手が登録した瞬間に現れる。こちらは待つ側なので、欄を開いて
// いる間だけ定期的に取り直す（閉じているときに叩き続けても無駄なため）。
const _ST_POLL_MS = 5000;

function _startSyncthingPolling(ctx) {
  if (ctx.pollTimer) return;
  ctx.pollTimer = setInterval(() => {
    const box = document.getElementById(`${ctx.prefix}-details`);
    if (!box || !box.open || box.classList.contains("hidden")) {
      _stopSyncthingPolling(ctx);
      return;
    }
    loadSyncthing(ctx);
  }, _ST_POLL_MS);
}

function _stopSyncthingPolling(ctx) {
  if (!ctx.pollTimer) return;
  clearInterval(ctx.pollTimer);
  ctx.pollTimer = null;
}

[_stPbr, _stInbox].forEach((ctx) => {
  document.getElementById(`${ctx.prefix}-details`)?.addEventListener("toggle", (ev) => {
    if (ev.currentTarget.open) {
      loadSyncthing(ctx);
      _startSyncthingPolling(ctx);
    } else {
      _stopSyncthingPolling(ctx);
    }
  });
});

async function loadSyncthing(ctx = _stPbr) {
  const box = document.getElementById(`${ctx.prefix}-details`);
  if (!box) return;
  // 管理者以外・連携が無効なときは出さない
  if (!ctx.visible()) {
    box.classList.add("hidden");
    return;
  }
  try {
    ctx.status = await fetchJSON(ctx.api + ctx.query());
  } catch (e) {
    ctx.status = null;
  }
  box.classList.remove("hidden");
  _renderSyncthing(ctx);
}

function _renderSyncthing(ctx) {
  const body = document.getElementById(`${ctx.prefix}-body`);
  if (!body) return;
  const st = ctx.status;
  const P = ctx.prefix;

  if (!st || !st.configured) {
    body.innerHTML = `<p class="settings-hint">${escapeHtml((st && st.error) || t("st.notConfigured"))}</p>`;
    return;
  }
  if (!st.reachable) {
    body.innerHTML = `<p class="settings-hint status-warn">${
      escapeHtml(st.error || t("st.unreachable"))}</p>`;
    return;
  }

  const parts = [];

  // 自分の ID（相手に貼ってもらう）
  parts.push(`
    <p class="settings-hint" style="margin:0 0 4px">${escapeHtml(t("st.myId"))}</p>
    <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:12px">
      <code style="font-size:11px;word-break:break-all;flex:1;min-width:220px">${
        escapeHtml(st.my_device_id)}</code>
      <button class="action-btn" id="${P}-copy">${escapeHtml(t("st.copy"))}</button>
      <button class="action-btn" id="${P}-refresh">${escapeHtml(t("st.refresh"))}</button>
    </div>`);

  // 承認待ちが無いときは、相手の操作を待っている状態だと分かるようにする
  if (!(st.pending_devices || []).length) {
    parts.push(`<p class="settings-hint">${escapeHtml(t("st.waiting"))}</p>`);
  }

  // 承認待ち（相手が先に登録した場合）
  (st.pending_devices || []).forEach((d) => {
    // 相手が名前を持たないこともある。その場合は ID の先頭で識別できるようにする。
    const label = d.name || (d.device_id || "").split("-")[0];
    parts.push(`
      <div class="import-note" style="margin-bottom:8px">
        <strong>${escapeHtml(t("st.pending", { name: label }))}</strong><br>
        <code style="font-size:11px;word-break:break-all">${escapeHtml(d.device_id)}</code>
        <div style="margin-top:8px;display:flex;gap:8px">
          <button class="settings-save-btn ${P}-accept" data-id="${escapeHtml(d.device_id)}"
            data-name="${escapeHtml(d.name || "")}">${escapeHtml(t("st.accept"))}</button>
          <button class="action-btn ${P}-dismiss" data-id="${escapeHtml(d.device_id)}">${
            escapeHtml(t("st.dismiss"))}</button>
        </div>
      </div>`);
  });

  // 相手の ID を入力して登録
  parts.push(`
    <div class="settings-row" style="margin-bottom:8px">
      <label class="settings-label">${escapeHtml(t("st.peerId"))}</label>
      <div style="display:flex;gap:8px;flex-wrap:wrap">
        <input id="${P}-peer" class="settings-input" type="text" spellcheck="false"
          placeholder="XXXXXXX-XXXXXXX-..." style="flex:1;min-width:260px;font-family:monospace;font-size:11px" />
        <button class="settings-save-btn" id="${P}-pair">${escapeHtml(t("st.pair"))}</button>
      </div>
      <p class="settings-hint">${escapeHtml(t("st.peerIdHint"))}</p>
    </div>`);

  // 登録済みの相手と接続状況
  if ((st.devices || []).length) {
    parts.push(`<p class="settings-hint" style="margin:12px 0 4px">${
      escapeHtml(t("st.peers"))}</p><ul style="margin:0 0 8px 18px;font-size:13px">` +
      st.devices.map((d) => `<li>${escapeHtml(d.name || d.device_id)} — <span class="${
        d.connected ? "status-ok" : ""}">${escapeHtml(
          t(d.connected ? "st.connected" : "st.disconnected"))}</span></li>`).join("") +
      `</ul>`);
  }

  // フォルダの状態。繋がっていても空振りしていることがあるので件数まで出す。
  if (st.folder) {
    const f = st.folder;
    const lines = [escapeHtml(t("st.folder", {
      id: st.folder_id, path: f.path, type: f.type,
    }))];
    if (f.path !== st.expected_path || f.type !== st.expected_type) {
      lines.push(`<span class="status-warn">${escapeHtml(t("st.folderMismatch", {
        path: st.expected_path, type: st.expected_type }))}</span>`);
    }
    if (f.state) {
      const label = t("st.state." + f.state);
      lines.push(escapeHtml(t("st.folderState", {
        state: label === "st.state." + f.state ? f.state : label,
        files: f.global_files ?? 0,
        need: f.need_files ?? 0,
      })));
    }
    (f.messages || []).forEach((m) => {
      lines.push(`<span class="status-warn">⚠ ${escapeHtml(m)}</span>`);
    });
    // 繋がっているのに 1 件も見えない = どちらかのパス指定が噛み合っていない
    if (st.stalled) {
      lines.push(`<span class="status-warn">${escapeHtml(t("st.stalled"))}</span>`);
    }
    parts.push(`<p class="settings-hint">${lines.join("<br>")}</p>`);
  } else {
    parts.push(`<p class="settings-hint">${escapeHtml(t("st.noFolder"))}</p>`);
  }

  body.innerHTML = parts.join("");
  _wireSyncthingButtons(ctx);
}

function _wireSyncthingButtons(ctx) {
  const P = ctx.prefix;
  document.getElementById(`${P}-copy`)?.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(ctx.status.my_device_id);
      _stResult(ctx, "ok", t("st.copied"));
    } catch (e) {
      _stResult(ctx, "err", t("st.copyFail"));
    }
  });
  document.getElementById(`${P}-refresh`)?.addEventListener("click", () => {
    loadSyncthing(ctx);
  });
  document.getElementById(`${P}-pair`)?.addEventListener("click", () => {
    const id = document.getElementById(`${P}-peer`).value.trim();
    if (!id) return _stResult(ctx, "err", t("st.needId"));
    _stPair(ctx, id, ctx.peerName);
  });
  document.querySelectorAll(`.${P}-accept`).forEach((b) => {
    b.addEventListener("click", () => _stPair(ctx, b.dataset.id, b.dataset.name, true));
  });
  document.querySelectorAll(`.${P}-dismiss`).forEach((b) => {
    b.addEventListener("click", () => _stPost(ctx, `${ctx.api}/dismiss`,
      { device_id: b.dataset.id }, t("st.dismissed")));
  });
}

// approved=true は承認待ちからの承認。同じ API だが、こちらは相手の登録が
// 済んでいるので「相手を待つ」案内を出すと誤解させる。
function _stPair(ctx, deviceId, name, approved = false) {
  return _stPost(ctx, `${ctx.api}/pair`,
    { device_id: deviceId, name: name || undefined },
    t(approved ? "st.approved" : "st.paired"));
}

async function _stPost(ctx, url, body, okMessage) {
  try {
    const resp = await fetch(apiUrl(url), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      throw new Error(err.detail || `HTTP ${resp.status}`);
    }
    _stResult(ctx, "ok", okMessage);
    await loadSyncthing(ctx);
  } catch (e) {
    _stResult(ctx, "err", e.message);
  }
}

function _stResult(ctx, kind, text) {
  const el = document.getElementById(`${ctx.prefix}-result`);
  if (!el) return;
  el.className = `settings-result ${kind}`;
  el.textContent = text;
  el.classList.remove("hidden");
}

// ---- 取り込みフォルダ（inbox） --------------------------------------------
//
// IMPORT_DIR/<取引所>/<ファイル> に置かれた取引履歴を、サーバーのポーラが
// 定期的に取り込む。ここは状態の表示と、手動の「今すぐ確認」「再取り込み」
// 「データを削除」。ポーラが止まっている構成では画面を開いたときに 1 回走査する。

let _inboxStatus = null;
let _inboxSyncing = false;
let _inboxAutoSynced = false;

const _INBOX_STATUS_CLASS = {
  imported: "status-ok", empty: "muted", new: "", pending: "", error: "status-warn",
  too_large: "status-warn", missing: "status-warn", deleted: "muted",
};

async function loadInboxStatus({ autoSync = false } = {}) {
  const section = document.getElementById("inbox-section");
  if (!section) return null;
  try {
    _inboxStatus = await fetchJSON("/api/inbox/status");
  } catch (e) {
    _inboxStatus = null;
  }
  _renderInbox();
  loadSyncthing(_stInbox);
  // ポーラが無い構成（INBOX_POLL_SECONDS=0）の保険: 起動時に 1 回だけ走査する。
  // 従来の PBR 連携だけの構成（IMPORT_DIR 無し）でも同じ。
  const st = _inboxStatus;
  if (autoSync && !_inboxAutoSynced && st && (st.configured || st.legacy_configured)
      && st.poller && !st.poller.active) {
    _inboxAutoSynced = true;
    const c = st.counts || {};
    if ((c.pending || 0) > 0) {
      const banner = _showBanner(t("status.inboxSyncing"));
      const d = await runInboxSync({ auto: true });
      const n = d ? d.imported.length + d.replaced.length : 0;
      banner.textContent = d
        ? t("status.inboxSyncDone", { imported: d.imported.length, replaced: d.replaced.length,
                                      unchanged: d.unchanged, errors: d.errors.length })
        : t("status.inboxSyncFail", { error: "" });
      setTimeout(() => banner.remove(), d ? 6000 : 12000);
      if (n) router();   // 表示中のページを取り込み後のデータで描き直す
    }
  }
  return _inboxStatus;
}

// 取り込みフォルダのカードは、入口（IMPORT_DIR）か従来の PBR 連携のどちらかが
// 設定されていれば出す。入口固有の部分（パス・一覧・今すぐ確認）は入口があるときだけ。
function _syncInboxSectionVisibility() {
  const section = document.getElementById("inbox-section");
  const main = document.getElementById("inbox-main");
  if (!section || !main) return false;
  const st = _inboxStatus;
  const inboxOn = !!(st && st.configured);
  const pbrOn = !!(_pbrStatus && _pbrStatus.configured) || !!(st && st.legacy_configured);
  section.classList.toggle("hidden", !(inboxOn || pbrOn));
  main.classList.toggle("hidden", !inboxOn);
  return inboxOn;
}

function _renderInbox() {
  const st = _inboxStatus;
  if (!_syncInboxSectionVisibility()) return;

  // 入口のパスと（マルチユーザーなら）入口名
  const rootLine = document.getElementById("inbox-root-line");
  rootLine.innerHTML = `<strong>${escapeHtml(t("inbox.root", { path: st.root }))}</strong>` +
    (st.exists ? "" : ` <span class="muted">${escapeHtml(t("inbox.rootMissing"))}</span>`) +
    (st.mkdir_error ? `<br><span class="status-warn">${escapeHtml(t("inbox.mkdirError", { error: st.mkdir_error }))}</span>` : "");
  const nameRow = document.getElementById("inbox-name-row");
  nameRow.classList.toggle("hidden", !st.multi_user);
  if (st.multi_user) {
    const input = document.getElementById("inbox-name-input");
    if (document.activeElement !== input) input.value = st.inbox_name || "";
  }

  // 使えるフォルダ名（ファイル単位）と、フォルダ単位の取引所
  const labels = st.exchange_labels || {};
  const codes = (keys) => (keys || []).map((k) =>
    `<code title="${escapeHtml(labels[k] || k)}">${escapeHtml(k)}</code>`).join(" ");
  document.getElementById("inbox-exchange-list").innerHTML =
    `<strong>${escapeHtml(t("inbox.exchanges"))}</strong> ${codes(st.exchanges)}` +
    ((st.folder_exchanges || []).length
      ? `<br><strong>${escapeHtml(t("inbox.folderExchanges"))}</strong> ${codes(st.folder_exchanges)}`
      : "");

  // ポーラと件数
  const lines = [];
  const p = st.poller;
  if (p && p.active) {
    lines.push(escapeHtml(t("inbox.pollerOn", { sec: p.interval, when: _fmtDateTime(p.last_run) || "-" })));
  } else {
    lines.push(`<span class="muted">${escapeHtml(t("inbox.pollerOff", {
      reason: (p && p.reason) || t("inbox.pollerOffReason") }))}</span>`);
  }
  const c = st.counts || {};
  lines.push(escapeHtml(t("inbox.counts", {
    imported: c.imported || 0, pending: c.pending || 0, error: c.error || 0, missing: c.missing || 0 })));
  document.getElementById("inbox-status-line").innerHTML = lines.join("<br>");

  // 注意（対応外のフォルダ名など）
  const warns = [];
  if ((st.unknown_folders || []).length) {
    warns.push(t("inbox.unknownFolders", { names: st.unknown_folders.join(", ") }));
  }
  if ((st.root_files || []).length) {
    warns.push(t("inbox.rootFiles", { names: st.root_files.join(", ") }));
  }
  if ((st.scan_errors || []).length) {
    warns.push(t("inbox.scanErrors", { names: st.scan_errors.join("; ") }));
  }
  document.getElementById("inbox-warnings").innerHTML =
    warns.map((w) => `<span class="status-warn">⚠ ${escapeHtml(w)}</span>`).join("<br>");

  // ファイル一覧
  const tbody = document.querySelector("#inbox-files-table tbody");
  tbody.innerHTML = "";
  if (!(st.files || []).length) {
    tbody.innerHTML = `<tr><td colspan="7" class="muted">${escapeHtml(t("inbox.noFiles"))}</td></tr>`;
    return;
  }
  st.files.forEach((f) => {
    const tr = document.createElement("tr");
    const cls = _INBOX_STATUS_CLASS[f.status] || "";
    const stLabel = t("inbox.st." + f.status) === "inbox.st." + f.status ? f.status : t("inbox.st." + f.status);
    const changed = f.changed ? ` <span class="muted">(${escapeHtml(t("inbox.changed"))})</span>` : "";
    const isFolder = f.kind === "folder";
    // フォルダ単位（PBR クローラー）は、入口の外の従来設定なら由来のディレクトリも見せる
    const origin = isFolder && f.legacy
      ? `<div class="muted" style="font-size:11px">${escapeHtml(t("inbox.legacyFrom", { label: f.legacy_label || "", dir: f.directory || "" }))}</div>`
      : "";
    const msg = f.message ? `<div class="muted" style="font-size:11px">${escapeHtml(f.message)}</div>` : "";
    const canRetry = ["error", "deleted", "new", "imported", "empty"].includes(f.status);
    const canForce = isFolder && f.status === "blocked";
    const canForget = !!f.batch_id && f.status !== "deleted";
    tr.innerHTML = `
      <td style="white-space:nowrap"><span class="${cls}">${escapeHtml(stLabel)}</span>${changed}</td>
      <td><code style="font-family:monospace;font-size:12px" title="${escapeHtml(f.path)}">${escapeHtml(f.path)}</code>${origin}${msg}</td>
      <td>${escapeHtml((st.exchange_labels || {})[f.exchange] || f.exchange)}</td>
      <td><code style="font-family:monospace">${escapeHtml(f.source)}</code></td>
      <td class="num">${f.tx_count == null ? "-" : f.tx_count}</td>
      <td style="white-space:nowrap;font-size:12px">${escapeHtml(_fmtDateTime(f.imported_at) || "-")}</td>
      <td style="white-space:nowrap;display:flex;gap:6px;align-items:center">
        ${canRetry ? `<button class="tx-link-btn btn-inbox-retry">${t("btn.inboxRetry")}</button>` : ""}
        ${canForce ? `<button class="tx-link-btn btn-inbox-force" style="border-color:#5a4a2a">${t("btn.inboxForce")}</button>` : ""}
        ${canForget ? `<button class="tx-link-btn btn-inbox-forget" style="border-color:#5a2a2a">${t("btn.inboxForget")}</button>` : ""}
      </td>`;
    tr.querySelector(".btn-inbox-retry")?.addEventListener("click", () => retryInboxFile(f.path));
    tr.querySelector(".btn-inbox-force")?.addEventListener("click", () => retryInboxFile(f.path, { force: true }));
    tr.querySelector(".btn-inbox-forget")?.addEventListener("click", () => {
      _clearDialogState();
      _inboxForgetPath = f.path;
      _openDeleteDialog(t("status.inboxForgetTitle"), t("status.inboxForgetMsg", { path: f.path }));
    });
    tbody.appendChild(tr);
  });
}

function _inboxResult(kind, html) {
  const el = document.getElementById("inbox-sync-result");
  if (!el) return;
  el.className = `settings-result ${kind}`;
  el.innerHTML = html;
  el.classList.remove("hidden");
}

async function runInboxSync({ auto = false } = {}) {
  if (_inboxSyncing) return null;
  _inboxSyncing = true;
  const btn = document.getElementById("inbox-sync-btn");
  if (btn) btn.disabled = true;
  if (!auto) _inboxResult("ok", escapeHtml(t("status.inboxSyncing")));
  try {
    const resp = await fetch(apiUrl("/api/inbox/sync"), {
      method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
    });
    const d = await resp.json();
    if (!resp.ok) throw new Error(d.detail || `HTTP ${resp.status}`);
    let text = t("status.inboxSyncDone", {
      imported: d.imported.length, replaced: d.replaced.length,
      unchanged: d.unchanged, errors: d.errors.length });
    if (d.pending.length) text += " " + t("status.inboxSyncPending", { pending: d.pending.length });
    const errs = d.errors.map((e) => `<div class="sync-detail warn">⚠ ${escapeHtml(e.path)}: ${escapeHtml(e.message)}</div>`).join("");
    _inboxResult(d.errors.length ? "err" : "ok", escapeHtml(text) + errs);
    if (d.imported.length || d.replaced.length) {
      loadImportAccountsTable();
      loadImportBatches();
      _txAccountsLoaded = false;
      loadPbrSyncStatus();
    }
    await loadInboxStatus();
    return d;
  } catch (e) {
    _inboxResult("err", escapeHtml(t("status.inboxSyncFail", { error: e.message })));
    return null;
  } finally {
    _inboxSyncing = false;
    if (btn) btn.disabled = false;
  }
}

async function retryInboxFile(path, { force = false } = {}) {
  try {
    const resp = await fetch(apiUrl("/api/inbox/files/retry"), {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path, force }),
    });
    const d = await resp.json();
    if (!resp.ok) throw new Error(d.detail || `HTTP ${resp.status}`);
    if (d.ok) {
      _inboxResult("ok", escapeHtml(t("status.inboxRetryDone", { path })));
      loadImportAccountsTable();
      loadImportBatches();
      _txAccountsLoaded = false;
      loadPbrSyncStatus();
    } else {
      _inboxResult("err", escapeHtml(t("status.inboxRetryFail", { path, error: d.error || "" })));
    }
  } catch (e) {
    _inboxResult("err", escapeHtml(t("status.inboxRetryFail", { path, error: e.message })));
  }
  loadInboxStatus();
}

async function _confirmInboxForget() {
  const path = _inboxForgetPath;
  _inboxForgetPath = null;
  try {
    const resp = await fetch(apiUrl("/api/inbox/files/forget"), {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path }),
    });
    const d = await resp.json();
    if (!resp.ok) throw new Error(d.detail || `HTTP ${resp.status}`);
    _inboxResult("ok", escapeHtml(t("status.inboxForgetDone", { path, count: d.deleted })));
    loadImportAccountsTable();
    loadImportBatches();
    _txAccountsLoaded = false;
  } catch (e) {
    _inboxResult("err", escapeHtml(e.message));
  }
  loadInboxStatus();
}

document.getElementById("inbox-sync-btn")?.addEventListener("click", () => runInboxSync());

document.getElementById("inbox-name-save")?.addEventListener("click", async () => {
  const name = document.getElementById("inbox-name-input").value.trim();
  try {
    const resp = await fetch(apiUrl("/api/inbox/name"), {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
    });
    const d = await resp.json();
    if (!resp.ok) throw new Error(d.detail || `HTTP ${resp.status}`);
    _inboxResult("ok", escapeHtml(t("inbox.nameSaved", { name: d.inbox_name, path: d.root })));
  } catch (e) {
    _inboxResult("err", escapeHtml(t("inbox.nameFail", { error: e.message })));
  }
  loadInboxStatus();
});

function _fmtDateTime(iso) {
  if (!iso) return null;
  const d = new Date(iso);
  if (isNaN(d)) return iso;
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

const _PBR_RECON_CLASS = { ok: "status-ok", accrued_pending: "", warn: "status-warn" };

function _renderPbrRecon(rows) {
  const wrap = document.getElementById("pbr-recon-wrap");
  const tbody = document.querySelector("#pbr-recon-table tbody");
  if (!wrap || !tbody) return;
  if (!rows || rows.length === 0) {
    wrap.classList.add("hidden");
    return;
  }
  tbody.innerHTML = rows.map((r) => `
    <tr>
      <td>${escapeHtml(r.currency)}</td>
      <td class="num">${escapeHtml(r.ledger)}</td>
      <td class="num">${escapeHtml(r.snapshot)}</td>
      <td class="num">${escapeHtml(r.drift)}</td>
      <td class="num">${escapeHtml(r.accrued_interest)}</td>
      <td class="${_PBR_RECON_CLASS[r.status] || ""}">${escapeHtml(t("pbr.status." + r.status))}</td>
    </tr>`).join("");
  wrap.classList.remove("hidden");
}

// 取り込みを実行して画面を更新する。auto=true は起動時の自動取り込み。
async function runPbrSync({ force = false, auto = false } = {}) {
  if (_pbrSyncing) return null;
  _pbrSyncing = true;
  const result = document.getElementById("pbr-sync-result");
  const btn = document.getElementById("pbr-sync-btn");
  if (btn) btn.disabled = true;
  if (result) {
    result.className = "settings-result ok";
    result.textContent = t("pbr.syncRunning");
    result.classList.remove("hidden");
  }
  try {
    const resp = await fetch(apiUrl("/api/sync/pbr"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ force }),
    });
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      throw new Error(err.detail || `HTTP ${resp.status}`);
    }
    const d = await resp.json();
    if (result) {
      result.className = "settings-result ok";
      result.textContent = (auto ? t("pbr.autoSyncDone") + " " : "")
        + t("pbr.syncDone", { parsed: d.parsed, deleted: d.deleted.total })
        + (d.parsed_viewer ? " " + t("pbr.viewerImported", { count: d.parsed_viewer }) : "");
    }
    _renderPbrRecon(d.reconciliation);
    if (d.skip_reasons && Object.keys(d.skip_reasons).length) {
      console.info("pbr sync skip reasons:", d.skip_reasons);
    }
    // 残高が変わるので関連する表を作り直す
    loadImportAccountsTable();
    loadImportBatches();
    _txAccountsLoaded = false;
    await loadPbrSyncStatus();
    loadInboxStatus();
    return d;
  } catch (e) {
    if (result) {
      result.className = "settings-result err";
      result.textContent = t("pbr.syncFail", { error: e.message });
      result.classList.remove("hidden");
    }
    if (auto) console.warn("pbr auto sync failed:", e.message);
    return null;
  } finally {
    _pbrSyncing = false;
    if (btn) btn.disabled = false;
  }
}

// 画面上部に一時的な通知を出す（自動取り込みは非同期に走るため）。
function _showBanner(text) {
  const host = document.querySelector(".main-content") || document.body;
  const el = document.createElement("div");
  el.className = "settings-result ok";
  el.style.cssText = "margin:0 0 12px";
  el.textContent = text;
  host.prepend(el);
  return el;
}

document.getElementById("pbr-sync-btn")?.addEventListener("click", () => {
  const force = !!document.getElementById("pbr-sync-force")?.checked;
  runPbrSync({ force });
});

document.getElementById("pbr-purge-btn")?.addEventListener("click", () => {
  const year = Number(document.getElementById("pbr-purge-year")?.value);
  if (!year) {
    alert(t("pbr.purgeNeedYear"));
    return;
  }
  _clearDialogState();
  _pbrPurgeYear = year;
  _openDeleteDialog(t("pbr.purgeConfirmTitle"), t("pbr.purgeConfirmBody", { year }));
});

// ---- 集計の表示設定 -------------------------------------------------------

// 保存済みの設定を読んでチェックボックスへ反映する。
async function loadPrefs() {
  const box = document.getElementById("prefs-daily-interest");
  if (!box) return;
  try {
    const d = await fetchJSON("/api/prefs");
    box.checked = (d.prefs || {}).include_daily_interest !== false;
  } catch (e) {
    // 読めない場合は既定（含める）のまま
    box.checked = true;
  }
  _renderPrefsVisibility();
}

// PBR Lending を使っていない利用者には、PBR 固有の設定を出さない。
// 表示の判断材料は /api/sync/pbr/status（利用者ごとの状態）から取る。
function _renderPrefsVisibility() {
  const st = _pbrStatus || {};
  const daily = document.getElementById("prefs-daily-interest-row");
  const pbr = document.getElementById("prefs-pbr-sync-row");
  const empty = document.getElementById("prefs-empty");
  if (!daily || !pbr || !empty) return;

  // 日次利息の設定は PBR のデータがある人にだけ意味がある
  const showDaily = !!st.has_pbr_data;
  // 連携の入切は、サーバー側にクロール出力の設定があるときだけ選べる
  const showPbr = !!st.available;

  daily.classList.toggle("hidden", !showDaily);
  pbr.classList.toggle("hidden", !showPbr);
  empty.classList.toggle("hidden", showDaily || showPbr);

  const box = document.getElementById("prefs-pbr-sync");
  if (box) box.checked = !!st.enabled;
}

// 設定を保存し、結果を表示する（成功時は onSaved を呼ぶ）。
async function _savePref(key, value, box, onSaved) {
  const result = document.getElementById("prefs-result");
  const previous = !box.checked;
  box.disabled = true;
  try {
    const resp = await fetch(apiUrl("/api/prefs"), {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ prefs: { [key]: value } }),
    });
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      throw new Error(err.detail || `HTTP ${resp.status}`);
    }
    result.className = "settings-result ok";
    result.textContent = t("prefs.saved");
    result.classList.remove("hidden");
    if (onSaved) await onSaved();
  } catch (e) {
    box.checked = previous;
    result.className = "settings-result err";
    result.textContent = t("prefs.saveFail", { error: e.message });
    result.classList.remove("hidden");
  } finally {
    box.disabled = false;
  }
}

document.getElementById("prefs-daily-interest")?.addEventListener("change", (ev) => {
  const box = ev.currentTarget;
  _savePref("include_daily_interest", box.checked, box, () => {
    // 残高が変わるので集計を作り直す
    loadImportAccountsTable();
    _txAccountsLoaded = false;
  });
});

document.getElementById("prefs-pbr-sync")?.addEventListener("change", (ev) => {
  const box = ev.currentTarget;
  // 連携カードとナビの表示が変わるので状態を取り直す
  _savePref("pbr_sync_enabled", box.checked, box, () => loadPbrSyncStatus());
});

// ---- AI エージェント連携（MCP） -------------------------------------------
//
// エージェントごとに接続トークンを発行し、/mcp へ Authorization: Bearer で
// 送ってもらう。平文のトークンは発行した直後の応答にしか無い（サーバーは
// ハッシュだけを持つ）ので、その場で見せてコピーしてもらう。

function _mcpEndpoint() {
  return apiUrl("/mcp");
}

function _mcpResult(ok, text) {
  const result = document.getElementById("mcp-result");
  if (!result) return;
  result.className = "settings-result " + (ok ? "ok" : "err");
  result.textContent = text;
  result.classList.remove("hidden");
}

// クリップボードへ書く。navigator.clipboard は https か localhost でしか使えない
// ため、http の公開 URL で開いたときは選択してコピーする古い方法に倒す。
async function _copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch (e) {
      // 下の方法を試す
    }
  }
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.setAttribute("readonly", "");
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try {
    ok = document.execCommand("copy");
  } catch (e) {
    ok = false;
  }
  ta.remove();
  return ok;
}

async function _copyFrom(button, text) {
  const ok = await _copyText(text);
  const original = button.textContent;
  button.textContent = ok ? t("mcp.copied") : original;
  if (!ok) _mcpResult(false, t("mcp.copyFail"));
  setTimeout(() => { button.textContent = original; }, 1500);
}

async function loadMcpTokens() {
  const section = document.getElementById("mcp-section");
  const tbody = document.querySelector("#mcp-tokens-table tbody");
  if (!section || !tbody) return;
  let data;
  try {
    data = await fetchJSON("/api/mcp/tokens");
  } catch (e) {
    section.classList.add("hidden");
    return;
  }
  // mcp パッケージの無い古い環境では受け口が無いので、カードごと出さない
  section.classList.toggle("hidden", !data.available);
  if (!data.available) return;
  document.getElementById("mcp-endpoint").textContent = _mcpEndpoint();

  loadMcpChanges();
  const tokens = data.tokens || [];
  if (tokens.length === 0) {
    tbody.innerHTML = `<tr><td colspan="6" class="muted">${t("mcp.none")}</td></tr>`;
    return;
  }
  tbody.innerHTML = "";
  tokens.forEach((tok) => {
    const tr = document.createElement("tr");
    const access = tok.write
      ? `<span class="mcp-access-write">${t("mcp.accessWrite")}</span>`
      : escapeHtml(t("mcp.accessRead"));
    tr.innerHTML = `
      <td>${escapeHtml(tok.label)}</td>
      <td style="white-space:nowrap">${access}</td>
      <td style="white-space:nowrap"><code class="mcp-code" style="overflow-wrap:normal">…${escapeHtml(tok.hint || "")}</code></td>
      <td style="white-space:nowrap">${escapeHtml(tok.created_at ? fmtDate(tok.created_at) : "-")}</td>
      <td style="white-space:nowrap">${escapeHtml(tok.last_used_at ? fmtDate(tok.last_used_at) : t("mcp.neverUsed"))}</td>
      <td><button type="button" class="tx-link-btn" style="border-color:#5a2a2a">${t("mcp.revoke")}</button></td>
    `;
    tr.querySelector("button").addEventListener("click", () => _revokeMcpToken(tok));
    tbody.appendChild(tr);
  });
}

// エージェントが MCP で台帳を変えた記録。何が変わったかを、エージェントに聞かずに
// 画面で確かめられるようにする。
function _mcpTxBrief(tx) {
  if (!tx) return "";
  const legs = [];
  if (tx.received_asset) legs.push(`+${tx.received_amount} ${tx.received_asset}`);
  if (tx.sent_asset) legs.push(`-${tx.sent_amount} ${tx.sent_asset}`);
  if (tx.fee_asset) legs.push(`${t("mcp.fee")} ${tx.fee_amount} ${tx.fee_asset}`);
  return `${fmtDate(tx.timestamp)} ${tx.account} ${_txTypeLabel(tx)} ${legs.join(" ")}`;
}

function _mcpChangeDetail(ch) {
  const d = ch.detail || {};
  switch (ch.action) {
    case "add":
    case "restore":
      return _mcpTxBrief(d.after);
    case "delete":
      return _mcpTxBrief(d.before);
    case "update":
      return `${_mcpTxBrief(d.before)} → ${_mcpTxBrief(d.after)}`;
    case "exclude":
      return `${_mcpTxBrief(d.before)}（${t("mcp.reason")}: ${d.reason || ""}）`;
    case "sync":
      if (d.error) return t("mcp.syncFailed", { target: d.target, error: d.error });
      return t("mcp.syncDone", {
        target: d.target,
        imported: d.result ? d.result.total_imported : 0,
        failed: d.result ? d.result.failed : 0,
      });
    default:
      return "";
  }
}

async function loadMcpChanges() {
  const tbody = document.querySelector("#mcp-changes-table tbody");
  if (!tbody) return;
  let data;
  try {
    data = await fetchJSON("/api/mcp/changes?limit=50");
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="4" class="muted">${escapeHtml(t("mcp.changesFail", { error: e.message }))}</td></tr>`;
    return;
  }
  const changes = data.changes || [];
  if (changes.length === 0) {
    tbody.innerHTML = `<tr><td colspan="4" class="muted">${t("mcp.noChanges")}</td></tr>`;
    return;
  }
  tbody.innerHTML = changes.map((ch) => `
    <tr>
      <td style="white-space:nowrap">${escapeHtml(fmtDate(ch.at))}</td>
      <td>${escapeHtml(ch.actor)}</td>
      <td style="white-space:nowrap">${escapeHtml(t("mcp.action." + ch.action))}</td>
      <td>${escapeHtml(_mcpChangeDetail(ch))}</td>
    </tr>`).join("");
}

function _showNewMcpToken(token) {
  const box = document.getElementById("mcp-new-token");
  document.getElementById("mcp-new-token-value").textContent = token;
  document.getElementById("mcp-example").textContent =
    `claude mcp add --transport http cryptosummary ${_mcpEndpoint()} ` +
    `--header "Authorization: Bearer ${token}" --scope user`;
  box.classList.remove("hidden");
}

async function _issueMcpToken() {
  const input = document.getElementById("mcp-label");
  const btn = document.getElementById("mcp-issue-btn");
  const label = input.value.trim();
  if (!label) {
    _mcpResult(false, t("mcp.labelRequired"));
    input.focus();
    return;
  }
  const writeBox = document.getElementById("mcp-write");
  btn.disabled = true;
  try {
    const resp = await fetch(apiUrl("/api/mcp/tokens"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ label, write: !!(writeBox && writeBox.checked) }),
    });
    const d = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(d.detail || `HTTP ${resp.status}`);
    input.value = "";
    // 次のトークンまで書き込みを許可したまま発行してしまわないよう、チェックを外しておく
    if (writeBox) writeBox.checked = false;
    _showNewMcpToken(d.token);
    _mcpResult(true, t("mcp.issued", { label: d.record.label }));
    await loadMcpTokens();
  } catch (e) {
    _mcpResult(false, t("mcp.issueFail", { error: e.message }));
  } finally {
    btn.disabled = false;
  }
}

async function _revokeMcpToken(tok) {
  if (!confirm(t("mcp.revokeConfirm", { label: tok.label }))) return;
  try {
    const resp = await fetch(apiUrl(`/api/mcp/tokens/${encodeURIComponent(tok.id)}`), {
      method: "DELETE",
    });
    const d = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(d.detail || `HTTP ${resp.status}`);
    _mcpResult(true, t("mcp.revoked", { label: tok.label }));
    await loadMcpTokens();
  } catch (e) {
    _mcpResult(false, t("mcp.revokeFail", { error: e.message }));
  }
}

document.getElementById("mcp-issue-btn")?.addEventListener("click", _issueMcpToken);
document.getElementById("mcp-label")?.addEventListener("keydown", (ev) => {
  if (ev.key === "Enter") {
    ev.preventDefault();
    _issueMcpToken();
  }
});
document.getElementById("mcp-endpoint-copy")?.addEventListener("click", (ev) => {
  _copyFrom(ev.currentTarget, _mcpEndpoint());
});
document.getElementById("mcp-new-token-copy")?.addEventListener("click", (ev) => {
  _copyFrom(ev.currentTarget, document.getElementById("mcp-new-token-value").textContent);
});

// 管理者設定ページ: スキャン用キーのステータスを管理者設定ページに反映する。
async function loadSystemKeys() {
  function _setKeyStatus(id, info) {
    const el = document.getElementById(id);
    if (!el) return;
    info = info || {};
    if (info.stored) {
      el.textContent = t("label.keySet");
      el.className = "settings-hint key-set";
    } else if (info.env) {
      el.textContent = t("system.fromEnv");
      el.className = "settings-hint key-set";
    } else {
      el.textContent = t("label.keyNotSet");
      el.className = "settings-hint key-unset";
    }
  }
  try {
    const data = await fetchJSON("/api/system-keys");
    const p = data.providers || {};
    _setKeyStatus("system-etherscan-status", p.etherscan);
    _setKeyStatus("system-helius-status", p.helius);
    _setKeyStatus("system-aptos-status", p.aptos);
  } catch (e) {
    // 管理者でない場合は 403 — 無視
  }
}


// 設定ページ（#admin）全体を初期化・データ取得する。前半の集計の設定と MCP は
// 利用者ごとの設定なので全員に、後半の共通設定は管理者にだけ出す（loadMeta）。
async function loadAdminPage() {
  loadPrefs();
  // 集計の設定の PBR 行は、PBR の状態（データの有無・連携の可否）で出し分ける
  loadPbrSyncStatus();
  // 発行直後のトークンは、ページを離れて戻ったら出し続けない（画面に残さない）
  document.getElementById("mcp-new-token")?.classList.add("hidden");
  loadMcpTokens();

  // 管理者以外が #admin を直接開いても、共通設定の API は 403 になるだけなので呼ばない
  if (!window._isAdmin) return;
  await loadSystemKeys();
  try {
    const cfg = await fetchJSON("/api/admin-config");

    const setStatus = (id, isSet) => {
      const el = document.getElementById(id);
      if (!el) return;
      el.textContent = isSet ? t("label.keySet") : t("label.keyNotSet");
      el.className = "settings-hint " + (isSet ? "key-set" : "key-unset");
    };

    // OAuth セクション（マルチユーザーのみ表示）
    const oauthSection = document.getElementById("admin-oauth-section");
    if (oauthSection) oauthSection.classList.toggle("hidden", !cfg.multi_user);
    const emailsSection = document.getElementById("admin-emails-section");
    if (emailsSection) emailsSection.classList.toggle("hidden", !cfg.multi_user);

    // フォーム値を設定
    const baseUrlEl = document.getElementById("admin-base-url");
    if (baseUrlEl) baseUrlEl.value = cfg.base_url || "";

    const googleIdEl = document.getElementById("admin-google-id");
    if (googleIdEl) googleIdEl.value = cfg.google_client_id || "";

    setStatus("admin-google-secret-status", cfg.google_client_secret_set);
    setStatus("admin-cs-secret-status", cfg.cs_secret_key_set);
    setStatus("admin-coingecko-status", cfg.coingecko_api_key_set);

    const emailsEl = document.getElementById("admin-emails-input");
    if (emailsEl) emailsEl.value = cfg.admin_emails || "";

    // スキャンキーのステータスは loadSystemKeys() が設定済み
  } catch (e) {
    console.warn("[crypto-summary] admin config load:", e);
  }
}

// 管理者設定: OAuth 保存ボタン
document.getElementById("admin-oauth-save-btn")?.addEventListener("click", async () => {
  const result = document.getElementById("admin-oauth-result");
  result.classList.add("hidden");
  const baseUrl = (document.getElementById("admin-base-url")?.value || "").trim().replace(/\/$/, "");
  const googleId = (document.getElementById("admin-google-id")?.value || "").trim();
  const googleSecret = (document.getElementById("admin-google-secret")?.value || "").trim();
  try {
    const resp = await fetch(apiUrl("/api/admin-config"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ base_url: baseUrl, google_client_id: googleId, google_client_secret: googleSecret }),
    });
    const d = await resp.json();
    if (!resp.ok) throw new Error(d.detail || `HTTP ${resp.status}`);
    result.className = "settings-result ok";
    result.textContent = t("status.settingsSaved");
    result.classList.remove("hidden");
    document.getElementById("admin-google-secret").value = "";
    loadAdminPage();
  } catch (e) {
    result.className = "settings-result err";
    result.textContent = t("status.settingsSaveFail", { error: e.message });
    result.classList.remove("hidden");
  }
});

// 管理者設定: ADMIN_EMAILS 保存ボタン
document.getElementById("admin-emails-save-btn")?.addEventListener("click", async () => {
  const result = document.getElementById("admin-emails-result");
  result.classList.add("hidden");
  const emails = (document.getElementById("admin-emails-input")?.value || "").trim();
  try {
    const resp = await fetch(apiUrl("/api/admin-config"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ admin_emails: emails }),
    });
    const d = await resp.json();
    if (!resp.ok) throw new Error(d.detail || `HTTP ${resp.status}`);
    result.className = "settings-result ok";
    result.textContent = t("status.settingsSaved");
    result.classList.remove("hidden");
  } catch (e) {
    result.className = "settings-result err";
    result.textContent = t("status.settingsSaveFail", { error: e.message });
    result.classList.remove("hidden");
  }
});

// 管理者設定: CoinGecko API Key 保存ボタン
document.getElementById("admin-coingecko-save-btn")?.addEventListener("click", async () => {
  const result = document.getElementById("admin-coingecko-result");
  result.classList.add("hidden");
  const key = (document.getElementById("admin-coingecko-input")?.value || "").trim();
  if (!key) {
    result.className = "settings-result err";
    result.textContent = t("status.systemKeysEmpty");
    result.classList.remove("hidden");
    return;
  }
  try {
    const resp = await fetch(apiUrl("/api/admin-config"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ coingecko_api_key: key }),
    });
    const d = await resp.json();
    if (!resp.ok) throw new Error(d.detail || `HTTP ${resp.status}`);
    result.className = "settings-result ok";
    result.textContent = t("status.settingsSaved");
    result.classList.remove("hidden");
    document.getElementById("admin-coingecko-input").value = "";
    loadAdminPage();
  } catch (e) {
    result.className = "settings-result err";
    result.textContent = t("status.settingsSaveFail", { error: e.message });
    result.classList.remove("hidden");
  }
});

function setupImportTabs() {
  if (_importTabsReady) return;
  _importTabsReady = true;
  document.querySelectorAll(".import-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tab = btn.dataset.tab;
      document.querySelectorAll(".import-tab").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      document.querySelectorAll(".import-tab-content").forEach((c) => c.classList.add("hidden"));
      const content = document.getElementById(`import-tab-${tab}`);
      if (content) content.classList.remove("hidden");
    });
  });
}

async function ensureImportExchanges() {
  if (_importExchangesLoaded) return;
  const sel = document.getElementById("import-csv-exchange");
  try {
    const data = await fetchJSON("/api/import/exchanges");
    sel.innerHTML = "";
    data.exchanges.forEach((ex) => {
      const opt = document.createElement("option");
      opt.value = ex.value;
      opt.textContent = ex.label;
      sel.appendChild(opt);
    });
    _importExchangesLoaded = true;
  } catch (e) { console.warn("[crypto-summary] dropdown/options load failed:", e); }
}

async function loadImportAccountsTable() {
  const tbody = document.querySelector("#import-accounts-table tbody");
  if (!tbody) return;
  tbody.innerHTML = `<tr><td colspan="5" class="loading">${t("label.loading")}</td></tr>`;
  try {
    const data = await fetchJSON("/api/sources?currency=USD");
    tbody.innerHTML = "";
    if (data.sources.length === 0) {
      tbody.innerHTML = `<tr><td colspan="5" class="muted">${t("label.noAccountsHere")}</td></tr>`;
      return;
    }
    data.sources.forEach((s) => {
      const tr = document.createElement("tr");
      const firstId = (s.source_ids && s.source_ids.length) ? s.source_ids[0] : s.source;
      tr.innerHTML = `
        <td>${escapeHtml(s.source)}</td>
        <td><span class="muted" style="font-size:12px;font-family:monospace">${escapeHtml(s.source_ids.join(", "))}</span></td>
        <td class="num">${s.tx_count}</td>
        <td style="white-space:nowrap;font-size:12px">${fmtPeriod(s.first_ts, s.last_ts)}</td>
        <td style="white-space:nowrap;display:flex;gap:6px;align-items:center">
          <button class="tx-link-btn btn-csv-import">${t("btn.csvAppend")}</button>
          <button class="tx-link-btn btn-clear-account" style="border-color:#5a2a2a">${t("btn.clearAll")}</button>
        </td>
      `;
      tr.querySelector(".btn-csv-import").addEventListener("click", () => {
        document.querySelector(".import-tab[data-tab='csv']").click();
        document.getElementById("import-csv-account").value = firstId;
        document.getElementById("import-csv-account").scrollIntoView({ behavior: "smooth" });
      });
      tr.querySelector(".btn-clear-account").addEventListener("click", () => {
        _clearDialogState();
        _accountClearTarget = s.source;
        _openDeleteDialog(t("status.accountClearConfirmTitle"),
          t("status.accountClearConfirmBody", { account: s.source, ids: s.source_ids.join(", "), count: s.tx_count }));
      });
      _appendDetailToggle(tr, [
        { label: t("th.sourceId"), value: `<code>${escapeHtml(s.source_ids.join(", "))}</code>` },
        { label: t("th.txCount"),  value: String(s.tx_count) },
      ]);
      tbody.appendChild(tr);
    });
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="5" class="muted">${t("status.error")}${escapeHtml(e.message)}</td></tr>`;
  }
}

async function loadImportBatches() {
  const tbody = document.querySelector("#import-batches-table tbody");
  if (!tbody) return;
  tbody.innerHTML = `<tr><td colspan="7" class="loading">${t("label.loading")}</td></tr>`;
  try {
    const data = await fetchJSON("/api/import/batches");
    tbody.innerHTML = "";
    if (!data.batches || data.batches.length === 0) {
      tbody.innerHTML = `<tr><td colspan="7" class="muted">${t("label.noCsvHistory")}</td></tr>`;
      return;
    }
    data.batches.forEach((b) => {
      const tr = document.createElement("tr");
      // existing_count が tx_count と異なる場合は残存件数を併記
      const countLabel = b.existing_count === b.tx_count
        ? `${b.tx_count}`
        : `${b.existing_count} / ${b.tx_count}`;
      tr.innerHTML = `
        <td style="white-space:nowrap">${fmtDate(b.imported_at + "Z")}</td>
        <td>${escapeHtml(b.account)}</td>
        <td>${escapeHtml(b.exchange_label)}</td>
        <td><span class="muted" style="font-size:12px">${escapeHtml(b.filename || "-")}</span></td>
        <td class="num">${countLabel}</td>
        <td style="white-space:nowrap;font-size:12px">${fmtPeriod(b.first_ts, b.last_ts)}</td>
        <td><button class="tx-link-btn" style="border-color:#5a2a2a">${t("btn.deleteByFile")}</button></td>
      `;
      tr.querySelector(".tx-link-btn").addEventListener("click", () => {
        const desc = `${b.exchange_label} / ${b.filename || "-"}（${t("filter.count", { count: b.existing_count })}）`;
        showBatchDeleteDialog(b.id, desc, b);
      });
      _appendDetailToggle(tr, [
        { label: t("th.importedAt"), value: fmtDate(b.imported_at + "Z") },
        { label: t("th.exchange"),   value: escapeHtml(b.exchange_label) },
        { label: t("th.file"),       value: `<span class="muted" style="font-size:12px">${escapeHtml(b.filename || "-")}</span>` },
        { label: t("th.txCount"),    value: countLabel },
      ]);
      tbody.appendChild(tr);
    });
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="7" class="muted">${t("status.error")}${escapeHtml(e.message)}</td></tr>`;
  }
}

async function loadApiAccountsTable() {
  const tbody = document.querySelector("#import-api-accounts-table tbody");
  if (!tbody) return;
  tbody.innerHTML = `<tr><td colspan="5" class="loading">${t("label.loading")}</td></tr>`;
  try {
    const data = await fetchJSON("/api/account-apis");
    tbody.innerHTML = "";
    if (!data.accounts || data.accounts.length === 0) {
      tbody.innerHTML = `<tr><td colspan="5" class="muted">${t("label.noApiAccounts")}</td></tr>`;
      return;
    }
    data.accounts.forEach((a) => {
      const tr = document.createElement("tr");
      const registeredAt = a.created_at ? fmtDate(a.created_at) : "-";
      tr.innerHTML = `
        <td><code style="font-family:monospace">${escapeHtml(a.source_id)}</code></td>
        <td>${escapeHtml(a.exchange_label || a.exchange)}</td>
        <td>${escapeHtml(a.category)}</td>
        <td style="white-space:nowrap">${escapeHtml(registeredAt)}</td>
        <td style="white-space:nowrap;display:flex;gap:6px;align-items:center">
          <button class="tx-link-btn btn-api-sync">${t("btn.sync")}</button>
          <button class="tx-link-btn btn-api-delete" style="border-color:#5a2a2a">${t("btn.delete")}</button>
        </td>
      `;
      tr.querySelector(".btn-api-sync").addEventListener("click", async (e) => {
        const btn = e.currentTarget;
        btn.disabled = true;
        btn.textContent = t("btn.syncing");
        const result = document.getElementById("import-api-result");
        result.className = "settings-result ok";
        result.textContent = t("status.walletScanning", { id: a.source_id });
        result.classList.remove("hidden");
        try {
          const resp = await fetch(apiUrl(`/api/account-apis/${encodeURIComponent(a.source_id)}/sync`), {
            method: "POST",
          });
          const d = await resp.json();
          if (!resp.ok) throw new Error(d.detail || `HTTP ${resp.status}`);
          result.className = "settings-result ok";
          result.textContent = t("status.apiSyncDone", { fetched: d.fetched, imported: d.imported, id: a.source_id });
          loadImportAccountsTable();
          _txAccountsLoaded = false;
        } catch (err) {
          result.className = "settings-result err";
          result.textContent = t("status.apiSyncFail", { error: err.message });
        } finally {
          btn.disabled = false;
          btn.textContent = t("btn.sync");
        }
      });
      tr.querySelector(".btn-api-delete").addEventListener("click", () => {
        _clearDialogState();
        _apiDeleteSourceId = a.source_id;
        _openDeleteDialog(t("status.apiDelConfirmTitle"),
          t("status.apiDelConfirmMsg", { id: a.source_id, exchange: a.exchange_label || a.exchange }));
      });
      tbody.appendChild(tr);
    });
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="5" class="muted">${t("status.error")}${escapeHtml(e.message)}</td></tr>`;
  }
}

function readFileAsBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      // result: "data:...;base64,XXXX" → カンマ以降を取り出す
      const res = reader.result;
      const comma = res.indexOf(",");
      resolve(comma >= 0 ? res.slice(comma + 1) : res);
    };
    reader.onerror = () => reject(new Error(t("status.fileReadFail")));
    reader.readAsDataURL(file);
  });
}

// CSV インポートボタン
document.getElementById("import-csv-btn").addEventListener("click", async () => {
  const result = document.getElementById("import-csv-result");
  result.classList.add("hidden");

  const exchange = document.getElementById("import-csv-exchange").value;
  const fileInput = document.getElementById("import-csv-file");
  const sourceId = document.getElementById("import-csv-account").value.trim();

  if (!fileInput.files || fileInput.files.length === 0) {
    result.className = "settings-result err";
    result.textContent = t("status.noFile");
    result.classList.remove("hidden");
    return;
  }

  const file = fileInput.files[0];

  result.className = "settings-result ok";
  result.textContent = t("status.importRunning");
  result.classList.remove("hidden");

  try {
    const contentB64 = await readFileAsBase64(file);
    const resp = await fetch(apiUrl("/api/import/csv"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        exchange,
        filename: file.name,
        account: sourceId || null,
        content_b64: contentB64,
      }),
    });
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      throw new Error(err.detail || `HTTP ${resp.status}`);
    }
    const d = await resp.json();
    result.className = "settings-result ok";
    if (d.parsed === 0) {
      result.textContent = d.message || t("label.noTxFound");
    } else {
      result.textContent = t("status.importDone", { parsed: d.parsed, imported: d.imported, source: d.source });
    }
    if (d.skipped) {
      // 理由キーは unknown_kubun:<値> のように可変なので翻訳せずコンソールへ
      result.textContent += " " + t("status.importSkipped", { skipped: d.skipped });
      console.info("import skip reasons:", d.skip_reasons);
    }
    if (d.replaced) {
      result.textContent += " " + t("status.importReplaced", { replaced: d.replaced });
    }
    result.classList.remove("hidden");
    fileInput.value = "";
    loadImportAccountsTable();
    loadImportBatches();
    // 取引履歴・ダッシュボードの選択肢をリセット
    _txAccountsLoaded = false;
  } catch (e) {
    result.className = "settings-result err";
    result.textContent = t("status.importFail", { error: e.message });
    result.classList.remove("hidden");
  }
});

// API口座登録ボタン
document.getElementById("import-api-register-btn").addEventListener("click", async () => {
  const result = document.getElementById("import-api-result");
  result.classList.add("hidden");

  const exchange = document.getElementById("import-api-exchange").value;
  const sourceId = document.getElementById("import-api-source-id").value.trim();
  const apiKey = document.getElementById("import-api-key").value.trim();
  const apiSecret = document.getElementById("import-api-secret").value.trim();
  const category = document.getElementById("import-api-category").value;

  if (!sourceId || !apiKey || !apiSecret) {
    result.className = "settings-result err";
    result.textContent = t("status.apiRequired");
    result.classList.remove("hidden");
    return;
  }

  try {
    const resp = await fetch(apiUrl("/api/account-apis"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ exchange, source_id: sourceId, api_key: apiKey, api_secret: apiSecret, category }),
    });
    const d = await resp.json();
    if (!resp.ok) throw new Error(d.detail || `HTTP ${resp.status}`);

    result.className = "settings-result ok";
    result.textContent = t("status.apiRegDone", { id: sourceId });
    result.classList.remove("hidden");

    // フォームをクリア（セキュリティのため即座に消去）
    document.getElementById("import-api-source-id").value = "";
    document.getElementById("import-api-key").value = "";
    document.getElementById("import-api-secret").value = "";

    loadApiAccountsTable();
  } catch (e) {
    result.className = "settings-result err";
    result.textContent = t("status.apiRegFail", { error: e.message });
    result.classList.remove("hidden");
  }
});

// 登録済みウォレット一覧テーブルを描画する
async function loadWalletsTable() {
  const tbody = document.querySelector("#import-wallets-table tbody");
  if (!tbody) return;
  tbody.innerHTML = `<tr><td colspan="6" class="loading">${t("label.loading")}</td></tr>`;
  try {
    const data = await fetchJSON("/api/wallets");
    tbody.innerHTML = "";
    if (!data.wallets || data.wallets.length === 0) {
      tbody.innerHTML = `<tr><td colspan="6" class="muted">${t("label.noWallets")}</td></tr>`;
      return;
    }
    data.wallets.forEach((w) => {
      const tr = document.createElement("tr");
      const registeredAt = w.created_at ? fmtDate(w.created_at) : "-";
      const lastTx = w.last_tx_ts ? fmtDate(w.last_tx_ts) : "-";
      const shortAddr = w.address.length > 16
        ? `${w.address.slice(0, 8)}…${w.address.slice(-6)}` : w.address;
      tr.innerHTML = `
        <td><code style="font-family:monospace">${escapeHtml(w.source_id)}</code></td>
        <td><code style="font-family:monospace" title="${escapeHtml(w.address)}">${escapeHtml(shortAddr)}</code></td>
        <td>${escapeHtml(w.chain_label || w.chain)}</td>
        <td style="white-space:nowrap">${escapeHtml(registeredAt)}</td>
        <td style="white-space:nowrap">${escapeHtml(lastTx)}</td>
        <td style="white-space:nowrap;display:flex;gap:6px;align-items:center">
          <button class="tx-link-btn btn-wallet-sync">${t("btn.sync")}</button>
          <button class="tx-link-btn btn-wallet-delete" style="border-color:#5a2a2a">${t("btn.delete")}</button>
        </td>
      `;
      tr.querySelector(".btn-wallet-sync").addEventListener("click", async (e) => {
        const btn = e.currentTarget;
        btn.disabled = true;
        btn.textContent = t("btn.syncing");
        const result = document.getElementById("import-wallet-result");
        result.className = "settings-result ok";
        result.textContent = t("status.walletScanning", { id: w.source_id });
        result.classList.remove("hidden");
        try {
          const resp = await fetch(apiUrl(`/api/wallets/${encodeURIComponent(w.source_id)}/sync`), {
            method: "POST",
          });
          const d = await resp.json();
          if (!resp.ok) throw new Error(d.detail || `HTTP ${resp.status}`);
          result.className = "settings-result ok";
          result.innerHTML =
            escapeHtml(t("status.walletSyncDone", { fetched: d.fetched, imported: d.imported, id: w.source_id }))
            + syncWarningHtml(d.warnings);
          loadImportAccountsTable();
          loadWalletsTable();  // 最終取引日を更新
          _txAccountsLoaded = false;
        } catch (err) {
          result.className = "settings-result err";
          result.textContent = t("status.apiSyncFail", { error: err.message });
        } finally {
          btn.disabled = false;
          btn.textContent = t("btn.sync");
        }
      });
      tr.querySelector(".btn-wallet-delete").addEventListener("click", () => {
        _clearDialogState();
        _walletDeleteSourceId = w.source_id;
        _openDeleteDialog(t("status.walletDelConfirmTitle"),
          t("status.walletDelConfirmMsg", { id: w.source_id }));
      });
      _appendDetailToggle(tr, [
        { label: t("th.address"), value: `<code>${escapeHtml(w.address)}</code>` },
        { label: t("th.chain"), value: escapeHtml(w.chain_label || w.chain) },
        { label: t("th.registeredAt"), value: escapeHtml(registeredAt) },
      ]);
      tbody.appendChild(tr);
    });
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="6" class="muted">${t("status.error")}${escapeHtml(e.message)}</td></tr>`;
  }
}

// 全ウォレット一括同期。API のレート制限があるため逐次実行し、
// 1件失敗しても残りを継続して最後に結果を集約表示する。
const _walletSyncAllBtn = document.getElementById("wallet-sync-all-btn");
if (_walletSyncAllBtn) {
  _walletSyncAllBtn.addEventListener("click", async () => {
    const btn = _walletSyncAllBtn;
    if (btn.disabled) return;
    const result = document.getElementById("import-wallet-result");

    let wallets;
    try {
      wallets = (await fetchJSON("/api/wallets")).wallets || [];
    } catch (e) {
      result.className = "settings-result err";
      result.textContent = t("status.syncAllError", { error: e.message });
      result.classList.remove("hidden");
      return;
    }
    if (wallets.length === 0) {
      result.className = "settings-result";
      result.textContent = t("status.walletSyncAllNone");
      result.classList.remove("hidden");
      return;
    }

    const origText = btn.textContent;
    btn.disabled = true;
    btn.textContent = t("btn.syncAllRunning");
    // 実行中は行内の同期/削除ボタンも押せないようにする
    document.querySelectorAll("#import-wallets-table .btn-wallet-sync, #import-wallets-table .btn-wallet-delete")
      .forEach((b) => { b.disabled = true; });
    result.className = "settings-result ok";
    result.classList.remove("hidden");

    const results = [];
    try {
      for (let i = 0; i < wallets.length; i++) {
        const w = wallets[i];
        result.textContent = t("status.walletSyncAllProgress", {
          done: i + 1, total: wallets.length, id: w.source_id,
        });
        try {
          const resp = await fetch(`/api/wallets/${encodeURIComponent(w.source_id)}/sync`, {
            method: "POST",
          });
          const d = await resp.json();
          if (!resp.ok) throw new Error(d.detail || `HTTP ${resp.status}`);
          results.push({ source_id: w.source_id, ok: true, fetched: d.fetched,
                         imported: d.imported, warnings: d.warnings || [] });
        } catch (e) {
          results.push({ source_id: w.source_id, ok: false, error: e.message });
        }
      }

      const succeeded = results.filter((r) => r.ok);
      const failed = results.filter((r) => !r.ok);
      result.className = "settings-result " + (failed.length === 0 ? "ok" : "err");
      let msg = t("status.syncAllDone", {
        succeeded: succeeded.length, total: results.length,
        imported: succeeded.reduce((s, r) => s + r.imported, 0),
        fetched: succeeded.reduce((s, r) => s + r.fetched, 0),
      });
      if (failed.length > 0) {
        const detail = failed.map((r) => `${r.source_id}: ${r.error}`).join(" / ");
        msg += `<div class="sync-detail">${t("status.syncAllFailed", { count: failed.length, detail: escapeHtml(detail) })}</div>`;
      }
      msg += syncWarningHtml(
        succeeded.flatMap((r) => (r.warnings || []).map((w) => `${r.source_id}: ${w}`)));
      result.innerHTML = msg;
    } finally {
      btn.disabled = false;
      btn.textContent = origText;
      loadWalletsTable();  // 最終取引日を更新（行内ボタンの disabled も解除される）
      loadImportAccountsTable();
      _txAccountsLoaded = false;
    }
  });
}

// システム設定: スキャン用キー保存ボタン（管理者のみ）
const _systemKeysSaveBtn = document.getElementById("system-keys-save-btn");
if (_systemKeysSaveBtn) {
  _systemKeysSaveBtn.addEventListener("click", async () => {
    const result = document.getElementById("system-keys-result");
    result.classList.add("hidden");

    const etherscan = document.getElementById("system-etherscan").value.trim();
    const helius = document.getElementById("system-helius").value.trim();
    const aptos = document.getElementById("system-aptos").value.trim();

    // 空欄のフィールドは送らない（＝変更なし）
    const body = {};
    if (etherscan) body.etherscan = etherscan;
    if (helius) body.helius = helius;
    if (aptos) body.aptos = aptos;

    if (Object.keys(body).length === 0) {
      result.className = "settings-result err";
      result.textContent = t("status.systemKeysEmpty");
      result.classList.remove("hidden");
      return;
    }

    try {
      const resp = await fetch(apiUrl("/api/system-keys"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const d = await resp.json();
      if (!resp.ok) throw new Error(d.detail || `HTTP ${resp.status}`);

      result.className = "settings-result ok";
      result.textContent = t("status.systemKeysDone");
      result.classList.remove("hidden");

      document.getElementById("system-etherscan").value = "";
      document.getElementById("system-helius").value = "";
      document.getElementById("system-aptos").value = "";
      loadSystemKeys();
    } catch (e) {
      result.className = "settings-result err";
      result.textContent = t("status.systemKeysFail", { error: e.message });
      result.classList.remove("hidden");
    }
  });
}

// システム設定: 対応チェーン再確認ボタン（プランを上げたとき用）
const _recheckChainsBtn = document.getElementById("recheck-chains-btn");
if (_recheckChainsBtn) {
  _recheckChainsBtn.addEventListener("click", async () => {
    const result = document.getElementById("system-keys-result");
    result.classList.add("hidden");
    _recheckChainsBtn.disabled = true;
    try {
      const resp = await fetch(apiUrl("/api/system-keys/recheck-chains"), { method: "POST" });
      const d = await resp.json();
      if (!resp.ok) throw new Error(d.detail || `HTTP ${resp.status}`);
      result.className = "settings-result ok";
      result.textContent = t("status.recheckChainsDone");
    } catch (e) {
      result.className = "settings-result err";
      result.textContent = t("status.systemKeysFail", { error: e.message });
    } finally {
      result.classList.remove("hidden");
      _recheckChainsBtn.disabled = false;
    }
  });
}

// ウォレット登録ボタン
document.getElementById("import-wallet-btn").addEventListener("click", async () => {
  const result = document.getElementById("import-wallet-result");
  result.classList.add("hidden");

  const address = document.getElementById("import-wallet-address").value.trim();
  const sourceId = document.getElementById("import-wallet-name").value.trim();
  const chain = document.getElementById("import-wallet-chain").value;

  if (!address) {
    result.className = "settings-result err";
    result.textContent = t("status.walletRequired");
    result.classList.remove("hidden");
    return;
  }

  try {
    const resp = await fetch(apiUrl("/api/wallets"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        address,
        source_id: sourceId || null,
        chain: chain || null,
      }),
    });
    const d = await resp.json();
    if (!resp.ok) throw new Error(d.detail || `HTTP ${resp.status}`);

    result.className = "settings-result ok";
    result.textContent = t("status.walletRegDone", { id: d.source_id, chain: d.chain_label });
    result.classList.remove("hidden");

    // フォームをクリア
    document.getElementById("import-wallet-address").value = "";
    document.getElementById("import-wallet-name").value = "";
    document.getElementById("import-wallet-chain").value = "";

    loadWalletsTable();
  } catch (e) {
    result.className = "settings-result err";
    result.textContent = t("status.walletRegFail", { error: e.message });
    result.classList.remove("hidden");
  }
});

// ---- メインロード ----

async function load() {
  const currency = document.getElementById("currency").value;
  const btn = document.getElementById("refresh");
  btn.classList.add("spin");
  document.getElementById("total-sub").textContent = t("label.loading");
  try {
    const [summary, sources] = await Promise.all([
      fetchJSON(`/api/summary?currency=${currency}`),
      fetchJSON(`/api/sources?currency=${currency}`),
    ]);
    renderSummary(summary);
    renderSources(sources);
    // 取引履歴のフィルタ選択肢を再構築させる（口座名変更などを反映）
    _txAccountsLoaded = false;
    const accSel = document.getElementById("tx-filter-account");
    [...accSel.options].forEach((o) => { if (o.value) o.remove(); });
  } catch (e) {
    document.getElementById("total-sub").textContent = t("status.loadError") + e.message;
  } finally {
    btn.classList.remove("spin");
  }
  // 推移グラフは独立して（summary失敗でも試みる）
  loadDashHistoryChart(_dashHistRange);
}

function getCurrentPage() {
  const active = document.querySelector(".nav-link.active[data-page]");
  return active ? active.dataset.page : "dashboard";
}

// ---- イベントリスナー ----

document.getElementById("currency").addEventListener("change", () => {
  localStorage.setItem("cs_currency", document.getElementById("currency").value);
  // 通貨に依存しない画面（取引履歴・インポート）は再読込不要。
  // それ以外（ダッシュボード・口座/資産の一覧と詳細）は現在の URL 状態のまま再描画。
  const cur = getCurrentPage();
  if (cur === "transactions" || cur === "import") return;
  router();
});

document.getElementById("refresh").addEventListener("click", () => {
  // 現在の URL 状態（詳細表示やフィルタを含む）をそのまま再描画する。
  router();
});

// ---- 全同期ボタン（口座別ページ） ----

document.getElementById("sync-all-btn").addEventListener("click", async () => {
  const btn = document.getElementById("sync-all-btn");
  const result = document.getElementById("sync-all-result");
  if (btn.disabled) return;
  btn.disabled = true;
  const origText = btn.textContent;
  btn.textContent = t("btn.syncAllRunning");
  result.className = "sync-all-result";
  result.classList.remove("hidden");
  result.textContent = t("status.syncAllRunning");
  try {
    const res = await fetch(apiUrl("/api/sync-all"), { method: "POST" });
    const d = await res.json();
    if (!res.ok) throw new Error(d.detail || `HTTP ${res.status}`);
    if (d.total === 0) {
      result.className = "sync-all-result";
      result.textContent = t("status.syncAllNone");
    } else {
      result.className = "sync-all-result " + (d.failed === 0 ? "ok" : "err");
      let msg = t("status.syncAllDone", {
        succeeded: d.succeeded, total: d.total,
        imported: d.total_imported, fetched: d.total_fetched,
      });
      if (d.failed > 0) {
        const fails = d.results.filter((r) => !r.ok)
          .map((r) => `${r.source_id}: ${r.error}`).join(" / ");
        msg += `<div class="sync-detail">${t("status.syncAllFailed", { count: d.failed, detail: escapeHtml(fails) })}</div>`;
      }
      msg += syncWarningHtml(
        d.results.flatMap((r) => (r.warnings || []).map((w) => `${r.source_id}: ${w}`)));
      result.innerHTML = msg;
    }
    // 取り込み結果を画面に反映
    loadAccountsPage();
  } catch (e) {
    result.className = "sync-all-result err";
    result.textContent = t("status.syncAllError", { error: e.message });
  } finally {
    btn.disabled = false;
    btn.textContent = origText;
  }
});

document.getElementById("toggle-small").addEventListener("click", () => {
  showSmall = !showSmall;
  if (lastAssetsData) {
    renderAllAssets(lastAssetsData, document.getElementById("currency").value);
  }
});

document.getElementById("account-back").addEventListener("click", () => navigate("accounts"));
document.getElementById("asset-back").addEventListener("click", () => navigate("assets"));

// ダッシュボードの「すべて表示 →」リンク（口座別 / 資産別ページへ）
document.querySelectorAll("[data-nav]").forEach((el) =>
  el.addEventListener("click", () => navigate(el.dataset.nav)));

// ---- 推移グラフ レンジタブ ----

document.getElementById("dash-range-tabs").querySelectorAll(".range-tab").forEach((btn) =>
  btn.addEventListener("click", () => loadDashHistoryChart(btn.dataset.range)));

document.getElementById("acct-range-tabs").querySelectorAll(".range-tab").forEach((btn) =>
  btn.addEventListener("click", () => loadAcctHistoryChart(null, btn.dataset.range)));

document.getElementById("asset-range-tabs").querySelectorAll(".range-tab").forEach((btn) =>
  btn.addEventListener("click", () => loadAssetHistoryChart(null, btn.dataset.range)));

document.getElementById("asset-metric-tabs").querySelectorAll("[data-metric]").forEach((btn) =>
  btn.addEventListener("click", () => loadAssetHistoryChart(null, null, btn.dataset.metric)));

// ---- 初期化 ----

const saved = localStorage.getItem("cs_currency");
if (saved) document.getElementById("currency").value = saved;

// ---- 初回セットアップウィザード ----

async function runSetupIfNeeded() {
  let status;
  try {
    status = await fetchJSON("/api/setup-status");
  } catch (e) {
    return; // ネットワークエラーは無視してアプリを表示
  }
  if (!status.needs_setup) return;

  // セットアップ画面を表示
  const screen = document.getElementById("setup-screen");
  screen.classList.remove("hidden");
  document.querySelector(".layout").classList.add("hidden");
  document.getElementById("login-screen").classList.add("hidden");

  // マルチユーザーの場合のみ ADMIN_EMAILS フィールドを表示
  if (status.multi_user) {
    document.getElementById("setup-admin-section").classList.remove("hidden");
  }

  // マルチユーザーで OAuth が env 未設定なら OAuth 欄を表示・必須にし、スキップを無効化
  const oauthRequired = status.multi_user && !status.oauth_in_env;
  if (oauthRequired) {
    document.getElementById("setup-oauth-section").classList.remove("hidden");
    const skipBtn = document.getElementById("setup-skip-btn");
    const skipHint = document.querySelector("[data-i18n='setup.skipHint']");
    if (skipBtn) skipBtn.classList.add("hidden");
    if (skipHint) skipHint.classList.add("hidden");
  }

  // 生成ボタン
  document.getElementById("setup-generate-btn").addEventListener("click", async () => {
    try {
      const d = await fetchJSON("/api/generate-key");
      document.getElementById("setup-cs-key").value = d.key;
    } catch (e) {
      document.getElementById("setup-cs-key").value = t("status.error") + e.message;
    }
  });

  // 提出ボタン
  document.getElementById("setup-submit-btn").addEventListener("click", async () => {
    const result = document.getElementById("setup-result");
    result.classList.add("hidden");
    const csKey = document.getElementById("setup-cs-key").value.trim();
    const adminEmails = document.getElementById("setup-admin-emails")?.value.trim() || "";
    const baseUrl = document.getElementById("setup-base-url")?.value.trim() || "";
    const googleId = document.getElementById("setup-google-id")?.value.trim() || "";
    const googleSecret = document.getElementById("setup-google-secret")?.value.trim() || "";

    if (!csKey) {
      result.className = "settings-result err";
      result.textContent = t("setup.keyRequired");
      result.classList.remove("hidden");
      return;
    }
    if (oauthRequired && !(baseUrl && googleId && googleSecret)) {
      result.className = "settings-result err";
      result.textContent = t("setup.oauthRequired");
      result.classList.remove("hidden");
      return;
    }

    try {
      const resp = await fetch(apiUrl("/api/setup"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          cs_secret_key: csKey,
          admin_emails: adminEmails,
          base_url: baseUrl,
          google_client_id: googleId,
          google_client_secret: googleSecret,
        }),
      });
      const d = await resp.json();
      if (!resp.ok) throw new Error(d.detail || `HTTP ${resp.status}`);

      result.className = "settings-result ok";
      result.textContent = t("setup.done");
      result.classList.remove("hidden");
      setTimeout(() => location.reload(), 1200);
    } catch (e) {
      result.className = "settings-result err";
      result.textContent = t("setup.failed", { error: e.message });
      result.classList.remove("hidden");
    }
  });

  // スキップボタン
  document.getElementById("setup-skip-btn").addEventListener("click", async () => {
    try {
      await fetch(apiUrl("/api/setup"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ skipped: true }),
      });
    } catch (e) { /* ignore */ }
    location.reload();
  });

  // セットアップ中は他の初期化をブロック
  throw new Error("__setup__");
}

// ---- 認証チェック ----
async function checkAuth() {
  try {
    const me = await fetchJSON("/auth/me");
    if (!me.authenticated) {
      document.getElementById("login-screen").classList.remove("hidden");
      document.querySelector(".layout").classList.add("hidden");
      return false;
    }
    // ユーザー情報をサイドバーに反映
    const userInfo = document.getElementById("user-info");
    userInfo.classList.remove("hidden");
    if (me.picture) {
      document.getElementById("user-avatar").src = me.picture;
      document.getElementById("user-avatar").style.display = "";
    }
    document.getElementById("user-name").textContent = me.name || "";
    document.getElementById("user-email").textContent = me.email || "";
    _syncUserMask();
    return true;
  } catch (e) {
    return true; // ネットワークエラーは無視してアプリを表示
  }
}

// アプリ全体のメタ情報（対応通貨・管理者判定など）を読み込む。
async function loadMeta() {
  try {
    const meta = await fetchJSON("/api/meta");
    window._isAdmin = !!meta.is_admin;
  } catch (e) {
    window._isAdmin = false;
  }
  _applySettingsPageRole();
}

// 設定ページは全員に出す。管理者（シングルユーザーでは常に管理者）には全ユーザー
// 共通の設定も含めて「管理者設定」として、それ以外の利用者には自分の設定
// （集計の設定・MCP）だけを「設定」として見せる。文言は data-i18n を差し替えて
// おき、言語の切り替えでもそのまま追従させる。
function _applySettingsPageRole() {
  const admin = !!window._isAdmin;
  const key = admin ? "nav.admin" : "nav.settings";
  for (const id of ["nav-admin-label", "admin-page-title"]) {
    const el = document.getElementById(id);
    if (el) {
      el.setAttribute("data-i18n", key);
      el.textContent = t(key);
    }
  }
  document.getElementById("admin-only-sections")?.classList.toggle("hidden", !admin);
  document.getElementById("nav-admin")?.classList.remove("hidden");
}

(async () => {
  try {
    await runSetupIfNeeded();
  } catch (e) {
    if (e.message === "__setup__") return; // セットアップ画面を表示中
    // その他のエラーは無視して続行
  }
  const ok = await checkAuth();
  if (!ok) return;
  await loadMeta();
  _syncThemeBtn();
  _syncMaskBtn();
  _syncLangBtn();
  _syncCurrencyLabels();
  applyI18n();
  // アイコンをバックグラウンドで取得してから初期描画する（遅延許容）。
  await _loadCoinIcons();
  // 初期描画は現在の URL ハッシュから（直リンク・リロードで状態復元）。
  router();
  // 取り込みフォルダ: ポーラの無い構成では、未取り込みがあればここで 1 回取り込む
  // （描画を待たせない）。PBR クローラーの状態はナビのタブと PBR パネルに使う。
  loadPbrSyncStatus().then(() => loadInboxStatus({ autoSync: true }));
})();
