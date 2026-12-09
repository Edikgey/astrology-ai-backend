"""LAVA-RELINK regression (SQLite part). Written before the code; red on aab74e6 except GUARD cases.

Source: tasks/LAVA-RELINK/DESIGN.md @ 3a54bd0, §2 (old link only while the attempt is younger than 10 minutes by the
server clock), §3 contract, §5 tests 1, 2, 3, 5, 6 with the coordinator amendment §8 (IN_PROGRESS older than 60 minutes
is replaced too; test 3 split into (a)/(b)/(c); pack IN_PROGRESS 61 min subTest). Test 4 (two tabs on real row locks)
lives in test_lava_postgres.py.

Real API and billing modules, isolated SQLite. Lava is the patched lava_client.request fake of test_pricing.install_fakes
(no network, no keys). User 2 (b@example.test) buys. Attempt age is set by moving `created_at` back, the same server
clock (datetime.utcnow) that wrote it; nothing here patches the clock.
GUARD = pins today's behaviour, passes on aab74e6 by design.
"""
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import text

import test_lava as lf
from test_pricing import (PricingBase, ANNUAL_PRODUCT, LAVA_MONTH_RUB, LAVA_ANNUAL_RUB, PACK_OFFER, PACK_SIZE,
                          BUYER, iso, text_of)
from database.queries import LavaCheckout, User
from modules import lava_billing

SECOND_TAB = 'Оплата уже создаётся. Обновите страницу.'
PERIODS = {  # product option -> (Lava periodicity, Lava product, RUB, days)
    'premium_month': ('MONTHLY', lf.PRODUCT, LAVA_MONTH_RUB, 31),
    'premium_year': ('PERIOD_YEAR', ANNUAL_PRODUCT, LAVA_ANNUAL_RUB, 365),
}


class LavaRelinkBase(PricingBase):
    # ---- helpers
    def click(self, product='premium_month'):
        return self.checkout('lava', self.other, product)

    def attempts(self):
        """[(periodicity, state, contract_id, payment_url)] of user 2, oldest first."""
        with self.sessions() as db:
            rows = db.query(LavaCheckout).filter_by(user_id=2).order_by(LavaCheckout.created_at).all()
            return [(c.periodicity, c.state, c.contract_id, c.payment_url) for c in rows]

    def states(self):
        return [(periodicity, state) for periodicity, state, _, _ in self.attempts()]

    def opened(self, product='premium_month'):
        """A first click: (url, contract) of the new attempt."""
        response = self.click(product)
        self.assertEqual(response.status_code, 200, response.text)
        url = response.json()['url']
        contract, = [c for _, _, c, u in self.attempts() if u == url]
        return url, contract

    def age(self, minutes, table='lava_checkouts'):
        """Every row of user 2 in `table` was created `minutes` earlier (server clock)."""
        with self.engine.begin() as conn:
            for row_id, created in conn.execute(text(f'SELECT id, created_at FROM {table} WHERE user_id = 2')).all():
                created = created if isinstance(created, datetime) else datetime.fromisoformat(str(created))
                conn.execute(text(f'UPDATE {table} SET created_at = :c WHERE id = :i'),
                             {'c': created - timedelta(minutes=minutes), 'i': row_id})

    def posted(self):
        return [body['periodicity'] for body in self.lava_posts]

    def reset_buyer(self):
        """A fresh buyer for the next subTest: no attempts, packs or remote invoices."""
        with self.engine.begin() as conn:
            conn.execute(text('DELETE FROM lava_checkouts WHERE user_id = 2'))
            conn.execute(text('DELETE FROM question_packs WHERE user_id = 2'))
        self.lava_posts.clear(); self.lava_invoices.clear(); self.lava_subscriptions.clear()

    def pay(self, contract, periodicity, product, amount, days):
        """Lava confirms the first payment of `contract` (subscription read + payment.success); returns the outcome."""
        at = datetime.utcnow().replace(microsecond=0)
        self.lava_invoices[contract]['status'] = 'COMPLETED'
        self.lava_subscriptions[contract] = {'id': contract, 'datetime': iso(at), 'status': 'COMPLETED',
            'receipt': {'amount': amount, 'currency': 'RUB'}, 'buyer': {'email': BUYER}, 'periodicity': periodicity,
            'subscriptionStatus': 'ACTIVE', 'expiredAt': iso(at + timedelta(days=days)), 'cancelledAt': None,
            'terminatedAt': None, 'recurrentPayments': []}
        response = self.send_lava(self.lava_event(contract, product, amount, 'subscription-active', at=at))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()['outcome']

    def account(self):
        with self.sessions() as db:
            u = db.get(User, 2)
            return u.plan, u.payment_provider, u.provider_subscription_id, u.subscription_status


