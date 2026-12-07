"""Direct Lava API: bounded calls, sanitized diagnostics, no automatic retries."""
import os
import json
import logging
import threading
import time
from decimal import Decimal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from fastapi import HTTPException

from modules import offers

BASE_URL = "https://gate.lava.top"
logger = logging.getLogger(__name__)

# One neutral text: the same request serves reads, invoice creation and cancellation.
PROVIDER_SILENT = ("Платёжный сервис не ответил. Обновите страницу через минуту и проверьте статус, прежде чем "
                   "снова оплачивать или отменять подписку. Если ошибка повторится, напишите в поддержку: "
                   "lunariaai.support@gmail.com.")
RUB_NOT_AVAILABLE = "Оплата в рублях пока недоступна. Попробуйте позже."
RUB_TEMPORARILY_UNAVAILABLE = "Оплата в рублях временно недоступна. Попробуйте позже."

# LAVA-SPEED DESIGN §3: trust a successful catalog check for 10 minutes (monotonic clock) per offer and option;
# one pooled client per process, idle connections closed after 2 s so a long-idle one is never reused under a POST.
CATALOG_TTL_SECONDS = 600
KEEPALIVE_SECONDS = 2
_verified_offers = {}
_verified_offers_lock = threading.Lock()
_shared_client = None
_shared_client_lock = threading.Lock()


class InvoiceNotCreated(HTTPException):
    """Lava refused to create the invoice, or the request never left; no invoice exists, the attempt may close."""


class InvoiceEmailRejected(InvoiceNotCreated):
    """Definitive provider validation rejection; no invoice was created."""
    def __init__(self):
        super().__init__(422, "Lava отклонила email этого аккаунта для покупки. Обратитесь в поддержку Lunaria: lunariaai.support@gmail.com. Оплата не создана.")


def request_operation(method, path):
    # Fixed labels only: never log a URL, query string or external identifier.
    if method == "POST" and path == "/api/v3/invoice":
        return "invoice_create"
    if method == "GET" and path.startswith("/api/v2/products"):
        return "catalog_read"
    if method == "GET" and path.startswith("/api/v1/subscriptions/"):
        return "subscription_read"
    if method == "GET" and path.startswith("/api/v2/invoices/"):
        return "invoice_read"
    if method == "DELETE" and path == "/api/v1/subscriptions":
        return "subscription_cancel"
    return "provider_request"


def external_id(value):
    return str(UUID(value))


def https_url(value):
    url = urlsplit(value)
    if url.scheme != "https" or not url.hostname or url.username or url.password or len(value) > 2048:
        raise ValueError("Invalid payment URL")
    return value


def config():
    try:
        offer = external_id(os.environ["LAVA_OFFER_ID"])
        secret = os.environ["LAVA_WEBHOOK_SECRET"]
        if not os.environ.get("LAVA_API_KEY") or not 32 <= len(secret) <= 80:
            raise ValueError()
        returns = {}
        for field, variable in (("successful_return_url", "LAVA_SUCCESS_RETURN_URL"),
                                ("failure_return_url", "LAVA_FAILURE_RETURN_URL"),
                                ("cancel_return_url", "LAVA_CANCEL_RETURN_URL")):
            value = os.environ[variable]
            if len(value) > 512:
                raise ValueError()
            returns[field] = https_url(value)
        return offer, returns
    except (KeyError, ValueError, TypeError):
        raise HTTPException(503, RUB_NOT_AVAILABLE) from None


def product_returns(returns, product):
    """The three return URLs of one invoice, each naming its product once (DESIGN §13)."""
    try:
        return {field: offers.with_product(url, product) for field, url in returns.items()}
    except ValueError:
        raise HTTPException(503, RUB_NOT_AVAILABLE) from None


def configured():
    try:
        config()
        return True
    except HTTPException:
        return False


def client():
    global _shared_client
    with _shared_client_lock:
        if _shared_client is None or _shared_client.is_closed is True:
            _shared_client = httpx.Client(follow_redirects=False, limits=httpx.Limits(
                max_connections=100, max_keepalive_connections=20, keepalive_expiry=KEEPALIVE_SECONDS))
        return _shared_client


