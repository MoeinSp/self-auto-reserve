"""End-to-end test of the basket bot against tests/fake_site.py.

Run: python -m unittest tests.test_flow
"""
import asyncio
import os
import socket
import tempfile
import threading
import time
import unittest

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())

import uvicorn  # noqa: E402
from playwright.async_api import async_playwright  # noqa: E402

from pathlib import Path
from urllib.parse import urljoin
from app import config, db  # noqa: E402
config.DB_PATH = Path(tempfile.mkdtemp()) / "test.db"
db.init()
from app.cullinan import CullinanClient, Job, LoginFailed, SiteError, launch_browser  # noqa: E402
from app.jalali import normalize_date, to_jalali  # noqa: E402
from app.ratelimit import Throttle  # noqa: E402
from app.text import matches  # noqa: E402
from tests import fake_site  # noqa: E402


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeSiteTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        port = _free_port()
        cls.server = uvicorn.Server(uvicorn.Config(fake_site.app, port=port, log_level="warning"))
        threading.Thread(target=cls.server.run, daemon=True).start()
        while not cls.server.started:
            time.sleep(0.05)
        config.SITE_URL = f"http://127.0.0.1:{port}/"

    @classmethod
    def tearDownClass(cls):
        cls.server.should_exit = True

    async def asyncSetUp(self):
        fake_site.STOCK.clear()
        fake_site.PURCHASES.clear()
        fake_site.MENU.clear()
        fake_site.WEEK_SAVES.clear()
        fake_site.SALES.clear()
        fake_site.WEEK_CANCELS.clear()
        fake_site.state.pop("credit_days", None)
        self.pw = await async_playwright().start()
        self.browser = await launch_browser(self.pw)
        # Tiny intervals for tests only (the floors are bypassed on purpose).
        self.throttle = Throttle()
        self.throttle.min_interval = self.throttle.step_interval = 0.01

    async def asyncTearDown(self):
        await self.browser.close()
        await self.pw.stop()

    def client(self, password=fake_site.PASSWORD, codes=("0000", fake_site.CAPTCHA)):
        answers = iter(codes)

        async def solve(png, attempt):
            return next(answers, fake_site.CAPTCHA)

        return CullinanClient(self.browser, fake_site.USER, password, self.throttle, solve)

    async def test_buys_highest_priority_food(self):
        fake_site.STOCK["1405/08/05"] = {"ناهار": {"خوراک مرغ": 2, "جوجه كباب": 1}}
        c = self.client()
        job = Job(1, "1405/08/05", "ناهار", ["چلو کباب", "جوجه کباب", "*"])
        result = await c.attempt(job)
        await c.close()
        self.assertEqual(result.status, "bought", result.message)
        self.assertEqual(fake_site.PURCHASES, [("1405/08/05", "ناهار", "جوجه كباب", 1)])
        self.assertEqual((result.meal, result.food), ("ناهار", "جوجه کباب"))  # Persian ک

    async def test_waits_when_nothing_wanted(self):
        fake_site.STOCK["1405/08/05"] = {"ناهار": {"خوراک مرغ": 2}}
        c = self.client()
        result = await c.attempt(Job(1, "1405/08/05", "ناهار", ["جوجه کباب"]))
        self.assertEqual(result.status, "no_match")
        self.assertIn("ناهار: خوراک مرغ", result.seen)
        result = await c.attempt(Job(1, "1405/08/05", "شام", ["*"]))
        self.assertEqual(result.status, "empty")
        await c.close()
        self.assertEqual(fake_site.PURCHASES, [])

    async def test_buys_without_meal_from_any_open_row(self):
        fake_site.STOCK["1405/08/05"] = {"شام": {"عدس پلو": 1}}
        c = self.client()
        result = await c.attempt(Job(1, "1405/08/05", "", ["عدس پلو"]))
        await c.close()
        self.assertEqual(result.status, "bought", result.message)
        self.assertEqual(fake_site.PURCHASES, [("1405/08/05", "شام", "عدس پلو", 1)])

    async def test_reads_profile_name_and_credit(self):
        c = self.client()
        await c.login()
        profile = await c.read_profile()
        await c.close()
        self.assertEqual(profile.get("name"), "معین فیروزآبادی")
        self.assertIn("3,345,000", profile.get("credit", ""))

    async def test_reads_menu_and_reservations_from_week_page(self):
        fake_site.MENU["1405/08/05"] = {
            "صبحانه": {"foods": [], "locked": True},
            "ناهار": {"foods": ["جوجه کباب", "خوراک مرغ"], "reserved": "خوراک مرغ"},
            "شام": {"foods": ["عدس پلو", "کوکو"], "locked": True},
        }
        c = self.client()
        menu = await c.read_menu("1405/08/05")
        await c.close()
        self.assertEqual(menu, {
            "صبحانه": {"foods": [], "reserved": "", "locked": True},
            "ناهار": {"foods": ["جوجه کباب", "خوراک مرغ"], "reserved": "خوراک مرغ", "locked": False},
            # Past days are locked but still list their foods.
            "شام": {"foods": ["عدس پلو", "کوکو"], "reserved": "", "locked": True},
        })
        self.assertEqual(fake_site.PURCHASES, [])

    async def test_reads_next_week_for_one_meal(self):
        fake_site.MENU["1405/08/12"] = {"شام": {"foods": ["ماکارونی"]}, "ناهار": {"foods": ["کباب"]}}
        c = self.client()
        menu = await c.read_menu("1405/08/12", "شام")
        await c.close()
        self.assertEqual(menu, {"شام": {"foods": ["ماکارونی"], "reserved": "", "locked": False}})

    async def test_job_skips_reserved_meal(self):
        from app.worker import Worker

        fake_site.MENU["1405/08/05"] = {"ناهار": {"foods": ["جوجه کباب"], "reserved": "جوجه کباب"}}
        c = self.client()
        row = {"id": 9, "account_id": 999, "meal": "ناهار", "date": "1405/08/05"}
        self.assertEqual(await Worker()._reserved_food(c, row), "جوجه کباب")
        await c.close()
        # A reservation saved for the account answers without opening the site.
        with db.tx() as conn:
            conn.execute("INSERT OR IGNORE INTO users (id, username, password_hash, created_at) VALUES (1, 'u', 'x$y', 0)")
            conn.execute("INSERT OR IGNORE INTO accounts (id, user_id, site_username, site_password_enc) VALUES (998, 1, '9', 'e')")
        db.save_reservations(998, {"1405/08/06": {"شام": "عدسی", "ناهار": ""}})
        self.assertEqual(await Worker()._reserved_food(None, {**row, "account_id": 998, "id": 10, "meal": "شام", "date": "1405/08/06"}), "عدسی")

    async def test_check_basket_is_quick(self):
        # Real throttle settings: an on-demand test must not wait the polling interval.
        self.throttle = Throttle()
        c = self.client()
        c.interactive = True
        started = time.monotonic()
        await c.check_basket()
        await c.close()
        self.assertLess(time.monotonic() - started, 15)

    async def test_wrong_password_stops(self):
        c = self.client(password="bad")
        with self.assertRaises(LoginFailed):
            await c.login()
        await c.close()

    async def test_sign_in_with_site_account_without_registering(self):
        from unittest import mock

        from starlette.requests import Request

        from app import captcha, web

        config.SECRET_KEY = config.SECRET_KEY or "test-secret"  # the site password is stored encrypted
        web.worker.browser = self.browser
        web.worker.login_throttles.clear()
        with mock.patch.object(captcha, "ocr", return_value=fake_site.CAPTCHA):
            req = Request({"type": "http", "session": {}})
            res = await web.login_with_site(req, site_username=fake_site.USER, site_password=fake_site.PASSWORD)
            uid = req.session["uid"]
            with db.tx() as c:
                user = c.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
                acc = c.execute("SELECT * FROM accounts WHERE user_id = ?", (uid,)).fetchall()
            self.assertEqual(user["username"], fake_site.USER + "@self")
            self.assertFalse(web.security.verify_password("", user["password_hash"]))  # no panel password
            self.assertEqual([a["site_username"] for a in acc], [fake_site.USER])
            self.assertEqual(acc[0]["display_name"], "معین فیروزآبادی")
            self.assertEqual(web.security.decrypt(acc[0]["site_password_enc"]), fake_site.PASSWORD)
            self.assertIn("#reserves", res.headers["location"])
            # Signing in again reuses the same panel user and account.
            req2 = Request({"type": "http", "session": {}})
            await web.login_with_site(req2, site_username=fake_site.USER, site_password=fake_site.PASSWORD)
            self.assertEqual(req2.session["uid"], uid)
            with db.tx() as c:
                self.assertEqual(c.execute("SELECT COUNT(*) FROM accounts WHERE user_id = ?", (uid,)).fetchone()[0], 1)
            # A wrong site password doesn't sign in.
            req3 = Request({"type": "http", "session": {}})
            await web.login_with_site(req3, site_username=fake_site.USER, site_password="wrong")
            self.assertNotIn("uid", req3.session)
            self.assertIn("اشتباه", req3.session["flash"])

    async def test_sale_waits_in_basket_until_bought(self):
        fake_site.MENU["1405/08/06"] = {
            "ناهار": {"foods": ["قیمه"], "reserved": "قیمه"},
            "شام": {"foods": ["کوکو"], "reserved": "کوکو", "locked": True},
        }
        c = self.client()
        info = await c.sell_to_basket("1405/08/06", "ناهار")
        self.assertEqual((info["state"], info["food"], info["price"]), ("listed", "قیمه", "250,000 ریال"))
        self.assertIn("در سبد غذایی برای فروش قرار دارد", info["status"])
        self.assertEqual(fake_site.SALES, [("1405/08/06", "ناهار")])
        # Selling again doesn't click anything; checking only reads.
        self.assertEqual((await c.sell_to_basket("1405/08/06", "ناهار"))["state"], "listed")
        self.assertEqual((await c.sale_status("1405/08/06", "ناهار"))["state"], "listed")
        self.assertEqual(fake_site.SALES, [("1405/08/06", "ناهار")])
        # Taken back out, then put in again and bought by someone.
        self.assertEqual((await c.cancel_sale("1405/08/06", "ناهار"))["state"], "reserved")
        await c.sell_to_basket("1405/08/06", "ناهار")
        fake_site.MENU["1405/08/06"]["ناهار"].update(reserved=None, listed=False)
        self.assertEqual((await c.sale_status("1405/08/06", "ناهار"))["state"], "gone")
        for meal in ("شام", "صبحانه"):  # locked, never reserved
            with self.assertRaises(SiteError):
                await c.sell_to_basket("1405/08/06", meal)
        await c.close()
        self.assertEqual(len(fake_site.SALES), 2)

    async def test_after_a_buy_reservations_menu_and_credit_are_read(self):
        from app.worker import Worker

        with db.tx() as c:
            c.execute("INSERT OR IGNORE INTO users (id, username, password_hash, created_at) VALUES (1, 'u', 'x$y', 0)")
            aid = c.execute(
                "INSERT INTO accounts (user_id, site_username, site_password_enc, credit) VALUES (1, 'buy', 'e', '1 ریال')"
            ).lastrowid
        from app import jalali

        today = jalali.today_str()
        if not any(today in w for w in fake_site.WEEKS):
            self.skipTest("today is outside the fake site's weeks")
        fake_site.MENU[today] = {"ناهار": {"foods": ["قیمه"], "reserved": "قیمه"}}
        c = self.client()
        await c.login()
        note = await Worker()._after_change(c, aid)
        await c.close()
        self.assertIn("جدول رزروها به‌روز شد", note)
        self.assertIn("3,345,000", note)
        with db.tx() as conn:
            self.assertIn("3,345,000", conn.execute("SELECT credit FROM accounts WHERE id = ?", (aid,)).fetchone()["credit"])
        self.assertEqual(db.reservations(aid, today).get(today), {"ناهار": "قیمه"})

    async def test_kept_session_skips_the_login(self):
        from app.worker import Worker

        sale = "FoodBasket/FoodBasketSale.aspx"
        w = Worker()
        w.browser = self.browser
        first = self.client()
        steps = []
        first.step = steps.append
        await w._lend_session(9, first)
        await first.ensure_login()  # a new session: the first page signs in
        await first._open(sale)
        self.assertIn("در حال ورود به سلف…", steps)
        await w._return_session(9, first)
        self.assertIn(-9, w.sessions)
        logins = len(self.throttle._logins)

        second, third = self.client(), self.client()
        await w._lend_session(9, second)
        await w._lend_session(9, third)  # a basket job at the same time shares it too
        self.assertIs(second.context, first.context)
        self.assertIs(third.context, first.context)
        steps.clear()
        second.step = steps.append
        await second.ensure_login()  # no request at all
        page = await second._open(sale)
        self.assertIn(sale, page.url)
        self.assertEqual((await second.read_profile())["name"], "معین فیروزآبادی")
        self.assertEqual(len(self.throttle._logins), logins)
        self.assertNotIn("در حال ورود به سلف…", steps)
        # A failed login drops the session, but the tab still using it keeps working until it ends.
        await w._return_session(9, second, keep=False)
        self.assertNotIn(-9, w.sessions)
        self.assertIn(sale, (await third._open(sale)).url)
        await w._return_session(9, third)
        self.assertNotIn(-9, w.sessions)

    async def test_week_choices_reserve_change_and_cancel_together(self):
        fake_site.MENU.update({
            "1405/08/10": {"ناهار": {"foods": ["قیمه", "کباب"]}, "شام": {"foods": ["کوکو"], "reserved": "کوکو"}},
            "1405/08/11": {"ناهار": {"foods": ["جوجه", "عدس پلو"], "reserved": "جوجه"}},
            "1405/08/12": {"ناهار": {"foods": ["ماکارونی"], "reserved": "ماکارونی", "locked": True}},
            "1405/08/03": {"شام": {"foods": ["سوپ"]}},
        })
        c = self.client()
        results = await c.save_week_choices({
            "1405/08/10": {"ناهار": "کباب", "شام": ""},  # new + cancel
            "1405/08/11": {"ناهار": "عدس پلو"},  # change
            "1405/08/12": {"ناهار": ""},  # locked
            "1405/08/03": {"شام": "سوپ"},  # the week before
        })
        await c.close()
        self.assertIn("★ 1405/08/10 (ناهار): «کباب» رزرو شد", results)
        self.assertIn("★ 1405/08/10 (شام): رزرو لغو شد", results)
        self.assertIn("★ 1405/08/11 (ناهار): «عدس پلو» رزرو شد", results)
        self.assertIn("★ 1405/08/03 (شام): «سوپ» رزرو شد", results)
        self.assertTrue(any(r.startswith("✗ 1405/08/12") and "قفل" in r for r in results), results)
        menu = fake_site.MENU
        self.assertEqual((menu["1405/08/10"]["ناهار"]["reserved"], menu["1405/08/10"]["شام"]["reserved"]), ("کباب", None))
        self.assertEqual(menu["1405/08/11"]["ناهار"]["reserved"], "عدس پلو")
        self.assertEqual(menu["1405/08/12"]["ناهار"]["reserved"], "ماکارونی")
        self.assertEqual(fake_site.WEEK_CANCELS, [("1405/08/10", "شام")])
        # One save per meal and week: lunch of the 10th and 11th went in one press.
        self.assertEqual(sorted(fake_site.WEEK_SAVES), [("1405/08/03", "شام"), ("1405/08/10", "ناهار"), ("1405/08/11", "ناهار")])

    async def test_sale_state_needs_the_sites_words(self):
        day = fake_site.MENU["1405/08/06"] = {"ناهار": {"foods": ["قیمه"], "reserved": "قیمه", "eaten": True}}
        c = self.client()
        self.assertEqual((await c.sale_status("1405/08/06", "ناهار"))["state"], "closed")
        self.assertEqual((await c.sell_to_basket("1405/08/06", "ناهار", skip_unsellable=True))["status"], "خورده شده")
        # Buttons gone after serving ended: still waiting / still reserved, not sold.
        day["ناهار"] = {"foods": ["قیمه"], "reserved": "قیمه", "listed": True, "ended": True}
        self.assertEqual((await c.sale_status("1405/08/06", "ناهار"))["state"], "listed")
        with self.assertRaises(SiteError):
            await c.cancel_sale("1405/08/06", "ناهار")
        day["ناهار"]["listed"] = False
        self.assertEqual((await c.sale_status("1405/08/06", "ناهار"))["state"], "closed")
        self.assertEqual((await c.sale_status("1405/08/06", "شام"))["state"], "gone")
        await c.close()
        self.assertEqual(fake_site.SALES, [])

    async def test_auto_basket_lists_then_checks_once_when_serving_ends(self):
        import datetime as dt
        from unittest import mock

        from app import jalali
        from app.worker import Worker

        date = "1405/08/06"
        at = lambda h, m: dt.datetime(2026, 10, 28, h, m, tzinfo=jalali.IRAN_TZ)
        with db.tx() as conn:
            conn.execute("INSERT OR IGNORE INTO users (id, username, password_hash, created_at) VALUES (1, 'u', 'x$y', 0)")
            conn.execute("UPDATE accounts SET auto_basket = 0")
            aid = conn.execute(
                "INSERT INTO accounts (user_id, site_username, site_password_enc, auto_basket, auto_basket_lead) "
                "VALUES (1, 'auto-basket', 'e', 1, 30)").lastrowid
        self.throttle.logins_per_hour = 0  # every "restart" below signs in again (test only)
        clock = [at(13, 29)]

        def worker():
            w = Worker()
            w.browser = self.browser
            w.client_for = lambda *a, **k: self.client()
            return w

        async def tick(w):
            w._auto_basket()
            w._auto_basket_results()
            while w.busy(1):
                await asyncio.sleep(0.05)
            for op in w.op_list.get(1, []):
                self.assertEqual(op["state"], "ok", op["message"])

        def run():
            return next(r for r in db.auto_runs(aid) if r["date"] == date and r["meal"] == "ناهار")

        def reset(**lunch):
            with db.tx() as conn:
                conn.execute(f"DELETE FROM auto_basket_runs WHERE site_id = {db.SITE}", (aid,))
                conn.execute(f"DELETE FROM basket_sales WHERE site_id = {db.SITE}", (aid,))
            fake_site.SALES.clear()
            fake_site.MENU[date] = {"ناهار": {"foods": ["قیمه"], "reserved": "قیمه", **lunch}}
            db.save_reservations(aid, {date: {"صبحانه": "", "ناهار": "قیمه", "شام": ""}})

        real_time = time.time
        offset = [0.0]  # moves the clock of app code along with `clock`

        def set_clock(h, m):
            clock[0] = at(h, m)
            offset[0] = clock[0].timestamp() - real_time()

        with mock.patch.object(jalali, "now_iran", lambda: clock[0]), \
                mock.patch("time.time", lambda: real_time() + offset[0]):
            set_clock(13, 29)
            reset()
            w = worker()
            await tick(w)
            self.assertEqual(w.op_list, {})  # 31 minutes left: too early for a lead of 30
            set_clock(13, 30)
            await tick(w)
            op = w.ops[1]
            self.assertEqual(op["state"], "ok", op["message"])
            self.assertIn("ساعت 13:30 در سبد گذاشته شد (30 دقیقه مانده به پایان مهلت 14:00)", op["message"])
            self.assertEqual((run()["status"], fake_site.SALES), ("listed", [(date, "ناهار")]))

            # A restart neither lists again nor forgets the check; it runs at 14:00, once.
            w = worker()
            set_clock(13, 59)
            await tick(w)
            self.assertEqual(w.op_list, {})
            fake_site.MENU[date]["ناهار"].update(reserved=None, listed=False)  # someone bought it
            set_clock(14, 0)
            await tick(w)
            await tick(w)
            self.assertEqual(len(w.op_list[1]), 1)
            self.assertIn("ساعت 14:00 بررسی شد (پایان مهلت 14:00): «قیمه»", w.ops[1]["message"])
            self.assertIn("فروخته شد ✓ · اعتبار جدید: 3,345,000", w.ops[1]["message"])
            self.assertEqual((run()["status"], db.sales(aid, date)[date]["ناهار"]["status"]), ("sold", "sold"))
            self.assertEqual(db.reservations(aid, date), {})

            # Nobody bought it, and the site took its buttons away: unsold, and still reserved.
            for after in ({"ended": True}, {"ended": True, "listed": False}, {}):
                w = worker()
                set_clock(13, 45)
                reset()
                await tick(w)
                fake_site.MENU[date]["ناهار"].update(after)
                set_clock(14, 0)
                await tick(w)
                self.assertIn("هنوز فروخته نشده", w.ops[1]["message"])
                self.assertEqual((run()["status"], db.sales(aid, date)[date]["ناهار"]["status"]), ("listed", "listed"))
                w = worker()  # a restart neither repeats the first look nor forgets the last one
                set_clock(14, 9)
                await tick(w)
                self.assertEqual(w.op_list, {})
                set_clock(14, 10)
                await tick(w)
                await tick(w)
                self.assertEqual(len(w.op_list[1]), 1)
                self.assertIn("ساعت 14:10 بررسی شد (پایان مهلت 14:10)", w.ops[1]["message"])
                self.assertIn("تا پایان مهلت فروخته نشد", w.ops[1]["message"])
                self.assertEqual((run()["status"], db.sales(aid, date)[date]["ناهار"]["status"]), ("unsold", "unsold"))
                self.assertEqual(db.reservations(aid, date), {date: {"ناهار": "قیمه"}})

            # Sold in the extra minutes.
            w = worker()
            set_clock(13, 45)
            reset()
            await tick(w)
            set_clock(14, 0)
            await tick(w)
            fake_site.MENU[date]["ناهار"].update(reserved=None, listed=False)
            set_clock(14, 10)
            await tick(w)
            self.assertEqual((run()["status"], db.sales(aid, date)[date]["ناهار"]["status"]), ("sold", "sold"))

            # Put in the basket in the extra minutes: only the last look; after them, not at all.
            w = worker()
            set_clock(14, 4)
            reset()
            await tick(w)
            self.assertEqual(len(w.op_list[1]), 1)
            self.assertIn("ساعت 14:04 در سبد گذاشته شد (4 دقیقه بعد از 14:00، در مهلت اضافه تا 14:10)", w.ops[1]["message"])
            set_clock(14, 10)
            await tick(w)
            self.assertEqual((len(w.op_list[1]), run()["status"]), (2, "unsold"))
            reset()
            w = worker()
            await tick(w)
            self.assertEqual((w.op_list, fake_site.SALES), ({}, []))

            # Words the bot doesn't know are passed on, never called a sale.
            w = worker()
            set_clock(13, 45)
            reset()
            await tick(w)
            fake_site.MENU[date]["ناهار"].update(ended=True, listed=False, sale_status="مهلت تمام شده")
            set_clock(14, 10)
            await tick(w)
            self.assertIn("متن سایت: مهلت تمام شده", w.ops[1]["message"])
            self.assertEqual((run()["status"], db.sales(aid, date)[date]["ناهار"]["status"]), ("unknown", "listed"))

            # Eaten: left alone, and not asked again (even after a restart).
            set_clock(13, 45)
            reset(eaten=True)
            await tick(worker())
            self.assertEqual((run()["status"], run()["note"], fake_site.SALES), ("skipped", "خورده شده", []))
            w = worker()
            await tick(w)
            self.assertEqual(w.op_list, {})

            # Taken out by the user: not put back, and nothing to check.
            reset()
            await tick(worker())
            db.drop_sale(aid, date, "ناهار")
            w = worker()
            await tick(w)
            set_clock(14, 0)
            await tick(w)
            self.assertEqual((run()["status"], w.op_list), ("cancelled", {}))

            # Reservations read too long ago (or never): the sale page is asked.
            set_clock(13, 45)
            reset()
            with db.tx() as conn:
                conn.execute(f"DELETE FROM reservations WHERE site_id = {db.SITE}", (aid,))
            await tick(worker())
            self.assertEqual(fake_site.SALES, [(date, "ناهار")])

            # The site can't be read: tried a few times, 5 minutes apart, then given up.
            # A wrong password stops the checks, so the account isn't locked.
            w = worker()
            calls = []
            w.auto_basket_result = lambda *a: calls.append(a) or True
            for minute in (0, 1, 6, 12, 18, 24):
                set_clock(14, minute)
                if minute == 1:
                    db.set_login_state(aid, False, "رمز")
                    await tick(w)
                    db.set_login_state(aid, True)
                await tick(w)
            self.assertEqual((len(calls), run()["status"]), (3, "unknown"))
        with db.tx() as conn:
            conn.execute("DELETE FROM accounts WHERE id = ?", (aid,))

    async def test_auto_reserve_opens_hidden_meal_tabs(self):
        # Only the lunch tab is open on the real page; dinner sits in a hidden tab.
        fake_site.MENU["1405/08/09"] = {"ناهار": {"foods": ["قیمه"], "reserved": "قیمه"}, "شام": {"foods": ["ماکارونی", "کتلت"]}}
        fake_site.MENU["1405/08/10"] = {"ناهار": {"foods": ["کباب"]}, "شام": {"foods": ["عدسی"], "locked": True}}
        c = self.client()
        results = await c.auto_reserve_week("1405/08/09", ["ناهار", "شام"])
        await c.close()
        self.assertEqual(fake_site.WEEK_SAVES, [("1405/08/10", "ناهار"), ("1405/08/09", "شام")], results)
        self.assertEqual(fake_site.MENU["1405/08/09"]["شام"]["reserved"], "ماکارونی")
        self.assertIn("★ 1405/08/09 (شام): ثبت شد («ماکارونی»)", results)

    async def test_auto_reserve_follows_priorities_and_milk(self):
        from app.worker import priorities

        fake_site.MENU["1405/08/09"] = {
            "صبحانه": {"foods": ["پنیر/خیار/نان/چای/قند", "کره/مربا/شیرطعم دار/نان", "شیر/حلواشکری/نان"]},
            "شام": {"foods": ["ماکارونی,ترشی", "فلافل,گوجه"]},
        }
        acc = {"priority_breakfast": "پنیر", "priority_lunch": "", "priority_dinner": "کباب\nفلافل", "milk_pref": "flavored"}
        c = self.client()
        results = await c.auto_reserve_week("1405/08/09", ["صبحانه", "شام"], priorities(acc))
        await c.close()
        self.assertEqual(fake_site.MENU["1405/08/09"]["صبحانه"]["reserved"], "کره/مربا/شیرطعم دار/نان", results)
        # The fake site books the shown option; its first option is what a real "select" would change.
        self.assertIn("★ 1405/08/09 (شام): ثبت شد («فلافل,گوجه»)", results)
        self.assertIn("★ 1405/08/09 (صبحانه): ثبت شد («کره/مربا/شیرطعم دار/نان»)", results)

    async def test_auto_reserve_reports_days_the_site_did_not_save(self):
        fake_site.MENU["1405/08/09"] = {"شام": {"foods": ["ماکارونی"]}}
        fake_site.MENU["1405/08/10"] = {"شام": {"foods": ["عدسی"]}}
        fake_site.state["credit_days"] = 1  # credit for one dinner only
        c = self.client()
        results = await c.auto_reserve_week("1405/08/09", ["شام"])
        await c.close()
        self.assertEqual(fake_site.WEEK_SAVES, [("1405/08/09", "شام")])
        self.assertIn("★ 1405/08/09 (شام): ثبت شد («ماکارونی»)", results)
        self.assertIn("✗ 1405/08/10 (شام): ثبت نشد («عدسی»)", results)

    async def test_refresh_reads_this_and_next_week_for_everyone(self):
        from unittest import mock

        from app import jalali
        from app.worker import Worker

        with db.tx() as conn:
            conn.execute("INSERT OR IGNORE INTO users (id, username, password_hash, created_at) VALUES (1, 'u', 'x$y', 0)")
            conn.execute("INSERT OR IGNORE INTO accounts (id, user_id, site_username, site_password_enc) VALUES (1, 1, '1', 'e')")
        fake_site.MENU["1405/08/05"] = {"ناهار": {"foods": ["قیمه"], "reserved": "قیمه"}}
        fake_site.MENU["1405/08/12"] = {"شام": {"foods": ["ماکارونی", "کتلت"]}}
        w = Worker()
        w.browser = self.browser
        c = self.client()
        with mock.patch.object(w, "client_for", return_value=c), \
                mock.patch.object(jalali, "today_str", return_value="1405/08/05"), \
                mock.patch.object(jalali, "get_next_week_days", return_value=[{"date": "1405/08/09"}]):
            self.assertTrue(w.refresh_week_menu(1, 1))
            self.assertFalse(w.refresh_week_menu(1, 1))  # one at a time
            while "finished" not in w.ops[1] or c.page:  # the context itself is kept (w.sessions)
                await asyncio.sleep(0.05)
        self.assertEqual(w.ops[1]["state"], "ok", w.ops[1]["message"])
        self.assertFalse(w.menu_refreshing)
        menu = db.week_menu("1405/08/02")
        self.assertEqual(len(menu), 14)
        self.assertEqual(menu["1405/08/05"]["ناهار"], ["قیمه"])
        self.assertEqual(menu["1405/08/05"], {"صبحانه": [], "ناهار": ["قیمه"], "شام": []})  # empty meals kept
        # The same read stores what this account has reserved.
        self.assertEqual(db.reservations(1, "1405/08/02"), {"1405/08/05": {"ناهار": "قیمه"}})

        # A meal whose grid is missing from the page keeps the foods saved before.
        fake_site.HIDE_GRIDS.add("Lunch")
        try:
            with mock.patch.object(w, "client_for", return_value=self.client()),                     mock.patch.object(jalali, "today_str", return_value="1405/08/05"),                     mock.patch.object(jalali, "get_next_week_days", return_value=[]):
                self.assertTrue(w.refresh_week_menu(1, 1))
                while "finished" not in w.ops[1] or w.ops[1]["state"] == "running":
                    await asyncio.sleep(0.05)
                await asyncio.sleep(0.3)
        finally:
            fake_site.HIDE_GRIDS.clear()
        self.assertEqual(w.ops[1]["state"], "ok", w.ops[1]["message"])
        self.assertEqual(db.week_menu("1405/08/05")["1405/08/05"]["ناهار"], ["قیمه"])
        self.assertEqual(menu["1405/08/12"]["شام"], ["ماکارونی", "کتلت"])


    async def test_messages_page_after_sign_in_is_not_mistaken_for_login(self):
        fake_site.MENU["1405/08/06"] = {"ناهار": {"foods": ["قیمه"], "reserved": "قیمه"}}
        fake_site.DETOUR["left"] = 2  # the next two pages show «مدیریت نامه‌ها» instead
        c = self.client()
        try:
            await c.login()
            page = await c._goto(urljoin(config.SITE_URL, fake_site.MESSAGES_PATH.lstrip("/")))
            self.assertFalse(await c._on_login_page(page))  # its «نامهٔ جدید» box isn't the login form
            fake_site.DETOUR["left"] = 2
            week = await c.read_week("1405/08/06")
            self.assertEqual(week["1405/08/06"]["ناهار"]["reserved"], "قیمه")
            self.assertEqual(fake_site.DETOUR["left"], 0)

            # A site that never lets go: a clear error, and the page is kept for tuning the bot.
            fake_site.DETOUR["left"] = -1
            await c.page.close()
            with self.assertRaises(SiteError) as err:
                await c.sale_status("1405/08/06", "ناهار")
            self.assertIn("نامه", str(err.exception))
            self.assertTrue(list((config.DATA_DIR / "detours").glob("*.html")))
        finally:
            fake_site.DETOUR["left"] = 0
            await c.close()

    async def test_forced_unread_messages_are_opened_and_passed_on(self):
        fake_site.MENU["1405/08/06"] = {"ناهار": {"foods": ["قیمه"], "reserved": "قیمه"}}
        c = self.client()
        got = []
        c.on_message = lambda title, text, date: got.append((title, text, date))
        try:
            await c.login()
            fake_site.FORCED[:] = [
                {"title": "تعطیلی سلف", "text": "فردا سلف بسته است"},
                {"title": "قدیمی", "text": "قبلاً خوانده شده", "read": True},
                {"title": "تغییر ساعت", "text": "شام دیرتر تمام می‌شود"},
            ]
            self.assertEqual((await c.sale_status("1405/08/06", "ناهار"))["state"], "reserved")
            self.assertEqual(fake_site.OPENED, ["تعطیلی سلف", "تغییر ساعت"])  # read ones are left alone
            self.assertEqual([g[0] for g in got], fake_site.OPENED)
            self.assertIn("فردا سلف بسته است", got[0][1])
            self.assertEqual(got[0][2], "1405/09/04 12:00:35")

            # Opening it doesn't help: no endless clicking, and the clear error as before.
            fake_site.OPENED.clear()
            fake_site.FORCED[:] = [{"title": "گیر کرده", "text": "x", "stuck": True}]
            with self.assertRaises(SiteError) as err:
                await c.sale_status("1405/08/06", "ناهار")
            self.assertIn("نامه", str(err.exception))
            self.assertLessEqual(len(fake_site.OPENED), 2)
        finally:
            fake_site.FORCED.clear()
            fake_site.OPENED.clear()
            await c.close()

    async def test_only_a_real_login_shares_an_account(self):
        from unittest import mock

        from app import captcha, security
        from app.worker import Worker

        config.SECRET_KEY = config.SECRET_KEY or "test-secret"
        ids = {}
        with db.tx() as conn:
            conn.execute("DELETE FROM accounts")
            for uid, (name, password) in enumerate(
                    [("owner", fake_site.PASSWORD), ("copy", fake_site.PASSWORD), ("stranger", "guess")], 71):
                conn.execute("INSERT OR IGNORE INTO users (id, username, password_hash, created_at) VALUES (?, ?, 'x$y', 0)",
                             (uid, name))
                ids[name] = conn.execute(
                    "INSERT INTO accounts (user_id, site_username, site_password_enc) VALUES (?, ?, ?)",
                    (uid, fake_site.USER, security.encrypt(password))).lastrowid
        fake_site.MENU["1405/08/06"] = {"ناهار": {"foods": ["قیمه"], "reserved": "قیمه"}}
        w = Worker()
        w.browser = self.browser
        w.throttles = {aid: Throttle(0.01, 0.01, 0, 1000, 100) for aid in ids.values()}
        for t in w.throttles.values():
            t._min = t._step = 0.01

        async def check(name, uid):
            self.assertTrue(w.check_sale(uid, ids[name], "1405/08/06", "ناهار"))
            while w.busy(uid):
                await asyncio.sleep(0.05)
            return w.ops[uid]["state"]

        with mock.patch.object(captcha, "ocr", return_value=fake_site.CAPTCHA):
            # The owner's panel sells the meal.
            w.sell_to_basket(71, ids["owner"], "1405/08/06", ["ناهار"])
            while w.busy(71):
                await asyncio.sleep(0.05)
            self.assertEqual(w.ops[71]["state"], "ok", w.ops[71]["message"])
            # A site error page after sending a wrong password is no login.
            fake_site.state["login_error_page"] = True
            try:
                await check("stranger", 73)
                with self.assertRaises(SiteError):
                    await w.verify_site_login(fake_site.USER, "guess")
            finally:
                fake_site.state.pop("login_error_page")
            self.assertNotEqual(db.site_of(ids["stranger"]), db.site_of(ids["owner"]))
            self.assertEqual(await check("stranger", 73), "error")
            self.assertNotEqual(db.site_of(ids["stranger"]), db.site_of(ids["owner"]))
            self.assertEqual(db.sales(ids["stranger"], "1405/08/01"), {})
            # The right password, really signed in: one account from now on, also for the session.
            self.assertEqual(db.sales(ids["copy"], "1405/08/01"), {})
            self.assertEqual(await check("copy", 72), "ok")
            self.assertEqual(db.site_of(ids["copy"]), db.site_of(ids["owner"]))
            self.assertEqual(db.sales(ids["copy"], "1405/08/01")["1405/08/06"]["ناهار"]["status"], "listed")
            self.assertIs(w.throttle(ids["copy"]), w.throttle(ids["owner"]))
            self.assertIsNot(w.throttle(ids["stranger"]), w.throttle(ids["owner"]))
            logins = len(w.throttle(ids["owner"])._logins)
            self.assertEqual(logins, 2)  # both copies' logins count
            self.assertEqual(await check("copy", 72), "ok")  # on the owner's session
            self.assertEqual(len(w.throttle(ids["owner"])._logins), logins)
            # Each sees the other's ops.
            self.assertEqual({o["id"] for o in w.user_ops(71)}, {o["id"] for o in w.user_ops(72)})
            self.assertFalse({o["id"] for o in w.user_ops(73)} & {o["id"] for o in w.user_ops(71)})
        for context, _ in w.sessions.values():
            await context.close()
        with db.tx() as conn:
            conn.execute("DELETE FROM users WHERE id IN (71, 72, 73)")

    async def test_ops_queue_per_account_and_run_accounts_in_parallel(self):
        from unittest import mock

        from app.worker import Worker

        with db.tx() as conn:
            conn.execute("INSERT OR IGNORE INTO users (id, username, password_hash, created_at) VALUES (1, 'u', 'x$y', 0)")
            for aid in (31, 32):
                conn.execute("INSERT OR IGNORE INTO accounts (id, user_id, site_username, site_password_enc) "
                             "VALUES (?, 1, ?, 'e')", (aid, str(aid)))
        w = Worker()
        w.browser = self.browser
        gate = asyncio.Event()
        order = []

        def job(name):
            async def run(client):
                order.append(f"start {name}")
                await gate.wait()
                order.append(f"end {name}")
                return name
            return run

        with mock.patch.object(w, "client_for", side_effect=lambda *a, **k: self.client()):
            self.assertTrue(w.start_op(1, "اول", job("a1"), account_id=31))
            self.assertTrue(w.start_op(1, "دوم", job("a2"), account_id=31))
            self.assertFalse(w.start_op(1, "دوم", job("a2"), account_id=31))  # same op already waiting
            with db.tx() as conn:  # another user's copy of account 31: the same queue
                conn.execute("INSERT OR IGNORE INTO users (id, username, password_hash, created_at) VALUES (61, 'q', 'x$y', 0)")
                conn.execute("INSERT INTO accounts (id, user_id, site_username, site_password_enc) VALUES (34, 61, '31', 'e')")
            db.verify_account(31, "31", "e")
            db.verify_account(34, "31", "e")
            self.assertFalse(w.start_op(61, "دوم", job("a2"), account_id=34))
            self.assertEqual(w._pending_ops(34), w._pending_ops(31))
            self.assertTrue(w.start_op(1, "سوم", job("b1"), account_id=32))
            await asyncio.sleep(0.3)
            states = {op["title"]: op["state"] for op in w.user_ops(1)}
            self.assertEqual(states, {"اول": "running", "دوم": "queued", "سوم": "running"})
            self.assertTrue(w.busy(1))
            gate.set()
            while w.busy(1):
                await asyncio.sleep(0.05)
        self.assertLess(order.index("end a1"), order.index("start a2"))  # one account: one at a time
        self.assertLess(order.index("start b1"), order.index("end a1"))  # other account: in parallel
        self.assertEqual([op["state"] for op in w.user_ops(1)], ["ok", "ok", "ok"])

    async def test_batch_reserves_and_sells_in_one_run(self):
        from unittest import mock

        from app import jalali
        from app.worker import Worker

        fake_site.MENU["1405/08/06"] = {"ناهار": {"foods": ["قیمه"], "reserved": "قیمه"}}
        fake_site.MENU["1405/08/07"] = {"ناهار": {"foods": ["قیمه", "کباب"]}, "شام": {"foods": ["کوکو"], "reserved": "کوکو"}}
        with db.tx() as conn:
            conn.execute("INSERT OR IGNORE INTO users (id, username, password_hash, created_at) VALUES (1, 'u', 'x$y', 0)")
            conn.execute("INSERT OR IGNORE INTO accounts (id, user_id, site_username, site_password_enc) VALUES (33, 1, '33', 'e')")
        w = Worker()
        w.browser = self.browser
        c = self.client()
        with mock.patch.object(w, "client_for", return_value=c), \
                mock.patch.object(jalali, "today_str", return_value="1405/08/05"), \
                mock.patch.object(jalali, "get_next_week_days", return_value=[]):
            self.assertTrue(w.run_batch(1, 33, {"1405/08/07": {"ناهار": "کباب", "شام": ""}},
                                        [("1405/08/06", "ناهار")], []))
            while w.busy(1):
                await asyncio.sleep(0.05)
        op = w.ops[1]
        self.assertEqual(op["state"], "ok", op["message"])
        self.assertIn("3 مورد ثبت شد", op["message"])
        self.assertEqual(fake_site.SALES, [("1405/08/06", "ناهار")])
        self.assertEqual(fake_site.MENU["1405/08/07"]["ناهار"]["reserved"], "کباب")
        self.assertFalse(fake_site.MENU["1405/08/07"]["شام"].get("reserved"))
        self.assertEqual(db.sales(33, "1405/08/06")["1405/08/06"]["ناهار"]["status"], "listed")

