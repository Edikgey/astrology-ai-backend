"""Lava adapter. Provider HTTP calls precede short, User-locked transactions."""
import hashlib
import hmac
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from database.queries import User, BillingEvent, LavaCheckout, QuestionPack
from modules import lava_client as api
from modules import offers
from modules.subscription_access import apply_subscription_access
from modules.usage import locked_user, add_months
from modules.plans import effective_plan
from modules.billing_conflicts import conflict_for, record_conflict, locked_billing_user
from modules.product_analytics import capture_payment_failure

logger = logging.getLogger(__name__)
# Refusal lines get their own logger: this module's logger stays the financial reconciliation trail only.
refusal_logger = logging.getLogger("lava.refusals")

EVENTS = {"payment.success", "payment.failed", "subscription.recurring.payment.success",
          "subscription.recurring.payment.failed", "subscription.cancelled", "refund.success", "chargeback.initiated"}
FINANCIAL = {"refund.success", "chargeback.initiated"}

# Refusal texts. While a payment outcome is unknown, never invite another attempt.
CHECKOUT_PENDING = ("Проверяем оплату. Не оплачивайте повторно — обновите страницу через минуту. "
                    "Если сообщение повторится, напишите в поддержку: lunariaai.support@gmail.com.")
CHECKOUT_UNKNOWN = ("Не удалось открыть или проверить оплату. Не оплачивайте повторно — обновите страницу через минуту. "
                    "Если ошибка повторится, напишите в поддержку: lunariaai.support@gmail.com.")
HAS_SUBSCRIPTION = ("Оплата в рублях для этого аккаунта недоступна: у него уже есть подписка или оплата через Stripe. "
                    "Чтобы сменить способ оплаты, напишите в поддержку: lunariaai.support@gmail.com.")
NO_LAVA_SUBSCRIPTION = "У аккаунта нет подписки через Lava.top — отключать нечего. Обновите страницу."
CREATION_UNCLEAR = "Создание оплаты ожидает проверки. Обратитесь в поддержку перед повторной оплатой."

# Closed reason codes of a refused webhook delivery or checkout reconciliation (LAVA-HOOK-400 DESIGN §2.1).
REFUSAL_REASONS = frozenset({
    "event_invalid", "binding_pending", "checkout_mismatch", "pack_mismatch", "pack_pending",
    "subscription_id", "subscription_buyer", "subscription_periodicity", "subscription_status",
    "subscription_dates", "subscription_payments", "subscription_amount", "confirmation_pending",
    "paid_period_missing", "record_invalid", "provider_unavailable", "invoice_invalid", "unclassified"})


# Documented `Periodicity` values (LAVA-PERIOD DESIGN §2): a journal line names one of these, null or "other".
LAVA_PERIODICITIES = frozenset({"ONE_TIME", "MONTHLY", "PERIOD_90_DAYS", "PERIOD_180_DAYS", "PERIOD_YEAR"})
# Calendar months of a saved Lava term (DECISIONS 65): the paid end when Lava shows no usable `expiredAt`.
TERM_MONTHS = {"MONTHLY": 1, "PERIOD_YEAR": 12}

# An unpaid link is handed out again only while young; its Lava page may die later (LAVA-RELINK DESIGN §2, §8).
# Ages use the server clock that wrote created_at (datetime.utcnow), never Lava's time.
LINK_REUSE = timedelta(minutes=10)
STALE_IN_PROGRESS = timedelta(minutes=60)  # an abandoned bank session ends well before this


def fresh_link(created_at):
    return created_at > datetime.utcnow() - LINK_REUSE


def replaceable(status, created_at):
    """An unpaid invoice that may be left payable and replaced by a new one: NEW, or IN_PROGRESS long abandoned."""
    return status == "NEW" or (status == "IN_PROGRESS" and created_at <= datetime.utcnow() - STALE_IN_PROGRESS)


class Refused(ValueError):
    """A failed check with its reason code; only the code and closed `fields` are ever logged, never a message."""

    def __init__(self, reason, **fields):
        super().__init__(reason)
        self.reason = reason
        self.fields = fields  # closed values only, set by snapshot() on the periodicity check


class Pending(HTTPException):
    """503: Lava has not confirmed yet, so the delivery stays retryable; carries its reason code."""

    def __init__(self, detail, reason):
        super().__init__(503, detail)
        self.reason = reason


def closed_reason(reason):
    return reason if reason in REFUSAL_REASONS else "unclassified"


def closed_periodicity(value):
    """A periodicity for a journal line: a documented value as is, None as null, anything else "other"."""
    if value is None:
        return None
    return value if isinstance(value, str) and value in LAVA_PERIODICITIES else "other"


def webhook_refused(body, http_status, reason, fields=None):
    """One line per refused delivery: event type, status, reason and closed `fields` (no ids, email, amounts or body)."""
    kind = (body.get("event_type") or body.get("eventType")) if isinstance(body, dict) else None
    refusal_logger.warning("Lava webhook refused %s", json.dumps({
        "event_type": kind if isinstance(kind, str) and kind in EVENTS else "other",
        "http_status": http_status, "reason": closed_reason(reason), **(fields or {})}))


def subscription_amount(periodicity):
    return offers.LAVA_RUB[offers.LAVA_SUBSCRIPTIONS[periodicity]]


