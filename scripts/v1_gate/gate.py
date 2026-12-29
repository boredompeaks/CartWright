#!/usr/bin/env python3
"""v1 release gate: install, upgrade/rollback and backup/restore, as documented.

``gate.py install|manual|upgrade|recovery``. Runs on a throwaway CI runner: it
starts, drops and rebuilds the store. Every check is recorded and the job fails
at the end if any failed.
"""

import base64
import contextlib
import copy
import hashlib
import hmac
import http.cookiejar
import json
import os
import pty
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parents[1]
OLD = os.environ.get("GATE_OLD", "")
NEW = os.environ.get("GATE_NEW", "")
TEMP = Path(os.environ.get("RUNNER_TEMP") or tempfile.mkdtemp())
STORE = TEMP / "store"
BACKUPS = TEMP / "cartwright-backups"
BASE = "http://localhost:8000"
ADMIN_PASSWORD = "Gate-Admin-7725!z"
# Test settings only: a long hold so a slow build cannot expire the order under
# test, and limits high enough that repeated snapshots are not throttled.
TEST_ENV = """
TAX_POLICY_ENABLED=true
TAX_SELLER_JURISDICTION=IN-MH
TAX_DEFAULT_COUNTRY=IN
COD_ENABLED=true
RESERVATION_TTL=14400
RAZORPAY_KEY_ID=rzp_test_gate
RAZORPAY_KEY_SECRET=gate
THROTTLE_AUTH_RATE=10000/min
THROTTLE_CART_RATE=10000/min
THROTTLE_COUPON_RATE=10000/min
THROTTLE_REGISTER_RATE=10000/min
THROTTLE_RECOVERY_RATE=10000/min
THROTTLE_INVOICE_RATE=10000/min
THROTTLE_GUEST_PAYMENT_RATE=10000/min
THROTTLE_GUEST_VERIFY_RATE=10000/min
PAYMENT_THROTTLE_RATE=10000/min
ACCOUNT_LOGIN_BACKOFF_THRESHOLD=1000
"""
# Rows these may gain or lose just by the app being used.
CHURN_TABLES = ("common_", "token_blacklist_", "django_session", "django_admin_log")

results = []


# --- recording --------------------------------------------------------------


class Abort(Exception):
    """A step the rest of the job depends on failed."""


@contextlib.contextmanager
def check(name, needed=False):
    print(f"\n##### CHECK {name}", flush=True)
    try:
        yield
    except Exception as error:
        traceback.print_exc()
        results.append(("FAIL", name, str(error)[:600]))
        print(f"RESULT FAIL {name}", flush=True)
        if needed:
            raise Abort(name) from error
    else:
        results.append(("PASS", name, ""))
        print(f"RESULT PASS {name}", flush=True)


def selftest(name, comparison):
    """``comparison`` carries a deliberately wrong expectation and must fail."""
    with check(f"self-check: {name}"):
        try:
            comparison()
        except AssertionError as error:
            print(f"went red as intended: {str(error)[:200]}")
        else:
            raise AssertionError("a wrong expectation was accepted")


def finish():
    lines = [
        f"{status} {name}" + (f" -- {why}" if why else "")
        for status, name, why in results
    ]
    text = "\n".join(lines)
    print(f"\n===== SUMMARY =====\n{text}", flush=True)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(f"```\n{text}\n```\n")
    return 1 if any(status == "FAIL" for status, _, _ in results) else 0


# --- shell and containers ---------------------------------------------------


def sh(command, env=None, ok=(0,), stdin=None, quiet=False):
    print(f"$ {command}", flush=True)
    run = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", command],
        cwd=STORE if STORE.exists() else TEMP,
        env={**os.environ, **(env or {})},
        input=stdin,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    if not quiet:
        print(run.stdout[-6000:], flush=True)
    if ok is not None:
        assert run.returncode in ok, (
            f"exit {run.returncode}: {command}\n{run.stdout[-1500:]}"
        )
    return run


def inside(step, data=None):
    run = sh(
        "docker compose exec -T -e GATE_STEP -e GATE_IN backend python manage.py "
        'shell -v0 -c \'import sys; exec(sys.stdin.read(), {"__name__": "gate"})\'',
        env={"GATE_STEP": step, "GATE_IN": json.dumps(data or {})},
        stdin=(HERE / "inside.py").read_text(),
        quiet=True,
    )
    found = [line for line in run.stdout.splitlines() if line.startswith("GATE_JSON:")]
    print("\n".join(x for x in run.stdout.splitlines() if x not in found)[-4000:])
    assert found, f"step {step} returned nothing"
    return json.loads(found[-1].removeprefix("GATE_JSON:"))


def django(code):
    return sh(f"docker compose exec -T backend python manage.py shell -v0 -c '{code}'")


