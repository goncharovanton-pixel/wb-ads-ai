"""Лист А4 с наклейками (PDF пользователя) → PDF под термопринтер, по одной наклейке на страницу.

Содержимое переносится векторно, без растрирования и перерисовки: коды и тексты остаются теми же.
Сетку листа задаёт пользователь. Пропорции не меняются. Файл — недоверенные данные: размеры ограничены,
ничего не сохраняется. Что перенести без потерь нельзя (пароль, поворот, пометки поверх листа) — отклоняется."""
import io

import pypdfium2
import pypdfium2.raw as raw

MAX_FILE = 5 * 1024 * 1024
MAX_PAGES = 50
MAX_OUT = 500
MIN_SCALE = 0.7  # сильнее уменьшать нельзя: при половинном масштабе штрихкод уже не читается на 203 dpi
MM = 72 / 25.4
PROBE_PX_PER_MM = 2  # для поиска пустых ячеек


class A4Fault(Exception):
    pass


def _open(content: bytes):
    if len(content) > MAX_FILE:
        raise A4Fault(f"Файл больше {MAX_FILE // 1024 // 1024} МБ")
    if not content.startswith(b"%PDF-"):
        raise A4Fault("Это не PDF")
    try:
        doc = pypdfium2.PdfDocument(content)
        count = len(doc)
    except pypdfium2.PdfiumError:
        raise A4Fault("PDF не открывается: он повреждён или закрыт паролем") from None
    if not 1 <= count <= MAX_PAGES:
        doc.close()
        raise A4Fault(f"Страниц должно быть от 1 до {MAX_PAGES}")
    return doc


def _cells(width: float, height: float, cols: int, rows: int, margin_x: float, margin_y: float, gap_x: float, gap_y: float):
    """Ячейки листа слева направо, сверху вниз: (левый, нижний, правый, верхний) в пунктах."""
    w = (width - 2 * margin_x * MM - (cols - 1) * gap_x * MM) / cols
    h = (height - 2 * margin_y * MM - (rows - 1) * gap_y * MM) / rows
    if w < 10 * MM or h < 10 * MM:
        raise A4Fault("Ячейка меньше 10 мм: проверьте сетку и поля")
    for r in range(rows):
        top = height - margin_y * MM - r * (h + gap_y * MM)
        for c in range(cols):
            left = margin_x * MM + c * (w + gap_x * MM)
            yield left, top - h, left + w, top


def _blank(image, box, height: float, k: float) -> bool:
    left, bottom, right, top = box
    part = image.crop((int(left * k), int((height - top) * k), int(right * k), int((height - bottom) * k)))
    return part.getextrema()[0] >= 250  # всё белое


def convert(content: bytes, cols: int, rows: int, width_mm: float, height_mm: float,
            margin_x: float = 0, margin_y: float = 0, gap_x: float = 0, gap_y: float = 0) -> tuple[bytes, dict]:
    src = _open(content)
    out = pypdfium2.PdfDocument.new()
    pw, ph = width_mm * MM, height_mm * MM
    made, skipped, smallest = 0, 0, None
    try:
        for index in range(len(src)):
            page = src[index]
            if page.get_rotation():
                raise A4Fault(f"Страница {index + 1} повёрнута — сохраните PDF без поворота")
            if raw.FPDFPage_GetAnnotCount(page):
                raise A4Fault(f"На странице {index + 1} есть пометки или поля формы: они бы потерялись. Распечатайте в PDF заново")
            x0, y0, x1, y1 = page.get_cropbox()
            width, height = x1 - x0, y1 - y0
            if not (0 < width <= 1000 * MM and 0 < height <= 1000 * MM):
                raise A4Fault(f"Страница {index + 1}: недопустимый размер")
            k = PROBE_PX_PER_MM / MM
            image = page.render(scale=k).to_pil().convert("L")
            for box in _cells(width, height, cols, rows, margin_x, margin_y, gap_x, gap_y):
                if _blank(image, box, height, k):
                    skipped += 1
                    continue
                if made >= MAX_OUT:
                    raise A4Fault(f"Не больше {MAX_OUT} наклеек за раз")
                left, bottom, right, top = box
                scale = min(pw / (right - left), ph / (top - bottom))
                if scale < MIN_SCALE:
                    raise A4Fault("Этикетка слишком мала для ячейки листа: выберите размер больше")
                # копия страницы, обрезанная по ячейке: соседние наклейки не выйдут за её границы
                cut = pypdfium2.PdfDocument.new()
                cut.import_pages(src, [index])
                piece = cut[0]
                area = (x0 + left, y0 + bottom, x0 + right, y0 + top)
                piece.set_mediabox(*area)
                piece.set_cropbox(*area)
                piece.close()
                form = cut.page_as_xobject(0, out).as_pageobject()
                # начало координат формы — уже левый нижний угол ячейки: это делает сам PDFium
                form.set_matrix(pypdfium2.PdfMatrix()
                                .scale(scale, scale)
                                .translate((pw - (right - left) * scale) / 2, (ph - (top - bottom) * scale) / 2))
                sheet = out.new_page(pw, ph)
                sheet.insert_obj(form)
                sheet.gen_content()
                sheet.close()
                cut.close()
                made += 1
                smallest = scale if smallest is None else min(smallest, scale)
            page.close()
        if not made:
            raise A4Fault("Все ячейки пустые: проверьте сетку и поля")
        buf = io.BytesIO()
        out.save(buf)
        return buf.getvalue(), {"labels": made, "empty": skipped, "scale": round(smallest, 3)}
    finally:
        out.close()
        src.close()
