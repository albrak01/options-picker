"""Automated Sharia business-activity screen (فحص النشاط).

This is a first-pass, rule-based screen of what the company DOES, built from
the issuer's SIC code and its reference description. It is not a fatwa and
does not replace a Sharia board's list. The financial-ratio screens (debt,
interest income) are reported separately as information only.

Outcome:
  compliant      : no prohibited or doubtful activity detected
  doubtful       : mixed/ambiguous activity (hotels, media, weapons, hemp, SPAC, ...)
  non_compliant  : core activity is prohibited (alcohol, tobacco, gambling,
                   conventional banking/insurance, pork, adult, cannabis, ...)
  unknown        : no reference data available
"""
from __future__ import annotations

import re
from typing import Optional

NON_COMPLIANT_SIC = {
    # alcohol
    2080, 2082, 2083, 2084, 2085, 5180, 5181, 5182, 5813, 5921,
    # tobacco
    2100, 2110, 2111, 2120, 2121, 2130, 2131, 2140, 2141, 5194, 5993,
    # interest-based finance
    6021, 6022, 6029, 6035, 6036, 6099, 6111, 6141, 6153, 6159, 6162, 6163, 6172, 6189, 6199,
    # conventional insurance
    6311, 6321, 6324, 6331, 6351, 6361, 6399, 6411,
}
DOUBTFUL_SIC = {
    7011, 7990, 7993, 7996, 7999,          # hotels/casino hotels, amusement & recreation (includes casinos)
    2011, 2013,                            # meat packing / sausages (pork possible)
    3480, 3482, 3484, 3489,                # ordnance, small arms
    7812, 7819, 7822, 7829, 7830, 7832, 7841, 4832, 4833, 4841, 2721,   # film, cinema, broadcasting, periodicals
    6200, 6211, 6221, 6282, 6770, 6798,    # brokers, investment advice, blank checks (SPAC), REITs
}

NC_KEYWORDS = [
    "casino", "casinos", "gambling", "betting", "sportsbook", "igaming", "lottery", "lotteries", "wager", "wagering",
    "slot machine", "slot machines", "poker",
    "brewer", "brewers", "brewery", "breweries", "brewing company", "distiller", "distillers", "distillery", "distilleries",
    "winery", "wineries", "wine", "wines", "beer", "beers", "liquor", "liquors", "vodka", "whiskey", "whisky", "distilled spirits",
    "alcoholic beverages", "alcohol",
    "tobacco", "cigarette", "cigarettes", "cigar", "cigars", "vape", "vapes", "vaping", "e-cigarette", "e-cigarettes", "nicotine",
    "pork", "adult entertainment", "pornography", "pornographic", "escort service", "escort services", "strip club", "strip clubs",
    "marijuana", "cannabis", "thc", "psilocybin", "psychedelic", "psychedelics",
    "commercial bank", "commercial banks", "bank holding", "bank holding company", "savings bank", "savings and loan", "credit union",
    "mortgage lender", "mortgage lending", "consumer lending", "consumer loans", "payday loans", "installment loans",
    "buy now, pay later", "buy now pay later", "interest income", "life insurance", "insurance company", "insurance holding",
    "reinsurance", "annuity", "annuities",
]
DOUBT_KEYWORDS = [
    "hotel", "hotels", "resort", "resorts", "airline", "airlines", "cruise", "cruises", "nightclub", "nightclubs", "music",
    "feature films", "motion pictures", "movie", "movies", "cinema", "cinemas", "broadcasting", "television",
    "defense", "defence", "defense contractor", "defense industry", "ammunition", "firearm", "firearms", "weapon", "weapons", "missile", "missiles",
    "hemp", "cbd", "brokerage", "broker-dealer", "lending platform", "crypto exchange", "bitcoin", "blank check", "shell company",
    "spac", "special purpose acquisition", "restaurant", "restaurants", "bar and grill",
]

