"""Background loop: one task per student account that has active jobs."""
import asyncio
import json
import logging
import time
from typing import Awaitable, Callable

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout
from playwright.async_api import async_playwright

from . import captcha, config, db, jalali, security
from .cullinan import RESERVATION_PATH, WEEK_GRIDS, Attempt, CullinanClient, Job, LoginFailed, SiteError, launch_browser
from .ratelimit import RateLimited, Throttle
from .text import parse_foods

log = logging.getLogger(__name__)

IDLE_SECONDS = 30
MAX_BACKOFF = 600


def _in_window(job_row) -> bool:
    start, end = job_row["active_from"], job_row["active_to"]
    if not start or not end:
        return True
    now = jalali.now_iran().strftime("%H:%M")  # the panel's time fields are Iran time
    if start <= end:
        return start <= now <= end
    return now >= start or now <= end  # window passes midnight


OP_TIMEOUT = 600  # covers a manual captcha wait (CAPTCHA_MANUAL_TIMEOUT)
RESERVATION_RECHECK = 600  # seconds between "is this meal already reserved?" checks per job
PRIORITY_COLUMNS = {"صبحانه": "priority_breakfast", "ناهار": "priority_lunch", "شام": "priority_dinner"}
AUTO_RESERVE_RETRY = 3600  # seconds before a failed scheduled auto-reserve is tried again
WEEK_MENU_AUTO_KEY = "week_menu_auto"  # settings key: date of the last scheduled week-menu refresh
CREDIT_LATER_KEY = "credit_later"  # settings key: JSON {account id: [due times]} of scheduled credit reads
SESSION_IDLE = 15 * 60  # seconds a kept site session is reused after its last run
CREDIT_LATER = (3600, 12 * 3600)  # after a meal goes in the basket: its sale (and the credit) comes later
# «گذاشتن سبد خودکار»: when serving of each meal ends (Iran time). Some minutes before that
# (set per account), a reserved meal of today that hasn't been eaten goes in the food basket;
# when serving ends, its result is looked at. Serving sometimes goes on for MEAL_GRACE more
# minutes (14:10, 20:10): until then a meal can still be put in the basket, and one that
# wasn't sold at the usual end is looked at once more.
MEAL_GRACE = 10
MEAL_ENDS = {"ناهار": "14:00", "شام": "20:00", "صبحانه": "20:00"}
AUTO_BASKET_LEAD = 20  # default minutes before the end
AUTO_BASKET_LEAD_RANGE = (10, 180)
AUTO_BASKET_RETRY = 5 * 60  # seconds before a failed try (listing or result check) is repeated
AUTO_BASKET_CHECKS = 3  # failed result checks before giving up


def meal_end(now, meal: str):
    """When serving of `meal` usually ends on the day of `now` (an Iran-time datetime)."""
    h, m = map(int, MEAL_ENDS[meal].split(":"))
    return now.replace(hour=h, minute=m, second=0, microsecond=0)


def auto_basket_meals(now, lead: int = AUTO_BASKET_LEAD) -> list[str]:
    """Meals whose auto-basket window is open at `now` (an Iran-time datetime): from `lead`
    minutes before the meal's serving usually ends until MEAL_GRACE minutes after that."""
    return [meal for meal in MEAL_ENDS
            if -MEAL_GRACE * 60 < (meal_end(now, meal) - now).total_seconds() <= lead * 60]


def _explain(exc: Exception) -> str:
    """Turn an error from the site into advice the user can act on."""
    if isinstance(exc, LoginFailed):
        return f"شماره دانشجویی یا رمز سامانه اشتباه است ({str(exc)[:120]}). اطلاعات را اصلاح و دوباره ذخیره کن."
    if isinstance(exc, RateLimited):
        return f"سقف تلاش ساعتی برای محافظت از حساب پر شده؛ حدود {int(exc.retry_after // 60) + 1} دقیقه دیگر دوباره امتحان کن."
    if isinstance(exc, asyncio.TimeoutError):
        return "زمان تمام شد (کپچا وارد نشد یا سایت جواب نداد)."
    if isinstance(exc, SiteError):
        return str(exc)
    if isinstance(exc, PlaywrightTimeout):
        return "سایت دانشگاه دیر جواب داد یا صفحه‌اش با انتظار ربات فرق داشت؛ کمی بعد دوباره امتحان کن."
    if isinstance(exc, PlaywrightError) and "net::" in str(exc):
        return "سایت دانشگاه در دسترس نیست؛ کمی بعد دوباره امتحان کن."
    # Details go to the server log (log.exception at the call site), not the panel.
    return "خطای غیرمنتظره رخ داد؛ اگر تکرار شد به مدیر پنل خبر بده."


def priorities(acc) -> dict[str, list[str]]:
    """The account's food priorities for auto-reserve: {meal: [wanted, ...]}, highest first.

    Breakfast's milk preference goes first: "flavored" -> شیر طعم دار, "plain" -> شیر (not flavored).
    """
    if not acc:
        return {}
    out = {meal: parse_foods(acc[col] or "") for meal, col in PRIORITY_COLUMNS.items()}
    milk = {"flavored": ["شیر طعم دار"], "plain": ["شیر -طعم"]}.get(acc["milk_pref"] or "", [])
    out["صبحانه"] = milk + out["صبحانه"]
    return out


PAYMENT_SESSIONS: dict[str, dict] = {}


