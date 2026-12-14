"""Deterministic, state-machine conversation engine.

The simulator and the real WhatsApp webhook both call `handle_incoming`, so there is exactly one
implementation of the ordering journey. No LLM is involved: prices, stock, dates and totals all
come from the database through the services layer.
"""
import copy
import logging
import re
import uuid
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.i18n import CMD_BACK, CMD_CANCEL, CMD_LANG, CMD_MENU, CMD_RESTART, GREETINGS, WEEKDAYS, WELCOME, t
from app.models import Conversation, Customer, DeliveryArea, DeliveryDate, MessageLog, Order, Product
from app.services import cancellation, delivery, notifications, payments
from app.services.catalog import active_products, orderable_products, validate_quantity
from app.services.cod_verification import CODVerificationError, verify_otp, verify_button, MAX_ATTEMPTS
from app.config import get_settings
from app.services.core import get_all_settings, get_setting
from app.services.gateways import GatewayError
from app.services.messaging import InMessage, Option, OutMessage, send_messages
from app.services.orders import OrderError, create_order
from app.models import (ACCEPTED, AWAITING_PAYMENT, CANCELLED, DELIVERED, DISPATCHED, PENDING, REJECTED)
from app.utils import (TELUGU_DIGITS, display_phone, fmt_date, fmt_datetime, money, normalize_indian_mobile, parse_decimal,
                       q2, qty_str, utcnow)

log = logging.getLogger("mango.conversation")

LANGUAGE_SELECTION, MAIN_MENU, PRODUCT_SELECTION = "LANGUAGE_SELECTION", "MAIN_MENU", "PRODUCT_SELECTION"
QUANTITY_SELECTION, QUANTITY_CUSTOM = "QUANTITY_SELECTION", "QUANTITY_CUSTOM"
DELIVERY_DATE_SELECTION, DELIVERY_SLOT_SELECTION = "DELIVERY_DATE_SELECTION", "DELIVERY_SLOT_SELECTION"
CUSTOMER_NAME, PHONE_CONFIRMATION, PHONE_ENTRY = "CUSTOMER_NAME", "PHONE_CONFIRMATION", "PHONE_ENTRY"
ALTERNATIVE_PHONE, VILLAGE_SELECTION = "ALTERNATIVE_PHONE", "VILLAGE_SELECTION"
DELIVERY_ADDRESS, LANDMARK = "DELIVERY_ADDRESS", "LANDMARK"
ORDER_REVIEW, EDIT_SELECTION = "ORDER_REVIEW", "EDIT_SELECTION"
ORDER_CONFIRMED, HUMAN_SUPPORT = "ORDER_CONFIRMED", "HUMAN_SUPPORT"
PAYMENT_METHOD, PAYMENT_PENDING = "PAYMENT_METHOD", "PAYMENT_PENDING"
CANCEL_SELECT, CANCEL_CONFIRM = "CANCEL_SELECT", "CANCEL_CONFIRM"
SAVED_DETAILS = "SAVED_DETAILS"
COD_VERIFICATION = "COD_VERIFICATION"

ORDERING_STATES = {PRODUCT_SELECTION, QUANTITY_SELECTION, QUANTITY_CUSTOM, DELIVERY_DATE_SELECTION,
                   DELIVERY_SLOT_SELECTION, CUSTOMER_NAME, PHONE_CONFIRMATION, PHONE_ENTRY,
                   ALTERNATIVE_PHONE, VILLAGE_SELECTION, DELIVERY_ADDRESS, LANDMARK, PAYMENT_METHOD,
                   ORDER_REVIEW, EDIT_SELECTION, SAVED_DETAILS}
OPTION_STATES = {LANGUAGE_SELECTION, MAIN_MENU, PRODUCT_SELECTION, QUANTITY_SELECTION,
                 DELIVERY_DATE_SELECTION, DELIVERY_SLOT_SELECTION, PHONE_CONFIRMATION,
                 VILLAGE_SELECTION, PAYMENT_METHOD, PAYMENT_PENDING, ORDER_REVIEW, EDIT_SELECTION,
                 CANCEL_SELECT, CANCEL_CONFIRM, SAVED_DETAILS, COD_VERIFICATION}
NUMERIC_INPUT_STATES = {QUANTITY_SELECTION, COD_VERIFICATION}  # typing a number here means "kg", not "option #"
NO_HISTORY = {LANGUAGE_SELECTION, ORDER_CONFIRMED, HUMAN_SUPPORT, PAYMENT_PENDING, CANCEL_SELECT, CANCEL_CONFIRM, COD_VERIFICATION}
CANCEL_IDS = {"cancel_yes", "cancel_no"}
DRAFT_KEYS = ["product_id", "qty", "date", "slot_id", "name", "phone", "alt_phone", "area_id",
              "address", "landmark", "draft_id", "editing", "payment_method"]
STALE = object()


class Ctx:
    def __init__(self, db: Session, customer: Customer, conv: Conversation, data: dict, prev_inbound):
        self.db, self.customer, self.conv, self.data, self.prev_inbound = db, customer, conv, data, prev_inbound

    @property
    def lang(self) -> str:
        return self.customer.language or "en"

    @property
    def state(self) -> str:
        return self.conv.state


def _norm(text: str) -> str:
    return " ".join((text or "").lower().split())


def media_url(customer: Customer, path: str | None) -> str | None:
    if not path:
        return None
    base = get_settings().public_base_url.rstrip("/")
    if customer.channel == "whatsapp":
        return f"{base}/media/{path}" if base else None
    return f"{base}/media/{path}"


# ======================================================================= entry point
def handle_incoming(db: Session, inm: InMessage, channel: str) -> list[OutMessage]:
    """Process one inbound message and deliver the replies. Returns the replies."""
    customer = db.scalar(select(Customer).where(Customer.whatsapp_number == inm.phone))
    if customer is None:
        customer = Customer(whatsapp_number=inm.phone, channel=channel, name=None)
        db.add(customer)
        db.flush()
    customer.channel = channel
    conv = db.scalar(select(Conversation).where(Conversation.customer_id == customer.id))
    if conv is None:
        conv = Conversation(customer_id=customer.id, state=LANGUAGE_SELECTION, data={})
        db.add(conv)
        db.flush()
    prev_inbound = conv.last_inbound_at
    conv.last_inbound_at = utcnow()
    db.add(MessageLog(customer_id=customer.id, phone=inm.phone, direction="IN", channel=channel,
                      message_type=inm.kind, wa_message_id=inm.id, status="received",
                      content={"text": inm.text, "reply_id": inm.reply_id}))
    db.commit()

    ctx = Ctx(db, customer, conv, copy.deepcopy(conv.data or {}), prev_inbound)
    try:
        out = Engine().process(ctx, inm)
        _finish(ctx, out)
    except Exception:
        db.rollback()
        log.exception("conversation engine failure for %s", inm.phone)
        out = [OutMessage("text", t("err_generic", customer.language))]
    send_messages(db, customer, out)
    return out


def _finish(ctx: Ctx, out: list[OutMessage]) -> None:
    seen, opts = set(), []
    for m in out:  # every tappable option shown this turn (e.g. several product cards)
        for o in m.options:
            if o.id not in seen:
                seen.add(o.id)
                opts.append([o.id, o.title])
    ctx.data["last_options"] = opts
    ctx.conv.data = ctx.data
    ctx.db.commit()


