"""LAVA-PERIOD-END regression (DECISIONS 65). Fake Lava responses only; never calls a real payment service.

A paid Lava contract whose answer has no usable `expiredAt` (missing or not after the payment) must still give
Premium: the end is payment + the saved term (MONTHLY 1 month, PERIOD_YEAR 12), with one closed journal line.
"""
import logging
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta

from database.queries import LavaCheckout, User
from modules.usage import add_months
import test_lava
from test_lava import CONTRACT, RENEWAL, iso

LINE = "Lava period end from term"


SEEN = []  # every refusal-logger line of the last journal() block, shown when a status check fails


@contextmanager
def journal():
    """Collect formatted lines of the refusal logger that mention the period-end term (may stay empty)."""
    lines, log = [], logging.getLogger("lava.refusals")
    SEEN.clear()

    class Grab(logging.Handler):
        def emit(self, record):
            SEEN.append(record.getMessage())
            if LINE in record.getMessage():
                lines.append(self.format(record))
    handler = Grab(); log.addHandler(handler)
    try:
        yield lines
    finally:
        log.removeHandler(handler)


class LavaPeriodEndTests(test_lava.LavaTests):
    def run_case(self, expired_at, periodicity="MONTHLY", amount=799, start=None):
        """Send payment.success for a paid contract; return (response, journal lines about the period end)."""
        if start is not None:
            self.start = start
            with self.sessions() as db:
                db.get(LavaCheckout, "bound").created_at = start - timedelta(seconds=10)
                db.commit()
        if periodicity != "MONTHLY":
            with self.sessions() as db:
                db.get(LavaCheckout, "bound").periodicity = periodicity
                db.commit()
        self.snapshot.update(datetime=iso(self.start), periodicity=periodicity, expiredAt=expired_at,
                             receipt={"amount": amount, "currency": "RUB"})
        value = self.event(at=self.start)
        value["amount"] = amount
        with journal() as lines:
            response = self.send(value)
        return response, lines

    def period(self):
        with self.sessions() as db:
            u = db.get(User, 1)
            return u.current_period_start, u.current_period_end, u.current_period_interval, u.scheduled_cancel_at

    def term_line(self, lines, why, saved):
        self.assertEqual(len(lines), 1, lines)
        self.assertIn('"expired_at": "%s"' % why, lines[0])
        self.assertIn('"saved": "%s"' % saved, lines[0])
        self.assertNotIn("example.test", lines[0])  # no email
        self.assertNotIn(CONTRACT, lines[0])  # no contract id

    def test_1_monthly_expired_at_missing(self):
        r, lines = self.run_case(None)
        self.assertEqual(r.status_code, 200, (r.text, SEEN))
        self.assertEqual(r.json()["outcome"], "processed")
        self.assertEqual(self.state()["plan"], "premium")
        start, end, interval, _ = self.period()
        self.assertEqual((start, end, interval), (self.start, add_months(self.start, 1), "month"))
        self.term_line(lines, "missing", "MONTHLY")

    def test_2_expired_at_equal_to_payment(self):
        r, lines = self.run_case(iso(self.start))
        self.assertEqual(r.status_code, 200, (r.text, SEEN))
        self.assertEqual(self.state()["plan"], "premium")
        self.assertEqual(self.period()[1], add_months(self.start, 1))
        self.term_line(lines, "not_after_paid", "MONTHLY")

    def test_3_year_expired_at_missing(self):
        r, lines = self.run_case(None, "PERIOD_YEAR", 4790)
        self.assertEqual(r.status_code, 200, (r.text, SEEN))
        self.assertEqual(self.state()["plan"], "premium")
        start, end, interval, _ = self.period()
        self.assertEqual((end, interval), (add_months(self.start, 12), "year"))
        self.term_line(lines, "missing", "PERIOD_YEAR")

    def test_4_paid_on_31_january_ends_on_last_day_of_february(self):
        for year, last in ((2026, 28), (2024, 29)):
            with self.subTest(year=year):
                self.setUp()
                r, lines = self.run_case(None, start=datetime(year, 1, 31, 12, 0, 0))
                self.assertEqual(r.status_code, 200, (r.text, SEEN))
                self.assertEqual(self.period()[1], datetime(year, 2, last, 12, 0, 0))
                self.term_line(lines, "missing", "MONTHLY")

    def test_5_expired_at_after_payment_is_used_as_is(self):
        self.snapshot["expiredAt"] = iso(self.end)
        with journal() as lines:
            r = self.send(self.event())
        self.assertEqual(r.status_code, 200, (r.text, SEEN))
        self.assertEqual(self.period()[1], self.end)
        self.assertEqual(lines, [])

    def test_6_renewal_without_expired_at(self):
        self.assertEqual(self.send(self.event()).status_code, 200)
        self.snapshot["recurrentPayments"] = [{"id": RENEWAL, "datetime": iso(self.end), "status": "COMPLETED",
                                               "amount": 799, "currency": "RUB"}]
        self.snapshot["expiredAt"] = None
        with journal() as lines:
            r = self.send(self.event("subscription.recurring.payment.success", self.end))
        self.assertEqual(r.status_code, 200, (r.text, SEEN))
        start, end, _, _ = self.period()
        self.assertEqual((start, end), (self.end, add_months(self.end, 1)))
        self.term_line(lines, "missing", "MONTHLY")

    def test_7_cancelled_without_expired_at_keeps_access_to_term_end(self):
        self.snapshot.update(subscriptionStatus="CANCELLED", cancelledAt=iso(datetime.utcnow()))
        r, lines = self.run_case(None)
        self.assertEqual(r.status_code, 200, (r.text, SEEN))
        self.assertEqual(self.state()["plan"], "premium")
        _, end, _, cancel_at = self.period()
        self.assertEqual((end, cancel_at), (add_months(self.start, 1), add_months(self.start, 1)))
        self.term_line(lines, "missing", "MONTHLY")


# Only the numbered cases run here, not the inherited LavaTests ones.
for _name in [n for n in dir(test_lava.LavaTests) if n.startswith("test_")]:
    setattr(LavaPeriodEndTests, _name, None)


if __name__ == "__main__":
    unittest.main()
