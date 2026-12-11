"""Phase 3 M5: search integrity. Typed text is matched literally, tools validate filter values the model sends,
and Search and discovery automations keep sharing one set of listing rules."""

import pytest

from app.integrations.sources import providers
from app.integrations.sources.base import FetchResult
from app.services import jobs as jobs_svc
from tests.helpers import job
from tests.test_workflows import _onboard

V = "/api/v1"


class Board:
    provider = "greenhouse"

    def __init__(self, listings):
        self.listings = listings

    def fetch(self, identifier):
        jobs = [job(str(i), t, text, **dict(kw)) for i, (t, text, kw) in enumerate(self.listings)]
        return FetchResult("Acme Payments", jobs, raw_count=len(jobs))


def _setup(api, monkeypatch, listings):
    monkeypatch.setitem(providers.ADAPTERS, "greenhouse", Board(listings))
    _onboard(api)
    r = api.post(f"{V}/job-sources", json={"provider": "greenhouse", "identifier": "acme"})
    assert r.status_code == 201, r.text


def _titles(api, **params):
    r = api.get(f"{V}/jobs", params={"page_size": 100, **params})
    assert r.status_code == 200, r.text
    return {i["title"] for i in r.json()["items"]}


# ── F18: wildcard characters are matched literally ───────────────────────────────────────────────
WILDCARD_LISTINGS = [
    ("C_Sharp Developer", "Requirements: C#", {"location": "Pune_West"}),
    ("CSharp Developer", "Requirements: C#", {"location": "PuneXWest"}),
    ("Growth 100% Remote Lead", "Requirements: SQL", {"location": "Mumbai"}),
    ("Growth 1000 Lead", "Requirements: SQL", {"location": "Mumbai"}),
    ("Path\\Finder Engineer", "Requirements: Python", {"location": "Delhi\\NCR"}),
    ("Pathfinder Engineer", "Requirements: Python", {"location": "Delhi NCR"}),
]


def test_like_wildcards_typed_by_the_user_are_literal(user_api, monkeypatch):
    _setup(user_api, monkeypatch, WILDCARD_LISTINGS)
    # "_" would match any one character, "%" any run of characters, if they weren't escaped.
    assert _titles(user_api, q="c_sharp") == {"C_Sharp Developer"}
    assert _titles(user_api, q="100%") == {"Growth 100% Remote Lead"}
    assert _titles(user_api, q="%") == {"Growth 100% Remote Lead"}
    assert _titles(user_api, q="_") == {"C_Sharp Developer"}
    assert _titles(user_api, q="path\\") == {"Path\\Finder Engineer"}
    assert _titles(user_api, q="\\%") == set()
    assert _titles(user_api, location="pune_") == {"C_Sharp Developer"}
    assert _titles(user_api, location="delhi\\ncr") == {"Path\\Finder Engineer"}
    assert _titles(user_api, location="%") == set()


def test_normal_text_search_is_unchanged(user_api, monkeypatch):
    _setup(user_api, monkeypatch, WILDCARD_LISTINGS)
    assert _titles(user_api, q="developer") == {"C_Sharp Developer", "CSharp Developer"}
    assert _titles(user_api, q="  GROWTH ") == {"Growth 100% Remote Lead", "Growth 1000 Lead"}
    assert _titles(user_api, q="acme") == {t for t, _, _ in WILDCARD_LISTINGS}  # company name
    assert _titles(user_api, company="Acme Payments Pvt Ltd") == {t for t, _, _ in WILDCARD_LISTINGS}
    assert _titles(user_api, company="a_me") == set()  # company names are normalised to letters and digits
    assert _titles(user_api, location="mumbai") == {"Growth 100% Remote Lead", "Growth 1000 Lead"}


