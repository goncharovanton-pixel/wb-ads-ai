"""Штрихкоды: строгая проверка значения и раскладка штрихов в «модулях» (самый узкий штрих = 1).

Коды не придумываются и не дописываются: значение печатается ровно так, как его ввели."""
import re
from functools import lru_cache

from reportlab.graphics.barcode import code128, code39

SYMBOLOGIES = {"ean13": "EAN-13", "code128": "Code 128", "code39": "Code 39"}
QUIET = {"ean13": (11, 7), "code128": (10, 10), "code39": (10, 10)}  # белые поля слева и справа, в модулях
MAX_LEN = {"code128": 48, "code39": 32}
CODE39_CHARS = re.compile(r"^[0-9A-Z\-. $/+%]+$")

_L = ("0001101", "0011001", "0010011", "0111101", "0100011", "0110001", "0101111", "0111011", "0110111", "0001011")
_R = tuple("".join("1" if c == "0" else "0" for c in s) for s in _L)
_G = tuple(s[::-1] for s in _R)
_PARITY = ("LLLLLL", "LLGLGG", "LLGGLG", "LLGGGL", "LGLLGG", "LGGLLG", "LGGGLL", "LGLGLG", "LGLGGL", "LGGLGL")


def ean13_check(first12: str) -> str:
    return str((10 - sum(int(d) * (3 if i % 2 else 1) for i, d in enumerate(first12)) % 10) % 10)


def validate(symbology: str, value: str) -> str:
    """Пустая строка — значение годится, иначе текст ошибки для пользователя."""
    if symbology not in SYMBOLOGIES:
        return "Неизвестный вид штрихкода"
    if not value:
        return "Не указан код"
    if symbology == "ean13":
        if not re.fullmatch(r"[0-9]+", value):
            return "EAN-13: только цифры"
        if len(value) != 13:
            return f"EAN-13: нужно ровно 13 цифр, введено {len(value)}"
        if ean13_check(value[:12]) != value[12]:
            return "EAN-13: неверная контрольная цифра — проверьте код"
        return ""
    if len(value) > MAX_LEN[symbology]:
        return f"{SYMBOLOGIES[symbology]}: не длиннее {MAX_LEN[symbology]} символов"
    if value != value.strip():
        return "Уберите пробелы в начале и конце кода"
    if symbology == "code128" and not all(32 <= ord(c) <= 126 for c in value):
        return "Code 128: только латиница, цифры и знаки ASCII"
    if symbology == "code39" and not CODE39_CHARS.match(value):
        return "Code 39: только цифры, заглавные латинские буквы, пробел и - . $ / + %"
    return ""


def _ean13_bars(value: str) -> list:
    left = "".join((_L if p == "L" else _G)[int(d)] for d, p in zip(value[1:7], _PARITY[int(value[0])]))
    bits = "101" + left + "01010" + "".join(_R[int(d)] for d in value[7:]) + "101"
    return [(m.start(), len(m.group())) for m in re.finditer("1+", bits)]


class _Recorder:
    """Подставной холст: reportlab рисует штрихи, а мы запоминаем их координаты."""

    def __init__(self):
        self.bars = []

    def rect(self, x, y, w, h, **kw):
        self.bars.append((x, w))

    def __getattr__(self, name):
        return lambda *a, **k: None


@lru_cache(maxsize=2048)
def bars(symbology: str, value: str) -> tuple:
    """(штрихи [(начало, ширина)] в модулях, ширина кода без белых полей в модулях)."""
    if symbology == "ean13":
        return tuple(_ean13_bars(value)), 95
    if symbology == "code128":
        widget = code128.Code128(value, barWidth=1, barHeight=1, quiet=0, humanReadable=0)
    else:
        widget = code39.Standard39(value, barWidth=1, barHeight=1, quiet=0, humanReadable=0, checksum=0, ratio=3.0, gap=1)
    rec = _Recorder()
    widget.canv = rec
    widget.draw()
    found = sorted(rec.bars)
    start = found[0][0]
    out = tuple((round(x - start), round(w)) for x, w in found if w > 0)
    return out, out[-1][0] + out[-1][1]
