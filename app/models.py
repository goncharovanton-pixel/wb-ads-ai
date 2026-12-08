"""Таблицы. Всё привязано к seller_id, а продавец к account_id — задел под многих клиентов."""
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import BigInteger, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Seller(Base):
    """Кабинет продавца WB."""
    __tablename__ = "sellers"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(Integer, default=1, index=True)  # владелец в будущем SaaS
    name: Mapped[str] = mapped_column(String(200))
    token_enc: Mapped[str] = mapped_column(Text)
    autopilot: Mapped[bool] = mapped_column(Boolean, default=False)  # управление рекламой отдано сервису
    # отзывы, вопросы и чаты: off — не трогать, draft — черновики ИИ на утверждение, auto — отправлять сразу
    reviews_mode: Mapped[str] = mapped_column(String(10), default="draft")
    reviews_auto_min: Mapped[int] = mapped_column(Integer, default=4)  # автоответ только на отзывы с оценкой от N
    reviews_days: Mapped[int] = mapped_column(Integer, default=30)  # не отвечать на отзывы старше N дней
    reply_style: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # тон, подпись, что важно сказать
    chat_mode: Mapped[str] = mapped_column(String(10), default="draft")
    chat_next: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)  # курсор событий чатов WB
    last_sync: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Review(Base):
    """Отзыв или вопрос покупателя и наш ответ (черновик ИИ -> отправлен)."""
    __tablename__ = "reviews"
    __table_args__ = (UniqueConstraint("seller_id", "wb_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    wb_id: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(10), default="review")  # review / question
    nm_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    product: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    article: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    rating: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    author: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    pros: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    cons: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    has_media: Mapped[bool] = mapped_column(Boolean, default=False)
    created: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    status: Mapped[str] = mapped_column(String(12), default="new")  # new / draft / sent / skipped / error
    draft: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    needs_human: Mapped[bool] = mapped_column(Boolean, default=False)
    note: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)  # почему не автоответ / ошибка
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    sent_by: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)  # auto / логин


class ChatMessage(Base):
    """Сообщение в чате с покупателем (события WB)."""
    __tablename__ = "chat_messages"
    __table_args__ = (UniqueConstraint("seller_id", "event_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    chat_id: Mapped[str] = mapped_column(String(100), index=True)
    event_id: Mapped[str] = mapped_column(String(100))
    sender: Mapped[str] = mapped_column(String(10))  # client / seller
    text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    has_files: Mapped[bool] = mapped_column(Boolean, default=False)
    ts: Mapped[int] = mapped_column(BigInteger)  # мс


class Chat(Base):
    """Чат с покупателем: подпись для ответа, товар, черновик ИИ."""
    __tablename__ = "chats"
    __table_args__ = (UniqueConstraint("seller_id", "chat_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    chat_id: Mapped[str] = mapped_column(String(100))
    reply_sign: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    client: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    nm_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    last_ts: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    last_sender: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    status: Mapped[str] = mapped_column(String(12), default="new")  # new / draft / sent / skipped / error / done
    draft: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    draft_for_ts: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)  # на какое сообщение черновик
    needs_human: Mapped[bool] = mapped_column(Boolean, default=False)
    note: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)


class RuleRow(Base):
    """Стратегия кабинета. Поля совпадают с engine.Rule."""
    __tablename__ = "rules"
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), primary_key=True)
    mode: Mapped[str] = mapped_column(String(10), default="drr")
    target_drr: Mapped[float] = mapped_column(Float, default=10.0)
    profit_share: Mapped[float] = mapped_column(Float, default=30.0)
    max_cpm: Mapped[float] = mapped_column(Float, default=600.0)
    max_cpc: Mapped[float] = mapped_column(Float, default=30.0)
    step_pct: Mapped[float] = mapped_column(Float, default=15.0)
    min_clicks: Mapped[int] = mapped_column(Integer, default=30)
    min_views: Mapped[int] = mapped_column(Integer, default=3000)
    low_stock_days: Mapped[float] = mapped_column(Float, default=5.0)
    window_days: Mapped[int] = mapped_column(Integer, default=7)  # за сколько дней берём статистику


