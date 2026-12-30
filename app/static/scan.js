/* Проверка сборки FBS сканером. Значения из файла попадают в страницу только через textContent.
   Правило: товар засчитывается лишь в явно выбранный заказ; после любой ошибки выбор сбрасывается. */
const $ = (s) => document.querySelector(s);
let token = ""; try { token = localStorage.getItem("wbads_token") || ""; } catch (e) {}
let key = "", state = null, current = null;  // state: {fp, name, orders, history}

function el(tag, props = {}, ...kids) {
  const n = Object.assign(document.createElement(tag), props);
  n.append(...kids);
  return n;
}
async function call(path, body) {
  const r = await fetch("/api/labels/" + path, { method: body ? "POST" : "GET", headers: { Authorization: "Bearer " + token }, body });
  if (r.status === 401) { $("#app").hidden = true; $("#login").hidden = false; throw new Error("Войдите заново"); }
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : "Не получилось, повторите");
  return d;
}

function load() {
  try { state = JSON.parse(localStorage.getItem(key)); } catch (e) { state = null; }
  if (!state || !Array.isArray(state.orders) || !Array.isArray(state.history)) state = null;
}
function save() {
  try { state ? localStorage.setItem(key, JSON.stringify(state)) : localStorage.removeItem(key); }
  catch (e) { say("bad", "Браузер не сохраняет отметки: не закрывайте страницу до конца сборки"); }
}
const need = (o) => o.lines.reduce((s, x) => s + x.quantity, 0);
const got = (o) => o.lines.reduce((s, x) => s + x.got, 0);
const title = (x) => [x.vendor_code, x.name, x.color, x.size].filter(Boolean).join(" · ") || x.code;
const find = (number) => state.orders.find((o) => o.order === number);

function say(kind, text) { const r = $("#result"); r.className = kind; r.textContent = text; }

function scan(value) {
  const order = state.orders.find((o) => o.order === value || (o.sticker && o.sticker === value));
  if (order) {
    if (got(order) === need(order)) { current = null; return say("bad", `Заказ ${order.order} уже собран`); }
    current = order.order;
    return say("ok", `Заказ ${order.order}: сканируйте товар`);
  }
  const chosen = current && find(current);
  const known = state.orders.some((o) => o.lines.some((x) => x.code === value));
  current = null;
  if (!known) return say("bad", `Код ${value} не из этой поставки. Отсканируйте заказ заново`);
  if (!chosen) return say("bad", "Сначала отсканируйте стикер или номер заказа");
  const i = chosen.lines.findIndex((x) => x.code === value), line = chosen.lines[i];
  if (!line) return say("bad", `Не тот товар для заказа ${chosen.order}. Отсканируйте заказ заново`);
  if (line.got >= line.quantity) return say("bad", `Этот товар в заказе ${chosen.order} уже отсканирован. Отсканируйте заказ заново`);
  line.got++;
  state.history.push([chosen.order, i]);
  const done = got(chosen) === need(chosen);
  if (!done) current = chosen.order;
  say("ok", done ? `Заказ ${chosen.order} собран` : `Заказ ${chosen.order}: ещё ${need(chosen) - got(chosen)} шт.`);
  save();
}

function draw() {
  $("#work").hidden = !state;
  if (!state) return;
  const units = state.orders.reduce((s, o) => s + need(o), 0), done = state.orders.reduce((s, o) => s + got(o), 0);
  const ready = state.orders.filter((o) => got(o) === need(o)).length;
  $("#count").textContent = `Заказов ${ready} из ${state.orders.length} · штук ${done} из ${units} · осталось ${units - done}`;
  $("#undo").disabled = !state.history.length;
  const rank = (o) => (o.order === current ? 0 : got(o) === need(o) ? 2 : 1);
  $("#orders").replaceChildren(...[...state.orders].sort((a, b) => rank(a) - rank(b)).map((o) => el("div",
    { className: "order" + (rank(o) === 2 ? " done" : rank(o) === 0 ? " current" : "") },
    el("b", { textContent: `${rank(o) === 2 ? "✓ " : ""}Заказ ${o.order}` + (o.sticker ? ` · стикер ${o.sticker}` : "") }),
    ...o.lines.map((x) => el("div", { textContent: `${title(x)} — ${x.got} из ${x.quantity}` })))));
}
const focus = () => { if (state) $("#scan").focus(); };

async function open(file) {
  const msg = $("#fileMsg");
  const form = new FormData(); form.append("file", file);
  msg.replaceChildren("Читаю файл…");
  const data = await call("scan", form);
  if (data.errors.length) {
    return msg.replaceChildren(el("p", { className: "err", textContent: "Файл не принят, исправьте строки:" }),
      ...data.errors.slice(0, 30).map((e) => el("div", { className: "err", textContent: `Строка ${e.line}: ${e.errors.join("; ")}` })));
  }
  const fp = JSON.stringify(data.orders);  // то же содержимое поставки — отметки остаются
  load();
  msg.replaceChildren();
  if (state && state.fp === fp) say("ok", "Эта поставка уже открыта: отметки сохранены");
  else {
    if (state && state.history.length && !confirm("Заменить открытую поставку? Её отметки будут удалены.")) return;
    state = { fp, name: file.name, history: [], orders: data.orders.map((o) => ({ ...o, lines: o.lines.map((x) => ({ ...x, got: 0 })) })) };
    say("ok", "Поставка загружена: сканируйте заказ");
    save();
  }
  current = null;
}

$("#file").addEventListener("change", (e) => {
  const file = e.target.files[0];
  e.target.value = "";
  if (file) open(file).catch((err) => $("#fileMsg").replaceChildren(el("p", { className: "err", textContent: err.message }))).then(() => { draw(); focus(); });
});
$("#scan").addEventListener("keydown", (e) => {
  if (e.key !== "Enter" && !(e.key === "Tab" && e.target.value)) return;  // сканеры завершают Enter или Tab
  e.preventDefault();
  const value = e.target.value.trim();
  e.target.value = "";
  load();  // вторая вкладка могла отметить раньше
  if (value && state) scan(value);
  draw();
});
document.addEventListener("click", (e) => {
  const act = e.target.dataset && e.target.dataset.act;
  if (!act) return;
  load();
  if (!state) return draw();
  if (act === "undo" && state.history.length) {
    const [number, i] = state.history.pop();
    find(number).lines[i].got--;
    say("ok", `Отметка по заказу ${number} отменена`);
  } else if (act === "reset" && confirm("Снять все отметки этой поставки?")) {
    state.history = [];
    state.orders.forEach((o) => o.lines.forEach((x) => { x.got = 0; }));
    say("ok", "Отметки сняты");
  } else if (act === "forget" && confirm("Удалить поставку и отметки из этого браузера?")) {
    state = null;
  }
  current = null;
  save(); draw(); focus();
});
window.addEventListener("storage", (e) => { if (e.key === key) { load(); current = null; say("", ""); draw(); } });

call("options").then((o) => {
  if (!o.scan) { $("#off").hidden = false; return; }
  key = "wbads_scan:" + o.me;
  $("#app").hidden = false;
  load(); draw(); focus();
}).catch(() => { $("#login").hidden = false; });
