"""COD order verification via WhatsApp (OTP or button confirmation)."""
import logging
import random
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Order
from app.services.messaging import OutMessage, Option, send_messages
from app.services.notifications import _send
from app.utils import utcnow

log = logging.getLogger("mango.cod_verification")

VERIFICATION_EXPIRY = timedelta(hours=2)
MAX_ATTEMPTS = 3


class CODVerificationError(Exception):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


def generate_otp() -> str:
    return f"{random.randint(1000, 9999):04d}"


def start_verification(db: Session, order: Order, method: str = "BUTTON") -> None:
    """Start COD verification for an order. Sends OTP or confirmation button to customer."""
    if order.payment_method != "COD":
        raise CODVerificationError("not_cod", "Order is not COD")
    if order.status != "PENDING":
        raise CODVerificationError("wrong_status", f"Order status is {order.status}, expected PENDING")
    if order.cod_verified_at:
        raise CODVerificationError("already_verified", "Order already verified")

    order.cod_verification_method = method
    order.cod_verification_sent_at = utcnow()
    order.cod_verification_expires_at = utcnow() + VERIFICATION_EXPIRY
    order.cod_verification_attempts = 0

    if method == "OTP":
        order.cod_verification_code = generate_otp()
    else:
        order.cod_verification_code = None

    db.commit()
    _send_verification(db, order)


def _send_verification(db: Session, order: Order) -> None:
    """Send verification message to customer via WhatsApp."""
    from app.i18n import t
    from app.services.core import get_setting
    from app.utils import fmt_date, money

    lang = order.language
    item = order.items[0] if order.items else None
    farm = get_setting(db, "farm_name")

    if order.cod_verification_method == "OTP":
        text = t("cod_verify_otp", lang, order_id=order.order_code, otp=order.cod_verification_code,
                 farm=farm, product=item.name(lang) if item else "", total=money(order.total),
                 date=fmt_date(order.delivery_date))
    else:
        text = t("cod_verify_button", lang, order_id=order.order_code,
                 farm=farm, product=item.name(lang) if item else "", total=money(order.total),
                 date=fmt_date(order.delivery_date))

    _send(db, order, text)


def verify_otp(db: Session, order: Order, otp: str) -> bool:
    """Verify OTP entered by customer. Returns True if successful."""
    if order.cod_verification_method != "OTP":
        raise CODVerificationError("wrong_method", "Order uses button verification, not OTP")
    if not order.cod_verification_code:
        raise CODVerificationError("no_code", "No OTP was sent")
    if utcnow() > order.cod_verification_expires_at:
        raise CODVerificationError("expired", "Verification code has expired")

    order.cod_verification_attempts += 1
    db.commit()

    if otp == order.cod_verification_code:
        _mark_verified(db, order)
        return True

    if order.cod_verification_attempts >= MAX_ATTEMPTS:
        _mark_failed(db, order, "max_attempts")
        raise CODVerificationError("max_attempts", "Too many failed attempts")

    db.commit()
    raise CODVerificationError("invalid_otp", "Invalid code. Try again.")


def verify_button(db: Session, order: Order, confirmed: bool) -> bool:
    """Handle button confirmation from customer."""
    if order.cod_verification_method != "BUTTON":
        raise CODVerificationError("wrong_method", "Order uses OTP verification")
    if utcnow() > order.cod_verification_expires_at:
        raise CODVerificationError("expired", "Verification link has expired")

    if confirmed:
        _mark_verified(db, order)
        return True
    else:
        _mark_failed(db, order, "customer_declined")
        return False


def _mark_verified(db: Session, order: Order) -> None:
    """Mark order as verified and move to ACCEPTED status."""
    from app.services.orders import change_status, ACCEPTED
    from app.services.notifications import notify_admin_new_order

    order.cod_verified_at = utcnow()
    order.cod_verification_code = None
    
    # Update customer's monthly COD spending
    if order.customer:
        order.customer.cod_total_this_month = Decimal(order.customer.cod_total_this_month or 0) + order.total
    
    db.commit()

    change_status(db, order, ACCEPTED, "Verified by customer via WhatsApp", actor="customer", cancelled_by="CUSTOMER")
    notify_admin_new_order(db, order)
    log.info("COD order %s verified by customer", order.order_code)


def _mark_failed(db: Session, order: Order, reason: str) -> None:
    """Mark verification as failed and cancel the order."""
    from app.services.orders import change_status, CANCELLED

    order.cod_verification_code = None
    db.commit()

    change_status(db, order, CANCELLED, f"COD verification failed: {reason}", actor="customer", cancelled_by="CUSTOMER")
    log.info("COD order %s cancelled: %s", order.order_code, reason)


def resend_verification(db: Session, order: Order) -> None:
    """Resend verification (new OTP or same button). Admin-triggered."""
    if order.payment_method != "COD" or order.status != "PENDING":
        raise CODVerificationError("not_eligible", "Order not eligible for verification resend")

    if order.cod_verification_method == "OTP":
        order.cod_verification_code = generate_otp()
    order.cod_verification_sent_at = utcnow()
    order.cod_verification_expires_at = utcnow() + VERIFICATION_EXPIRY
    order.cod_verification_attempts = 0
    db.commit()
    _send_verification(db, order)


def check_expired_verifications(db: Session, limit: int = 50) -> int:
    """Background task: cancel orders where verification expired."""
    from app.services.orders import change_status, CANCELLED

    expired = db.scalars(
        select(Order).where(
            Order.payment_method == "COD",
            Order.status == "PENDING",
            Order.cod_verification_expires_at.is_not(None),
            Order.cod_verification_expires_at < utcnow()
        ).limit(limit)
    ).all()

    for order in expired:
        try:
            change_status(db, order, CANCELLED, "COD verification expired - no response from customer",
                          actor="system", cancelled_by="SYSTEM")
            log.info("Auto-cancelled expired COD order %s", order.order_code)
        except Exception:
            log.exception("Failed to auto-cancel expired COD order %s", order.order_code)
            db.rollback()

    return len(expired)