@pytest.mark.parametrize(
    ("typed", "pattern"),
    [("abc", "%abc%"), ("10%", "%10\\%%"), ("a_b", "%a\\_b%"), ("a\\b", "%a\\\\b%"), ("\\%_", "%\\\\\\%\\_%")],
)
def test_contains_pattern_escapes_every_wildcard(typed, pattern):
    assert jobs_svc._contains(typed) == pattern


# ── In-app assistant and MCP search filters ──────────────────────────────────────────────────────
TOOL_LISTINGS = [
    ("Backend Engineer", "Full-time role. Hybrid, 3 days in office. Requirements: Python. 3+ years of experience.", {}),
    ("Data Intern", "Summer internship, fully remote. Requirements: SQL", {}),
    ("Software Apprentice", "Our apprenticeship. Python", {}),
    ("Platform Engineer", "Requirements: Python", {}),  # states no type, work mode or experience
]


def _tools(api, monkeypatch, db):
    from app.models import User
    from app.services.assistant import ToolContext

    _setup(api, monkeypatch, TOOL_LISTINGS)
    return ToolContext(db, db.query(User).one())


def _found(result):
    assert "error" not in result, result
    return {j["title"] for j in result["jobs"]}


def test_assistant_search_applies_every_supported_filter(user_api, monkeypatch, db):
    tools = _tools(user_api, monkeypatch, db)
    assert _found(tools.run("search_jobs", {"employment_types": ["apprenticeship"]})) == {
        "Software Apprentice",
        "Platform Engineer",
    }
    assert _found(tools.run("search_jobs", {"work_modes": ["remote"]})) == {
        "Data Intern",
        "Software Apprentice",
        "Platform Engineer",
    }
    assert "Backend Engineer" not in _found(tools.run("search_jobs", {"experience_levels": ["fresher"]}))
    assert _found(tools.run("search_jobs", {"min_salary_lpa": 8, "posted_within_days": 30})) == {
        t for t, _, _ in TOOL_LISTINGS
    }
    result = tools.run("search_jobs", {"employment_types": ["full_time"]})
    unstated = next(j for j in result["jobs"] if j["title"] == "Platform Engineer")
    assert unstated["employment_type"] is None and unstated["work_mode"] is None


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({"work_modes": ["office"]}, "Unknown work_modes: office"),
        ({"employment_types": ["Full-time", "contract"]}, "Unknown employment_types: Full-time"),
        ({"experience_levels": ["senior"]}, "Unknown experience_levels: senior"),
        ({"work_modes": "remote, hybrid"}, "Unknown work_modes: remote, hybrid"),
        ({"min_salary_lpa": -1}, "min_salary_lpa must be"),
        ({"min_salary_lpa": "8"}, "min_salary_lpa must be"),
        ({"posted_within_days": 0}, "posted_within_days must be"),
        ({"min_score": True}, "min_score must be"),
        ({"limit": 50}, "limit must be"),
        ({"query": 5}, "query must be text"),
        ({"location": "x" * 101}, "location must be text"),
        ({"status": "applied"}, "Unknown argument(s): status"),
    ],
)
def test_assistant_reports_invalid_filter_values_instead_of_ignoring_them(user_api, monkeypatch, db, args, message):
    tools = _tools(user_api, monkeypatch, db)
    result = tools.run("search_jobs", args)
    assert set(result) == {"error"} and message in result["error"], result


def test_assistant_search_keeps_old_arguments_and_stays_read_only(user_api, monkeypatch, db):
    from app.models import Application, ApprovalRequest, JobMatch

    tools = _tools(user_api, monkeypatch, db)
    tools.run("search_jobs", {})  # decisions are created by the first search
    before = {m.job_id: (m.score, dict(m.eligibility)) for m in db.query(JobMatch)}
    assert len(before) == 4
    assert _found(tools.run("search_jobs", {"query": "engineer", "min_score": 0, "limit": 15})) == {
        "Backend Engineer",
        "Platform Engineer",
    }
    assert len(tools.run("search_jobs", {})["jobs"]) == 4
    db.expire_all()
    assert {m.job_id: (m.score, dict(m.eligibility)) for m in db.query(JobMatch)} == before
    assert db.query(Application).count() == 0 and db.query(ApprovalRequest).count() == 0


