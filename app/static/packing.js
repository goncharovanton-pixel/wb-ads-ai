// Упаковочные листы (agents-hq#319): отдельный блок на /labels, выключен, пока сервер не разрешит
"use strict";
(() => {
  const box = document.querySelector("#packBox"), msg = document.querySelector("#packMsg");
  let token = ""; try { token = localStorage.getItem("wbads_token") || ""; } catch (e) {}
  if (!token) return;
  const headers = { Authorization: "Bearer " + token };
  const note = (text, bad) => { msg.textContent = text; msg.className = bad ? "err" : ""; };

  fetch("/api/labels/packing", { headers }).then((r) => r.ok ? r.json() : {}).then((d) => { box.hidden = !d.enabled; }, () => {});

  document.querySelector("#packForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const button = e.target.querySelector("button");
    const body = new FormData(e.target);
    if (!e.target.elements.file.files.length) body.delete("file");  // пустое поле файла — лист без состава
    button.disabled = true; note("");
    try {
      const r = await fetch("/api/labels/packing/pdf", { method: "POST", headers, body });
      if (!r.ok) {
        const d = await r.json().catch(() => ({}));
        const rows = (d.errors || []).map((x) => (x.line ? `Строка ${x.line}: ` : "") + x.errors.join("; "));
        return note([typeof d.detail === "string" ? d.detail : "Не получилось, повторите", ...rows].join("\n"), true);
      }
      const url = URL.createObjectURL(await r.blob());
      Object.assign(document.createElement("a"), { href: url, download: "packing-list.pdf" }).click();
      setTimeout(() => URL.revokeObjectURL(url), 60000);
      note("Листы готовы: проверьте PDF перед печатью.");
    } catch (err) {
      note("Нет связи с сервером, повторите", true);
    } finally {
      button.disabled = false;
    }
  });
})();
