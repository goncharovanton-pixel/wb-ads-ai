/* Страница «Этикетки». Значения пользователя попадают в страницу только через .value и textContent. */
const $ = (s) => document.querySelector(s);
let token = ""; try { token = localStorage.getItem("wbads_token") || ""; } catch (e) {}

const PRESETS = ["58x40", "40x30", "58x30", "75x120", "100x150"];
const SETTINGS = [
  ["mode", "Печать", [["thermal", "Термопринтер (по одной)"], ["a4", "Лист A4"]]],
  ["preset", "Размер этикетки", [...PRESETS.map((p) => [p, p.replace("x", "×") + " мм"]), ["custom", "Свой размер"]]],
  ["width", "Ширина, мм", "number", 58], ["height", "Высота, мм", "number", 40],
  ["orientation", "Ориентация (листа A4 или этикетки)", [["portrait", "Как задано"], ["landscape", "Повернуть"]]],
  ["seller_role", "Кто указан на этикетках", [["Продавец", "Продавец"], ["Поставщик", "Поставщик"], ["Производитель", "Производитель"]]],
  ["seller", "Название (одно на партию)", "text", ""],
  ["split", "Код и сведения — разными этикетками", "check", false],
];
const ADVANCED = [
  ["font", "Шрифт", [["sans", "Без засечек"], ["serif", "С засечками"]]], ["font_size", "Размер шрифта, пт", "number", 8],
  ["line_spacing", "Межстрочный интервал", "number", 1.15], ["code_position", "Штрихкод", [["bottom", "Внизу"], ["top", "Вверху"]]],
  ["bar_height", "Высота штрихов, мм", "number", 14], ["module", "Макс. ширина штриха, мм", "number", 0.33],
  ["margins.top", "Поле сверху, мм", "number", 2], ["margins.bottom", "Поле снизу, мм", "number", 2],
  ["margins.left", "Поле слева, мм", "number", 2], ["margins.right", "Поле справа, мм", "number", 2],
  ["page_margins.top", "A4: поле сверху, мм", "number", 8], ["page_margins.bottom", "A4: поле снизу, мм", "number", 8],
  ["page_margins.left", "A4: поле слева, мм", "number", 8], ["page_margins.right", "A4: поле справа, мм", "number", 8],
  ["gap_x", "A4: между столбцами, мм", "number", 2], ["gap_y", "A4: между строками, мм", "number", 2],
  ["cut_lines", "A4: линии реза", "check", true], ["merge_color_size", "Цвет и размер одной строкой", "check", false],
];
const CODE = [["symbology", "Вид кода", [["ean13", "EAN-13"], ["code128", "Code 128"], ["code39", "Code 39"]]], ["code", "Код (существующий)", "text"]];
const MAIN = {
  product: [...CODE, ["name", "Название", "text"], ["vendor_code", "Артикул продавца", "text"], ["mp_code", "Артикул WB/Ozon", "text"], ["color", "Цвет", "text"], ["size", "Размер", "text"], ["copies", "Копий", "number"]],
  box: [...CODE, ["name", "Свободное поле", "text"], ["box_number", "Номер короба/паллеты", "text"], ["quantity", "Количество в нём", "text"], ["copies", "Копий", "number"]],
  care: [["name", "Заголовок", "text"], ["extra", "Текст (по строкам)", "area"], ["copies", "Копий", "number"]],
};
const MORE = [["brand", "Бренд", "text"], ["country", "Страна", "text"], ["composition", "Состав", "area"], ["made_on", "Дата изготовления", "text"], ["best_before", "Годен до", "text"],
  ["extra", "Свободные поля (по строкам)", "area"], ["certificate", "Сведения о сертификации (только подтверждённые)", "text"], ["eac", "Знак EAC — подтверждаю, что товар имеет на него право", "check"]];
const KIND = { product: "Товар", box: "Короб/паллета", care: "Наклейка ухода" };

let pictograms = {}, rows = [], tab = "quick", page = 1, pages = 1, errors = {}, previewUrl = "", qrUrl = "";

const blank = (kind = "product") => ({ kind, symbology: kind === "box" ? "code128" : "ean13", code: "", name: "", copies: 1, pictograms: [] });
function el(tag, props = {}, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) k in n ? (n[k] = v) : n.setAttribute(k, v);
  n.append(...kids);
  return n;
}
function control([key, label, type, def], value, onChange) {
  let input;
  if (Array.isArray(type)) input = el("select", {}, ...type.map(([v, t]) => el("option", { value: v, textContent: t })));
  else if (type === "area") input = el("textarea", { rows: 2 });
  else input = el("input", { type: type === "check" ? "checkbox" : type });
  input.dataset.k = key;
  if (type === "number") input.step = "any";
  const v = value ?? def;
  if (type === "check") input.checked = !!v; else if (v !== undefined) input.value = v;
  input.addEventListener(type === "check" || Array.isArray(type) ? "change" : "input", () => onChange(type === "check" ? input.checked : input.value, input));
  return type === "check" ? el("label", { className: "check" }, input, label) : el("label", {}, label, input);
}