def test_assistant_tool_schema_offers_the_authoritative_values():
    from app.domain import job_filters as jf
    from app.services.assistant import TOOLS

    props = next(t for t in TOOLS if t.name == "search_jobs").parameters["properties"]
    for name, values in jf.CHOICES.items():
        assert props[name]["items"]["enum"] == list(values)


def test_mcp_search_values_match_the_backend():
    import ast
    import pathlib

    from app.domain import job_filters as jf

    source = (pathlib.Path(__file__).parents[2] / "mcp-server" / "jobpilot_mcp.py").read_text()
    literals = {
        node.targets[0].id: [e.value for e in node.value.slice.elts]
        for node in ast.parse(source).body
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Name)
        and isinstance(node.value, ast.Subscript)
        and getattr(node.value.value, "id", None) == "Literal"
    }
    assert literals["EmploymentType"] == list(jf.CHOICES["employment_types"])
    assert literals["WorkMode"] == list(jf.CHOICES["work_modes"])
    assert literals["ExperienceLevel"] == list(jf.CHOICES["experience_levels"])
    assert literals["SkillTier"] == list(jf.CHOICES["skill_tiers"])


# ── One remote and location rule ─────────────────────────────────────────────────────────────────
def _listing(work_mode=None, location=None):
    from types import SimpleNamespace

    return SimpleNamespace(work_mode=work_mode, location=location)


@pytest.mark.parametrize(
    ("work_mode", "location", "remote"),
    [
        ("remote", "Bengaluru, India", True),  # the parsed work mode decides
        ("remote", None, True),
        ("hybrid", "Remote (Hybrid)", False),
        ("onsite", "Remote - India", False),
        (None, "Remote - India", True),  # no work mode stated: the location's wording is all there is
        (None, "Bengaluru", False),
        (None, None, False),
    ],
)
def test_is_remote_uses_the_work_mode_first(work_mode, location, remote):
    from app.domain import job_filters as jf

    assert jf.is_remote(_listing(work_mode, location)) is remote


def test_location_terms():
    from app.domain import job_filters as jf

    remote_blr = _listing("remote", "Bengaluru, India")
    assert jf.location_ok(remote_blr, ["Remote"]) and jf.location_ok(remote_blr, ["bangalore"])  # city alias
    assert jf.location_ok(remote_blr, ["WFH"]) and jf.location_ok(remote_blr, [" bengaluru "])
    assert not jf.location_ok(_listing("hybrid", "Pune"), ["remote", "Mumbai"])
    assert jf.location_ok(_listing("hybrid", "Pune"), ["remote", "pune"])  # any of the wanted places
    assert not jf.location_ok(_listing("remote", None), ["Bengaluru"])  # a city filter asks where the job is
    assert jf.location_ok(_listing(None, None), [])


LOCATION_LISTINGS = [
    ("Remote Backend", "This role is fully remote. Requirements: Python", {"location": "Bengaluru, India"}),
    ("Remote No City", "Fully remote. Requirements: Python", {"location": None}),
    ("Hybrid Remote", "Requirements: Python", {"location": "Remote (Hybrid)"}),
    ("Onsite Pune", "This role is on-site. Requirements: Python", {"location": "Pune"}),
    ("Remote Text Only", "Requirements: Python", {"location": "Remote - India"}),
    ("Bombay Office", "This role is office-based. Requirements: Python", {"location": "Bombay"}),
]


