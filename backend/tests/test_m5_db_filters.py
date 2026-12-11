"""Phase 3 M5: listing filters run in the database. Every SQL clause must select exactly the jobs its Python rule
(domain.job_filters, also used by automations) keeps, on SQLite and PostgreSQL, and both search paths must
return the same pages in the same order."""

import itertools
from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.domain import fx
from app.domain import job_filters as jf
from app.integrations.sources import providers
from app.integrations.sources.base import FetchResult
from app.models import Job
from app.services import jobs as jobs_svc
from tests.helpers import job
from tests.test_workflows import _onboard

V = "/api/v1"

KINDS = [
    (None, False),
    ("full_time", False),
    ("contract", False),
    ("full_time", True),
    (None, True),
    ("internship", False),
]
MODES = [None, "remote", "hybrid", "onsite"]
EXPERIENCE = [(None, None), (0.0, 0.0), (1.0, None), (2.0, 3.0), (4.0, 6.0), (8.0, None)]
PAY = [
    (None, None, None),
    (1_200_000.0, "INR", "year"),
    (600_000.0, "INR", "year"),
    (70_000.0, "INR", "month"),
    (60_000.0, "INR", "month"),
    (90_000.0, "USD", "year"),
    (9_000.0, "USD", "month"),
    (90_000.0, "$", "year"),
    (60.0, "INR", "hour"),
    (1_200_000.0, None, "year"),
    (80_000.0, "EUR", "year"),
    (1_000_000.0, "INR", None),
]


def _matrix():
    combos = list(itertools.product(KINDS, MODES, EXPERIENCE))
    out = []
    for i, ((kind, intern), mode, (lo, hi)) in enumerate(combos):
        top, cur, per = PAY[i % len(PAY)]
        out.append(
            dict(
                employment_type=kind,
                is_internship=intern,
                work_mode=mode,
                experience_min=lo,
                experience_max=hi,
                salary_min=top,
                salary_max=top,
                salary_currency=cur,
                salary_period=per,
                salary_disclosure="verified" if top else "undisclosed",
            )
        )
    return out


class Board:
    provider = "greenhouse"

    def fetch(self, identifier):
        jobs = []
        for i, facts in enumerate(_matrix()):
            n = job(str(i), f"Role {i:03d}", "Requirements: Python")
            for k, v in facts.items():
                setattr(n, k, v)  # exact facts, so every combination is covered
            jobs.append(n)
        return FetchResult("Acme Payments", jobs, raw_count=len(jobs))


@pytest.fixture
def jobs_db(user_api, monkeypatch, db):
    monkeypatch.setitem(providers.ADAPTERS, "greenhouse", Board())
    _onboard(user_api)
    assert user_api.post(f"{V}/job-sources", json={"provider": "greenhouse", "identifier": "acme"}).status_code == 201
    all_jobs = list(db.scalars(select(Job)))
    assert len(all_jobs) == len(_matrix())
    return all_jobs


def _sql_ids(db, clause):
    return set(db.scalars(select(Job.id).where(clause)))


def _py_ids(jobs, keep):
    return {j.id for j in jobs if keep(j)}


SUBSETS = {
    "employment": [["full_time"], ["internship"], ["contract", "internship"], ["part_time"], list(jf.EMPLOYMENT_TYPES)],
    "work_mode": [["remote"], ["hybrid", "onsite"], list(jf.WORK_MODES)],
    "experience": [["fresher"], ["internship"], ["0-1"], ["2-3", "3-5"], ["5+"], list(jf.EXPERIENCE_LEVELS)],
}


@pytest.mark.parametrize("strict", [False, True])
def test_sql_clauses_select_exactly_what_the_shared_rules_keep(jobs_db, db, strict):
    for types in SUBSETS["employment"]:
        assert _sql_ids(db, jobs_svc._employment_sql(types, strict)) == _py_ids(
            jobs_db, lambda j, t=types: jf.employment_ok(j, t, strict=strict)
        ), types
    for modes in SUBSETS["work_mode"]:
        assert _sql_ids(db, jobs_svc._work_mode_sql(modes, strict)) == _py_ids(
            jobs_db, lambda j, m=modes: jf.work_mode_ok(j, m, strict=strict)
        ), modes
    for levels in SUBSETS["experience"]:
        assert _sql_ids(db, jobs_svc._experience_sql(levels, strict)) == _py_ids(
            jobs_db, lambda j, lv=levels: jf.experience_ok(j, lv, strict=strict)
        ), levels