class Worker:
    PAYMENT_SESSIONS = PAYMENT_SESSIONS

    def __init__(self):
        self.PAYMENT_SESSIONS = PAYMENT_SESSIONS
        # Copies of one site account (see "shared site accounts" in db.py) share one basket
        # task, queue, session and rate limit: "site id" below is db.site_of(account_id).
        self.tasks: dict[int, asyncio.Task] = {}  # site id -> task
        self.task_accounts: dict[int, int] = {}  # site id -> the account its task signs in with
        self.throttles: dict[int, Throttle] = {}  # account_id -> Throttle
        # On-demand operations (login test, sell, reserve, ...) shown on the dashboard. They are
        # queued: one at a time per account (they share its site session), accounts in parallel.
        self.ops: dict[int, dict] = {}  # user_id -> the op started last
        self.op_list: dict[int, list[dict]] = {}  # user_id -> recent ops, oldest first
        self.account_locks: dict[int, asyncio.Lock] = {}  # site id -> lock held while an op runs
        self.reservation_checked: dict[int, float] = {}  # job id -> monotonic time of last check
        self.menu_refreshing = False  # one shared week-menu refresh at a time
        self.menu_auto_tried = 0.0  # time of the last scheduled refresh attempt
        self.login_throttles: dict[str, Throttle] = {}  # student number -> Throttle, for sign-in with site account
        self.auto_reserve_tried: dict[int, float] = {}  # site id -> time of the last scheduled auto-reserve
        self.auto_basket_tried: dict[tuple, float] = {}  # (step, site id, date, meal) -> time of the last try
        self.credit_reading: set[int] = set()  # accounts with a scheduled credit read running
        self.sessions: dict[int, tuple] = {}  # site id -> (logged-in BrowserContext, last use), see _lend_session
        self.session_users: dict[int, int] = {}  # site id -> runs using its kept session right now
        self._pw = None
        self.browser = None

    async def start(self) -> None:
        self._pw = await async_playwright().start()
        self.browser = await launch_browser(self._pw)
        self._supervisor = asyncio.create_task(self._supervise())

    async def stop(self) -> None:
        self._supervisor.cancel()
        for task in self.tasks.values():
            task.cancel()
        if self.browser:
            await self.browser.close()
        if self._pw:
            await self._pw.stop()

    async def _supervise(self) -> None:
        while True:
            try:
                with db.tx() as c:
                    active_sites = c.execute(
                        "SELECT a.site_id, MIN(a.id) AS account_id FROM jobs j JOIN accounts a ON a.id = j.account_id "
                        "WHERE j.status = 'active' GROUP BY a.site_id"
                    ).fetchall()
                for row in active_sites:
                    site = row["site_id"]
                    task = self.tasks.get(site)
                    if task is None or task.done():
                        self.task_accounts[site] = row["account_id"]
                        self.tasks[site] = asyncio.create_task(self._run_account(row["account_id"]))

                self._auto_refresh_week_menu()
                self._due_credit_reads()
                self._auto_basket()
                self._auto_basket_results()
                self._drop_idle_sessions()

                # Check weekly auto-reserve on Wednesdays
                today_str = jalali.today_str()
                if jalali.weekday_name(today_str) == "چهارشنبه":
                    next_week = jalali.get_next_week_days()
                    if next_week:
                        target_week = next_week[0]["date"]
                        with db.tx() as c:
                            # Once per site account; not with an old password while a copy with the right one exists.
                            auto_accounts = c.execute(
                                "SELECT MIN(id) AS id, user_id, site_id FROM accounts a WHERE auto_reserve = 1 "
                                "AND (last_auto_reserve != ? OR last_auto_reserve IS NULL) "
                                "AND NOT (login_state = 'error' AND EXISTS (SELECT 1 FROM site_accounts s "
                                "WHERE s.site_username = a.site_username AND s.id != a.site_id)) GROUP BY site_id",
                                (target_week,),
                            ).fetchall()
                        for acc_row in auto_accounts:
                            aid, site = acc_row["id"], acc_row["site_id"]
                            uid = acc_row["user_id"]
                            # A failed run is retried at most once an hour, not on every loop (logins can get the account banned).
                            if time.time() - self.auto_reserve_tried.get(site, 0) < AUTO_RESERVE_RETRY:
                                continue
                            if not self.busy(uid) and self.run_auto_reserve(uid, aid, target_week):
                                self.auto_reserve_tried[site] = time.time()
            except Exception:
                log.exception("supervisor error")
            await asyncio.sleep(5)

    async def verify_site_login(self, username: str, password: str) -> dict:
        """Log in to the university site with these credentials (panel sign-in without a panel
        account); returns the profile. Raises LoginFailed / RateLimited / SiteError."""
        throttle = self.login_throttles.setdefault(username, Throttle())

        async def solve(png: bytes, attempt: int) -> str | None:
            if attempt <= captcha.config.CAPTCHA_OCR_TRIES:
                return await asyncio.to_thread(captcha.ocr, png)
            return None  # nobody to ask yet: the user isn't signed in

        client = CullinanClient(self.browser, username, password, throttle.lane(), solve)
        try:
            await asyncio.wait_for(client.login(), 120)
            if not client.login_proven:  # e.g. an error page: no login form, but nobody signed in either
                raise SiteError("سایت ورود را تأیید نکرد")
            return await client.read_profile()
        finally:
            await client.close()

    def throttle(self, account_id: int) -> Throttle:
        """The rate limit of the account's site account. Kept across task restarts so limits
        survive a job being re-created; no request or login so far is ever forgotten when
        copies of a site account start or stop sharing it."""
        copies = db.copies_of(account_id)
        for aid in copies:
            own = self.throttles.get(aid)
            if own and any(t is own and other not in copies for other, t in list(self.throttles.items())):
                self.throttles[aid] = own.copy()
        shared = next((self.throttles[aid] for aid in copies if aid in self.throttles), None) or Throttle()
        for aid in copies:
            own = self.throttles.get(aid)
            if own and own is not shared:
                shared.absorb(own)
            self.throttles[aid] = shared
        return shared

    def cancel_task(self, account_id: int) -> None:
        """Stop basket tasks that sign in with this account (its details changed or it was
        deleted); the supervisor starts them again if there is still work."""
        for site, aid in list(self.task_accounts.items()):
            if aid == account_id:
                del self.task_accounts[site]
                task = self.tasks.pop(site, None)
                if task:
                    task.cancel()

    def reset_throttle(self, account_id: int | None = None) -> int:
        """Reset rate limits for one account or all accounts."""
        if account_id is not None:
            t = self.throttles.get(account_id)
            if t:
                t.reset()
            else:
                self.throttle(account_id).reset()
            return 1
        count = 0
        for t in self.throttles.values():
            t.reset()
            count += 1
        return count

    def get_throttle_stats(self, account_id: int) -> dict:
        return self.throttle(account_id).stats() if account_id else Throttle().stats()

    def client_for(self, account_id: int, own_lane: bool = False) -> CullinanClient:
        with db.tx() as c:
            acc = c.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if not acc:
            raise SiteError("اطلاعات حساب سامانه سلف پیدا نشد")

        user_id = acc["user_id"]
        acc_label = acc["display_name"] or acc["site_username"]

        async def solve(png: bytes, attempt: int) -> str | None:
            if attempt <= captcha.config.CAPTCHA_OCR_TRIES:
                code = await asyncio.to_thread(captcha.ocr, png)
                if code:
                    return code
                if attempt < captcha.config.CAPTCHA_OCR_TRIES:
                    return None
            db.log(user_id, f"کپچای حساب «{acc_label}» خوانده نشد؛ لطفاً در پنل واردش کن", "warn", account_id=account_id)
            return await captcha.manual.ask(user_id, png)

        def on_message(title: str, text: str, date: str) -> None:
            db.log(user_id, f"✉️ نامهٔ سلف برای «{acc_label}» ({date}) باز شد: «{title}» {text[:1500]}".strip(), "warn",
                   account_id=account_id)

        throttle = self.throttle(account_id)
        client = CullinanClient(
            self.browser, acc["site_username"], security.decrypt(acc["site_password_enc"]),
            throttle.lane() if own_lane else throttle, solve,
        )
        client.on_message = on_message
        client.site_id = acc["site_id"]
        client.on_login = lambda: db.verify_account(account_id, acc["site_username"], acc["site_password_enc"])
        return client

    # ---------------------------------------------------- kept site sessions
    # All runs of an account (on-demand operations and basket jobs) share its logged-in
    # browser context, each in its own tab, so they skip the login (and its captcha): one
    # page load instead of 10-45 s. A session unused for SESSION_IDLE is closed; if the
    # site drops it earlier, the next page that lands on the login form signs in again.
    async def _lend_session(self, account_id: int, client: CullinanClient) -> None:
        """Give `client` the account's shared session (made now if there is none or it went idle)."""
        client.keep_context = True
        # The site account of the credentials this client has, even if they change meanwhile.
        site = client.session_key = client.site_id or db.site_of(account_id)
        kept = self.sessions.get(site)
        if kept and not self.session_users.get(site) and time.time() - kept[1] >= SESSION_IDLE:
            del self.sessions[site]
            await self._close_context(kept[0])
            kept = None
        if kept is None:
            kept = self.sessions[site] = (await client._new_context(), time.time())
        client.context = kept[0]
        self.session_users[site] = self.session_users.get(site, 0) + 1

    async def _return_session(self, account_id: int, client: CullinanClient, keep: bool = True) -> None:
        """Close the client's tab; the session stays for the next run unless the login failed."""
        await client.close()
        site = client.session_key
        self.session_users[site] = max(0, self.session_users.get(site, 1) - 1)
        context, kept = client.context, self.sessions.get(site)
        if context is None:
            return
        if kept and kept[0] is context:
            if keep:
                self.sessions[site] = (context, time.time())
                return
            del self.sessions[site]  # nobody should use this session again
            if self.session_users.get(site):
                return  # still open in another run's tab; closed when that one ends
        await self._close_context(context)

    @staticmethod
    async def _close_context(context) -> None:
        try:
            await context.close()
        except Exception:
            pass

    def _drop_idle_sessions(self) -> None:
        now = time.time()
        for site, (context, used) in list(self.sessions.items()):
            if not self.session_users.get(site) and now - used >= SESSION_IDLE:
                del self.sessions[site]
                asyncio.get_running_loop().create_task(self._close_context(context))

    def busy(self, user_id: int) -> bool:
        """Some operation of this user is running or waiting in the queue."""
        return any(op["state"] in ("queued", "running") for op in self.op_list.get(user_id, []))

    def user_ops(self, user_id: int, keep: float = 900) -> list[dict]:
        """Running and queued ops, and those finished in the last `keep` seconds; newest first.
        Includes ops other users started on site accounts this user shares."""
        now = time.time()
        with db.tx() as c:
            shared = {r[0] for r in c.execute(f"SELECT id FROM accounts WHERE id IN {db.SHARED_ACCOUNTS}", (user_id,))}
        ops = [op for uid, ops in self.op_list.items() for op in ops
               if (uid == user_id or op["account_id"] in shared)
               and (op["state"] in ("queued", "running") or now - op.get("finished", now) < keep)]
        return sorted(ops, key=lambda op: op["queued"], reverse=True)

    def start_op(self, user_id: int, title: str, run: Callable[[CullinanClient], Awaitable[str]],
                 account_id: int = 0, key: str = "") -> bool:
        """Queue `run` to run in the background on the account's site session. Ops of one account
        run one after another, different accounts in parallel. False only if the same op (same
        `key`, default the title) is already waiting or running for this account."""
        key = key or title
        if self._op_pending(user_id, account_id, key):
            return False
        lock = self.account_locks.setdefault(db.site_of(account_id), asyncio.Lock())
        waiting = lock.locked() or bool(self._pending_ops(account_id))
        op = {
            "id": f"{time.time():.6f}",
            "title": title,
            "key": key,
            "state": "queued" if waiting else "running",
            "message": "",
            "started": time.time(),
            "queued": time.time(),
            "account_id": account_id,
            "account": self._account_label(account_id),
            "steps": [],
        }
        ops = self.op_list.setdefault(user_id, [])
        ops.append(op)
        # Forget old finished ones; the ones still running or queued always stay.
        while len(ops) > 12 and ops[0]["state"] not in ("queued", "running"):
            ops.pop(0)
        self.ops[user_id] = op

        def step(text: str) -> None:
            op["steps"] = (op["steps"] + [text])[-8:]

        async def go():
            async with lock:
                op["state"], op["started"] = "running", time.time()
                await run_op()

        async def run_op():
            client, keep = None, False
            try:
                with db.tx() as c:
                    acc = c.execute("SELECT login_state, login_at FROM accounts WHERE id = ?", (account_id,)).fetchone()
                # A wrong password while this op waited: don't try it again (it could lock the account).
                if acc and acc["login_state"] == "error" and acc["login_at"] > op["queued"]:
                    raise SiteError("ورود به این حساب همین الان ناموفق بود؛ اول رمز را درست کن، بعد دوباره امتحان کن.")
                client = self.client_for(account_id, own_lane=True)
                client.interactive = True
                client.step = step
                await self._lend_session(account_id, client)
                op["message"] = await asyncio.wait_for(run(client), OP_TIMEOUT)
                op["state"] = "ok"
                keep = True
                db.set_login_state(account_id, True)
                db.log(user_id, f"{title}: {op['message']}", "success", account_id=account_id)
            except Exception as exc:
                if not isinstance(exc, (LoginFailed, RateLimited, SiteError, asyncio.TimeoutError)):
                    log.exception("%s failed for user %s (account %s)", title, user_id, account_id)
                op["state"], op["message"] = "error", _explain(exc)
                keep = not isinstance(exc, LoginFailed)  # only a failed login spoils the session
                if isinstance(exc, LoginFailed):
                    db.set_login_state(account_id, False, op["message"])
                db.log(user_id, f"{title} ناموفق: {op['message']}", "error", account_id=account_id)
            finally:
                op["finished"] = time.time()
                if client:
                    await self._return_session(account_id, client, keep)

        try:
            asyncio.get_running_loop().create_task(go())
        except RuntimeError:  # not called from the event loop: don't leave a stuck "running" op
            ops.remove(op)
            self.ops.pop(user_id, None)
            raise
        return True

    @staticmethod
    def _account_label(account_id: int) -> str:
        with db.tx() as c:
            acc = c.execute("SELECT display_name, site_username FROM accounts WHERE id = ?", (account_id,)).fetchone()
        return (acc["display_name"] or acc["site_username"]) if acc else ""

    def test_login(self, user_id: int, account_id: int) -> bool:
        async def run(client: CullinanClient) -> str:
            started = time.monotonic()
            await client.home()
            profile = await client.read_profile()
            name = profile.get("name") or client.username
            credit = profile.get("credit", "")
            with db.tx() as c:
                c.execute(
                    "UPDATE accounts SET display_name = ?, credit = ?, credit_updated_at = ? WHERE id = ?",
                    (name or "", credit, time.time(), account_id),
                )
            tries = f"، کپچا در تلاش {client.captcha_attempts} حل شد" if client.captcha_attempts > 1 else ""
            credit_str = f" · اعتبار سلف: {credit}" if credit else ""
            # Right after logging in, read what this account has bought this week and next.
            try:
                await self._sync_weeks(client, account_id)
                count = sum(len(m) for m in db.reservations(account_id, jalali.today_str()).values())
                res_str = f" · {count} وعدهٔ رزروشده" if count else " · وعدهٔ رزروشده‌ای نداری"
            except SiteError as exc:
                res_str = f" · رزروها خوانده نشد ({exc})"
            return f"ورود موفق بود. نام در سامانه: «{name}» ({time.monotonic() - started:.0f} ثانیه{tries}{credit_str}{res_str})."

        return self.start_op(user_id, "تست ورود", run, account_id=account_id)

    def sync_account_profile(self, user_id: int, account_id: int) -> bool:
        async def run(client: CullinanClient) -> str:
            started = time.monotonic()
            await client.home()
            profile = await client.read_profile()
            name = profile.get("name") or client.username
            credit = profile.get("credit", "")
            with db.tx() as c:
                c.execute(
                    "UPDATE accounts SET display_name = ?, credit = ?, credit_updated_at = ? WHERE id = ?",
                    (name or "", credit, time.time(), account_id),
                )
            if credit:
                return f"موجودی سلف «{name}» استعلام شد: {credit} ({time.monotonic() - started:.0f} ثانیه)."
            return f"اطلاعات حساب «{name}» به‌روزرسانی شد ({time.monotonic() - started:.0f} ثانیه)."

        return self.start_op(user_id, "استعلام موجودی سلف", run, account_id=account_id)

    def fetch_forgot_receipt(self, user_id: int, account_id: int, date: str, meal: str, reserve_type: str = "0") -> bool:
        async def run(client: CullinanClient) -> str:
            started = time.monotonic()
            await client.ensure_login()
            res = await client.get_forgot_receipt(date, meal, reserve_type)
            day_name = jalali.weekday_name(date)
            date_label = f"{day_name} {date}" if day_name else date
            meal_label = f"وعدهٔ {meal}" if meal else "وعده انتخابی"
            if res.get("code"):
                code = res["code"]
                msg = f"کد فیش فراموشی برای {meal_label} ({date_label}): {code}"
                db.log(user_id, f"🎫 {msg}", "info", account_id=account_id)
                return msg
            if res.get("success"):
                msg = res.get("message") or f"فیش فراموشی برای {meal_label} ({date_label}) با موفقیت صادر شد."
                db.log(user_id, f"🎫 {msg}", "info", account_id=account_id)
                return msg
            err_msg = res.get("message") or "فیش فراموشی صادر نشد"
            raise SiteError(f"دریافت فیش برای {meal_label} ({date_label}) ناموفق: {err_msg}")

        return self.start_op(user_id, "دریافت فیش فراموشی", run, account_id=account_id, key=f"receipt:{date}:{meal}:{reserve_type}")

    def run_auto_reserve(self, user_id: int, account_id: int, target_week_date: str = "") -> bool:
        async def run(client: CullinanClient) -> str:
            await client.ensure_login()
            with db.tx() as c:
                acc = c.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
            meals_str = acc["auto_reserve_meals"] if acc and acc["auto_reserve_meals"] else "ناهار,شام"
            meals = [m.strip() for m in meals_str.split(",") if m.strip()]

            target = target_week_date
            if not target:
                next_week = jalali.get_next_week_days()
                target = next_week[0]["date"] if next_week else jalali.today_str()

            results = await client.auto_reserve_week(target, meals, priorities(acc))
            with db.tx() as c:
                c.execute("UPDATE accounts SET last_auto_reserve = ? WHERE id = ?", (target, account_id))
            after = await self._after_change(client, account_id)  # new reservations, menu and credit in the panel

            summary = "؛ ".join(results) if results else "موردی برای رزرو جدید پیدا نشد یا تمام وعده‌ها از قبل رزرو شده بودند."
            summary += f" ({after})" if after else ""
            db.log(user_id, f"🤖 رزرو خودکار هفته {target}: {summary}", "info", account_id=account_id)
            return f"رزرو خودکار هفته {target} انجام شد: {summary}"

        return self.start_op(user_id, "رزرو خودکار هفته بعد", run, account_id=account_id)

    def request_payment_gateway(self, user_id: int, account_id: int, amount_rials: int, bank_idx: int = 0) -> bool:
        async def run(client: CullinanClient) -> str:
            await client.ensure_login()
            data = await client.create_payment_session(amount_rials, bank_idx)
            import secrets
            token = secrets.token_urlsafe(16)
            import json
            now_ts = time.time()
            PAYMENT_SESSIONS[token] = {
                "action": data["action"],
                "method": data.get("method", "POST"),
                "fields": data.get("fields", {}),
                "bank": data.get("bank", "درگاه پرداخت"),
                "amount_rials": amount_rials,
                "created_at": now_ts,
            }
            with db.tx() as c:
                c.execute(
                    "INSERT OR REPLACE INTO payment_sessions (token, action, method, fields, bank, amount_rials, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (token, data["action"], data.get("method", "POST"), json.dumps(data.get("fields", {})), data.get("bank", "درگاه پرداخت"), amount_rials, now_ts)
                )
            gateway_url = f"/pay/gateway/{token}"
            db.log(user_id, f"💳 لینک درگاه {data.get('bank')} برای مبلغ {amount_rials:,} ریال ایجاد شد.", "info")
            return f"PAYMENT_READY:{gateway_url}:{data.get('bank')}:{amount_rials}"

        return self.start_op(user_id, "ایجاد لینک درگاه پرداخت", run, account_id=account_id)

    async def _sync_weeks(self, client: CullinanClient, account_id: int) -> dict[str, dict[str, list[str]]]:
        """Read this week and next week from the reservation page; store the shared menu
        and this account's reservations. Returns the stored menu {date: {meal: [food, ...]}}."""
        found: dict[str, dict[str, dict]] = {}
        next_week = jalali.get_next_week_days()
        for target in [jalali.today_str()] + ([next_week[0]["date"]] if next_week else []):
            if target in found:
                continue
            try:
                found.update(await client.read_week(target))
            except SiteError:
                if not found:
                    raise
                # next week not published yet
        stored = db.week_menu(min(found)) if found else {}
        week: dict[str, dict[str, list[str]]] = {}
        for day, meals in found.items():
            # Every meal is kept, empty when the site has nothing for it that day. A meal
            # whose grid was missing from the page keeps the foods saved before.
            old = stored.get(day, {})
            week[day] = {meal: meals[meal]["foods"] if meal in meals else old.get(meal, []) for meal in WEEK_GRIDS}
        if not any(foods for meals in week.values() for foods in meals.values()):
            raise SiteError("در برنامهٔ غذایی این هفته غذایی پیدا نشد.")
        db.save_week_menu(week)
        db.save_reservations(account_id, {
            day: {meal: info["reserved"] for meal, info in meals.items()} for day, meals in found.items()
        }, {day: [meal for meal, info in meals.items() if info["locked"]] for day, meals in found.items()})
        return week

    def check_reservations(self, user_id: int, account_id: int) -> bool:
        """Read which meals of this week and next week the account has bought."""
        async def run(client: CullinanClient) -> str:
            await self._sync_weeks(client, account_id)
            count = sum(len(m) for m in db.reservations(account_id, jalali.today_str()).values())
            return f"رزروها بررسی شد: {count} وعدهٔ رزروشده از امروز تا آخر هفتهٔ بعد." if count else                 "رزروها بررسی شد: از امروز تا آخر هفتهٔ بعد وعدهٔ رزروشده‌ای نداری."

        return self.start_op(user_id, "بررسی رزروهای هفته", run, account_id=account_id)

    @staticmethod
    def _save_credit(client: CullinanClient, account_id: int, profile: dict) -> str:
        credit = profile.get("credit", "")
        if credit:
            with db.tx() as c:
                c.execute("UPDATE accounts SET credit = ?, credit_updated_at = ? WHERE id = ?", (credit, time.time(), account_id))
        return credit

    async def _after_change(self, client: CullinanClient, account_id: int) -> str:
        """After something that changed reservations and credit (auto-reserve, a basket buy):
        re-read this week's and next week's reservations and menu, and the credit from the
        reservation page just opened (fresh, no extra request). Returns a note for the user."""
        notes = []
        try:
            client.step("به‌روزرسانی جدول رزروها و موجودی…")
            await client._open(RESERVATION_PATH)  # a fresh load: shows the credit after the change
            await self._sync_weeks(client, account_id)
            notes.append("جدول رزروها به‌روز شد")
        except Exception as exc:
            log.warning("reservations re-read after a change failed (account %s): %s", account_id, exc)
        try:
            credit = self._save_credit(client, account_id, await client.read_profile())
            if credit:
                notes.append(f"اعتبار جدید: {credit}")
        except Exception as exc:
            log.warning("credit read after a change failed (account %s): %s", account_id, exc)
        return " · ".join(notes)

    @staticmethod
    def _credit_later(account_id: int) -> None:
        """Read the credit again 1 h and 12 h from now (a meal in the basket sells later)."""
        account_id = db.copies_of(account_id)[0]  # one read for all copies
        plan = json.loads(db.get_setting(CREDIT_LATER_KEY) or "{}")
        now = time.time()
        plan[str(account_id)] = sorted(set(plan.get(str(account_id), []) + [now + d for d in CREDIT_LATER]))
        db.set_setting(CREDIT_LATER_KEY, json.dumps(plan))

    def _due_credit_reads(self) -> None:
        """Start the scheduled credit reads that are due (one browser session each, quietly)."""
        plan = json.loads(db.get_setting(CREDIT_LATER_KEY) or "{}")
        now, changed = time.time(), False
        for aid, times in list(plan.items()):
            if not any(t <= now for t in times) or int(aid) in self.credit_reading:
                continue
            plan[aid] = [t for t in times if t > now]
            if not plan[aid]:
                del plan[aid]
            changed = True
            self.credit_reading.add(int(aid))
            asyncio.get_running_loop().create_task(self._read_credit_quietly(int(aid)))
        if changed:
            db.set_setting(CREDIT_LATER_KEY, json.dumps(plan))

    async def _read_credit_quietly(self, account_id: int) -> None:
        client = None
        try:
            with db.tx() as c:
                acc = c.execute("SELECT user_id FROM accounts WHERE id = ?", (account_id,)).fetchone()
            if not acc:
                return
            client = self.client_for(account_id, own_lane=True)
            await self._lend_session(account_id, client)
            await client.home()
            credit = self._save_credit(client, account_id, await client.read_profile())
            if credit:
                db.log(acc["user_id"], f"موجودی سلف خودکار استعلام شد: {credit}", "info", account_id=account_id)
        except Exception as exc:
            log.warning("scheduled credit read failed (account %s): %s", account_id, exc)
        finally:
            self.credit_reading.discard(account_id)
            if client:
                await self._return_session(account_id, client)

    @staticmethod
    def _record_sale(account_id: int, date: str, meal: str, info: dict) -> str:
        """Store what the sale page showed; returns a line for the user."""
        food = info.get("food") or meal
        if info["state"] == "listed":
            db.save_sale(account_id, date, meal, "listed", info.get("food", ""), info.get("price", ""), info["status"])
            price = f" به قیمت {info['price']}" if info.get("price") else ""
            return f"«{food}» ({meal} {date}){price} داخل سبد است؛ در انتظار فروش"
        if info["state"] == "gone":
            db.save_sale(account_id, date, meal, "sold", info.get("food", ""), info.get("price", ""), info["status"])
            return f"«{food}» ({meal} {date}) فروخته شد{': ' + info['status'] if info['status'] else ''}"
        if info["state"] == "closed":  # unclear: keep what was known
            known = db.sales(account_id, date).get(date, {}).get(meal)
            if known:
                db.save_sale(account_id, date, meal, known["status"], site_status=info["status"])
            return f"وضعیت «{food}» ({meal} {date}) معلوم نشد{': ' + info['status'] if info['status'] else ''}"
        db.drop_sale(account_id, date, meal)  # back to a plain reservation
        return f"«{food}» ({meal} {date}) داخل سبد نیست و هنوز رزرو توست"

    def sell_to_basket(self, user_id: int, account_id: int, date: str, meals: list[str]) -> bool:
        """Put reserved meals of `date` in the food basket for sale (sold when someone buys them)."""
        async def run(client: CullinanClient) -> str:
            done, failed = [], []
            for meal in meals:
                try:
                    done.append(self._record_sale(account_id, date, meal, await client.sell_to_basket(date, meal)))
                except SiteError as exc:
                    failed.append(f"✗ {exc}")
            if done:
                self._credit_later(account_id)
                done.append("موجودی یک ساعت و ۱۲ ساعت بعد خودکار استعلام می‌شود")
            if failed and not done:
                raise SiteError(" · ".join(failed))
            return " · ".join(done + failed)

        return self.start_op(user_id, "فروش به سبد غذایی", run, account_id=account_id, key=f"sell:{date}:{meals}")

    def _may_try(self, key: tuple) -> bool:
        return time.time() - self.auto_basket_tried.get(key, 0) >= AUTO_BASKET_RETRY

    def _auto_basket(self) -> None:
        """«گذاشتن سبد خودکار»: the account's chosen minutes before a meal's serving ends, put
        today's reserved meal in the basket if it hasn't been eaten. Once per meal a day."""
        now = jalali.now_iran()
        if not auto_basket_meals(now, AUTO_BASKET_LEAD_RANGE[1]):
            return
        today = jalali.today_str()
        self.auto_basket_tried = {k: t for k, t in self.auto_basket_tried.items() if time.time() - t < 86400}
        with db.tx() as c:
            accounts = c.execute(  # once per site account
                "SELECT MIN(id) AS id, user_id, site_id, auto_basket_lead FROM accounts "
                "WHERE auto_basket = 1 AND login_state != 'error' GROUP BY site_id"
            ).fetchall()
            handled = {(r["site_id"], r["meal"]) for r in c.execute(
                "SELECT site_id, meal FROM auto_basket_runs WHERE date = ?", (today,))}
        for acc in accounts:
            aid, uid, site = acc["id"], acc["user_id"], acc["site_id"]
            meals = auto_basket_meals(now, acc["auto_basket_lead"])
            if not meals:
                continue
            reserved = db.reservations(aid, today).get(today, {})
            in_basket = db.sales(aid, today).get(today, {})
            # Today's reservations are final once its lock has begun; if they were last read
            # before that (or never), the sale page is asked instead of trusting them.
            stale = time.time() - db.reservation_read_at(aid, today) > jalali.LOCK_DAYS * 86400
            for meal in meals:
                key = ("list", site, today, meal)
                if (site, meal) in handled or meal in in_basket or not (meal in reserved or stale):
                    continue
                if self._may_try(key) and self.auto_basket(uid, aid, today, meal):
                    self.auto_basket_tried[key] = time.time()

    def auto_basket(self, user_id: int, account_id: int, date: str, meal: str) -> bool:
        """Check whether the reserved `meal` of `date` (today) was eaten; if not, put it in the basket."""
        end = meal_end(jalali.now_iran(), meal)
        ends_at = end.timestamp()
        last_at = ends_at + MEAL_GRACE * 60
        last = jalali.format_hm(last_at)

        async def run(client: CullinanClient) -> str:
            if time.time() >= last_at:  # it waited too long in the queue
                raise SiteError(f"مهلت {meal} (ساعت {last}) تمام شد؛ در سبد گذاشته نشد")
            info = await client.sell_to_basket(date, meal, skip_unsellable=True)
            if info["state"] != "listed" and not info.get("placed"):
                why = info["status"] or "سایت اجازهٔ فروش نمی‌دهد"
                db.save_auto_run(account_id, date, meal, "skipped", ends_at, why)
                return f"{meal} {date} خورده شده یا قابل فروش نیست؛ در سبد گذاشته نشد: {why}"
            at = time.time()
            placed = info.get("placed", False)
            db.save_auto_run(account_id, date, meal, "listed", ends_at,
                             "" if placed else "از قبل در سبد بود", at if placed else 0)
            line = self._record_sale(account_id, date, meal, info)
            self._credit_later(account_id)
            if not placed:
                return f"{line} (از قبل در سبد بود؛ آخرین بررسی نتیجه ساعت {last})"
            left = round((ends_at - at) / 60)
            if at < ends_at:
                when = f"{left} دقیقه مانده به پایان مهلت {end:%H:%M}"
                checks = f"نتیجه ساعت {end:%H:%M} و اگر فروخته نشده بود دوباره ساعت {last} بررسی می‌شود"
            else:
                when = f"{-left} دقیقه بعد از {end:%H:%M}، در مهلت اضافه تا {last}"
                checks = f"نتیجه ساعت {last} بررسی می‌شود"
            return f"ساعت {jalali.format_hm(at)} در سبد گذاشته شد ({when}): {line}. {checks}"

        return self.start_op(user_id, f"گذاشتن سبد خودکار ({meal})", run, account_id=account_id,
                             key=f"auto-basket:{date}:{meal}")

    def _auto_basket_results(self) -> None:
        """Look at the result of every meal put in the basket automatically: when serving
        usually ends and, if it wasn't sold, once more MEAL_GRACE minutes later (a failed look
        is repeated a few times, then given up). Meals put in after the usual end are only
        looked at the second time."""
        now, grace = time.time(), MEAL_GRACE * 60
        with db.tx() as c:
            rows = c.execute(
                "SELECT r.*, MIN(a.id) AS account_id, a.user_id FROM auto_basket_runs r JOIN accounts a ON a.site_id = r.site_id "
                "WHERE r.status = 'listed' AND a.login_state != 'error' AND (r.ends_at + ? <= ? OR "
                "(r.ends_at <= ? AND r.first_check_at = 0 AND r.listed_at < r.ends_at)) "
                "GROUP BY r.site_id, r.date, r.meal", (grace, now, now)
            ).fetchall()
        for row in rows:
            uid, aid, date, meal = row["user_id"], row["account_id"], row["date"], row["meal"]
            label = f"نتیجهٔ سبد خودکار ({meal} {date})"
            op_key = f"auto-basket-result:{date}:{meal}"
            # The last look has its own spacing: a first look at 14:00 never delays it.
            key = ("last" if row["first_check_at"] else "result", row["site_id"], date, meal)
            sale = db.sales(aid, date).get(date, {}).get(meal)
            if not sale:  # the user took it out (or bought the meal again) meanwhile
                db.finish_auto_run(aid, date, meal, "cancelled", "پیش از پایان مهلت از سبد برداشته شد")
            elif sale["status"] == "sold":  # already seen with «بررسی»
                db.finish_auto_run(aid, date, meal, "sold")
                db.log(uid, f"{label}: «{sale['food'] or meal}» فروخته شد", "success", account_id=aid)
            elif self._may_try(key) and not self._op_pending(uid, aid, op_key):
                if row["tries"] >= AUTO_BASKET_CHECKS and now < row["ends_at"] + grace:
                    continue  # e.g. after restarts: no more looks before the last one is due
                if row["tries"] >= AUTO_BASKET_CHECKS:
                    db.finish_auto_run(aid, date, meal, "unknown", "سایت جواب نداد")
                    db.log(uid, f"{label}: بعد از {row['tries']} بار تلاش معلوم نشد؛ در سایت سلف ببین", "warn", account_id=aid)
                elif self.auto_basket_result(uid, aid, date, meal, row["ends_at"], op_key):
                    self.auto_basket_tried[key] = time.time()
                    db.count_auto_check(aid, date, meal)

    def auto_basket_result(self, user_id: int, account_id: int, date: str, meal: str,
                           ends_at: float, op_key: str) -> bool:
        """Read and store how the automatic sale of `meal` ended; the tables show it too.
        Before the last look only a sale is final."""
        last_at = ends_at + MEAL_GRACE * 60

        async def run(client: CullinanClient) -> str:
            final = time.time() >= last_at
            info = await client.sale_status(date, meal)
            before = db.sales(account_id, date).get(date, {}).get(meal) or {}
            food = info["food"] or before.get("food") or meal
            head = (f"ساعت {jalali.format_hm(time.time())} بررسی شد (پایان مهلت {jalali.format_hm(last_at if final else ends_at)}): "
                    f"«{food}» ({meal} {date})")
            if not before:  # taken out while this waited in the queue
                db.finish_auto_run(account_id, date, meal, "cancelled", "پیش از پایان مهلت از سبد برداشته شد")
                return f"{head} پیش‌تر از سبد برداشته شده بود"
            if info["state"] == "gone":
                db.save_sale(account_id, date, meal, "sold", food, info["price"], info["status"])
                db.finish_auto_run(account_id, date, meal, "sold", info["status"])
                try:  # the page just opened shows the new credit
                    credit = self._save_credit(client, account_id, await client.read_profile())
                except Exception as exc:
                    log.warning("credit read after a sale failed (account %s): %s", account_id, exc)
                    credit = ""
                return f"{head} فروخته شد ✓" + (f" · اعتبار جدید: {credit}" if credit else "")
            if not final:
                db.first_auto_check(account_id, date, meal)
                db.save_sale(account_id, date, meal, before["status"], food, info["price"], info["status"])
                return (f"{head} هنوز فروخته نشده؛ توزیع گاهی تا {jalali.format_hm(last_at)} ادامه دارد، "
                        f"ساعت {jalali.format_hm(last_at)} دوباره بررسی می‌شود")
            if info["state"] in ("listed", "reserved") or "رزرو شده" in info["status"]:
                db.save_sale(account_id, date, meal, "unsold", food, info["price"], info["status"])
                db.finish_auto_run(account_id, date, meal, "unsold", info["status"])
                return f"{head} تا پایان مهلت فروخته نشد ✗"
            why = info["status"] or "سایت چیزی ننوشت"
            db.finish_auto_run(account_id, date, meal, "unknown", why)
            return f"{head} نتیجه‌اش معلوم نشد؛ متن سایت: {why}"

        return self.start_op(user_id, f"نتیجهٔ سبد خودکار ({meal})", run, account_id=account_id, key=op_key)

    def _op_pending(self, user_id: int, account_id: int, key: str) -> bool:
        return any(op["key"] == key for op in self._pending_ops(account_id))

    def _pending_ops(self, account_id: int) -> list[dict]:
        """Running and queued ops on the account's site account, whoever started them."""
        copies = db.copies_of(account_id)
        return [op for ops in self.op_list.values() for op in ops
                if op["account_id"] in copies and op["state"] in ("queued", "running")]

    def save_week_choices(self, user_id: int, account_id: int, changes: dict[str, dict[str, str]]) -> bool:
        """Reserve / change / cancel weekly reservations chosen in the panel, then refresh the table and credit."""
        async def run(client: CullinanClient) -> str:
            results = await client.save_week_choices(changes)
            after = await self._after_change(client, account_id)
            ok = sum(r.startswith("★") for r in results)
            head = f"{ok} مورد ثبت شد" if ok else "چیزی ثبت نشد"
            text = " · ".join([head] + results + ([after] if after else []))
            if not ok and any(r.startswith("✗") for r in results):
                raise SiteError(text)
            return text

        return self.start_op(user_id, "ثبت رزرو هفتگی", run, account_id=account_id,
                             key=f"week:{json.dumps(changes, sort_keys=True, ensure_ascii=False)}")

    def run_batch(self, user_id: int, account_id: int, changes: dict[str, dict[str, str]],
                  sells: list[tuple[str, str]], unsells: list[tuple[str, str]]) -> bool:
        """Several changes picked in the reservations table, in one run on the account's session:
        reserve / change / cancel (`changes` as in save_week_choices), put reserved meals in the
        basket (`sells`, (date, meal)) and take meals out of it (`unsells`)."""
        async def run(client: CullinanClient) -> str:
            lines: list[str] = []
            ok = 0
            if changes:
                results = await client.save_week_choices(changes)
                ok += sum(r.startswith("★") for r in results)
                lines += results
            for date, meal in sells:
                try:
                    lines.append("★ " + self._record_sale(account_id, date, meal, await client.sell_to_basket(date, meal)))
                    ok += 1
                except SiteError as exc:
                    lines.append(f"✗ {exc}")
            for date, meal in unsells:
                try:
                    lines.append("★ " + self._record_sale(account_id, date, meal, await client.cancel_sale(date, meal)))
                    ok += 1
                except SiteError as exc:
                    lines.append(f"✗ {exc}")
            if sells and ok:
                self._credit_later(account_id)
            after = await self._after_change(client, account_id) if ok else ""
            text = " · ".join([f"{ok} مورد ثبت شد" if ok else "چیزی ثبت نشد"] + lines + ([after] if after else []))
            if not ok and any(r.startswith("✗") for r in lines):
                raise SiteError(text)
            return text

        count = sum(len(m) for m in changes.values()) + len(sells) + len(unsells)
        return self.start_op(user_id, f"ثبت {count} تغییر رزرو و سبد", run, account_id=account_id,
                             key=f"batch:{json.dumps([changes, sells, unsells], sort_keys=True, ensure_ascii=False)}")

    def check_sale(self, user_id: int, account_id: int, date: str, meal: str) -> bool:
        """Look once whether a meal waiting in the basket has been sold. Only on demand: never polled."""
        async def run(client: CullinanClient) -> str:
            info = await client.sale_status(date, meal)
            note = self._record_sale(account_id, date, meal, info)
            if info["state"] == "gone":  # sold: the page just opened shows the new credit
                credit = self._save_credit(client, account_id, await client.read_profile())
                note += f" · اعتبار جدید: {credit}" if credit else ""
            return note

        return self.start_op(user_id, "بررسی فروش سبد", run, account_id=account_id, key=f"check-sale:{date}:{meal}")

    def cancel_sale(self, user_id: int, account_id: int, date: str, meal: str) -> bool:
        """Take a meal waiting in the basket back out; it stays reserved."""
        async def run(client: CullinanClient) -> str:
            return self._record_sale(account_id, date, meal, await client.cancel_sale(date, meal))

        return self.start_op(user_id, "حذف از سبد غذایی", run, account_id=account_id, key=f"unsell:{date}:{meal}")

    def refresh_week_menu(self, user_id: int, account_id: int, auto: bool = False) -> bool:
        """Read this week's and next week's menu once and store it for everyone."""
        if self.menu_refreshing:
            return False
        self.menu_refreshing = True

        async def run(client: CullinanClient) -> str:
            try:
                week = await self._sync_weeks(client, account_id)
                if auto:
                    db.set_setting(WEEK_MENU_AUTO_KEY, jalali.today_str())
                days = sorted(week)
                return f"غذاهای {len(days)} روز ({days[0]} تا {days[-1]}) برای همه ذخیره شد."
            finally:
                self.menu_refreshing = False

        title = "بروزرسانی خودکار غذاهای هفته" if auto else "بروزرسانی غذاهای هفته"
        if not self.start_op(user_id, title, run, account_id=account_id):
            self.menu_refreshing = False
            return False
        return True

    def _auto_refresh_week_menu(self) -> None:
        """Every Tuesday from 18:00 (Iran time), refresh the shared menu once, retrying hourly on failure."""
        now = jalali.now_iran()
        today = jalali.today_str()
        if jalali.weekday_name(today) != "سه‌شنبه" or now.hour < 18 or self.menu_refreshing:
            return
        if db.get_setting(WEEK_MENU_AUTO_KEY) == today or time.time() - self.menu_auto_tried < 3600:
            return
        with db.tx() as c:
            accounts = c.execute(
                "SELECT id, user_id FROM accounts WHERE login_state = 'ok' ORDER BY login_at DESC"
            ).fetchall()
        acc = next((a for a in accounts if not self.busy(a["user_id"])), None)
        if acc:
            self.menu_auto_tried = time.time()
            self.refresh_week_menu(acc["user_id"], acc["id"], auto=True)

    async def _run_account(self, account_id: int) -> None:
        with db.tx() as c:
            acc = c.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if not acc:
            return
        user_id = acc["user_id"]
        site = acc["site_id"]
        client = self.client_for(account_id)
        await self._lend_session(account_id, client)
        keep = True
        backoff = 30
        login_ok = False  # login state already recorded for this run
        try:
            while True:
                with db.tx() as c:
                    jobs = c.execute(  # of all copies of the site account
                        "SELECT * FROM jobs WHERE account_id IN (SELECT id FROM accounts WHERE site_id = ?) "
                        "AND status = 'active' ORDER BY id",
                        (site,),
                    ).fetchall()
                if not jobs:
                    return
                today = jalali.today_str()
                ran = False
                for row in jobs:
                    if db.site_of(account_id) != site:  # joined (or left) its other copies: their task goes on
                        return
                    user_id = row["user_id"]
                    if row["date"] < today:
                        db.set_job_status(row["id"], "failed", "تاریخ گذشت و غذا پیدا نشد")
                        db.log(user_id, f"کار #{row['id']} منقضی شد", "warn", row["id"])
                        continue
                    if not _in_window(row):
                        continue
                    ran = True
                    job = Job(row["id"], row["date"], row["meal"], parse_foods(row["foods"]), row["quantity"])
                    client.poll_interval = row["poll_seconds"] or None
                    try:
                        reserved = await self._reserved_food(client, row)
                        if reserved:
                            msg = f"برای {row['meal']} {row['date']} رزرو داری ({reserved})؛ از سبد نخریدم."
                            db.set_job_status(row["id"], "stopped", msg)
                            db.log(user_id, f"کار #{row['id']}: {msg}", "warn", row["id"])
                            continue
                        result = await client.attempt(job)
                        backoff = 30
                        if not login_ok:
                            db.set_login_state(account_id, True)
                            login_ok = True
                        # If profile name found and not saved, save it
                        if client.display_name and not acc["display_name"]:
                            with db.tx() as c:
                                c.execute("UPDATE accounts SET display_name = ? WHERE id = ?", (client.display_name, account_id))
                        self._handle(user_id, row, result, acc["display_name"] or acc["site_username"])
                        if result.status == "bought":
                            after = await self._after_change(client, account_id)
                            if after:
                                db.log(user_id, f"[{acc['display_name'] or acc['site_username']}] بعد از خرید: {after}", "info", row["id"])
                    except LoginFailed as exc:
                        msg = _explain(exc)
                        db.set_login_state(account_id, False, msg)
                        for j in jobs:
                            db.set_job_status(j["id"], "failed", msg)
                        db.log(user_id, f"[{acc['display_name'] or acc['site_username']}]: {msg}", "error", account_id=account_id)
                        keep = False
                        return
                    except RateLimited as exc:
                        db.set_job_message(row["id"], "سقف درخواست ساعتی پر شد؛ صبر می‌کنم")
                        # Short naps: the admin may raise the cap or reset the counter meanwhile.
                        await asyncio.sleep(min(exc.retry_after, 30))
                    except Exception as exc:
                        log.exception("job %s failed", row["id"])
                        reason = _explain(exc)
                        db.log(user_id, f"خطا در کار #{row['id']}: {reason}", "error", row["id"])
                        db.set_job_message(row["id"], f"{reason} ({backoff} ثانیه دیگر دوباره امتحان می‌کنم)")
                        await client.close()
                        await asyncio.sleep(backoff)
                        backoff = min(backoff * 2, MAX_BACKOFF)
                if not ran:
                    await asyncio.sleep(IDLE_SECONDS)
        finally:
            await self._return_session(account_id, client, keep)

    async def _reserved_food(self, client: CullinanClient, row) -> str:
        """The food already reserved for the job's meal ("" if none): with a reservation the site
        refuses basket purchases, so the job stops. Saved reservations first, the site now and then."""
        if not row["meal"]:
            return ""
        saved = db.reservations(row["account_id"], row["date"]).get(row["date"], {}).get(row["meal"])
        if saved:
            return saved
        last = self.reservation_checked.get(row["id"])
        if last is not None and time.monotonic() - last < RESERVATION_RECHECK:
            return ""
        menu = await client.read_menu(row["date"], row["meal"])
        self.reservation_checked[row["id"]] = time.monotonic()
        return next((info["reserved"] for info in menu.values() if info["reserved"]), "")

    @staticmethod
    def _handle(user_id: int, row, result: Attempt, account_name: str = "") -> None:
        seen = "، ".join(result.seen) if result.seen else "-"
        prefix = f"[{account_name}] " if account_name else ""
        if result.status == "bought":
            if result.meal and result.food:  # the reservation page won't show it
                db.save_basket_buy(row["account_id"], row["date"], result.meal, result.food)
            n = db.count_attempt(row["id"], result.message)
            msg = f"{prefix}{result.message} (در تلاش {n})"
            db.set_job_status(row["id"], "done", msg)
            db.log(user_id, msg, "success", row["id"])
        elif result.status == "error":
            n = db.count_attempt(row["id"], result.message)
            # The save may still have gone through; stop to avoid buying twice.
            db.set_job_status(row["id"], "stopped", f"{prefix}{result.message} (در تلاش {n}) — در سایت بررسی کن")
            db.log(user_id, f"{prefix}{result.message}", "error", row["id"])
        else:
            db.count_attempt(row["id"], f"{result.message} (موجود در سبد: {seen})")


worker = Worker()