def test_search_and_automation_agree_on_location(user_api, monkeypatch, db):
    from sqlalchemy import select

    from app.models import Application, AutomationConfig, User
    from app.services import automation as auto

    _setup(user_api, monkeypatch, LOCATION_LISTINGS)
    prof = user_api.get(f"{V}/profile").json()["profile"]
    prof.update(employment_types=[], work_modes=[], preferred_locations=[], experience_levels=[])
    assert user_api.put(f"{V}/profile", json=prof).status_code == 200
    assert _titles(user_api, location="remote") == {"Remote Backend", "Remote No City", "Remote Text Only"}
    assert _titles(user_api, location="Mumbai") == {"Bombay Office"}  # "Bombay" by its canonical name
    assert _titles(user_api, location="bengaluru") == {"Remote Backend"}

    user = db.scalar(select(User))
    for wanted in (["remote"], ["Mumbai"], ["remote", "pune"]):
        db.query(Application).delete()
        db.commit()
        cfg = AutomationConfig(
            user_id=user.id,
            name="D",
            kind="discovery",
            interval_minutes=60,
            state="active",
            filters={"min_score": 0, "notify_min_score": 0, "max_shortlist": 25, "locations": wanted},
        )
        db.add(cfg)
        db.commit()
        auto.execute(db, user, "discovery", cfg, "manual")
        shortlisted = {a.job.title for a in db.scalars(select(Application).where(Application.user_id == user.id))}
        search = set().union(*(_titles(user_api, location=w) for w in wanted))
        rejected = {i["title"] for i in user_api.get(f"{V}/jobs").json()["items"] if i["eligibility"] == "ineligible"}
        assert shortlisted == search - rejected, wanted
        db.delete(cfg)
        db.commit()


@pytest.mark.parametrize(
    ("location", "work_mode", "conflict"),
    [
        ("Bengaluru, India", "remote", False),  # a city on a remote role is not a conflict
        (None, "remote", False),
        ("Remote (Hybrid)", "hybrid", False),
        ("Remote", "remote", False),
        ("Remote - India", "onsite", True),  # the location field states another arrangement
        ("Remote", "hybrid", True),
        ("Pune (On-site)", "remote", True),
        ("Pune", "hybrid", False),
    ],
)
def test_location_and_work_mode_conflicts(location, work_mode, conflict):
    from tests.test_eligibility_policy import check, facts, verdict

    e = verdict(facts(location=location, work_mode=work_mode, description="Requirements: Python."))
    assert (check(e, "LOCATION")["code"] == "LOCATION_CONFLICT") is conflict


# ── Skills ───────────────────────────────────────────────────────────────────────────────────────
TIERED = (
    "Requirements\n• JavaScript\n• Docker\nNice to have\n• Kubernetes\nResponsibilities\n• Work with PostgreSQL daily."
)
SKILL_LISTINGS = [
    ("Frontend Engineer", TIERED, {}),
    ("Data Engineer", "Requirements\n• Python\n• SQL", {}),
    ("Generalist", "Great team, flexible hours.", {}),  # no skills read: not evidence of none
]


def test_skill_aliases_resolve_to_canonical_names_case_insensitively(user_api, monkeypatch):
    _setup(user_api, monkeypatch, SKILL_LISTINGS)
    for typed in ("JavaScript", "javascript", "JS", " js "):
        assert _titles(user_api, skills=typed) == {"Frontend Engineer", "Generalist"}, typed
    assert _titles(user_api, skills="k8s") == {"Frontend Engineer", "Generalist"}  # preferred tier
    assert _titles(user_api, skills="python,docker") == {t for t, _, _ in SKILL_LISTINGS}  # any of
    cards = {i["title"]: i for i in user_api.get(f"{V}/jobs").json()["items"]}
    assert cards["Generalist"]["skills_stated"] is False and cards["Data Engineer"]["skills_stated"] is True


