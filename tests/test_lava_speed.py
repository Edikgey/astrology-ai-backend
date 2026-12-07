"""LAVA-SPEED B1-B5 (tasks/LAVA-SPEED/DESIGN.md §3, §4, §6): fewer requests to Lava per click.

Real create_checkout / create_pack_checkout and the real lava_client.request over httpx.MockTransport.
Fake credentials and answers only: no request ever leaves the process."""
import copy
import json
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi import HTTPException

import test_my_charts as fixtures
import test_lava as lf
from database.queries import User, LavaCheckout, QuestionPack
from modules import lava_billing as billing, lava_client as api

PACK_OFFER, PACK_PRODUCT = str(uuid4()), str(uuid4())
ENVIRONMENT = {**lf.ENV, "LAVA_PACK_OFFER_ID": PACK_OFFER}
CATALOG_PATH = "/api/v2/products"
INVOICE_PATH = "/api/v3/invoice"
# DESIGN §6 B4: the timeouts of lava_client.py:102-103, as each request must carry them.
INVOICE_TIMEOUT = {"connect": 10, "read": 30, "write": 10, "pool": 5}
OTHER_TIMEOUT = {"connect": 2, "read": 4, "write": 4, "pool": 4}
# The user-visible refusals of DESIGN §4, spelled out: they must not change.
CATALOG_REFUSAL = "Оплата в рублях временно недоступна. Попробуйте позже."
CHECK_THE_PAYMENT = "Оплату нужно проверить. Обратитесь в поддержку перед повторной оплатой."


class Lava:
    """Synthetic Lava behind httpx.MockTransport. `requests` keeps every request that reached the transport.

    `prices` is what the catalog shows now; `invoice_amounts` is what a new invoice is billed with (defaults to the
    configured prices, so a changed catalog alone does not change invoices). `extra` is added to every answer body
    and `status` overrides every status: the log test uses them."""

    def __init__(self):
        self.prices = {"premium_month": 799, "question_pack": 399}
        self.invoice_amounts = dict(self.prices)
        self.requests, self.extra, self.status = [], {}, None

    def catalog(self):
        def item(product, kind, offer, periodicity, amount):
            return {"id": product, "type": kind, "offers": [{"id": offer, "prices": [
                {"currency": "RUB", "amount": amount, "periodicity": periodicity}]}]}
        return {"items": [
            item(lf.PRODUCT, "SUBSCRIPTION", lf.OFFER, "MONTHLY", self.prices["premium_month"]),
            item(PACK_PRODUCT, "DIGITAL_PRODUCT", PACK_OFFER, "ONE_TIME", self.prices["question_pack"])]}

    def count(self, method, path):
        return sum(1 for r in self.requests if (r.method, r.url.path) == (method, path))

    @property
    def catalog_reads(self):
        return self.count("GET", CATALOG_PATH)

    @property
    def invoice_posts(self):
        return self.count("POST", INVOICE_PATH)

    def __call__(self, request):
        self.requests.append(request)
        method, path = request.method, request.url.path
        if self.status is not None:
            return httpx.Response(self.status, json=self.extra)
        if method == "GET" and path == CATALOG_PATH:
            return httpx.Response(200, json={**self.catalog(), **self.extra})
        if method == "POST" and path == INVOICE_PATH:
            offer = json.loads(request.content or b"{}").get("offerId")
            amount = self.invoice_amounts["question_pack" if offer == PACK_OFFER else "premium_month"]
            return httpx.Response(201, json={"id": str(uuid4()),
                                             "paymentUrl": f"https://pay.example.test/invoice/{self.invoice_posts}",
                                             "amountTotal": {"amount": amount, "currency": "RUB"}, **self.extra})
        if method == "GET" and path.startswith("/api/v2/invoices/"):
            return httpx.Response(200, json={"id": path.rsplit("/", 1)[1], "status": "NEW", **self.extra})
        if method == "DELETE" and path == "/api/v1/subscriptions":
            return httpx.Response(204)
        return httpx.Response(404, json={})


