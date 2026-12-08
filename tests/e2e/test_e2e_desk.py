"""End-to-end flows of the desk in a real browser (Chromium via Playwright), against a seeded copy of the app.

Each test is self-sufficient: it creates the deliveries or incidents it needs on the shared session server.
No sleeps: every wait is a Playwright auto-wait or an `expect` assertion. See conftest.py for the server.
"""
import re

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import expect  # noqa: E402

pytestmark = pytest.mark.e2e

DIAGNOSIS_TIMEOUT_MS = 30_000  # the incident page refreshes every 2 s until the background job saves


def csrf_of(page) -> str:
    return page.locator("input[name=csrf]").first.input_value()


def expect_verdict(page) -> None:
    """Wait through the 'Diagnosing' meta refresh until the saved verdict and its evidence are shown."""
    expect(page.locator("#verdict-h")).to_be_visible(timeout=DIAGNOSIS_TIMEOUT_MS)
    expect(page.locator("#verdict-h")).not_to_be_empty()
    expect(page.locator(".verdict .tc")).to_contain_text("offline")
    expect(page.locator(".evidence li").first).to_be_visible()


def new_pasted_incident(page, pasted: str, message: str = "") -> int:
    page.goto("/incidents")
    form = page.locator("form[action='/incidents']")
    if message:
        form.locator("textarea[name=customer_message]").fill(message)
    form.locator("textarea[name=pasted_text]").fill(pasted)
    expect(form.locator("select[name=engine]")).to_have_value("offline")
    form.get_by_role("button", name="Diagnose").click()
    page.wait_for_url(re.compile(r"/incidents/\d+$"))
    return int(page.url.rsplit("/", 1)[1])


def no_sideways_scroll(page) -> int:
    return page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")


# 1 -----------------------------------------------------------------------------------------------------
def test_deliveries_list_and_filters(page):
    page.goto("/deliveries")
    expect(page.get_by_role("heading", name="Deliveries", level=1)).to_be_visible()
    rows = page.locator("table.deliveries tbody tr")
    expect(rows.first).to_be_visible()
    total = rows.count()
    assert total >= 20  # the seed: healthy traffic twice plus one delivery (or burst) per fault

    page.get_by_label("Provider").select_option("stripe")
    page.wait_for_url(re.compile(r"provider=stripe"))
    expect(page.locator("form.filters .count")).to_be_visible()
    providers = page.locator("table.deliveries tbody td[data-label=Provider]").all_inner_texts()
    assert providers and set(p.strip() for p in providers) == {"stripe"}
    assert len(providers) < total

    page.get_by_label("Only problems").check()
    page.wait_for_url(re.compile(r"failed=1"))
    expect(page.get_by_label("Only problems")).to_be_checked()
    expect(page.get_by_label("Provider")).to_have_value("stripe")
    problem_rows = page.locator("table.deliveries tbody tr")
    expect(problem_rows.first).to_be_visible()
    # every row shown is a problem: non-2xx, a duplicate, or a failed job
    for row in problem_rows.all():
        code = int(row.locator("td.lead a.code").inner_text())
        result = row.locator("td[data-label=Result]").inner_text()
        assert code >= 400 or "duplicate" in result or "job failed" in result or "job dead" in result, result

    # GitHub has only healthy traffic in the seed: the filtered-empty state, with a way back
    page.get_by_label("Provider").select_option("github")
    page.wait_for_url(re.compile(r"provider=github"))
    empty = page.locator("#empty-filtered")
    expect(empty).to_be_visible()
    expect(empty).to_contain_text("No deliveries match")
    expect(empty).to_contain_text("github")
    expect(page.locator("table.deliveries")).to_have_count(0)
    empty.get_by_role("link", name="Clear filters").click()
    page.wait_for_url(re.compile(r"/deliveries$"))
    expect(page.locator("table.deliveries tbody tr")).to_have_count(total)


# 2 -----------------------------------------------------------------------------------------------------
def test_failed_delivery_to_diagnosis(page):
    page.goto("/deliveries?failed=1")
    # a signature failure we answered with a 4xx
    page.locator("tr.s-warn:has(.tag.bad) td.lead a").first.click()
    page.wait_for_url(re.compile(r"/deliveries/\d+$"))
    delivery_id = int(page.url.rsplit("/", 1)[1])
    expect(page.get_by_role("heading", level=1)).to_contain_text("POST")
    facts = page.locator("dl.facts")
    expect(facts.get_by_text("Signature", exact=True)).to_be_visible()
    expect(facts.get_by_text("Event id", exact=True)).to_be_visible()
    expect(facts.get_by_text("Our response", exact=True)).to_be_visible()
    expect(facts.locator(".tag.bad")).to_be_visible()
    expect(page.get_by_role("heading", name="Headers")).to_be_visible()

    form = page.locator("form.diagnose")
    form.get_by_label("Engine").select_option("offline")
    form.get_by_role("button", name="Diagnose this delivery").click()
    page.wait_for_url(re.compile(r"/incidents/\d+$"))
    expect_verdict(page)
    expect(page.locator(".verdict .tc")).to_contain_text(f"delivery {delivery_id}")
    expect(page.locator("ol.trail li").first).to_be_visible()
    expect(page.locator("#reply")).not_to_be_empty()

    # the delivery now links to its new incident
    incident_id = page.url.rsplit("/", 1)[1]
    page.goto(f"/deliveries/{delivery_id}")
    expect(page.get_by_role("link", name=f"Incident {incident_id}")).to_be_visible()