def interactive(command, answers, timeout=1500):
    """Run ``command`` on a terminal, answering each prompt as it appears."""
    print(f"$ {command}   (on a terminal)", flush=True)
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(STORE)
        os.execvp("bash", ["bash", "-c", command])
    seen, mark, pending = "", 0, list(answers)
    deadline = time.time() + timeout
    while True:
        assert time.time() < deadline, f"timed out; last output: {seen[-500:]}"
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        seen += chunk.decode(errors="replace")
        if pending and pending[0][0] in seen[mark:]:
            mark = len(seen)
            os.write(fd, (pending.pop(0)[1] + "\n").encode())
    status = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
    print(re.sub(r"(secret|otpauth_uri)\S*.*", r"\1: <hidden>", seen)[-5000:])
    assert status == 0, f"exit {status}: {command}"
    assert not pending, f"never asked: {[prompt for prompt, _ in pending]}"
    return seen


def clone(commit):
    sh(f'git clone --quiet "{SOURCE}" "{STORE}"')
    # The commit under test may be on any branch of the runner's checkout.
    sh(f'git fetch --quiet "{SOURCE}" "+refs/remotes/origin/*:refs/remotes/all/*"')
    sh(f"git checkout --quiet --detach {commit}")
    sh("git log -1 --oneline")


def documented(path, text):
    """``text``, only if the document under test still says it."""
    words = " ".join((STORE / path).read_text().split())
    assert " ".join(text.split()) in words, f"{path} no longer says: {text}"
    return text


def doc_blocks(path, start, end):
    """The fenced shell blocks of a document between two lines of it."""
    text = (STORE / path).read_text()
    section = text[text.index(start) : text.index(end, text.index(start))]
    blocks = re.findall(r"^([ \t]*)```(?:sh|bash)\n(.*?)^\1```", section, re.M | re.S)
    return [re.sub(rf"(?m)^{indent}", "", body) for indent, body in blocks]


# --- HTTP -------------------------------------------------------------------


class LocalhostCookies(http.cookiejar.DefaultCookiePolicy):
    """Browsers and curl send Secure cookies to http://localhost."""

    def return_ok_secure(self, cookie, request):
        return True


class Browser:
    def __init__(self):
        self.jar = http.cookiejar.CookieJar(LocalhostCookies())
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar)
        )
        self.headers = {}

    def cookie(self, name):
        return next((c.value for c in self.jar if c.name == name), "")

    def request(self, method, path, body=None, form=None, headers=None):
        sent = {**self.headers, **(headers or {})}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            sent["Content-Type"] = "application/json"
        if form is not None:
            data = urllib.parse.urlencode(form).encode()
        if method != "GET" and self.cookie("csrftoken"):
            sent["X-CSRFToken"] = self.cookie("csrftoken")
        request = urllib.request.Request(
            BASE + path, data=data, headers=sent, method=method
        )
        try:
            with self.opener.open(request, timeout=60) as response:
                return response.status, response.read(), response.geturl()
        except urllib.error.HTTPError as error:
            return error.code, error.read(), error.geturl()

    def json(self, method, path, expect=(200, 201), **kwargs):
        status, raw, _ = self.request(method, path, **kwargs)
        assert status in expect, f"{method} {path} -> {status} {raw[:300]!r}"
        return json.loads(raw)


class Forms(HTMLParser):
    """What a browser would send for each POST form on a page, unedited."""

    def __init__(self, page):
        super().__init__()
        self.forms, self.form, self.name, self.options = [], None, None, []
        self.feed(page)

    def handle_starttag(self, tag, attributes):
        a = dict(attributes)
        if tag == "form" and a.get("method", "").lower() == "post":
            self.form = {}
            self.forms.append(self.form)
        if self.form is None:
            return
        if tag in ("select", "textarea"):
            self.name, self.options = a.get("name"), []
            if tag == "textarea":
                self.form[self.name] = ""
        elif tag == "option" and self.name:
            if not self.options or "selected" in a:
                self.form[self.name] = a.get("value", "")
            self.options.append(a)
        elif tag == "input" and a.get("name"):
            kind = a.get("type", "text")
            if kind in ("file", "submit", "button"):
                return
            if kind not in ("checkbox", "radio") or "checked" in a:
                fallback = "on" if kind in ("checkbox", "radio") else ""
                self.form[a["name"]] = a.get("value") or fallback

    def handle_data(self, data):
        if self.form is not None and self.name and self.name in self.form:
            if not self.options:
                self.form[self.name] += data.strip()

    def handle_endtag(self, tag):
        if tag in ("select", "textarea"):
            self.name = None
        if tag == "form":
            self.form = None

    def with_field(self, name):
        return next(form for form in self.forms if name in form)


