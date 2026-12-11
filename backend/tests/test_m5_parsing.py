"""Phase 3 M5: parser reliability. Work arrangement from the listing's own words (remote on set days is hybrid,
a stated choice stays unknown), and what re-reading a listing does to decisions already stored."""

import pytest

from app.domain import job_parsing as jp
from app.domain import matching
from app.integrations.sources import providers
from app.integrations.sources.base import FetchResult
from tests.helpers import job
from tests.test_workflows import _onboard

V = "/api/v1"


# ── Remote work on set days ──────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("location", "text"),
    [
        (None, "WFH Fridays."),
        (None, "WFH allowed on Fridays."),
        (None, "Remote Fridays, office Mon-Thu."),
        ("Bengaluru", "This role is in office; work from home on Fridays."),
        (None, "Fridays are WFH; the rest of the week is in our Pune office."),
        (None, "Work from home on Mondays and Fridays."),
        (None, "Remote on Fridays, office-based otherwise."),
    ],
)
def test_remote_on_set_weekdays_is_hybrid(location, text):
    w = jp.work_arrangement(location, text)
    assert w.mode == "hybrid" and w.evidence and w.note is None


@pytest.mark.parametrize(
    "text",
    ["Remote, Monday to Friday.", "Remote work Monday-Friday, 9 to 5.", "Fully remote, Monday through Friday."],
)
def test_a_full_working_week_stays_remote(text):
    assert jp.work_arrangement(None, text).mode == "remote"


# ── Hybrid and remote wording ────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("location", "text", "mode"),
    [
        (None, "Hybrid remote role.", "hybrid"),
        (None, "This is a hybrid-remote position.", "hybrid"),
        ("Remote (Hybrid)", "", "hybrid"),
        (None, "Remote (Hybrid).", "hybrid"),
        (None, "This role is fully remote, with optional office days.", "remote"),
        (None, "Fully remote, with optional office days.", "remote"),
        (None, "This is an office-based role in Pune.", "onsite"),
        (None, "WFH occasionally; this role is on-site.", "onsite"),
        (None, "This role is on-site with occasional remote days.", "onsite"),
        (None, "We're a remote-first company. This role is based in our Bengaluru office.", "onsite"),
        (None, "Remote-first company.", "remote"),  # nothing describes the role itself
        ("Remote - India", "Remote within India only.", "remote"),
        (None, "Remote troubleshooting of customer devices.", None),  # not where the role is done
        (None, "Great team and benefits.", None),
    ],
)
def test_work_arrangement_wording(location, text, mode):
    assert jp.work_arrangement(location, text).mode == mode


@pytest.mark.parametrize(
    ("text", "stated"),
    [
        ("This is a hybrid role. Fully remote candidates welcome.", "remote, hybrid"),
        ("Remote or hybrid.", "remote, hybrid"),
        ("Hybrid in London or fully remote within the UK.", "remote, hybrid"),
    ],
)
def test_a_choice_of_arrangements_stays_unknown_with_the_reason(text, stated):
    w = jp.work_arrangement(None, text)
    assert w.mode is None and w.note == f"The listing states more than one arrangement ({stated})."
    assert w.evidence and w.evidence.strip("“”") in text


def test_remote_wording_never_implies_where_the_candidate_may_live():
    # A region is informational and only read for remote roles; remote wording alone names none.
    assert jp.work_arrangement("Remote", "Fully remote team.").region is None
    assert jp.work_arrangement("Remote - India", "").region == "India"
    assert jp.work_arrangement("Bengaluru", "Hybrid, India.").region is None


def test_listing_evidence_explains_an_unclear_work_mode():
    n = job("1", "Engineer", "Remote or hybrid. Requirements: Python")
    assert n.work_mode is None
    assert (
        n.field_evidence["work_mode"]
        == "The listing states more than one arrangement (remote, hybrid). “Remote or hybrid”"
    )
    assert job("2", "Engineer", "WFH Fridays. Requirements: Python").field_evidence["work_mode"] == "“WFH Fridays”"


