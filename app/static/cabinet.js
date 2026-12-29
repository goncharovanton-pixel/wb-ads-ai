/* Кабинет: навигация из восьми разделов, «Мой бизнес сегодня», разбор проблемы, мастер подключения.
   Подключается до основного скрипта index.html и пользуется его помощниками (api, esc, num, when, view…). */

/* ---------- разделы ---------- */
const PATHS_I = {
  home: '<path d="M4 11l8-7 8 7v9h-5v-6H9v6H4z"/>', goods: '<path d="M4 8l8-4 8 4v8l-8 4-8-4zM4 8l8 4 8-4M12 12v8"/>',
  ads: '<path d="M4 10v4h3l7 4V6L7 10zM18 9a4 4 0 0 1 0 6"/>', money: '<path d="M4 7h16v11H4zM4 11h16M8 15h3"/>',
  supply: '<path d="M3 7h11v9H3zM14 10h4l3 3v3h-7zM7 19a1.6 1.6 0 1 0 0-3.2A1.6 1.6 0 0 0 7 19zm10 0a1.6 1.6 0 1 0 0-3.2 1.6 1.6 0 0 0 0 3.2z"/>',
  buyers: '<path d="M4 5h16v11H9l-5 4zM8 9h8M8 12h5"/>', ai: '<path d="M12 4l1.8 4.7L18.5 10.5l-4.7 1.8L12 17l-1.8-4.7L5.5 10.5l4.7-1.8zM18 16v4M16 18h4"/>',
  labels: '<path d="M4 6v12M7 6v12M11 6v12M14 6v12M17 6v12M20 6v12"/>',
  set: '<path d="M4 7h9M17 7h3M4 17h3M11 17h9M15 9.5a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5zM9 19.5a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5z"/>',
};
const icon = (k) => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${PATHS_I[k]}</svg>`;
// раздел: [ключ, название, экраны: [ключ экрана, путь, название, только руководителю]]
const SECTIONS = [
  ["home", "Главная", []],
  ["goods", "Товары", [["sales", "/sales", "Продажи и остатки"], ["economics", "/economics", "Себестоимость и ДРР", true], ["pricing", "/pricing", "Цены и конкуренты"], ["factors", "/factors", "Карточки и факторы продаж"]]],
  ["ads", "Реклама", [["products", "/ads", "Кампании и ставки"], ["budgets", "/budgets", "Бюджеты", true], ["feed", "/feed", "Лента событий"]]],
  ["money", "Финансы", [["finance", "/finance", "Прибыль и отчёт", true], ["dashboard", "", "Сводка магазина"]]],
  ["supply", "Поставки", [["supply", "/supply", "План поставок"]]],
  ["buyers", "Покупатели", [["comms", "/comms", "Отзывы и чаты"]]],
  ["ai", "ИИ-менеджер", [["manager", "/manager", "Чат"], ["wbnews", "/wb", "Изменения WB"]]],
  ["set", "Настройки", [["settings", "/settings", "Магазин и подключение", true]]],
];
const WB_ONLY = ["products", "budgets", "feed", "pricing", "factors", "supply", "comms", "wbnews"];
const PAGE_SPAN = { sales: "последние 7 и 30 дней", economics: "последние 30 дней", pricing: "текущие цены", factors: "накопленные снимки", products: "окно статистики из настроек магазина",
  budgets: "текущие сутки", feed: "последние 300 событий", supply: "заказы за 30 дней", manager: "последнее обновление данных" };
let homeState = { days: 7, shop: null, platform: null, compare: null }, homeData = null, homeAll = false, journalLimit = 6;
let tzPref = "msk";
try { tzPref = localStorage.getItem("wbads_tz") || "msk"; } catch (e) {}
const TZ = () => tzPref === "msk" ? "Europe/Moscow" : undefined;
const SHORT = { wb: "WB", ozon: "Ozon" };

/* адрес хранит фильтры: «Назад» из кампании возвращает тот же вид */
function homeHash(s = homeState) {
  const q = new URLSearchParams();
  if (s.days !== 7) q.set("days", s.days);
  if (s.shop) q.set("shop", s.shop);
  if (s.platform) q.set("platform", s.platform);
  if (s.compare) q.set("compare", s.compare);
  const t = q.toString();
  return "#/" + (t ? "?" + t : "");
}
const withPeriod = (href, extra = "") => {
  if (!href || href[0] !== "#" || href === "#notices") return href;
  const q = new URLSearchParams(); q.set("days", homeState.days); if (homeState.compare) q.set("compare", homeState.compare);
  return href + (href.includes("?") ? "&" : "?") + q.toString() + extra;
};
function splitHash() {
  const [path, query = ""] = location.hash.replace(/^#\/?/, "").split("?");
  return { parts: path.split("/"), q: new URLSearchParams(query) };
}
function readPeriod(q) {
  const d = Number(q.get("days"));
  return [7, 14, 30, 90].includes(d) ? d : null;
}
function currentShop() {
  const list = shopsList || [];
  return list.find((x) => x.id === homeState.shop) || (lastShop && list.find((x) => x.id === lastShop.id))
    || list.find((x) => !homeState.platform || x.platform === homeState.platform) || list[0] || null;
}
function drawNav(active, shop) {
  const side = $("#side"); side.classList.remove("hidden"); $("#burger").classList.remove("hidden");
  const s = shop || currentShop();
  side.innerHTML = `<div class="brand"><i></i>WB Ads AI<button class="icon-btn close" data-action="nav-close" aria-label="Закрыть меню">✕</button></div>`
    + `<nav aria-label="Разделы" style="display:grid;gap:2px">` + SECTIONS.map(([key, label, pages]) => {
      const page = pages.find((p) => (!p[3] || isOwner()) && !(s && s.platform === "ozon" && WB_ONLY.includes(p[0]))) || pages[0];
      const href = key === "home" ? homeHash() : key === "set" && !s ? "#/settings" : s ? `#/shop/${s.id}${page[1]}?days=${homeState.days}` : `#/section/${key}`;
      return `<a href="${href}" class="${key === active ? "on" : ""}" ${key === active ? 'aria-current="page"' : ""}>${icon(key)}${label}</a>`;
    }).join("") + `<a href="/labels">${icon("labels")}Этикетки</a></nav><div class="foot" style="margin-top:auto"><span>${esc(me ? `${me.login} · ${me.role_name}` : "")}</span>
      <span>${dryRun ? "Режим советов: на площадку ничего не отправляется" : "Боевой режим: изменения отправляются на площадку"}</span>
      <a href="/compare" style="min-height:44px;padding:0">Сравнить товары</a>
      ${me && me.platform ? '<a href="#/focus" style="min-height:44px;padding:0">Фокус-группа</a>' : ""}
      <button class="small plain" data-action="logout">Выйти</button></div>`;
}
const sectionOf = (page) => (SECTIONS.find((s) => s[2].some((p) => p[0] === page)) || SECTIONS[0])[0];
// вкладки раздела + переключатель магазина, сохраняющий экран и период
function subNav(o, active) {
  const id = o.seller.id, sec = SECTIONS.find((s) => s[0] === sectionOf(active)), pages = sec[2].filter((p) => !p[3] || isOwner());
  const list = shopsList || [o.seller], days = homeState.days, back = homeHash();
  return `<div class="between"><a href="${back}" class="lk">← На главную</a>
      <label class="shop-switch"><span class="sr">Магазин</span><select data-change="switch-shop" data-page="${(sec[2].find((p) => p[0] === active) || ["", ""])[1]}">${list.map((x) => `<option value="${x.id}" ${x.id === id ? "selected" : ""}>${SHORT[x.platform] || "WB"} · ${esc(x.name)}</option>`).join("")}</select></label></div>
    ${pages.length > 1 ? `<nav class="subnav" aria-label="${sec[1]}">${pages.map((p) => `<a href="#/shop/${id}${p[1]}?days=${days}" class="${p[0] === active ? "on" : ""}" ${p[0] === active ? 'aria-current="page"' : ""}>${p[2]}</a>`).join("")}</nav>` : ""}`;
}
const spanNote = (page) => splitHash().q.get("days") && PAGE_SPAN[page] ? `<p class="sub">Период этого экрана: ${PAGE_SPAN[page]}. Выбранные на главной ${homeState.days} дн. сохранятся при возврате.</p>` : "";

