"""Default segments and scoring weights, from the client's brief."""
from __future__ import annotations

_LEADERS = ["owner", "founder", "medical director", "clinic director", "practice manager"]


def _person(name: str, rating: int, *titles: str) -> dict:
    return {"name": name, "rating": rating, "titles": list(titles), "keywords": []}


def _business(name: str, rating: int, titles: list[str], *keywords: str) -> dict:
    return {"name": name, "rating": rating, "titles": list(titles), "keywords": list(keywords)}


DEFAULT_SEGMENTS = [
    _person("Functional Medicine Physicians", 10, "functional medicine physician", "functional medicine doctor",
            "functional medicine practitioner"),
    _person("Naturopathic Doctors", 10, "naturopathic doctor", "naturopathic physician", "naturopath",
            "nd", "naturopathic medical doctor", "naturopathic doctor (nd)"),
    _person("Integrative Medicine Practitioners", 9, "integrative medicine physician",
            "integrative medicine practitioner", "integrative health practitioner",
            "integrative medicine doctor", "integrative physician", "integrative medicine", "integrative medicine provider", "integrative medicine nurse practitioner"),
    _person("Chiropractors", 10, "chiropractor", "doctor of chiropractic"),
    _person("Gastroenterologists", 10, "gastroenterologist"),
    _business("Nutritionists", 8, ["nutritionist", "clinical nutritionist"], "nutrition counseling", "wellness",
              "health", "wellness & fitness", "functional medicine", "integrative medicine"),
    _person("Registered Dietitians", 8, "registered dietitian", "registered dietitian nutritionist"),
    _person("Holistic Nutritionists", 9, "holistic nutritionist",
            "holistic nutrition coach", "holistic nutrition consultant", "holistic health practitioner", "certified holistic nutritionist", "functional nutritionist"),
    _person("Lifestyle Medicine Physicians", 7, "lifestyle medicine physician",
            "lifestyle medicine doctor", "lifestyle medicine specialist", "director of lifestyle medicine"),
    _person("Sports Medicine Physicians", 10, "sports medicine physician"),
    _person("Sports Dietitians", 10, "sports dietitian", "sports nutritionist"),
    _person("Physical Therapists", 7, "physical therapist"),
    _person("Strength & Conditioning Coaches", 8, "strength and conditioning coach"),
    _person("Athletic Trainers", 7, "athletic trainer"),
    _person("Physiatrists", 9, "physiatrist",
            "physical medicine and rehabilitation physician", "pm&r physician", "interventional physiatrist"),
    _person("Anti-aging Medicine Physicians", 7,
            "anti-aging physician", "anti aging physician", "longevity physician", "longevity medicine physician", "regenerative medicine physician", "age management physician"),
    _person("Veterinarians", 9, "veterinarian"),
    _person("Equine Veterinarians", 10, "equine veterinarian",
            "equine vet", "equine practitioner", "equine sports medicine veterinarian", "equine surgeon"),
    _person("Animal Nutritionists", 8, "animal nutritionist"),
    _business("Supplement Retailers", 9, ["owner", "store manager", "general manager"], "vitamin store",
              "health food store", "supplement store", "vitamins & supplements"),
    {**_business("Practitioner Supplement Dispensaries", 9, _LEADERS, "functional medicine",
                 "naturopathic medicine", "compounding pharmacy"), "max_size": 50},
    _business("Integrative Health Centers", 8, _LEADERS, "integrative medicine", "integrative health"),
    _business("Specialty Nutrition Clinics", 7, _LEADERS, "nutrition clinic", "nutrition counseling"),
    _person("Dermatologists", 9, "dermatologist"),
    _person("Immunologists", 8,
            "allergist", "allergist immunologist", "allergist/immunologist", "clinical immunologist", "allergy and immunology physician"),
    _person("Internal Medicine Physicians", 7, "internal medicine physician", "internist"),
]

# The brief weighted title, seniority, location, phone, market segment, employees, revenue, founded and email.
# NAICS and SIC weights were not given; 2 and 1 are our assumption.
DEFAULT_WEIGHTS = {
    "title": 4,
    "seniority": 4,
    "market": 4,
    "phone": 3,
    "email": 3,
    "employees": 2,
    "naics": 2,
    "sic": 1,
    "location": 1,
    "revenue": 1,
    "founded": 1,
}