def _fx(as_of_days_ago=0, rates=None):
    table = fx.RateTable("Synthetic test rates", date.today() - timedelta(days=as_of_days_ago), rates or {"USD": 84.0})
    return fx.FxContext(table, date.today(), 7)


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("fxc_case", ["none", "fresh", "stale", "future"])
def test_sql_pay_clause_matches_the_python_rule(jobs_db, db, strict, fxc_case):
    fxc = {"none": None, "fresh": _fx(), "stale": _fx(30), "future": _fx(-3)}[fxc_case]
    for min_lpa in (0, 5, 7.2, 8, 12, 75.6, 76, 500):
        assert _sql_ids(db, jobs_svc._pay_sql(min_lpa, strict, fxc)) == _py_ids(
            jobs_db, lambda j, p=min_lpa: jf.pay_ok(j, p, strict=strict, fxc=fxc)
        ), (min_lpa, fxc_case)


QUERIES = [
    {},
    {"employment_types": "full_time,internship"},
    {"work_modes": "remote", "experience_levels": "2-3"},
    {"min_salary_lpa": 8},
    {"min_salary_lpa": 8, "strict_unknown": "true", "employment_types": "full_time"},
    {"sort": "recent"},
    {"employment_types": "contract", "sort": "recent", "experience_levels": "5+"},
]


@pytest.mark.parametrize("params", QUERIES)
def test_database_and_python_paths_return_the_same_pages(jobs_db, user_api, monkeypatch, params):
    def pages(api):
        seen, total, page = [], None, 1
        while True:
            r = api.get(f"{V}/jobs", params={"page_size": 7, "page": page, **params}).json()
            total = r["total"]
            seen += [i["id"] for i in r["items"]]
            if page * 7 >= total:
                return seen, total
            page += 1

    in_sql = pages(user_api)
    # Force the Python path: a location every job matches makes the search filter in Python.
    in_python = pages(_WithLocation(user_api))
    assert in_sql == in_python
    ids, total = in_sql
    assert len(ids) == len(set(ids)) == total  # complete, no repeats across pages


class _WithLocation:
    def __init__(self, api):
        self.api = api

    def get(self, url, params):
        return self.api.get(url, params={**params, "location": "bengaluru"})


def test_search_issues_a_fixed_number_of_queries_per_page(jobs_db, user_api, db):
    """No query per job: the company comes with each row."""
    from sqlalchemy import event

    count = {"n": 0}
    engine = db.get_bind()

    def on_execute(*_):
        count["n"] += 1

    user_api.get(f"{V}/jobs", params={"page_size": 25})  # decisions computed
    event.listen(engine, "before_cursor_execute", on_execute)
    try:
        user_api.get(f"{V}/jobs", params={"page_size": 25})
        small = count["n"]
        count["n"] = 0
        user_api.get(f"{V}/jobs", params={"page_size": 100})
        large = count["n"]
    finally:
        event.remove(engine, "before_cursor_execute", on_execute)
    assert small == large  # four times as many jobs, same number of queries


def test_user_isolation_is_kept_in_the_database_path(jobs_db, user_api):
    from tests.conftest import make_client, register

    other = make_client()
    register(other, email="ravi@example.com")
    assert other.get(f"{V}/jobs", params={"employment_types": "full_time"}).json()["total"] == 0
    assert user_api.get(f"{V}/jobs", params={"employment_types": "full_time"}).json()["total"] > 0


LOCATIONS = [
    ("Bengaluru, India", "remote"),
    ("Bangalore", None),
    ("BLR office", "onsite"),
    ("Remote - India", None),
    ("Remote (Hybrid)", "hybrid"),
    ("Mumbai", "remote"),
    ("Bombay", "onsite"),
    (None, "remote"),
    (None, None),
    ("New Delhi", "hybrid"),
    ("Pune_West", None),
    ("100% remote", None),
    ("Remotely, Kolkata", None),
    ("MÜNCHEN, Germany", "onsite"),
    ("São Paulo", None),
]
TERMS = [
    "remote",
    "WFH",
    "bengaluru",
    "bangalore",
    "blr",
    "mumbai",
    "delhi",
    "new delhi",
    "pune_",
    "%",
    "kolkata",
    "x",
    "münchen",
    "MÜNCHEN",
    "são paulo",
    "SÃO",
]