LABEL_AR = {
    "compliant": "شرعي (النشاط)",
    "doubtful": "مختلط / مشكوك",
    "non_compliant": "غير شرعي",
    "unknown": "غير معروف (لا بيانات)",
}
ICON = {"compliant": "🕌", "doubtful": "⚠️", "non_compliant": "⛔", "unknown": "❔"}


def _hits(text: str, words: list[str]) -> list[str]:
    """Whole-word matching so 'thc' never matches 'healthcare' and 'spac' never matches 'spacecraft'."""
    t = re.sub(r"\s+", " ", text.lower())
    out = []
    for w in words:
        if re.search(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", t):
            out.append(w)
    return out


def screen(details: Optional[dict]) -> dict:
    """details: Massive /v3/reference/tickers/{t} results (name, description, sic_code, sic_description)."""
    if not details:
        return {"status": "unknown", "reasons": [], "sic_code": None, "sic_description": None, "label": LABEL_AR["unknown"]}
    name = str(details.get("name") or "")
    desc = str(details.get("description") or "")
    sic_desc = str(details.get("sic_description") or "")
    try:
        sic = int(str(details.get("sic_code") or "").strip() or 0)
    except ValueError:
        sic = 0
    reasons: list[str] = []
    status = "compliant"

    strong_text = f"{name} {sic_desc}"
    nc_strong = _hits(strong_text, NC_KEYWORDS)
    nc_desc = [w for w in _hits(desc, NC_KEYWORDS) if w not in nc_strong]
    doubt_hits = _hits(f"{strong_text} {desc}", DOUBT_KEYWORDS)

    if sic in NON_COMPLIANT_SIC:
        status = "non_compliant"
        reasons.append(f"القطاع (SIC {sic}): {sic_desc or 'نشاط محظور'}")
    elif nc_strong:
        status = "non_compliant"
        reasons.append("الاسم/القطاع يشير إلى نشاط محظور: " + "، ".join(nc_strong[:3]))
    elif len(nc_desc) >= 2:
        status = "non_compliant"
        reasons.append("وصف النشاط يذكر: " + "، ".join(nc_desc[:3]))
    elif nc_desc:
        status = "doubtful"
        reasons.append("وصف النشاط يذكر كلمة تحتاج تدقيقاً: " + nc_desc[0])
    if status == "compliant" and (sic in DOUBTFUL_SIC or doubt_hits):
        status = "doubtful"
        if sic in DOUBTFUL_SIC:
            reasons.append(f"قطاع مختلط (SIC {sic}): {sic_desc or ''}".strip())
        if doubt_hits:
            reasons.append("كلمات تحتاج تدقيقاً: " + "، ".join(doubt_hits[:3]))
    if status == "compliant" and not (sic or desc or sic_desc):
        status = "unknown"
    return {"status": status, "reasons": reasons, "sic_code": sic or None, "sic_description": sic_desc or None,
            "label": LABEL_AR[status]}


def format_line(result: dict, net_debt_pct: Optional[float] = None) -> str:
    st = result["status"]
    line = f"{ICON[st]} الفحص الشرعي للنشاط: <b>{LABEL_AR[st]}</b>"
    if result.get("sic_description"):
        line += f" | القطاع: {result['sic_description']}"
    if result.get("reasons"):
        line += " | " + "؛ ".join(result["reasons"][:2])
    if net_debt_pct is not None:
        verdict = "ضمن الحد الشائع 30%" if net_debt_pct <= 30 else "يتجاوز الحد الشائع 30%"
        line += f"\n💰 صافي الدين ≈ {net_debt_pct:.0f}% من القيمة السوقية ({verdict})"
    return line


def passes(status: str, mode: str) -> bool:
    """mode: off | lenient (reject non_compliant) | strict (reject doubtful and unknown too)."""
    if mode == "off":
        return True
    if mode == "strict":
        return status == "compliant"
    return status != "non_compliant"