def admin_post(browser, path, form):
    status, raw, url = browser.request(
        "POST",
        path,
        form=form,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    page = raw.decode(errors="replace")
    errors = re.findall(r'class="errorlist[^"]*">(.*?)</ul>', page, re.S)
    assert status == 200 and not errors, (path, status, errors[:5])
    return page, url


def admin_add_and_stock(browser, name, variant=True):
    """QUICKSTART step 2: add a product with a variant, then adjust its stock."""
    path = "/admin/products/product/add/"
    page = browser.request("GET", path)[1].decode()
    form = Forms(page).with_field("name")
    form.update(name=name, description="d", category="c", _save="Save")
    if variant:
        form["variants-0-name"], form["variants-0-price"] = "50 ml", "100"
    _, url = admin_post(browser, path, form)
    assert url.endswith("/admin/products/product/"), url
    listed = Browser().json("GET", "/api/v1/store/products/")["results"]
    product = next(p for p in listed if p["name"] == name)
    changelist = "/admin/products/product/"
    listing = browser.request("GET", changelist)[1].decode()
    assert documented("QUICKSTART.md", "Adjust stock of selected products…") in listing
    action = {
        "action": "adjust_stock",
        "_selected_action": str(product["id"]),
        "index": "0",
        "csrfmiddlewaretoken": browser.cookie("csrftoken"),
    }
    page, _ = admin_post(browser, changelist, action)
    form = Forms(page).with_field("delta")
    form.update(mode="add", delta="10", reason="restock")
    admin_post(browser, changelist, form)
    product = Browser().json("GET", f"/api/v1/store/products/{product['slug']}/")
    assert product["stock"] == 10 and product["in_stock"], product
    return product["id"]


def totp_now(secret):
    pad = "=" * (-len(secret) % 8)
    counter = struct.pack(">Q", int(time.time()) // 30)
    digest = hmac.new(
        base64.b32decode(secret.upper() + pad), counter, hashlib.sha1
    ).digest()
    offset = digest[-1] & 15
    number = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{number % 1_000_000:06d}"


def next_code():
    time.sleep(31 - time.time() % 30)


def login(username, password, secret=None):
    """(HTTP status, signed-in browser). Staff use the staff door with a code."""
    path = "/api/v1/account/login/" if secret else "/api/v1/account/storefront/login/"
    for attempt in (1, 2):
        browser = Browser()
        body = {"username": username, "password": password}
        if secret:
            body["totp"] = totp_now(secret)
        status, raw, _ = browser.request("POST", path, body=body)
        if status == 400 and secret and attempt == 1:
            next_code()  # a code works once
            continue
        break
    if status == 200:
        browser.headers["Authorization"] = f"Bearer {json.loads(raw)['access']}"
    return status, browser


def get_bytes(path):
    status, raw, _ = Browser().request("GET", path)
    assert status == 200, f"GET {path} -> {status}"
    return raw


def health():
    status, raw, _ = Browser().request("GET", "/health/")
    assert status == 200 and json.loads(raw)["status"] == "ok", (status, raw[:400])


def guest_order(lines, expect=201):
    """A cash-on-delivery guest order over HTTP, as a shopper would place it."""
    browser = Browser()
    browser.json("GET", "/api/v1/store/cart/")
    for product, variant, quantity in lines:
        body = {"product_id": product, "quantity": quantity}
        if variant:
            body["variant_id"] = variant
        browser.json("POST", "/api/v1/store/cart/", body=body)
    order = browser.json(
        "POST",
        "/api/v1/store/orders/checkout/",
        expect=(expect,),
        body={
            "guest_email": "http-buyer@example.com",
            "full_name": "A Buyer",
            "phone": "9876543210",
            "address": "1 Road",
            "city": "Pune",
            "state": "Maharashtra",
            "pincode": "411001",
            "payment_method": "cod",
        },
        headers={"Idempotency-Key": hashlib.sha256(os.urandom(8)).hexdigest()[:32]},
    )
    assert float(order["total_amount"]) > 0, order
    return order


# --- snapshots and comparison -----------------------------------------------


def differences(expected, actual, path=""):
    """Where ``actual`` departs from ``expected``; new keys are allowed."""
    if isinstance(expected, dict) and isinstance(actual, dict):
        found = []
        for name, value in expected.items():
            if name == "updated_at":
                continue
            if name not in actual:
                found.append(f"{path}.{name} is gone")
            else:
                found += differences(value, actual[name], f"{path}.{name}")
        return found
    if isinstance(expected, list) and isinstance(actual, list):
        if len(expected) != len(actual):
            return [f"{path}: {len(expected)} entries, now {len(actual)}"]
        return [
            d
            for i, (a, b) in enumerate(zip(expected, actual))
            for d in differences(a, b, f"{path}[{i}]")
        ]
    return [] if expected == actual else [f"{path}: {expected!r} -> {actual!r}"]


def same(expected, actual):
    found = differences(expected, actual)
    for line in found[:40]:
        print("  differs", line)
    assert not found, f"{len(found)} difference(s): " + "; ".join(found[:6])


def same_rows(before, after):
    """Every row kept and unchanged; the only new rows allowed are the Default
    variant of a product that had none."""
    found = []
    for table, rows in before["tables"].items():
        now = {row["id"]: row for row in after["tables"][table]}
        for row in rows:
            if row["id"] not in now:
                found.append(f"{table} id={row['id']} is gone")
                continue
            found += differences(row, now[row["id"]], f"{table}#{row['id']}")
        known = {row["id"] for row in rows}
        with_variants = {
            row["product_id"] for row in before["tables"]["products_productvariant"]
        }
        for pk, row in now.items():
            allowed = (
                table == "products_productvariant"
                and row["name"] == "Default"
                and row["product_id"] not in with_variants
            )
            if pk not in known and not allowed:
                found.append(f"{table} id={pk} appeared")
    for line in found[:40]:
        print("  differs", line)
    assert not found, f"{len(found)} row difference(s): " + "; ".join(found[:6])


def product_view(slug):
    body = Browser().json("GET", f"/api/v1/store/products/{slug}/")
    image = body.get("image")
    return {
        "price": body["price"],
        "stock": body["stock"],
        "in_stock": body["in_stock"],
        "image": image
        and hashlib.sha256(
            get_bytes(re.sub(r"^https?://[^/]+", "", image))
        ).hexdigest(),
        "variants": {v["name"]: [v["price"], v["stock"]] for v in body["variants"]},
    }


def cart_view(body):
    return {
        "coupon": body["coupon_code"],
        "lines": [
            [i["id"], i["product"]["id"], i["quantity"], i["product"]["price"]]
            for i in body["items"]
        ],
    }


def store_view(state):
    """What customers and staff see, over HTTP."""
    password, staff = state["password"], state["staff"]
    logins = {}
    admin_user = state["superuser"]
    logins["superuser"] = login(
        admin_user["username"], admin_user["password"], admin_user["secret"]
    )[0]
    browsers = {}
    for role, secret in staff.items():
        logins[role], browsers[role] = login(f"staff_{role}", password, secret)
    for name in ("shopper", "shopper2", "unverified", "deactivated"):
        logins[name], browsers[name] = login(name, password)

    orders = {}
    for name, order in state["orders"].items():
        body = browsers["admin"].json("GET", f"/api/v1/admin/orders/{order['id']}/")
        orders[name] = body
        if order.get("token"):
            orders[f"{name} (guest view)"] = Browser().json(
                "GET",
                "/api/v1/store/orders/guest/",
                headers={"X-Guest-Order-Token": order["token"]},
            )
    guest = Browser().json(
        "GET",
        "/api/v1/store/cart/",
        headers={"Cookie": f"sessionid={state['carts']['guest']}"},
    )
    return {
        "logins": logins,
        "products": {
            name: product_view(p["slug"])
            for name, p in state["products"].items()
            if name != "doomed" or state.get("doomed", True)
        },
        "orders": orders,
        "guest cart": cart_view(guest),
        "account cart": cart_view(
            browsers["shopper2"].json("GET", "/api/v1/store/cart/")
        ),
    }


def snapshot(state):
    return {"db": inside("facts"), "view": store_view(state)}


def compare_views(before, after):
    """A variant-less product legitimately gains a Default variant."""
    after = copy.deepcopy(after)
    for name, product in before.items():
        if not product["variants"] and name in after:
            after[name]["variants"] = {}
    same(before, after)


def compare(stage, before, after):
    for part in ("orders", "products", "guest cart", "account cart", "logins"):
        with check(f"{stage}: {part}"):
            if part == "products":
                compare_views(before["view"][part], after["view"][part])
            else:
                same(before["view"][part], after["view"][part])
    with check(f"{stage}: database rows"):
        same_rows(before["db"], after["db"])


def wrong_total(taken):
    wrong = copy.deepcopy(taken)
    row = wrong["db"]["tables"]["orders_order"][0]
    row["total_amount"] = str(float(row["total_amount"]) + 1)
    return wrong


def check_states(taken):
    view = taken["view"]
    expected = {
        "superuser": 200,
        "support": 200,
        "inventory": 200,
        "finance": 200,
        "admin": 200,
        "shopper": 200,
        "shopper2": 200,
    }
    same(expected, {name: view["logins"][name] for name in expected})
    for name in ("unverified", "deactivated"):
        assert view["logins"][name] == 401, (name, view["logins"][name])
    paid = {
        name: view["orders"][name]["payment_status"]
        for name in ("paid", "unpaid", "cod", "refunded", "partial", "account")
    }
    same(
        {
            "paid": "captured",
            "unpaid": "pending",
            "cod": "cod_pending",
            "refunded": "refunded",
            "partial": "partially_refunded",
            "account": "captured",
        },
        paid,
    )
    held = taken["db"]["tables"]["products_stockreservation"]
    assert held, "no held reservation in the data"
    assert len(view["guest cart"]["lines"]) == 2, view["guest cart"]
    assert len(view["account cart"]["lines"]) == 1, view["account cart"]


# --- common steps -------------------------------------------------------------


def configure_store():
    with open(STORE / ".env", "a", encoding="utf-8") as handle:
        handle.write(TEST_ENV)
    sh("docker compose up -d worker beat")
    sh("docker compose up -d --wait backend")


def superuser():
    sh(
        "docker compose exec -T -e DJANGO_SUPERUSER_PASSWORD backend python manage.py "
        "createsuperuser --noinput --username owner --email owner@example.com",
        env={"DJANGO_SUPERUSER_PASSWORD": ADMIN_PASSWORD},
    )
    out = sh(
        "docker compose exec -T backend python manage.py enroll_superuser_mfa owner",
        quiet=True,
    ).stdout
    secret = re.search(r"secret: (\S+)", out).group(1)
    return {"username": "owner", "password": ADMIN_PASSWORD, "secret": secret}


def admin_sign_in(username, password, code):
    browser = Browser()
    status, _, _ = browser.request("GET", "/admin/login/")
    assert status == 200, status
    status, raw, url = browser.request(
        "POST",
        "/admin/login/",
        form={
            "username": username,
            "password": password,
            "totp": code,
            "csrfmiddlewaretoken": browser.cookie("csrftoken"),
            "next": "/admin/",
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert status == 200 and url.endswith("/admin/"), (status, url, raw[:300])
    assert browser.cookie("sessionid"), "no session"
    return browser


# --- job A: clean install -----------------------------------------------------


def after_install(secret):
    with check("health"):
        health()
    with check("products API"):
        body = Browser().json("GET", "/api/v1/store/products/")
        assert "results" in body, body
    with check("shipping methods seeded"):
        django(
            "from shipping.models import ShippingMethod; "
            "assert ShippingMethod.objects.count() == 2"
        )
    with check("a job queued in web finishes in the worker"):
        sh(
            "timeout 90 docker compose exec -T backend python manage.py shell -v0 -c '\n"
            "from common.tasks import expire_reservations\n"
            "r = expire_reservations.delay()\n"
            "r.get(timeout=60)\n"
            'assert r.state == "SUCCESS", r.state\'\n'
            "docker compose logs worker | grep -c 'expire_reservations.*succeeded'"
        )
    owner = None
    with check("first admin sign-in with password and code"):
        owner = admin_sign_in("owner", ADMIN_PASSWORD, totp_now(secret))
    return owner


def install():
    with check("clone and run ./scripts/init.sh, creating the admin", needed=True):
        clone(NEW)
        out = interactive(
            "./scripts/init.sh",
            [
                ("press Enter to skip", "owner"),
                ("Email address", "owner@example.com"),
                ("Password:", ADMIN_PASSWORD),
                ("Password (again)", ADMIN_PASSWORD),
            ],
        )
        secret = re.search(r"secret: (\S+)", out).group(1)
    owner = after_install(secret)
    with check("QUICKSTART step 2 as written", needed=True):
        product = admin_add_and_stock(owner, "First")
    with check("QUICKSTART: a product cannot be saved without a variant"):
        try:
            admin_add_and_stock(owner, "Bare", variant=False)
        except AssertionError as error:
            assert "at least one variant" in str(error), error
        else:
            raise AssertionError("it was saved")
    with check("INTEGRATION.md guest order, as written, up to checkout"):
        block = doc_blocks("INTEGRATION.md", "### A guest order", "## How to plug in")[
            0
        ]
        upto = block.split("curl -s -c jar -b jar -X POST $API/store/orders/payment/")[
            0
        ]
        upto = upto.replace('"product_id":1,', f'"product_id":{product},')
        out = sh(f"API={BASE}/api/v1\n{upto}").stdout
        assert "guest_token" in out, out[-600:]
        sh("rm -f jar")
    selftest(
        "install notices a wrong shipping count",
        lambda: django_assert(
            "from shipping.models import ShippingMethod; "
            "assert ShippingMethod.objects.count() == 3"
        ),
    )
    with check("running init.sh again is safe"):
        before = (STORE / ".env").read_bytes()
        count = sh(count_command(), quiet=True).stdout
        sh("./scripts/init.sh < /dev/null")
        assert (STORE / ".env").read_bytes() == before, ".env changed"
        same(count, sh(count_command(), quiet=True).stdout)
        health()
        next_code()
        admin_sign_in("owner", ADMIN_PASSWORD, totp_now(secret))


def count_command():
    return (
        "docker compose exec -T backend python manage.py shell -v0 -c '\n"
        "from django.contrib.auth.models import User\n"
        "from orders.models import Order\n"
        "from products.models import Product\n"
        "from shipping.models import ShippingMethod\n"
        "print([m.objects.count() for m in (User, Order, Product, ShippingMethod)])'"
    )


def django_assert(code):
    run = sh(
        f"docker compose exec -T backend python manage.py shell -v0 -c '{code}'",
        ok=None,
    )
    assert run.returncode == 0, run.stdout[-300:]


def manual():
    with check("INSTALL.md 'Doing it by hand', as written", needed=True):
        clone(NEW)
        blocks = doc_blocks(
            "INSTALL.md", "### Doing it by hand", "### A real deployment"
        )
        assert len(blocks) == 5, f"the section now has {len(blocks)} shell blocks"
        for block in blocks[:3]:
            sh(block)
        accounts = blocks[3].replace("<username>", "owner").splitlines()
        interactive(
            accounts[0],
            [
                ("Username", "owner"),
                ("Email address", "owner@example.com"),
                ("Password:", ADMIN_PASSWORD),
                ("Password (again)", ADMIN_PASSWORD),
            ],
        )
        out = interactive(accounts[1], [])
        secret = re.search(r"secret: (\S+)", out).group(1)
        sh(blocks[4])
    after_install(secret)
    selftest("manual install notices a wrong health status", lambda: expect_health(503))


def expect_health(status):
    got = Browser().request("GET", "/health/")[0]
    assert got == status, f"health answered {got}, expected {status}"


# --- job B: upgrade and rollback ------------------------------------------------


def upgrade():
    backups = {"BACKUP_DIR": str(BACKUPS)}
    with check("install the old release", needed=True):
        clone(OLD)
        sh("./scripts/init.sh < /dev/null")
        configure_store()
    with check("create data on the old release", needed=True):
        state = inside("seed", {"superuser": superuser()})
        before = snapshot(state)
    with check("old data is in the intended states"):
        check_states(before)

    with check("upgrade: backup with the new script, then release.sh", needed=True):
        sh(f"git checkout --quiet --detach {NEW}")
        documented("INSTALL.md", "git fetch --tags && git checkout <version>")
        sh("./scripts/backup.sh", env=backups)
        sh(documented("INSTALL.md", "bash scripts/release.sh"))
        health()
    with check("upgraded, before backfill_variants: snapshot"):
        early = snapshot(state)
        compare("after release.sh", before, early)
    with check("INSTALL.md upgrade step: backfill_variants", needed=True):
        sh(
            documented(
                "INSTALL.md",
                "docker compose exec backend python manage.py backfill_variants",
            )
        )
    with check("upgraded snapshot", needed=True):
        upgraded = snapshot(state)
    compare("upgrade", before, upgraded)
    selftest(
        "upgrade comparison catches a changed order total",
        lambda: same_rows(wrong_total(before)["db"], upgraded["db"]),
    )

    products = state["products"]
    plain = (products["plain"]["id"], None, 1)
    multi = (products["multi"]["id"], products["multi"]["variants"][1], 1)

    with check("upgraded data: flows ran"):
        for name, outcome in inside("new_flows", state).items():
            with check(f"upgraded data: {name}"):
                assert outcome == "ok", outcome
    with check("upgraded data: staff API key reads an old order"):
        secret = inside("api_key")["secret"]
        headers = {"Authorization": f"Api-Key {secret}"}
        old = before["view"]["orders"]["paid"]
        body = Browser().json(
            "GET", f"/api/v1/admin/orders/{old['id']}/", headers=headers
        )
        same(old["total_amount"], body["total_amount"])
    with check("upgraded data: checkout over HTTP"):
        guest_order([plain, multi])

    with check("prepare data for the rollback", needed=True):
        inside("photos", state)
        inside("victims")
    with check("runbook: which accounts reversals reach the catalogue"):
        documented(
            "backend/docs/deploy-runbook.md",
            "going back to `0004` or earlier also reverses catalogue migrations",
        )
        plan = (
            "docker compose run --rm -T backend python manage.py "
            "migrate accounts {} --plan"
        )
        newest = sh(plan.format("0006_totpdevice_failed_attempts")).stdout
        older = sh(plan.format("0004_totpdevice_secret_encrypted")).stdout
        assert "accounts.0007" in newest and "products." not in newest, newest
        assert "products." in older, older
    with check("snapshot before rollback", needed=True):
        ahead = snapshot(state)

    with check(
        "rollback (code only): old release starts on the new schema", needed=True
    ):
        sh(f"git checkout --quiet --detach {OLD}")
        sh("./scripts/release.sh")
        health()
    with check("rolled back: snapshot"):
        compare("rolled back", ahead, snapshot(state))
    with check("rolled back: old release places orders"):
        guest_order([plain, multi])
        single = products["single"]
        guest_order([(single["id"], single["variants"][0], 1)])
    with check("rolled back: operator actions", needed=True):
        old = inside("old_writes", state)
        for name in ("sign-up", "add a product", "delete victim_plain"):
            with check(f"rolled back: {name}"):
                same("ok", old["results"][name])
        for name in DOCUMENTED_REFUSALS:
            with check(f"rolled back: {name} fails, as documented"):
                refused(old["results"][name])
        selftest(
            "a delete that succeeds is not taken for a documented refusal",
            lambda: refused(old["results"]["delete victim_plain"]),
        )
    with check("rolled back: documented alternative (deactivate, take off sale)"):
        same("ok", old["results"]["deactivate or take off sale"])
        slug = state["products"]["doomed"]["slug"]
        status = Browser().request("GET", f"/api/v1/store/products/{slug}/")[0]
        same(404, status)
    with check("rolled back: backend log has no server errors on the store"):
        sh(
            "! docker compose logs backend | grep -E 'Internal Server Error|Traceback' "
            "| head -20 | grep ."
        )
    with check("snapshot before rolling forward", needed=True):
        state["doomed"] = False
        rolled = snapshot(state)

    with check("roll forward, rerun backfill_variants", needed=True):
        sh(f"git checkout --quiet --detach {NEW}")
        sh("bash scripts/release.sh")
        sh("docker compose run --rm -T backend python manage.py backfill_variants")
        health()
    with check("rolled forward: snapshot"):
        forward = snapshot(state)
        compare("rolled forward", rolled, forward)
        selftest(
            "roll-forward comparison catches a changed login result",
            lambda: same(
                {**rolled["view"]["logins"], "deactivated": 200},
                forward["view"]["logins"],
            ),
        )
    with check("rolled forward: product added while rolled back is sellable"):
        view = product_view("rollback-product")
        same(["111.00", 5], [view["price"], view["stock"]])
        body = Browser().json("GET", "/api/v1/store/products/rollback-product/")
        guest_order([(body["id"], body["variants"][0]["id"], 1)])
    after_rollback(old)


DOCUMENTED_REFUSALS = (
    "delete victim_pending",
    "delete victim_key",
    "delete victim_revoked",
    "delete victim_pref",
    "delete a product that has a photo",
)


def refused(outcome):
    assert outcome.startswith("IntegrityError"), f"expected a refusal, got {outcome}"


def mail_count(address):
    run = sh("docker compose logs --no-color backend worker", quiet=True)
    return run.stdout.count(f"To: {address}")


def after_rollback(old):
    """deploy-runbook "After rolling forward from it", then the deletes."""
    runbook = "backend/docs/deploy-runbook.md"
    link, address = old["link"], "rollback_signup@example.com"
    with check("after rolling forward: the sign-up cannot verify yet"):
        status = Browser().request("POST", "/api/v1/account/verify-email/", body=link)[
            0
        ]
        same(400, status)
    with check("after rolling forward: the documented command", needed=True):
        documented(runbook, "Review the accounts deactivated and the staff API keys")
        (command,) = doc_blocks(
            runbook, "### After rolling forward from it", "## Secret rotation"
        )
        before = inside("pending")["pending"]
        sh(command)
        sh(command)
        after = inside("pending")["pending"]
        same(sorted([*before, "rollback_signup"]), after)
    with check("after rolling forward: a new verification email can be asked for"):
        documented(runbook, "POST /api/v1/account/resend-verification/")
        sent = mail_count(address)
        Browser().json(
            "POST",
            "/api/v1/account/resend-verification/",
            body={"email": address},
        )
        deadline = time.time() + 60
        while mail_count(address) == sent:
            assert time.time() < deadline, "no email was sent"
            time.sleep(2)
    with check("after rolling forward: the link already sent works"):
        Browser().json("POST", "/api/v1/account/verify-email/", body=link)
        same(200, login("rollback_signup", old["password"])[0])
    with check("after rolling forward: a deactivated account stays out"):
        same(401, login("rollback_off", old["password"])[0])
    with check("after rolling forward: the deletes now work"):
        for name, outcome in inside("forward_deletes", old).items():
            with check(f"after rolling forward: {name}"):
                same("ok", outcome)


# --- job C: backup and restore --------------------------------------------------


def drill(directory, ok=(0,)):
    return sh("./scripts/restore-drill.sh", env={"BACKUP_DIR": str(directory)}, ok=ok)


def runbook_block(containing):
    blocks = doc_blocks(
        "backend/docs/runbook-incident-recovery.md", "### 3a.", "### 3b."
    )
    (block,) = [b for b in blocks if containing in b]
    return block


def runbook_restore_command(stamp):
    block = runbook_block("pg_restore")
    block = block.replace("/abs/backups", str(BACKUPS))
    return block.replace("cartwright-<stamp>.dump", f"cartwright-{stamp}.dump")


def table_counts(taken):
    return {
        table: n
        for table, n in taken["db"]["counts"].items()
        if not table.startswith(CHURN_TABLES)
    }


def recovery():
    backups = {"BACKUP_DIR": str(BACKUPS)}
    with check("install the new release", needed=True):
        clone(NEW)
        sh("./scripts/init.sh < /dev/null")
        configure_store()
    with check("create data", needed=True):
        state = inside("seed", {"superuser": superuser()})
        inside("photos", state)
        outcomes = inside("new_flows", state)
        assert set(outcomes.values()) == {"ok"}, outcomes
        inside("api_key")
        guest_order([(state["products"]["plain"]["id"], None, 1)])
        before = snapshot(state)

    with check("backup.sh as documented", needed=True):
        sh('BACKUP_DIR="$BACKUP_DIR" ./scripts/backup.sh', env=backups)
        (dump,) = BACKUPS.glob("cartwright-*.dump")
        stamp = dump.name.removeprefix("cartwright-").removesuffix(".dump")
    with check("restore-drill.sh passes"):
        assert "Backup drill PASSED" in drill(BACKUPS).stdout

    size = dump.stat().st_size
    for label, keep in (
        ("half", size // 2),
        ("all but the last 100 bytes", size - 100),
    ):
        with check(f"truncated dump ({label}) is refused"):
            copies = TEMP / f"truncated-{keep}"
            shutil.copytree(BACKUPS, copies)
            copies.chmod(0o700)
            os.truncate(copies / dump.name, keep)
            run = drill(copies, ok=None)
            assert run.returncode != 0 and "PASSED" not in run.stdout, "accepted"
    with check("pg_restore itself refuses a truncated dump"):
        cut = TEMP / "cut.dump"
        shutil.copy(dump, cut)
        os.truncate(cut, size // 2)
        cut.chmod(0o644)
        run = sh(
            f'docker compose run --rm -T -v "{cut}:/cut.dump:ro" backend '
            "pg_restore -f /dev/null /cut.dump",
            ok=None,
        )
        assert run.returncode != 0, "pg_restore accepted a truncated dump"

    with check("lose the database", needed=True):
        sh("docker compose stop backend worker beat")
        sh(
            "docker compose exec -T db psql -U cartwright -d postgres -v ON_ERROR_STOP=1 "
            "-c 'DROP DATABASE cartwright_store WITH (FORCE)'"
        )
    with check("step 3 cannot run before the empty database exists"):
        run = sh(runbook_restore_command(stamp), ok=None)
        assert run.returncode != 0 and "does not exist" in run.stdout, run.returncode
    create = runbook_block("createdb -U")
    with check("runbook 3a: create the empty database", needed=True):
        sh(create)
    with check("runbook 3a: creating it twice reports already exists"):
        run = sh(create, ok=None)
        assert run.returncode != 0 and "already exists" in run.stdout, run.stdout[-300:]
    restored = {}
    with check("incident runbook 3a step 3", needed=True):
        out = sh(runbook_restore_command(stamp)).stdout
        restored["db"] = re.search(r"restored_\d{14}", out).group(0)
    with check("incident runbook 3a steps 4 and 5", needed=True):
        with open(STORE / ".env", "a", encoding="utf-8") as handle:
            handle.write(f"\nPOSTGRES_DB={restored['db']}\n")
        sh("bash scripts/release.sh")
        sh("docker compose exec -T backend python manage.py check")
        health()
    with check("restored snapshot", needed=True):
        after = snapshot(state)
    compare("restore", before, after)
    with check("restore: row counts of every table"):
        same(table_counts(before), table_counts(after))
    selftest(
        "restore comparison catches one missing row",
        lambda: same(
            {
                **table_counts(before),
                "orders_order": before["db"]["counts"]["orders_order"] + 1,
            },
            table_counts(after),
        ),
    )
    with check("app works after the restore: order and admin sign-in"):
        guest_order([(state["products"]["plain"]["id"], None, 1)])
        owner = state["superuser"]
        next_code()
        admin_sign_in(owner["username"], owner["password"], totp_now(owner["secret"]))


if __name__ == "__main__":
    job = {
        "install": install,
        "manual": manual,
        "upgrade": upgrade,
        "recovery": recovery,
    }
    try:
        job[sys.argv[1]]()
    except Abort as stop:
        print(f"stopped: nothing after '{stop}' could run")
    except Exception as error:
        traceback.print_exc()
        results.append(("FAIL", "gate script error", str(error)[:600]))
    sys.exit(finish())