def test_skill_tiers_are_kept_apart(user_api, monkeypatch):
    _setup(user_api, monkeypatch, SKILL_LISTINGS)
    # Mentioned skills count only when asked for, as before M5.
    assert _titles(user_api, skills="postgres") == {"Generalist"}
    assert _titles(user_api, skills="postgres", skill_tiers="mentioned") == {"Frontend Engineer", "Generalist"}
    assert _titles(user_api, skills="kubernetes", skill_tiers="required") == {"Generalist"}
    assert _titles(user_api, skills="kubernetes", skill_tiers="preferred") == {"Frontend Engineer", "Generalist"}
    r = user_api.get(f"{V}/jobs", params={"skills": "docker", "skill_tiers": "must"})
    assert r.status_code == 422 and "Unknown skill_tiers: must" in r.text


@pytest.mark.parametrize(
    ("skills", "message"),
    [
        ("Klingon", "Unknown skills: Klingon"),
        (",".join(["python"] * 11), "Too many skills: 11 given, at most 10 allowed."),
        ("x" * 61, "Skill names can be at most 60 characters: “xxxxxxxxxxxxxxxxxxxx…” (61 characters)."),
    ],
)
def test_invalid_or_excessive_skills_are_rejected(user_api, skills, message):
    r = user_api.get(f"{V}/jobs", params={"skills": skills})
    assert r.status_code == 422 and message in r.text
    assert user_api.get(f"{V}/jobs", params={"skills": "x" * 1001}).status_code == 422


def test_skills_filter_never_treats_unread_skills_as_none():
    from types import SimpleNamespace

    from app.domain import job_filters as jf

    def listing(required=(), preferred=(), mentioned=()):
        return SimpleNamespace(
            required_skills=list(required), preferred_skills=list(preferred), mentioned_skills=mentioned
        )

    assert jf.skills_ok(listing(), ["Python"])  # nothing read
    assert jf.skills_ok(listing(mentioned=None), ["Python"])  # synced before mentioned skills were tracked
    assert not jf.skills_ok(listing(required=["Go"], mentioned=None), ["Python"])
    assert jf.skills_ok(listing(required=["Go"], mentioned=None), ["Python"], ["required", "mentioned"])
    assert not jf.skills_ok(listing(required=["Go"], mentioned=["SQL"]), ["Python"], ["required", "mentioned"])


def test_skill_options_lists_the_names_filters_accept(user_api):
    from app.domain import taxonomy

    options = user_api.get(f"{V}/jobs/skill-options").json()
    assert {o["name"] for o in options} == {s.name for s in taxonomy.SKILLS}
    js = next(o for o in options if o["name"] == "JavaScript")
    assert "js" in [a.lower() for a in js["aliases"]]
    assert all(taxonomy.canonicalize(a) == o["name"] for o in options for a in [o["name"], *o["aliases"]])
    assert make_anonymous().get(f"{V}/jobs/skill-options").status_code == 401


def make_anonymous():
    from tests.conftest import make_client

    return make_client()


def test_automation_skills_match_search(user_api, monkeypatch, db):
    from sqlalchemy import select

    from app.models import Application, AutomationConfig, User
    from app.services import automation as auto

    _setup(user_api, monkeypatch, SKILL_LISTINGS)
    prof = user_api.get(f"{V}/profile").json()["profile"]
    prof.update(employment_types=[], work_modes=[], preferred_locations=[], experience_levels=[])
    assert user_api.put(f"{V}/profile", json=prof).status_code == 200

    r = user_api.post(
        f"{V}/automations",
        json={"name": "S", "kind": "discovery", "interval_minutes": 60, "filters": {"skills": ["JS", "k8s"]}},
    )
    assert r.status_code == 201 and r.json()["filters"]["skills"] == ["JavaScript", "Kubernetes"]
    for bad in (["Klingon"], ["python"] * 11, "x" * 61, [5]):
        body = {"name": "S", "kind": "discovery", "interval_minutes": 60, "filters": {"skills": bad}}
        assert user_api.post(f"{V}/automations", json=body).status_code == 400, bad
    user_api.post(f"{V}/automations/{r.json()['id']}/pause")

    user = db.scalar(select(User))
    for skills, tiers in ((["JS"], []), (["postgres"], []), (["postgres"], ["mentioned"]), (["Klingon"], [])):
        db.query(Application).delete()
        cfg = AutomationConfig(
            user_id=user.id,
            name="D",
            kind="discovery",
            interval_minutes=60,
            state="active",
            filters={
                "min_score": 0,
                "notify_min_score": 0,
                "max_shortlist": 25,
                "skills": skills,
                "skill_tiers": tiers,
            },
        )
        db.add(cfg)
        db.commit()
        auto.execute(db, user, "discovery", cfg, "manual")
        shortlisted = {a.job.title for a in db.scalars(select(Application).where(Application.user_id == user.id))}
        if skills == ["Klingon"]:
            assert shortlisted == set()  # a saved skill nobody recognises matches nothing, as other filters do
        else:
            rejected = {
                i["title"] for i in user_api.get(f"{V}/jobs").json()["items"] if i["eligibility"] == "ineligible"
            }
            search = _titles(user_api, skills=",".join(skills), **({"skill_tiers": ",".join(tiers)} if tiers else {}))
            assert shortlisted == search - rejected, skills
        db.delete(cfg)
        db.commit()


