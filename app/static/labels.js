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
let design = null, selected = 0, editor = false, picklist = false, pickSeq = 0;
let layout = null, dirty = false, imported = [], found = new Map(), picked = new Map(), catalogTotal = 0, catalogSeq = 0, transferRow = null, targets = [];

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
  if (design) s.design = design;
  return s;
}
function drawSettings() {
  for (const [root, list] of [["#settings", SETTINGS], ["#advanced", ADVANCED]]) {
    $(root).replaceChildren(...list.map((f) => control(f, f[0] === "preset" ? "58x40" : undefined, (v) => {
      const set = (k, x) => { document.querySelector(`[data-k="${k}"]`).value = x; };
      if (f[0] === "preset" && v !== "custom") { const [w, h] = v.split("x"); set("width", w); set("height", h); }
      if (f[0] === "width" || f[0] === "height") set("preset", "custom");
      edited(); drawDesign();
    })));
  }
}

function itemCard(item, i) {
  const set = (key) => (v) => { item[key] = key === "copies" ? (v === "" ? 1 : Number(v)) : v; edited(); };
  const field = (f) => control(f, item[f[0]], set(f[0]));
  const marks = el("div", { className: "g" }, ...Object.entries(pictograms).map(([k, t]) => control([k, t, "check"], item.pictograms.includes(k), (on) => {
    item.pictograms = on ? [...item.pictograms, k].slice(0, 8) : item.pictograms.filter((x) => x !== k); edited();
  })));
  const more = item.kind === "care" ? marks : el("div", {}, el("div", { className: "g" }, ...MORE.map(field)), el("p", { className: "sub", textContent: "Необязательные знаки" }), marks);
  const actions = [["row-preview", "Предпросмотр строки"], ["row-print", "Печать строки"], ["row-pdf", "PDF строки"]];
  if (tab === "batch") actions.push(["copy", "Копировать"], ["up", "↑"], ["down", "↓"], ["remove", "Удалить"]);
  if (layout) actions.push(["to-layout", "В другой макет"]);
  const card = el("div", { className: "item" + (errors[i] ? " bad" : "") },
    el("b", { textContent: `${i + 1}. ${KIND[item.kind]}` }),
    ...(item.source ? [el("p", { className: "sub", textContent: "Источник: " + item.source })] : []),
    el("div", { className: "g" }, ...MAIN[item.kind].map(field)),
    el("details", { open: !!item.open || item.kind === "care" }, el("summary", { textContent: item.kind === "care" ? "Знаки" : "Ещё поля" }), more),
    el("div", { className: "row" }, ...actions.map(([act, t]) => el("button", { className: "ghost", textContent: t, type: "button", "data-act": act, "data-i": i }))),
    ...(errors[i] ? [el("p", { className: "err", textContent: errors[i].join(". ") })] : []),
    ...(transferRow === i ? [transferPanel(i)] : []));
  card.querySelector("details").addEventListener("toggle", (e) => { item.open = e.target.open; });
  return card;
}
function drawRows() {
  const shown = tab === "quick" ? rows.slice(0, 1) : rows;
  $("#rows").replaceChildren(...shown.map(itemCard));
  $("#rowsTitle").textContent = tab === "quick" ? "Этикетка" : `Партия: строк ${rows.length}`;
  $("#batchActions").hidden = tab !== "batch";
}
function edited() { dirty = true; stale(); }
function stale() {  // после правки старый предпросмотр не показываем за актуальный
  $("#preview").hidden = true; $("#pager").hidden = true; $("#msg").textContent = "";
}