class UnitTest(unittest.TestCase):
    def test_jalali(self):
        import datetime as dt

        self.assertEqual(to_jalali(dt.date(2026, 10, 24)), (1405, 8, 2))
        self.assertEqual(to_jalali(dt.date(2025, 3, 21)), (1404, 1, 1))
        self.assertEqual(normalize_date("۱۴۰۵/۸/۵"), "1405/08/05")

    def test_iran_time(self):
        import datetime as dt

        from app.jalali import format_ts

        # 2026-10-24 11:10:58 UTC is 14:40:58 on 2 Aban in Tehran.
        ts = dt.datetime(2026, 10, 24, 11, 10, 58, tzinfo=dt.timezone.utc).timestamp()
        self.assertTrue(format_ts(ts).startswith("2 آبان"))
        self.assertTrue(format_ts(ts).endswith("14:40:58"))
        # 22:00 UTC is already the next Jalali day in Iran.
        late = dt.datetime(2026, 10, 24, 22, 0, tzinfo=dt.timezone.utc).timestamp()
        self.assertTrue(format_ts(late).startswith("3 آبان"))

    def test_matches(self):
        self.assertTrue(matches("جوجه كباب (3)", "جوجه کباب"))
        self.assertFalse(matches("کباب کوبیده", "جوجه کباب"))

    def test_throttle_spacing_and_cap(self):
        from app.ratelimit import RateLimited

        async def run():
            t = Throttle(per_hour=3)
            t.min_interval, t.jitter = 0.2, 0
            start = time.monotonic()
            await t.wait()
            await t.wait()
            self.assertGreaterEqual(time.monotonic() - start, 0.2)
            await t.wait()
            with self.assertRaises(RateLimited):
                await t.wait()

        asyncio.run(run())

    def test_lane_has_own_spacing_but_shared_cap(self):
        from app.ratelimit import RateLimited

        async def run():
            t = Throttle(per_hour=3)
            t.min_interval, t.jitter = 30, 0
            lane = t.lane()
            await t.wait()
            start = time.monotonic()
            await lane.wait(step=True)  # does not queue behind t's 30 s interval
            self.assertLess(time.monotonic() - start, 3)
            await lane.wait(step=True)
            with self.assertRaises(RateLimited):  # 3 requests in total hit the shared cap
                await t.wait()

        asyncio.run(run())

    def test_db_migration_and_attempts(self):
        import sqlite3

        from app import db

        conn = sqlite3.connect(config.DB_PATH)
        conn.executescript(
            "DROP TABLE IF EXISTS jobs; CREATE TABLE jobs (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, "
            "date TEXT NOT NULL, meal TEXT NOT NULL DEFAULT '', foods TEXT NOT NULL, quantity INTEGER NOT NULL DEFAULT 1, "
            "active_from TEXT NOT NULL DEFAULT '', active_to TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active', "
            "message TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL);"
            "INSERT INTO jobs (user_id, date, foods, created_at, updated_at) VALUES (1, '1405/08/05', '*', 0, 0);"
        )
        conn.commit()
        conn.close()
        db.init()  # adds the new columns to the old table
        self.assertEqual(db.count_attempt(1, "x"), 1)
        self.assertEqual(db.count_attempt(1, "y"), 2)

    def test_multiple_accounts_migration_and_support(self):
        from starlette.requests import Request
        from app import web, db, config

        config.SECRET_KEY = "test-secret"
        db.init()
        with db.tx() as c:
            c.execute("DELETE FROM accounts")
            c.execute("DELETE FROM users")
            c.execute("INSERT INTO users (id, username, password_hash, created_at) VALUES (1, 'tester', 'hash', 0)")

        req = Request({"type": "http", "session": {"uid": 1}, "query_string": b""})
        # 1) Add first account
        res = web.save_account(req, site_username="40111111", site_password="pass1", display_name="کاربر اول")
        self.assertEqual(res.status_code, 303)

        # 2) Add second account for same user
        res = web.save_account(req, site_username="40222222", site_password="pass2", display_name="کاربر دوم")
        self.assertEqual(res.status_code, 303)

        with db.tx() as c:
            accs = c.execute("SELECT site_username, display_name FROM accounts WHERE user_id = 1 ORDER BY id").fetchall()
            self.assertEqual(len(accs), 2)
            self.assertEqual(accs[0]["site_username"], "40111111")
            self.assertEqual(accs[0]["display_name"], "کاربر اول")
            self.assertEqual(accs[1]["site_username"], "40222222")
            self.assertEqual(accs[1]["display_name"], "کاربر دوم")

    def test_background_endpoints_run_on_event_loop(self):
        import inspect
        from app import web

        self.assertTrue(inspect.iscoroutinefunction(web.test_account))
        self.assertTrue(inspect.iscoroutinefunction(web.dashboard))
        self.assertTrue(inspect.iscoroutinefunction(web.refresh_week_menu))
        self.assertTrue(inspect.iscoroutinefunction(web.sync_credit))
        self.assertTrue(inspect.iscoroutinefunction(web.run_auto_reserve_now))
        self.assertTrue(inspect.iscoroutinefunction(web.get_forgot_receipt_endpoint))

    def test_floor(self):
        self.assertGreaterEqual(Throttle(min_interval=0.1).min_interval, config.MIN_POLL_FLOOR)

    def test_registration_invite_code_logic(self):
        from starlette.requests import Request
        from app import web, db, config

        orig_invite = config.INVITE_CODE
        try:
            config.SECRET_KEY = "test-secret"
            with db.tx() as c:
                c.execute("DELETE FROM users")
            # 1) First user registers without invite code
            config.INVITE_CODE = "SECRET123"
            req = Request({"type": "http", "session": {}})
            res = web.register(req, username="user1", password="password123", invite="")
            self.assertEqual(res.status_code, 303)
            self.assertIn("ثبت‌نام انجام شد", req.session.get("flash", ""))

            # 2) Second user with wrong invite code is rejected
            req = Request({"type": "http", "session": {}})
            res = web.register(req, username="user2", password="password123", invite="WRONG")
            self.assertEqual(req.session.get("flash"), "کد دعوت نادرست است")

            # 3) Second user with empty invite code when INVITE_CODE is unset succeeds
            config.INVITE_CODE = ""
            req = Request({"type": "http", "session": {}})
            res = web.register(req, username="user2", password="password123", invite="")
            self.assertEqual(res.status_code, 303)
            self.assertIn("ثبت‌نام انجام شد", req.session.get("flash", ""))
        finally:
            config.INVITE_CODE = orig_invite

    def test_admin_rate_limit_reset(self):
        from starlette.requests import Request
        from app import web, db, config
        from app.worker import worker

        config.SECRET_KEY = "test-secret"
        db.init()
        with db.tx() as c:
            c.execute("DELETE FROM users")
            c.execute("INSERT INTO users (id, username, password_hash, is_admin, created_at) VALUES (1, 'admin_user', 'hash', 1, 0)")
            c.execute("INSERT INTO users (id, username, password_hash, is_admin, created_at) VALUES (2, 'normal_user', 'hash', 0, 0)")
            c.execute("DELETE FROM accounts")
            c.execute("INSERT INTO accounts (id, user_id, site_username, site_password_enc, display_name) VALUES (10, 1, '401', 'enc', 'Acc 10')")

        # Fake some rate limit hits
        now = time.monotonic()
        t = worker.throttle(10)
        t._hits.extend([now - 10, now - 5, now])
        t._logins.extend([now])
        stats = worker.get_throttle_stats(10)
        self.assertEqual(stats["hits"], 3)
        self.assertEqual(stats["logins"], 1)

        # Admin resets rate limit
        req = Request({"type": "http", "session": {"uid": 1}, "query_string": b""})
        res = web.admin_reset_rate_limit(req, account_id=10)
        self.assertEqual(res.status_code, 303)
        stats = worker.get_throttle_stats(10)
        self.assertEqual(stats["hits"], 0)
        self.assertEqual(stats["logins"], 0)

        # Non-admin is rejected
        req_non_admin = Request({"type": "http", "session": {"uid": 2}, "query_string": b""})
        res_denied = web.admin_page(req_non_admin)
        self.assertEqual(res_denied.status_code, 303)

    def test_menus_schema_migration_and_upsert(self):
        import json, time
        from app import db

        with db.tx() as c:
            # Recreate old menus schema with PRIMARY KEY (user_id, date)
            c.execute("DROP TABLE IF EXISTS menus")
            c.execute("""
                CREATE TABLE menus (
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    date TEXT NOT NULL,
                    data TEXT NOT NULL,
                    fetched_at REAL NOT NULL,
                    PRIMARY KEY (user_id, date)
                )
            """)
            c.execute(
                "INSERT INTO menus (user_id, date, data, fetched_at) VALUES (1, '1405/08/02', '{}', 100)"
            )

        # Run init to trigger migration
        db.init()

        # Check that table has new primary key and ON CONFLICT works for different accounts
        with db.tx() as c:
            pk_cols = [r["name"] for r in sorted(c.execute("PRAGMA table_info(menus)").fetchall(), key=lambda r: r["pk"]) if r["pk"] > 0]
            self.assertIn("account_id", pk_cols)

            # Insert for account 1
            menu_data1 = json.dumps({"ناهار": {"foods": ["قیمه"]}}, ensure_ascii=False)
            c.execute(
                "INSERT INTO menus (user_id, account_id, date, data, fetched_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(user_id, account_id, date) DO UPDATE SET data = excluded.data, fetched_at = excluded.fetched_at",
                (1, 1, '1405/08/02', menu_data1, time.time())
            )

            # Insert for account 2 (same user, same date, different account)
            menu_data2 = json.dumps({"ناهار": {"foods": ["قورمه سبزی"]}}, ensure_ascii=False)
            c.execute(
                "INSERT INTO menus (user_id, account_id, date, data, fetched_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(user_id, account_id, date) DO UPDATE SET data = excluded.data, fetched_at = excluded.fetched_at",
                (1, 2, '1405/08/02', menu_data2, time.time())
            )

            row1 = c.execute("SELECT data FROM menus WHERE user_id = 1 AND account_id = 1 AND date = '1405/08/02'").fetchone()
            row2 = c.execute("SELECT data FROM menus WHERE user_id = 1 AND account_id = 2 AND date = '1405/08/02'").fetchone()
            self.assertIn("قیمه", json.loads(row1["data"])["ناهار"]["foods"])
            self.assertIn("قورمه سبزی", json.loads(row2["data"])["ناهار"]["foods"])

    def test_jalali_calendar_and_weekdays(self):
        from app import jalali

        self.assertEqual(jalali.weekday_name("1405/08/02"), "شنبه")
        self.assertEqual(jalali.weekday_name("1405/08/03"), "یکشنبه")
        self.assertEqual(jalali.weekday_name("1405/08/06"), "چهارشنبه")
        self.assertIn("شنبه", jalali.format_jalali_full("1405/08/02"))
        self.assertIn("آبان", jalali.format_jalali_short("1405/08/02"))

        days = jalali.get_upcoming_days(7)
        self.assertEqual(len(days), 7)
        self.assertTrue(days[0]["is_today"])
        self.assertEqual(days[0]["date"], jalali.today_str())

        next_week = jalali.get_next_week_days()
        self.assertGreaterEqual(len(next_week), 5)
        self.assertEqual(next_week[0]["day_name"], "شنبه")

    def test_accounts_credit_and_auto_reserve_fields(self):
        from starlette.requests import Request
        from app import web, db, config

        config.SECRET_KEY = "test-secret"
        db.init()
        with db.tx() as c:
            c.execute("DELETE FROM accounts")
            c.execute("DELETE FROM users")
            c.execute("INSERT INTO users (id, username, password_hash, created_at) VALUES (1, 'tester', 'hash', 0)")

        req = Request({"type": "http", "session": {"uid": 1}, "query_string": b""})
        web.save_account(req, site_username="40111111", site_password="pass1", display_name="معین")

        with db.tx() as c:
            acc = c.execute("SELECT * FROM accounts WHERE user_id = 1").fetchone()
            acc_id = acc["id"]
            # Test updating credit
            c.execute("UPDATE accounts SET credit = '3,500,000 ریال', credit_updated_at = 12345 WHERE id = ?", (acc_id,))

        # Test auto-reserve endpoint
        res = web.save_auto_reserve(req, account_id=acc_id, auto_reserve="1", meals=["ناهار", "شام"])
        self.assertEqual(res.status_code, 303)

        with db.tx() as c:
            updated = c.execute("SELECT credit, auto_reserve, auto_reserve_meals FROM accounts WHERE id = ?", (acc_id,)).fetchone()
            self.assertEqual(updated["credit"], "3,500,000 ریال")
            self.assertEqual(updated["auto_reserve"], 1)
            self.assertEqual(updated["auto_reserve_meals"], "ناهار,شام")


    def test_auto_basket_window_and_switch(self):
        import datetime as dt
        from starlette.requests import Request
        from app import web, db, config, jalali
        from app.worker import auto_basket_meals

        at = lambda h, m: dt.datetime(2026, 11, 26, h, m, tzinfo=jalali.IRAN_TZ)
        self.assertEqual(auto_basket_meals(at(13, 39)), [])
        self.assertEqual(auto_basket_meals(at(13, 40)), ["ناهار"])
        self.assertEqual(auto_basket_meals(at(13, 59)), ["ناهار"])
        self.assertEqual(auto_basket_meals(at(14, 9)), ["ناهار"])  # serving may go on until 14:10
        self.assertEqual(auto_basket_meals(at(14, 10)), [])
        self.assertEqual(sorted(auto_basket_meals(at(19, 45))), sorted(["شام", "صبحانه"]))
        self.assertEqual(auto_basket_meals(at(20, 10)), [])
        self.assertEqual((auto_basket_meals(at(13, 29), 30), auto_basket_meals(at(13, 30), 30)), ([], ["ناهار"]))

        config.SECRET_KEY = "test-secret"
        db.init()
        with db.tx() as c:
            c.execute("DELETE FROM accounts")
            c.execute("DELETE FROM users")
            c.execute("INSERT INTO users (id, username, password_hash, created_at) VALUES (1, 'tester', 'hash', 0)")
        req = Request({"type": "http", "session": {"uid": 1}, "query_string": b""})
        web.save_account(req, site_username="40111112", display_name="x", **{"site_" + "password": "pw"})
        with db.tx() as c:
            acc = c.execute("SELECT id, auto_basket FROM accounts WHERE user_id = 1").fetchone()
        self.assertEqual(acc["auto_basket"], 0)  # off by default
        self.assertEqual(web.save_auto_basket(req, account_id=acc["id"], auto_basket="1", lead="").status_code, 303)
        with db.tx() as c:
            self.assertEqual(c.execute("SELECT auto_basket FROM accounts WHERE id = ?", (acc["id"],)).fetchone()[0], 1)
        def saved():
            with db.tx() as c:
                return tuple(c.execute("SELECT auto_basket, auto_basket_lead FROM accounts WHERE id = ?", (acc["id"],)).fetchone())

        self.assertEqual(saved(), (1, 20))
        res = web.save_auto_basket(req, account_id=acc["id"], auto_basket="1", lead="۳۰")
        self.assertEqual(saved(), (1, 30))
        self.assertTrue(res.headers["location"].endswith("#reserves"))
        for bad in ("5", "500", "abc", "-30"):
            web.save_auto_basket(req, account_id=acc["id"], auto_basket="1", lead=bad)
            self.assertEqual(saved(), (1, 30))
        web.save_auto_basket(req, account_id=acc["id"], auto_basket="", lead="30")
        self.assertEqual(saved(), (0, 30))

        # The card lists the runs with their times; the table shows a meal nobody bought.
        today = jalali.today_str()
        end = at(14, 0).timestamp()
        db.save_auto_run(acc["id"], today, "ناهار", "listed", end, listed_at=end - 1800)
        db.finish_auto_run(acc["id"], today, "ناهار", "unsold")
        db.save_auto_run(acc["id"], today, "شام", "skipped", end, "خورده شده")
        db.save_sale(acc["id"], today, "ناهار", "unsold", "قیمه")
        with db.tx() as c:
            c.execute("UPDATE accounts SET reservations_at = 1 WHERE id = ?", (acc["id"],))
        page = asyncio.run(web.dashboard(Request({
            "type": "http", "method": "GET", "path": "/", "query_string": b"", "headers": [],
            "session": {"uid": 1}, "scheme": "http", "server": ("test", 80), "root_path": ""})))
        body = page.body.decode()
        self.assertIn("ساعت 13:30 در سبد گذاشته شد (30 دقیقه قبل از پایان)", body)
        self.assertIn("در سبد گذاشته نشد: خورده شده", body)
        self.assertIn('class="res-cell unsold"', body)
        self.assertIn('value="30" inputmode="numeric"', body)

    def test_admin_settings_change_limits_live(self):
        from starlette.requests import Request
        from app import web, limits

        config.SECRET_KEY = "test-secret"
        with db.tx() as c:
            c.execute("DELETE FROM users")
            c.execute("INSERT INTO users (id, username, password_hash, is_admin, created_at) VALUES (1, 'boss', 'x$y', 1, 0)")
            c.execute("INSERT INTO users (id, username, password_hash, is_admin, created_at) VALUES (2, 'joe', 'x$y', 0, 0)")
        t = Throttle()
        try:
            # Non-admins can't change anything.
            web.admin_save_settings(Request({"type": "http", "session": {"uid": 2}}), MAX_REQUESTS_PER_HOUR="7")
            self.assertEqual(t.per_hour, limits.DEFAULTS["MAX_REQUESTS_PER_HOUR"])

            req = Request({"type": "http", "session": {"uid": 1}})
            web.admin_save_settings(req, MAX_REQUESTS_PER_HOUR="۹۰۰", POLL_SECONDS="2", POLL_JITTER="10")
            self.assertEqual((t.per_hour, t.min_interval, t.jitter), (900, 2.0, 0.1))

            # "No cap": the hourly window never raises.
            web.admin_save_settings(req, no_request_cap="1")
            self.assertEqual(t.per_hour, 0)
            t._hits.extend([time.monotonic()] * 5000)
            Throttle._check_window(t._hits, t.per_hour)
            self.assertFalse(t.stats()["is_limited"])

            # Stored settings survive a restart.
            config.MAX_REQUESTS_PER_HOUR = 123
            limits.load()
            self.assertEqual(config.MAX_REQUESTS_PER_HOUR, 0)
        finally:
            limits.reset()
        self.assertEqual(t.per_hour, limits.DEFAULTS["MAX_REQUESTS_PER_HOUR"])

    def test_leaked_default_admin_is_locked(self):
        from starlette.requests import Request
        from app import security, web

        with db.tx() as c:
            c.execute("DELETE FROM users")
            c.execute(
                "INSERT INTO users (id, username, password_hash, is_admin, created_at) VALUES (5, 'admin', ?, 1, 0)",
                (security.hash_password(db.LEAKED_ADMIN_PASSWORD),),
            )
            c.execute("INSERT INTO users (id, username, password_hash, is_admin, created_at) VALUES (1, 'real', 'x$y', 0, 0)")
        db.init()
        with db.tx() as c:
            rows = {r["username"]: r for r in c.execute("SELECT * FROM users")}
        self.assertEqual(rows["admin"]["password_hash"], db.LOCKED)
        self.assertEqual(rows["real"]["is_admin"], 1)  # someone usable is admin
        # An old session cookie of the locked user stops working.
        req = Request({"type": "http", "session": {"uid": 5}})
        self.assertIsNone(web._uid(req))
        self.assertFalse(security.verify_password(db.LEAKED_ADMIN_PASSWORD, db.LOCKED))

    def _accounts(self, *rows):
        """Fresh users 1, 2, ... each with one account (student number, password)."""
        from app import security

        config.SECRET_KEY = config.SECRET_KEY or "test-secret"
        out = []
        with db.tx() as c:
            c.execute("DELETE FROM users")
            for uid, (number, password) in enumerate(rows, 1):
                c.execute("INSERT INTO users (id, username, password_hash, created_at) VALUES (?, ?, 'x$y', 0)", (uid, f"u{uid}"))
                enc = security.encrypt(password)
                out.append((c.execute("INSERT INTO accounts (user_id, site_username, site_password_enc) VALUES (?, ?, ?)",
                                      (uid, number, enc)).lastrowid, number, enc))
        return out

    def test_copies_of_a_site_account_share_everything(self):
        from app import security

        a, b, other = self._accounts(("700", "pw"), ("700", "pw"), ("700", "wrong"))
        day = "1405/09/10"
        db.save_sale(a[0], day, "ناهار", "listed", "قیمه")
        with db.tx() as c:
            c.execute("UPDATE accounts SET auto_basket = 1, auto_basket_lead = 30 WHERE id = ?", (a[0],))
        db.verify_account(*a)
        self.assertEqual(db.sales(b[0], day), {})  # the same number and password isn't enough
        db.verify_account(b[0], "700", "older value")  # details changed meanwhile: nothing
        self.assertEqual(db.copies_of(b[0]), [b[0]])
        db.verify_account(*b)
        self.assertEqual(db.copies_of(b[0]), [a[0], b[0]])
        self.assertEqual(db.sales(b[0], day)[day]["ناهار"]["status"], "listed")
        db.save_reservations(b[0], {day: {"شام": "کوکو"}})
        self.assertEqual(db.reservations(a[0], day), {day: {"شام": "کوکو"}})

        def col(acc, name):
            with db.tx() as c:
                return c.execute(f"SELECT {name} FROM accounts WHERE id = ?", (acc[0],)).fetchone()[0]

        self.assertEqual((col(b, "auto_basket"), col(b, "auto_basket_lead")), (1, 30))
        with db.tx() as c:
            c.execute("UPDATE accounts SET credit = '5', auto_basket_lead = 45 WHERE id = ?", (b[0],))
        self.assertEqual((col(a, "credit"), col(a, "auto_basket_lead"), col(other, "credit")), ("5", 45, ""))
        db.log(2, "گزارش", account_id=b[0])
        with db.tx() as c:
            sites = [r[0] for r in c.execute("SELECT site_id FROM logs WHERE message = 'گزارش'")]
        self.assertEqual(sites, [db.site_of(a[0])])

        # A changed password takes the copy out at once (with the data it had) until it has worked.
        new = security.encrypt("new")
        with db.tx() as c:
            c.execute("UPDATE accounts SET site_password_enc = ? WHERE id = ?", (new, b[0]))
        self.assertEqual(db.copies_of(b[0]), [b[0]])
        db.save_sale(a[0], day, "شام", "listed")
        self.assertEqual(set(db.sales(b[0], day)[day]), {"ناهار"})
        # It worked, so the other's password is the old one: they don't see anything new.
        db.verify_account(b[0], "700", new)
        self.assertEqual(db.copies_of(a[0]), [a[0]])
        with db.tx() as c:
            c.execute("UPDATE accounts SET site_password_enc = ? WHERE id = ?", (new, a[0]))
        db.verify_account(a[0], "700", new)
        self.assertEqual(db.copies_of(a[0]), [a[0], b[0]])
        self.assertEqual(set(db.sales(b[0], day)[day]), {"ناهار", "شام"})

        # A wrong password holds for all copies; nobody can join until it works again.
        db.set_login_state(a[0], False, "رمز")
        self.assertEqual((col(a, "login_state"), col(b, "login_state")), ("error", "error"))
        with db.tx() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM site_accounts WHERE site_username = '700'").fetchone()[0], 0)
        db.verify_account(b[0], "700", new)

        # Taking over someone's number in an account that has signed in gets nothing.
        x, y = self._accounts(("701", "mine"), ("702", "theirs"))
        db.verify_account(*x)
        db.verify_account(*y)
        db.save_sale(x[0], day, "ناهار", "listed")
        db.save_sale(y[0], day, "شام", "listed")
        db.set_login_state(x[0], True)
        with db.tx() as c:
            c.execute("UPDATE accounts SET site_username = '702' WHERE id = ?", (x[0],))
        self.assertEqual((db.copies_of(x[0]), db.sales(x[0], day), col(x, "login_state")), ([x[0]], {}, ""))
        # A deleted copy leaves the data to the others; the last one takes it away, and ids aren't reused.
        a, b = self._accounts(("703", "pw"), ("703", "pw"))
        db.verify_account(*a)
        db.verify_account(*b)
        db.save_sale(a[0], day, "ناهار", "listed")
        site = db.site_of(a[0])
        with db.tx() as c:
            c.execute("DELETE FROM users WHERE id = 1")
        self.assertIn(day, db.sales(b[0], day))
        with db.tx() as c:
            c.execute("DELETE FROM accounts")
            self.assertEqual(c.execute("SELECT COUNT(*) FROM basket_sales").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM site_accounts").fetchone()[0], 0)
        self.assertGreater(db.site_of(self._accounts(("704", "pw"))[0][0]), site)

    def test_dashboard_reports_and_jobs_of_a_shared_account(self):
        from starlette.requests import Request

        from app import jalali, web

        a, b, other = self._accounts(("710", "pw"), ("710", "pw"), ("710", "wrong"))
        db.verify_account(*a)
        db.verify_account(*b)
        with db.tx() as c:
            c.execute("UPDATE accounts SET reservations_at = 1")
        db.log(1, "گزارش مشترک", account_id=a[0])
        db.log(1, "گزارش شخصی")
        web._add_jobs(1, a[0], [(jalali.today_str(), "شام", "غذای مشترک")])

        def page(uid):
            res = asyncio.run(web.dashboard(Request({
                "type": "http", "method": "GET", "path": "/", "query_string": b"", "headers": [],
                "session": {"uid": uid}, "scheme": "http", "server": ("test", 80), "root_path": ""})))
            return res.body.decode()

        body = page(2)
        for text in ("گزارش مشترک", "غذای مشترک", "این حساب در 2 پنل ثبت شده"):
            self.assertIn(text, body)
        self.assertNotIn("گزارش شخصی", body)
        body = page(3)
        for text in ("گزارش مشترک", "غذای مشترک", "پنل ثبت شده"):
            self.assertNotIn(text, body)

        def status():
            with db.tx() as c:
                return c.execute("SELECT status FROM jobs").fetchone()[0]

        with db.tx() as c:
            job = c.execute("SELECT id FROM jobs").fetchone()[0]
        web.job_action(Request({"type": "http", "session": {"uid": 3}}), job, "stop", 0)
        self.assertEqual(status(), "active")
        web.job_action(Request({"type": "http", "session": {"uid": 2}}), job, "stop", 0)
        self.assertEqual(status(), "stopped")
        # Saving the same password again keeps the account shared.
        web.save_account(Request({"type": "http", "session": {"uid": 2}}), site_username="710", display_name="",
                         account_id=b[0], **{"site_" + "password": "pw"})
        self.assertEqual(db.copies_of(b[0]), [a[0], b[0]])

    def test_limits_are_shared_and_never_forgotten(self):
        from app.worker import Worker

        a, b = self._accounts(("720", "pw"), ("720", "pw"))
        w = Worker()
        ta, tb = w.throttle(a[0]), w.throttle(b[0])
        self.assertIsNot(ta, tb)
        ta.login_attempt()
        tb.login_attempt()
        db.verify_account(*a)
        db.verify_account(*b)
        shared = w.throttle(b[0])
        self.assertIs(shared, w.throttle(a[0]))
        self.assertEqual(len(shared._logins), 2)
        tb.login_attempt()  # a run that still holds the old object counts too
        self.assertEqual(w.get_throttle_stats(a[0])["logins"], 3)
        with db.tx() as c:
            c.execute("UPDATE accounts SET site_username = '721' WHERE id = ?", (b[0],))
        own = w.throttle(b[0])
        self.assertIsNot(own, w.throttle(a[0]))
        self.assertEqual((len(own._logins), len(w.throttle(a[0])._logins)), (3, 3))

    def test_upgrade_joins_existing_copies(self):
        import sqlite3
        from unittest import mock

        from app import security

        config.SECRET_KEY = config.SECRET_KEY or "test-secret"
        path = Path(tempfile.mkdtemp()) / "old.db"
        old = db.SCHEMA.replace("site_id INTEGER NOT NULL REFERENCES site_accounts(id)",
                                "account_id INTEGER NOT NULL REFERENCES accounts(id)")
        old = old.replace("PRIMARY KEY (site_id,", "PRIMARY KEY (account_id,")
        start = old.index("CREATE TABLE IF NOT EXISTS site_accounts")
        old = old[:start] + old[old.index(");", start) + 2:]
        conn = sqlite3.connect(path)
        conn.executescript(old)
        for table, column, definition in db.MIGRATIONS:
            if column != "site_id" and column not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        enc = lambda: security.encrypt("pw")
        rows = [  # id, number, password, login state, auto_basket, lead, auto_reserve, meals, last, dinner priority, credit at
            (1, "800", enc(), "ok", 0, 20, 1, "ناهار,شام", "1405/09/07", "", 5),
            (2, "800", enc(), "ok", 1, 30, 1, "صبحانه,ناهار", "1405/09/14", "کباب", 9),
            (3, "800", security.encrypt("other"), "ok", 0, 20, 0, "ناهار", "", "", 99),
            (4, "800", enc(), "error", 0, 20, 0, "ناهار", "", "", 99),
            (5, "801", enc(), "ok", 0, 20, 0, "ناهار", "", "", 1),
        ]
        for r in rows:
            conn.execute("INSERT INTO users (id, username, password_hash, created_at) VALUES (?, ?, 'x$y', 0)", (r[0], f"u{r[0]}"))
            conn.execute(
                "INSERT INTO accounts (id, user_id, site_username, site_password_enc, login_state, auto_basket, auto_basket_lead, "
                "auto_reserve, auto_reserve_meals, last_auto_reserve, priority_dinner, credit_updated_at, credit) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (r[0], r[0], *r[1:], f"credit {r[0]}"))
        d = "1405/09/10"
        sale = "INSERT INTO basket_sales (account_id, date, meal, food, status, created_at, checked_at) VALUES (?, ?, ?, '', ?, 0, ?)"
        conn.execute(sale, (1, d, "ناهار", "listed", 10))
        conn.execute(sale, (2, d, "ناهار", "sold", 20))
        conn.execute(sale, (1, d, "شام", "sold", 5))  # reserved again since
        conn.execute(sale, (3, d, "صبحانه", "listed", 5))
        for aid, data, at in ((1, '{"شام": "کهنه"}', 1), (2, '{"شام": "کوکو", "ناهار": ""}', 8)):
            conn.execute("INSERT INTO reservations (account_id, date, data, fetched_at) VALUES (?, ?, ?, ?)", (aid, d, data, at))
        run = "INSERT INTO auto_basket_runs (account_id, date, meal, status, ends_at, checked_at) VALUES (?, ?, 'ناهار', ?, 1, ?)"
        conn.execute(run, (1, d, "skipped", 50))
        conn.execute(run, (2, d, "sold", 40))
        conn.execute("INSERT INTO basket_buys VALUES (5, ?, 'شام', 'آش', 1)", (d,))
        conn.commit()
        conn.close()

        with mock.patch.object(config, "DB_PATH", path):
            db.init()
            db.init()  # again at the next start: nothing more happens
            self.assertEqual([db.copies_of(i) for i in (1, 2, 3, 4, 5)], [[1, 2], [1, 2], [3], [4], [5]])
            sales = db.sales(1, d)[d]
            self.assertEqual({m: v["status"] for m, v in sales.items()}, {"ناهار": "sold"})
            self.assertEqual(db.reservations(1, d), {d: {"شام": "کوکو"}})
            self.assertEqual([(r["status"], r["checked_at"]) for r in db.auto_runs(2)], [("sold", 40)])
            self.assertEqual((set(db.sales(3, d)[d]), db.sales(4, d)), ({"صبحانه"}, {}))
            self.assertEqual(db.basket_buys(5, d), {d: {"شام": "آش"}})
            with db.tx() as c:
                got = {tuple(r) for r in c.execute(
                    "SELECT auto_basket, auto_basket_lead, auto_reserve, auto_reserve_meals, last_auto_reserve, "
                    "priority_dinner, credit FROM accounts WHERE id IN (1, 2)")}
                # Nobody new can join them before a real login.
                self.assertEqual(c.execute("SELECT COUNT(*) FROM site_accounts WHERE site_username IS NOT NULL").fetchone()[0], 0)
                self.assertEqual(c.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(got, {(1, 30, 1, "صبحانه,ناهار,شام", "1405/09/14", "کباب", "credit 2")})

    def test_account_status_is_per_account(self):
        from app import web

        with db.tx() as c:
            c.execute("DELETE FROM users")
            c.execute("INSERT INTO users (id, username, password_hash, created_at) VALUES (1, 'u', 'x$y', 0)")
            c.execute("DELETE FROM accounts")
            c.execute("INSERT INTO accounts (id, user_id, site_username, site_password_enc) VALUES (21, 1, '1', 'e')")
            c.execute("INSERT INTO accounts (id, user_id, site_username, site_password_enc) VALUES (22, 1, '2', 'e')")
        db.set_login_state(21, False, "رمز اشتباه")
        db.set_login_state(22, True)
        with db.tx() as c:
            a, b = (c.execute("SELECT * FROM accounts WHERE id = ?", (i,)).fetchone() for i in (21, 22))
        self.assertEqual(web.account_status(a)["status"], "expired")
        self.assertEqual(web.account_status(b)["status"], "online")

    def test_matches_excludes_minus_words_and_milk_priorities(self):
        from app.worker import priorities

        self.assertTrue(matches("شیر/حلواشکری/نان", "شیر -طعم"))
        self.assertFalse(matches("کره/مربا/شیرطعم دار/نان", "شیر -طعم"))
        self.assertTrue(matches("کره/مربا/شیرطعم دار/نان", "شیر طعم دار"))
        self.assertFalse(matches("کباب", "-مرغ"))  # only exclusions match nothing
        acc = {"priority_breakfast": "عسل", "priority_lunch": "جوجه\nقیمه", "priority_dinner": "", "milk_pref": "plain"}
        self.assertEqual(priorities(acc), {"صبحانه": ["شیر -طعم", "عسل"], "ناهار": ["جوجه", "قیمه"], "شام": []})

    def test_templates_compile(self):
        from app import web

        for name in ("dashboard.html", "login.html", "admin.html"):
            web.templates.env.get_template(name)

    def test_dashboard_shows_reservations_and_blocks_reserved_meals(self):
        from starlette.requests import Request

        from app import jalali, security, web

        today = jalali.today_str()
        with db.tx() as c:
            uid = c.execute(
                "INSERT INTO users (username, password_hash, created_at) VALUES ('dash', ?, 0)",
                (security.hash_password("password1"),),
            ).lastrowid
            aid = c.execute(
                "INSERT INTO accounts (user_id, site_username, site_password_enc, login_state, priority_lunch, milk_pref) "
                "VALUES (?, '401', 'e', 'ok', 'جوجه', 'flavored')", (uid,),
            ).lastrowid
        db.save_week_menu({today: {"صبحانه": ["پنیر/نان"], "ناهار": ["چلو جوجه کباب,دوغ", "قیمه"], "شام": []}})
        db.save_reservations(aid, {today: {"صبحانه": "", "ناهار": "چلو جوجه کباب,دوغ", "شام": ""}})

        def req(query=b""):
            return Request({"type": "http", "method": "GET", "path": "/", "query_string": query, "headers": [],
                            "session": {"uid": uid}, "scheme": "http", "server": ("test", 80), "root_path": ""})

        page = asyncio.run(web.dashboard(req(f"account={aid}".encode())))
        self.assertEqual(page.status_code, 200)
        body = page.body.decode()
        self.assertIn("رزروهای من", body)
        self.assertIn('class="res-cell yes locked"', body)  # the reserved lunch in the week table (today: locked)
        self.assertIn("رزرو داری: چلو جوجه کباب,دوغ", body)  # and in the buy form
        self.assertIn('value="ناهار|قیمه" disabled', body)
        self.assertIn('value="flavored" class="sr-only" checked', body)
        self.assertNotIn("skip_if_reserved", body)
        # A job for the reserved meal is refused.
        res = web.create_job(req(), date=today, meal="", foods="", quantity=1, active_from="", active_to="",
                             poll_seconds=0, picks=["ناهار|قیمه"], account_id=aid)
        self.assertEqual(res.status_code, 303)
        with db.tx() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM jobs WHERE account_id = ?", (aid,)).fetchone()[0], 0)

    def test_guest_sign_in_and_sell_form(self):
        from starlette.requests import Request

        from app import jalali, web

        def req(session):
            return Request({"type": "http", "method": "POST", "path": "/", "query_string": b"", "headers": [],
                            "session": session, "scheme": "http", "server": ("test", 80), "root_path": ""})

        web._guest_times.clear()
        session = {}
        res = web.login_as_guest(req(session), invite="")
        self.assertEqual(res.headers["location"], "/#account")
        uid = session["uid"]
        with db.tx() as c:
            user = c.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
        self.assertTrue(user["username"].startswith(web.GUEST_PREFIX))
        self.assertEqual(user["is_admin"], 0)
        page = asyncio.run(web.dashboard(Request({**req(session).scope, "method": "GET"})))
        self.assertEqual(page.status_code, 200)
        # The first site account names the guest "<student>@self", for «ورود با سلف» later.
        config.SECRET_KEY = config.SECRET_KEY or "test-secret"
        with db.tx() as c:
            c.execute("DELETE FROM users WHERE username = '402@self'")
        web.save_account(req(session), site_username="402", site_password="pw", display_name="", account_id=0)
        with db.tx() as c:
            user = c.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
            aid = c.execute("SELECT id FROM accounts WHERE user_id = ?", (uid,)).fetchone()["id"]
        self.assertEqual((user["username"], user["password_hash"]), ("402@self", web.SITE_ONLY))
        # Selling needs a meal the panel knows is reserved; nothing starts otherwise.
        today = jalali.today_str()
        db.save_reservations(aid, {today: {"صبحانه": "", "ناهار": "قیمه", "شام": ""}})
        res = asyncio.run(web.sell_to_basket(req(session), date=today, sells=["شام"], account_id=aid))
        self.assertEqual(session.get("flash"), "وعدهٔ رزروشده‌ای برای فروش تیک نزدی.")
        self.assertFalse(web.worker.busy(uid))
        db.save_week_menu({today: {"ناهار": ["قیمه"]}})
        body = asyncio.run(web.dashboard(Request({**req(session).scope, "method": "GET"}))).body.decode()
        self.assertIn('name="sells" value="ناهار"', body)
        self.assertIn('formaction="/sell"', body)
        # A meal waiting in the basket shows its state with «بررسی» and «حذف از سبد», not the sell box.
        from app.worker import Worker
        Worker._record_sale(aid, today, "ناهار", {"state": "listed", "status": "", "food": "قیمه", "price": "250,000 ریال"})
        body = asyncio.run(web.dashboard(Request({**req(session).scope, "method": "GET"}))).body.decode()
        self.assertIn("داخل سبد قرار دارد · در انتظار فروش", body)
        self.assertIn(f'formaction="/sales/check" formnovalidate name="sale" value="{today}|ناهار"', body)
        self.assertNotIn('name="sells" value="ناهار"', body)
        self.assertIn('class="res-cell basket', body)
        res = asyncio.run(web.sell_to_basket(req(session), date=today, sells=["ناهار"], account_id=aid))
        self.assertFalse(web.worker.busy(uid))  # already in the basket: nothing to do
        res = asyncio.run(web.sale_action(req(session), "check", sale=f"{today}|ناهار", account_id=aid))
        self.assertIn("ثانیهٔ دیگر", session.get("flash"))  # just checked: no request to the site
        self.assertFalse(web.worker.busy(uid))
        # Once sold it no longer counts as reserved, so the meal can be bought again.
        Worker._record_sale(aid, today, "ناهار", {"state": "gone", "status": "", "food": "", "price": ""})
        self.assertEqual(db.reservations(aid, today), {})
        body = asyncio.run(web.dashboard(Request({**req(session).scope, "method": "GET"}))).body.decode()
        self.assertIn("به سبد فروخته شد: قیمه", body)
        # Bought again later (e.g. from the basket): the site's reservation wins over the old sale.
        db.save_reservations(aid, {today: {"ناهار": "ماکارونی,ترشی"}})
        self.assertEqual(db.reservations(aid, today), {today: {"ناهار": "ماکارونی,ترشی"}})
        self.assertEqual(db.sales(aid, today), {})
        # A basket buy isn't on the reservation page (the row stays unticked): the panel's record of it
        # counts as a reservation, and replaces an old "sold" record of the same meal.
        Worker._record_sale(aid, today, "شام", {"state": "gone", "status": "", "food": "کشک", "price": ""})
        db.save_basket_buy(aid, today, "شام", "ماکارونی,ترشی")
        db.save_reservations(aid, {today: {"صبحانه": "", "ناهار": "ماکارونی,ترشی", "شام": ""}})
        self.assertEqual(db.reservations(aid, today)[today]["شام"], "ماکارونی,ترشی")
        self.assertNotIn("شام", db.sales(aid, today).get(today, {}))
        with db.tx() as c:
            c.execute(f"DELETE FROM basket_buys WHERE site_id = {db.SITE}", (aid,))
        db.save_reservations(aid, {today: {"ناهار": "قیمه"}})
        self.assertIn('value="ناهار|قیمه">', body)
        Worker._record_sale(aid, today, "ناهار", {"state": "reserved", "status": "", "food": "", "price": ""})
        self.assertEqual(db.sales(aid, today), {})
        # Too many guests in an hour are refused.
        web._guest_times[:] = [time.time()] * web.GUESTS_PER_HOUR
        web.login_as_guest(req({}), invite="")
        web._guest_times.clear()

    def test_credit_is_read_again_1h_and_12h_after_a_basket_sale(self):
        import json

        from app import worker as wmod

        db.set_setting(wmod.CREDIT_LATER_KEY, "{}")
        w = wmod.Worker()
        started = []

        async def fake_read(aid):
            started.append(aid)
            w.credit_reading.discard(aid)

        w._read_credit_quietly = fake_read
        w._credit_later(7)
        plan = json.loads(db.get_setting(wmod.CREDIT_LATER_KEY))
        self.assertEqual([round(t - time.time()) for t in plan["7"]], [3600, 43200])

        async def tick():
            w._due_credit_reads()
            await asyncio.sleep(0)

        asyncio.run(tick())
        self.assertEqual(started, [])  # nothing due yet
        db.set_setting(wmod.CREDIT_LATER_KEY, json.dumps({"7": [time.time() - 1, plan["7"][1]]}))
        asyncio.run(tick())
        asyncio.run(tick())
        self.assertEqual(started, [7])  # once, and the 12 h read is still planned
        self.assertEqual(len(json.loads(db.get_setting(wmod.CREDIT_LATER_KEY))["7"]), 1)
        db.set_setting(wmod.CREDIT_LATER_KEY, "{}")

    def test_week_form_sends_only_real_changes(self):
        from starlette.datastructures import FormData

        from app import jalali, web

        days = [d["date"] for d in jalali.two_weeks_days() if not d["locked"]][:3]
        today = jalali.today_str()  # today and the next LOCK_DAYS days can't be changed any more
        with db.tx() as c:
            c.execute("INSERT OR IGNORE INTO users (id, username, password_hash, created_at) VALUES (1, 'u', 'x$y', 0)")
            aid = c.execute("INSERT INTO accounts (user_id, site_username, site_password_enc) VALUES (1, 'wk', 'e')").lastrowid
        db.save_week_menu({d: {"صبحانه": [], "ناهار": ["قیمه", "کباب"], "شام": ["کوکو"]} for d in days + [today]})
        db.save_reservations(aid, {days[0]: {"ناهار": "قیمه", "شام": "کوکو"}, days[1]: {"ناهار": "قیمه"}},
                             {days[1]: ["ناهار"]})
        form = FormData([
            (f"pick:{days[0]}:ناهار", "کباب"),  # change
            (f"pick:{days[0]}:شام", web.NO_RESERVE),  # cancel
            (f"pick:{days[1]}:ناهار", web.NO_RESERVE),  # locked: ignored
            (f"pick:{days[2]}:ناهار", "قیمه"),  # new
            (f"pick:{days[2]}:شام", web.NO_RESERVE),  # nothing to cancel
            (f"pick:{days[2]}:صبحانه", "پیتزا"),  # not on the menu
            (f"pick:1300/01/01:ناهار", "قیمه"),  # past
            (f"pick:{today}:ناهار", "قیمه"),  # within LOCK_DAYS: ignored
        ])
        self.assertEqual(web._week_changes(aid, form), {
            days[0]: {"ناهار": "کباب", "شام": ""}, days[2]: {"ناهار": "قیمه"},
        })
        self.assertEqual(db.reservation_locks(aid, days[0])[days[1]], ["ناهار"])

    def test_payments_are_off(self):
        from starlette.requests import Request

        from app import web

        session = {"uid": 1}
        with db.tx() as c:
            c.execute("INSERT OR IGNORE INTO users (id, username, password_hash, created_at) VALUES (1, 'u', 'x$y', 0)")
        req = Request({"type": "http", "session": session})
        asyncio.run(web.request_pay(req, account_id=1, amount="50000", unit="toman", bank=0))
        self.assertEqual(session.get("flash"), web.PAYMENTS_OFF)
        self.assertFalse(web.worker.busy(1))
        self.assertEqual(web.gateway_redirect("anything").status_code, 410)

    def test_week_menu_is_shared_and_filters_picks(self):
        from app import web

        with db.tx() as c:
            c.execute("DELETE FROM week_menu")
        db.save_week_menu({"1405/08/05": {"ناهار": ["قیمه", "کباب"], "شام": ["عدس پلو"]}})
        db.save_week_menu({"1405/08/05": {"ناهار": ["قورمه سبزی"]}, "1405/08/06": {"شام": ["ماکارونی"]}})
        self.assertEqual(db.week_menu("1405/08/05"), {
            "1405/08/05": {"ناهار": ["قورمه سبزی"]}, "1405/08/06": {"شام": ["ماکارونی"]},
        })
        self.assertEqual(list(db.week_menu("1405/08/06")), ["1405/08/06"])
        # Only foods on that day's menu are kept; duplicates and other days' foods are dropped.
        picks = ["ناهار|قورمه سبزی", "ناهار|قورمه سبزی", "شام|ماکارونی", "ناهار|کباب", "bad"]
        self.assertEqual(web._picked_foods("1405/08/05", picks), {"ناهار": ["قورمه سبزی"]})
        self.assertEqual(web._picked_foods("1405/08/06", picks), {"شام": ["ماکارونی"]})


    def test_batch_form_picks_only_allowed_changes(self):
        from unittest import mock
        from urllib.parse import urlencode

        from starlette.requests import Request

        from app import jalali, web

        all_days = jalali.two_weeks_days()
        free = [d["date"] for d in all_days if not d["locked"]][:2]
        locked = [d["date"] for d in all_days if d["locked"] and not d["is_past"]][:1]
        with db.tx() as c:
            c.execute("INSERT OR IGNORE INTO users (id, username, password_hash, created_at) VALUES (1, 'u', 'x$y', 0)")
            aid = c.execute("INSERT INTO accounts (user_id, site_username, site_password_enc) VALUES (1, 'bt', 'e')").lastrowid
        db.save_week_menu({d: {"صبحانه": [], "ناهار": ["قیمه", "کباب"], "شام": ["کوکو"]} for d in free + locked})
        db.save_reservations(aid, {free[0]: {"ناهار": "قیمه"}, locked[0]: {"ناهار": "قیمه", "شام": "کوکو"}})
        db.save_sale(aid, locked[0], "شام", "listed", "کوکو")
        fields = [
            ("account_id", aid),
            (f"pick:{free[0]}:ناهار", "کباب"),  # change: allowed
            (f"pick:{locked[0]}:ناهار", "کباب"),  # locked day: ignored
            ("sell", f"{locked[0]}|ناهار"),  # reserved, locked: sell allowed
            ("sell", f"{free[1]}|ناهار"),  # not reserved: ignored
            ("unsell", f"{locked[0]}|شام"),  # in the basket: allowed
            (f"buy:{free[1]}:ناهار", "قیمه"), (f"buy:{free[1]}:ناهار", "کباب"),  # not reserved: a job
            (f"buy:{free[0]}:ناهار", "قیمه"),  # reserved: ignored
            (f"buy:{free[1]}:شام", "پیتزا"),  # not on the menu: ignored
        ]
        body = urlencode(fields).encode()

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        req = Request({"type": "http", "method": "POST", "path": "/batch", "query_string": b"", "session": {"uid": 1},
                       "headers": [(b"content-type", b"application/x-www-form-urlencoded")]}, receive)
        with mock.patch.object(web.worker, "run_batch", return_value=True) as run:
            res = asyncio.run(web.batch(req))
        self.assertEqual(res.status_code, 303)
        run.assert_called_once_with(1, aid, {free[0]: {"ناهار": "کباب"}}, [(locked[0], "ناهار")], [(locked[0], "شام")])
        with db.tx() as c:
            jobs = c.execute("SELECT date, meal, foods FROM jobs WHERE account_id = ?", (aid,)).fetchall()
        self.assertEqual([tuple(j) for j in jobs], [(free[1], "ناهار", "قیمه\nکباب")])

if __name__ == "__main__":
    unittest.main()