class TaxRate(Base):
    """Налоговый режим и ставки магазина, действующие с даты valid_from (см. taxes.py)."""
    __tablename__ = "tax_rates"
    __table_args__ = (UniqueConstraint("seller_id", "valid_from"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    valid_from: Mapped[str] = mapped_column(String(10))
    mode: Mapped[str] = mapped_column(String(10), default="usn6")
    rate: Mapped[float] = mapped_column(Float, default=6.0)
    vat_rate: Mapped[float] = mapped_column(Float, default=0.0)
    base: Mapped[str] = mapped_column(String(10), default="revenue")


class CostPrice(Base):
    """Себестоимость единицы товара, действующая с даты valid_from до следующей записи."""
    __tablename__ = "cost_prices"
    __table_args__ = (UniqueConstraint("seller_id", "nm_id", "valid_from"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    nm_id: Mapped[int] = mapped_column(BigInteger)
    valid_from: Mapped[str] = mapped_column(String(10))
    cost: Mapped[float] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Product(Base):
    """Юнит-экономика товара, заполняет продавец."""
    __tablename__ = "products"
    __table_args__ = (UniqueConstraint("seller_id", "nm_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    nm_id: Mapped[int] = mapped_column(BigInteger)
    margin: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    buyout_pct: Mapped[float] = mapped_column(Float, default=100.0)
    stock_days: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    # управление от товара: автоприменение советов, стратегия и дневной бюджет
    ai_enabled: Mapped[Optional[bool]] = mapped_column(Boolean, default=False, nullable=True)
    strategy: Mapped[Optional[str]] = mapped_column(String(20), default="balance", nullable=True)
    daily_budget: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    cost_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)  # себестоимость единицы, видит руководитель
    # margin выше теперь считается сам из финотчёта и себестоимости (economics.py), руками не вводится
    target_drr: Mapped[Optional[float]] = mapped_column(Float, nullable=True)  # своя цель ДРР, %; None — от себестоимости
    breakeven_drr: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    recommended_drr: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    # цена от конкурентов (pricing.py)
    price_strategy: Mapped[str] = mapped_column(String(20), default="monitor")
    price_offset_rub: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    price_offset_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    min_margin_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    max_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    pack_qty: Mapped[Optional[float]] = mapped_column(Float, nullable=True)  # штук в упаковке — для цены за штуку


class Competitor(Base):
    """Конкурент нашего товара: артикул WB и его цена на сайте (уже со СПП), внесённая вручную."""
    __tablename__ = "competitors"
    __table_args__ = (UniqueConstraint("seller_id", "nm_id", "comp_nm_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    nm_id: Mapped[int] = mapped_column(BigInteger)  # наш товар
    comp_nm_id: Mapped[int] = mapped_column(BigInteger)
    title: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    site_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    price_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    note: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    pack_qty: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    source: Mapped[str] = mapped_column(String(20), default="manual")  # manual / ai
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Item(Base):
    """Снимок «кампания × товар × зона» с последней синхронизации."""
    __tablename__ = "items"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    advert_id: Mapped[int] = mapped_column(BigInteger)
    name: Mapped[str] = mapped_column(String(300), default="")
    status: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    bid_type: Mapped[str] = mapped_column(String(20), default="manual")
    payment_type: Mapped[str] = mapped_column(String(10), default="cpm")
    nm_id: Mapped[int] = mapped_column(BigInteger)
    placement: Mapped[str] = mapped_column(String(20))
    bid: Mapped[float] = mapped_column(Float, default=0.0)
    min_bid: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    views: Mapped[int] = mapped_column(Integer, default=0)
    clicks: Mapped[int] = mapped_column(Integer, default=0)
    orders: Mapped[int] = mapped_column(Integer, default=0)
    spend: Mapped[float] = mapped_column(Float, default=0.0)
    revenue: Mapped[float] = mapped_column(Float, default=0.0)
    spend_today: Mapped[Optional[float]] = mapped_column(Float, default=0.0, nullable=True)
    # статистика именно этой зоны (поиск — по кластерам, рекомендации — остаток); None — не делится
    z_views: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    z_clicks: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    z_orders: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    z_spend: Mapped[Optional[float]] = mapped_column(Float, nullable=True)


class BidChange(Base):
    """История ставок: кто, когда и как поменял ставку зоны.

    source: auto — автопилот сервиса, user — кнопка «Применить», external — ставку поменяли вне
    сервиса (в кабинете WB или другим сервисом), сервис заметил это при синхронизации.
    """
    __tablename__ = "bid_changes"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    advert_id: Mapped[int] = mapped_column(BigInteger, index=True)
    nm_id: Mapped[int] = mapped_column(BigInteger)
    placement: Mapped[str] = mapped_column(String(20))
    old_bid: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    new_bid: Mapped[float] = mapped_column(Float)
    source: Mapped[str] = mapped_column(String(10))
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Decision(Base):
    """Журнал: что движок предложил или сделал и почему."""
    __tablename__ = "decisions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    advert_id: Mapped[int] = mapped_column(BigInteger)
    nm_id: Mapped[int] = mapped_column(BigInteger)
    placement: Mapped[str] = mapped_column(String(20))
    payment_type: Mapped[str] = mapped_column(String(10))
    old_bid: Mapped[float] = mapped_column(Float)
    new_bid: Mapped[float] = mapped_column(Float)
    reason: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(12), default="proposed")  # proposed/applied/rejected/failed
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Cluster(Base):
    """Снимок статистики поискового кластера с последней синхронизации."""
    __tablename__ = "clusters"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    advert_id: Mapped[int] = mapped_column(BigInteger)
    nm_id: Mapped[int] = mapped_column(BigInteger)
    norm_query: Mapped[str] = mapped_column(String(500))
    views: Mapped[int] = mapped_column(Integer, default=0)
    clicks: Mapped[int] = mapped_column(Integer, default=0)
    atbs: Mapped[int] = mapped_column(Integer, default=0)
    orders: Mapped[int] = mapped_column(Integer, default=0)
    spend: Mapped[float] = mapped_column(Float, default=0.0)
    avg_pos: Mapped[Optional[float]] = mapped_column(Float, nullable=True)


class ClusterConfig(Base):
    """Правила автоисключения кластеров кабинета (JSON, формат в clusters.py)."""
    __tablename__ = "cluster_configs"
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), primary_key=True)
    data: Mapped[str] = mapped_column(Text)


class ClusterAction(Base):
    """Совет по кластеру: исключить (exclude) или поменять ставку (bid, пока только совет)."""
    __tablename__ = "cluster_actions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    advert_id: Mapped[int] = mapped_column(BigInteger)
    nm_id: Mapped[int] = mapped_column(BigInteger)
    norm_query: Mapped[str] = mapped_column(String(500))
    kind: Mapped[str] = mapped_column(String(10))
    old_bid: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    new_bid: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    spend: Mapped[float] = mapped_column(Float, default=0.0)
    reason: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(12), default="proposed")
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class SaleDay(Base):
    """Заказы и выкупы товара за день."""
    __tablename__ = "sale_days"
    __table_args__ = (UniqueConstraint("seller_id", "nm_id", "day"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    nm_id: Mapped[int] = mapped_column(BigInteger)
    day: Mapped[str] = mapped_column(String(10))  # YYYY-MM-DD
    article: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    orders_qty: Mapped[int] = mapped_column(Integer, default=0)
    orders_sum: Mapped[float] = mapped_column(Float, default=0.0)
    cancels: Mapped[int] = mapped_column(Integer, default=0)
    sales_qty: Mapped[int] = mapped_column(Integer, default=0)
    sales_sum: Mapped[float] = mapped_column(Float, default=0.0)
    returns_qty: Mapped[int] = mapped_column(Integer, default=0)
    buyer_sum: Mapped[float] = mapped_column(Float, default=0.0)  # заплатили покупатели (после СПП), finishedPrice
    fbs_qty: Mapped[int] = mapped_column(Integer, default=0)  # заказы со склада продавца
    subject: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)  # предмет WB: у каждого своя СПП


class Stock(Base):
    """Остаток товара по всем складам WB с последней синхронизации."""
    __tablename__ = "stocks"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    nm_id: Mapped[int] = mapped_column(BigInteger)
    article: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    subject: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    quantity: Mapped[int] = mapped_column(Integer, default=0)  # всего: склады WB + склад продавца
    in_way: Mapped[int] = mapped_column(Integer, default=0)
    wb_quantity: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # на складах WB
    mp_quantity: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # на складе продавца (FBS)
    balance_sum: Mapped[Optional[float]] = mapped_column(Float, nullable=True)  # остаток по цене продажи, ₽
    title: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)  # название карточки (воронка)


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(Integer, default=1, index=True)
    login: Mapped[str] = mapped_column(String(100), unique=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    role: Mapped[str] = mapped_column(String(10), default="manager")  # owner / manager
    password_hash: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class FinanceDay(Base):
    """Детальный отчёт WB о реализации, свёрнутый до «товар × день». nm_id 0 — расходы магазина."""
    __tablename__ = "finance_days"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    nm_id: Mapped[int] = mapped_column(BigInteger)
    day: Mapped[str] = mapped_column(String(10))
    article: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    sales_qty: Mapped[int] = mapped_column(Integer, default=0)
    returns_qty: Mapped[int] = mapped_column(Integer, default=0)
    retail: Mapped[float] = mapped_column(Float, default=0.0)
    for_pay: Mapped[float] = mapped_column(Float, default=0.0)
    logistics: Mapped[float] = mapped_column(Float, default=0.0)
    rebill: Mapped[float] = mapped_column(Float, default=0.0)  # возмещение издержек по перевозке
    storage: Mapped[float] = mapped_column(Float, default=0.0)
    penalty: Mapped[float] = mapped_column(Float, default=0.0)
    deduction: Mapped[float] = mapped_column(Float, default=0.0)
    acceptance: Mapped[float] = mapped_column(Float, default=0.0)
    commission_pct_sum: Mapped[float] = mapped_column(Float, default=0.0)
    commission_pct_n: Mapped[int] = mapped_column(Integer, default=0)


class AdDay(Base):
    """Расход на рекламу по товару за день — для прибыли за любой период."""
    __tablename__ = "ad_days"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    nm_id: Mapped[int] = mapped_column(BigInteger)
    day: Mapped[str] = mapped_column(String(10))
    spend: Mapped[float] = mapped_column(Float, default=0.0)
    views: Mapped[int] = mapped_column(Integer, default=0)
    clicks: Mapped[int] = mapped_column(Integer, default=0)
    orders: Mapped[int] = mapped_column(Integer, default=0)  # заказы с рекламы
    atbs: Mapped[int] = mapped_column(Integer, default=0)  # корзины с рекламы
    order_sum: Mapped[float] = mapped_column(Float, default=0.0)


class FunnelDay(Base):
    """Воронка карточки за день (API «Аналитика», sales-funnel): переходы, корзины, заказы, выкупы.
    WB отдаёт не больше 7 дней назад, поэтому история копится с начала сбора."""
    __tablename__ = "funnel_days"
    __table_args__ = (UniqueConstraint("seller_id", "nm_id", "day"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    nm_id: Mapped[int] = mapped_column(BigInteger)
    day: Mapped[str] = mapped_column(String(10))
    open_count: Mapped[int] = mapped_column(Integer, default=0)
    cart_count: Mapped[int] = mapped_column(Integer, default=0)
    order_count: Mapped[int] = mapped_column(Integer, default=0)
    order_sum: Mapped[float] = mapped_column(Float, default=0.0)
    buyout_count: Mapped[int] = mapped_column(Integer, default=0)
    buyout_sum: Mapped[float] = mapped_column(Float, default=0.0)
    wishlist: Mapped[int] = mapped_column(Integer, default=0)


class RegionDay(Base):
    """Заказы товара по региону покупателя за день (из /supplier/orders)."""
    __tablename__ = "region_days"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    nm_id: Mapped[int] = mapped_column(BigInteger)
    day: Mapped[str] = mapped_column(String(10))
    okrug: Mapped[str] = mapped_column(String(100), default="")
    region: Mapped[str] = mapped_column(String(100), default="")
    orders_qty: Mapped[int] = mapped_column(Integer, default=0)
    orders_sum: Mapped[float] = mapped_column(Float, default=0.0)
    fbs_qty: Mapped[int] = mapped_column(Integer, default=0)