/* ---------- состояния ---------- */
function skeleton() {
  view.setAttribute("aria-busy", "true");
  view.innerHTML = `<section aria-hidden="true"><div class="sk t"></div><div class="sk b"></div><div class="sk r"></div><div class="sk r" style="width:80%"></div></section><p class="sr" role="status">Загрузка</p>`;
}
function stateBox(title, text, buttons = "") {
  return `<section><div class="state-box"><h1 style="font-size:21px">${title}</h1><p style="margin:0">${text}</p>${buttons ? `<div class="row">${buttons}</div>` : ""}</div></section>`;
}
function showFailure(e) {
  const gone = e.status === 404, denied = e.status === 403;
  view.innerHTML = stateBox(gone ? "Здесь ничего нет" : denied ? "Нет прав" : "Не удалось загрузить данные",
    gone ? "Магазин удалён или у вас нет к нему доступа." : denied ? "Этот раздел открывает руководитель." : esc(e.message) + ". Прежние цифры скрыты, чтобы не принять их за свежие. Повтор только читает данные.",
    (gone || denied ? "" : '<button data-action="retry">Повторить</button>') + `<a class="lk" href="#/">На главную</a>`);
}
const noAccess = (title) => stateBox(title, "Раздел открыт только руководителю: в нём деньги и настройки магазина.", `<a class="lk" href="${homeHash()}">На главную</a>`);

/* ---------- форматы ---------- */
const rubF = (v) => v == null ? "—" : Math.round(v).toLocaleString("ru-RU").replace(/\s/g, "\u00a0") + "\u00a0₽";
const cur = (v, c) => v == null ? "—" : !c || c === "RUB" ? rubF(v) : num(v) + "\u00a0" + c;
const pctF = (v, d = 1) => v == null ? "—" : Number(v).toLocaleString("ru-RU", { minimumFractionDigits: d, maximumFractionDigits: d }) + "%";
const MON = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"];
const dm = (s) => `${Number(s.slice(8, 10))} ${MON[Number(s.slice(5, 7)) - 1]}`;
const span = (a, b) => a.slice(0, 7) === b.slice(0, 7) ? `${Number(a.slice(8, 10))}–${dm(b)}` : `${dm(a)} – ${dm(b)}`;
function deltaChip(v, unit = "%", good = "up") {
  if (v == null) return "";
  const dir = v > 0 ? "up" : v < 0 ? "down" : "flat", cls = dir === "flat" || !good ? "flat" : dir === good ? "good" : "bad";
  return `<span class="delta ${cls}">${dir === "up" ? "▲ рост" : dir === "down" ? "▼ снижение" : "без изменений"} ${v ? num(Math.abs(v), 1) + (unit === "%" ? "%" : " п. п.") : ""}</span>`;
}
const ago = (t) => {
  if (!t) return "ещё не обновлялось";
  const m = Math.round((Date.now() - new Date(/Z|[+-]\d\d:?\d\d$/.test(t) ? t : t + "Z")) / 60000);
  return m < 2 ? "обновлено только что" : m < 60 ? `обновлено ${m} мин назад` : m < 1440 ? `обновлено ${Math.round(m / 60)} ч назад` : `обновлено ${when(t)}`;
};
let hintN = 0;
const ask = (text) => { const id = "hint" + ++hintN; return [`<button class="q" data-action="hint" aria-expanded="false" aria-controls="${id}" aria-label="Пояснение"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 7.5v.5"/></svg></button>`, `<p class="hint hidden" id="${id}">${text}</p>`]; };

