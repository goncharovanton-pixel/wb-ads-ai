"""Простые знаки, нарисованные своим кодом (линии и круги), без чужих картинок и шрифтов.

Это памятки для покупателя, а не подтверждение соответствия каким-либо требованиям."""

PICTOGRAMS = {
    "keep_dry": "Беречь от влаги", "fragile": "Хрупкое", "this_way_up": "Верх", "recycle": "Переработка",
    "no_heat": "Беречь от нагрева", "wash": "Стирка разрешена", "no_wash": "Не стирать",
    "no_bleach": "Не отбеливать", "iron": "Гладить разрешено", "no_iron": "Не гладить",
}


def _lines(c, pts):
    for x1, y1, x2, y2 in pts:
        c.line(x1, y1, x2, y2)


def _poly(c, pts, close=True):
    p = c.beginPath()
    p.moveTo(*pts[0])
    for xy in pts[1:]:
        p.lineTo(*xy)
    if close:
        p.close()
    c.drawPath(p, stroke=1, fill=0)


def _cross(c):
    _lines(c, [(1, 1, 9, 9), (1, 9, 9, 1)])


def _tub(c):
    _poly(c, [(1, 8), (2.5, 1.5), (7.5, 1.5), (9, 8)], close=False)
    _poly(c, [(1, 6.5), (3, 7.5), (5, 6.5), (7, 7.5), (9, 6.5)], close=False)


def _iron(c):
    _poly(c, [(1, 2), (9.5, 2), (9, 6.5), (4, 6.5)])
    _lines(c, [(4.5, 6.5, 4.5, 8.5), (4.5, 8.5, 8.5, 8.5)])


def _draw(c, name):
    if name == "keep_dry":
        c.arc(1, 3, 9, 9.5, 0, 180)
        _lines(c, [(1, 6.25, 9, 6.25), (5, 6.25, 5, 2), (3, 9.8, 2.6, 9), (7, 9.8, 7.4, 9)])
        c.arc(3.5, 1, 5, 3, 180, 180)
    elif name == "fragile":
        _poly(c, [(2.5, 9.5), (7.5, 9.5), (6.8, 6), (5, 5), (3.2, 6)])
        _lines(c, [(5, 5, 5, 1.5), (3, 1.5, 7, 1.5)])
    elif name == "this_way_up":
        for x in (3, 7):
            _lines(c, [(x, 2.5, x, 9), (x, 9, x - 1.5, 7), (x, 9, x + 1.5, 7)])
        c.line(1, 1, 9, 1)
    elif name == "recycle":
        _poly(c, [(5, 9), (9, 2), (1, 2)])
        for x, y, dx, dy in ((7, 5.5, 1, 1), (5, 2, -1.2, .8), (3, 5.5, .2, -1.4)):
            _lines(c, [(x, y, x + dx, y), (x, y, x, y + dy)])
    elif name == "no_heat":
        c.circle(5, 5, 2)
        _lines(c, [(5, 8, 5, 9.5), (5, 2, 5, .5), (8, 5, 9.5, 5), (2, 5, .5, 5), (1.5, 1.5, 8.5, 8.5)])
    elif name in ("wash", "no_wash"):
        _tub(c)
        if name == "no_wash":
            _cross(c)
    elif name == "no_bleach":
        _poly(c, [(5, 9), (9, 1.5), (1, 1.5)])
        _cross(c)
    elif name in ("iron", "no_iron"):
        _iron(c)
        if name == "no_iron":
            _cross(c)


def draw(c, name: str, x: float, y: float, size: float):
    """Знак в квадрате size×size (пункты), левый нижний угол — (x, y)."""
    c.saveState()
    c.translate(x, y)
    c.scale(size / 10, size / 10)
    c.setLineWidth(0.6)
    _draw(c, name)
    c.restoreState()
