"""Таблицы. Всё привязано к seller_id, а продавец к account_id — задел под многих клиентов."""
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import BigInteger, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint, event, func, insert, select, update
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Seller(Base):
    """Кабинет продавца: WB или Ozon (platform)."""
    __tablename__ = "sellers"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(Integer, default=1, index=True)  # владелец в будущем SaaS
    name: Mapped[str] = mapped_column(String(200))
    platform: Mapped[str] = mapped_column(String(10), default="wb")  # wb | ozon
    ext_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)  # Ozon: Client-Id
    token_enc: Mapped[str] = mapped_column(Text)  # WB: токен API; Ozon: Api-Key (зашифрованы)
    # WB: ID продавца (sid из seller-info) — по нему видно, что новый токен того же магазина. None — ещё не получен
    wb_sid: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    perf_enc: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # Ozon Performance: client_id/secret (JSON, зашифрован)
    # подключение: название продавца с площадки (ИП/ООО, торговая марка), доступы ключа, срок токена, когда проверяли
    legal_name: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    scopes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # JSON {категория: true/false/null}
    token_exp: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    autopilot: Mapped[bool] = mapped_column(Boolean, default=False)  # управление рекламой отдано сервису
    # жёсткий потолок расхода на рекламу по кабинету за сутки МСК, ₽: выше — ставки на минимум, пополнений нет,
    # кампании под ИИ — на паузу до следующих суток. None — без потолка
    daily_cap: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    # стоп-кран: сервис ничего не отправляет в WB по этому кабинету (ставки, пополнения, ответы, поставки)
    halted: Mapped[bool] = mapped_column(Boolean, default=False)
    # валюта расчётов кабинета по финотчёту WB (RUB; у кабинета Беларуси — BYN). Деньги из отчёта сервис
    # переводит в рубли по курсу ЦБ на день операции; None — отчёт ещё не загружался
    currency: Mapped[Optional[str]] = mapped_column(String(3), nullable=True)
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
    # сравнение своего склада и склада WB (fulfillment.py): свои расходы, которых нет в тарифах WB
    fbs_cost_unit: Mapped[Optional[float]] = mapped_column(Float, default=0.0, nullable=True)      # сборка заказа FBS, ₽/шт.
    supply_cost_liter: Mapped[Optional[float]] = mapped_column(Float, default=0.0, nullable=True)  # довезти до склада WB, ₽/л
    wb_cover_days: Mapped[Optional[int]] = mapped_column(Integer, default=30, nullable=True)       # запас на складах WB, дней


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
    # остаётся с единицы до себестоимости и рекламы (к перечислению − удержания WB − налоги с оборота):
    # прибыль в отчётах, пока себестоимость не указана. В ставки не идёт
    margin_gross: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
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
    # габариты для логистики: объём упаковки, л, и откуда он — «замер WB» или «карточка»
    volume_l: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    volume_source: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    barcodes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # JSON [{sku, size}] из карточки — для поставок
    # из карточки (API «Контент»): артикул продавца, название, маленькое фото (ссылка на CDN WB, грузит браузер)
    vendor_code: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    title: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    photo: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)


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
    bid_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)  # когда WB прислал ставку
    views: Mapped[int] = mapped_column(Integer, default=0)
    clicks: Mapped[int] = mapped_column(Integer, default=0)
    orders: Mapped[int] = mapped_column(Integer, default=0)
    spend: Mapped[float] = mapped_column(Float, default=0.0)
    revenue: Mapped[float] = mapped_column(Float, default=0.0)
    spend_today: Mapped[Optional[float]] = mapped_column(Float, nullable=True)  # None — WB не прислал расход (не ноль!)
    spend_day: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)  # сутки МСК, за которые получен spend_today
    spend_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)  # когда получен
    # в последнем ответе WB этой кампании не было (или сбор упал): цифры прежние, не подтверждены
    stats_partial: Mapped[bool] = mapped_column(Boolean, default=False)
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
    user: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)  # кто нажал (для source=user)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class CapPause(Base):
    """Кампании, которые сервис поставил на паузу из-за потолка расхода кабинета: в новые сутки запускает обратно."""
    __tablename__ = "cap_pauses"
    __table_args__ = (UniqueConstraint("seller_id", "advert_id", "day", name="uq_cap_pause_day"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    advert_id: Mapped[int] = mapped_column(BigInteger)
    day: Mapped[str] = mapped_column(String(10))  # сутки МСК, когда поставили на паузу
    resumed: Mapped[bool] = mapped_column(Boolean, default=False)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # attempt — запись сделана до вызова WB (попытка), confirmed — пауза подтверждена повторным чтением статуса,
    # ambiguous — исход неясен (сбой/перезапуск, статус «пауза»): сервис САМ такую не возобновляет,
    # failed — WB отказал/пауза не подтвердилась, resuming — запуск начат, resumed — запущена,
    # released — сервис отпустил (ручное действие, ИИ выключен и т. п.), в WB ничего не отправлено
    state: Mapped[str] = mapped_column(String(12), default="confirmed")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Account(Base):
    """Пространство клиента: свои кабинеты WB, пользователи, уведомления. 1 — владелец платформы."""
    __tablename__ = "accounts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    kind: Mapped[str] = mapped_column(String(10), default="tester")  # platform / tester
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    max_cabinets: Mapped[int] = mapped_column(Integer, default=3)
    invite: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Invite(Base):
    """Одноразовая ссылка-приглашение в фокус-группу: человек сам создаёт аккаунт, логин и пароль."""
    __tablename__ = "invites"
    code: Mapped[str] = mapped_column(String(64), primary_key=True)
    note: Mapped[str] = mapped_column(String(300), default="")  # кому: имя, компания
    created_by: Mapped[str] = mapped_column(String(100), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    account_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)


class ActionLog(Base):
    """Журнал действий людей и важных действий сервиса: кто, что, где."""
    __tablename__ = "action_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(Integer, default=1, index=True)
    seller_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    user: Mapped[str] = mapped_column(String(100))
    action: Mapped[str] = mapped_column(String(100))
    details: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)


class AppSetting(Base):
    """Настройки сервиса целиком (не кабинета): токен Telegram-бота (зашифрован), версии сессий и т. п."""
    __tablename__ = "app_settings"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class TgChat(Base):
    """Чаты Telegram, куда сервис шлёт уведомления (привязываются кодом из Настроек)."""
    __tablename__ = "tg_chats"
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    account_id: Mapped[int] = mapped_column(Integer, default=1, index=True)  # чьи уведомления получает чат
    title: Mapped[str] = mapped_column(String(200), default="")
    user: Mapped[str] = mapped_column(String(100), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class BudgetRule(Base):
    """Автопополнение бюджета кампании: когда остаток ниже порога — пополнить порцией, не больше лимита в сутки."""
    __tablename__ = "budget_rules"
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), primary_key=True)
    advert_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    threshold: Mapped[float] = mapped_column(Float, default=500.0)   # пополнить, когда бюджет ниже, ₽
    amount: Mapped[float] = mapped_column(Float, default=1000.0)     # порция, ₽ (минимум WB — 1000)
    daily_cap: Mapped[float] = mapped_column(Float, default=3000.0)  # не больше за сутки МСК, ₽
    source: Mapped[int] = mapped_column(Integer, default=1)          # 0 — счёт, 1 — баланс, 3 — бонусы
    start_after: Mapped[bool] = mapped_column(Boolean, default=False)  # запустить кампанию с паузы после пополнения