def test_assistant_and_mcp_accept_skills(user_api, monkeypatch, db):
    tools = _tools(user_api, monkeypatch, db)
    assert "error" not in tools.run("search_jobs", {"skills": ["JS"]})
    assert "Unknown skills: Klingon" in tools.run("search_jobs", {"skills": ["Klingon"]})["error"]
    assert (
        tools.run("search_jobs", {"skills": ["python"] * 11})["error"]
        == "Too many skills: 11 given, at most 10 allowed."
    )


# ── Strict filtering of unknown facts (opt-in) ──────────────────────────────────────────────────
STRICT_LISTINGS = [
    ("Stated", "Full-time role, fully remote. Requirements: Python. 3+ years of experience. Salary ₹12 LPA.", {}),
    ("Unstated", "Great team.", {}),  # no type, work mode, experience, pay or skills
    (
        "Foreign Pay",
        "Full-time role, fully remote. Requirements: Python. 3+ years of experience. $150,000 per year.",
        {},
    ),
]


@pytest.mark.parametrize(
    "params",
    [
        {"employment_types": "full_time"},
        {"work_modes": "remote"},
        {"experience_levels": "3-5"},
        {"min_salary_lpa": 8},
        {"skills": "python"},
        {"posted_within_days": 30},
    ],
)
def test_strict_hides_only_jobs_that_do_not_state_the_filtered_fact(user_api, monkeypatch, params):
    _setup(user_api, monkeypatch, STRICT_LISTINGS)
    everything = {t for t, _, _ in STRICT_LISTINGS}
    if "posted_within_days" in params:  # test listings carry no posting date
        assert _titles(user_api, **params) == everything
        assert _titles(user_api, **params, strict_unknown="true") == set()
        return
    default = _titles(user_api, **params)
    strict = _titles(user_api, **params, strict_unknown="true")
    assert "Unstated" in default and "Unstated" not in strict  # off by default; opt-in hides it
    assert "Stated" in strict
    # Pay JobPilot can't compare is hidden only by strict filtering.
    assert ("Foreign Pay" in strict) is ("min_salary_lpa" not in params)
    assert "Foreign Pay" in default


def test_strict_without_filters_changes_nothing(user_api, monkeypatch):
    _setup(user_api, monkeypatch, STRICT_LISTINGS)
    assert _titles(user_api, strict_unknown="true") == _titles(user_api) == {t for t, _, _ in STRICT_LISTINGS}
    assert _titles(user_api, location="remote", strict_unknown="true") == {"Stated", "Foreign Pay"}


def test_strict_internship_level_still_matches_internships_without_stated_experience():
    from types import SimpleNamespace

    from app.domain import job_filters as jf

    intern = SimpleNamespace(is_internship=True, experience_min=None, experience_max=None)
    assert jf.experience_ok(intern, ["internship"], strict=True)
    assert not jf.experience_ok(intern, ["3-5"], strict=True) and jf.experience_ok(intern, ["3-5"])