/* ---------- главная ---------- */
async function viewHome(q) {
  const d = readPeriod(q) || 7;
  homeState = { days: d, shop: Number(q.get("shop")) || null, platform: ["wb", "ozon"].includes(q.get("platform")) ? q.get("platform") : null, compare: /^\d{4}-\d\d-\d\d$/.test(q.get("compare") || "") ? q.get("compare") : null };
  const s = homeState, p = new URLSearchParams({ days: s.days });
  if (s.shop) p.set("shop", s.shop); if (s.platform) p.set("platform", s.platform); if (s.compare) p.set("compare_from", s.compare);
  const jq = new URLSearchParams({ limit: 50 }); if (s.shop) jq.set("shop", s.shop); if (s.platform) jq.set("platform", s.platform);
  const [data, journal] = await Promise.all([api("/home?" + p), api("/home/journal?" + jq).catch((e) => ({ failed: e.message }))]);
  homeData = { ...data, journal };
  shopsList = data.all_shops;
  if (s.shop) { const x = shopsList.find((y) => y.id === s.shop); lastShop = { id: x.id, name: x.name }; }
  renderHome();
}
function renderHome() {
  const h = homeData, wide = matchMedia("(min-width:1024px)").matches;
  drawNav("home");
  if (!h.all_shops.length) {
    view.innerHTML = `<div class="home-head"><h1>Мой бизнес сегодня</h1></div>` + stateBox("Магазинов пока нет",
      isOwner() ? "Подключите Wildberries или Ozon. Для начала хватит ключа с доступом на чтение: сервис покажет заказы, рекламу и остатки и ничего не изменит в кабинете." : "Магазин подключает руководитель. После этого здесь появятся заказы, реклама и остатки.",
      isOwner() ? '<a class="lk main" href="#/shops/add">Добавить магазин</a>' : "");
    return;
  }
  const s = homeState, pr = h.period;
  const shopOpts = `<option value="">Все магазины (${h.all_shops.length})</option>` + h.all_shops.map((x) => `<option value="${x.id}" ${x.id === s.shop ? "selected" : ""}>${SHORT[x.platform]} · ${esc(x.name)}</option>`).join("")
    + (isOwner() ? '<option value="add">＋ Добавить магазин</option>' : "");
  const period = wide || matchMedia("(min-width:641px)").matches
    ? `<div class="seg" role="group" aria-label="Период">${pr.periods.map((n) => `<button data-action="home-days" data-d="${n}" class="${n === s.days ? "on" : ""}" aria-pressed="${n === s.days}">${n} дн.</button>`).join("")}</div>`
    : `<label><span class="sr">Период</span><select data-change="home-days">${pr.periods.map((n) => `<option value="${n}" ${n === s.days ? "selected" : ""}>${n} дн.</option>`).join("")}</select></label>`;
  const head = `<div class="home-head"><div><h1>Мой бизнес сегодня</h1><p class="sub">${span(pr.from, pr.to)} · полные сутки по Москве · <a href="/compare">Сравнить товары до закупки</a></p></div>
    <div class="filters"><label style="display:contents"><span class="sr">Магазин</span><select data-change="home-shop">${shopOpts}</select></label>${period}
      <details class="pop"><summary aria-label="Сравнение и часовой пояс"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="M5 6h14v14H5zM5 10h14M9 3v4M15 3v4"/></svg><span>Сравнение${s.compare ? ": свои даты" : ""}</span></summary><div>
        <p style="margin:0;font-size:14px">Сравниваем с ${span(pr.compare_from, pr.compare_to)} — столько же дней.</p>
        <label>Первый день сравнения<input type="date" id="cmpFrom" value="${pr.compare_from}" max="${pr.to}"></label>
        <div class="row"><button data-action="home-compare">Сравнить</button>${s.compare ? '<button class="plain" data-action="home-compare-reset">Предыдущий период</button>' : ""}</div>
        <label>Время в журнале и отметках<select data-change="home-tz"><option value="msk" ${tzPref === "msk" ? "selected" : ""}>Москва</option><option value="local" ${tzPref === "local" ? "selected" : ""}>Как на устройстве</option></select></label>
        <p class="sub" style="margin:0">Дни в отчётах всегда считаются по Москве: так их отдают площадки.</p></div></details></div></div>`;
  const total = totalCard(h, wide), issues = issuesCard(h), shops = shopsCard(h), hyps = hypCard(h), log = journalCard(h.journal);
  view.innerHTML = head + (wide ? `<div class="cols"><div>${total}${shops}</div><div>${issues}${hyps}${log}</div></div>` : total + issues + shops + hyps + log);
  view.removeAttribute("aria-busy");
  mountArea();
}
const STATE_TEXT = { loading: "Загружается", none: "Нет данных", error: "Ошибка", denied: "Нет доступа", off: "Не подключена", unsupported: "Пока не загружается", partial: "Неполные данные" };
function totalCard(h, wide) {
  const t = h.total, pr = h.period, s = homeState;
  const [qb, qt] = ask("Сумма заказов по цене продавца за выбранные полные сутки. Это не выручка: часть заказов отменят или не выкупят. WB и Ozon — части этой суммы, отдельно к ней они не прибавляются.");
  const what = s.shop ? esc(h.shops[0].name) : s.platform ? SHORT[s.platform] : "";
  const known = t && t.orders_sum != null;
  const miss = t ? [...t.excluded.map((x) => `Не вошёл: ${esc(x.name)} (${SHORT[x.platform]}) — ${esc(x.reason)}`), ...t.partial.map((x) => `Вошёл частично: ${esc(x.name)} (${SHORT[x.platform]}) — ${esc(x.reason)}`)] : [];
  const cmp = `к ${span(pr.compare_from, pr.compare_to)}`;
  // доля и длина полосы — на одной шкале: 100 % = сумма всех магазинов. Нет полного охвата — нет и полос
  const rows = h.platforms.map((p) => `<button data-action="home-platform" data-p="${p.platform}" aria-pressed="${s.platform === p.platform}" aria-label="${p.short}: ${p.orders_sum == null ? "нет данных" : rubF(p.orders_sum)}${p.share_pct == null ? "" : ", доля " + pctF(p.share_pct)}. ${s.platform === p.platform ? "Сбросить фильтр" : "Показать только " + p.short}">
      <span class="n"><i class="pdot ${p.platform}"></i>${p.short}</span><span class="bar" ${p.share_pct == null ? 'style="visibility:hidden"' : ""}><i class="${p.platform}" style="width:${p.share_pct || 0}%"></i></span>
      <span class="r">${p.orders_sum == null ? '<span class="mute" style="font-weight:500">нет данных</span>' : (p.complete ? "" : "от ") + rubF(p.orders_sum)}</span><span class="s">${p.share_pct == null ? "" : pctF(p.share_pct)}</span></button>`).join("");
  return `<section class="sum-card" aria-labelledby="sumH"><div class="sum-label"><h2 id="sumH" style="font-size:14.5px;font-weight:500;margin:0">Сумма заказов за ${pr.days} дн.${what ? " · " + what : ""}</h2>${qb}</div>${qt}
    <div class="sum ${known ? "" : "none"}" id="sumTotal">${known ? rubF(t.orders_sum) : "Данных о заказах пока нет"}</div>
    <div class="sum-row">${known ? (t.complete ? deltaChip(t.delta_pct) + `<span class="mute">${t.delta_pct == null ? t.delta_note : cmp}</span>` : `<span class="chip warn">неполные данные</span><span class="mute">${esc(t.delta_note)}</span>`)
      + `<span class="mute">${num(t.orders_qty)} шт.${t.complete && !t.orders_sum ? " · ноль подтверждён отчётом" : ""}</span>` : `<span class="mute">Причина указана ниже</span>`}</div>
    ${miss.length ? `<div class="cover"><b>Полные данные: ${t.shops_in - t.partial.length} из ${t.shops_total} магазинов</b>${miss.map((x) => `<span>${x}</span>`).join("")}</div>` : ""}
    ${h.platforms.length > 1 ? `<div class="plat" role="group" aria-label="Площадки">${rows}</div>` : ""}
    ${s.platform || s.shop ? `<button class="small plain" style="margin-top:8px" data-action="home-reset">Показать все магазины</button>` : ""}
    <div class="adline"><span>Реклама <b>${t && t.ad_spend != null ? (t.ads_complete ? "" : "от ") + rubF(t.ad_spend) : "нет данных"}</b></span>
      <span>ДРР по заказам <b>${t && t.drr != null ? pctF(t.drr) : "недоступна"}</b>${t && t.drr == null && t.drr_note ? `: ${esc(t.drr_note)}` : ""}</span></div>
    ${h.daily.length ? `<details class="fold" id="areaFold" ${wide || (innerWidth > 640 && innerHeight > 800) ? "open" : ""} style="margin-top:8px"><summary>Заказы по дням</summary>
      <div class="keys"><span><i></i>${span(pr.from, pr.to)}</span><span><i class="d"></i>${span(pr.compare_from, pr.compare_to)}</span>${h.daily.some((r) => r.sum == null) ? '<span><i class="g"></i>нет данных за день</span>' : ""}</div>
      <div class="area" id="area" tabindex="0" role="img" aria-label="График суммы заказов по дням. Стрелки влево и вправо переключают дни, таблица значений — ниже."></div>
      <p class="sr" aria-live="polite" id="areaSay"></p>
      <details class="fold"><summary style="font-weight:500;color:var(--mute)">Таблица значений</summary><div class="scroll"><table><tr><th>День</th><th class="num">Заказы</th>${h.platforms.length > 1 && !s.platform && !s.shop ? h.platforms.map((p) => `<th class="num">${p.short}</th>`).join("") : ""}<th>Сравнение</th><th class="num">Заказы</th></tr>
        ${h.daily.map((r) => `<tr><td>${dayLabel(r.day)}</td><td class="num">${r.sum == null ? "нет данных" : rubF(r.sum)}</td>${h.platforms.length > 1 && !s.platform && !s.shop ? h.platforms.map((p) => `<td class="num">${r.by_platform[p.platform] == null ? "—" : rubF(r.by_platform[p.platform])}</td>`).join("") : ""}<td>${dayLabel(r.prev_day)}</td><td class="num">${r.prev == null ? "нет данных" : rubF(r.prev)}</td></tr>`).join("")}</table></div></details></details>` : ""}</section>`;
}
/* график: линия с мягкой заливкой; неизвестный день — разрыв и подложка, а не ноль */
function mountArea() {
  const box = $("#area"); if (!box) return;
  const fold = $("#areaFold"), rows = homeData.daily;
  let at = -1, geo = null;
  const draw = () => {
    const W = box.clientWidth, H = box.clientHeight; if (!W) return;
    const L = 58, R = 8, T = 10, B = 26, n = rows.length, vals = rows.flatMap((r) => [r.sum, r.prev]).filter((v) => v != null);
    const step = niceStep(Math.max(1, ...vals)), hi = Math.ceil(Math.max(1, ...vals) / step) * step;
    const x = (i) => n === 1 ? (L + W - R) / 2 : L + i * (W - L - R) / (n - 1), y = (v) => T + (1 - v / hi) * (H - T - B);
    const runs = (k) => { const out = []; let c = null; rows.forEach((r, i) => { if (r[k] == null) { c = null; return; } if (!c) out.push(c = []); c.push([x(i), y(r[k])]); }); return out; };
    const line = (r) => r.map((p, i) => (i ? "L" : "M") + p[0].toFixed(1) + " " + p[1].toFixed(1)).join("");
    const half = n > 1 ? (W - L - R) / (n - 1) / 2 : 20;
    const every = Math.max(1, Math.ceil(n / Math.max(2, Math.floor((W - L) / 56))));
    let g = "";
    for (let t = 0; t <= hi + 1; t += step) g += `<line x1="${L}" x2="${W - R}" y1="${y(t)}" y2="${y(t)}" stroke="var(--grid)"/><text x="${L - 8}" y="${y(t) + 4}" text-anchor="end">${axisNum(t)}</text>`;
    rows.forEach((r, i) => {
      if (r.sum == null) { const a = Math.max(L, x(i) - half), b = Math.min(W - R, x(i) + half); g += `<rect x="${a}" y="${T}" width="${b - a}" height="${H - T - B}" fill="#FFE8C9" opacity=".7"/>`; }
      if ((n - 1 - i) % every === 0) g += `<text x="${x(i)}" y="${H - 6}" text-anchor="${i === n - 1 ? "end" : "middle"}">${dayLabel(r.day)}</text>`;
    });
    const main = runs("sum");
    box.innerHTML = `<svg viewBox="0 0 ${W} ${H}" aria-hidden="true">${g}${runs("prev").map((r) => `<path d="${line(r)}" fill="none" stroke="#8792A6" stroke-width="1.8" stroke-dasharray="4 5"/>`).join("")}
      ${main.map((r) => `<path d="${line(r)}L${r[r.length - 1][0]} ${y(0)}L${r[0][0]} ${y(0)}Z" fill="var(--acc)" opacity=".09"/><path d="${line(r)}" fill="none" stroke="var(--acc)" stroke-width="2.6" stroke-linejoin="round" stroke-linecap="round"/>${r.length === 1 ? `<circle cx="${r[0][0]}" cy="${r[0][1]}" r="3.5" fill="var(--acc)"/>` : ""}`).join("")}
      <g class="mark" visibility="hidden"><line y1="${T}" y2="${H - B}" stroke="#8792A6"/><circle r="5" fill="var(--acc)" stroke="#fff" stroke-width="2"/></g></svg><div class="tip"></div>`;
    geo = { x, y, W }; if (at >= 0) show(at);
  };
  const show = (i) => {
    at = Math.max(0, Math.min(rows.length - 1, i)); const r = rows[at], mk = box.querySelector(".mark"), tip = box.querySelector(".tip"); if (!mk) return;
    mk.setAttribute("visibility", "visible"); mk.setAttribute("transform", `translate(${geo.x(at)},0)`);
    const c = mk.querySelector("circle"); c.setAttribute("cy", r.sum == null ? 0 : geo.y(r.sum)); c.setAttribute("visibility", r.sum == null ? "hidden" : "inherit");
    const parts = Object.entries(r.by_platform), d = r.sum != null && r.prev ? (r.sum - r.prev) / r.prev * 100 : null;
    tip.innerHTML = `<div class="t">${dm(r.day)}</div><div><b>${r.sum == null ? "нет данных" : rubF(r.sum)}</b></div>${parts.length > 1 ? parts.map(([p, v]) => `<div class="r"><span class="pdot ${p}"></span>${SHORT[p]} ${v == null ? "—" : rubF(v)}</div>`).join("") : ""}
      <div class="t" style="margin:4px 0 0">${dm(r.prev_day)}: ${r.prev == null ? "нет данных" : rubF(r.prev)}${d == null ? "" : ` (${d > 0 ? "+" : ""}${num(d, 1)}%)`}</div>`;
    tip.classList.add("on"); const w = tip.offsetWidth, px = geo.x(at);
    tip.style.left = Math.max(0, Math.min(geo.W - w, px + 14 + w > geo.W ? px - w - 14 : px + 14)) + "px"; tip.style.top = "6px";
    return tip.textContent;
  };
  const hide = () => { at = -1; const mk = box.querySelector(".mark"); if (mk) mk.setAttribute("visibility", "hidden"); const t = box.querySelector(".tip"); if (t) t.classList.remove("on"); };
  const near = (e) => { if (!geo) return; const px = e.clientX - box.getBoundingClientRect().left; let b = 0; rows.forEach((_, i) => { if (Math.abs(geo.x(i) - px) < Math.abs(geo.x(b) - px)) b = i; }); show(b); };
  box.onpointermove = near; box.onpointerdown = near; box.onpointerleave = (e) => { if (e.pointerType === "mouse") hide(); }; box.onblur = hide;
  box.onkeydown = (e) => {
    const k = { ArrowLeft: at < 0 ? rows.length - 1 : at - 1, ArrowRight: at + 1, Home: 0, End: rows.length - 1 }[e.key];
    if (e.key === "Escape") return hide(); if (k == null) return; e.preventDefault(); $("#areaSay").textContent = show(k) || "";
  };
  draw(); fold.addEventListener("toggle", draw);
  new ResizeObserver(() => { if (box.isConnected && geo && Math.abs(geo.W - box.clientWidth) > 1) draw(); }).observe(box);
}