class BudgetTopup(Base):
    """Журнал пополнений: сделанные, пробные (DRY_RUN) и неудачные."""
    __tablename__ = "budget_topups"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    advert_id: Mapped[int] = mapped_column(BigInteger, index=True)
    amount: Mapped[float] = mapped_column(Float)
    source: Mapped[int] = mapped_column(Integer)
    budget_before: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    budget_after: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(10))  # pending / done / unknown / dry_run / failed
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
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
    token_version: Mapped[int] = mapped_column(Integer, default=0)  # +1 — все выданные сессии недействительны
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class LabelLayout(Base):
    """Сохранённый макет этикеток: личный, виден только своему пользователю своего аккаунта.

    Колонки seller_id нет намеренно: макет не часть кабинета и не удаляется вместе с ним.
    Номер случайный, чтобы старая вкладка не попала в новый макет с тем же номером."""
    __tablename__ = "label_layouts"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    account_id: Mapped[int] = mapped_column(Integer, index=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)  # 0 — аварийный вход admin
    name: Mapped[str] = mapped_column(String(120))
    kind: Mapped[str] = mapped_column(String(10))  # product / box / care / mixed
    data: Mapped[str] = mapped_column(Text)  # JSON {settings, items}
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class FxRate(Base):
    """Курс ЦБ РФ: рублей за 1 единицу валюты на день (для кабинетов других стран)."""
    __tablename__ = "fx_rates"
    code: Mapped[str] = mapped_column(String(3), primary_key=True)
    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    rate: Mapped[float] = mapped_column(Float)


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
    deduction: Mapped[float] = mapped_column(Float, default=0.0)  # прочие удержания (входят в прибыль)
    deduction_ads: Mapped[float] = mapped_column(Float, default=0.0)  # оплата рекламы с баланса (уже в AdDay)
    deduction_loan: Mapped[float] = mapped_column(Float, default=0.0)  # погашение кредита/займа WB
    base: Mapped[float] = mapped_column(Float, default=0.0)  # цена после скидки продавца, до СПП (база комиссии)
    commission_rub: Mapped[float] = mapped_column(Float, default=0.0)  # комиссия WB по ставке категории, ₽
    acceptance: Mapped[float] = mapped_column(Float, default=0.0)
    commission_pct_sum: Mapped[float] = mapped_column(Float, default=0.0)
    commission_pct_n: Mapped[int] = mapped_column(Integer, default=0)