# ── Re-reading a listing never rewrites a decision the user acted on ─────────────────────────────
def test_reparsed_work_mode_marks_saved_decisions_outdated_and_never_recomputes_them(user_api, monkeypatch):
    class Board:
        provider = "greenhouse"
        old_parser = True

        def fetch(self, identifier):
            # The first sync stands in for the previous parser, which read "WFH Fridays" as remote.
            kw = {"work_mode": "remote"} if self.old_parser else {}
            jobs = [
                job("1", "Backend Engineer", "WFH Fridays. Requirements: Python", **kw),
                job("2", "Data Engineer", "WFH Fridays. Requirements: SQL", **kw),
            ]
            return FetchResult("Acme Payments", jobs, raw_count=2)

    board = Board()
    monkeypatch.setitem(providers.ADAPTERS, "greenhouse", board)
    _onboard(user_api)
    src = user_api.post(f"{V}/job-sources", json={"provider": "greenhouse", "identifier": "acme"}).json()
    ids = {i["title"]: i["id"] for i in user_api.get(f"{V}/jobs").json()["items"]}
    saved, other = ids["Backend Engineer"], ids["Data Engineer"]
    user_api.put(f"{V}/jobs/{saved}/state", json={"state": "saved"})
    before = user_api.get(f"{V}/jobs/{saved}").json()
    other_before = user_api.get(f"{V}/jobs/{other}").json()["eligibility_detail"]
    assert before["work_mode"] == "remote" and before["eligibility_detail"]["inputs"]["engine"] == "2026.11.6"

    board.old_parser = False
    assert user_api.post(f"{V}/job-sources/{src['id']}/sync").status_code == 200
    kept = user_api.get(f"{V}/jobs/{saved}").json()
    assert kept["work_mode"] == "hybrid"  # the listing's facts are refreshed …
    assert kept["eligibility_detail"] == before["eligibility_detail"]  # … but the stored decision is not
    assert kept["eligibility_outdated_reasons"] == ["listing"]
    refreshed = user_api.get(f"{V}/jobs/{other}").json()
    assert refreshed["eligibility_detail"]["evaluated_at"] != other_before["evaluated_at"]
    assert not refreshed["eligibility_outdated"]
    # Only the user's explicit re-evaluation replaces it.
    fresh = user_api.post(f"{V}/jobs/{saved}/reevaluate").json()
    assert fresh["eligibility_outdated"] is False and fresh["eligibility_detail"] != before["eligibility_detail"]


def test_engine_version_records_the_m5_rules():
    assert matching.SCORING_VERSION == "2026.11.6"


# ── Base pay, its currency and its period ────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # A bonus, allowance or relocation figure is never the salary, wherever it appears.
        ("Salary: 50,000 per month. Bonus ₹2 lakh per year.", (50_000, 50_000, None, "month")),
        ("Joining bonus of ₹50,000. Salary ₹6-9 LPA.", (600_000, 900_000, "INR", "year")),
        ("Annual allowance of ₹25,000 for learning. CTC ₹12 LPA.", (1_200_000, 1_200_000, "INR", "year")),
        ("Base salary $120,000-$150,000 plus a $10,000 signing bonus.", (120_000, 150_000, "$", None)),
        ("Stipend ₹15,000/month plus ₹5,000 monthly travel allowance.", (15_000, 15_000, "INR", "month")),
        ("Relocation assistance of $5,000. Compensation: $90k-$110k USD per year.", (90_000, 110_000, "USD", "year")),
        ("Salary ₹8 LPA plus bonus.", (800_000, 800_000, "INR", "year")),
        ("Salary ₹8 LPA including variable pay.", (800_000, 800_000, "INR", "year")),
        ("Salary: ₹40,000 per month, with health insurance cover of ₹5 lakh.", (40_000, 40_000, "INR", "month")),
        # The period stated with the payment wording after the figure.
        ("CTC of ₹6,00,000 - ₹9,00,000, paid per annum.", (600_000, 900_000, "INR", "year")),
        ("CTC ₹50,000 payable monthly.", (50_000, 50_000, "INR", "month")),
        ("The CTC for this role, which is paid per annum, is ₹12,00,000.", (1_200_000, 1_200_000, "INR", "year")),
        ("Salary INR 8,00,000 p.a.", (800_000, 800_000, "INR", "year")),
        ("Rs. 4.5 LPA", (450_000, 450_000, "INR", "year")),
        # Never assumed: no period, an ambiguous "$", a foreign currency, hourly pay.
        ("Pay: USD 90k-120k", (90_000, 120_000, "USD", None)),
        ("$4,000 monthly", (4_000, 4_000, "$", "month")),
        ("€60,000 - €70,000 per year", (60_000, 70_000, "EUR", "year")),
        ("$45 per hour", (45, 45, "$", "hour")),
        ("Stipend 25000/month", (25_000, 25_000, None, "month")),
    ],
)
def test_base_pay_with_its_own_currency_and_period(text, expected):
    s = jp.parse_salary_text(text)
    assert (s.minimum, s.maximum, s.currency, s.period) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Joining bonus of ₹50,000.",
        "Annual learning allowance of ₹25,000.",
        "A $10,000 signing bonus.",
        "Relocation support up to $5,000.",
        "Earn up to ₹50,000 in incentives per month.",
        "ESOPs worth ₹10 lakh.",
        "Great culture and benefits.",
    ],
)
def test_a_listing_with_only_non_base_pay_states_no_salary(text):
    assert jp.parse_salary_text(text).minimum is None