# ======================================================================= engine
class Engine:
    # ---- helpers -------------------------------------------------------------
    def txt(self, ctx, key, **kw) -> OutMessage:
        return OutMessage("text", t(key, ctx.lang, **kw))

    def free_text(self, ctx, body: str) -> OutMessage:
        return OutMessage("text", body)

    def clear_draft(self, ctx):
        for k in DRAFT_KEYS:
            ctx.data.pop(k, None)
        ctx.data["history"] = []

    def goto(self, ctx, state: str, push: bool = True, prefix: list[OutMessage] | None = None):
        if push and ctx.conv.state != state and ctx.conv.state not in NO_HISTORY:
            hist = ctx.data.setdefault("history", [])
            hist.append(ctx.conv.state)
            del hist[:-15]
        ctx.conv.state = state
        return (prefix or []) + self.prompt(ctx, state)

    def after_field(self, ctx, next_state: str):
        """Move on; when editing from the summary, return to the summary instead."""
        if ctx.data.pop("editing", None):
            return self.goto(ctx, ORDER_REVIEW)
        return self.goto(ctx, next_state)

    # ---- main dispatcher -----------------------------------------------------
    def process(self, ctx: Ctx, inm: InMessage) -> list[OutMessage]:
        text = (inm.text or "").strip()
        low = _norm(text)
        state = ctx.state

        if inm.kind == "unsupported":
            return [self.txt(ctx, "unsupported")] + (self.prompt(ctx, state) if ctx.customer.language else [])

        m = re.fullmatch(r"(?:cancel|రద్దు)\s+(mf-\d{8}-\d{4,})", low)
        if m:
            return self.start_cancel_flow(ctx, m.group(1).upper())

        if ctx.customer.language is None and state != LANGUAGE_SELECTION:
            ctx.conv.state = LANGUAGE_SELECTION
            state = LANGUAGE_SELECTION
        if (state in ORDERING_STATES and ctx.prev_inbound is not None and
                utcnow() - ctx.prev_inbound > timedelta(minutes=get_settings().conversation_timeout_minutes)
                and not inm.reply_id):
            self.clear_draft(ctx)
            return [self.txt(ctx, "session_expired")] + self.goto(ctx, MAIN_MENU, push=False)

        if not inm.reply_id:
            if low in GREETINGS:
                if ctx.customer.language is None:
                    return self.welcome(ctx)
                self.clear_draft(ctx)
                return self.goto(ctx, MAIN_MENU, push=False)
            if low in CMD_LANG:
                return self.start_language_change(ctx)
            if low in CMD_MENU:
                self.clear_draft(ctx)
                return self.goto(ctx, MAIN_MENU, push=False)
            if low in CMD_RESTART:
                self.clear_draft(ctx)
                return self.start_order(ctx)
            if low in CMD_CANCEL:
                if state == PAYMENT_PENDING:
                    return self.start_cancel_flow(ctx, ctx.data.get("last_order"))
                if state in ORDERING_STATES:  # mid-order: cancels the draft, as before
                    return self.cancel_draft(ctx)
                return self.start_cancel_flow(ctx)  # otherwise: cancel a placed order (asks to confirm)
            if low in CMD_BACK:
                return self.go_back(ctx)

        if inm.reply_id in CANCEL_IDS and state != CANCEL_CONFIRM:  # old/duplicate button press
            return [self.txt(ctx, "cancel_stale")] + self.goto(ctx, MAIN_MENU, push=False)
        if state == ORDER_CONFIRMED and inm.reply_id == "confirm_order":
            return [self.txt(ctx, "already_placed", order_id=ctx.data.get("last_order", ""))]
        if state == HUMAN_SUPPORT and not inm.reply_id:
            return []  # human takes over; message is already logged for the admin
        choice = self.resolve_choice(ctx, inm, low)
        if choice is STALE and state != ORDER_CONFIRMED:
            return [self.txt(ctx, "unexpected")] + self.prompt(ctx, state)
        handler = getattr(self, "on_" + state.lower(), None)
        if handler is None:
            return self.goto(ctx, MAIN_MENU, push=False)
        return handler(ctx, None if choice is STALE else choice, text)

    def resolve_choice(self, ctx: Ctx, inm: InMessage, low: str):
        last = ctx.data.get("last_options") or []
        ids = [o[0] for o in last]
        if inm.reply_id:
            return inm.reply_id if inm.reply_id in ids else STALE
        digits = low.translate(TELUGU_DIGITS)
        if (ctx.state in OPTION_STATES and ctx.state not in NUMERIC_INPUT_STATES and digits.isdigit()
                and 1 <= int(digits) <= len(ids)):
            return ids[int(digits) - 1]
        for oid, title in last:
            if _norm(title) == low:
                return oid
        if ctx.state == LANGUAGE_SELECTION:
            if low in ("telugu", "తెలుగు"):
                return "lang_te"
            if low in ("english", "ఇంగ్లీష్"):
                return "lang_en"
        return None

    # ---- global commands -----------------------------------------------------
    def welcome(self, ctx):
        ctx.conv.state = LANGUAGE_SELECTION
        return [OutMessage("buttons", WELCOME, [Option("lang_te", "తెలుగు"), Option("lang_en", "English")])]

    def start_language_change(self, ctx):
        if ctx.state in ORDERING_STATES:
            ctx.data["lang_return"] = ctx.state
        ctx.conv.state = LANGUAGE_SELECTION
        return self.welcome(ctx)

    def go_back(self, ctx):
        hist = ctx.data.get("history") or []
        while hist:
            prev = hist.pop()
            if prev != ctx.state:
                ctx.data.pop("editing", None)
                return self.goto(ctx, prev, push=False)
        return self.goto(ctx, MAIN_MENU, push=False)

    def cancel_draft(self, ctx):
        self.clear_draft(ctx)
        return [self.txt(ctx, "draft_cancelled")] + self.goto(ctx, MAIN_MENU, push=False)

    # ---- customer cancellation of a placed order ------------------------------------
    ACTIVE = (AWAITING_PAYMENT, PENDING, ACCEPTED, DISPATCHED)

    def contact_phone(self, ctx) -> str:
        return get_setting(ctx.db, "contact_number") or "-"

    def start_cancel_flow(self, ctx, code: str | None = None):
        """'cancel' / 'cancel MF-...' : find the order, then ask the customer to confirm."""
        q = select(Order).where(Order.customer_id == ctx.customer.id)
        if code:
            order = ctx.db.scalar(q.where(Order.order_code == code))
            if order is None:
                return [self.txt(ctx, "cancel_order_not_found")]
            if order.status in (CANCELLED, REJECTED):
                return [self.txt(ctx, "cancel_already", order_id=code)]
            if order.status == DELIVERED:
                return [self.txt(ctx, "cancel_delivered", order_id=code, phone=self.contact_phone(ctx))]
            candidates = [order]
        else:
            candidates = list(ctx.db.scalars(q.where(Order.status.in_(self.ACTIVE)).order_by(Order.id.desc()).limit(10)))
            if not candidates:
                self.clear_draft(ctx)
                return [self.txt(ctx, "cancel_none")] + self.goto(ctx, MAIN_MENU, push=False)
        if len(candidates) == 1:
            return self.ask_cancel_confirm(ctx, candidates[0])
        ctx.conv.state = CANCEL_SELECT
        return self.p_cancel_select(ctx, candidates)

    def p_cancel_select(self, ctx, candidates=None):
        if candidates is None:
            candidates = list(ctx.db.scalars(select(Order).where(
                Order.customer_id == ctx.customer.id, Order.status.in_(self.ACTIVE)).order_by(Order.id.desc()).limit(10)))
        opts = [Option(f"co_{o.order_code}", o.order_code, f"₹{money(o.total)} · {fmt_date(o.delivery_date)}")
                for o in candidates]
        return [OutMessage("list", t("cancel_pick", ctx.lang), opts, button_label=t("choose", ctx.lang))]

    def on_cancel_select(self, ctx, choice, text):
        code = (choice or "")[3:] if (choice or "").startswith("co_") else None
        order = ctx.db.scalar(select(Order).where(Order.order_code == code, Order.customer_id == ctx.customer.id)) \
            if code else None
        if order is None:
            return [self.txt(ctx, "unexpected")] + self.p_cancel_select(ctx)
        return self.ask_cancel_confirm(ctx, order)

    def ask_cancel_confirm(self, ctx, order):
        if order.status == DISPATCHED:  # cannot be cancelled automatically: record the request, alert the family
            return self.finish_cancel(ctx, cancellation.customer_cancel_order(ctx.db, order.id))
        ctx.data["cancel_order"] = order.order_code
        ctx.conv.state = CANCEL_CONFIRM
        return self.p_cancel_confirm(ctx)

    def p_cancel_confirm(self, ctx):
        order = ctx.db.scalar(select(Order).where(Order.order_code == ctx.data.get("cancel_order", "")))
        if order is None:
            return self.goto(ctx, MAIN_MENU, push=False)
        paid = cancellation.paid_amount(order)
        extra = t("cancel_extra_paid", ctx.lang, amount=money(paid)) if paid else ""
        opts = [Option("cancel_yes", t("btn_cancel_yes", ctx.lang)), Option("cancel_no", t("btn_cancel_no", ctx.lang))]
        return [OutMessage("buttons", t("cancel_confirm_q", ctx.lang, order_id=order.order_code,
                                        total=money(order.total), extra=extra), opts)]

    def on_cancel_confirm(self, ctx, choice, text):
        order = ctx.db.scalar(select(Order).where(Order.order_code == ctx.data.get("cancel_order", ""),
                                                  Order.customer_id == ctx.customer.id))
        if choice == "cancel_no" or order is None:
            ctx.data.pop("cancel_order", None)
            msg = [self.txt(ctx, "cancel_kept", order_id=order.order_code)] if order is not None else []
            return msg + self.goto(ctx, MAIN_MENU, push=False)
        if choice != "cancel_yes":
            return [self.txt(ctx, "unexpected")] + self.p_cancel_confirm(ctx)
        return self.finish_cancel(ctx, cancellation.customer_cancel_order(ctx.db, order.id))

    def finish_cancel(self, ctx, res):
        """Turn the service outcome into the customer's message (their language), then back to the menu."""
        code, phone = res.order.order_code, self.contact_phone(ctx)
        ctx.data.pop("cancel_order", None)
        self.clear_draft(ctx)
        if res.outcome == "cancelled" and res.refund_amount:
            key, kw = "cancel_done_refund", {"amount": money(res.refund_amount)}
        elif res.outcome == "cancelled":
            key, kw = ("pay_cancelled" if res.order.payment_method == "ONLINE" else "cancel_done"), {}
        else:
            key, kw = {"already_cancelled": "cancel_already", "delivered": "cancel_delivered",
                       "dispatched_request": "cancel_dispatched", "dispatched_repeat": "cancel_dispatched_again"
                       }[res.outcome], {}
        return [OutMessage("text", t(key, ctx.lang, order_id=code, phone=phone, **kw))] + \
            self.goto(ctx, MAIN_MENU, push=False)

    def start_order(self, ctx):
        self.clear_draft(ctx)
        ctx.data["draft_id"] = uuid.uuid4().hex
        ctx.conv.state = MAIN_MENU
        return self.goto(ctx, PRODUCT_SELECTION)

    # ---- prompts ---------------------------------------------------------------
    def prompt(self, ctx: Ctx, state: str) -> list[OutMessage]:
        fn = getattr(self, "p_" + state.lower(), None)
        return fn(ctx) if fn else self.p_main_menu(ctx)

    def p_language_selection(self, ctx):
        return self.welcome(ctx)

    def p_main_menu(self, ctx):
        ctx.conv.state = MAIN_MENU
        name = (ctx.customer.name or "").split(" ")[0]
        title = t("menu_title_named", ctx.lang, name=name) if name else t("menu_title", ctx.lang)
        opts = [Option("menu_order", t("btn_order_now", ctx.lang)), Option("menu_prices", t("btn_prices", ctx.lang)),
                Option("menu_more", t("btn_more", ctx.lang))]
        return [OutMessage("buttons", title, opts)]

    def p_more_menu(self, ctx):
        opts = [Option("menu_contact", t("menu_contact", ctx.lang)), Option("menu_language", t("menu_language", ctx.lang))]
        return [OutMessage("list", t("more_title", ctx.lang), opts, button_label=t("choose", ctx.lang))]

    def product_card(self, ctx, p, orderable: bool) -> OutMessage:
        av = p.available_qty
        stock = t("stock_kg", ctx.lang, qty=qty_str(av)) if av > 0 else t("out_of_stock", ctx.lang)
        body = t("product_card", ctx.lang, name=p.name(ctx.lang), desc=p.description(ctx.lang),
                 price=money(p.price_per_kg), stock=stock)
        url = media_url(ctx.customer, p.image_path)
        if not orderable:
            return OutMessage("image", body, image_url=url) if url else OutMessage("text", body)
        return OutMessage("buttons", body, [Option(f"prod_{p.id}", t("btn_order_this", ctx.lang))], header_image=url)

    def p_product_selection(self, ctx):
        products = active_products(ctx.db)
        orderable = {p.id for p in orderable_products(ctx.db)}
        if not orderable:
            ctx.conv.state = MAIN_MENU
            return [self.txt(ctx, "no_products")] + self.p_main_menu(ctx)
        if len(products) <= 4:  # photo cards, each with its own "Order this" button
            return [self.txt(ctx, "choose_product")] + [self.product_card(ctx, p, p.id in orderable) for p in products]
        opts = [Option(f"prod_{p.id}", p.name(ctx.lang), f"₹{money(p.price_per_kg)} / kg")
                for p in products if p.id in orderable]
        return [OutMessage("list", t("choose_product", ctx.lang), opts, button_label=t("choose", ctx.lang))]

    def _product(self, ctx):
        return ctx.db.get(Product, ctx.data["product_id"]) if ctx.data.get("product_id") else None

    def p_quantity_selection(self, ctx):
        p = self._product(ctx)
        opts = []
        for q in (1, 2, 5, 10):
            if len(opts) < 3 and validate_quantity(p, Decimal(q)) is None:
                opts.append(Option(f"qty_{q}", t("qty_opt", ctx.lang, q=q, p=money(Decimal(q) * Decimal(p.price_per_kg)))))
        body = t("ask_quantity", ctx.lang, name=p.name(ctx.lang), price=money(p.price_per_kg))
        return [OutMessage("buttons", body, opts, header_image=media_url(ctx.customer, p.image_path))] if opts else \
            [OutMessage("text", body)]

    def p_delivery_date_selection(self, ctx):
        dates = delivery.available_dates(ctx.db, limit=9)
        if not dates:
            self.clear_draft(ctx)
            ctx.conv.state = MAIN_MENU
            return [self.txt(ctx, "no_dates")] + self.p_main_menu(ctx)
        opts = [Option(f"date_{o.row.date.isoformat()}", self.date_label(ctx, o.row.date),
                       t("left_few", ctx.lang, n=o.remaining) if o.remaining <= 5 else "") for o in dates]
        note = ctx.data.pop("_note", "")
        body = (note + "\n\n" if note else "") + t("ask_date", ctx.lang)
        return [OutMessage("list", body, opts, button_label=t("choose", ctx.lang))]

    def date_label(self, ctx, d: date) -> str:
        from app.utils import today_ist
        delta = (d - today_ist()).days
        word = t("day_today", ctx.lang) if delta == 0 else t("day_tomorrow", ctx.lang) if delta == 1 \
            else WEEKDAYS[ctx.lang][d.weekday()]
        return f"{word} · {fmt_date(d)}"

    def p_delivery_slot_selection(self, ctx):
        dd = ctx.db.scalar(select(DeliveryDate).where(DeliveryDate.date == date.fromisoformat(ctx.data["date"])))
        slots = delivery.slots_for_date(ctx.db, dd) if dd else []
        opts = [Option(f"slot_{s.id}", s.name(ctx.lang)) for s in slots]
        return [OutMessage("buttons" if len(opts) <= 3 else "list", t("ask_slot", ctx.lang), opts,
                           button_label=t("choose", ctx.lang))]

    def p_customer_name(self, ctx):
        return [self.free_text(ctx, t("ask_name", ctx.lang))]

    def p_phone_confirmation(self, ctx):  # legacy state, kept so old chats still work
        opts = [Option("phone_yes", t("yes_use", ctx.lang)), Option("phone_other", t("other_number", ctx.lang))]
        return [OutMessage("buttons", t("confirm_phone", ctx.lang, phone=display_phone(ctx.customer.whatsapp_number)),
                           opts)]

    def p_phone_entry(self, ctx):
        return [self.free_text(ctx, t("ask_phone", ctx.lang))]

    def p_alternative_phone(self, ctx):
        return [OutMessage("buttons", t("ask_alt", ctx.lang), [Option("skip", t("skip", ctx.lang))])]

    def p_village_selection(self, ctx):
        areas = delivery.active_areas(ctx.db)
        opts = [Option(f"area_{a.id}", a.name(ctx.lang),
                       t("delivery_charge_desc", ctx.lang, c=money(a.delivery_charge))
                       if a.delivery_charge else t("free_delivery", ctx.lang)) for a in areas[:10]]
        return [OutMessage("list", t("ask_village", ctx.lang), opts, button_label=t("choose", ctx.lang))]

    def p_delivery_address(self, ctx):
        return [self.free_text(ctx, t("ask_address", ctx.lang, name=(ctx.data.get("name") or "").split(" ")[0]))]

    def p_landmark(self, ctx):  # legacy state
        return [OutMessage("buttons", t("ask_landmark", ctx.lang), [Option("skip", t("skip", ctx.lang))])]

    # -- saved details (returning customers): taken from their most recent order
    def saved_details(self, ctx) -> dict | None:
        o = ctx.db.scalar(select(Order).where(Order.customer_id == ctx.customer.id).order_by(Order.id.desc()).limit(1))
        if o is None or o.area_id is None:
            return None
        area = ctx.db.get(DeliveryArea, o.area_id)
        if area is None or not area.is_active:
            return None
        return {"name": o.customer_name, "phone": o.contact_phone, "alt_phone": o.alt_phone, "area_id": o.area_id,
                "address": o.address, "landmark": o.landmark}

    def p_saved_details(self, ctx):
        sd = self.saved_details(ctx)
        if sd is None:
            return self.goto(ctx, CUSTOMER_NAME, push=False)
        area = ctx.db.get(DeliveryArea, sd["area_id"])
        addr = sd["address"] + (f", {sd['landmark']}" if sd["landmark"] else "") + f", {area.name(ctx.lang)}"
        opts = [Option("use_saved", t("btn_deliver_here", ctx.lang)), Option("change_saved", t("btn_change", ctx.lang))]
        return [OutMessage("buttons", t("saved_details", ctx.lang, name=sd["name"], phone=display_phone(sd["phone"]),
                                        address=addr), opts)]

    def on_saved_details(self, ctx, choice, text):
        if choice == "use_saved":
            sd = self.saved_details(ctx)
            if sd is None:
                return self.goto(ctx, CUSTOMER_NAME)
            ctx.data.update(sd)
            return self.details_done(ctx)
        if choice == "change_saved":
            return self.goto(ctx, CUSTOMER_NAME)
        return [self.txt(ctx, "unexpected")] + self.prompt(ctx, SAVED_DETAILS)

    def next_details(self, ctx):
        """After date/slot: one tap for returning customers, otherwise ask the name."""
        if ctx.data.pop("editing", None):
            return self.goto(ctx, ORDER_REVIEW)
        if self.saved_details(ctx) is not None:
            return self.goto(ctx, SAVED_DETAILS)
        return self.goto(ctx, CUSTOMER_NAME)

    def details_done(self, ctx):
        """Delivery details complete: choose payment (only if COD is possible) or review."""
        if ctx.data.pop("editing", None):
            return self.goto(ctx, ORDER_REVIEW)
        if self.cod_available(ctx):
            return self.goto(ctx, PAYMENT_METHOD)
        ctx.data.setdefault("payment_method", "ONLINE")
        return self.goto(ctx, ORDER_REVIEW)

    def cod_available(self, ctx) -> bool:
        """Check if COD is available for this customer considering all risk controls."""
        # Global and per-customer switches
        if get_setting(ctx.db, "cod_enabled").lower() != "true":
            return False
        if not ctx.customer.cod_allowed:
            return False
        
        # Area-based COD enable
        if ctx.customer.village_id:
            area = ctx.db.get(DeliveryArea, ctx.customer.village_id)
            if area and not area.cod_enabled:
                return False
        
        # First-order prepay requirement
        if get_setting(ctx.db, "cod_first_order_prepay").lower() == "true":
            past_orders = ctx.db.scalar(
                select(func.count(Order.id)).where(
                    Order.customer_id == ctx.customer.id,
                    Order.status.in_(["ACCEPTED", "DISPATCHED", "DELIVERED"])
                )
            )
            if (past_orders or 0) == 0:
                return False
        
        # Failed delivery penalty
        failed_limit = int(get_setting(ctx.db, "cod_failed_delivery_limit") or "2")
        if ctx.customer.cod_failed_deliveries >= failed_limit:
            return False
        
        # Per-order amount limit
        draft_total = Decimal("0")
        if ctx.data.get("product_id") and ctx.data.get("qty"):
            product = ctx.db.get(Product, ctx.data["product_id"])
            area = ctx.db.get(DeliveryArea, ctx.data.get("area_id"))
            if product and area:
                qty = Decimal(str(ctx.data["qty"]))
                draft_total = q2(qty * Decimal(product.price_per_kg)) + q2(area.delivery_charge)
        max_order = Decimal(get_setting(ctx.db, "cod_max_order_amount") or "2000")
        if draft_total and draft_total > max_order:
            return False
        
        # Monthly spending limit - check and reset if new month
        self._maybe_reset_monthly_cod(ctx)
        max_monthly = Decimal(get_setting(ctx.db, "cod_max_monthly_amount") or "5000")
        if ctx.customer.cod_total_this_month + draft_total > max_monthly:
            return False
        
        return True
    
    def cod_availability_reason(self, ctx) -> str | None:
        """Return i18n key explaining why COD is not available, or None if available."""
        if get_setting(ctx.db, "cod_enabled").lower() != "true":
            return None  # global off - don't show COD option at all
        if not ctx.customer.cod_allowed:
            return None  # per-customer off - don't show COD option at all
        
        # Area-based COD enable
        if ctx.customer.village_id:
            area = ctx.db.get(DeliveryArea, ctx.customer.village_id)
            if area and not area.cod_enabled:
                return "cod_limit_area_disabled"
        
        # First-order prepay requirement
        if get_setting(ctx.db, "cod_first_order_prepay").lower() == "true":
            past_orders = ctx.db.scalar(
                select(func.count(Order.id)).where(
                    Order.customer_id == ctx.customer.id,
                    Order.status.in_(["ACCEPTED", "DISPATCHED", "DELIVERED"])
                )
            )
            if (past_orders or 0) == 0:
                return "cod_limit_first_order"
        
        # Failed delivery penalty
        failed_limit = int(get_setting(ctx.db, "cod_failed_delivery_limit") or "2")
        if ctx.customer.cod_failed_deliveries >= failed_limit:
            return "cod_limit_failed_delivery"
        
        # Per-order amount limit
        draft_total = Decimal("0")
        if ctx.data.get("product_id") and ctx.data.get("qty"):
            product = ctx.db.get(Product, ctx.data["product_id"])
            area = ctx.db.get(DeliveryArea, ctx.data.get("area_id"))
            if product and area:
                qty = Decimal(str(ctx.data["qty"]))
                draft_total = q2(qty * Decimal(product.price_per_kg)) + q2(area.delivery_charge)
        max_order = Decimal(get_setting(ctx.db, "cod_max_order_amount") or "2000")
        if draft_total and draft_total > max_order:
            return "cod_limit_order_amount"
        
        # Monthly spending limit
        self._maybe_reset_monthly_cod(ctx)
        max_monthly = Decimal(get_setting(ctx.db, "cod_max_monthly_amount") or "5000")
        if ctx.customer.cod_total_this_month + draft_total > max_monthly:
            return "cod_limit_monthly"
        
        return None
    
    def _maybe_reset_monthly_cod(self, ctx) -> None:
        """Reset monthly COD total if we're in a new month."""
        from datetime import date
        today = date.today()
        if ctx.customer.cod_last_month_reset and ctx.customer.cod_last_month_reset.month != today.month:
            ctx.customer.cod_total_this_month = Decimal("0")
            ctx.customer.cod_last_month_reset = today
            ctx.db.commit()

    def p_payment_method(self, ctx):
        """Show payment method options. If COD not available, show only online with explanation."""
        cod_reason = self.cod_availability_reason(ctx)
        if cod_reason:
            # COD not available - show only online with explanation
            return [OutMessage("text", t(cod_reason, ctx.lang, max=money(get_settings().cod_max_order_amount))),
                    OutMessage("buttons", t("pay_method_q", ctx.lang), [Option("pay_online", t("btn_pay_online", ctx.lang))])]
        
        opts = [Option("pay_online", t("btn_pay_online", ctx.lang)), Option("pay_cod", t("btn_pay_cod", ctx.lang))]
        return [OutMessage("buttons", t("pay_method_q", ctx.lang), opts)]

    def p_payment_pending(self, ctx):
        order = ctx.db.scalar(select(Order).where(Order.order_code == ctx.data.get("last_order", "")))
        if order is None or order.payment is None:
            return self.goto(ctx, MAIN_MENU, push=False)
        return [self.pay_cta(ctx, order)]

    def p_cod_verification(self, ctx):
        order = ctx.db.scalar(select(Order).where(Order.order_code == ctx.data.get("last_order", "")))
        if order is None or order.payment_method != "COD" or order.status != "PENDING":
            return self.goto(ctx, MAIN_MENU, push=False)

        if order.cod_verification_method == "OTP":
            return [self.free_text(ctx, t("cod_verify_otp_prompt", ctx.lang))]
        elif order.cod_verification_method == "BUTTON":
            opts = [
                Option("cod_confirm_yes", t("btn_cod_confirm_yes", ctx.lang)),
                Option("cod_confirm_no", t("btn_cod_confirm_no", ctx.lang)),
            ]
            return [OutMessage("buttons", t("cod_verify_button", ctx.lang, order_id=order.order_code,
                                         farm=get_setting(ctx.db, "farm_name"),
                                         product=order.items[0].name(ctx.lang) if order.items else "",
                                         total=money(order.total), date=fmt_date(order.delivery_date)), opts)]
        return self.goto(ctx, MAIN_MENU, push=False)

    def pay_cta(self, ctx, order) -> OutMessage:
        """The payment link as a real "Pay ₹150" button (not a raw URL in a wall of text)."""
        p = order.payment
        return OutMessage("cta", t("pay_cta", ctx.lang, order_id=order.order_code, total=money(order.total),
                                   expiry=fmt_datetime(p.expires_at)),
                          cta_text=t("pay_cta_btn", ctx.lang, total=money(order.total)), cta_url=payments.pay_url(p),
                          footer=t("pay_cta_footer", ctx.lang))

    def p_order_review(self, ctx):
        d = ctx.data
        p, area = self._product(ctx), ctx.db.get(DeliveryArea, d["area_id"])
        qty = Decimal(str(d["qty"]))
        sub = q2(qty * Decimal(p.price_per_kg))
        charge = q2(area.delivery_charge)
        slot_part = ""
        if d.get("slot_id"):
            from app.models import DeliverySlot
            slot_part = " · " + ctx.db.get(DeliverySlot, d["slot_id"]).name(ctx.lang)
        address = d["address"] + (f", {d['landmark']}" if d.get("landmark") else "") + f", {area.name(ctx.lang)}"
        method = d.get("payment_method", "ONLINE")
        body = t("review_body", ctx.lang, name=d["name"], phone=display_phone(d["phone"]),
                 product=p.name(ctx.lang), qty=qty_str(qty), price=money(p.price_per_kg), subtotal=money(sub),
                 delivery=money(charge), total=money(sub + charge), address=address[:220],
                 date=fmt_date(date.fromisoformat(d["date"])), slot_part=slot_part,
                 payment=t("review_pay_" + method.lower(), ctx.lang))
        if d.get("alt_phone"):
            body += f"\n📞 {display_phone(d['alt_phone'])}"
        confirm_label = t("btn_confirm_pay" if method == "ONLINE" else "btn_confirm", ctx.lang)
        opts = [Option("confirm_order", confirm_label), Option("edit_order", t("btn_edit", ctx.lang)),
                Option("cancel_order", t("btn_cancel", ctx.lang))]
        question = t("confirm_q", ctx.lang)
        if len(body) + len(question) + 2 <= 1000:  # fits one WhatsApp message: card + buttons together
            return [OutMessage("buttons", f"{body}\n\n{question}", opts)]
        return [OutMessage("text", body), OutMessage("buttons", question, opts)]

    def p_edit_selection(self, ctx):
        keys = ["edit_product", "edit_qty", "edit_date", "edit_name", "edit_address", "edit_phone", "edit_alt"]
        if len(delivery.active_areas(ctx.db)) > 1:
            keys.append("edit_village")
        keys.append("edit_back")
        return [OutMessage("list", t("edit_q", ctx.lang), [Option(k, t(k, ctx.lang)) for k in keys],
                           button_label=t("choose", ctx.lang))]

    def p_order_confirmed(self, ctx):
        return self.p_main_menu(ctx)

    def p_human_support(self, ctx):
        return [self.txt(ctx, "human_support")]

    # ---- state handlers ------------------------------------------------------
    def on_language_selection(self, ctx, choice, text):
        if choice not in ("lang_te", "lang_en"):
            return self.welcome(ctx)
        ctx.customer.language = choice[-2:]
        back = ctx.data.pop("lang_return", None)
        if back and back in ORDERING_STATES:
            return [self.txt(ctx, "lang_changed")] + self.goto(ctx, back, push=False)
        self.clear_draft(ctx)
        return self.goto(ctx, MAIN_MENU, push=False)

    def on_main_menu(self, ctx, choice, text):
        if choice in ("menu_order", "menu_varieties"):  # varieties are browsed on the ordering cards
            return self.start_order(ctx)
        if choice == "menu_prices":
            return self.show_prices(ctx)
        if choice == "menu_more":
            return self.p_more_menu(ctx)
        if choice == "menu_contact":
            return self.show_contact(ctx)
        if choice == "menu_language":
            return self.start_language_change(ctx)
        return [self.txt(ctx, "unexpected")] + self.p_main_menu(ctx)

    def show_varieties(self, ctx):
        products = active_products(ctx.db)
        if not products:
            return [self.txt(ctx, "no_products")] + self.p_main_menu(ctx)
        out = []
        for p in products:
            av = p.available_qty
            stock = t("stock_kg", ctx.lang, qty=qty_str(av)) if av > 0 else t("out_of_stock", ctx.lang)
            body = t("product_card", ctx.lang, name=p.name(ctx.lang), desc=p.description(ctx.lang),
                     price=money(p.price_per_kg), stock=stock)
            url = media_url(ctx.customer, p.image_path)
            out.append(OutMessage("image", body, image_url=url) if url else OutMessage("text", body))
        return out + self.p_main_menu(ctx)

    def show_prices(self, ctx):
        lines = [t("prices_header", ctx.lang)]
        for p in active_products(ctx.db):
            av = p.available_qty
            stock = t("stock_short_in", ctx.lang, qty=qty_str(av)) if av > 0 else t("stock_short_out", ctx.lang)
            lines.append(t("price_line", ctx.lang, name=p.name(ctx.lang), price=money(p.price_per_kg), stock=stock))
        if len(lines) == 1:
            lines.append(t("no_products", ctx.lang))
        return [OutMessage("text", "\n".join(lines))] + self.p_main_menu(ctx)

    def show_contact(self, ctx):
        s = get_all_settings(ctx.db)
        ctx.conv.state = HUMAN_SUPPORT
        return [self.txt(ctx, "contact", farm=s["farm_name"], phone=s["contact_number"] or "-",
                         address=s["business_address"], hours=s["business_hours"])]

    def on_human_support(self, ctx, choice, text):
        return self.goto(ctx, MAIN_MENU, push=False)

    def on_product_selection(self, ctx, choice, text):
        if not (choice or "").startswith("prod_"):
            low = _norm(text)
            match = next((p for p in active_products(ctx.db) if low and (low == _norm(p.name_en) or low == _norm(p.name_te)
                                                                           or low in _norm(p.name_en))), None)
            if match is None:
                return [self.txt(ctx, "unexpected")] + self.prompt(ctx, PRODUCT_SELECTION)
            choice = f"prod_{match.id}"
        p = ctx.db.get(Product, int(choice[5:]))
        if p is None or not p.is_active:
            return [self.txt(ctx, "err_product")] + self.prompt(ctx, PRODUCT_SELECTION)
        ctx.data["product_id"] = p.id
        ctx.data.pop("qty", None)
        # product change always needs a fresh quantity; keep `editing` so we return to the summary after.
        return self.goto(ctx, QUANTITY_SELECTION)

    def accept_quantity(self, ctx, qty: Decimal):
        p = self._product(ctx)
        err = validate_quantity(p, qty)
        if err:
            code, c = err
            key = {"invalid": "qty_invalid", "no_decimal": "qty_no_decimal", "too_low": "qty_too_low",
                   "too_high": "qty_too_high", "no_stock": "qty_no_stock"}[code]
            kw = {k: qty_str(v) for k, v in c.items()}
            return [self.txt(ctx, key, **kw)] + self.prompt(ctx, ctx.state)
        ctx.data["qty"] = str(qty)
        if ctx.data.get("editing"):
            return self.after_field(ctx, DELIVERY_DATE_SELECTION)
        sub = q2(qty * Decimal(p.price_per_kg))
        ctx.data["_note"] = t("qty_ok", ctx.lang, qty=qty_str(qty), price=money(p.price_per_kg), sub=money(sub))
        return self.goto(ctx, DELIVERY_DATE_SELECTION)

    def on_quantity_selection(self, ctx, choice, text):
        if choice and choice.startswith("qty_") and choice[4:].isdigit():
            return self.accept_quantity(ctx, Decimal(choice[4:]))
        qty = parse_decimal(text)  # any typed number is a quantity in kg (also covers the old "custom" button)
        if qty is None:
            return [self.txt(ctx, "qty_invalid")] + self.prompt(ctx, QUANTITY_SELECTION)
        return self.accept_quantity(ctx, qty)

    def on_quantity_custom(self, ctx, choice, text):
        qty = parse_decimal(text)
        if qty is None:
            return [self.txt(ctx, "qty_invalid")] + self.prompt(ctx, QUANTITY_CUSTOM)
        return self.accept_quantity(ctx, qty)

    def on_delivery_date_selection(self, ctx, choice, text):
        if not (choice or "").startswith("date_"):
            return [self.txt(ctx, "unexpected")] + self.prompt(ctx, DELIVERY_DATE_SELECTION)
        d = date.fromisoformat(choice[5:])
        dd = delivery.get_bookable_date(ctx.db, d)
        if dd is None:
            return [self.txt(ctx, "err_date")] + self.prompt(ctx, DELIVERY_DATE_SELECTION)
        ctx.data["date"] = d.isoformat()
        ctx.data.pop("slot_id", None)
        if delivery.slots_for_date(ctx.db, dd):
            return self.goto(ctx, DELIVERY_SLOT_SELECTION)
        return self.next_details(ctx)

    def on_delivery_slot_selection(self, ctx, choice, text):
        if not (choice or "").startswith("slot_"):
            return [self.txt(ctx, "unexpected")] + self.prompt(ctx, DELIVERY_SLOT_SELECTION)
        dd = ctx.db.scalar(select(DeliveryDate).where(DeliveryDate.date == date.fromisoformat(ctx.data["date"])))
        slot = next((s for s in delivery.slots_for_date(ctx.db, dd) if f"slot_{s.id}" == choice), None)
        if slot is None:
            return [self.txt(ctx, "err_slot")] + self.prompt(ctx, DELIVERY_SLOT_SELECTION)
        ctx.data["slot_id"] = slot.id
        return self.next_details(ctx)

    def on_customer_name(self, ctx, choice, text):
        name = " ".join(text.split())
        if len(name) < 2 or len(name) > 80 or name.isdigit():
            return [self.txt(ctx, "name_invalid")]
        ctx.data["name"] = name
        ctx.data.setdefault("phone", ctx.customer.whatsapp_number)  # the WhatsApp number; editable on the summary
        ctx.data.setdefault("alt_phone", None)
        if ctx.data.get("editing"):
            return self.goto(ctx, ORDER_REVIEW) if ctx.data.pop("editing", None) else []
        areas = delivery.active_areas(ctx.db)
        if not areas:
            return [self.txt(ctx, "err_area")] + self.goto(ctx, MAIN_MENU, push=False)
        if len(areas) == 1:  # only one village is served: no question needed
            ctx.data["area_id"] = areas[0].id
            return self.goto(ctx, DELIVERY_ADDRESS)
        return self.goto(ctx, VILLAGE_SELECTION)

    def on_phone_confirmation(self, ctx, choice, text):
        if choice == "phone_yes":
            ctx.data["phone"] = ctx.customer.whatsapp_number
            return self.after_field(ctx, ALTERNATIVE_PHONE)
        if choice == "phone_other":
            return self.goto(ctx, PHONE_ENTRY)
        return [self.txt(ctx, "unexpected")] + self.prompt(ctx, PHONE_CONFIRMATION)

    def on_phone_entry(self, ctx, choice, text):
        phone = normalize_indian_mobile(text)
        if not phone:
            return [self.txt(ctx, "phone_invalid")]
        ctx.data["phone"] = phone
        return self.after_field(ctx, ALTERNATIVE_PHONE)

    def on_alternative_phone(self, ctx, choice, text):
        if choice == "skip":
            ctx.data["alt_phone"] = None
        else:
            phone = normalize_indian_mobile(text)
            if not phone:
                return [self.txt(ctx, "phone_invalid")] + self.prompt(ctx, ALTERNATIVE_PHONE)
            ctx.data["alt_phone"] = phone
        return self.after_field(ctx, VILLAGE_SELECTION)

    def on_village_selection(self, ctx, choice, text):
        if not (choice or "").startswith("area_"):
            return [self.txt(ctx, "unexpected")] + self.prompt(ctx, VILLAGE_SELECTION)
        area = ctx.db.get(DeliveryArea, int(choice[5:]))
        if area is None or not area.is_active:
            return [self.txt(ctx, "err_area")] + self.prompt(ctx, VILLAGE_SELECTION)
        ctx.data["area_id"] = area.id
        return self.after_field(ctx, DELIVERY_ADDRESS)

    def on_delivery_address(self, ctx, choice, text):
        addr = " ".join(text.split())
        if len(addr) < 8:
            return [self.txt(ctx, "address_short")]
        ctx.data["address"] = addr[:300]
        ctx.data["landmark"] = None  # the landmark is part of the single address message now
        return self.details_done(ctx)

    def on_landmark(self, ctx, choice, text):
        ctx.data["landmark"] = None if choice == "skip" else " ".join(text.split())[:150] or None
        was_editing = ctx.data.pop("editing", None)
        if not was_editing and self.cod_available(ctx):
            return self.goto(ctx, PAYMENT_METHOD)
        ctx.data.setdefault("payment_method", "ONLINE")
        return self.goto(ctx, ORDER_REVIEW)

    def on_payment_method(self, ctx, choice, text):
        if choice not in ("pay_online", "pay_cod"):
            return [self.txt(ctx, "unexpected")] + self.prompt(ctx, PAYMENT_METHOD)
        if choice == "pay_cod":
            cod_reason = self.cod_availability_reason(ctx)
            if cod_reason:
                return [self.txt(ctx, cod_reason, max=money(get_settings().cod_max_order_amount))] + self.prompt(ctx, PAYMENT_METHOD)
        ctx.data["payment_method"] = "COD" if choice == "pay_cod" else "ONLINE"
        return self.goto(ctx, ORDER_REVIEW)

    def on_payment_pending(self, ctx, choice, text):
        if choice == "cancel_payment":
            return self.cancel_payment(ctx)
        if choice == "to_menu":
            return self.goto(ctx, MAIN_MENU, push=False)
        # Anything else ("I have paid", a screenshot caption ...) is never believed: ask the gateway.
        order = ctx.db.scalar(select(Order).where(Order.order_code == ctx.data.get("last_order", "")))
        if order is not None and order.payment is not None:
            payments.sync_payment(ctx.db, order.payment.id)
            ctx.db.refresh(ctx.conv)
            if ctx.conv.state != PAYMENT_PENDING:  # verified paid / closed: the notification was already sent
                ctx.data = copy.deepcopy(ctx.conv.data or {})
                return []
        return self.prompt(ctx, PAYMENT_PENDING)

    def cancel_payment(self, ctx, order=None):
        order = order or ctx.db.scalar(select(Order).where(Order.order_code == ctx.data.get("last_order", "")))
        if order is None:
            return self.goto(ctx, MAIN_MENU, push=False)
        return self.finish_cancel(ctx, cancellation.customer_cancel_order(ctx.db, order.id))

    def on_cod_verification(self, ctx, choice, text):
        """Handle COD verification via OTP or button."""
        order = ctx.db.scalar(select(Order).where(Order.order_code == ctx.data.get("last_order", "")))
        if order is None or order.payment_method != "COD" or order.status != "PENDING":
            return self.goto(ctx, MAIN_MENU, push=False)

        # Check if verification expired
        if order.cod_verification_expires_at and utcnow() > order.cod_verification_expires_at:
            self.clear_draft(ctx)
            ctx.conv.state = MAIN_MENU
            return [self.txt(ctx, "cod_verify_expired")] + self.goto(ctx, MAIN_MENU, push=False)

        if order.cod_verification_method == "OTP":
            # Expect numeric OTP input
            digits = text.translate(TELUGU_DIGITS)
            if not digits.isdigit() or len(digits) != 4:
                return [self.txt(ctx, "cod_verify_otp_prompt")] + self.prompt(ctx, COD_VERIFICATION)
            try:
                verify_otp(ctx.db, order, digits)
            except CODVerificationError as e:
                if e.code == "invalid_otp":
                    remaining = MAX_ATTEMPTS - order.cod_verification_attempts
                    return [self.txt(ctx, "cod_verify_invalid_otp", remaining=remaining)] + self.prompt(ctx, COD_VERIFICATION)
                if e.code == "max_attempts":
                    self.clear_draft(ctx)
                    ctx.conv.state = MAIN_MENU
                    return [self.txt(ctx, "cod_verify_max_attempts")] + self.goto(ctx, MAIN_MENU, push=False)
                if e.code == "expired":
                    self.clear_draft(ctx)
                    ctx.conv.state = MAIN_MENU
                    return [self.txt(ctx, "cod_verify_expired")] + self.goto(ctx, MAIN_MENU, push=False)
                return [self.txt(ctx, "unexpected")] + self.prompt(ctx, COD_VERIFICATION)
            # Verified successfully
            self.clear_draft(ctx)
            ctx.conv.state = ORDER_CONFIRMED
            return [self.txt(ctx, "cod_verify_confirmed", order_id=order.order_code)]

        elif order.cod_verification_method == "BUTTON":
            # Handle button press
            if choice == "cod_confirm_yes":
                try:
                    verify_button(ctx.db, order, True)
                except CODVerificationError as e:
                    if e.code == "expired":
                        self.clear_draft(ctx)
                        ctx.conv.state = MAIN_MENU
                        return [self.txt(ctx, "cod_verify_expired")] + self.goto(ctx, MAIN_MENU, push=False)
                    return [self.txt(ctx, "unexpected")] + self.prompt(ctx, COD_VERIFICATION)
                self.clear_draft(ctx)
                ctx.conv.state = ORDER_CONFIRMED
                return [self.txt(ctx, "cod_verify_confirmed", order_id=order.order_code)]
            elif choice == "cod_confirm_no":
                try:
                    verify_button(ctx.db, order, False)
                except CODVerificationError:
                    pass
                self.clear_draft(ctx)
                ctx.conv.state = MAIN_MENU
                return [self.txt(ctx, "cod_verify_declined", order_id=order.order_code)] + self.goto(ctx, MAIN_MENU, push=False)
            return [self.txt(ctx, "unexpected")] + self.prompt(ctx, COD_VERIFICATION)

        return self.prompt(ctx, COD_VERIFICATION)

    def on_order_review(self, ctx, choice, text):
        if choice == "edit_order":
            return self.goto(ctx, EDIT_SELECTION)
        if choice == "cancel_order":
            return self.cancel_draft(ctx)
        if choice == "confirm_order":
            return self.confirm(ctx)
        return [self.txt(ctx, "unexpected")] + self.prompt(ctx, ORDER_REVIEW)

    EDIT_TARGETS = {"edit_product": PRODUCT_SELECTION, "edit_qty": QUANTITY_SELECTION,
                    "edit_date": DELIVERY_DATE_SELECTION, "edit_name": CUSTOMER_NAME,
                    "edit_phone": PHONE_ENTRY, "edit_village": VILLAGE_SELECTION,
                    "edit_address": DELIVERY_ADDRESS, "edit_landmark": LANDMARK,
                    "edit_alt": ALTERNATIVE_PHONE}

    def on_edit_selection(self, ctx, choice, text):
        if choice == "edit_back":
            return self.goto(ctx, ORDER_REVIEW)
        target = self.EDIT_TARGETS.get(choice)
        if not target:
            return [self.txt(ctx, "unexpected")] + self.prompt(ctx, EDIT_SELECTION)
        ctx.data["editing"] = True
        return self.goto(ctx, target)

    def on_order_confirmed(self, ctx, choice, text):
        return self.goto(ctx, MAIN_MENU, push=False)

    # ---- confirmation ----------------------------------------------------------
    def confirm(self, ctx):
        d = ctx.data
        method = d.get("payment_method", "ONLINE")
        if method == "COD" and not self.cod_available(ctx):
            d["payment_method"] = method = "ONLINE"  # COD was switched off meanwhile
        draft = {k: d.get(k) for k in ("product_id", "qty", "date", "slot_id", "name", "phone", "alt_phone",
                                       "area_id", "address", "landmark")}
        draft["idempotency_key"] = f"{ctx.customer.id}:{d.get('draft_id') or uuid.uuid4().hex}"
        try:
            order, created = create_order(ctx.db, ctx.customer, draft, language=ctx.lang,
                                          channel=ctx.customer.channel, payment_method=method)
        except OrderError as e:
            return self.confirm_failed(ctx, e)
        if method == "COD":
            # Start automated verification instead of waiting for admin call
            from app.services.cod_verification import start_verification
            try:
                start_verification(ctx.db, order, method="BUTTON")  # Default to button confirmation
            except Exception as exc:
                log.error("Failed to start COD verification for %s: %s", order.order_code, exc)
            if created:
                notifications.notify_admin_new_order(ctx.db, order)
            self.clear_draft(ctx)
            ctx.data["last_order"] = order.order_code
            ctx.conv.state = COD_VERIFICATION
            return self.prompt(ctx, COD_VERIFICATION)
        return self.begin_payment(ctx, order, created)

    def begin_payment(self, ctx, order, created: bool):
        """Online order: stock is held; create the gateway checkout and send the secure payment link."""
        if created or order.payment is None:
            try:
                payments.start_checkout(ctx.db, order)
            except (payments.PaymentError, GatewayError) as exc:
                log.error("online payment could not be started for %s: %s", order.order_code, exc)
                payments.abort_unpaid_order(ctx.db, order, f"Could not start online payment: {str(exc)[:150]}")
                self.clear_draft(ctx)
                return [self.txt(ctx, "pay_unavailable")] + self.goto(ctx, MAIN_MENU, push=False)
        ctx.db.refresh(order)
        p = order.payment
        self.clear_draft(ctx)
        ctx.data["last_order"] = order.order_code
        ctx.conv.state = PAYMENT_PENDING
        return [self.pay_cta(ctx, order)]

    def confirm_failed(self, ctx, e: OrderError):
        ctx.data["editing"] = True
        if e.code == "not_accepting":
            self.clear_draft(ctx)
            return [self.txt(ctx, "not_accepting")] + self.goto(ctx, MAIN_MENU, push=False)
        if e.code == "insufficient_stock":
            return [self.txt(ctx, "qty_no_stock", avail=qty_str(e.ctx["avail"]))] + self.goto(ctx, QUANTITY_SELECTION)
        if e.code == "invalid_quantity":
            return self.goto(ctx, QUANTITY_SELECTION)
        if e.code == "product_unavailable":
            return [self.txt(ctx, "err_product")] + self.goto(ctx, PRODUCT_SELECTION)
        if e.code == "date_unavailable":
            return [self.txt(ctx, "err_date")] + self.goto(ctx, DELIVERY_DATE_SELECTION)
        if e.code == "slot_unavailable":
            return [self.txt(ctx, "err_slot")] + self.goto(ctx, DELIVERY_DATE_SELECTION)
        if e.code == "area_unavailable":
            return [self.txt(ctx, "err_area")] + self.goto(ctx, VILLAGE_SELECTION)
        return [self.txt(ctx, "err_generic")] + self.goto(ctx, ORDER_REVIEW)

