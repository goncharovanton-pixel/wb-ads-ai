"""Что принимает сервис этикеток. Все размеры — в миллиметрах, шрифт — в пунктах."""
from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

MAX_ROWS = 200
MAX_COPIES = 500
MAX_LABELS = 1000
MAX_ELEMENTS = 30


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Item(Strict):
    kind: Literal["product", "box", "care"] = "product"
    symbology: Literal["ean13", "code128", "code39"] = "ean13"
    code: str = Field(default="", max_length=64)
    name: str = Field(default="", max_length=250)
    vendor_code: str = Field(default="", max_length=100)
    mp_code: str = Field(default="", max_length=100)
    color: str = Field(default="", max_length=100)
    size: str = Field(default="", max_length=60)
    brand: str = Field(default="", max_length=100)
    country: str = Field(default="", max_length=100)
    composition: str = Field(default="", max_length=600)
    made_on: str = Field(default="", max_length=40)
    best_before: str = Field(default="", max_length=40)
    extra: str = Field(default="", max_length=600)
    certificate: str = Field(default="", max_length=200)
    eac: bool = False  # только по явной отметке пользователя
    pictograms: List[str] = Field(default_factory=list, max_length=8)
    box_number: str = Field(default="", max_length=40)
    quantity: str = Field(default="", max_length=20)
    copies: int = Field(default=1, ge=1, le=MAX_COPIES)
    source: str = Field(default="", max_length=250)  # откуда строка (магазин); не печатается


class Box(Strict):
    top: float = Field(default=2, ge=0, le=50)
    right: float = Field(default=2, ge=0, le=50)
    bottom: float = Field(default=2, ge=0, le=50)
    left: float = Field(default=2, ge=0, le=50)


class Element(Strict):
    """Блок своего дизайна. x, y — левый верхний угол от левого верхнего угла этикетки, мм."""
    type: Literal["field", "text", "barcode", "marks"]
    field: Literal["name", "vendor_code", "mp_code", "color", "size", "brand", "country", "composition", "made_on",
                   "best_before", "certificate", "extra", "box_number", "quantity", "seller"] = "name"
    text: str = Field(default="", max_length=200)  # свой постоянный текст
    caption: str = Field(default="", max_length=40)  # подпись перед значением
    x: float = Field(default=0, ge=0, le=297)
    y: float = Field(default=0, ge=0, le=297)
    w: float = Field(ge=2, le=297)
    h: float = Field(ge=2, le=297)
    font_size: float = Field(default=8, ge=5, le=24)
    bold: bool = False
    align: Literal["left", "center", "right"] = "left"


class Design(Strict):
    elements: List[Element] = Field(min_length=1, max_length=MAX_ELEMENTS)

    @field_validator("elements")
    @classmethod
    def one_of_each(cls, v):
        for kind, name in (("barcode", "Штрихкод"), ("marks", "Блок знаков")):
            if sum(e.type == kind for e in v) > 1:
                raise ValueError(f"{name} — не больше одного")
        return v


class Settings(Strict):
    mode: Literal["thermal", "a4"] = "thermal"
    width: float = Field(default=58, ge=20, le=210)
    height: float = Field(default=40, ge=20, le=297)
    orientation: Literal["portrait", "landscape"] = "portrait"  # A4: лист; термо: «landscape» меняет стороны местами
    margins: Box = Field(default_factory=Box)  # поля внутри этикетки
    page_margins: Box = Field(default_factory=lambda: Box(top=8, right=8, bottom=8, left=8))
    gap_x: float = Field(default=2, ge=0, le=30)
    gap_y: float = Field(default=2, ge=0, le=30)
    cut_lines: bool = True
    font: Literal["sans", "serif"] = "sans"
    font_size: float = Field(default=8, ge=5, le=24)
    line_spacing: float = Field(default=1.15, ge=1.0, le=2.0)
    code_position: Literal["bottom", "top"] = "bottom"
    bar_height: float = Field(default=14, ge=8, le=60)
    module: float = Field(default=0.33, ge=0.26, le=1.0)  # ширина самого узкого штриха (не больше)
    merge_color_size: bool = False
    split: bool = False  # код и сведения — разными этикетками
    seller_role: Literal["Продавец", "Поставщик", "Производитель"] = "Продавец"
    seller: str = Field(default="", max_length=250)
    design: Optional[Design] = None  # свой дизайн (LABEL_EDITOR); None — стандартная раскладка


class Batch(Strict):
    settings: Settings = Field(default_factory=Settings)
    items: List[Item] = Field(min_length=1, max_length=MAX_ROWS)
    row: Optional[int] = Field(default=None, ge=0, lt=MAX_ROWS)  # только эта строка
    page: int = Field(default=1, ge=1, le=MAX_LABELS * 2)  # для предпросмотра


class QrIn(Strict):
    text: str = Field(min_length=1, max_length=1000)
    format: Literal["png", "svg", "jpeg"] = "png"
    size: int = Field(default=600, ge=100, le=2000)