class DeductionDay(Base):
    """Удержания WB по дням и названиям из отчёта о реализации (bonusTypeName) и вид: реклама, кредит, прочее."""
    __tablename__ = "deduction_days"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    day: Mapped[str] = mapped_column(String(10))
    name: Mapped[str] = mapped_column(String(300))
    kind: Mapped[str] = mapped_column(String(20))
    amount: Mapped[float] = mapped_column(Float, default=0.0)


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


class DataDay(Base):
    """Отметка полноты: источник (sales / ads) ответил по этому дню кабинета. Нет строки — день не загружен."""
    __tablename__ = "data_days"
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), primary_key=True)
    source: Mapped[str] = mapped_column(String(10), primary_key=True)
    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    complete: Mapped[bool] = mapped_column(Boolean, default=True)
    note: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class AdGap(Base):
    """Кампания, за день которой WB ещё не отдал статистику. Пока строка есть, день рекламы неполный —
    даже если следующий ответ эту кампанию уже не спрашивал или она перестала быть активной."""
    __tablename__ = "ad_gaps"
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), primary_key=True)
    advert_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    day: Mapped[str] = mapped_column(String(10), primary_key=True)


class AdRetry(Base):
    """Попытки догрузить старый пропуск рекламы (ad_retry): сколько было и когда спрашивать снова."""
    __tablename__ = "ad_retries"
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), primary_key=True)
    advert_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    tries: Mapped[int] = mapped_column(Integer, default=0)
    next_at: Mapped[float] = mapped_column(Float, default=0.0)  # unix-время