# 3 -----------------------------------------------------------------------------------------------------
def test_incident_from_pasted_error(page):
    incident_id = new_pasted_incident(page, 'GET /demo-api/v1/orders -> HTTP 401\n{"error": "token_expired"}',
                                      "Since this morning all our calls to /v1/orders fail.")
    expect_verdict(page)
    expect(page.locator("#verdict-h")).to_contain_text(re.compile("token", re.I))
    expect(page.locator(".verdict .tc")).to_contain_text("pasted error")
    expect(page.locator("aside")).to_contain_text("token_expired")
    page.goto("/incidents")
    row = page.locator("table.incidents tbody tr").filter(
        has=page.get_by_role("link", name=str(incident_id), exact=True))
    expect(row).to_contain_text("pasted error")
    expect(row).to_contain_text("diagnosed")


# 4 -----------------------------------------------------------------------------------------------------
def test_reviewer_login_and_approve(page, new_context, reviewer_password):
    incident_id = new_pasted_incident(page, 'Stripe webhook 400 {"error": "No signatures found matching the '
                                            'expected signature for payload"}')
    expect_verdict(page)
    url = f"/incidents/{incident_id}"

    # logged out: the button is disabled and the server refuses a hand-made POST with a valid token
    approve = page.get_by_role("button", name="Approve and mark sent")
    expect(approve).to_be_disabled()
    expect(page.locator("#reply-help")).to_contain_text("Log in")
    response = page.request.post(url + "/approve", form={"csrf": csrf_of(page), "reply": "Hello"}, max_redirects=0)
    assert response.status == 303 and response.headers["location"] == "/login"
    page.goto(url)
    expect(page.locator(".verdict .tc")).to_contain_text("diagnosed")

    # wrong password: an alert, still logged out
    page.goto("/login")
    page.get_by_label("Password").fill("not-the-password")
    page.get_by_role("button", name="Log in").click()
    alert = page.get_by_role("alert")
    expect(alert).to_contain_text("Wrong password")
    expect(page.get_by_label("Password")).to_have_attribute("aria-invalid", "true")
    expect(page.get_by_role("link", name="Reviewer login")).to_be_visible()

    # right password (generated for this run in conftest.py)
    page.get_by_label("Password").fill(reviewer_password)
    page.get_by_role("button", name="Log in").click()
    page.wait_for_url(re.compile(r"/incidents$"))
    expect(page.get_by_role("status")).to_contain_text("Logged in as reviewer")
    expect(page.get_by_role("button", name="Log out")).to_be_visible()

    page.goto(url)
    page.locator("#reply").fill("Hi, your webhook signing secret was rotated. Update it and we will replay.")
    approve = page.get_by_role("button", name="Approve and mark sent")
    expect(approve).to_be_enabled()
    approve.click()
    page.wait_for_url(re.compile(rf"/incidents/{incident_id}$"))
    expect(page.get_by_role("status")).to_contain_text("Marked as sent")
    expect(page.locator("p.sent")).to_contain_text("marked sent")
    expect(page.locator("blockquote")).to_contain_text("signing secret was rotated")
    expect(page.locator(".verdict .tc")).to_contain_text("approved, marked sent")
    expect(page.get_by_role("button", name="Approve and mark sent")).to_have_count(0)

    # another, logged-out visitor sees the sent state and no approve form
    other = new_context().new_page()
    other.goto(url)
    expect(other.locator("p.sent")).to_be_visible()
    expect(other.get_by_role("button", name="Approve and mark sent")).to_have_count(0)