class LavaRelinkSubscriptionTests(LavaRelinkBase):
    # ---- test 1
    def test_relink_old_new_link_gets_new_invoice(self):
        """An unpaid link 11 minutes old, Lava still reads NEW: a new invoice, the old attempt superseded.
        Red on aab74e6: the old (dead) link comes back and no invoice POST is made."""
        for product, (periodicity, _, _, _) in PERIODS.items():
            with self.subTest(product=product):
                self.reset_buyer()
                old_url, old = self.opened(product)
                self.age(11)
                self.assertEqual(self.lava_invoices[old]['status'], 'NEW')
                response = self.click(product)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertNotEqual(response.json()['url'], old_url, 'the old link was handed out again')
                self.assertEqual(self.posted(), [periodicity, periodicity])  # exactly one new invoice
                self.assertEqual(self.states(), [(periodicity, 'superseded'), (periodicity, 'ready')])
                self.assertEqual(self.attempts()[1][3], response.json()['url'])

    # ---- test 2
    def test_relink_young_link_reused(self):
        """GUARD: a link 1 minute old is handed out again, twice, with no new invoice (double click, second tab)."""
        url, _ = self.opened()
        self.age(1)
        for _ in range(2):
            response = self.click()
            self.assertEqual((response.status_code, response.json().get('url')), (200, url), response.text)
        self.assertEqual(self.posted(), ['MONTHLY'])
        self.assertEqual(self.states(), [('MONTHLY', 'ready')])

    # ---- test 3 (DESIGN §8)
    def test_relink_old_in_progress_or_completed_not_replaced(self):
        with self.subTest(case='(a) IN_PROGRESS 11 min -> 409, no POST'):
            # Red on aab74e6: 200 with the old link.
            self.reset_buyer()
            _, old = self.opened()
            self.age(11)
            self.lava_invoices[old]['status'] = 'IN_PROGRESS'
            response = self.click()
            self.assertEqual(response.status_code, 409, response.text)
            self.assertIn(lava_billing.CHECKOUT_PENDING, text_of(response))
            self.assertEqual((self.posted(), self.states()), (['MONTHLY'], [('MONTHLY', 'ready')]))
        with self.subTest(case='(b) IN_PROGRESS 61 min -> new invoice'):
            # Red on aab74e6: 200 with the old link, no POST.
            self.reset_buyer()
            old_url, old = self.opened()
            self.age(61)
            self.lava_invoices[old]['status'] = 'IN_PROGRESS'
            response = self.click()
            self.assertEqual(response.status_code, 200, response.text)
            self.assertNotEqual(response.json()['url'], old_url, 'the old link was handed out again')
            self.assertEqual(self.posted(), ['MONTHLY', 'MONTHLY'])
            self.assertEqual(self.states(), [('MONTHLY', 'superseded'), ('MONTHLY', 'ready')])
        with self.subTest(case='(c) COMPLETED -> 409, no POST'):  # GUARD
            self.reset_buyer()
            _, old = self.opened()
            self.age(11)
            self.lava_invoices[old]['status'] = 'COMPLETED'
            response = self.click()
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(self.posted(), ['MONTHLY'])
            self.assertEqual(self.states(), [('MONTHLY', 'ready')])

    # ---- test 5
    def test_relink_replaced_link_paid_is_accepted_then_conflict(self):
        """GUARD (webhook): a replaced (superseded) attempt A and the new ready attempt B of the same term.
        A paid -> processed, Premium from A; then B paid -> billing_conflict, no second period."""
        periodicity, product, amount, days = PERIODS['premium_month']
        a, b = str(uuid4()), str(uuid4())
        created = datetime.utcnow() - timedelta(minutes=30)
        with self.sessions() as db:
            for contract, state, shift in ((a, 'superseded', 0), (b, 'ready', 1)):
                db.add(LavaCheckout(user_id=2, contract_id=contract, offer_id=lf.OFFER, product_id=product, buyer_email=BUYER,
                                    payment_url='https://pay.example.test/' + state, state=state, periodicity=periodicity,
                                    created_at=created + timedelta(minutes=shift)))
                self.lava_invoices[contract] = {'id': contract, 'type': 'SUBSCRIPTION', 'status': 'NEW',
                    'buyer': {'email': BUYER}, 'datetime': iso(created), 'receipt': {'amount': amount, 'currency': 'RUB'},
                    'amountTotal': {'amount': amount, 'currency': 'RUB'}}
            db.commit()
        self.assertEqual(self.pay(a, periodicity, product, amount, days), 'processed')
        paid = self.account()
        self.assertEqual(paid, ('premium', 'lava', a, 'active'))
        with self.sessions() as db:
            end = db.get(User, 2).current_period_end
        self.assertEqual(self.pay(b, periodicity, product, amount, days), 'billing_conflict')
        self.assertEqual(self.account(), paid)
        with self.sessions() as db:
            self.assertEqual(db.get(User, 2).current_period_end, end)  # no second period