class SourceState(Base):
    """Последний успешный ответ и последняя ошибка источника данных кабинета (sales, ads, stock, finance)."""
    __tablename__ = "source_states"
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), primary_key=True)
    source: Mapped[str] = mapped_column(String(10), primary_key=True)
    ok_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    error_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class AdCampaignDay(Base):
    """История рекламы по кампании, товару и дню. Не зависит от статуса кампании (9 → 7 не стирает вчерашнее):
    обновляется только теми ключами, что пришли в ответе WB; отсутствие кампании в ответе ничего не обнуляет."""
    __tablename__ = "ad_campaign_days"
    __table_args__ = (UniqueConstraint("seller_id", "advert_id", "nm_id", "day", name="uq_ad_campaign_day"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    advert_id: Mapped[int] = mapped_column(BigInteger)
    nm_id: Mapped[int] = mapped_column(BigInteger)
    day: Mapped[str] = mapped_column(String(10))
    spend: Mapped[float] = mapped_column(Float, default=0.0)
    views: Mapped[int] = mapped_column(Integer, default=0)
    clicks: Mapped[int] = mapped_column(Integer, default=0)
    orders: Mapped[int] = mapped_column(Integer, default=0)
    atbs: Mapped[int] = mapped_column(Integer, default=0)
    order_sum: Mapped[float] = mapped_column(Float, default=0.0)


class AdLegacyDay(Base):
    """Снимок старых агрегатов ad_days на момент перехода к истории по кампаниям (для остатка и отката)."""
    __tablename__ = "ad_days_legacy"
    __table_args__ = (UniqueConstraint("seller_id", "nm_id", "day", name="uq_ad_legacy_day"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(Integer, index=True)
    nm_id: Mapped[int] = mapped_column(BigInteger)
    day: Mapped[str] = mapped_column(String(10))
    spend: Mapped[float] = mapped_column(Float, default=0.0)
    views: Mapped[int] = mapped_column(Integer, default=0)
    clicks: Mapped[int] = mapped_column(Integer, default=0)
    orders: Mapped[int] = mapped_column(Integer, default=0)
    atbs: Mapped[int] = mapped_column(Integer, default=0)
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


class ProductDay(Base):
    """Снимок карточки за день (МСК) — для поиска причин продаж (app/factors.py): остатки на складах WB и своём,
    локализация (доля заказов со склада в регионе покупателя — скорость доставки), рейтинг и отзывы, скрыт ли
    товар из каталога, позиция и видимость в поиске (отчёт «Поисковые запросы», только с подпиской «Джем»).
    Поля, которых в этот день не было, — None."""
    __tablename__ = "product_days"
    __table_args__ = (UniqueConstraint("seller_id", "nm_id", "day"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    nm_id: Mapped[int] = mapped_column(BigInteger)
    day: Mapped[str] = mapped_column(String(10))
    wb_stock: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    mp_stock: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    localization: Mapped[Optional[float]] = mapped_column(Float, nullable=True)  # %, за 7 дней
    rating: Mapped[Optional[float]] = mapped_column(Float, nullable=True)  # рейтинг карточки
    feedback_rating: Mapped[Optional[float]] = mapped_column(Float, nullable=True)  # по отзывам
    feedbacks: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # оценок за год
    rating_percentile: Mapped[Optional[float]] = mapped_column(Float, nullable=True)  # % товаров предмета с рейтингом ниже
    shadowed: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)  # скрыт из каталога
    position: Mapped[Optional[float]] = mapped_column(Float, nullable=True)  # средняя позиция в поиске
    visibility: Mapped[Optional[float]] = mapped_column(Float, nullable=True)  # % видимости в поиске
    search_opens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    search_carts: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    search_orders: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    advertised: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)  # в продвижении в поиске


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


class WbEvent(Base):
    """Лента изменений WB: новости портала, уведомления кабинета и события, которые нашёл код
    (тарифы, комиссии, замеры, штрафы за габариты).

    kind: news / notice / tariff / commission / measure / penalty. importance: 0 — шум, 1 — к сведению,
    2 — важно, 3 — срочно. relevant — касается ли этого магазина (решает ИИ, для событий кода — True).
    facts — суть для владельца и ИИ-менеджера: что меняется, с какой даты, какие цифры.
    """
    __tablename__ = "wb_events"
    __table_args__ = (UniqueConstraint("seller_id", "kind", "ext_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(12))
    ext_id: Mapped[str] = mapped_column(String(80))
    date: Mapped[str] = mapped_column(String(25))  # ISO, время МСК
    title: Mapped[str] = mapped_column(Text, default="")
    text: Mapped[str] = mapped_column(Text, default="")
    tags: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    link: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    nm_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    topic: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    importance: Mapped[int] = mapped_column(Integer, default=1)
    relevant: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    facts: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    analyzed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class TariffWarehouse(Base):
    """Тарифы WB для коробов по складу на день (₽; коэффициенты — %, уже учтены в ценах).
    Хранится история по дням, чтобы видеть изменения; day в будущем — объявленный следующий тариф."""
    __tablename__ = "tariff_warehouses"
    __table_args__ = (UniqueConstraint("seller_id", "day", "warehouse"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    day: Mapped[str] = mapped_column(String(10), index=True)
    warehouse: Mapped[str] = mapped_column(String(200))
    geo: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    delivery_base: Mapped[Optional[float]] = mapped_column(Float, nullable=True)   # логистика FBO, первый литр
    delivery_liter: Mapped[Optional[float]] = mapped_column(Float, nullable=True)  # доп. литр
    delivery_coef: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    fbs_base: Mapped[Optional[float]] = mapped_column(Float, nullable=True)        # логистика FBS, первый литр
    fbs_liter: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    fbs_coef: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    storage_base: Mapped[Optional[float]] = mapped_column(Float, nullable=True)    # хранение в день, первый литр
    storage_liter: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    storage_coef: Mapped[Optional[float]] = mapped_column(Float, nullable=True)


class CommissionRate(Base):
    """Комиссия WB по предмету (категории) и модели продаж, % — последняя известная."""
    __tablename__ = "commission_rates"
    __table_args__ = (UniqueConstraint("seller_id", "subject_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    subject_id: Mapped[int] = mapped_column(Integer)
    subject: Mapped[str] = mapped_column(String(200))
    parent: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    fbs: Mapped[Optional[float]] = mapped_column(Float, nullable=True)   # Маркетплейс (FBS)
    fbw: Mapped[Optional[float]] = mapped_column(Float, nullable=True)   # Склад WB (FBW)
    dbs: Mapped[Optional[float]] = mapped_column(Float, nullable=True)   # Витрина (DBS) и Деливери WB
    edbs: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    pickup: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    booking: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    updated_day: Mapped[str] = mapped_column(String(10))


class Measurement(Base):
    """Замер габаритов товара складом WB (kind=warehouse) или штраф за занижение габаритов (kind=penalty)."""
    __tablename__ = "measurements"
    __table_args__ = (UniqueConstraint("seller_id", "kind", "dim_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(10))
    dim_id: Mapped[int] = mapped_column(BigInteger)
    nm_id: Mapped[int] = mapped_column(BigInteger, index=True)
    subject: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    dt: Mapped[str] = mapped_column(String(25))
    volume: Mapped[Optional[float]] = mapped_column(Float, nullable=True)       # по замеру, л
    dims: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)      # Д×Ш×В по замеру, см
    volume_card: Mapped[Optional[float]] = mapped_column(Float, nullable=True)  # по карточке, л
    dims_card: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    prc_over: Mapped[Optional[float]] = mapped_column(Float, nullable=True)     # разница, %
    penalty: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    reversal: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    is_valid: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    coef_from: Mapped[Optional[str]] = mapped_column(String(25), nullable=True)
    coef_to: Mapped[Optional[str]] = mapped_column(String(25), nullable=True)
    photo: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class SupplyRequest(Base):
    """Заявка на поставку на склад WB: менеджер (код по плану поставок) предлагает, руководитель подтверждает,
    и только тогда в кабинете WB создаётся черновик поставки с товарами (API «Поставки»). Склад и дату WB
    выбирают при планировании поставки в кабинете: в API черновика их нет, поэтому склад здесь — рекомендация.

    status: proposed — предложена; sent — черновик создан в WB; rejected — отклонена; failed — WB не принял."""
    __tablename__ = "supply_requests"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(String(10), default="proposed")
    okrug: Mapped[str] = mapped_column(String(100), default="")
    warehouse: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)  # рекомендованный склад
    alternatives: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # JSON: другие склады округа
    items: Mapped[str] = mapped_column(Text, default="[]")  # JSON [{nm_id, article, qty, why}]
    reason: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(10), default="ai")  # ai / owner
    draft_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    decided_by: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class AiLog(Base):
    """Журнал работы ИИ: каждый вопрос к менеджеру и каждый совет (ДРР, поставки, цены, реклама) — с ответом
    и моделью. Не зависит от провайдера: при смене модели новая видит, что делал менеджер раньше."""
    __tablename__ = "ai_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(20))  # chat / drr / supply / pricing / ads
    user: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    question: Mapped[str] = mapped_column(Text, default="")
    answer: Mapped[str] = mapped_column(Text, default="")
    model: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class MemoryNote(Base):
    """Долгая память ИИ-менеджера: факты о магазине, решения и договорённости владельца, правила, выводы.

    source: owner — записал владелец, ai — менеджер вынес из разговора или совета (владелец может удалить),
    import — перенесено из файла памяти. pinned — всегда передаётся модели первой.
    """
    __tablename__ = "memory_notes"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(12), default="fact")  # fact / decision / rule / lesson
    text: Mapped[str] = mapped_column(Text)
    nm_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    source: Mapped[str] = mapped_column(String(10), default="owner")
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    log_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # из какого разговора
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Hypothesis(Base):
    """Гипотеза, по которой владелец принял решение. Пока решения нет, она нигде не записана — считается на лету.

    status: check — на проверке, confirmed — подтверждена, rejected — отклонена, insufficient — данных не хватило.
    Само изменение в кабинете сервис не выполняет: здесь только наблюдение и результат проверки."""
    __tablename__ = "hypotheses"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seller_id: Mapped[int] = mapped_column(ForeignKey("sellers.id", ondelete="CASCADE"), index=True)
    key: Mapped[str] = mapped_column(String(80), index=True)
    status: Mapped[str] = mapped_column(String(12), default="check")
    data: Mapped[str] = mapped_column(Text, default="{}")  # JSON: наблюдение, метрика и её значение на момент решения
    note: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    user: Mapped[str] = mapped_column(String(100), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class CompareSet(Base):
    """Подборка «Сравнить товары»: общие настройки и кандидаты (JSON). Только расчёт, на площадке ничего не создаётся."""
    __tablename__ = "compare_sets"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(Integer, index=True)
    seller_id: Mapped[Optional[int]] = mapped_column(ForeignKey("sellers.id", ondelete="SET NULL"), nullable=True)
    name: Mapped[str] = mapped_column(String(200))
    data: Mapped[str] = mapped_column(Text, default="{}")  # {common, items, budget, horizon_days, target, stress, fx}
    updated_by: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


def served():
    """Фильтр кабинетов для фоновых задач и отчётов: закрытый аккаунт не обслуживается."""
    return Seller.account_id.not_in(select(Account.id).where(Account.active.is_(False)))


@event.listens_for(Seller, "before_insert")
def _new_seller_number(mapper, conn, seller):
    """Номер удалённого кабинета не выдаётся снова (SQLite без AUTOINCREMENT выдал бы): идущая загрузка или чат
    прежнего владельца дописали бы свои данные в новый кабинет. Последний выданный номер — в app_settings."""
    if conn.dialect.name != "sqlite":  # в PostgreSQL номера из последовательности и так не повторяются
        return
    t = AppSetting.__table__
    row = conn.execute(select(t.c.value).where(t.c.key == "seller_seq")).first()
    last = max(int(row[0]) if row else 0, conn.execute(select(func.max(Seller.__table__.c.id))).scalar() or 0)
    seller.id = seller.id or last + 1
    value = str(max(last, seller.id))
    conn.execute(update(t).where(t.c.key == "seller_seq").values(value=value) if row
                 else insert(t).values(key="seller_seq", value=value))


@event.listens_for(Seller, "before_delete")
def _keep_seller_number(mapper, conn, seller):
    if conn.dialect.name != "sqlite":
        return
    t = AppSetting.__table__
    row = conn.execute(select(t.c.value).where(t.c.key == "seller_seq")).first()
    if row is None:
        conn.execute(insert(t).values(key="seller_seq", value=str(seller.id)))
    elif int(row[0]) < seller.id:
        conn.execute(update(t).where(t.c.key == "seller_seq").values(value=str(seller.id)))