class LavaSpeedTests(unittest.TestCase):
    tearDown = fixtures.MyChartsTests.tearDown

    def setUp(self):
        fixtures.MyChartsTests.setUp(self)
        env = patch.dict(os.environ, ENVIRONMENT); env.start(); self.addCleanup(env.stop)
        lf.reset_lava_state()
        self.addCleanup(lf.reset_lava_state)
        self.lava = Lava()
        factory = patch("modules.lava_client.httpx.Client", side_effect=lambda **options: lf.REAL_HTTPX_CLIENT(
            transport=httpx.MockTransport(self.lava), **options))
        self.factory = factory.start()
        self.addCleanup(factory.stop)
        # Users 1 and 2 come from the fixtures; none of 1..6 has a payment attempt.
        with self.sessions() as db:
            db.add_all([User(id=n, email=f"u{n}@example.test", password_hash="unused") for n in range(3, 7)])
            db.commit()

    def buy(self, user_id, product="premium_month"):
        with self.sessions() as db:
            return billing.create_checkout(db, user_id, product)

    def refused(self, user_id, status, detail, product="premium_month"):
        with self.assertRaises(HTTPException) as caught:
            self.buy(user_id, product)
        self.assertEqual((caught.exception.status_code, caught.exception.detail), (status, detail))

    # --- B1 ---------------------------------------------------------------------------------
    def test_catalog_read_once_for_two_new_invoices_within_ttl(self):
        urls = [self.buy(1)["url"], self.buy(2)["url"]]
        self.assertEqual(urls, ["https://pay.example.test/invoice/1", "https://pay.example.test/invoice/2"])
        with self.sessions() as db:
            attempts = db.query(LavaCheckout).order_by(LavaCheckout.user_id).all()
            self.assertEqual([(c.user_id, c.state, c.product_id) for c in attempts],
                             [(1, "ready", lf.PRODUCT), (2, "ready", lf.PRODUCT)])
        # Red on bbe05a8: the catalog is read before every new invoice (2 reads).
        self.assertEqual((self.lava.catalog_reads, self.lava.invoice_posts), (1, 2))

    # --- B2 ---------------------------------------------------------------------------------
    def test_catalog_read_again_only_after_ttl(self):
        now = [5000.0]  # the monotonic clock of the process; only differences mean anything
        reads = []
        with patch("modules.lava_client.time.monotonic", new=lambda: now[0]):
            for elapsed in (0, 599, 601):  # seconds since the first successful check
                now[0] = 5000.0 + elapsed
                self.assertEqual(api.verified_offer(lf.OFFER), lf.PRODUCT)
                reads.append(self.lava.catalog_reads)
        # Red on bbe05a8: [1, 2, 3]. A cache whose age restarts on every hit gives [1, 1, 1].
        self.assertEqual(reads, [1, 1, 2])

    # --- B3 (guard: green on bbe05a8, catches a cache that is never forgotten) --------------
    def test_refused_catalog_not_cached_and_amount_mismatch_forgets_offer(self):
        with self.subTest("(a) a refused catalog is read again on the next click"):
            self.lava.prices["premium_month"] = 899
            self.refused(1, 503, CATALOG_REFUSAL)
            self.assertEqual(self.lava.invoice_posts, 0)
            self.lava.prices["premium_month"] = 799
            self.assertTrue(self.buy(1)["url"].startswith("https://pay.example.test/"))
            self.assertEqual((self.lava.catalog_reads, self.lava.invoice_posts), (2, 1))
        # Month: user 1 above left a successful check behind. Pack: user 2 makes one.
        for product, warm_up, buyer, next_buyer, price, model in (
                ("premium_month", None, 3, 4, 799, LavaCheckout),
                ("question_pack", 2, 5, 6, 399, QuestionPack)):
            with self.subTest("(b) invoice amount differs from the configured price", product=product):
                if warm_up:
                    self.buy(warm_up, product)
                posts = self.lava.invoice_posts
                self.lava.invoice_amounts[product] = 899  # Lava bills the new price while the check is fresh
                self.refused(buyer, 502, CHECK_THE_PAYMENT, product)
                self.assertEqual(self.lava.invoice_posts, posts + 1)
                self.lava.prices[product] = 899
                reads = self.lava.catalog_reads
                self.refused(next_buyer, 503, CATALOG_REFUSAL, product)
                self.assertEqual((self.lava.catalog_reads, self.lava.invoice_posts), (reads + 1, posts + 1))
                with self.sessions() as db:  # the mismatched attempt waits for a check; the refused one left nothing
                    self.assertEqual([(a.state, a.payment_url) for a in db.query(model).filter_by(user_id=buyer)],
                                     [("creating", None)])
                    self.assertEqual(db.query(model).filter_by(user_id=next_buyer).count(), 0)
                self.lava.prices[product] = self.lava.invoice_amounts[product] = price

    # --- B4 ---------------------------------------------------------------------------------
    def test_one_pooled_client_with_per_operation_timeouts(self):
        contract = str(uuid4())
        calls = (("GET", CATALOG_PATH + "?showAllSubscriptionPeriods=true", {}, OTHER_TIMEOUT),
                 ("GET", "/api/v2/invoices/" + contract, {}, OTHER_TIMEOUT),
                 ("POST", INVOICE_PATH, {"json": {"offerId": lf.OFFER}}, INVOICE_TIMEOUT),
                 ("DELETE", "/api/v1/subscriptions", {"params": {"contractId": contract}}, OTHER_TIMEOUT))
        for method, path, kwargs, _ in calls:
            api.request(method, path, **kwargs)
        # Each request reached the transport exactly once and carried the timeouts of its operation.
        self.assertEqual([(r.method, r.url.path, r.extensions["timeout"]) for r in self.lava.requests],
                         [(method, path.split("?")[0], timeout) for method, path, _, timeout in calls])
        # Red on bbe05a8: a new client, so a new TCP and TLS connection, for every request (4 calls).
        self.assertEqual(self.factory.call_count, 1)
        options = self.factory.call_args.kwargs
        self.assertIs(options["follow_redirects"], False)
        limits = options["limits"]
        self.assertEqual((limits.max_connections, limits.max_keepalive_connections, limits.keepalive_expiry),
                         (100, 20, 2))

    # --- B5 ---------------------------------------------------------------------------------
    def test_each_lava_call_logs_one_line_without_private_data(self):
        mark = "canary-lava-speed-7d3a"
        email = mark + "@example.test"
        invoice = {"email": email, "offerId": lf.OFFER}
        self.lava.extra = {"note": mark, "buyer": {"email": email}}

        def journal(method, path, **kwargs):
            with lf.captured_logs() as records:
                try:
                    api.request(method, path, **kwargs)
                    failed = False
                except HTTPException:
                    failed = True
            records = [r for r in records if r.name == "modules.lava_client"]
            for record in records:
                self.assertIsNone(record.exc_info)
                message = record.getMessage()
                for private in (mark, email, "showAllSubscriptionPeriods", "gate.lava.top", "/api/", lf.OFFER):
                    self.assertNotIn(private, message)
            return failed, [record.getMessage() for record in records]

        with patch.dict(os.environ, {"LAVA_API_KEY": mark}):
            for method, path, kwargs, operation, status in (
                    ("GET", CATALOG_PATH + "?showAllSubscriptionPeriods=true", {}, "catalog_read", 200),
                    ("POST", INVOICE_PATH, {"json": invoice}, "invoice_create", 201),
                    ("DELETE", "/api/v1/subscriptions", {"params": {"email": email}}, "subscription_cancel", 204)):
                with self.subTest(operation=operation):
                    failed, messages = journal(method, path, **kwargs)
                    self.assertFalse(failed)
                    # Red on bbe05a8: a successful call leaves no line at all.
                    self.assertEqual([m.split(" {")[0] for m in messages], ["Lava request ok"])
                    data = json.loads(messages[0][len("Lava request ok "):])
                    self.assertEqual(set(data), {"operation", "duration_ms", "http_status"})
                    self.assertEqual((data["operation"], data["http_status"]), (operation, status))
                    self.assertIs(type(data["duration_ms"]), int)
                    self.assertGreaterEqual(data["duration_ms"], 0)
            with self.subTest("a refusal keeps its one failure line and gets no success line"):
                self.lava.status = 500
                failed, messages = journal("POST", INVOICE_PATH, json=invoice)
                self.assertTrue(failed)
                self.assertEqual([m.split(" {")[0] for m in messages], ["Lava request failed"])
                self.assertEqual(set(json.loads(messages[0][len("Lava request failed "):])),
                                 {"operation", "stage", "exception_class", "duration_ms", "http_status"})


if __name__ == "__main__":
    unittest.main()