def pays_saved_term(paid, periodicity):
    """The latest completed payment is the saved term's price in RUB; one check for both snapshot() stages."""
    return Decimal(str(paid[1]["amount"])) == subscription_amount(periodicity) and paid[1]["currency"] == "RUB"


def owns_checkout(db, user, checkout):
    # Historical superseded/abandoned attempts are still payable externally.
    if user.payment_provider not in (None, "lava"):
        return False
    if user.provider_subscription_id in (None, checkout.contract_id):
        return True
    # Same-provider resubscribe is allowed only from a new server checkout after
    # the old access ended; completed/late old contracts cannot reclaim ownership.
    primary = db.query(LavaCheckout).filter_by(user_id=user.id, contract_id=user.provider_subscription_id).first()
    return (checkout.state == "ready" and effective_plan(user) == "free"
            and user.subscription_status in ("canceled", "failed") and primary is not None
            and primary.updated_at is not None and checkout.created_at > primary.updated_at)


def email(value):
    if not isinstance(value, str) or "@" not in value or len(value) > 320:
        raise ValueError("Invalid buyer")
    return value


def utc(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("Timezone required")
    return result.astimezone(timezone.utc).replace(tzinfo=None)


def verify(headers):
    secret = os.getenv("LAVA_WEBHOOK_SECRET", "")
    if not 32 <= len(secret) <= 80:
        raise HTTPException(503, "Webhook is not configured")
    if not hmac.compare_digest(headers.get("x-api-key", "").encode(), secret.encode()):
        raise HTTPException(401, "Invalid webhook authentication")


def reconcile_checkout(db, user_id):
    """Refresh this provider's attempt before reuse. Other providers stay free.

    Returns (checkout_id, Lava status) when the latest attempt is open and unpaid (NEW/IN_PROGRESS), else None."""
    user = locked_user(db, user_id)
    if user.plan == "premium" or user.subscription_status in ("active", "past_due", "paused", "trialing"):
        db.rollback()
        return
    checkout = db.query(LavaCheckout).filter_by(user_id=user_id).filter(
        LavaCheckout.state.in_(("creating", "ready", "failed"))).order_by(LavaCheckout.created_at.desc()).first()
    if not checkout:
        db.rollback()
        return
    binding, contract, buyer, periodicity = checkout.id, checkout.contract_id, checkout.buyer_email, checkout.periodicity
    db.rollback()
    if not contract:
        raise HTTPException(409, CHECKOUT_PENDING)
    invoice = api.request("GET", "/api/v2/invoices/" + contract)
    try:
        if api.external_id(invoice["id"]) != contract or invoice["buyer"]["email"] != buyer:
            raise ValueError()
        status = invoice["status"]
        if status not in ("NEW", "IN_PROGRESS", "COMPLETED", "FAILED"):
            raise ValueError()
        state = snapshot(SimpleNamespace(contract_id=contract, buyer_email=buyer, periodicity=periodicity)) if status == "FAILED" else None
    except (ValueError, KeyError, TypeError, AttributeError, InvalidOperation) as error:
        # snapshot() names its failed check; anything else failed on the invoice read above.
        refusal_logger.warning("Lava checkout refused %s", json.dumps({
            "reason": closed_reason(getattr(error, "reason", "invoice_invalid")), **getattr(error, "fields", {})}))
        raise HTTPException(502, CHECKOUT_UNKNOWN) from None
    user = locked_user(db, user_id)
    checkout = db.get(LavaCheckout, binding)
    db.refresh(checkout)
    if user.plan == "premium" or checkout.paid_at or checkout.state == "completed":
        db.rollback()
        raise HTTPException(409, "Подписка уже оплачена — повторная оплата не нужна. Обновите страницу через минуту.")
    if checkout.state not in ("creating", "ready", "failed"):
        db.rollback()
        return
    if status == "FAILED" and state and not state["paid"] and state["status"] == "FAILED":
        checkout.state = "failed"
        # Older deployments assigned billing ownership even for an unpaid failure.
        if (user.payment_provider == "lava" and user.provider_subscription_id == contract
                and user.subscription_status == "failed"):
            user.payment_provider = user.provider_subscription_id = user.provider_customer_id = None
            user.subscription_status = None
        db.commit()
        return
    db.rollback()
    if status == "COMPLETED" or (state and state["paid"]):
        raise HTTPException(409, CHECKOUT_PENDING)
    if checkout.state == "failed" or status == "FAILED":
        raise HTTPException(409, CHECKOUT_PENDING)
    return binding, status


def create_checkout(db, user_id, product="premium_month"):
    target = offers.require("lava", product)  # unset options refuse before any provider call
    if product == "question_pack":
        return create_pack_checkout(db, user_id, target)
    offer, returns = api.config()
    returns = api.product_returns(returns, product)
    offer, periodicity = target or offer, offers.LAVA_PERIODICITY[product]
    binding = replace = None
    try:
        read = reconcile_checkout(db, user_id)
        user = locked_user(db, user_id)
        if product == "premium_year" and user.plan == "premium":
            raise HTTPException(409, offers.HAS_PREMIUM_YEAR)
        if user.payment_provider not in (None, "lava") or user.plan == "premium" or user.subscription_status in ("active", "past_due", "paused", "trialing"):
            raise HTTPException(409, HAS_SUBSCRIPTION)
        old = db.query(LavaCheckout).filter_by(user_id=user_id).order_by(LavaCheckout.created_at.desc()).first()
        if old and old.state in ("creating", "ready"):
            if not old.payment_url:
                raise HTTPException(409, CREATION_UNCLEAR)
            # Reuse a young link only, and only if its payment would be accepted as the primary subscription.
            if old.periodicity == periodicity and owns_checkout(db, user, old) and fresh_link(old.created_at):
                db.commit()
                return {"url": old.payment_url}
            # Lava cannot cancel an invoice: replace it only when Lava read it in this request as NEW,
            # or as IN_PROGRESS abandoned for an hour.
            if not (read and read[0] == old.id and replaceable(read[1], old.created_at)):
                raise HTTPException(409, CHECKOUT_PENDING)
            replace = old.id
        email = user.email
        db.rollback()
        # One positional argument for the month keeps the existing catalog check call unchanged.
        product = api.verified_offer(offer) if periodicity == "MONTHLY" else api.verified_offer(offer, product)
        # Recheck while locked after catalog HTTP; simultaneous checkouts serialize.
        user = locked_user(db, user_id)
        if user.payment_provider not in (None, "lava") or user.plan == "premium" or user.subscription_status in ("active", "past_due", "paused", "trialing"):
            raise HTTPException(409, HAS_SUBSCRIPTION)
        open_ids = {row.id for row in db.query(LavaCheckout.id).filter_by(user_id=user_id).filter(
            LavaCheckout.state.in_(("creating", "ready")))}
        if open_ids != ({replace} if replace else set()):
            raise HTTPException(409, "Оплата уже создаётся. Обновите страницу.")
        if replace:
            # The replaced invoice stays payable in Lava; its payment is accepted or becomes a billing conflict.
            db.get(LavaCheckout, replace).state = "superseded"
        checkout = LavaCheckout(user_id=user_id, offer_id=offer, product_id=product, buyer_email=email, periodicity=periodicity)
        db.add(checkout); db.flush()
        binding = checkout.id
        db.commit()  # Keep ambiguous attempts blocked; never retry invoice POST automatically.
        response = api.request("POST", "/api/v3/invoice", json={"email": email, "offerId": offer,
            "currency": "RUB", "periodicity": periodicity, "buyerLanguage": "RU", **returns})
        contract = api.external_id(response["id"])
        url = api.https_url(response["paymentUrl"])
        if response.get("amountTotal", {}).get("currency") != "RUB" or Decimal(str(response["amountTotal"]["amount"])) != subscription_amount(periodicity):
            api.forget_offer(offer)
            raise ValueError("Unexpected invoice amount")
        locked_user(db, user_id)
        checkout = db.get(LavaCheckout, binding)
        checkout.contract_id, checkout.payment_url, checkout.state = contract, url, "ready"
        db.commit()
        return {"url": url}
    except api.InvoiceNotCreated:
        db.rollback()
        if binding:
            locked_user(db, user_id)
            checkout = db.get(LavaCheckout, binding)
            if checkout.state == "creating" and not checkout.contract_id and not checkout.payment_url:
                # Lava refused or the request never left: no invoice exists, so nothing to reconcile.
                checkout.state = "rejected"
            db.commit()
        raise
    except HTTPException:
        db.rollback(); raise
    except (ValueError, KeyError, TypeError, AttributeError, InvalidOperation):
        db.rollback()
        raise HTTPException(502, "Оплату нужно проверить. Обратитесь в поддержку перед повторной оплатой.") from None


def create_pack_checkout(db, user_id, offer):
    """One-time invoice for a question pack; independent of the subscription attempt and its ownership."""
    returns = api.product_returns(api.config()[1], "question_pack")
    pack_id = None
    try:
        user = locked_user(db, user_id)
        pack = db.query(QuestionPack).filter_by(user_id=user_id, provider="lava").filter(
            QuestionPack.state.in_(("creating", "ready"))).order_by(QuestionPack.created_at.desc()).first()
        email = user.email
        if pack:
            if not pack.contract_id or not pack.payment_url:
                raise HTTPException(409, CREATION_UNCLEAR)
            binding, contract, buyer, url, created = pack.id, pack.contract_id, pack.buyer_email, pack.payment_url, pack.created_at
            db.rollback()
            # Read before reuse: a young NEW link is offered again; FAILED, an older NEW or an abandoned IN_PROGRESS
            # opens a new invoice; a paid or paying one is never offered again.
            invoice = api.request("GET", "/api/v2/invoices/" + contract)
            try:
                if api.external_id(invoice["id"]) != contract or invoice["buyer"]["email"] != buyer:
                    raise ValueError()
                status = invoice["status"]
                if status not in ("NEW", "IN_PROGRESS", "COMPLETED", "FAILED"):
                    raise ValueError()
            except (ValueError, KeyError, TypeError, AttributeError):
                raise HTTPException(502, CHECKOUT_UNKNOWN) from None
            if status == "NEW" and fresh_link(created):
                return {"url": url}
            if status != "FAILED" and not replaceable(status, created):
                raise HTTPException(409, offers.PACK_PENDING)
            locked_user(db, user_id)
            pack = db.get(QuestionPack, binding)
            db.refresh(pack)
            if pack.state != "ready":
                raise HTTPException(409, offers.PACK_PENDING)
            # A replaced invoice stays payable in Lava; process_pack_payment still grants it from "expired".
            pack.state = "failed" if status == "FAILED" else "expired"
            db.commit()
        db.rollback()
        product = api.verified_offer(offer, "question_pack")
        locked_user(db, user_id)  # recheck after catalog HTTP; simultaneous clicks serialize
        if db.query(QuestionPack).filter_by(user_id=user_id, provider="lava").filter(
                QuestionPack.state.in_(("creating", "ready"))).first():
            raise HTTPException(409, "Оплата уже создаётся. Обновите страницу.")
        pack = QuestionPack(user_id=user_id, provider="lava", quantity=offers.PACK_SIZE, state="creating",
                            offer_id=offer, product_id=product, buyer_email=email)
        db.add(pack); db.flush()
        pack_id = pack.id
        db.commit()  # keep an ambiguous attempt blocked; the invoice POST is never retried automatically
        response = api.request("POST", "/api/v3/invoice", json={"email": email, "offerId": offer,
            "currency": "RUB", "periodicity": "ONE_TIME", "buyerLanguage": "RU", **returns})
        contract = api.external_id(response["id"])
        url = api.https_url(response["paymentUrl"])
        if (response.get("amountTotal", {}).get("currency") != "RUB"
                or Decimal(str(response["amountTotal"]["amount"])) != offers.LAVA_RUB["question_pack"]):
            api.forget_offer(offer)
            raise ValueError("Unexpected invoice amount")
        locked_user(db, user_id)
        pack = db.get(QuestionPack, pack_id)
        pack.contract_id, pack.payment_url, pack.state = contract, url, "ready"
        db.commit()
        return {"url": url}
    except api.InvoiceNotCreated:
        db.rollback()
        if pack_id:
            locked_user(db, user_id)
            pack = db.get(QuestionPack, pack_id)
            if pack.state == "creating" and not pack.contract_id and not pack.payment_url:
                pack.state = "rejected"  # Lava refused or the request never left: no invoice exists
            db.commit()
        raise
    except HTTPException:
        db.rollback(); raise
    except (ValueError, KeyError, TypeError, AttributeError, InvalidOperation):
        db.rollback()
        raise HTTPException(502, "Оплату нужно проверить. Обратитесь в поддержку перед повторной оплатой.") from None


def parse_event(body):
    if not isinstance(body, dict):
        raise ValueError()
    kind = body.get("event_type") or body.get("eventType")
    if not isinstance(kind, str):
        raise ValueError()
    if kind not in EVENTS:
        return None
    if kind in FINANCIAL:
        data = body["data"]
        event_id = api.external_id(body["event_id"])
        at = utc(body["created_at"])
        if type(data["subscription_cancelled"]) is not bool:
            raise ValueError()
        if kind == "refund.success" and data["refund_type"] not in ("full", "partial"):
            raise ValueError()
        amount = Decimal(str(data["amount"]))
        if not amount.is_finite() or amount <= 0 or data["currency"] != "RUB":
            raise ValueError()
        details = {k: data[k] for k in ("amount", "currency", "subscription_cancelled")}
        details["reference_id"] = api.external_id(data["refund_id" if kind == "refund.success" else "chargeback_id"])
        if kind == "refund.success":
            details["refund_type"] = data["refund_type"]
        else:
            details["dispute_date"] = data["dispute_date"]
        return dict(kind=kind, key=event_id, at=at, data=data, details=details,
                    product=api.external_id(data["product"]["product_id"]),
                    offer=api.external_id(data["product"]["tier_id"]), email=email(data["customer_email"]))
    at = utc(body["cancelledAt"] if kind == "subscription.cancelled" else body["timestamp"])
    contract = api.external_id(body["contractId"])
    root = api.external_id(body["parentContractId"]) if body.get("parentContractId") else contract
    amount = None
    if kind == "subscription.cancelled":
        utc(body["willExpireAt"])
    else:
        # A subscription reports subscription-*, a one-time pack completed/failed; the amount is checked
        # against the bought product after binding.
        expected = ("subscription-active", "completed") if kind.endswith(".success") else ("subscription-failed", "failed")
        amount = Decimal(str(body["amount"]))
        if body["status"] not in expected or body["currency"] != "RUB" or not amount.is_finite() or amount <= 0:
            raise ValueError()
    # Documented immutable contract/event/time fields; exclude error text and delivery details.
    key = hashlib.sha256(json.dumps([kind, contract, root, at.isoformat()], separators=(",", ":")).encode()).hexdigest()
    return dict(kind=kind, key=key, at=at, data=body, details=None, root=root, contract=contract, amount=amount,
                status=body.get("status"), product=api.external_id(body["product"]["id"]), email=email(body["buyer"]["email"]))


def snapshot(checkout):
    """Lava's subscription state; a failed check raises Refused with its reason code.

    Paid (`status` or a recurrent payment COMPLETED): every check is strict, except that another `periodicity`
    passes with a journal line when the payment is the saved term's amount in RUB (LAVA-PAID DESIGN §2). Unpaid (rule U, LAVA-HOOK-400
    DESIGN §2.2): an abandoned first payment has no live subscription, so `buyer.email` is compared only when
    present, another `periodicity` is only journalled (LAVA-PERIOD DESIGN §2), and a missing or undocumented
    `subscriptionStatus` becomes FAILED only when `status` is FAILED, else None (not final). An unpaid answer can
    only ever fail the attempt, never grant access.
    """
    value = api.request("GET", "/api/v1/subscriptions/" + checkout.contract_id)
    stage, named = "subscription_id", {}
    try:
        if api.external_id(value["id"]) != checkout.contract_id:
            raise ValueError()
        stage = "subscription_payments"
        payments = []
        completed_ids = set()
        if value["status"] == "COMPLETED":
            payments.append((utc(value["datetime"]), value["receipt"]))
            completed_ids.add(checkout.contract_id)
        for payment in value.get("recurrentPayments") or []:
            if payment["status"] == "COMPLETED":
                payments.append((utc(payment["datetime"]), payment))
                completed_ids.add(api.external_id(payment["id"]))
        paid = max(payments, key=lambda p: p[0]) if payments else None
        stage = "subscription_buyer"
        buyer = value["buyer"]["email"] if paid else (value.get("buyer") or {}).get("email")
        if (paid or buyer is not None) and buyer != checkout.buyer_email:
            raise ValueError()
        stage = "subscription_periodicity"
        shown = value.get("periodicity")
        named = {"periodicity": closed_periodicity(shown), "saved": closed_periodicity(checkout.periodicity)}
        if paid and ("periodicity" not in value or shown != checkout.periodicity):
            # Lava's periodicity is an unreliable witness (LAVA-PAID DESIGN §2): the saved term's amount decides;
            # otherwise the old refusal with P and S.
            if not pays_saved_term(paid, checkout.periodicity):
                raise ValueError()
            refusal_logger.warning("Lava paid periodicity mismatch %s", json.dumps(named))
        if not paid and shown is not None and shown != checkout.periodicity:
            # Not a refusal: access and the saved periodicity stay untouched; the line names what Lava showed.
            refusal_logger.warning("Lava unpaid periodicity mismatch %s", json.dumps(named))
        named = {}  # the fields belong to this check only
        stage = "subscription_status"
        status = value["subscriptionStatus"] if paid else value.get("subscriptionStatus")
        if status not in ("ACTIVE", "CANCELLED", "FAILED"):
            if paid:
                raise ValueError()
            status = "FAILED" if value["status"] == "FAILED" else None
        stage = "subscription_dates"
        # Lava's exact expiry when it is after the payment; otherwise the saved term below (never +30 days).
        end = utc(value["expiredAt"]) if value.get("expiredAt") else None
        cancelled = utc(value["cancelledAt"]) if value.get("cancelledAt") else None
        terminated = utc(value["terminatedAt"]) if value.get("terminatedAt") else None
        stage = "subscription_amount"
        if paid and not pays_saved_term(paid, checkout.periodicity):
            raise ValueError()
        if paid and (end is None or end <= paid[0]):
            # DECISIONS 65: Lava may omit `expiredAt` on a paid contract; the end is payment + the saved term.
            refusal_logger.warning("Lava period end from term %s", json.dumps({
                "expired_at": "missing" if end is None else "not_after_paid",
                "saved": closed_periodicity(checkout.periodicity)}))
            end = add_months(paid[0], TERM_MONTHS[checkout.periodicity])
    except (ValueError, KeyError, TypeError, AttributeError, InvalidOperation):
        raise Refused(stage, **named) from None
    return dict(paid=paid[0] if paid else None, end=end, cancelled=cancelled,
                terminated=terminated, status=status, completed_ids=completed_ids)


def apply_snapshot(db, user, checkout, state):
    paid, end = state["paid"], state["end"]
    if checkout.paid_at and (not paid or paid < checkout.paid_at):
        return "ignored_stale_snapshot"
    if not paid:
        checkout.state = "failed"
        if user.payment_provider == "lava" and user.provider_subscription_id == checkout.contract_id:
            user.payment_provider = user.provider_customer_id = user.provider_subscription_id = None
            user.subscription_status = None
        return "processed"
    # An older ACTIVE snapshot fetched concurrently must not undo cancellation.
    if ((user.scheduled_cancel_at or user.subscription_status == "canceled") and paid == checkout.paid_at and not state["cancelled"]
            and not state["terminated"] and state["status"] == "ACTIVE"):
        return "ignored_stale_snapshot"
    if state["terminated"]:
        apply_subscription_access(db, user, "revoke")
        user.subscription_status = "canceled"
    elif paid and end and paid < end:
        if checkout.paid_at and paid < checkout.paid_at:
            return "ignored_stale_snapshot"
        cancel_at = end if state["status"] == "CANCELLED" or state["cancelled"] else None
        apply_subscription_access(db, user, "grant", period_start=paid, period_end=end,
                                  scheduled_cancel_at=cancel_at)
        user.current_period_interval = offers.INTERVALS[offers.LAVA_SUBSCRIPTIONS[checkout.periodicity]]
        user.subscription_status = "canceled" if cancel_at else "past_due" if state["status"] == "FAILED" else "active"
        checkout.paid_at = paid
    elif paid:
        raise Refused("paid_period_missing")
    # Lava does not expose a customer ID; email is a cross-check, never identity.
    user.payment_provider = "lava"
    user.provider_customer_id = None
    user.provider_subscription_id = checkout.contract_id
    checkout.state = "completed" if paid else "failed"
    return "processed"


def financial_checkout(db, event):
    """(checkout or None, candidates, paid) for a refund/dispute envelope, which carries no contract ID.

    One candidate is taken as before; of several, only the single one the server already recorded as paid.
    Access still changes only from that attempt's authenticated Lava state."""
    candidates = [c for c in db.query(LavaCheckout).filter_by(offer_id=event["offer"], product_id=event["product"],
                                                              buyer_email=event["email"]).all()
                  if c.contract_id and c.created_at <= event["at"]]
    paid = [c for c in candidates if c.paid_at or c.state == "completed" or conflict_for(db, "lava", c.contract_id)]
    if len(candidates) == 1:
        return candidates[0], 1, len(paid)
    return (paid[0] if len(paid) == 1 else None), len(candidates), len(paid)


def process_event(db, body):
    user_id, owner_checked = None, False  # analytics only: confirmation failures after binding
    stage = "event_invalid"  # reason of an implicit check failure; Refused and Pending carry their own
    try:
        event = parse_event(body)
        if event is None:
            return "ignored_event_type"
        stage = "checkout_mismatch"
        # Provider namespaces preserve event identity across migration/deployment.
        event["key"] = "lava:" + event["key"]
        if db.get(BillingEvent, event["key"]):
            db.rollback(); return "duplicate"
        if event["kind"] in FINANCIAL and db.query(QuestionPack).filter_by(
                provider="lava", offer_id=event["offer"], product_id=event["product"]).first():
            stage = "record_invalid"
            return process_pack_financial(db, event)
        if event["kind"] in FINANCIAL:
            checkout, candidates, paid = financial_checkout(db, event)
        else:
            checkout = db.query(LavaCheckout).filter_by(contract_id=event["root"]).first()
            if not checkout and event["kind"] == "subscription.cancelled":
                db.rollback()
                invoice = api.request("GET", "/api/v2/invoices/" + event["contract"])
                root = api.external_id((invoice.get("parentInvoice") or {}).get("id", event["contract"]))
                checkout = db.query(LavaCheckout).filter_by(contract_id=root).first()
            if not checkout:
                pack = db.query(QuestionPack).filter_by(provider="lava", contract_id=event["root"]).first()
                if pack:
                    stage = "pack_mismatch"
                    return process_pack_payment(db, event, pack)
                # Includes webhook-before-checkout-response race: retry, do not bind by email.
                raise Pending("Payment binding is not available yet", "binding_pending")
            if checkout.product_id != event["product"] or checkout.buyer_email != event["email"]:
                raise ValueError("Checkout mismatch")
            if event["kind"] != "subscription.cancelled" and (not event["status"].startswith("subscription-")
                    or event["amount"] != subscription_amount(checkout.periodicity)):
                raise ValueError("Unexpected subscription payment")
            owner_checked = True
        binding, user_id = (checkout.id, checkout.user_id) if checkout else (None, None)
        state = None
        if checkout:
            user = db.get(User, user_id)
            allowed = owns_checkout(db, user, checkout)
            needs_state = event["kind"] not in FINANCIAL or event["data"]["subscription_cancelled"]
            db.rollback()
            # A second paid subscription must be verified and recorded, never
            # silently ignored merely because another provider won the race.
            success = event["kind"] in ("payment.success", "subscription.recurring.payment.success")
            if (allowed or success) and needs_state:
                # Load scalar binding before ending read transaction; HTTP has no DB lock.
                checkout = db.get(LavaCheckout, binding)
                saved = SimpleNamespace(contract_id=checkout.contract_id, buyer_email=checkout.buyer_email,
                                        periodicity=checkout.periodicity)
                db.rollback()
                state = snapshot(saved)
                if event["kind"] not in FINANCIAL:
                    if event["kind"] == "payment.failed" and not state["paid"] and state["status"] != "FAILED":
                        raise Pending("Payment failure confirmation is pending", "confirmation_pending")
                    if event["kind"].endswith(".success") and event["contract"] not in state["completed_ids"]:
                        raise Pending("Payment confirmation is pending", "confirmation_pending")
                    if success and (not state["paid"] or not state["end"] or state["paid"] >= state["end"]):
                        raise Refused("paid_period_missing")
                    if event["kind"] == "subscription.cancelled" and not (state["cancelled"] or state["terminated"] or state["status"] == "CANCELLED"):
                        raise Pending("Cancellation confirmation is pending", "confirmation_pending")
        stage = "record_invalid"
        db.rollback()
        user = locked_billing_user(db, user_id) if user_id else None
        insert = pg_insert if db.bind.dialect.name == "postgresql" else sqlite_insert
        result = db.execute(insert(BillingEvent).values(provider="lava", event_id=event["key"],
            event_type=event["kind"], occurred_at=event["at"], processed_at=datetime.utcnow(),
            details=event["details"], outcome="processed").on_conflict_do_nothing(index_elements=["event_id"]))
        if result.rowcount == 0:
            db.commit(); return "duplicate"
        outcome = "recorded_unmatched" if not binding else "recorded"
        if binding:
            checkout = db.get(LavaCheckout, binding)
            db.refresh(checkout)
            existing_conflict = conflict_for(db, "lava", checkout.contract_id)
            if existing_conflict or not owns_checkout(db, user, checkout):
                db.get(BillingEvent, event["key"]).details = {**(event["details"] or {}),
                    "checkout_id": checkout.id, "subscription_id": checkout.contract_id,
                    "payment_id": event.get("contract")}
                if event["kind"] in ("payment.success", "subscription.recurring.payment.success") and state:
                    outcome = record_conflict(db, user, "lava", checkout.contract_id, checkout.id,
                                              event["contract"], event["key"])
                else:
                    outcome = "conflict_lifecycle_recorded" if existing_conflict else "ignored_other_subscription"
            elif event["kind"] in FINANCIAL:
                if event["data"]["subscription_cancelled"] and state:
                    if state["cancelled"] or state["terminated"] or state["status"] == "CANCELLED":
                        outcome = apply_snapshot(db, user, checkout, state)
                        times = [v for v in (checkout.updated_at, state["cancelled"], state["terminated"], state["paid"]) if v]
                        checkout.updated_at = max(times) if times else checkout.updated_at
                    else:
                        # API has not caught up, so keep delivery retryable.
                        raise Pending("Cancellation confirmation is pending", "confirmation_pending")
            elif checkout.updated_at and event["at"] < checkout.updated_at:
                outcome = "ignored_stale"
            elif state:
                outcome = apply_snapshot(db, user, checkout, state)
                checkout.updated_at = max(filter(None, (checkout.updated_at, event["at"], state["paid"], state["cancelled"], state["terminated"])))
        db.get(BillingEvent, event["key"]).outcome = outcome
        db.commit()
        if event["kind"] in FINANCIAL:
            # Manual reconciliation trail: no email, contract IDs or amounts.
            logger.warning("Lava financial event %s", json.dumps(dict(event_id=event["key"], type=event["kind"],
                           candidates=candidates, paid=paid, outcome=outcome)))
        if state and user_id and event["kind"] in ("payment.failed", "subscription.recurring.payment.failed"):
            # state comes from the Lava API, so the failure is confirmed, not just reported.
            capture_payment_failure(db, user_id, "lava", "first_payment" if event["kind"] == "payment.failed" else "renewal",
                                    "payment_failed:lava:" + event["contract"])
        return outcome
    except HTTPException as error:
        db.rollback()
        # An HTTPException without a code came from lava_client: Lava did not answer or was not 2xx.
        webhook_refused(body, error.status_code, getattr(error, "reason", "provider_unavailable"))
        raise
    except (ValueError, KeyError, TypeError, AttributeError, InvalidOperation) as error:
        db.rollback()
        webhook_refused(body, 400, getattr(error, "reason", stage), getattr(error, "fields", None))
        if owner_checked and user_id:
            capture_payment_failure(db, user_id, "lava", "confirmation", "payment_failed:confirmation:" + event["key"])
        raise HTTPException(400, "Invalid or unverified Lava event") from None
    except Exception:
        db.rollback(); raise


def record_pack_event(db, event, user_id, details):
    """Event row under the user lock; False when this delivery was already recorded."""
    locked_billing_user(db, user_id)
    insert = pg_insert if db.bind.dialect.name == "postgresql" else sqlite_insert
    return db.execute(insert(BillingEvent).values(provider="lava", event_id=event["key"], event_type=event["kind"],
        occurred_at=event["at"], processed_at=datetime.utcnow(), details=details, outcome="processed"
    ).on_conflict_do_nothing(index_elements=["event_id"])).rowcount != 0


def process_pack_payment(db, event, pack):
    """A pack becomes paid once, after an authenticated invoice read confirms the one-time payment."""
    success = event["kind"] == "payment.success"
    if (event["kind"] not in ("payment.success", "payment.failed") or event["contract"] != event["root"]
            or pack.product_id != event["product"] or pack.buyer_email != event["email"]
            or event["status"] != ("completed" if success else "failed")
            or (success and event["amount"] != offers.LAVA_RUB["question_pack"])):
        raise ValueError("Pack payment mismatch")
    pack_id, user_id, contract, buyer = pack.id, pack.user_id, pack.contract_id, pack.buyer_email
    db.rollback()
    invoice = api.request("GET", "/api/v2/invoices/" + contract)
    receipt = invoice["receipt"]
    if (api.external_id(invoice["id"]) != contract or invoice["type"] != "INVOICE" or invoice["buyer"]["email"] != buyer
            or receipt["currency"] != "RUB" or Decimal(str(receipt["amount"])) != offers.LAVA_RUB["question_pack"]):
        raise ValueError("Pack invoice mismatch")
    if invoice["status"] != ("COMPLETED" if success else "FAILED"):
        raise Pending("Payment confirmation is pending", "pack_pending")
    if not record_pack_event(db, event, user_id, {"pack_id": pack_id}):
        db.commit(); return "duplicate"
    pack = db.get(QuestionPack, pack_id)
    db.refresh(pack)
    outcome = "pack_unchanged"
    # expired: replaced by a newer invoice, still payable in Lava, so its payment is granted.
    if pack.state in ("creating", "ready") or (success and pack.state == "expired"):
        pack.state = "paid" if success else "failed"
        if success:
            pack.paid_at = datetime.utcnow()
            pack.quantity = max(pack.quantity, offers.PACK_SIZE)  # a row written before №69 grants the new size
        outcome = "pack_granted" if success else "pack_failed"
    db.get(BillingEvent, event["key"]).outcome = outcome
    db.commit()
    return outcome


def process_pack_financial(db, event):
    """No contract id in a Lava refund: act only when exactly one pack of this email was paid before the event.

    Revoked packs stay candidates, so a repeated refund or a second dispute about the same pack never moves
    on to another paid pack (paid -> revoked; already revoked -> unchanged; 0 or >= 2 -> unmatched).
    """
    candidates = db.query(QuestionPack).filter_by(provider="lava", offer_id=event["offer"], product_id=event["product"],
                                                  buyer_email=event["email"]).filter(
        QuestionPack.state.in_(("paid", "revoked"))).all()
    candidates = [pack for pack in candidates if pack.paid_at and pack.paid_at <= event["at"]]
    if len(candidates) != 1:
        db.rollback()
        insert = pg_insert if db.bind.dialect.name == "postgresql" else sqlite_insert
        result = db.execute(insert(BillingEvent).values(provider="lava", event_id=event["key"], event_type=event["kind"],
            occurred_at=event["at"], processed_at=datetime.utcnow(), details=event["details"], outcome="recorded_unmatched"
        ).on_conflict_do_nothing(index_elements=["event_id"]))
        db.commit()
        return "recorded_unmatched" if result.rowcount else "duplicate"
    pack_id, user_id = candidates[0].id, candidates[0].user_id
    db.rollback()
    if not record_pack_event(db, event, user_id, {**event["details"], "pack_id": pack_id}):
        db.commit(); return "duplicate"
    pack = db.get(QuestionPack, pack_id)
    db.refresh(pack)
    outcome = "pack_unchanged"
    if pack.state == "paid":
        pack.state, pack.revoked_at = "revoked", datetime.utcnow()
        pack.revoke_reason = "refund" if event["kind"] == "refund.success" else "dispute"
        outcome = "pack_revoked"
    db.get(BillingEvent, event["key"]).outcome = outcome
    db.commit()
    return outcome


def cancel_subscription(db, user_id):
    # cancel_requested means "our DELETE is in flight or Lava accepted it (2xx)". Any other outcome
    # releases it, so a failed DELETE never leaves the person stuck in "pending" while Lava renews.
    try:
        user = locked_user(db, user_id)
        if user.payment_provider != "lava" or not user.provider_subscription_id:
            raise HTTPException(409, NO_LAVA_SUBSCRIPTION)
        checkout = db.query(LavaCheckout).filter_by(user_id=user_id, contract_id=user.provider_subscription_id).one()
        if checkout.cancel_requested or user.scheduled_cancel_at:
            db.rollback(); return {"pending": True}
        binding, contract, email = checkout.id, checkout.contract_id, checkout.buyer_email
        db.rollback()
        # Reconcile by reading before every DELETE: an earlier unclear DELETE may already have cancelled it.
        value = api.request("GET", "/api/v1/subscriptions/" + contract)
        try:
            if api.external_id(value["id"]) != contract:
                raise ValueError()
        except (ValueError, KeyError, TypeError, AttributeError):
            raise HTTPException(502, api.PROVIDER_SILENT) from None
        if value.get("subscriptionStatus") == "CANCELLED" or value.get("cancelledAt") or value.get("terminatedAt"):
            # Only the verified cancellation webhook writes access and the expiry date.
            return {"pending": True}
        # Compare-and-set under the user lock: one claim per contract, so at most one DELETE in flight.
        user = locked_user(db, user_id)
        checkout = db.get(LavaCheckout, binding)
        db.refresh(checkout)
        if user.payment_provider != "lava" or user.provider_subscription_id != contract:
            raise HTTPException(409, NO_LAVA_SUBSCRIPTION)
        if checkout.cancel_requested or user.scheduled_cancel_at:
            db.rollback(); return {"pending": True}
        checkout.cancel_requested = True
        db.commit()
        try:
            # One attempt, never retried automatically: the outcome may be ambiguous.
            api.request("DELETE", "/api/v1/subscriptions", params={"contractId": contract, "email": email})
        except HTTPException:
            release_cancel_claim(db, user_id, binding)
            raise
        # Only the verified cancellation lifecycle supplies the actual expiry.
        return {"pending": True}
    except HTTPException:
        db.rollback(); raise


def release_cancel_claim(db, user_id, binding):
    """Drop our claim after a non-2xx DELETE; a failure here never replaces the provider error."""
    try:
        locked_user(db, user_id)
        checkout = db.get(LavaCheckout, binding)
        db.refresh(checkout)
        checkout.cancel_requested = False
        db.commit()
    except Exception as error:  # the caller rolls back and re-raises the provider error
        logger.warning("Lava cancel claim not released %s", json.dumps({"exception_class": type(error).__name__}))