def test_automation_strict_is_opt_in_and_validated(user_api, monkeypatch, db):
    from sqlalchemy import select

    from app.models import Application, AutomationConfig, User
    from app.services import automation as auto

    _setup(user_api, monkeypatch, STRICT_LISTINGS)
    prof = user_api.get(f"{V}/profile").json()["profile"]
    prof.update(employment_types=[], work_modes=[], preferred_locations=[], experience_levels=[])
    assert user_api.put(f"{V}/profile", json=prof).status_code == 200
    body = {"name": "S", "kind": "discovery", "interval_minutes": 60, "filters": {"employment_types": ["full_time"]}}
    created = user_api.post(f"{V}/automations", json=body).json()
    assert created["filters"]["strict_unknown"] is False  # the default keeps unstated types (approved in M4)
    user_api.post(f"{V}/automations/{created['id']}/pause")
    for bad in ("yes", 1, None):
        body["filters"] = {"strict_unknown": bad}
        assert user_api.post(f"{V}/automations", json=body).status_code == 400, bad

    user = db.scalar(select(User))
    results = {}
    for strict in (False, True, "true"):  # a hand-made non-boolean value never turns strict on
        db.query(Application).delete()
        cfg = AutomationConfig(
            user_id=user.id,
            name="D",
            kind="discovery",
            interval_minutes=60,
            state="active",
            filters={
                "min_score": 0,
                "notify_min_score": 0,
                "max_shortlist": 25,
                "employment_types": ["full_time"],
                "strict_unknown": strict,
            },
        )
        db.add(cfg)
        db.commit()
        auto.execute(db, user, "discovery", cfg, "manual")
        results[str(strict)] = {
            a.job.title for a in db.scalars(select(Application).where(Application.user_id == user.id))
        }
        db.delete(cfg)
        db.commit()
    rejected = {i["title"] for i in user_api.get(f"{V}/jobs").json()["items"] if i["eligibility"] == "ineligible"}
    assert results["False"] == results["true"] == _titles(user_api, employment_types="full_time") - rejected
    assert "Unstated" in results["False"] - rejected
    assert results["True"] == _titles(user_api, employment_types="full_time", strict_unknown="true") - rejected
    assert "Unstated" not in results["True"]


def test_assistant_strict_is_opt_in(user_api, monkeypatch, db):
    tools = _tools(user_api, monkeypatch, db)
    default = _found(tools.run("search_jobs", {"work_modes": ["remote"]}))
    strict = _found(tools.run("search_jobs", {"work_modes": ["remote"], "strict_unknown": True}))
    assert "Platform Engineer" in default and "Platform Engineer" not in strict
    assert "strict_unknown must be" in tools.run("search_jobs", {"strict_unknown": "yes"})["error"]


# ── Currency conversion only through a current, operator-supplied rate snapshot ─────────────────
FX_LISTINGS = [
    ("USD Role", "Full-time role. Requirements: Python. Salary USD 15,000 per year.", {}),
    ("Dollar Role", "Full-time role. Requirements: Python. Salary $15,000 per year.", {}),  # ambiguous "$"
    ("INR Role", "Full-time role. Requirements: Python. Salary ₹6 LPA.", {}),
    ("Euro Role", "Full-time role. Requirements: Python. Salary €20,000 per year.", {}),  # no EUR rate below
]


def _rates(monkeypatch, tmp_path, as_of, rates=None, raw=None):
    import json
    from datetime import date

    from app.config import get_settings
    from app.domain import fx

    path = tmp_path / "rates.json"
    data = {"source": "Synthetic test rates", "as_of": as_of.isoformat(), "rates_to_inr": rates or {"USD": 84.0}}
    path.write_text(raw if raw is not None else json.dumps(data))
    monkeypatch.setenv("JOBPILOT_FX_RATES_FILE", str(path))
    get_settings.cache_clear()
    fx._cache.clear()
    return date