def test_several_base_figures_are_all_kept_in_order():
    found = jp.find_salaries("₹30,000-40,000 per month during probation, then ₹6-9 LPA.")
    assert [(s.minimum, s.period) for s in found] == [(30_000, "month"), (600_000, "year")]


def test_a_bonus_is_never_compared_with_structured_pay():
    from app.domain.eligibility import salary_conflict
    from app.domain.salary_policy import SalaryFacts

    verified = SalaryFacts(False, "verified", 1_000_000, 1_200_000, "INR", "year")
    # Before M5 the annual allowance was read as pay and reported as conflicting with the employer's range.
    assert salary_conflict(verified, "Annual allowance of ₹25,000 for books.") is None
    assert salary_conflict(verified, "Joining bonus ₹2 lakh per year. CTC ₹10-12 LPA.") is None
    assert salary_conflict(verified, "CTC ₹4 LPA.") is not None  # a real conflict is still reported


def test_the_8_lpa_policy_is_unchanged():
    from app.domain.salary_policy import DEFAULT_MIN_CTC_LPA

    assert DEFAULT_MIN_CTC_LPA == 8.0


def test_reparsed_pay_marks_an_applied_decision_outdated_and_never_recomputes_it(user_api, monkeypatch):
    text = "Joining bonus of ₹50,000. Salary ₹6-9 LPA. Requirements: Python"

    class Board:
        provider = "greenhouse"
        old_parser = True

        def fetch(self, identifier):
            # The previous parser took the joining bonus as the salary.
            kw = {"salary_min": 50_000.0, "salary_max": 50_000.0, "salary_currency": "INR"} if self.old_parser else {}
            n = job("1", "Backend Engineer", text, **kw)
            if self.old_parser:
                n.salary_disclosure, n.salary_text = "advertised", "₹50,000"
            return FetchResult("Acme Payments", [n], raw_count=1)

    board = Board()
    monkeypatch.setitem(providers.ADAPTERS, "greenhouse", board)
    _onboard(user_api)
    src = user_api.post(f"{V}/job-sources", json={"provider": "greenhouse", "identifier": "acme"}).json()
    job_id = user_api.get(f"{V}/jobs").json()["items"][0]["id"]
    assert user_api.post(f"{V}/applications", json={"job_id": job_id}).status_code == 201
    before = user_api.get(f"{V}/jobs/{job_id}").json()

    board.old_parser = False
    assert user_api.post(f"{V}/job-sources/{src['id']}/sync").status_code == 200
    after = user_api.get(f"{V}/jobs/{job_id}").json()
    assert (after["salary_min"], after["salary_max"], after["salary_period"]) == (600_000, 900_000, "year")
    assert after["eligibility_detail"] == before["eligibility_detail"]
    assert after["eligibility_outdated_reasons"] == ["listing"]


