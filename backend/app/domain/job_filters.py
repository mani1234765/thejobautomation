"""Discovery filters, shared by job search and discovery automations so both read a listing the same way.

Filters only decide what is shown or shortlisted. They never change, override or recompute an eligibility
decision. A listing that doesn't state the filtered fact stays included and is shown as "Not stated", so
missing information never hides a job:

| Filter            | Included                                                                          |
|-------------------|-----------------------------------------------------------------------------------|
| employment type   | the listing's type is selected, or the type isn't stated                          |
| work mode         | the arrangement is selected, or it isn't stated                                   |
| experience level  | the stated range overlaps a selected level, or experience isn't stated            |
| minimum pay (LPA) | annual INR pay reaches it, or pay, currency or a yearly/monthly period isn't known |
|                   | (foreign pay is converted only with a current operator-supplied rate; see fx.py)   |
| posted within     | posted inside the window, or the posting date isn't stated (applied in the query) |
| location          | the location names a wanted place (any city alias), or "remote" and the role is remote |
| skills            | a wanted skill is in a selected tier (default: required or preferred), or no skills were read |

With strict filtering (opt-in, off by default) each active filter also hides listings that don't state its fact,
including pay that can't be compared (not INR, or not yearly or monthly). Location is unaffected: a location
filter already asks for a stated place.

An internship-flagged listing counts as "internship" everywhere, as it does in the eligibility rules.

Location and work mode are separate facts. "Remote" as a location means remote work: the parsed work mode
decides it, and the location text is read only when the listing states no work mode. A job without a location
doesn't match a city, because a place filter asks where the job is; that restriction is unchanged.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Protocol

from app.domain import fx, taxonomy
from app.domain.job_parsing import EMPLOYMENT_TYPES
from app.domain.locations import mentions_city

LAKH = 100_000
WORK_MODES = ("remote", "hybrid", "onsite")
# Experience levels as (lowest, highest) years. "internship" also matches internship-flagged listings.
EXPERIENCE_LEVELS: dict[str, tuple[float, float]] = {
    "fresher": (0, 0),
    "internship": (0, 1),
    "0-1": (0, 1),
    "1-2": (1, 2),
    "2-3": (2, 3),
    "3-5": (3, 5),
    "5+": (5, 99),
}
# Where in a listing a wanted skill may appear. Without a choice, required and preferred skills count, as before;
# skills a listing only mentions count when asked for.
SKILL_TIERS = ("required", "preferred", "mentioned")
DEFAULT_SKILL_TIERS = ("required", "preferred")
MAX_SKILLS, MAX_SKILL_LENGTH = 10, 60
CHOICES: dict[str, tuple[str, ...]] = {
    "employment_types": EMPLOYMENT_TYPES,
    "work_modes": WORK_MODES,
    "experience_levels": tuple(EXPERIENCE_LEVELS),
    "skill_tiers": SKILL_TIERS,
}


class Listing(Protocol):
    employment_type: str | None
    is_internship: bool
    work_mode: str | None
    experience_min: float | None
    experience_max: float | None
    salary_max: float | None
    salary_currency: str | None
    salary_period: str | None
    location: str | None
    required_skills: list[str] | None
    preferred_skills: list[str] | None
    mentioned_skills: list[str] | None


class InvalidFilter(ValueError):
    def __init__(
        self,
        name: str,
        bad: Iterable[str],
        allowed: Iterable[str],
        hint: str | None = None,
        *,
        message: str | None = None,
    ) -> None:
        self.name, self.bad, self.allowed = name, sorted(bad), list(allowed)
        super().__init__(
            message or f"Unknown {name}: {', '.join(self.bad)}. {hint or 'Allowed: ' + ', '.join(self.allowed)}."
        )


def choices(name: str, values: Any) -> list[str]:
    """Validate a multiple-choice filter from a client. A single string counts as one value (older clients);
    duplicates are dropped and order kept. Raises InvalidFilter naming the unknown values."""
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
        raise InvalidFilter(name, [repr(values)], CHOICES[name])
    bad = {v for v in values if v not in CHOICES[name]}
    if bad:
        raise InvalidFilter(name, bad, CHOICES[name])
    return list(dict.fromkeys(values))


def stored_choices(name: str, values: Any) -> tuple[list[str], list[str]]:
    """Read a multiple-choice filter saved earlier, without failing: (known values, unrecognised values)."""
    if values is None:
        return [], []
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, list):
        return [], [repr(values)]
    known = [v for v in values if isinstance(v, str) and v in CHOICES[name]]
    return list(dict.fromkeys(known)), sorted({str(v) for v in values} - set(known))


def employment_kind(job: Listing) -> str | None:
    return "internship" if job.is_internship else job.employment_type


# Every check below keeps a listing that doesn't state the filtered fact, unless `strict` is set: the user then asked
# to hide those ("hide Not stated"). Strict is never the default anywhere.


def employment_ok(job: Listing, types: list[str], *, strict: bool = False) -> bool:
    kind = employment_kind(job)
    return not types or (kind is None and not strict) or kind in types


def work_mode_ok(job: Listing, modes: list[str], *, strict: bool = False) -> bool:
    return not modes or (job.work_mode is None and not strict) or job.work_mode in modes


def experience_ok(job: Listing, levels: list[str], *, strict: bool = False) -> bool:
    if not levels:
        return True
    if "internship" in levels and job.is_internship:
        return True
    if job.experience_min is None:
        return not strict
    lo_job = job.experience_min
    hi_job = job.experience_max if job.experience_max is not None else lo_job + 2
    for lv in levels:
        lo, hi = EXPERIENCE_LEVELS[lv]
        if lo_job <= hi and hi_job >= lo:
            return True
    return False


@dataclass(frozen=True)
class PayComparison:
    annual_inr: float
    note: str | None = None  # how foreign pay was converted (rate, source, date); None for pay listed in INR


def pay_comparison(job: Listing, fxc: fx.FxContext | None = None) -> PayComparison | None:
    """The top of the listing's pay as annual INR, or None when it can't be known without guessing: no pay, a
    currency that isn't identified (a bare "$" never is), a period that isn't yearly or monthly, or foreign pay
    without a current rate from the operator's snapshot (see domain.fx). Rates are never invented."""
    if job.salary_max is None or job.salary_period not in ("year", "month"):
        return None
    currency = fx.identify(job.salary_currency)
    if currency is None:
        return None
    annual = job.salary_max * 12 if job.salary_period == "month" else job.salary_max
    if currency == "INR":
        return PayComparison(annual)
    conv = fx.to_inr(annual, currency, fxc)
    return PayComparison(conv.amount_inr, conv.note) if conv.ok and conv.amount_inr is not None else None