def test_foreign_pay_without_a_rate_snapshot_is_never_compared(user_api, monkeypatch):
    _setup(user_api, monkeypatch, FX_LISTINGS)
    # 15,000 USD can't be compared without a rate: kept by default, hidden by strict, never converted.
    assert _titles(user_api, min_salary_lpa=8) == {"USD Role", "Dollar Role", "Euro Role"}
    assert _titles(user_api, min_salary_lpa=8, strict_unknown="true") == set()
    cards = {i["title"]: i for i in user_api.get(f"{V}/jobs").json()["items"]}
    assert all(c["pay_converted"] is None for c in cards.values())
    assert (cards["USD Role"]["salary_currency"], cards["USD Role"]["salary_max"]) == ("USD", 15_000)  # kept as listed


def test_a_fresh_snapshot_converts_and_says_how(user_api, monkeypatch, tmp_path):
    from datetime import date

    _rates(monkeypatch, tmp_path, date.today())
    _setup(user_api, monkeypatch, FX_LISTINGS)
    # 15,000 USD × 84 = ₹12.6 LPA: compared like INR pay. "$" and EUR (no rate) still aren't.
    assert _titles(user_api, min_salary_lpa=12) == {"USD Role", "Dollar Role", "Euro Role"}
    assert _titles(user_api, min_salary_lpa=13) == {"Dollar Role", "Euro Role"}
    assert _titles(user_api, min_salary_lpa=5, strict_unknown="true") == {"USD Role", "INR Role"}
    cards = {i["title"]: i for i in user_api.get(f"{V}/jobs").json()["items"]}
    assert cards["USD Role"]["pay_converted"] == {
        "annual_inr": 1_260_000,
        "note": f"Converted at 84 INR/USD (Synthetic test rates, {date.today().isoformat()}).",
    }
    assert cards["Dollar Role"]["pay_converted"] is None and cards["Euro Role"]["pay_converted"] is None
    assert cards["INR Role"]["pay_converted"] is None  # INR needs no conversion


@pytest.mark.parametrize("case", ["stale", "future", "invalid", "zero_rate", "no_source"])
def test_stale_future_or_invalid_snapshots_are_never_used(user_api, monkeypatch, tmp_path, case):
    import json
    from datetime import date, timedelta

    today = date.today()
    if case == "stale":
        _rates(monkeypatch, tmp_path, today - timedelta(days=30))
    elif case == "future":
        _rates(monkeypatch, tmp_path, today + timedelta(days=2))
    elif case == "invalid":
        _rates(monkeypatch, tmp_path, today, raw="{not json")
    elif case == "zero_rate":
        _rates(monkeypatch, tmp_path, today, rates={"USD": 0})
    else:
        _rates(monkeypatch, tmp_path, today, raw=json.dumps({"as_of": today.isoformat(), "rates_to_inr": {"USD": 84}}))
    _setup(user_api, monkeypatch, FX_LISTINGS)
    assert "USD Role" in _titles(user_api, min_salary_lpa=13)  # not converted, so kept as not comparable
    assert "USD Role" not in _titles(user_api, min_salary_lpa=5, strict_unknown="true")
    usd = next(i for i in user_api.get(f"{V}/jobs").json()["items"] if i["title"] == "USD Role")
    assert usd["pay_converted"] is None


def test_eligibility_never_converts_with_a_future_dated_snapshot():
    from datetime import date, timedelta

    from app.domain import fx

    table = fx.RateTable("Synthetic test rates", date.today() + timedelta(days=1), {"USD": 84.0})
    conv = fx.to_inr(1000, "USD", fx.FxContext(table, date.today(), 7))
    assert not conv.ok and conv.code == "FX_FUTURE_DATED" and conv.amount_inr is None
    assert fx.identify("$") is None and fx.identify("US$") == "USD"