def request(method, path, **kwargs):
    key = os.getenv("LAVA_API_KEY")
    if not key:
        raise HTTPException(503, RUB_NOT_AVAILABLE)
    operation = request_operation(method, path)
    timeout = (httpx.Timeout(connect=10, read=30, write=10, pool=5)
               if operation == "invoice_create" else httpx.Timeout(4, connect=2))
    started, stage, response = time.monotonic(), "request", None

    def log_failure(error):
        logger.warning("Lava request failed %s", json.dumps({
            "operation": operation, "stage": stage,
            "exception_class": type(error).__name__,
            "duration_ms": round((time.monotonic() - started) * 1000),
            "http_status": response.status_code if response is not None else None,
        }))

    def log_success():
        logger.warning("Lava request ok %s", json.dumps({
            "operation": operation,
            "duration_ms": round((time.monotonic() - started) * 1000),
            "http_status": response.status_code,
        }))

    try:
        response = client().request(method, BASE_URL + path, timeout=timeout,
                                    headers={"X-Api-Key": key, "Accept": "application/json"}, **kwargs)
        stage = "http_status"
        if 400 <= response.status_code < 500 and operation == "invoice_create":
            try:
                error_body = response.json()
            except ValueError:
                error_body = None
            if not isinstance(error_body, dict):
                error_body = {}
            # A 4xx naming an invoice contradicts itself: keep it an unclear outcome below.
            if not error_body.get("id") and not error_body.get("paymentUrl"):
                if response.status_code == 400 and error_body.get("error") == "Incorrect email to purchase":
                    raise InvoiceEmailRejected()
                if response.status_code == 429:
                    raise InvoiceNotCreated(503, PROVIDER_SILENT, headers={"Retry-After": "60"})
                raise InvoiceNotCreated(502, PROVIDER_SILENT)
        if response.status_code == 429:
            raise HTTPException(503, PROVIDER_SILENT, headers={"Retry-After": "60"})
        if not 200 <= response.status_code < 300:
            raise HTTPException(502, PROVIDER_SILENT)
        if response.status_code == 204:
            log_success()
            return None
        stage = "decode_response"
        value = response.json()
        if not isinstance(value, dict):
            raise ValueError()
        log_success()
        return value
    except HTTPException as error:
        log_failure(error)
        raise
    except (httpx.HTTPError, ValueError, TypeError) as error:
        log_failure(error)
        # httpx 0.28.1 / httpcore 1.0.9 raise Connect* only before any byte is sent; recheck on upgrade.
        if operation == "invoice_create" and isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout)):
            raise InvoiceNotCreated(502, PROVIDER_SILENT) from None
        raise HTTPException(502, PROVIDER_SILENT) from None


def forget_offer(offer_id):
    """Drop every cached catalog check of this offer: the next invoice reads the catalog again."""
    with _verified_offers_lock:
        for key in [key for key in _verified_offers if key[0] == offer_id]:
            del _verified_offers[key]


def verified_offer(offer_id, option="premium_month"):
    """Reject catalog drift before creating a chargeable invoice; never set custom amount.

    Subscriptions (month, year) need a SUBSCRIPTION product; the pack a one-time product (not a subscription).
    A successful check is trusted for CATALOG_TTL_SECONDS; a refusal is never cached. The lock is not held during HTTP.
    """
    with _verified_offers_lock:
        cached = _verified_offers.get((offer_id, option))
    if cached is not None and time.monotonic() - cached[1] < CATALOG_TTL_SECONDS:
        return cached[0]
    product_id = _read_verified_offer(offer_id, option)
    with _verified_offers_lock:
        _verified_offers[(offer_id, option)] = (product_id, time.monotonic())
    return product_id


def _read_verified_offer(offer_id, option):
    periodicity, amount = offers.LAVA_PERIODICITY[option], offers.LAVA_RUB[option]
    subscription = periodicity != "ONE_TIME"
    path = "/api/v2/products?showAllSubscriptionPeriods=true"
    for _ in range(20):
        catalog = request("GET", path)
        for item in catalog.get("items", []):
            # Current live response is flat; Swagger also describes a data wrapper.
            product = item.get("data", item)
            for offer in product.get("offers") or []:
                if offer.get("id") != offer_id:
                    continue
                prices = [p for p in offer.get("prices", []) if p.get("currency") == "RUB"
                          and p.get("periodicity") == periodicity]
                if ((product.get("type") == "SUBSCRIPTION") != subscription or product.get("isDynamicPrice") is True
                        or len(prices) != 1 or Decimal(str(prices[0].get("amount"))) != amount):
                    raise HTTPException(503, RUB_TEMPORARILY_UNAVAILABLE)
                return external_id(product["id"])
        following = catalog.get("nextPage")
        if not following:
            break
        url = urlsplit(following)
        if url.scheme != "https" or url.netloc != "gate.lava.top" or url.path != "/api/v2/products":
            raise HTTPException(502, RUB_TEMPORARILY_UNAVAILABLE)
        path = url.path + "?" + url.query
    raise HTTPException(503, RUB_TEMPORARILY_UNAVAILABLE)