# 5 -----------------------------------------------------------------------------------------------------
def test_break_it_adds_a_delivery(page):
    page.goto("/deliveries")
    newest_before = int(page.locator("table.deliveries tbody tr td.dup[data-label=Delivery] a").first.inner_text())
    page.goto("/break-it")
    page.get_by_role("button", name=re.compile(r"^wrong secret")).click()
    page.wait_for_url(re.compile(r"/deliveries/\d+$"))
    delivery_id = int(page.url.rsplit("/", 1)[1])
    assert delivery_id > newest_before
    expect(page.get_by_role("status")).to_contain_text("Injected")
    expect(page.locator("dl.facts .tag.bad")).to_contain_text("mismatch")

    page.get_by_role("navigation", name="Main").get_by_role("link", name="Deliveries").click()
    first = page.locator("table.deliveries tbody tr").first
    expect(first.locator("td.dup[data-label=Delivery] a")).to_have_text(str(delivery_id))
    expect(first).to_contain_text("signature")


# 6 -----------------------------------------------------------------------------------------------------
def test_try_it_paste_and_benchmark(page):
    page.goto("/try")
    # live Claude is off for this server: only the offline button exists
    expect(page.get_by_role("button", name=re.compile("Claude"))).to_have_count(0)
    page.get_by_role("link", name="Stripe signature error").click()
    expect(page.locator("#paste")).to_have_value(re.compile("No signatures found"))
    page.get_by_role("button", name="Diagnose with offline rules").click()
    result = page.locator("#result")
    expect(result.locator(".verdict")).to_be_visible()
    expect(result.locator(".kicker.by")).to_have_text("Offline rules engine")
    expect(result.locator(".verdict-title")).not_to_be_empty()
    expect(result.locator(".evidence li").first).to_be_visible()
    expect(result).to_contain_text("What was diagnosed (masked)")

    page.goto("/try")
    case_select = page.locator("#case")
    second = case_select.locator("option").nth(1).get_attribute("value")
    case_select.select_option(second)
    page.get_by_role("button", name="Show recorded diagnosis").click()
    page.wait_for_url(re.compile(r"case="))
    result = page.locator("#result")
    expect(result.get_by_role("heading", name=f"Benchmark incident {second}")).to_be_visible()
    expect(result.locator(".kicker.by")).to_have_text("Claude (recorded run 1)")
    expect(result.locator("dl.facts")).to_contain_text("Correct answer (label)")
    expect(result.locator(".verdict-title")).not_to_be_empty()


# 7 -----------------------------------------------------------------------------------------------------
def test_metrics_and_audit(page):
    # actions of its own, so this test does not depend on the order of the others
    page.goto("/break-it")
    page.get_by_role("button", name=re.compile(r"^token expired")).click()
    page.wait_for_url(re.compile(r"/deliveries/\d+$"))
    delivery_id = page.url.rsplit("/", 1)[1]
    incident_id = new_pasted_incident(page, "HTTP 403 missing scope orders:read")
    expect_verdict(page)
    page.goto("/try?sample=GitHub%20403")
    page.get_by_role("button", name="Diagnose with offline rules").click()
    expect(page.locator("#result .verdict")).to_be_visible()

    page.goto("/metrics")
    expect(page.get_by_role("heading", name="Metrics", level=1)).to_be_visible()
    expect(page.locator("dl.facts")).to_contain_text("Deliveries")
    expect(page.locator("ul.bars li").first).to_be_visible()
    expect(page.get_by_role("heading", name="Root causes found")).to_be_visible()

    page.goto("/audit")
    expect(page.get_by_role("heading", name="Audit log", level=1)).to_be_visible()
    actions = set(t.strip() for t in page.locator("td[data-label=Action]").all_inner_texts())
    for expected in ("fault_injected", "incident_created", "diagnosis_saved", "try_paste", "tool:get_delivery"):
        assert expected in actions, f"{expected} missing from the audit log: {sorted(actions)}"
    assert not any(a.startswith("model_call") or a == "try_live" for a in actions), actions
    expect(page.locator("td[data-label=Input]").get_by_role("link", name=f"delivery {delivery_id}").first
           ).to_be_visible()
    expect(page.locator("td[data-label=Input]").get_by_role("link", name=f"incident {incident_id}").first
           ).to_be_visible()