function settings() {
  const s = { margins: {}, page_margins: {} };
  for (const n of document.querySelectorAll("#settings [data-k], #advanced [data-k]")) {
    const [a, b] = n.dataset.k.split(".");
    if (a === "preset") continue;
    const v = n.type === "checkbox" ? n.checked : n.type === "number" ? (n.value === "" ? undefined : Number(n.value)) : n.value;
    if (b) s[a][b] = v; else s[a] = v;
  }
  return s;
}
function drawSettings() {
  for (const [root, list] of [["#settings", SETTINGS], ["#advanced", ADVANCED]]) {
    $(root).replaceChildren(...list.map((f) => control(f, f[0] === "preset" ? "58x40" : undefined, (v) => {
      const set = (k, x) => { document.querySelector(`[data-k="${k}"]`).value = x; };
      if (f[0] === "preset" && v !== "custom") { const [w, h] = v.split("x"); set("width", w); set("height", h); }
      if (f[0] === "width" || f[0] === "height") set("preset", "custom");
      stale();
    })));
  }
}

function itemCard(item, i) {
  const set = (key) => (v) => { item[key] = key === "copies" ? (v === "" ? 1 : Number(v)) : v; stale(); };
  const field = (f) => control(f, item[f[0]], set(f[0]));
  const marks = el("div", { className: "g" }, ...Object.entries(pictograms).map(([k, t]) => control([k, t, "check"], item.pictograms.includes(k), (on) => {
    item.pictograms = on ? [...item.pictograms, k].slice(0, 8) : item.pictograms.filter((x) => x !== k); stale();
  })));
  const more = item.kind === "care" ? marks : el("div", {}, el("div", { className: "g" }, ...MORE.map(field)), el("p", { className: "sub", textContent: "Необязательные знаки" }), marks);
  const actions = [["row-preview", "Предпросмотр строки"], ["row-print", "Печать строки"], ["row-pdf", "PDF строки"]];
  if (tab === "batch") actions.push(["copy", "Копировать"], ["up", "↑"], ["down", "↓"], ["remove", "Удалить"]);
  const card = el("div", { className: "item" + (errors[i] ? " bad" : "") },
    el("b", { textContent: `${i + 1}. ${KIND[item.kind]}` }),
    el("div", { className: "g" }, ...MAIN[item.kind].map(field)),
    el("details", { open: !!item.open || item.kind === "care" }, el("summary", { textContent: item.kind === "care" ? "Знаки" : "Ещё поля" }), more),
    el("div", { className: "row" }, ...actions.map(([act, t]) => el("button", { className: "ghost", textContent: t, type: "button", "data-act": act, "data-i": i }))),
    ...(errors[i] ? [el("p", { className: "err", textContent: errors[i].join(". ") })] : []));
  card.querySelector("details").addEventListener("toggle", (e) => { item.open = e.target.open; });
  return card;
}
function drawRows() {
  const shown = tab === "quick" ? rows.slice(0, 1) : rows;
  $("#rows").replaceChildren(...shown.map(itemCard));
  $("#rowsTitle").textContent = tab === "quick" ? "Этикетка" : `Партия: строк ${rows.length}`;
  $("#batchActions").hidden = tab !== "batch";
}
function stale() {  // после правки старый предпросмотр не показываем за актуальный
  $("#preview").hidden = true; $("#pager").hidden = true; $("#msg").textContent = "";
}

async function call(path, body) {
  const r = await fetch("/api/labels/" + path, { method: body ? "POST" : "GET", headers: { Authorization: "Bearer " + token, "Content-Type": "application/json" }, body: body ? JSON.stringify(body) : undefined });
  if (r.status === 401) { $("#app").hidden = true; $("#login").hidden = false; throw new Error("Войдите заново"); }
  if (!r.ok) {
    const d = await r.json().catch(() => ({}));
    const e = new Error(Array.isArray(d.detail) ? "Проверьте значения: " + d.detail.map((x) => `${x.loc.slice(1).join(" → ")}: ${x.msg}`).join("; ") : d.detail || "Не получилось, повторите");
    e.rows = d.rows || [];
    throw e;
  }
  return r;
}
function payload(row) {
  const items = (tab === "quick" ? rows.slice(0, 1) : rows).map(({ open, ...it }) => it);
  return { settings: settings(), items, row: row ?? null, page };
}
function download(blob, name) {
  const url = URL.createObjectURL(blob);
  el("a", { href: url, download: name }).click();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}