/* ---------- «Требует внимания» ---------- */
const URG = ["К сведению", "Проверить", "Важно", "Срочно"];
const CONF = { confirmed: "Подтверждено", estimate: "Расчёт", nodata: "Нет данных" };
function issueHref(p) {
  if (p.kind === "ads_no_orders") return withPeriod(p.action.href);
  return p.action.href ? withPeriod(p.action.href) : ["deficit", "loss", "orders_drop"].includes(p.kind) ? withPeriod(`#/shop/${p.shop_id}/problem/${p.kind}`) : "";
}
function issue(p) {
  const href = issueHref(p);
  return `<article class="issue u${p.urgency}"><div class="meta"><b>${URG[p.urgency]}</b><span>${SHORT[p.platform]} · ${esc(p.shop)}</span><span>${homeState.days} дн.</span></div>
    <h3>${esc(p.title)}</h3>${p.amount != null && p.kind !== "ads_no_orders" ? `<p><b style="color:var(--ink)">${p.confidence.level === "estimate" ? "≈ " : ""}${rubF(p.amount)}</b> — ${esc(p.amount_label)}</p>` : ""}
    <p>${esc(p.reason)}</p><p style="font-size:12.5px"><b>${CONF[p.confidence.level]}.</b> ${esc(p.confidence.text)}</p>
    ${href ? `<div class="act">${href === "#notices" ? `<button class="plain" data-action="notices">${esc(p.action.label)}</button>` : `<a class="lk" href="${href}">${esc(p.action.label)} →</a>`}</div>` : p.action.label ? `<p>${esc(p.action.label)}</p>` : ""}</article>`;
}
function issuesCard(h) {
  const all = h.problems, list = homeAll ? all : all.slice(0, 3);
  return `<section id="issues"><div class="block-h"><h2>Требует внимания</h2>${all.length ? `<span class="chip ${all[0].urgency >= 2 ? "warn" : "gray"}">${all.length}</span>` : ""}</div>
    ${list.map(issue).join("") || `<p class="mute" style="margin:0">По загруженным данным проблем не найдено.</p>`}
    ${all.length > 3 ? `<button class="plain" style="margin-top:12px;width:100%" data-action="home-all" aria-expanded="${homeAll}">${homeAll ? "Свернуть до трёх" : `Все проблемы: ${all.length}`}</button>` : ""}</section>`;
}