# ── Pay next to industry, title or stipend wording stays pay (pre-commit audit H1) ───────────────
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # A title, team or industry word elsewhere in the sentence never disqualifies a salary.
        ("Insurance Advisor — Salary ₹3 LPA", (300_000, 300_000, "INR", "year")),
        ("Equity Research Analyst salary ₹6 LPA", (600_000, 600_000, "INR", "year")),
        ("Commission-based sales role paying ₹25,000 per month", (25_000, 25_000, "INR", "month")),
        ("Salary range ₹10-12 LPA for the insurance team", (1_000_000, 1_200_000, "INR", "year")),
        ("We cover a salary of ₹10 LPA", (1_000_000, 1_000_000, "INR", "year")),
        ("Salary ₹6 LPA, equity research team", (600_000, 600_000, "INR", "year")),
        ("₹6 LPA equity research role", (600_000, 600_000, "INR", "year")),
        ("Stock Market Trainee, stipend ₹10,000 per month", (10_000, 10_000, "INR", "month")),
        # A plain allowance is how many listings name a stipend.
        ("Interns receive a monthly allowance of ₹12,000.", (12_000, 12_000, "INR", "month")),
        ("Apprentices get an allowance of ₹9,000 per month.", (9_000, 9_000, "INR", "month")),
        # Supplemental pay named next to its figure is still set aside, wherever it appears.
        ("Joining bonus of ₹1 lakh alongside ₹10 LPA base pay.", (1_000_000, 1_000_000, "INR", "year")),
        ("Monthly pay ₹60,000; a separate signing bonus of ₹1,00,000.", (60_000, 60_000, "INR", "month")),
        ("Joining bonus: ₹50,000. Salary ₹6-9 LPA.", (600_000, 900_000, "INR", "year")),
        ("Commission ₹25,000 per month on top of salary ₹20,000 per month", (20_000, 20_000, "INR", "month")),
        ("Package of ₹7 LPA with ₹5 lakh insurance cover", (700_000, 700_000, "INR", "year")),
        # Unclear wording keeps the figure, so it is reviewed rather than read as undisclosed.
        ("Up to ₹50,000 per month including incentives.", (50_000, 50_000, "INR", "month")),
    ],
)
def test_pay_is_judged_by_the_words_naming_the_figure(text, expected):
    s = jp.parse_salary_text(text)
    assert (s.minimum, s.maximum, s.currency, s.period) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Joining bonus of ₹50,000.",
        "Travel allowance of ₹5,000 per month.",
        "ESOPs worth ₹10 lakh.",
        "Earn up to ₹50,000 in incentives per month.",
        "Health insurance cover of ₹5 lakh.",
        "Relocation support of ₹1 lakh.",
    ],
)
def test_supplemental_only_listings_state_no_base_pay(text):
    assert jp.find_salaries(text) == []


def _salary_check(title, text, policy=None, **kw):
    from types import SimpleNamespace

    from app.domain.matching import compute_match
    from app.domain.salary_policy import SalaryPolicy
    from app.services.jobs import job_facts
    from tests.test_eligibility_policy import CAND, fresh

    n = job("1", title, text, **kw)
    e = compute_match(job_facts(SimpleNamespace(**vars(n))), CAND, policy or SalaryPolicy(), fresh()).eligibility
    check = next(c for c in e["checks"] if c["rule"] in ("SALARY", "STIPEND", "COMPENSATION"))
    return e["status"], check["outcome"], check["code"]


APPRENTICE_POLICY = dict(
    min_stipend_monthly_inr=15_000,
    apprentice_min_stipend=20_000,
    apprentice_stipend_currency="INR",
    apprentice_stipend_period="month",
)


@pytest.mark.parametrize(
    "text",
    [
        "Full-time role. Insurance Advisor — Salary ₹3 LPA. Requirements: Python",
        "Full-time role. Equity Research Analyst salary ₹6 LPA. Requirements: Python",
        "Full-time role. Commission-based sales role paying ₹25,000 per month. Requirements: Python",
        "Full-time role. Up to ₹50,000 per month including incentives. Requirements: Python",
    ],
)
def test_disclosed_low_pay_is_never_read_as_undisclosed_by_the_engine(text):
    # Pay stated only in the description is reviewed (never verified); it must not pass as "not disclosed".
    _, outcome, code = _salary_check("Backend Engineer", text)
    assert (outcome, code) == ("review", "SAL_UNVERIFIED")


def test_verified_low_pay_is_still_rejected_at_8_lpa():
    pay = dict(salary_min=300_000.0, salary_max=300_000.0, salary_currency="INR", salary_period="year")
    status, outcome, code = _salary_check(
        "Backend Engineer", "Full-time role. Requirements: Python", salary_disclosure="verified", **pay
    )
    assert (status, outcome, code) == ("ineligible", "reject", "SAL_BELOW_THRESHOLD")


def test_internship_and_apprenticeship_allowances_keep_their_protections():
    from app.domain.salary_policy import SalaryPolicy

    policy = SalaryPolicy(**APPRENTICE_POLICY)
    intern = _salary_check(
        "Data Intern", "Summer internship. Interns receive a monthly allowance of ₹12,000. Python", policy
    )
    assert intern[1:] == ("review", "STIPEND_UNVERIFIED")  # read as the stipend, not as undisclosed
    apprentice = _salary_check(
        "Software Apprentice", "Apprenticeship. Apprentices get an allowance of ₹9,000 per month. Python", policy
    )
    assert apprentice[1:] == ("review", "APPRENTICESHIP_PAY_TYPE_UNCLEAR")  # neither stipend nor salary: reviewed
    stipend = _salary_check("Software Apprentice", "Apprenticeship. Stipend of ₹9,000 per month. Python", policy)
    assert stipend[1:] == ("reject", "APPRENTICE_STIPEND_BELOW_MINIMUM")


