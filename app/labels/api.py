"""API «Этикетки»: проверка, предпросмотр, PDF, ZIP и QR.

Генерация локальная: PDF, QR и импорт ничего не сохраняют (сохраняются только макеты, см. store.py),
ничего не пишется в журналы и никуда не отправляется; содержимое QR не открывается. Доступ — любому вошедшему пользователю."""
import asyncio
import io
import re
import threading
import zipfile

import pypdfium2
import segno
from fastapi import APIRouter, Depends, File, UploadFile
from fastapi.responses import JSONResponse, Response

from .. import config
from ..auth import Principal
from ..main import auth
from . import files, layout, picklist, symbols
from .schema import MAX_COPIES, MAX_LABELS, MAX_ROWS, Batch, QrIn

router = APIRouter(prefix="/api/labels")
# PDFium не потокобезопасен, а большие партии не должны считаться все разом
_LOCK = threading.Lock()
MAX_PREVIEW_PX = 1600
NO_STORE = {"Cache-Control": "no-store"}


async def _work(fn, *args):
    def locked():
        with _LOCK:
            return fn(*args)
    try:
        return await asyncio.to_thread(locked)
    except layout.LayoutError as e:
        general = [x for r in e.rows if r["row"] < 0 for x in r["errors"]]
        return JSONResponse({"detail": "; ".join(general) or "Исправьте ошибки в строках",
                             "rows": [r for r in e.rows if r["row"] >= 0]}, status_code=422)


def _file(data: bytes, media: str, name: str) -> Response:
    return Response(data, media_type=media,
                    headers={**NO_STORE, "Content-Disposition": f'attachment; filename="{name}"'})


EDITOR_OFF = "Свой дизайн выключен на этом сервере: уберите его или попросите включить LABEL_EDITOR"


async def _batch(fn, b: Batch):
    if b.settings.design and not config.settings.label_editor:
        return JSONResponse({"detail": EDITOR_OFF, "rows": []}, status_code=422)
    return await _work(fn, b)


def _summary(b: Batch) -> dict:
    labels = layout.plan(b.items, b.settings, b.row)
    pw, ph, cols, rows = layout.page_grid(b.settings)
    return {"labels": len(labels), "pages": layout.pages(labels, b.settings), "per_page": cols * rows,
            "page_mm": [pw, ph], "font_min": min(p["size"] for _, p in labels)}


def _pdf(b: Batch) -> Response:
    return _file(layout.render(layout.plan(b.items, b.settings, b.row), b.settings), "application/pdf", "labels.pdf")


def _preview(b: Batch) -> Response:
    """Одна страница настоящего PDF картинкой — что на экране, то и в файле."""
    labels = layout.plan(b.items, b.settings, b.row)
    _, _, cols, rows = layout.page_grid(b.settings)
    per_page = cols * rows
    page = min(b.page, layout.pages(labels, b.settings))
    pdf = layout.render(labels[(page - 1) * per_page:page * per_page], b.settings)
    doc = pypdfium2.PdfDocument(pdf)
    try:
        sheet = doc[0]
        scale = min(300 / 72, MAX_PREVIEW_PX / max(sheet.get_size()))
        image = sheet.render(scale=scale).to_pil()
    finally:
        doc.close()
    out = io.BytesIO()
    image.save(out, "PNG")
    return Response(out.getvalue(), media_type="image/png", headers=NO_STORE)


def safe_name(text: str) -> str:
    """Имя файла внутри архива: без путей и служебных символов."""
    return re.sub(r"[^0-9A-Za-zА-Яа-яЁё_-]+", "_", text).strip("_")[:40] or "label"


def _zip(b: Batch) -> Response:
    labels = layout.plan(b.items, b.settings, b.row)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for row in dict.fromkeys(i for i, _ in labels):
            item = b.items[row]
            z.writestr(f"{row + 1:03d}_{safe_name(item.vendor_code or item.code or item.name)}.pdf",
                       layout.render([x for x in labels if x[0] == row], b.settings))
    return _file(out.getvalue(), "application/zip", "labels.zip")


XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@router.get("/template")
async def template(user: Principal = Depends(auth)):
    return _file(await asyncio.to_thread(files.workbook, []), XLSX, "labels-template.xlsx")


@router.post("/export")
async def export(body: Batch, user: Principal = Depends(auth)):
    return _file(await asyncio.to_thread(files.workbook, [i.model_dump() for i in body.items]), XLSX, "labels.xlsx")


@router.post("/import")
async def import_file(file: UploadFile = File(...), user: Principal = Depends(auth)):
    content = await file.read(files.MAX_FILE + 1)

    def work():
        with _LOCK:  # разбор по одному: несколько больших файлов не съедят память разом
            return files.parse(content, file.filename or "")
    try:
        return {"rows": await asyncio.to_thread(work)}
    except files.ImportFault as e:
        return JSONResponse({"detail": str(e)}, status_code=422, headers=NO_STORE)


@router.get("/options")
async def options(user: Principal = Depends(auth)):
    return {"pictograms": symbols.PICTOGRAMS, "max_rows": MAX_ROWS, "max_copies": MAX_COPIES, "max_labels": MAX_LABELS,
            "editor": config.settings.label_editor, "picklist": config.settings.label_picklist}


@router.post("/check")
async def check(body: Batch, user: Principal = Depends(auth)):
    return await _batch(_summary, body)


@router.post("/pdf")
async def pdf(body: Batch, user: Principal = Depends(auth)):
    return await _batch(_pdf, body)


@router.post("/preview")
async def preview(body: Batch, user: Principal = Depends(auth)):
    return await _batch(_preview, body)


@router.post("/zip")
async def archive(body: Batch, user: Principal = Depends(auth)):
    return await _batch(_zip, body)


def _qr(q: QrIn) -> Response:
    try:
        code = segno.make(q.text, error="m", micro=False)
    except segno.DataOverflowError:
        return JSONResponse({"detail": "Слишком длинный текст для QR-кода"}, status_code=422)
    side = code.symbol_size(scale=1, border=4)[0]
    scale = max(1, q.size // side)
    out = io.BytesIO()
    if q.format == "svg":
        code.save(out, kind="svg", scale=scale, border=4, dark="black", light="white")
        return _file(out.getvalue(), "image/svg+xml", "qr.svg")
    code.save(out, kind="png", scale=scale, border=4, dark="black", light="white")
    if q.format == "jpeg":
        from PIL import Image
        jpeg = io.BytesIO()
        Image.open(io.BytesIO(out.getvalue())).convert("L").save(jpeg, "JPEG", quality=95)
        return _file(jpeg.getvalue(), "image/jpeg", "qr.jpg")
    return _file(out.getvalue(), "image/png", "qr.png")


@router.post("/qr")
async def qr(body: QrIn, user: Principal = Depends(auth)):
    return await _work(_qr, body)


PICKLIST_OFF = "Лист подбора выключен на этом сервере: попросите включить LABEL_PICKLIST"


async def _picklist(file: UploadFile, done):
    if not config.settings.label_picklist:
        return JSONResponse({"detail": PICKLIST_OFF}, status_code=404)
    content = await file.read(files.MAX_FILE + 1)

    def work():
        with _LOCK:
            return done(picklist.parse(content, file.filename or ""))
    try:
        return await asyncio.to_thread(work)
    except files.ImportFault as e:
        return JSONResponse({"detail": str(e)}, status_code=422, headers=NO_STORE)


@router.post("/picklist/check")
async def picklist_check(file: UploadFile = File(...), user: Principal = Depends(auth)):
    return await _picklist(file, lambda data: JSONResponse(data, headers=NO_STORE))


def _picklist_pdf(data: dict) -> Response:
    if data["errors"]:  # лист без части строк приведёт к недособранному заказу
        return JSONResponse({"detail": "Исправьте строки файла — неполный лист не строится",
                             "errors": data["errors"]}, status_code=422, headers=NO_STORE)
    return _file(picklist.render(data), "application/pdf", "picklist.pdf")


@router.post("/picklist/pdf")
async def picklist_pdf(file: UploadFile = File(...), user: Principal = Depends(auth)):
    return await _picklist(file, _picklist_pdf)