def test_location_prefilter_never_drops_a_job_the_exact_rule_keeps(user_api, monkeypatch, db):
    class Places:
        provider = "greenhouse"

        def fetch(self, identifier):
            jobs = []
            for i, (loc, mode) in enumerate(LOCATIONS):
                n = job(str(i), f"Place {i}", "Requirements: Python", location=loc)
                n.work_mode = mode
                jobs.append(n)
            return FetchResult("Acme Payments", jobs, raw_count=len(jobs))

    monkeypatch.setitem(providers.ADAPTERS, "greenhouse", Places())
    _onboard(user_api)
    user_api.post(f"{V}/job-sources", json={"provider": "greenhouse", "identifier": "acme"})
    all_jobs = list(db.scalars(select(Job)))
    for term in TERMS:
        keep = _py_ids(all_jobs, lambda j, t=term: jf.location_ok(j, [t]))
        assert keep <= _sql_ids(db, jobs_svc._location_prefilter_sql(term)), term
        titles = {
            i["id"] for i in user_api.get(f"{V}/jobs", params={"location": term, "page_size": 100}).json()["items"]
        }
        assert titles == keep, term
    # Upper-case non-ASCII place names are found in every database (SQL lower() may change only ASCII letters).
    munich = {i["title"] for i in user_api.get(f"{V}/jobs", params={"location": "münchen"}).json()["items"]}
    assert munich == {f"Place {LOCATIONS.index(('MÜNCHEN, Germany', 'onsite'))}"}
    everything = user_api.get(f"{V}/jobs", params={"page_size": 100}).json()["total"]
    assert user_api.get(f"{V}/jobs", params={"location": "   "}).json()["total"] == everything  # blank: no filter


def test_sql_and_python_sort_the_same_with_mixed_posted_and_first_seen_dates(user_api, monkeypatch, db):
    """Some listings have a posting date (several share one), others fall back to when JobPilot first saw them."""
    from app.db import utcnow

    now = utcnow()
    posted = [
        None,
        now - timedelta(days=1),
        now - timedelta(days=30),
        now - timedelta(days=1),
        None,
        now + timedelta(hours=1),
    ]

    class Dated:
        provider = "greenhouse"

        def fetch(self, identifier):
            jobs = []
            for i in range(30):
                n = job(str(i), f"Dated {i:02d}", "Requirements: Python" if i % 3 else "Requirements: Go")
                n.posted_at = posted[i % len(posted)]
                jobs.append(n)
            return FetchResult("Acme Payments", jobs, raw_count=len(jobs))

    monkeypatch.setitem(providers.ADAPTERS, "greenhouse", Dated())
    _onboard(user_api)
    user_api.post(f"{V}/job-sources", json={"provider": "greenhouse", "identifier": "acme"})
    # Different first-seen times for the undated listings, so the fallback date matters too.
    for k, j in enumerate(db.scalars(select(Job).where(Job.posted_at.is_(None)).order_by(Job.title))):
        j.first_seen_at = now - timedelta(days=k * 2)
    db.commit()

    for sort in ("recent", "match"):

        def pages(extra, sort=sort):
            ids, page = [], 1
            while True:
                r = user_api.get(f"{V}/jobs", params={"sort": sort, "page_size": 4, "page": page, **extra}).json()
                ids += [i["id"] for i in r["items"]]
                if page * 4 >= r["total"]:
                    return ids
                page += 1

        in_sql, in_python = pages({}), pages({"location": "bengaluru"})
        assert in_sql == in_python and len(in_sql) == len(set(in_sql)) == 30, sort
        if sort == "recent":
            rows = {j.id: j for j in db.scalars(select(Job))}
            keys = [(rows[i].posted_at or rows[i].first_seen_at, i) for i in in_sql]
            assert keys == sorted(keys, reverse=True)  # newest first; the id breaks ties