/* ---------- магазины по площадкам ---------- */
const METRICS = [["orders", "Заказы", "₽"], ["buyouts", "Выкупы", "шт."], ["ads", "Расходы на рекламу", "₽"], ["drr", "ДРР по заказам", "%"], ["profit", "Прибыль, расчёт", "₽"], ["payout", "К перечислению по отчёту", "₽"], ["stock", "Стоимость остатков", "₽"], ["deficit", "Закончатся за 7 дней", "тов."]];
const mval = (m, unit, c) => m.value == null ? null : unit === "₽" ? cur(m.value, c) : unit === "%" ? pctF(m.value) : num(m.value) + " " + unit;
function metric([k, label, unit], x) {
  const m = x.sections[k]; if (!m) return "";
  const v = mval(m, unit, ["orders", "ads"].includes(k) ? x.currency : "RUB"), good = k === "drr" ? "down" : k === "ads" ? null : "up";
  const sub = k === "buyouts" && m.sum != null ? `к перечислению ${cur(m.sum, x.currency)}` : k === "stock" && m.qty != null ? `${num(m.qty)} шт.${m.covered != null ? `, себестоимость у ${m.covered} тов.` : ""}` : k === "orders" && m.qty != null ? `${num(m.qty)} шт.${m.state === "ok" && !m.value ? " · ноль подтверждён" : ""}` : "";
  return `<div class="m"><span>${label}</span><b class="${v == null ? "none" : ""}">${v == null ? STATE_TEXT[m.state] || "Нет данных" : (m.state === "partial" && k !== "profit" ? "от " : "") + v}</b>${m.delta != null ? deltaChip(m.delta, k === "drr" ? "pp" : "%", good) : ""}
    ${sub ? `<small>${sub}</small>` : ""}${m.note ? `<small class="${m.state === "ok" ? "" : "w"}">${esc(m.note)}</small>` : ""}<small>${esc(m.source)}</small><small class="${m.delayed ? "w" : ""}">${m.delayed ? "Задержка: " : ""}${ago(m.updated_at)}</small></div>`;
}
const TASKS = { wb: [["Реклама", "/ads"], ["Остатки", "/sales"], ["Цены", "/pricing"], ["Поставки", "/supply"], ["Контент", "/factors"], ["Отзывы", "/comms"]], ozon: [["Остатки", "/sales"]] };
function shopCard(x, open) {
  const s = x.sections, mini = [["orders", "Заказы", "₽"], ["ads", "Реклама", "₽"], ["drr", "ДРР", "%"], s.profit ? ["profit", "Прибыль, расчёт", "₽"] : ["buyouts", "Выкупы", "шт."]];
  return `<details class="shop" data-shop="${x.id}" ${open ? "open" : ""}><summary><div class="top"><b>${esc(x.name)}</b><span class="more"><span class="o">Подробнее</span><span class="c">Свернуть</span></span></div>
      <div>${x.currency !== "RUB" ? `<span class="chip warn">заказы в ${esc(x.currency)}, в общий итог не входят</span>` : ""}${x.halted ? '<span class="chip warn">стоп-кран</span>' : ""}${s.orders.state !== "ok" ? `<span class="chip warn">${STATE_TEXT[s.orders.state]}</span>` : ""}${x.problems ? `<span class="chip gray">проблем: ${x.problems}</span>` : ""}</div>
      <div class="mini">${mini.map(([k, l, u]) => `<div><span>${l}</span><b>${s[k].value == null ? "—" : (s[k].state === "partial" && k !== "profit" ? "от " : "") + mval(s[k], u, ["orders", "ads"].includes(k) ? x.currency : "RUB")}</b></div>`).join("")}</div></summary>
    <div class="metrics">${METRICS.map((m) => metric(m, x)).join("")}</div>
    <div class="tasks"><a class="lk" href="${withPeriod(`#/shop/${x.id}`)}">Сводка магазина</a>${TASKS[x.platform].map(([l, p]) => `<a class="lk" href="${withPeriod(`#/shop/${x.id}${p}`)}">${l}</a>`).join("")}${isOwner() ? `<a class="lk" href="${withPeriod(`#/shop/${x.id}/finance`)}">Финансы</a>` : ""}</div>
    ${x.platform === "ozon" ? '<p class="sub" style="padding:0 16px 14px">Загружаются заказы и остатки. Выкупы, выплаты, реклама, цены, поставки и отзывы Ozon в сервисе пока не поддерживаются.</p>' : ""}</details>`;
}
const openShops = new Set();
function shopsCard(h) {
  const one = h.shops.length === 1;
  return `<section><div class="block-h"><h2>Магазины</h2>${isOwner() ? '<a class="lk" href="#/shops/add">Добавить магазин</a>' : ""}</div>
    ${["wb", "ozon"].map((p) => { const l = h.shops.filter((x) => x.platform === p); return l.length ? `<div class="shopgroup"><h3><i class="pdot ${p}"></i>${p === "wb" ? "Wildberries" : "Ozon"} · ${l.length}</h3>${l.map((x) => shopCard(x, one || openShops.has(x.id))).join("")}</div>` : ""; }).join("")}
    ${h.shops.length > 1 ? '<p style="margin:14px 0 0"><a class="lk" href="#/shops/details">Подробная аналитика по всем магазинам</a></p>' : ""}</section>`;
}

/* ---------- гипотезы и журнал ---------- */
function hypCard(h) {
  const chip = { proposed: "", check: "warn", confirmed: "ok", rejected: "gray", insufficient: "gray" };
  const [qb, qt] = ask("Гипотеза появляется, когда показатель упал сильнее случайного разброса и оба периода загружены полностью. Решение записывается в журнал. Само изменение в кабинете вы делаете отдельно, сервис его не выполняет.");
  return `<section><div class="block-h"><h2 style="display:flex;align-items:center">Гипотезы ${qb}</h2></div>${qt}${h.hypotheses.map((x) => {
    const pr = x.period, c = x.check;
    return `<details class="hyp"><summary><span style="display:flex;justify-content:space-between;gap:8px;align-items:start"><b>${esc(x.title)}</b><span class="chip ${chip[x.status]}" style="flex:none">${h.statuses[x.status]}</span></span>
        <span class="mute" style="font-size:13.5px">${SHORT[x.platform]} · ${esc(x.shop)} · ${esc(x.article)}</span><span style="font-size:14px">${esc(x.observation)}</span></summary>
      <dl><div><dt>Исходная метрика и период</dt><dd>${esc(x.metric)} ${num(x.base, 2)}% за ${span(pr.from, pr.to)}; раньше ${num(x.was, 2)}% за ${span(pr.compare_from, pr.compare_to)}. Событий: ${num(x.events)} и ${num(x.events_prev)}</dd></div>
        <div><dt>Что изменить</dt><dd>${esc(x.change)}</dd></div><div><dt>Риск</dt><dd>${esc(x.risk)}</dd></div><div><dt>Как проверить</dt><dd>${esc(x.method)}</dd></div><div><dt>Когда остановить</dt><dd>${esc(x.stop)}</dd></div>
        ${c ? `<div><dt>Результат проверки</dt><dd>${c.value == null ? "значений пока нет" : `${num(c.value, 2)}% против исходных ${num(c.base, 2)}%`}${c.note ? ". " + esc(c.note) : ""}</dd></div>` : ""}
        ${x.note ? `<div><dt>Комментарий</dt><dd>${esc(x.note)}</dd></div>` : ""}</dl>
      ${h.can_edit && x.status === "proposed" ? `<div class="row" style="margin-bottom:12px"><button data-action="hyp-take" data-id="${x.shop_id}" data-key="${esc(x.key)}" data-do="check">Взять на проверку</button><button class="plain" data-action="hyp-take" data-id="${x.shop_id}" data-key="${esc(x.key)}" data-do="rejected">Отклонить</button></div>` : ""}
      ${h.can_edit && x.status === "check" ? `<div class="row" style="margin-bottom:12px"><button data-action="hyp-close" data-id="${x.shop_id}" data-h="${x.id}" data-do="confirmed" ${c.enough ? "" : "disabled style='cursor:not-allowed'"}>Подтвердить</button><button class="plain" data-action="hyp-close" data-id="${x.shop_id}" data-h="${x.id}" data-do="rejected">Отклонить</button><button class="plain" data-action="hyp-close" data-id="${x.shop_id}" data-h="${x.id}" data-do="insufficient">Данных не хватило</button></div>` : ""}</details>`;
  }).join("") || '<p class="mute" style="margin:0">Гипотез нет: заметных падений по полным данным не найдено.</p>'}</section>`;
}
const RES = { ok: "Выполнено", fail: "Не выполнено", unknown: "Исход неизвестен", info: "Без изменений" };
function journalCard(list) {
  if (list.failed) return `<section><h2>Журнал</h2><p class="mute">Журнал не загрузился. ${esc(list.failed)}</p><button class="plain" data-action="retry">Повторить</button></section>`;
  return `<section id="journal"><div class="block-h"><h2>Журнал</h2></div><ul class="log">${list.slice(0, journalLimit).map((e) => `<li><span class="meta">${when(e.time)} · ${e.shop ? `${SHORT[e.platform]} · ${esc(e.shop)}` : "весь аккаунт"}${e.who ? " · " + esc(e.who) : ""}</span>
      <span>${esc(e.title)}</span><span class="res ${e.result}">${RES[e.result]}</span>${e.detail ? `<span class="meta">${esc(e.detail)}</span>` : ""}</li>`).join("") || '<li class="mute">Событий пока не было.</li>'}</ul>
    ${list.length > journalLimit ? '<button class="plain" style="width:100%;margin-top:8px" data-action="journal-more">Показать ещё</button>' : ""}</section>`;
}

/* ---------- разбор проблемы ---------- */
async function viewProblem(id, key, q) {
  const days = readPeriod(q) || homeState.days, cmp = q.get("compare");
  homeState = { ...homeState, days, compare: cmp };
  const r = await api(`/sellers/${id}/problem?id=${encodeURIComponent(key)}&days=${days}${cmp ? "&compare_from=" + cmp : ""}`);
  const shop = (shopsList || []).find((x) => x.id === id);
  drawNav(key.startsWith("ads") ? "ads" : key === "deficit" ? "supply" : "goods", shop);
  const back = `<div><a class="lk" data-action="go-back" href="${homeHash()}">← Назад</a></div>`, p = r.problem;
  if (!p) { view.innerHTML = back + stateBox("Проблема больше не подтверждается", esc(r.note), `<a class="lk" href="${homeHash()}">На главную</a>`); return; }
  const c = r.campaign, pr = r.period, f = r.funnel;
  const sum = (k) => r.products.reduce((a, x) => a + (x[k] || 0), 0);
  const facts = c ? [["Расход", rubF(c.spend)], ["Показы", num(c.views)], ["Клики", num(c.clicks)], ["Заказы с рекламы", num(c.orders)],
    ["Все заказы этих товаров", r.orders_known ? `${num(sum("orders_qty"))} шт.` : "нет данных"], ["Выкупы этих товаров", r.orders_known ? `${num(sum("sales_qty"))} шт.` : "нет данных"]]
    : [[p.amount_label[0].toUpperCase() + p.amount_label.slice(1), rubF(p.amount)], ["Товаров", num(r.products.length)]];
  const G = [["spend", "Расход", rubF], ["clicks", "Клики", num], ["ad_orders", "Заказы с рекламы", num], ["orders_sum", "Все заказы", rubF], ["prev_orders_sum", "Заказы раньше", rubF], ["sales_qty", "Выкупы, шт.", num], ["stock", "Остаток, шт.", num], ["days_left", "Хватит, дн.", (v) => num(v, 1)], ["cost_price", "Себестоимость", (v) => v == null ? "не указана" : rubF(v)], ["profit", "Прибыль, расчёт", rubF]];
  view.innerHTML = back + `<section><div class="issue u${p.urgency}" style="border-right:0;border-top:0;border-bottom:0;border-radius:0;padding:0 0 0 14px"><div class="meta"><b>${URG[p.urgency]}</b><span>${SHORT[p.platform]} · ${esc(p.shop)}</span><span>${span(pr.from, pr.to)}</span></div>
      <h1 style="font-size:22px;overflow-wrap:anywhere">${esc(p.title)}</h1><p>${esc(p.reason)}</p><p><b>${CONF[p.confidence.level]}.</b> ${esc(p.confidence.text)}</p></div>
      <div class="facts" style="margin-top:16px">${facts.map(([l, v]) => `<div class="m"><span>${esc(l)}</span><b>${v}</b></div>`).join("")}</div>
      ${r.attribution ? `<p class="hint" style="margin:14px 0 0"><b>Границы данных.</b> ${esc(r.attribution)}</p>` : ""}</section>
    ${f ? `<section><h2>Где теряются покупатели</h2><p style="margin:-4px 0 10px">${esc(f.note)}</p>${f.steps.map((s) => `<div class="step"><div class="l"><b>${esc(s.from)} → ${esc(s.to)}</b><span>${num(s.from_n)} → ${num(s.to_n)}</span></div>
        <div class="l"><span>${s.rate == null ? "нет событий на входе" : pctF(s.rate, 2)}${s.prev_rate == null ? "" : `, раньше ${pctF(s.prev_rate, 2)}`}</span>${s.change_pct != null ? deltaChip(s.change_pct) : s.enough ? "" : '<span class="mute" style="font-size:13px">мало событий для сравнения</span>'}</div>
        <span class="bar"><i style="background:var(--acc);width:${Math.min(100, s.rate == null ? 0 : s.rate / Math.max(s.rate, s.prev_rate || 0, .01) * 100)}%"></i></span>${s.prev_rate == null ? "" : `<span class="bar"><i class="prev" style="width:${Math.min(100, s.prev_rate / Math.max(s.rate || 0, s.prev_rate, .01) * 100)}%"></i></span>`}</div>`).join("")}</section>` : ""}
    <section><h2>${c ? "Товары кампании" : "Товары"}: ${r.products.length}</h2><div class="goods">${r.products.map((x) => `<div class="gcard"><div class="between"><a href="${withPeriod(`#/shop/${id}/product/${x.nm_id}`)}" style="display:inline-flex;align-items:center;min-height:44px"><b style="overflow-wrap:anywhere">${esc(x.article || x.nm_id)}</b></a></div>
        <dl>${G.filter(([k]) => k in x).map(([k, l, fmt]) => `<div><dt>${l}</dt><dd>${fmt(x[k])}</dd></div>`).join("")}</dl></div>`).join("") || '<p class="mute">Список пуст.</p>'}</div></section>
    <section><h2>Что можно сделать</h2><p style="margin-top:0">Этот экран только показывает данные. Изменение ставки, бюджета или кампании — отдельный шаг с подтверждением${dryRun ? "; сейчас включён режим советов, и на площадку ничего не уходит" : ""}.</p>
      <div class="row">${c && r.products[0] ? `<a class="lk main" href="${withPeriod(`#/shop/${id}/product/${r.products[0].nm_id}`)}">Открыть ставки и запросы кампании</a>` : p.kind === "deficit" && shop && shop.platform === "wb" ? `<a class="lk main" href="${withPeriod(`#/shop/${id}/supply`)}">Открыть план поставок</a>` : p.kind === "loss" ? `<a class="lk main" href="${withPeriod(`#/shop/${id}/economics`)}">Открыть себестоимость и ДРР</a>` : `<a class="lk main" href="${withPeriod(`#/shop/${id}/sales`)}">Открыть продажи и остатки</a>`}</div></section>`;
}

/* ---------- добавление магазина ---------- */
let wiz = { platform: null, result: null };
const HELP = {
  wb: { url: "https://dev.wildberries.ru/docs/openapi/api-information", label: "Справка WB: создание токена" },
  oz: { url: "https://dev.ozon.ru/start/454-Novye-pravila-raboty-s-kliuchami-v-Seller-API", label: "Справка Ozon: ключ Seller API" },
  perf: { url: "https://docs.ozon.ru/global/api/perfomance-api/", label: "Справка Ozon: Performance API" },
};
const where = (steps, sample, help) => `<div class="where hidden"><ol>${steps.map((s) => `<li>${s}</li>`).join("")}</ol><p>Пример (вымышленный): <code>${sample}</code></p><a href="${help.url}" target="_blank" rel="noopener noreferrer">${help.label} ↗</a></div>`;
const field = (id, label, w, attrs = "", note = "") => `<div class="field"><div class="cap"><label for="${id}">${label}</label>${w ? '<button type="button" class="small ghost" data-action="where" aria-expanded="false">Где взять?</button>' : ""}</div>${w || ""}
  <input id="${id}" ${attrs} spellcheck="false" autocapitalize="off">${note ? `<span class="mute" style="font-size:13px">${note}</span>` : ""}<span class="err" id="${id}Err" role="alert"></span></div>`;
const perfFields = () => field("operfid", "Client ID рекламы", where(["В кабинете Ozon откройте «Настройки → API-ключи → Performance API»", "Выберите сервисный аккаунт или нажмите «Создать аккаунт»", "Нажмите «Добавить ключ»", "Скопируйте Client ID — он отличается от Client ID продавца"], "12345678-000000@advertising.performance.ozon.ru", HELP.perf), 'autocomplete="off"')
  + field("opersec", "Client Secret", where(["Откройте тот же аккаунт Performance API", "Скопируйте Client Secret рядом с Client ID", "Вставьте сюда. Обратно сервис его не покажет"], "aB3dExampleSecretOnly_000", HELP.perf), 'type="password" autocomplete="new-password"');
function viewAdd() {
  drawNav("set");
  if (!isOwner()) { view.innerHTML = noAccess("Добавить магазин"); return; }
  if (wiz.result) return addResult();
  const p = wiz.platform, own = me.platform;
  const wb = `<section><h2>Токен Wildberries</h2>
      <p style="margin-top:0">${own ? "Сервис работает на вашем сервере — подойдёт персональный токен. Начните с уровня «Только чтение»: этого хватает для аналитики и советов." : "Персональный токен WB запрещает передавать сторонним сервисам, поэтому его сюда не вставляйте. Доступный способ — базовый токен; набор данных по нему ограничен. Подключения через Каталог решений WB у сервиса пока нет."}</p>
      <table class="rights"><tr><th>Зачем</th><th>Категория токена</th></tr><tr><td>Заказы и выкупы</td><td>Статистика</td></tr><tr><td>Остатки и воронка</td><td>Аналитика</td></tr><tr><td>Расходы на рекламу</td><td>Продвижение</td></tr><tr><td>Прибыль и удержания</td><td>Финансы</td></tr>
        <tr><td class="mute">По желанию: карточки, цены, отзывы, чаты, поставки</td><td class="mute">Контент, Цены и скидки, Вопросы и отзывы, Чат с покупателями, Поставки</td></tr></table>
      <p class="sub">Первые четыре категории обязательны. «Чтение и запись» понадобится, только если вы решите менять ставки или отвечать на отзывы из сервиса. Токен действует 180 дней.</p></section>
    <section><form id="addForm" class="wizard" style="margin:0;max-width:none" novalidate>
      ${field("stoken", "API-токен", where(["В кабинете WB нажмите на название организации и откройте «Интеграции по API»", "Нажмите «+ Создать токен», вкладка «Для интеграции вручную»", `Выберите ${own ? "персональный" : "базовый"} тип, отметьте категории из таблицы выше и «Только чтение»`, "Нажмите «Создать», затем «Скопировать и закрыть». Второй раз WB токен не покажет"], "eyJhbGciOi…пример…не-настоящий", HELP.wb), 'type="password" autocomplete="new-password"')}
      ${field("sname", "Название в сервисе", "", 'autocomplete="off"', "Необязательно: возьмём из WB")}
      <div class="row"><button type="submit" data-submit>Проверить и добавить</button></div></form></section>`;
  const oz = `<section><h2>Ключ Ozon Seller</h2><p style="margin:0">Нужны два значения из одного раздела кабинета. Сервис загрузит заказы и остатки, ключ хранится зашифрованным и нужен только для чтения. Имена, адреса и телефоны покупателей сервис не сохраняет.</p></section>
    <section><form id="addForm" class="wizard" style="margin:0;max-width:none" novalidate>
      ${field("oclient", "Client ID продавца", where(["В правом верхнем углу кабинета Ozon нажмите на значок профиля → «Настройки»", "Откройте вкладку Seller API", "Скопируйте число Client ID"], "1000001", HELP.oz), 'inputmode="numeric" autocomplete="off"')}
      ${field("okey", "API-ключ", where(["«Настройки» → Seller API → раздел «API интеграции»", "Нажмите «Сгенерировать ключ», введите название и цель", "Выберите роль только для чтения (в списке ролей — read only)", "Нажмите «Сгенерировать» и скопируйте ключ: он показывается один раз"], "00000000-aaaa-bbbb-cccc-000000000000", HELP.oz), 'type="password" autocomplete="new-password"', "Ключи, созданные после 3 сентября 2026, действуют 3 месяца")}
      ${field("oname", "Название в сервисе", "", 'autocomplete="off"', "Необязательно: возьмём из Ozon")}
      <details class="fold" id="perfFold" style="border:1px solid var(--line);border-radius:12px;padding:4px 14px"><summary>Подключить рекламу Ozon — необязательно</summary><div style="display:grid;gap:14px;padding:6px 0 14px"><p style="margin:0">Это отдельный доступ Performance API. Пропустите, если рекламы нет: заказы от него не зависят, добавить можно позже в настройках магазина.</p>${perfFields()}</div></details>
      <div class="row"><button type="submit" data-submit>Проверить и добавить</button></div></form></section>`;
  view.innerHTML = `<div class="wizard"><div><a class="lk" href="${homeHash()}">← На главную</a></div><div><h1>Добавить магазин</h1><p class="sub">Ключ передаётся по защищённому соединению, хранится зашифрованным и обратно не показывается.</p></div>
    <section><h2 id="chH">Площадка</h2><div class="choice" role="group" aria-labelledby="chH">${["wb", "ozon"].map((k) => `<button type="button" data-action="wiz-platform" data-p="${k}" aria-pressed="${p === k}"><i class="pdot ${k}"></i>${k === "wb" ? "Wildberries" : "Ozon"}</button>`).join("")}</div></section>${p === "wb" ? wb : p === "ozon" ? oz : ""}</div>`;
  const form = $("#addForm"); if (form) form.onsubmit = (e) => { e.preventDefault(); submitShop(form); };
}
const setErr = (id, t) => { const e = $("#" + id + "Err"); if (e) e.textContent = t || ""; const i = $("#" + id); if (i) i.setAttribute("aria-invalid", t ? "true" : "false"); return !t; };
async function submitShop(form) {
  const btn = form.querySelector("[data-submit]"), v = (id) => $("#" + id).value.trim();
  let ok = true;
  if (wiz.platform === "wb") ok = setErr("stoken", v("stoken").length < 20 ? "Вставьте токен целиком: он длиннее 20 символов" : "");
  else {
    ok = setErr("oclient", /^\d+$/.test(v("oclient")) ? "" : "Client ID продавца — только цифры") & setErr("okey", v("okey").length < 10 ? "Вставьте ключ целиком" : "");
    const a = v("operfid"), b = v("opersec");
    ok = ok & setErr("operfid", !a && b ? "Добавьте Client ID или очистите оба поля" : "") & setErr("opersec", a && !b ? "Добавьте Client Secret или очистите оба поля" : "");
    if (a || b) $("#perfFold").open = true;
  }
  if (!ok) { const bad = form.querySelector('[aria-invalid="true"]'); if (bad) bad.focus(); return; }
  btn.disabled = true; btn.textContent = "Проверяем доступ…";
  try {
    const body = wiz.platform === "wb" ? { name: v("sname"), token: v("stoken") } : { name: v("oname"), client_id: v("oclient"), api_key: v("okey"), perf_client_id: v("operfid"), perf_secret: v("opersec") };
    const r = await api(wiz.platform === "wb" ? "/sellers" : "/sellers/ozon", "POST", body);
    form.querySelectorAll("input").forEach((i) => { i.value = ""; });
    cache = {}; shopsList = null; wiz.result = { id: r.id, name: r.name, platform: wiz.platform, connection: r.connection, perf_error: r.check && r.check.performance_error };
    await loadShops(true); addResult();
  } catch (e) { setErr(wiz.platform === "wb" ? "stoken" : "okey", e.message); btn.disabled = false; btn.textContent = "Проверить и добавить"; }
}
// доступ и первые данные — две разные вещи, показываем их отдельно
function addResult() {
  const r = wiz.result, st = r.connection.status, sc = r.connection.scopes || {};
  const names = r.platform === "wb" ? Object.entries(sc).filter(([k]) => ["statistics", "analytics", "promotion", "finance"].includes(k)).map(([k, v]) => `${SCOPE_NAMES[k]}: ${v ? "есть" : v === false ? "нет" : "площадка не ответила"}`) : [`Seller API: ${sc.seller ? "есть" : "не проверен"}`, `Реклама: ${sc.performance === true ? "ключ принят, принадлежность магазину не подтверждена" : sc.performance === "none" ? "не подключена" : "ключ не проверен"}`];
  view.innerHTML = `<div class="wizard"><section><h1 style="font-size:22px">«${esc(r.name)}» добавлен</h1><ol class="steps2" style="margin-top:16px">
      <li><span class="n ok">✓</span><div><b>Доступ проверен</b><div class="mute">${names.map(esc).join(" · ")}</div></div></li>
      ${r.perf_error ? `<li><span class="n fail">!</span><div><b>Реклама не подключена</b><div class="mute">${esc(r.perf_error)}</div></div></li>` : ""}
      <li><span class="n">2</span><div><b>Первые данные загружаются</b><div class="mute">${r.platform === "wb" ? "Обычно до часа: WB ограничивает частоту запросов. Страницу можно закрыть, загрузка продолжится на сервере." : "Сначала появятся заказы за последние две недели и остатки, затем история за полгода. Страницу можно закрыть, загрузка продолжится на сервере."}</div></div></li></ol>
      ${st.issues.length ? `<ul style="margin:14px 0 0;padding-left:20px">${st.issues.map((i) => `<li>${esc(i)}</li>`).join("")}</ul>` : ""}
      <div class="row" style="margin-top:18px"><a class="lk main" href="#/">На главную</a><button class="plain" data-action="wiz-again">Добавить ещё</button></div></section></div>`;
}
// настройки магазина Ozon: ключ продавца и реклама меняются независимо
function ozonKeys(c) {
  const on = c.scopes && c.scopes.performance, saved = !!c.scopes && on !== "none"; // saved — ключ лежит в сервисе, даже если Ozon не ответил
  const say = on === true ? "ключ принят, но принадлежность рекламного аккаунта этому магазину не подтверждена. Расходы сервис не загружает" : on === false ? "ключ больше не принимается" : saved ? "ключ сохранён, но ещё не проверен" : "не подключена. На данные о заказах это не влияет";
  return `<section id="ozAds"><h2>Реклама Ozon</h2><p style="margin-top:0">Сейчас ${say}.</p><div style="display:grid;gap:14px;max-width:640px">${perfFields()}
      <div class="row"><button data-action="perf-save" data-id="${c.id}">${saved ? "Проверить и заменить" : "Проверить и подключить"}</button>${saved ? `<button class="plain" data-action="perf-off" data-id="${c.id}">Отключить рекламу</button>` : ""}</div></div></section>
    <section><details class="fold"><summary>Заменить API-ключ продавца</summary><div style="display:grid;gap:14px;max-width:640px;padding-top:8px"><p style="margin:0">Client ID остаётся прежним, история магазина не теряется.</p>${field("okey", "Новый API-ключ", "", 'type="password" autocomplete="new-password"')}<div class="row"><button data-action="ozkey-save" data-id="${c.id}">Проверить и заменить</button></div></div></details></section>`;
}

/* ---------- действия ---------- */
const setHome = (patch) => { homeState = { ...homeState, ...patch }; homeAll = false; location.replace(homeHash()); };
const cabinetActions = {
  "nav-open"() { document.body.classList.add("nav-open"); $("#burger").setAttribute("aria-expanded", "true"); const a = $("#side a.on") || $("#side a"); if (a) a.focus(); },
  "nav-close"() { closeNav(true); },
  retry() { render(); },
  hint(b) { const p = document.getElementById(b.getAttribute("aria-controls")), on = p.classList.toggle("hidden"); b.setAttribute("aria-expanded", String(!on)); },
  where(b) { const p = b.closest(".field").querySelector(".where"), off = p.classList.toggle("hidden"); b.setAttribute("aria-expanded", String(!off)); b.textContent = off ? "Где взять?" : "Скрыть"; },
  "home-days"(b) { setHome({ days: Number(b.dataset.d), compare: null }); },
  "home-platform"(b) { setHome({ platform: homeState.platform === b.dataset.p ? null : b.dataset.p, shop: null }); },
  "home-reset"() { setHome({ platform: null, shop: null }); },
  "home-compare"() { const v = $("#cmpFrom").value; if (!v) return toast("Выберите первый день сравнения"); setHome({ compare: v }); },
  "home-compare-reset"() { setHome({ compare: null }); },
  "home-all"() { homeAll = !homeAll; $("#issues").outerHTML = issuesCard(homeData); const b = $("#issues [data-action=home-all]"); if (b) b.focus(); },
  "journal-more"() { journalLimit += 20; $("#journal").outerHTML = journalCard(homeData.journal); },
  "go-back"(a, e) { if (cameFromHome) { e.preventDefault(); history.back(); } },
  async "hyp-take"(b) { await busy(b, async () => { await api(`/sellers/${b.dataset.id}/hypotheses`, "POST", { key: b.dataset.key, days: homeState.days, compare_from: homeState.compare, action: b.dataset.do }); await viewHome(splitHash().q); toast(b.dataset.do === "check" ? "Гипотеза на проверке. В кабинете ничего не изменилось." : "Гипотеза отклонена"); }); },
  async "hyp-close"(b) { await busy(b, async () => { await api(`/sellers/${b.dataset.id}/hypotheses/${b.dataset.h}`, "PATCH", { status: b.dataset.do }); await viewHome(splitHash().q); toast("Решение записано в журнал"); }); },
  "wiz-platform"(b) { wiz = { platform: b.dataset.p, result: null }; viewAdd(); const i = $("#addForm input"); if (i) i.focus(); },
  "wiz-again"() { wiz = { platform: null, result: null }; viewAdd(); },
  async "perf-save"(b) {
    const a = $("#operfid").value.trim(), s = $("#opersec").value.trim();
    if (!(setErr("operfid", a ? "" : "Укажите Client ID рекламы") & setErr("opersec", s ? "" : "Укажите Client Secret"))) return;
    await busy(b, async () => { try { await api(`/sellers/${b.dataset.id}/performance`, "PUT", { client_id: a, client_secret: s }); } catch (e) { setErr("opersec", e.message); return; } $("#opersec").value = ""; await viewSettings(Number(b.dataset.id)); toast("Ключ рекламы сохранён"); });
  },
  async "perf-off"(b) { if (!confirm("Отключить рекламу Ozon? Ключ рекламы удалится из сервиса, заказы останутся.")) return; await busy(b, async () => { await api(`/sellers/${b.dataset.id}/performance`, "DELETE"); await viewSettings(Number(b.dataset.id)); toast("Реклама Ozon отключена"); }); },
  async "ozkey-save"(b) {
    const k = $("#okey").value.trim(); if (!setErr("okey", k.length < 10 ? "Вставьте ключ целиком" : "")) return;
    await busy(b, async () => { try { await api(`/sellers/${b.dataset.id}/ozon-key`, "PUT", { api_key: k }); } catch (e) { setErr("okey", e.message); return; } $("#okey").value = ""; await viewSettings(Number(b.dataset.id)); toast("Ключ Ozon заменён"); });
  },
};
function closeNav(focus) { if (!document.body.classList.contains("nav-open")) return; document.body.classList.remove("nav-open"); $("#burger").setAttribute("aria-expanded", "false"); if (focus) $("#burger").focus(); }
let cameFromHome = false;
const scrolls = new Map();
document.addEventListener("change", (e) => {
  const el = e.target.closest("[data-change]"); if (!el) return;
  const k = el.dataset.change;
  if (k === "home-shop") { if (el.value === "add") location.hash = "#/shops/add"; else setHome({ shop: Number(el.value) || null, platform: null }); }
  if (k === "home-days") setHome({ days: Number(el.value), compare: null });
  if (k === "home-tz") { tzPref = el.value; try { localStorage.setItem("wbads_tz", tzPref); } catch (x) {} renderHome(); }
  if (k === "switch-shop" && Number(el.value)) { const x = (shopsList || []).find((y) => y.id === Number(el.value)), page = el.dataset.page || ""; const key = (SECTIONS.flatMap((s) => s[2]).find((p) => p[1] === page) || [""])[0];
    homeState = { ...homeState, shop: homeState.shop ? x.id : null }; location.hash = `#/shop/${x.id}${x.platform === "ozon" && WB_ONLY.includes(key) ? "" : page}?days=${homeState.days}`; }
});
document.addEventListener("toggle", (e) => { const s = e.target; if (s.matches && s.matches("details.shop")) s.open ? openShops.add(Number(s.dataset.shop)) : openShops.delete(Number(s.dataset.shop)); }, true);
document.addEventListener("keydown", (e) => { if (e.key === "Escape") { closeNav(true); const p = document.querySelector(".pop[open]"); if (p) { p.open = false; p.querySelector("summary").focus(); } if ($("#modal").style.display === "flex") closeModal(); } });
document.addEventListener("click", (e) => { if (e.target.id === "backdrop") closeNav(true); if (e.target.closest("#side a")) closeNav(); const p = document.querySelector(".pop[open]"); if (p && !p.contains(e.target)) p.open = false; });
matchMedia("(min-width:1024px)").addEventListener("change", () => { if (homeData && $("#sumTotal")) renderHome(); });