def annual_inr_max(job: Listing, fxc: fx.FxContext | None = None) -> float | None:
    c = pay_comparison(job, fxc)
    return c.annual_inr if c else None


def pay_ok(job: Listing, min_lpa: float | None, *, strict: bool = False, fxc: fx.FxContext | None = None) -> bool:
    if min_lpa is None:
        return True
    annual = annual_inr_max(job, fxc)
    return (annual is None and not strict) or (annual is not None and annual >= min_lpa * LAKH)


# Location wording that means "remote work" rather than a place.
REMOTE_TERMS = frozenset({"remote", "wfh", "work from home", "remote work"})


def is_remote(job: Listing) -> bool:
    """The one rule for "is this a remote role": the parsed work mode, or, only when the listing states none,
    a location that says remote."""
    if job.work_mode is not None:
        return job.work_mode == "remote"
    return bool(re.search(r"\bremote\b", job.location or "", re.I))


def location_ok(job: Listing, wanted: list[str]) -> bool:
    """Any of the wanted places: a remote term matches a remote role; anything else matches the location text
    (case-insensitive) or a city by any of its aliases ("Bangalore" finds "Bengaluru")."""
    terms = [t for t in (" ".join(w.lower().split()) for w in wanted) if t]
    if not terms:
        return True  # blank entries are no filter
    loc = (job.location or "").lower()
    for term in terms:
        if term in REMOTE_TERMS:
            if is_remote(job):
                return True
        elif term in loc or mentions_city(job.location, term):
            return True
    return False


_SKILL_HINT = "Use skill names JobPilot recognises (aliases such as JS or k8s are fine)"


def skill_names(values: Any) -> list[str]:
    """Validate requested skills: at most MAX_SKILLS names of at most MAX_SKILL_LENGTH characters, each resolved to
    its canonical name ("js" → "JavaScript"). Listing skills are always canonical names, so a name the skills
    list doesn't know could never match and is rejected rather than silently matching nothing."""
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
        raise InvalidFilter("skills", [repr(values)], [], "Send a list of skill names")
    names = [v.strip() for v in values if v.strip()]
    if len(names) > MAX_SKILLS:
        raise InvalidFilter(
            "skills", names, [], message=f"Too many skills: {len(names)} given, at most {MAX_SKILLS} allowed."
        )
    if too_long := [n for n in names if len(n) > MAX_SKILL_LENGTH]:
        shown = ", ".join(f"“{n[:20]}…” ({len(n)} characters)" for n in too_long)
        raise InvalidFilter(
            "skills", too_long, [], message=f"Skill names can be at most {MAX_SKILL_LENGTH} characters: {shown}."
        )
    canonical = {n: taxonomy.canonicalize(n) for n in names}
    if bad := {n for n, c in canonical.items() if c is None}:
        raise InvalidFilter("skills", bad, [], _SKILL_HINT)
    return list(dict.fromkeys(c for c in canonical.values() if c))


def stored_skill_names(values: Any) -> tuple[list[str], list[str]]:
    """Skills saved earlier, read without failing: (canonical names, unrecognised values)."""
    if values is None:
        return [], []
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, list):
        return [], [repr(values)]
    known = [c for v in values if isinstance(v, str) and (c := taxonomy.canonicalize(v))]
    unknown = sorted({str(v) for v in values if not (isinstance(v, str) and taxonomy.canonicalize(v))})
    return list(dict.fromkeys(known)), unknown


def skills_stated(job: Listing) -> bool:
    """Whether JobPilot read any skills from the listing. None of them read is not evidence the job needs none."""
    return bool(job.required_skills or job.preferred_skills or job.mentioned_skills)


def skills_ok(job: Listing, skills: list[str], tiers: list[str] | None = None, *, strict: bool = False) -> bool:
    if not skills:
        return True
    if not skills_stated(job):
        return not strict
    tiers = list(tiers or DEFAULT_SKILL_TIERS)
    found = {
        s.lower()
        for tier, names in (
            ("required", job.required_skills),
            ("preferred", job.preferred_skills),
            ("mentioned", job.mentioned_skills),
        )
        if tier in tiers
        for s in names or []
    }
    if any(s.lower() in found for s in skills):
        return True
    # Mentioned skills weren't read for listings last synced before they were tracked: unknown, not absent.
    return "mentioned" in tiers and job.mentioned_skills is None and not strict