# 8 -----------------------------------------------------------------------------------------------------
def test_accessibility_smoke(page):
    page.goto("/deliveries")
    page.keyboard.press("Tab")
    skip = page.get_by_role("link", name="Skip to content")
    expect(skip).to_be_focused()
    assert page.evaluate("document.activeElement.getBoundingClientRect().top") >= 0  # moved into view
    page.keyboard.press("Enter")
    expect(page.locator("main#main")).to_be_focused()

    # tab through the bar from the top: every focused control shows a visible focus indicator
    page.goto("/deliveries")
    seen = []
    for _ in range(12):
        page.keyboard.press("Tab")
        info = page.evaluate("""() => {
            const el = document.activeElement, cs = getComputedStyle(el);
            return {text: (el.innerText || el.getAttribute('aria-label') || el.tagName).trim(),
                    inBar: !!el.closest('header.bar'), outline: cs.outlineStyle,
                    width: parseFloat(cs.outlineWidth), shadow: cs.boxShadow};
        }""")
        if not info["inBar"] and info["text"] != "Skip to content":
            break
        seen.append(info["text"])
        assert (info["outline"] != "none" and info["width"] > 0) or info["shadow"] != "none", info
    for label in ("Try it", "Deliveries", "Incidents", "Break it", "Metrics", "Audit log", "Reviewer login"):
        assert label in seen, seen
    expect(page.locator("nav[aria-label=Main] a[aria-current=page]")).to_have_text("Deliveries")

    # an unlabelled form control would be invisible to screen readers
    for url in ("/deliveries", "/incidents", "/try", "/login"):
        page.goto(url)
        unlabelled = page.evaluate("""() => [...document.querySelectorAll('input:not([type=hidden]), select, textarea')]
            .filter(el => !(el.labels && el.labels.length) && !el.getAttribute('aria-label')).map(el => el.name)""")
        assert unlabelled == [], f"{url}: {unlabelled}"
    # axe-core is not installed in this repo, and the suite downloads nothing: no axe scan here


# 9 -----------------------------------------------------------------------------------------------------
def test_phone_layout_has_no_sideways_scroll(new_context, base_url):
    phone = new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
    page = phone.new_page()
    page.goto("/incidents")
    incident = page.locator("table.incidents tbody tr.s-signal td.lead a").first.get_attribute("href")
    for url in ("/deliveries", incident):
        page.goto(url)
        expect(page.locator("main h1").first).to_be_visible()
        assert no_sideways_scroll(page) <= 0, f"{url} scrolls sideways at 390x844"
    page.goto("/try?sample=Stripe%20signature%20error")
    page.get_by_role("button", name="Diagnose with offline rules").click()
    expect(page.locator("#result .verdict")).to_be_visible()
    assert no_sideways_scroll(page) <= 0, "/try with a result scrolls sideways at 390x844"


# 10 ----------------------------------------------------------------------------------------------------
def test_csrf_required_on_posts(page):
    page.goto("/incidents")  # gets the session cookie and its token
    token = csrf_of(page)
    form = {"pasted_text": "HTTP 401 token_expired", "engine": "offline"}

    missing = page.request.post("/incidents", form=form, max_redirects=0)
    assert missing.status == 403
    wrong = page.request.post("/incidents", form={**form, "csrf": "not-the-token"}, max_redirects=0)
    assert wrong.status == 403
    no_token_fault = page.request.post("/break-it/wrong_secret", form={}, max_redirects=0)
    assert no_token_fault.status == 403
    no_token_login = page.request.post("/login", form={"password": "x"}, max_redirects=0)
    assert no_token_login.status == 403
    # a browser asking for a page gets the HTML error page
    page.goto("/incidents")
    page.evaluate("""() => { const f = document.querySelector("form[action='/incidents']");
                             f.querySelector("input[name=csrf]").remove();
                             f.querySelector("textarea[name=pasted_text]").value = "HTTP 500"; f.submit(); }""")
    expect(page.get_by_role("heading", name="Not allowed")).to_be_visible()
    expect(page.locator("main")).to_contain_text("Form expired")

    # control: the same POST with the session's token is accepted
    ok = page.request.post("/incidents", form={**form, "csrf": token}, max_redirects=0)
    assert ok.status == 303 and re.fullmatch(r"/incidents/\d+", ok.headers["location"])


# 11 ----------------------------------------------------------------------------------------------------
def test_strict_csp_breaks_nothing(page):
    """Every page is served with a CSP that allows no inline script or style; the browser must report no
    violation while the pages load, the meters get their width and a form is submitted."""
    violations = []
    page.on("console", lambda m: violations.append(m.text) if "Content Security Policy" in m.text else None)
    for url in ("/deliveries", "/deliveries?failed=1", "/incidents", "/break-it", "/metrics", "/audit", "/login",
                "/try"):
        response = page.goto(url)
        csp = response.headers["content-security-policy"]
        assert "script-src 'self'" in csp and "unsafe-inline" not in csp
        assert response.headers["x-content-type-options"] == "nosniff"
    page.goto("/metrics")
    expect(page.locator(".meter").first).to_be_visible()
    assert page.request.get("/static/desk.js").ok
    assert page.evaluate("getComputedStyle(document.querySelector('.meter')).getPropertyValue('--w').trim()")
    page.goto("/incidents")
    form = page.locator("form[action='/incidents']")
    form.locator("textarea[name=pasted_text]").fill("HTTP 401 token_expired")
    form.get_by_role("button", name="Diagnose").click()
    page.wait_for_url(re.compile(r"/incidents/\d+$"))
    assert violations == []