def test_a_bonus_only_listing_states_no_salary_as_before():
    # The bonus is clearly not base pay, so the salary is undisclosed (M4 read this listing the same way).
    _, outcome, code = _salary_check("Backend Engineer", "Full-time role. Joining bonus of ₹50,000. Python")
    assert (outcome, code) == ("pass", "SAL_UNDISCLOSED")


def test_a_supplemental_figure_never_causes_a_salary_conflict():
    from app.domain.eligibility import salary_conflict
    from app.domain.salary_policy import SalaryFacts

    verified = SalaryFacts(False, "verified", 1_000_000, 1_200_000, "INR", "year")
    assert salary_conflict(verified, "Joining bonus of ₹1 lakh alongside ₹10 LPA base pay.") is None
    assert salary_conflict(verified, "Insurance Advisor — Salary ₹3 LPA") is not None  # real pay still compared


# ── A bare label before a dash or colon never hides disclosed pay (final pre-commit audit) ───────
LABELLED_PAY = [
    ("Insurance - ₹3 LPA", (300_000, "INR", "year")),
    ("Department: Insurance — ₹3 LPA", (300_000, "INR", "year")),
    ("Equity – ₹6 LPA", (600_000, "INR", "year")),
    ("Research grant: ₹30,000 per month", (30_000, "INR", "month")),
    ("Fellowship grant of ₹35,000 per month", (35_000, "INR", "month")),
]


@pytest.mark.parametrize(("text", "expected"), LABELLED_PAY)
def test_a_label_before_a_dash_or_colon_keeps_the_pay(text, expected):
    s = jp.parse_salary_text(text)
    assert (s.minimum, s.currency, s.period) == expected


@pytest.mark.parametrize(("text", "expected"), LABELLED_PAY)
def test_labelled_pay_reaches_the_engine_as_pay_to_review(text, expected):
    status, outcome, code = _salary_check("Backend Engineer", f"Full-time role. {text}. Requirements: Python")
    assert (outcome, code) == ("review", "SAL_UNVERIFIED")  # never "not disclosed", which would pass by default


@pytest.mark.parametrize("text", ["Research grant: ₹30,000 per month", "Fellowship grant of ₹35,000 per month"])
def test_a_grant_paid_to_an_intern_is_judged_as_the_stipend(text):
    from app.domain.salary_policy import SalaryPolicy

    check = _salary_check("Research Intern", f"Summer internship. {text}. Python", SalaryPolicy(**APPRENTICE_POLICY))
    assert check[1:] == ("review", "STIPEND_UNVERIFIED")


@pytest.mark.parametrize(
    "text",
    [
        # Explicitly supplemental, whatever links the words to the figure.
        "Bonus: ₹2 lakh per year.",
        "Joining bonus - ₹50,000.",
        "Travel allowance: ₹5,000 per month.",
        "Health insurance - ₹5 lakh.",
        "Commission - ₹25,000 per month.",
        # A label linked to the figure by a word names it.
        "Equity worth ₹10 lakh.",
        "$20,000 in equity.",
        "Insurance cover of ₹5 lakh.",
        "Stock worth $10,000.",
    ],
)
def test_figures_named_as_supplemental_pay_are_still_set_aside(text):
    assert jp.find_salaries(text) == []


def test_an_unclear_label_keeps_the_figure_for_review():
    s = jp.parse_salary_text("Insurance ₹3 LPA")
    assert (s.minimum, s.period) == (300_000, "year")
    assert _salary_check("Backend Engineer", "Full-time role. Insurance ₹3 LPA. Python")[1:] == (
        "review",
        "SAL_UNVERIFIED",
    )


# ── Only supplemental pay stated: reviewed, as M4 did (final pre-commit audit, M-1) ─────────────
SUPPLEMENTAL_ONLY = [
    ("Joining bonus of ₹50,000 per year.", (50_000, "year")),
    ("Performance bonus of up to ₹3 LPA.", (300_000, "year")),
    ("Bonus: ₹2 lakh per year.", (200_000, "year")),
    ("Travel allowance: ₹5,000 per month.", (5_000, "month")),
    ("Commission - ₹25,000 per month.", (25_000, "month")),
    ("Health insurance - ₹5 lakh.", (500_000, None)),
]