class LavaRelinkPackTests(LavaRelinkBase):
    def pack_rows(self):
        return [(row['state'], row['contract_id'], row['payment_url']) for row in self.packs(2)]

    # ---- test 6 (with DESIGN §8 IN_PROGRESS 61 min)
    def test_relink_old_pack_link_gets_new_invoice_and_old_payment_grants(self):
        for status, minutes in (('NEW', 11), ('IN_PROGRESS', 61)):
            with self.subTest(status=status, minutes=minutes):
                # Red on aab74e6: NEW returns the old link (no POST); IN_PROGRESS is 409 PACK_PENDING.
                self.reset_buyer()
                old, old_url = self.buy_lava_pack()
                self.age(minutes, 'question_packs')
                self.lava_invoices[old]['status'] = status
                response = self.click('question_pack')
                self.assertEqual(response.status_code, 200, response.text)
                new_url = response.json()['url']
                self.assertNotEqual(new_url, old_url, 'the old pack link was handed out again')
                self.assertEqual([(b['offerId'], b['periodicity']) for b in self.lava_posts],
                                 [(PACK_OFFER, 'ONE_TIME'), (PACK_OFFER, 'ONE_TIME')])
                rows = self.pack_rows()
                self.assertEqual([(state, contract) for state, contract, _ in rows],
                                 [('expired', old), ('ready', rows[1][1])])
                self.assertEqual(rows[1][2], new_url)
                # The person still pays on the old page: the payment is never lost.
                outcome = self.grant_lava_pack(old).json()['outcome']
                self.assertEqual(outcome, 'pack_granted')
                self.assertEqual(self.packs(2)[0]['state'], 'paid')
                self.assertEqual(self.usage_of(self.other)['pack_questions_remaining'], PACK_SIZE)

    def test_relink_expired_pack_payment_still_grants(self):
        """DESIGN §3 process_pack_payment: a pack set `expired` by the replacement is still granted when its invoice
        is paid. Seeded directly so the webhook half is checked on its own. Red on aab74e6: outcome pack_unchanged."""
        old, _ = self.buy_lava_pack()
        with self.engine.begin() as conn:
            conn.execute(text("UPDATE question_packs SET state = 'expired' WHERE user_id = 2"))
        self.assertEqual(self.grant_lava_pack(old).json()['outcome'], 'pack_granted')
        self.assertEqual(self.packs(2)[0]['state'], 'paid')
        self.assertEqual(self.usage_of(self.other)['pack_questions_remaining'], PACK_SIZE)

    def test_relink_young_pack_link_reused(self):
        """GUARD: a pack link 1 minute old, Lava NEW -> the same link, no new invoice."""
        _, url = self.buy_lava_pack()
        self.age(1, 'question_packs')
        response = self.click('question_pack')
        self.assertEqual((response.status_code, response.json().get('url')), (200, url), response.text)
        self.assertEqual(len(self.lava_posts), 1)