async function run(kind, row) {
  const body = payload(row);
  errors = {};
  $("#msg").textContent = "Готовим…"; $("#msg").className = "";
  let win = null;
  if (kind === "print") win = window.open("", "_blank");  // окно открываем сразу, пока браузер это разрешает
  try {
    const info = await (await call("check", body)).json();
    drawRows();
    const note = `Этикеток: ${info.labels}, страниц: ${info.pages}, на листе: ${info.per_page}, самый мелкий шрифт: ${info.font_min} пт.`;
    if (kind === "preview") {
      pages = info.pages; page = Math.min(page, pages);
      const blob = await (await call("preview", { ...body, page })).blob();
      if (previewUrl) URL.revokeObjectURL(previewUrl);
      previewUrl = URL.createObjectURL(blob);
      $("#preview").src = previewUrl; $("#preview").hidden = false;
      $("#pager").hidden = pages < 2; $("#pageNo").textContent = `Страница ${page} из ${pages}`;
    } else if (kind === "zip") download(await (await call("zip", body)).blob(), "labels.zip");
    else {
      const blob = await (await call("pdf", body)).blob();
      if (win) { const url = URL.createObjectURL(blob); win.location = url; setTimeout(() => URL.revokeObjectURL(url), 600000); }
      else download(blob, "labels.pdf");
    }
    $("#msg").textContent = note + (kind === "print" ? (win ? " PDF открыт — напечатайте его с масштабом 100 %." : " Браузер не дал открыть окно, PDF скачан.") : "");
  } catch (e) {
    if (win) win.close();
    stale();
    for (const r of e.rows || []) errors[row != null && rows.length === 1 ? 0 : r.row] = r.errors;
    drawRows();
    $("#msg").textContent = e.message; $("#msg").className = "err";
  }
}
async function makeQr() {
  $("#qrMsg").textContent = ""; $("#qrimg").hidden = true; $("#qrSave").hidden = true;
  try {
    const format = $("#qrFormat").value;
    const blob = await (await call("qr", { text: $("#qrText").value, format, size: Number($("#qrSize").value) })).blob();
    if (qrUrl) URL.revokeObjectURL(qrUrl);
    qrUrl = URL.createObjectURL(blob);
    $("#qrimg").src = qrUrl; $("#qrimg").hidden = false;
    Object.assign($("#qrSave"), { href: qrUrl, download: "qr." + (format === "jpeg" ? "jpg" : format), hidden: false });
  } catch (e) { $("#qrMsg").textContent = e.message; $("#qrMsg").className = "err"; }
}

document.addEventListener("click", (e) => {
  const b = e.target.closest("button"); if (!b) return;
  if (b.dataset.tab) {
    tab = b.dataset.tab; errors = {}; page = 1; stale();
    for (const t of document.querySelectorAll("[data-tab]")) t.setAttribute("aria-selected", String(t === b));
    $("#qr").hidden = tab !== "qr"; $("#labels").hidden = tab === "qr";
    return drawRows();
  }
  const act = b.dataset.act, i = Number(b.dataset.i);
  if (!act) return;
  const copy = (it) => ({ ...it, pictograms: [...it.pictograms] });
  if (act === "qr") return makeQr();
  if (act === "preview" || act === "pdf" || act === "print" || act === "zip") { page = 1; return run(act); }
  if (act === "row-preview" || act === "row-pdf" || act === "row-print") { page = 1; return run(act.slice(4), i); }
  if (act === "prev" || act === "next") { page = Math.min(pages, Math.max(1, page + (act === "next" ? 1 : -1))); return run("preview"); }
  if (act === "add") rows.push(blank());
  if (act === "add-box") rows.push(blank("box"));
  if (act === "add-care") rows.push(blank("care"));
  if (act === "dup-last") rows.push(copy(rows[rows.length - 1]));
  if (act === "copy") rows.splice(i + 1, 0, copy(rows[i]));
  if (act === "up" && i > 0) rows.splice(i - 1, 2, rows[i], rows[i - 1]);
  if (act === "down" && i < rows.length - 1) rows.splice(i, 2, rows[i + 1], rows[i]);
  if (act === "remove" && confirm("Удалить строку?")) { rows.splice(i, 1); if (!rows.length) rows = [blank()]; }
  if (act === "clear" && confirm("Очистить всю партию?")) rows = [blank()];
  errors = {}; stale(); drawRows();
});
window.addEventListener("beforeunload", (e) => { if (rows.some((r) => r.code || r.name)) e.preventDefault(); });

(async () => {
  if (!token) { $("#login").hidden = false; return; }
  try { pictograms = (await (await call("options")).json()).pictograms; } catch (e) { $("#login").hidden = false; return; }
  rows = [blank()]; drawSettings(); drawRows(); $("#app").hidden = false;
})();
