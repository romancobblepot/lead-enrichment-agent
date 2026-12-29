"""Pure functions: turn an Apollo record into a lead, qualify it and score it."""
from __future__ import annotations

import re

LABELS = {
    "title": "Title rating", "seniority": "Seniority", "market": "Market", "phone": "Phone",
    "email": "Email", "employees": "Size", "naics": "NAICS", "sic": "SIC", "location": "Priority state",
    "revenue": "Revenue", "founded": "Established",
}
SENIORITY = {"owner": 1.0, "founder": 1.0, "c_suite": 0.9, "partner": 0.9, "vp": 0.8, "head": 0.8,
             "director": 0.8, "manager": 0.6, "senior": 0.5, "entry": 0.3, "intern": 0.1}
NAICS_WANTED = ("62", "54194", "4461", "456")
# Company keywords often mention charitable giving, so "charity" only counts in the company name.
NONPROFIT_WORDS = re.compile(r"\b(non[- ]?profit|not[- ]for[- ]profit|501\s?\(?c\)?)\b", re.I)
CHARITY_NAME = re.compile(r"\b(charity|charities|charitable)\b", re.I)


def _number(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# Narrow on purpose: "College Park Chiropractic" or "University Animal Hospital" are private practices.
# Schools and government that slip past are caught by industry code after enrichment.
INSTITUTIONS = re.compile(
    r"\b(university of|college of|county of|county health|state university|school district|public schools|"
    r"high school|health system|humane society|department of|veterans affairs|va medical|"
    r"u\.?s\.? (army|navy|air force)|kaiser permanente)\b|\buniversity$", re.I)


def is_institution(company: str) -> bool:
    """Schools, government and large health systems: they do not buy from a supplement supplier."""
    return bool(INSTITUTIONS.search(company or ""))


def to_lead(person: dict) -> dict:
    org = person.get("organization") or {}
    phone = org.get("phone") or (org.get("primary_phone") or {}).get("number") or ""
    name = person.get("name") or f"{person.get('first_name') or ''} {person.get('last_name') or ''}"
    return {
        "name": name.strip(),
        "title": person.get("title") or "",
        "company": org.get("name") or "",
        "email": (person.get("email") or "").strip(),
        "city": person.get("city") or "",
        "state": person.get("state") or "",
        "data": {
            "email_status": person.get("email_status") or "",
            "catchall": bool(person.get("email_domain_catchall")),
            "seniority": person.get("seniority") or "",
            "country": person.get("country") or "",
            "linkedin": person.get("linkedin_url") or "",
            "phone": phone,
            "website": org.get("website_url") or "",
            "industry": org.get("industry") or "",
            "keywords": [str(k).lower() for k in org.get("keywords") or []],
            "employees": _number(org.get("estimated_num_employees")),
            "revenue": _number(org.get("organization_revenue") or org.get("annual_revenue")),
            "founded": _number(org.get("founded_year")),
            "naics": [str(c) for c in org.get("naics_codes") or []],
            "sic": [str(c) for c in org.get("sic_codes") or []],
        },
    }


def is_nonprofit(lead: dict) -> bool:
    d = lead["data"]
    industry = d["industry"].lower()
    if "nonprofit" in industry or "non-profit" in industry or "philanthropy" in industry:
        return True
    if any(c.startswith("813") for c in d["naics"]) or any(c.startswith(("83", "86")) for c in d["sic"]):
        return True
    if NONPROFIT_WORDS.search(" ".join([lead["company"], *d["keywords"]])) or CHARITY_NAME.search(lead["company"]):
        return True
    host = re.sub(r"^https?://", "", d["website"].lower()).split("/")[0]
    return host.endswith(".org") and any(w in lead["company"].lower() for w in ("foundation", "community health"))


def disqualify_reason(lead: dict, *, exclude_nonprofits: bool, allow_catchall: bool,
                      max_employees: int = 0) -> str:
    d = lead["data"]
    if not lead["email"] or "@" not in lead["email"]:
        return "no email"
    if d["email_status"] != "verified":
        return "email not verified"
    if d["catchall"] and not allow_catchall:
        return "catch-all email domain"
    if d["country"] and d["country"] not in ("United States", "US", "USA"):
        return "outside the United States"
    if exclude_nonprofits and is_nonprofit(lead):
        return "non-profit"
    if exclude_nonprofits and (is_institution(lead["company"])
                               or any(c.startswith(("6111", "6112", "6113", "92")) for c in d["naics"])):
        return "school, government or health system"
    if max_employees and (d["employees"] or 0) > max_employees:
        return "organisation too large"
    return ""


def _values(lead: dict, rating: int, priority_state: str) -> dict[str, float]:
    d = lead["data"]
    keywords = set(d["keywords"])
    employees, revenue, founded = d["employees"], d["revenue"], d["founded"]
    if "b2b" in keywords:
        market = 1.0
    elif "b2c" in keywords or "d2c" in keywords:
        market = 0.75
    elif "saas" in keywords:
        market = 0.25
    else:
        market = 0.5
    if not employees:
        size = 0.4
    else:
        size = 1.0 if employees <= 10 else 0.8 if employees <= 50 else 0.5 if employees <= 200 else 0.2
    title = lead["title"].lower()
    seniority = SENIORITY.get(d["seniority"], 0.4)
    if re.search(r"\b(owner|founder)\b", title):
        seniority = 1.0
    return {
        "title": max(0, min(rating, 10)) / 10,
        "seniority": seniority,
        "market": market,
        "phone": 1.0 if d["phone"] else 0.0,
        "email": (0.7 if d["catchall"] else 1.0) if d["email_status"] == "verified" else 0.0,
        "employees": size,
        "naics": 1.0 if any(c.startswith(NAICS_WANTED) for c in d["naics"]) else 0.0,
        "sic": 1.0 if any(c.startswith(("80", "5912", "0742", "5499")) for c in d["sic"]) else 0.0,
        "location": 1.0 if priority_state and lead["state"].lower() == priority_state.lower() else 0.0,
        "revenue": 0.4 if not revenue else 1.0 if revenue >= 1_000_000 else 0.6,
        "founded": 0.4 if not founded else 1.0 if founded <= 2021 else 0.5,
    }


def score(lead: dict, rating: int, weights: dict[str, float], priority_state: str) -> tuple[float, str]:
    """Return (score out of 100, human-readable breakdown of the points earned)."""
    values = _values(lead, rating, priority_state)
    total = sum(max(0, weights.get(k, 0)) for k in values)
    if total <= 0:
        return 0.0, "all weights are zero"
    points = {k: 100 * max(0, weights.get(k, 0)) * v / total for k, v in values.items()}
    parts = [f"{LABELS[k]} +{p:.0f}" for k, p in sorted(points.items(), key=lambda i: -i[1]) if p >= 0.5]
    return round(sum(points.values()), 1), ", ".join(parts)


def prescore(person: dict, rating: int) -> float:
    """Rank free search results, before any credit is spent."""
    org = person.get("organization") or {}
    phone = person.get("has_direct_phone") == "Yes" or bool(org.get("has_phone"))
    owner = bool(re.search(r"\b(owner|founder|director)\b", (person.get("title") or "").lower()))
    return rating * 10 + (10 if phone else 0) + (5 if owner else 0)