async function call(path, body, method) {
  const headers = { Authorization: "Bearer " + token };
  const form = body instanceof FormData;
  if (body && !form) headers["Content-Type"] = "application/json";
  const r = await fetch("/api/labels/" + path, { method: method || (body ? "POST" : "GET"), headers, body: !body || form ? body : JSON.stringify(body) });
  if (r.status === 401) { $("#app").hidden = true; $("#login").hidden = false; throw new Error("Войдите заново"); }
  if (!r.ok) {
    const d = await r.json().catch(() => ({}));
    const e = new Error(Array.isArray(d.detail) ? "Проверьте значения: " + d.detail.map((x) => `${x.loc.slice(1).join(" → ")}: ${x.msg}`).join("; ") : d.detail || "Не получилось, повторите");
    e.rows = d.rows || [];
    throw e;
  }
  return r;
}
const clean = (list) => list.map(({ open, ...it }) => it);
function payload(row) {
  const items = clean(tab === "quick" ? rows.slice(0, 1) : rows);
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

function note(id, text, bad) { $(id).textContent = text; $(id).className = bad ? "err" : ""; }
function selectTab(name) {
  tab = name; errors = {}; page = 1; transferRow = null; stale();
  for (const t of document.querySelectorAll("[data-tab]")) t.setAttribute("aria-selected", String(t.dataset.tab === name));
  $("#qr").hidden = tab !== "qr"; $("#labels").hidden = tab === "qr";
  drawRows();
}
function addRows(list, replace) {
  const empty = rows.length === 1 && !rows[0].code && !rows[0].name && !rows[0].extra;
  const base = replace || empty ? [] : rows;
  if (base.length + list.length > 200) throw new Error("В партии не больше 200 строк");
  rows = [...base, ...list.map((it) => ({ ...it, pictograms: [...(it.pictograms || [])] }))];
  edited();
  selectTab(rows.length > 1 ? "batch" : tab);
}

// --- свой дизайн ---
const FIELDS = { name: "Название", vendor_code: "Артикул продавца", mp_code: "Артикул WB/Ozon", color: "Цвет", size: "Размер", brand: "Бренд", country: "Страна",
  composition: "Состав", made_on: "Изготовлено", best_before: "Годен до", certificate: "Сертификат", extra: "Свободные поля", box_number: "Номер короба", quantity: "Количество", seller: "Продавец" };
const BLOCKS = [["barcode", "Штрихкод"], ["marks", "Знаки"], ["text", "Свой текст"], ...Object.entries(FIELDS).map(([k, t]) => ["field:" + k, t])];
const round = (v) => Math.round(v * 2) / 2;  // шаг холста — 0,5 мм
function labelSize() {
  const s = settings(), w = s.width || 58, h = s.height || 40;
  return s.mode === "thermal" && s.orientation === "landscape" ? [h, w] : [w, h];
}
const newBlock = (kind, o) => {
  const [type, field] = kind.split(":");
  return { type, field: field || "name", text: type === "text" ? "Текст" : "", caption: "", x: 0, y: 0, w: 20, h: 5, font_size: 8, bold: false, align: "left", ...o };
};
function template() {
  const [W, H] = labelSize(), w = W - 4, bar = round(Math.min(16, H * 0.4));
  const top = round(H * 0.22), line = Math.floor(H - 4 - top - bar) / 2;  // вниз: строки не заезжают на штрихкод
  return { elements: [
    newBlock("field:name", { x: 2, y: 2, w, h: top, bold: true }),
    newBlock("field:vendor_code", { x: 2, y: 2 + top, w, h: line, caption: "Арт." }),
    newBlock("field:size", { x: 2, y: 2 + top + line, w, h: line, caption: "Размер:" }),
    newBlock("barcode", { x: 2, y: H - 2 - bar, w, h: bar }),
  ] };
}
const overlap = (a, b) => a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h;
const scale = () => Math.max(3, Math.min(8, ($("#designDetails").clientWidth - 8) / labelSize()[0] || 6));
const blockTitle = (e) => e.type === "barcode" ? "Штрихкод" : e.type === "marks" ? "Знаки" : e.type === "text" ? e.text : FIELDS[e.field];
function blockText(e) {  // значение первой строки партии — чтобы было видно, что куда встанет
  if (e.type === "barcode" || e.type === "marks" || e.type === "text") return blockTitle(e);
  const v = e.field === "seller" ? settings().seller : rows[0] && rows[0][e.field];
  return v ? `${e.caption} ${v}`.trim() : `[${FIELDS[e.field]}]`;
}
function drawDesign() {
  $("#designBox").hidden = !editor && !design;
  $("#designOff").hidden = editor || !design;
  $("#designStart").hidden = !editor || !!design;
  $("#designClear").hidden = !design;
  $("#designTools").hidden = !editor || !design;
  if (!editor || !design || !$("#designDetails").open) return;
  selected = Math.max(0, Math.min(selected, design.elements.length - 1));
  const [W, H] = labelSize(), k = scale(), canvas = $("#canvas");
  Object.assign(canvas.style, { width: W * k + "px", height: H * k + "px", backgroundSize: `${k}px ${k}px`,
    backgroundImage: "linear-gradient(90deg,#e7e8eb 1px,transparent 1px),linear-gradient(#e7e8eb 1px,transparent 1px)" });
  canvas.replaceChildren(...design.elements.map((e, n) => {
    const b = el("div", { className: "blk " + e.type, tabIndex: 0, role: "button", "aria-label": `Блок ${n + 1}: ${blockTitle(e)}`, "data-n": n },
      ...(e.type === "barcode" ? [el("span")] : []), blockText(e), el("i"));
    b.addEventListener("pointerdown", drag);
    b.addEventListener("keydown", nudge);
    b.addEventListener("focus", () => { if (selected !== n) { selected = n; place(); drawProps(); } });
    return b;
  }));
  place(); drawProps();
}
function place() {  // положение и подсветка без пересоздания блоков: фокус и захват указателя не теряются
  const [W, H] = labelSize(), k = scale();
  [...$("#canvas").children].forEach((b, n) => {
    const e = design.elements[n];
    Object.assign(b.style, { left: e.x * k + "px", top: e.y * k + "px", width: e.w * k + "px", height: e.h * k + "px",
      textAlign: e.align, fontWeight: e.bold ? "700" : "400" });
    b.classList.toggle("sel", n === selected);
    b.classList.toggle("bad", e.x + e.w > W || e.y + e.h > H || design.elements.some((o, m) => m !== n && overlap(e, o)));
  });
}
function move(e, x, y, w, h) {
  const [W, H] = labelSize(), clamp = (v, lo, hi) => Math.max(lo, Math.min(round(v), hi));
  e.w = clamp(w, 2, W); e.h = clamp(h, 2, H);
  e.x = clamp(x, 0, W - e.w); e.y = clamp(y, 0, H - e.h);
  edited(); place();
  for (const n of document.querySelectorAll("#designProps [data-k]")) if (["x", "y", "w", "h"].includes(n.dataset.k)) n.value = e[n.dataset.k];
}
function drag(ev) {
  ev.preventDefault();
  const b = ev.currentTarget, resize = ev.target.tagName === "I", e = design.elements[b.dataset.n], from = { ...e }, k = scale();
  b.focus(); b.setPointerCapture(ev.pointerId);
  const moving = (m) => {
    const dx = (m.clientX - ev.clientX) / k, dy = (m.clientY - ev.clientY) / k;
    if (resize) move(e, from.x, from.y, Math.min(from.w + dx, labelSize()[0] - from.x), Math.min(from.h + dy, labelSize()[1] - from.y));
    else move(e, from.x + dx, from.y + dy, from.w, from.h);
  };
  const done = () => { b.removeEventListener("pointermove", moving); b.removeEventListener("pointerup", done); b.removeEventListener("pointercancel", done); };
  b.addEventListener("pointermove", moving); b.addEventListener("pointerup", done); b.addEventListener("pointercancel", done);
}
function nudge(ev) {
  const d = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[ev.key];
  if (!d) return;
  ev.preventDefault();
  const e = design.elements[ev.currentTarget.dataset.n], step = ev.shiftKey ? 5 : 1;
  if (ev.altKey) move(e, e.x, e.y, e.w + d[0] * step, e.h + d[1] * step);
  else move(e, e.x + d[0] * step, e.y + d[1] * step, e.w, e.h);
}
function drawProps() {
  const e = design.elements[selected];
  if (!e) return $("#designProps").replaceChildren();
  const text = ["x", "y", "w", "h"].map((k, i) => [k, ["Слева, мм", "Сверху, мм", "Ширина, мм", "Высота, мм"][i], "number"]);
  if (e.type !== "marks") text.push(["font_size", e.type === "barcode" ? "Подпись кода, пт" : "Шрифт, пт", "number"]);
  if (e.type === "text") text.unshift(["text", "Текст", "text"]);
  if (e.type === "field") text.unshift(["caption", "Подпись перед значением", "text"]);
  if (e.type === "field" || e.type === "text") text.push(["align", "Выравнивание", [["left", "По левому краю"], ["center", "По центру"], ["right", "По правому краю"]]], ["bold", "Жирный", "check"]);
  $("#designProps").replaceChildren(...text.map((f) => control(f, e[f[0]], (v) => {
    if (f[2] === "number") { if (v === "") return; e[f[0]] = Number(v); } else e[f[0]] = v;
    edited(); place();
    const b = $("#canvas").children[selected];
    b.childNodes[e.type === "barcode" ? 1 : 0].textContent = blockText(e);
  })), el("button", { className: "ghost", type: "button", textContent: "Удалить блок", "data-act": "design-remove" }));
}
function designAction(act) {
  if (act === "design-start") design = template();
  if (act === "design-clear") { if (!confirm("Убрать свой дизайн? Этикетки вернутся к стандартной раскладке.")) return; design = null; }
  if (act === "design-add") {
    const kind = $("#designNew").value;
    if (design.elements.length >= 30) throw new Error("Не больше 30 блоков");
    if ((kind === "barcode" || kind === "marks") && design.elements.some((e) => e.type === kind)) throw new Error("Такой блок уже есть");
    selected = design.elements.push(newBlock(kind, kind === "barcode" ? { w: labelSize()[0], h: 14 } : kind === "marks" ? { w: 20, h: 6 } : {})) - 1;
  }
  if (act === "design-remove") {
    if (design.elements.length === 1) throw new Error("Последний блок не удаляется — нажмите «Убрать свой дизайн»");
    design.elements.splice(selected, 1); selected = 0;
  }
  edited(); drawDesign();
}

// --- мои макеты ---
function applySettings(s) {
  design = s.design ? structuredClone(s.design) : null; selected = 0;
  const set = (k, v) => { const n = document.querySelector(`[data-k="${k}"]`); if (!n) return; if (n.type === "checkbox") n.checked = !!v; else n.value = v; };
  for (const [k, v] of Object.entries(s)) {
    if (k === "design") continue;
    if (v && typeof v === "object") for (const [k2, v2] of Object.entries(v)) set(`${k}.${k2}`, v2);
    else set(k, v);
  }
  const preset = `${s.width}x${s.height}`;
  set("preset", PRESETS.includes(preset) ? preset : "custom");
}
function opened(x) {
  layout = x; rows = x.items.map((it) => ({ ...it })); applySettings(x.settings);
  $("#layoutName").value = x.name; dirty = false;
  selectTab(rows.length > 1 ? "batch" : "quick");
  drawDesign();
}
async function loadLayouts() {
  const q = new URLSearchParams({ q: $("#layoutQ").value, kind: $("#layoutKind").value });
  const list = await (await call("layouts?" + q)).json();
  const kinds = { product: "товары", box: "короба", care: "уход", mixed: "разные" };
  $("#layoutList").replaceChildren(...list.map((x) => el("div", { className: "line" },
    el("span", { textContent: `${x.name} · ${kinds[x.kind]} · строк ${x.rows} · ${new Date(x.updated_at).toLocaleString("ru-RU")}` + (layout && layout.id === x.id ? " · открыт" : "") }),
    ...[["layout-open", "Открыть"], ["layout-copy", "Копия"], ["layout-delete", "Удалить"]].map(([act, t]) =>
      el("button", { className: "ghost", type: "button", textContent: t, "data-act": act, "data-id": x.id, "data-v": x.version })))));
  if (!list.length) $("#layoutList").append(el("p", { className: "sub", textContent: "Макетов не найдено" }));
}
async function save(asNew) {
  const name = $("#layoutName").value.trim();
  if (!name) { $("#layoutsBox").open = true; throw new Error("Дайте макету название"); }
  const body = { name, settings: settings(), items: clean(rows) };
  const x = layout && !asNew ? await call("layouts/" + layout.id, { ...body, version: layout.version }, "PUT") : await call("layouts", body);
  opened(await x.json());
  note("#layoutMsg", `Сохранено: «${name}», строк ${rows.length}`);
  return loadLayouts();
}
async function layoutAction(act, b) {
  if (act === "save" || act === "save-new") return save(act === "save-new");
  const id = b.dataset.id;
  if (act === "layout-open") {
    if (dirty && rows.some((r) => r.code || r.name) && !confirm("Несохранённые изменения пропадут. Открыть макет?")) return;
    opened(await (await call("layouts/" + id)).json());
    note("#layoutMsg", `Открыт макет «${layout.name}»`);
  }
  if (act === "layout-copy") {
    const x = await (await call("layouts/" + id)).json();
    await call(`layouts/${id}/copy`, { name: (x.name + " — копия").slice(0, 120) });
  }
  if (act === "layout-delete") {
    if (!confirm("Удалить макет безвозвратно?")) return;
    await call(`layouts/${id}?version=${b.dataset.v}`, undefined, "DELETE");
    if (layout && layout.id === id) { layout = null; dirty = true; drawRows(); }
  }
  return loadLayouts();
}
function transferPanel(i) {
  const select = el("select", { id: "target" }, ...targets.map((x) => el("option", { value: x.id, textContent: x.name })));
  return el("div", { className: "row" }, targets.length ? el("label", {}, "Куда", select) : el("span", { textContent: "Других макетов нет — создайте ещё один" }),
    ...(targets.length ? [["row-copy-to", "Скопировать туда"], ["row-move-to", "Перенести туда"]] : []).map(([act, t]) =>
      el("button", { className: "ghost", type: "button", textContent: t, "data-act": act, "data-i": i })));
}
async function transferAction(act, i) {
  if (dirty) throw new Error("Сначала сохраните макет — переносится сохранённая строка");
  if (act === "to-layout") {
    targets = (await (await call("layouts")).json()).filter((x) => x.id !== layout.id);
    transferRow = i; return drawRows();
  }
  const target = targets.find((x) => x.id === $("#target").value);
  const x = await (await call(`layouts/${layout.id}/row`, { row: i, target: target.id, version: layout.version, target_version: target.version, move: act === "row-move-to" })).json();
  transferRow = null; opened(x);
  note("#msg", act === "row-move-to" ? `Строка перенесена в «${target.name}»` : `Строка скопирована в «${target.name}»`);
  return loadLayouts();
}

// --- Excel / CSV ---
async function importFile(file) {
  imported = [];
  $("#importPreview").replaceChildren();
  const form = new FormData(); form.append("file", file);
  try {
    imported = (await (await call("import", form)).json()).rows;
  } catch (e) { $("#importPreview").append(el("p", { className: "err", textContent: e.message })); return; }
  const ready = imported.filter((r) => r.item);
  const bad = imported.filter((r) => r.errors.length);
  $("#importPreview").append(
    el("p", { textContent: `Строк в файле: ${imported.length}, можно добавить: ${ready.length}, с ошибками: ${bad.length}` }),
    ...imported.map((r) => el("div", { className: "line" }, el("span", { className: r.errors.length ? "err" : "",
      textContent: `Строка ${r.line}: ` + (r.item ? [r.item.name, r.item.code, "× " + r.item.copies].filter(Boolean).join(" · ") : "не будет добавлена") + (r.errors.length ? " — " + r.errors.join("; ") : "") }))),
    el("div", { className: "row" }, el("button", { type: "button", textContent: "Добавить к партии", "data-act": "import-add", disabled: !ready.length }),
      el("button", { type: "button", className: "ghost", textContent: "Заменить партию", "data-act": "import-replace", disabled: !ready.length })));
}
function applyImport(replace) {
  if (replace && !confirm("Заменить всю текущую партию строками из файла?")) return;
  const ready = imported.filter((r) => r.item);
  addRows(ready.map((r) => r.item), replace);
  errors = {};
  const from = rows.length - ready.length;
  ready.forEach((r, n) => { if (r.errors.length) errors[from + n] = r.errors; });
  drawRows();
  imported = []; $("#importFile").value = ""; $("#importPreview").replaceChildren(el("p", { textContent: `Добавлено строк: ${ready.length}` }));
}

// --- каталог ---
async function loadShops() {
  if ($("#shop").options.length) return;
  const list = await (await call("catalog")).json();
  $("#shop").replaceChildren(...list.map((s) => el("option", { value: s.id, textContent: `${s.platform === "ozon" ? "Ozon" : "WB"} · ${s.name}` })));
  if (!list.length) note("#catalogMsg", "Магазины не подключены — введите товары вручную или загрузите файл");
}
async function loadCatalog(more, nm) {
  await loadShops();
  if (!$("#shop").value) return;
  if (!more) { found = new Map(); picked = new Map(); }
  const seq = ++catalogSeq;
  const q = new URLSearchParams({ q: $("#catalogQ").value, offset: more ? found.size : 0 });
  if (nm) q.set("nm_id", nm);
  const d = await (await call(`catalog/${$("#shop").value}?${q}`)).json();
  if (seq !== catalogSeq) return;  // ответ на прошлый запрос или другой магазин не показываем
  for (const v of d.items) found.set(v.key, v);
  catalogTotal = d.total;
  drawCatalog();
}
function drawCatalog() {
  $("#catalogList").replaceChildren(...[...found.values()].map((v) => {
    const it = v.item, box = el("input", { type: "checkbox", checked: picked.has(v.key) });
    const count = el("input", { type: "number", min: 1, max: 500, value: picked.get(v.key) || 1, "aria-label": "Копий" });
    const pick = () => { if (box.checked) picked.set(v.key, Number(count.value) || 1); else picked.delete(v.key); };
    box.addEventListener("change", pick);
    count.addEventListener("input", () => { box.checked = true; pick(); });
    return el("div", { className: "line" }, el("label", { className: "check" }, box,
      `${it.vendor_code || it.mp_code} · ${it.name || "без названия"}${it.size ? " · " + it.size : ""} · ${it.code || "штрихкода нет"}`), count);
  }));
  if (!found.size) $("#catalogList").append(el("p", { className: "sub", textContent: "В локальном каталоге этого магазина ничего не найдено" }));
  document.querySelector('[data-act="catalog-more"]').hidden = found.size >= catalogTotal;
}
async function catalogAction(act) {
  if (act === "catalog-more") return loadCatalog(true);
  if (act === "catalog-add") {
    if (!picked.size) throw new Error("Отметьте товары в списке");
    addRows([...picked].map(([k, copies]) => ({ ...found.get(k).item, copies })));
    note("#catalogMsg", `Добавлено строк: ${picked.size}`);
    picked = new Map(); return drawCatalog();
  }
  await loadShops();
  const lines = $("#lookup").value.split("\n").map((x) => x.trim()).filter(Boolean);
  if (!lines.length || !$("#shop").value) throw new Error("Выберите магазин и введите список артикулов");
  if (lines.length > 200) throw new Error("В списке не больше 200 строк");
  const d = await (await call(`catalog/${$("#shop").value}/lookup`, { lines })).json();
  if (d.items.length) addRows(d.items);
  note("#catalogMsg", `Добавлено строк: ${d.items.length}` + (d.missing.length ? `\nНе добавлены (${d.missing.length}):\n` + d.missing.map((m) => `${m.line} — ${m.reason}`).join("\n") : ""), d.missing.length > 0);
}
async function guard(id, fn) {
  try { note(id, ""); await fn(); } catch (e) { note(id, e.message, true); }
}
$("#layoutsBox").addEventListener("toggle", () => { if ($("#layoutsBox").open) guard("#layoutMsg", loadLayouts); });
$("#catalogBox").addEventListener("toggle", () => { if ($("#catalogBox").open && !found.size) guard("#catalogMsg", () => loadCatalog()); });
for (const id of ["#layoutQ", "#layoutKind"]) $(id).addEventListener("input", () => guard("#layoutMsg", loadLayouts));
$("#shop").addEventListener("change", () => guard("#catalogMsg", () => loadCatalog()));
$("#catalogQ").addEventListener("input", () => guard("#catalogMsg", () => loadCatalog()));
$("#importFile").addEventListener("change", (e) => { if (e.target.files[0]) importFile(e.target.files[0]); });
$("#lookupFile").addEventListener("change", async (e) => {
  const f = e.target.files[0]; if (!f) return;
  if (f.size > 100000) return note("#catalogMsg", "Файл списка больше 100 КБ", true);
  $("#lookup").value = await f.text();
});

document.addEventListener("click", (e) => {
  const b = e.target.closest("button"); if (!b) return;
  if (b.dataset.tab) return selectTab(b.dataset.tab);
  const act = b.dataset.act, i = Number(b.dataset.i);
  if (!act) return;
  if (act === "save" || act === "save-new" || act.startsWith("layout-")) return guard("#layoutMsg", () => layoutAction(act, b));
  if (act === "to-layout" || act.endsWith("-to")) return guard("#msg", () => transferAction(act, i));
  if (act === "template" || act === "export") return guard("#msg", async () => {
    const r = await call(act, act === "export" ? payload() : undefined);
    download(await r.blob(), act === "export" ? "labels.xlsx" : "labels-template.xlsx");
  });
  if (act === "import-add" || act === "import-replace") return guard("#msg", () => applyImport(act === "import-replace"));
  if (act === "lookup" || act.startsWith("catalog-")) return guard("#catalogMsg", () => catalogAction(act));
  const copy = (it) => ({ ...it, pictograms: [...it.pictograms] });
  if (act === "qr") return makeQr();
  if (act === "preview" || act === "pdf" || act === "print" || act === "zip") { page = 1; return run(act); }
  if (act === "row-preview" || act === "row-pdf" || act === "row-print") { page = 1; return run(act.slice(4), i); }
  if (act === "prev" || act === "next") { page = Math.min(pages, Math.max(1, page + (act === "next" ? 1 : -1))); return run("preview"); }
  if (act.startsWith("design-")) return guard("#msg", () => designAction(act));
  if (act === "pick-pdf") return guard("#pickMsg", pickPdf);
  if (act === "add") rows.push(blank());
  if (act === "add-box") rows.push(blank("box"));
  if (act === "add-care") rows.push(blank("care"));
  if (act === "dup-last") rows.push(copy(rows[rows.length - 1]));
  if (act === "copy") rows.splice(i + 1, 0, copy(rows[i]));
  if (act === "up" && i > 0) rows.splice(i - 1, 2, rows[i], rows[i - 1]);
  if (act === "down" && i < rows.length - 1) rows.splice(i, 2, rows[i + 1], rows[i]);
  if (act === "remove" && confirm("Удалить строку?")) { rows.splice(i, 1); if (!rows.length) rows = [blank()]; }
  if (act === "clear" && confirm("Очистить всю партию?")) rows = [blank()];
  errors = {}; transferRow = null; edited(); drawRows();
});
function pickForm() {
  const f = $("#pickFile").files[0];
  if (!f) throw new Error("Выберите файл");
  const body = new FormData(); body.append("file", f);
  return body;
}
async function pickCheck() {
  const seq = ++pickSeq;  // ответ по прежнему файлу не должен открыть кнопку для нового
  $("#pickPdf").disabled = true; $("#pickList").replaceChildren();
  if (!$("#pickFile").files.length) return;
  const d = await (await call("picklist/check", pickForm())).json();
  if (seq !== pickSeq) return;
  const lines = d.errors.length
    ? d.errors.slice(0, 50).map((r) => `Строка ${r.line}: ${r.errors.join("; ")}`)
    : d.items.map((i) => [i.vendor_code || i.code, i.name, i.color, i.size].filter(Boolean).join(" · ") + ` — ${i.quantity} шт.`);
  $("#pickList").replaceChildren(...lines.map((t) => el("div", { className: "line", textContent: t })));
  $("#pickPdf").disabled = !!d.errors.length;
  note("#pickMsg", d.errors.length ? `Ошибок в строках: ${d.errors.length}. Исправьте файл и выберите его снова.`
    : `Позиций: ${d.items.length}, заказов: ${d.orders}, штук: ${d.units}`, !!d.errors.length);
}
async function pickPdf() {
  const url = URL.createObjectURL(await (await call("picklist/pdf", pickForm())).blob());
  el("a", { href: url, download: "picklist.pdf" }).click();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}
$("#pickFile").addEventListener("change", () => guard("#pickMsg", pickCheck));
$("#designDetails").addEventListener("toggle", drawDesign);
$("#rows").addEventListener("input", () => drawDesign());
window.addEventListener("resize", drawDesign);
window.addEventListener("beforeunload", (e) => { if (dirty && rows.some((r) => r.code || r.name)) e.preventDefault(); });

(async () => {
  if (!token) { $("#login").hidden = false; return; }
  try { ({ pictograms, editor, picklist } = await (await call("options")).json()); } catch (e) { $("#login").hidden = false; return; }
  rows = [blank()]; drawSettings(); drawRows(); $("#app").hidden = false;
  $("#designNew").replaceChildren(...BLOCKS.map(([v, t]) => el("option", { value: v, textContent: t })));
  drawDesign();
  $("#pickBox").hidden = !picklist;
  const query = new URLSearchParams(location.search);  // переход из карточки товара
  if (query.get("shop") && query.get("nm")) guard("#catalogMsg", async () => {
    await loadShops();
    $("#shop").value = query.get("shop");
    if ($("#shop").value !== query.get("shop")) throw new Error("Магазин не найден");
    await loadCatalog(false, query.get("nm"));
    for (const k of found.keys()) picked.set(k, 1);
    drawCatalog(); $("#catalogBox").open = true;
  });
})();