@pytest.mark.parametrize("text, expected", SUPPLEMENTAL_ONLY)
def test_supplemental_figures_are_found_but_never_read_as_the_salary(text, expected):
    assert jp.find_salaries(text) == []
    [f] = jp.find_supplemental_pay(text)
    assert (f.maximum, f.period) == expected and f.currency == "INR"


@pytest.mark.parametrize("text", [t for t, _ in SUPPLEMENTAL_ONLY])
def test_a_listing_with_only_supplemental_pay_is_reviewed(text):
    check = _salary_check("Backend Engineer", f"Full-time role. {text} Python")
    assert check[1:] == ("review", "SAL_SUPPLEMENTAL_ONLY")


def test_a_bonus_without_a_period_is_still_not_pay_as_in_m4():
    assert jp.find_supplemental_pay("Joining bonus of ₹50,000.") == []
    check = _salary_check("Backend Engineer", "Full-time role. Joining bonus of ₹50,000. Python")
    assert check[1:] == ("pass", "SAL_UNDISCLOSED")


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Salary ₹20,000 per month plus commission - ₹25,000 per month.", 20_000),
        ("Salary: ₹12 LPA. Joining bonus - ₹1 lakh.", 1_200_000),
        ("Travel allowance: ₹5,000 per month. Salary ₹6 LPA.", 600_000),
    ],
)
def test_base_pay_beside_supplemental_pay_is_the_salary_judged(text, expected):
    assert jp.parse_salary_text(text).minimum == expected
    assert _salary_check("Backend Engineer", f"Full-time role. {text} Python")[1:] == ("review", "SAL_UNVERIFIED")


def test_supplemental_pay_never_meets_or_misses_the_8_lpa_threshold():
    from app.domain.salary_policy import SalaryPolicy

    # A ₹20 LPA bonus doesn't make the pay acceptable, and a ₹1 LPA one doesn't make it too low.
    for text in ("Annual bonus of ₹20 LPA.", "Annual bonus of ₹1 LPA."):
        check = _salary_check("Backend Engineer", f"Full-time role. {text} Python", SalaryPolicy(min_ctc_lpa=8))
        assert check[1:] == ("review", "SAL_SUPPLEMENTAL_ONLY")


def test_verified_pay_is_judged_whatever_supplemental_pay_the_listing_states():
    verified = dict(salary_min=300_000, salary_max=300_000, salary_currency="INR", salary_period="year")
    verified["salary_disclosure"] = "verified"
    check = _salary_check("Backend Engineer", "Full-time role. Joining bonus - ₹5 lakh. Python", **verified)
    assert check[1:] == ("reject", "SAL_BELOW_THRESHOLD")


def test_an_intern_offered_only_supplemental_pay_is_reviewed():
    from app.domain.salary_policy import SalaryPolicy

    for policy in (SalaryPolicy(), SalaryPolicy(**APPRENTICE_POLICY)):
        check = _salary_check(
            "Research Intern", "Summer internship. Travel allowance: ₹5,000 per month. Python", policy
        )
        assert check[1:] == ("review", "SAL_SUPPLEMENTAL_ONLY")
    stipend = _salary_check(
        "Research Intern",
        "Summer internship. Stipend ₹5,000 per month. Travel allowance: ₹2,000 per month. Python",
        SalaryPolicy(**APPRENTICE_POLICY),
    )
    assert stipend[1:] == ("review", "STIPEND_UNVERIFIED")  # the stipend is judged, not the allowance


def test_an_apprentice_offered_only_supplemental_pay_is_reviewed():
    from app.domain.salary_policy import SalaryPolicy

    policy = SalaryPolicy(**APPRENTICE_POLICY)
    unnamed = _salary_check("Software Apprentice", "Apprenticeship. Travel allowance: ₹5,000 per month. Python", policy)
    assert unnamed[1:] == ("review", "SAL_SUPPLEMENTAL_ONLY")
    named = _salary_check(
        "Software Apprentice", "Apprenticeship. Stipend as per norms. Commission - ₹25,000 per month. Python", policy
    )
    assert named[1:] == ("review", "SAL_SUPPLEMENTAL_ONLY")
    low = _salary_check(
        "Software Apprentice",
        "Apprenticeship. Stipend of ₹9,000 per month. Travel allowance: ₹5,000 per month. Python",
        policy,
    )
    assert low[1:] == ("reject", "APPRENTICE_STIPEND_BELOW_MINIMUM")  # the apprenticeship minimum still applies
