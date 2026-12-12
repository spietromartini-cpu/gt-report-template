"""
GT Infrastructure & Capital — GRID Dossier (Commercial / Industrial & Logistics)
GRID = Geospatial Risk & Investment Decisioning · GRID Engine (Software) · GRID Value Model (Bewertungsmethode)
Entscheidungslogik (v4.0, 11.12.2026): VETO (Veto-Prüfung), MAO (maximales Gebot) und Risikoschicht (Zielerreichung,
Expected Shortfall). Der TRI ist nur noch beschreibend. Ältere Ergebnisse (v3.x) werden weiter gerendert.

POST /generate-dossier  (Header x-api-key = DOSSIER_API_KEY, Pflicht)
Body: multipart/form-data mit den Feldern engine (= renderEngineJson aus /api/engine mode "dossier")
      und texts (= Antworttext von Gemini), oder JSON {"engine": …, "texts": …} (Objekt oder JSON-Text).

- Zahlen kommen ausschließlich aus engine.resultJson (deterministische GRID Engine).
- Beschriftungen der Prüfpunkte (engine.labels) und Kundenangaben (engine.answers) kommen von der Engine.
- Texte kommen aus Gemini; sie werden als reiner Text behandelt (Jinja2-Autoescape),
  in Absätze geteilt und an Satzgrenzen gekürzt, damit nichts über den Seitenrand läuft.
"""
import hmac
import io
import json
import os
import re
from datetime import datetime, timezone

from flask import jsonify, request, send_file
from jinja2 import Environment, FileSystemLoader, select_autoescape

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TEMPLATE_NAME = "dossier_grid.html"

_env = Environment(
    loader=FileSystemLoader(BASE_DIR),
    autoescape=select_autoescape(["html"]),
    trim_blocks=True,
    lstrip_blocks=True,
)

# Maximale Zeichen je Textfeld (passend zum Seitenlayout, mit Reserve)
TEXT_LIMITS = {
    "macro_analysis": 1650,
    "spatial_analysis": 1250,
    "income_analysis": 1150,   # v3.4
    "asset_quality": 1050,     # v3.4
    "ownership_layers": 1500,
    "value_gap_analysis": 1100,
    "risk_commentary": 1150,
    "recommendation": 900,
    "narrative": 1000,  # je Absatz
}

VERDICT = {
    "GO": ("PROCEED", "#15803D", "30pt"),
    "CAUTION": ("CAUTION", "#B45309", "30pt"),
    "NO_GO_PRICE": ("NOT AT THIS PRICE", "#B91C1C", "22pt"),
    "VETO": ("VETO", "#B91C1C", "38pt"),
    "INCOMPLETE": ("DATA INCOMPLETE", "#B45309", "22pt"),
}

ASSET = {"COM": "Commercial", "IND": "Industrial & Logistics"}
SIGNAL = {"ABOVE_MARKET": ("ABOVE MARKET", "#B91C1C"), "IN_LINE": ("IN LINE WITH MARKET", "#B45309"), "BELOW_MARKET": ("BELOW MARKET", "#15803D")}
STRATEGY = {"core": "Core", "core_plus": "Core+", "value_add": "Value-add", "opportunistic": "Opportunistic"}
PROFILE = {"private": "Private / Family Office", "institutional": "Institutional", "retail": "Retail"}
THEORY = {
    "COM": ("Location Economics", "Location economics &middot; Alonso / Glaeser / Sassen"),
    "IND": ("Location and Flows", "Location and flows &middot; Weber / Castells / Rodrigue"),
}
SCORE_PARTS = {  # v4.0; bei älteren Ergebnissen gelten die Höchstwerte aus result.score.max
    "COM": [("transit", "Public transport (1 km)", 40), ("metro", "Metro distance", 20), ("certification", "ESG certification", 20),
            ("energy", "Energy class", 20)],
    "IND": [("route", "Truck route to motorway", 29), ("clearHeight", "Clear height (critical)", 17), ("floorLoad", "Floor load (critical)", 11),
            ("docks", "Docks per 1,000 m² (critical)", 11), ("yard", "Yard depth", 11), ("power", "Power capacity", 11),
            ("esfr", "ESFR sprinklers", 10)],
}
TRI_LABELS = [("H", "Ownership history density"), ("J", "Legal friction"), ("K", "Cadastre quality"),
              ("D", "Technical documentation"), ("SRI", "Seismic residual risk")]
CODE_LABELS = {
    "PROFILE_NOT_ELIGIBLE": "Profile not eligible for this asset class",
    "DUAL_OWNERSHIP": "Conflicting ownership titles",
    "SEISMIC_RS1": "Seismic class RS I (renting and use restrictions, Law 212/2022)",
    "SEISMIC_RS2_COMMERCIAL": "Seismic class RS II (commercial)",
    "LEGAL_PROCEEDINGS": "In-kind restitution claim or supreme court proceedings",
    "ISU_MISSING": "Fire safety permit (ISU) missing",
    "PUZ_INCOMPATIBLE": "Zoning (PUZ) incompatible",
    "HGV_ACCESS_RESTRICTED": "Access below 40 t",
    "HGV_CLEARANCE_TOO_LOW": "Clearance below 4.20 m",
    "RIGHT_OF_WAY_MISSING": "No registered right of way",
    "TRI_ABOVE_PROFILE_LIMIT": "Title risk above profile limit",
    "ISU_UNKNOWN": "Fire safety permit status unknown",
    "PUZ_UNKNOWN": "Zoning status unknown",
    "HGV_ACCESS_UNKNOWN": "Heavy-goods access unknown",
    "RIGHT_OF_WAY_UNKNOWN": "Right of way unknown",
    "SEISMIC_UNKNOWN": "Seismic classification unknown",
    "EVR_PRIORITY_HIGH": "Pre-1978 building without seismic classification: structural audit priority",
    "MEPS_EXPOSURE_NO_CAPEX": "Energy class F/G without retrofit budget (EU minimum standards)",
    "PARAMS_CALIBRATED_FOR_RO_ONLY": "Parameters calibrated for Romania only",
    "HGV_RESTRICTION_NEARBY": "Possible weight/height restriction on roads near the site (OpenStreetMap): verify truck route",
    "ROUTE_NOT_VERIFIED": "Truck route to motorway not verified (straight-line distance only)",
    "DATA_SOURCE_UNAVAILABLE": "An external data source did not respond; affected values were not estimated",
    "PASSING_RENT_ABOVE_PRIME": "Passing rent above the prime market rent in broker data",
    "ERV_CAPPED_AT_PRIME_RENT": "Market rent capped at the prime rent in broker data",
    "YIELD_REGIONAL_UNCALIBRATED": "Yields calibrated for Bucharest offices only; result capped at Caution",
    "YIELD_SEGMENT_UNCALIBRATED": "Yields calibrated for offices; result capped at Caution",
    "BUILDING_TAX_NOT_PROVIDED": "Local building tax not provided; not included in costs",
    "DOCKS_UNKNOWN": "Number of docks", "YARD_UNKNOWN": "Yard depth", "POWER_UNKNOWN": "Power capacity",
    "ROUTE_UNKNOWN": "Truck route to motorway", "CLEAR_HEIGHT_UNKNOWN": "Clear height", "FLOOR_LOAD_UNKNOWN": "Floor load",
    "TRANSIT_UNKNOWN": "Public transport count", "METRO_DISTANCE_UNKNOWN": "Metro distance",
    "ENERGY_CLASS_UNKNOWN": "Energy class", "COVENANT_UNKNOWN": "Tenant covenant",
}
GATE_CHECKS = [  # (Label, Veto-/Prüf-Codes, Lücken-Codes, nur für Assetklasse)
    ("Ownership title", ["DUAL_OWNERSHIP"], None, None),
    ("Court / restitution", ["LEGAL_PROCEEDINGS"], None, None),
    ("Building right (superficies)", ["SUPERFICIES"], ["SUPERFICIES_TERM_UNKNOWN"], None),
    ("Technical knock-out (height, floor load, docks)", ["TECH_KO"], ["CLEAR_HEIGHT_UNKNOWN", "FLOOR_LOAD_UNKNOWN", "DOCKS_UNKNOWN"], "IND"),
    ("Land book & third-party rights", ["NOT_IN_LAND_BOOK", "THIRD_PARTY_RIGHTS"], ["LEGAL_UNKNOWN"], None),
    ("Building permit & works", ["PERMIT_MISSING", "UNPERMITTED_WORKS"], ["PERMIT_UNKNOWN"], None),
    ("Seismic class", ["SEISMIC_RS1", "SEISMIC_RS2_COMMERCIAL"], ["SEISMIC_UNKNOWN"], None),
    ("Fire safety permit (ISU)", ["ISU_MISSING"], ["ISU_UNKNOWN"], None),
    ("Zoning (PUZ)", ["PUZ_INCOMPATIBLE"], ["PUZ_UNKNOWN", "PUZ_PENDING"], None),
    ("Agricultural land pre-emption", ["AGRI_LAND_PREEMPTION"], None, None),
    ("Contamination", ["CONTAMINATION_REMEDIATION"], None, None),
    ("Heavy-goods access", ["HGV_ACCESS_RESTRICTED", "HGV_CLEARANCE_TOO_LOW", "BRIDGE_RESTRICTION"], ["HGV_ACCESS_UNKNOWN"], "IND"),
    ("Right of way", ["RIGHT_OF_WAY_MISSING"], ["RIGHT_OF_WAY_UNKNOWN"], "IND"),
    ("Title risk vs. profile limit", ["TRI_ABOVE_PROFILE_LIMIT"], None, None),
    ("Investor profile", ["PROFILE_NOT_ELIGIBLE"], None, None),
]
CONTEXT_LABELS = [("siteHistory", "Site history"), ("previousUse", "Previous use"), ("ownershipHistory", "Ownership history"),
                  ("surroundings", "Surroundings"), ("tenantProfile", "Tenant profile"), ("notes", "Notes")]


# ── Formatierung ──────────────────────────────────────────────────────────────
def _date(iso):
    """ISO-Zeitstempel → '22 November 2026' (ohne Angabe: heute, UTC)."""
    try:
        d = datetime.fromisoformat(str(iso).replace("Z", "+00:00")) if iso else datetime.now(timezone.utc)
    except ValueError:
        d = datetime.now(timezone.utc)
    return f"{d.day} {d.strftime('%B %Y')}"


def eur(n):
    if n is None:
        return "—"
    return "EUR " + f"{round(n):,}".replace(",", ".")


def eur_m(n):
    # v5.2: gerundete Korridorwerte (Vielfache von 100.000 €) in Millionen
    if n is None:
        return "—"
    return f"{n / 1e6:.1f}" if n < 1e8 else f"{n / 1e6:.0f}"


def corridor(c):
    if not c:
        return "—"
    return f"EUR {eur_m(c.get('low'))}–{eur_m(c.get('high'))}\u00a0m"


def num(n):
    return "—" if n is None else f"{round(n):,}".replace(",", ".")


def pct(x, dp=2):
    return "—" if x is None else f"{x * 100:.{dp}f}%"


def clip(text, limit):
    """Kürzt an der letzten Satzgrenze vor dem Limit (nie mitten im Wort)."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    m = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if m > limit * 0.6:
        return cut[: m + 1]
    return cut[: cut.rfind(" ")].rstrip(",;:") + " …"


def paragraphs(value, limit):
    """Gemini-Text → Liste sauberer Absätze. HTML-Tags aus Altbeständen (<br>) werden zu Absätzen."""
    if isinstance(value, list):
        parts = [str(v) for v in value]
    else:
        txt = str(value or "")
        txt = re.sub(r"<br\s*/?>\s*<br\s*/?>", "\n\n", txt, flags=re.I)
        txt = re.sub(r"<[^>]+>", "", txt)  # keine HTML-Tags aus KI-Text übernehmen
        parts = re.split(r"\n\s*\n", txt)
    out = [clip(p.replace("\n", " "), limit) for p in parts if p and p.strip()]
    return out or ["(Text not available.)"]


# ── Kontext für die Vorlage ───────────────────────────────────────────────────
def build_context(payload: dict) -> dict:
    engine = payload.get("engine") or {}
    if isinstance(engine, str):
        engine = json.loads(engine)
    if not engine.get("ok"):
        raise ValueError("engine.ok must be true")
    result = engine.get("resultJson")
    result = json.loads(result) if isinstance(result, str) else result
    if not isinstance(result, dict) or not result.get("ok"):
        raise ValueError("engine.resultJson missing or invalid")

    texts = payload.get("texts") or {}
    if isinstance(texts, str):
        texts = json.loads(texts)

    inp = result["input"]
    ac = inp["assetClass"]
    v = result.get("valuation")
    gate = result["gate"]
    contact = engine.get("contact") or {}
    city = inp["location"].get("city") or ""
    country = inp["location"].get("country") or ""

    label, color, size = VERDICT.get(result["verdict"], ((engine.get("verdictLabel") or result["verdict"]).upper(), "#8A6A2E", "30pt"))
    eng_labels = engine.get("labels") or {}

    def code_label(code):
        return eng_labels.get(code) or CODE_LABELS.get(code) or code

    # Score
    parts = result["score"]["parts"]
    maxp = result["score"].get("max") or {}
    score_rows = []
    for key, lbl, mx in SCORE_PARTS[ac]:
        mx = maxp.get(key, mx)
        if not mx:
            continue
        pts = parts.get(key, 0) or 0
        score_rows.append({"label": lbl, "points": f"{pts:g}", "max": mx, "pct": max(0, min(100, round(pts / mx * 100)))})

    # TRI
    tri = result.get("tri") or {}
    comps = tri.get("components") or {}
    weights = tri.get("weights") or {}
    tri_rows = [{"label": lbl, "score": f"{comps.get(k, 0):.1f}", "weight": f"{weights.get(k, 0):.3f}"} for k, lbl in TRI_LABELS]
    tri_limit = "5.5 (institutional)" if inp["profile"] == "institutional" else "3.5 (private)"
    tri_descriptive = bool(tri.get("descriptive"))

    # Veto-Gate
    code_of = lambda x: x if isinstance(x, str) else x.get("code")
    trig = {code_of(t) for t in gate.get("triggers", [])}
    rev = {code_of(t) for t in gate.get("reviews", [])}
    gaps_all = {code_of(d) for d in gate.get("dataGaps", [])}
    gaps_crit = {code_of(d) for d in gate.get("dataGaps", []) if isinstance(d, dict) and d.get("critical")}
    gate_rows = []
    for lbl, codes, gap_codes, only in GATE_CHECKS:
        if only and only != ac:
            continue
        gap_codes = gap_codes or []
        if trig.intersection(codes):
            st, cls = "VETO", "badge-alert"
        elif rev.intersection(codes) or gaps_crit.intersection(gap_codes):
            st, cls = ("REVIEW", "badge-warn") if rev.intersection(codes) else ("UNKNOWN", "badge-warn")
        elif gaps_all.intersection(gap_codes):
            st, cls = "NOT PROVIDED", "badge-muted"
        else:
            st, cls = "CLEAR", "badge-ok"
        gate_rows.append({"label": lbl, "status": st, "cls": cls})
    flags = [code_label(code_of(f)) for f in gate.get("flags", [])]
    gaps = [code_label(code_of(d)) for d in gate.get("dataGaps", [])]
    answers = [a for a in (engine.get("answers") or []) if isinstance(a, dict) and a.get("question")]

    def per(x):
        return "—" if x is None else f"EUR {x:.2f} / m² / month"
    lease_rows, asset_rows = [], []
    if v:
        rent = v.get("rent") or {}
        lease_rows = [("Passing rent", per(rent.get("passingPm2"))),
                      ("Market rent used (ERV)", per(rent.get("ervUsedPm2"))),
                      ("Prime rent benchmark", per(rent.get("primeRentPm2")) + " (broker research)" if rent.get("primeRentPm2") else "no benchmark for this segment"),
                      ("Occupancy", pct(inp["occupancy"], 0)),
                      ("Remaining term to first break", f"{inp.get('waultYears', 0):g} years"),
                      ("Indexation (p.a.)", pct(inp.get("indexation"), 1)),
                      ("Renewal probability (model)", pct(v.get("renewalProb"), 0))]
        if ac == "COM":
            com = inp.get("com") or {}
            lease_rows += [("Tenant covenant", com.get("tenantCovenant") or "not provided"),
                           ("Largest tenant share", pct(com.get("largestTenantShare"), 0) if com.get("largestTenantShare") is not None else "not provided")]
    unit = lambda x, u: "not provided" if x is None else f"{x:g}{u}"
    yn = lambda b: "not provided" if b is None else ("yes" if b else "no")
    risk = inp.get("risk") or {}
    asset_rows = [("Construction year", str(risk.get("constructionYear") or "not provided")), ("Seismic class", str(risk.get("seismic") or "unknown").upper())]
    if ac == "IND":
        i = inp.get("ind") or {}
        asset_rows += [("Clear height", unit(i.get("clearHeightM"), " m")), ("Floor load", unit(i.get("floorLoadTm2"), " t/m²")),
                       ("Docks per 1,000 m²", unit(i.get("docksPer1000"), "")), ("Yard depth", unit(i.get("yardDepthM"), " m")),
                       ("Power capacity", unit(i.get("powerMW"), " MW")), ("ESFR sprinklers", yn(i.get("esfr"))),
                       ("Rail siding", yn(i.get("railSiding"))), ("Expansion land", yn(i.get("expansionLand")))]
    else:
        c = inp.get("com") or {}
        asset_rows += [("Certification", (c.get("certification") or "not provided").replace("_", " ")), ("Energy class", c.get("energyClass") or "not provided"),
                       ("Green capex budget", eur(inp.get("costs", {}).get("greenCapex")) if (inp.get("costs", {}).get("greenCapex") or 0) > 0 else "none stated")]

    ctx = {
        "lease_rows": [{"label": a, "value": b} for a, b in lease_rows],
        "asset_rows": [{"label": a, "value": b} for a, b in asset_rows],
        "evidence": engine.get("marketEvidence") or [],
        "title": f"{ASSET[ac]} · {city}" if city else ASSET[ac],
        "asset_label": ASSET[ac],
        "client_name": contact.get("name") or "Client",
        "date": _date(result.get("dossierDate")),
        "analysis_date": _date(result.get("analysisDate")),
        "ref": (engine.get("analysisId") or "")[:8].upper(),
        "location": ", ".join(x for x in [city, country] if x),
        "nla": num(inp["nla"]),
        "occupancy": pct(inp["occupancy"], 0),
        "profile_label": PROFILE.get(inp["profile"], inp["profile"]),
        "profile_short": "institutional" if inp["profile"] == "institutional" else "private",
        "verdict": {"label": label, "color": color, "size": size},
        "theory_title": THEORY[ac][0],
        "theory_label": THEORY[ac][1].replace("&middot;", "·"),
        "score": {"value": f"{result['score']['value']:g}", "rows": score_rows,
                  "unknown": result["score"].get("unknownPoints") or 0},
        "tri": {"value": f"{tri.get('value', 0):.2f}", "rows": tri_rows, "limit": tri_limit, "descriptive": tri_descriptive},
        "ai_disclosure": engine.get("aiDisclosure") or "",
        "avm_notice": engine.get("avmNotice") or "",
        "v4": bool(v and v.get("risk")),
        "gate_rows": gate_rows,
        "flags": flags,
        "gaps": gaps,
        "context_rows": [{"label": lbl, "value": inp.get("context", {}).get(k)} for k, lbl in CONTEXT_LABELS if inp.get("context", {}).get(k)],
        "assumptions": result.get("assumptionsUsed", []),
        "engine_version": result.get("engine", ""),
        "answers": answers[:30],
        "answers_more": max(0, len(answers) - 30),
        "params_version": result.get("paramsVersion", ""),
        "t": {k: paragraphs(texts.get(k), TEXT_LIMITS[k]) for k in TEXT_LIMITS},
    }

    # Automatische Standortdaten und Datenquellen
    enr = result.get("enrichment") or {}
    macro = (enr.get("macro") or {}) if enr.get("status") == "done" else {}
    ctx["macro_rows"] = [{"label": lbl, "value": f"{macro[k]['value']:g}{unit} ({macro[k]['year']})"}
                         for k, lbl, unit in [("gdpGrowth", "GDP growth", "%"), ("unemployment", "Unemployment", "%"), ("lpiInfrastructure", "LPI infrastructure (1–5)", "")]
                         if k in macro]
    ctx["pv_row"] = f"{enr['pv']['kWhPerKWpYear']:,} kWh/kWp·a".replace(",", ".") if enr.get("pv") else None
    loc = enr.get("location") or {}
    prov = inp.get("provenance") or {}
    auto = []
    if enr.get("status") == "done":
        if ac == "IND":
            j = loc.get("nearestJunction")
            auto.append(("Nearest motorway junction", f"{j['straightLineKm']} km straight-line" + (f" (exit {j['ref']})" if j and j.get("ref") else "") if j else "not determined"))
            rk = (enr.get("routing") or {}).get("hgvRouteKm")
            auto.append(("HGV route to motorway", f"{rk} km" if rk is not None else "not verified"))
            if "railSidingsWithin1km" in loc: auto.append(("Rail tracks (siding/spur/yard) ≤ 1 km", str(loc["railSidingsWithin1km"])))
            if "substationsWithin5km" in loc: auto.append(("Substations ≤ 5 km", str(loc["substationsWithin5km"])))
            rs = loc.get("accessRestrictionsWithin300m") or []
            if loc: auto.append(("Road restrictions ≤ 300 m", "; ".join(f"{r['type']} {r['value']}" for r in rs[:3]) if rs else "none mapped"))
        else:
            if "transitStopsWithin1km" in loc: auto.append(("Bus/tram stops ≤ 1 km", str(loc["transitStopsWithin1km"])))
            if loc: auto.append(("Nearest metro", f"{loc['nearestMetroM']} m" if loc.get("nearestMetroM") is not None else "none within 2 km"))
    if enr.get("status") == "done":
        # GRID v3.3: Hinweise ohne Einfluss auf das Ergebnis (Natura 2000, Erdbeben nach P100-1/2013)
        n2k = enr.get("protectedAreas")
        if n2k is not None:
            sites = lambda arr: "; ".join(f"{x['code']} {x['name']}" for x in arr[:2]) + (f" (+{len(arr) - 2})" if len(arr) > 2 else "")
            if n2k.get("inside"):
                auto.append(("Natura 2000 (EEA)", "inside: " + sites(n2k["inside"])))
            elif n2k.get("nearby"):
                auto.append(("Natura 2000 (EEA)", f"within {n2k.get('nearbyWithinKm', 2):g} km: " + sites(n2k["nearby"])))
            else:
                auto.append(("Natura 2000 (EEA)", f"none within {n2k.get('nearbyWithinKm', 2):g} km"))
        sz = enr.get("seismic")
        if sz:
            fx = lambda x, u: f"{x:.2f}" if u == "g" else f"{x:.1f}"
            rng = lambda r, u: "–" if not r else (f"{fx(r[0], u)} {u}" if r[0] == r[1] else f"{fx(r[0], u)}–{fx(r[1], u)} {u}")
            near = sz.get("nearest") or {}
            auto.append((f"Seismic ag / TC ({sz.get('code', 'P100-1')}, indicative)",
                         f"{rng(sz.get('agRangeG'), 'g')} / {rng(sz.get('tcRangeS'), 's')} · nearest listed town {near.get('town', '?')} ({near.get('km', '?')} km)"))
    ctx["auto_rows"] = [{"label": a, "value": b} for a, b in auto]
    SRC = {"osm_overpass": "OpenStreetMap (Overpass)", "osm_local": "OpenStreetMap (GRID extract, monthly)",
           "openrouteservice": "openrouteservice (HGV routing)", "eu_jrc_pvgis": "EU JRC PVGIS", "world_bank": "World Bank Open Data",
           "eea_natura2000": "EEA Natura 2000 sites", "p100_seismic": "Seismic design code P100-1/2013, Table A1"}
    STATUS = {"ok": "ok", "partial": "partial", "not_configured": "not configured", "not_applicable": "n/a",
              "unavailable": "no response", "error": "error", "skipped": "skipped", "no_route": "no route",
              "out_of_range": "no listed town nearby", "not_available": "not available"}
    ctx["source_rows"] = [{"label": SRC.get(k, k), "status": STATUS.get(v.get("status"), v.get("status"))} for k, v in (enr.get("sources") or {}).items()]
    ctx["retrieved_at"] = (enr.get("fetchedAt") or "")[:16].replace("T", " ") + (" UTC" if enr.get("fetchedAt") else "")
    ctx["provenance_count"] = len(prov)

    if v:
        y = v["yields"]
        mc = v.get("marketCheck") or {}
        sig = SIGNAL.get(mc.get("signal"), ("—", "#6E7788"))
        rng = v.get("marketValueRange") or {}
        strat = v.get("strategy") or {}
        ctx["signal"] = {"label": sig[0], "color": sig[1], "ratio": f"{mc['priceToMarket']:.2f}" if mc.get("priceToMarket") is not None else "—",
                         "text": engine.get("marketSignalLabel") or ""}
        ctx["k"] = {
            "asking": eur(inp["price"]), "asking_m2": eur(v["pricePerM2"]),
            "market_value": eur(v["vMarket"]), "has_comp": v.get("vComp") is not None,
            "range": f"{eur(rng.get('low'))} – {eur(rng.get('high'))}" if rng else "—",
            "strategy": STRATEGY.get(strat.get("key"), strat.get("key") or "—") + ("" if strat.get("fromClient") else " (default)"),
            "mao": eur(v["mao"]), "mao_m2": eur(v["maoPerM2"]),
            "niy": pct(v["netInitialYield"]), "irr": pct(v["irrRiskAdj"]), "target_irr": pct(y["targetIRR"]),
        }
        # v5.1: GO-Preis (höchster Preis, zu dem die preisabhängigen GO-Regeln erfüllt sind)
        gp = v.get("goPrice") or {}
        if gp.get("price"):
            bind = {"MAO": "limited by the MAO", "SHORTFALL": "limited by the downside rule", "TARGET_PROBABILITY": "limited by the target probability"}
            need = {"REVIEW_FLAGS": "review flags cleared", "CRITICAL_DATA_GAPS": "critical data gaps closed", "UNCALIBRATED_ANCHOR": "a calibrated yield anchor",
                    "TITLE_PROCEEDINGS": "title proceedings closed", "NOT_BANKABLE": "bankable financing", "DATA_DEGRADED": "live market data",
                    "MODEL_UNCERTAINTY_HIGH": "lower model uncertainty", "LENDER_DEBT_RISK_HIGH": "debt risk within lender limits", "SCORE_INCOMPLETE": "missing attributes supplied"}
            ctx["k"]["go_price"] = eur(gp["price"])
            ctx["k"]["go_note"] = bind.get(gp.get("binding"), "") + ("; a GO also needs " + ", ".join(need.get(c, c.replace("_", " ").lower()) for c in gp["blockedBy"]) if gp.get("blockedBy") else "")
        pr = y.get("primeRange")
        ctx["y"] = {"prime": pct(y["prime"]), "adjusted": pct(y["adjusted"]), "exit": pct(y["exit"]),
                    "discount": pct(y["discountMarket"]), "target": pct(y["targetIRR"]),
                    "prime_range": f"{pct(pr[0])} – {pct(pr[1])}" if pr and pr[0] != pr[1] else None,
                    "source": "Prime yield from broker research (CBRE, Cushman & Wakefield); adjusted for the location score. The discount rate is calibrated to the market yield."}
        ctx["cf"] = {"rows": [{"year": f"{r['year']} ({r['calendarYear']})", "rent": num(r["rent"]), "noi": num(r["noi"]),
                               "leasing": num(r["leasing"]), "cf": num(r["cf"])} for r in v["cashflows"]],
                     "exit": num(v["exitValue"])}
        ctx["val"] = {"income": eur(v["vIncome"]), "comp": eur(v.get("vComp")), "market": eur(v["vMarket"]), "jp": eur(v["jp"]),
                      "mao": eur(v["mao"]), "ratio": f"{v['priceToMao']:.2f}" if v.get("priceToMao") else "—",
                      "irr_cash": pct(v["irrCash"], 1), "irr_risk": pct(v["irrRiskAdj"], 1),
                      "range": f"{eur(rng.get('low'))} – {eur(rng.get('high'))}" if rng else "—",
                      "band": f"±{round((rng.get('yieldBand') or 0) * 10000)} bp",
                      "price_market": f"{mc['priceToMarket']:.2f}" if mc.get("priceToMarket") is not None else "—",
                      "strategy": f"{STRATEGY.get(strat.get('key'), strat.get('key'))} (+{pct(strat.get('targetPremium'), 1)})" if strat else "—",
                      "jp_basis": f"TRI above {v.get('triBaseline')} (excess {v.get('triExcess')})",
                      "calibrated": "yes" if (v.get("yields") or {}).get("calibrated") else "no — result capped at Caution",
                      "gri_shift": f"{round(v.get('griExitYieldShiftDownside', 0) * 10000)} bp"}
        s = v["scenarios"]
        ctx["scen"] = [{"name": n, "mao": eur(s[k]["mao"]), "irr": pct(s[k]["irrRiskAdj"]), "exit": eur(s[k]["exitValue"])}
                       for k, n in [("base", "Base"), ("downside", "Downside"), ("upside", "Upside")]]
        # v4.0: Bewertungsband in Prozent statt Renditeband, Risikoschicht, Finanzierung, Transaktion, Titelereignis
        if rng.get("bandPct") is not None:
            ctx["val"]["band"] = f"±{round(rng['bandPct'] * 100)} %"
        # v5.2: Wertkorridor statt Euro-Punktwert, wenn der Deviation Guard auslöst oder der Markt illiquide ist
        pres = v.get("presentation") or {}
        if pres.get("mode") == "corridor":
            why = {"DEVIATION_GUARD": "asset deviates strongly from the reference asset", "ILLIQUID_MARKET": "no transactions observed in this segment"}
            reason = " and ".join(why.get(c, c) for c in pres.get("reasons", []))
            mvc, mac = pres.get("marketValue"), pres.get("maximumAllowableOffer")
            ctx["corridor"] = {"reason": reason, "mv_half": f"±{round(pres.get('marketValueHalfWidth', 0) * 100)} %",
                               "mao_half": f"±{pres.get('maoHalfWidth', 0) * 100:.1f} %"}
            ctx["k"]["market_value"] = corridor(mvc)
            ctx["k"]["mao"] = corridor(mac)
            ctx["k"]["range"] = ctx["corridor"]["mv_half"] + " valuation band"
            ctx["val"]["market"] = corridor(mvc)
            ctx["val"]["mao"] = corridor(mac)
            ctx["val"]["range"] = corridor(mvc)
            ctx["val"]["income"] = "see market value range"
            if ctx["k"].get("go_price") and pres.get("goPriceApprox"):
                ctx["k"]["go_price"] = "about EUR " + eur_m(pres["goPriceApprox"]) + "\u00a0m"
            ctx["scen"] = [dict(r, mao="about EUR " + eur_m(round(s[k]["mao"] / 1e5) * 1e5) + "\u00a0m") for r, k in zip(ctx["scen"], ["base", "downside", "upside"])]
        ctx["val"]["up_shift"] = f"{round(v.get('griExitYieldShiftDownside', 0) * 10000 / 2)} bp"
        if v.get("risk"):
            r, fi, aq, bt, ti = v["risk"], v.get("financing") or {}, v.get("acquisition") or {}, v.get("buildingTax") or {}, v.get("title") or {}
            irr = r.get("irr") or {}
            npv = r.get("npvToPrice") or {}
            ctx["k"]["p_target"] = pct(r.get("pTarget"), 0)
            ctx["val"]["gross"] = "range only, see market value" if (v.get("presentation") or {}).get("mode") == "corridor" else eur(v.get("grossValue"))
            ctx["val"]["rates"] = " / ".join(pct(x) for x in (y.get("discountByHorizon") or {}).values())
            ctx["risk"] = [
                ("Probability of reaching the target return", pct(r.get("pTarget"), 0)),
                ("Probability of reaching the market discount rate", pct(r.get("pMarketRate"), 0)),
                ("Probability of a negative IRR", pct(r.get("pLoss"), 0)),
                ("IRR 5th / 50th / 95th percentile", f"{pct(irr.get('q05'), 1) if irr.get('q05') is not None else 'below 0'} / {pct(irr.get('q50'), 1)} / {pct(irr.get('q95'), 1)}"),
                ("Expected shortfall, worst 5 % (NPV / price)", pct(npv.get("es05"), 1)),
                ("Simulated paths", f"{r.get('paths', 0):,}"),
            ]
            ctx["fin"] = [
                ("Interest rate", f"{pct(fi.get('interestRate'))} ({'client' if fi.get('rateSource') == 'client' else '3M EURIBOR ' + pct(fi.get('euribor3m')) + ' + assumed margin'})"),
                ("Maximum loan (binding)", f"{eur(fi.get('maxLoan'))} ({fi.get('binding')})"),
                ("Loan used / LTV on price", f"{eur(fi.get('loan'))} / {pct(fi.get('ltvOnPrice'), 0)}"),
                ("DSCR year 1 / debt yield", f"{fi.get('dscrYear1') if fi.get('dscrYear1') is not None else '—'} / {pct(fi.get('debtYield'))}"),
                ("Levered IRR (10 years)", pct(fi.get("leveredIrr"))),
                ("Bankable as it stands", "yes" if fi.get("bankable") else "no — equity bridge needed"),
            ]
            ctx["deal"] = [
                ("Deal structure", "Share deal" if aq.get("deal") == "share" else "Asset deal"),
                ("Purchaser's costs at asking price", f"{eur(aq.get('atAskingPrice'))} ({pct(aq.get('rateAtAskingPrice'))})"),
                ("Latent tax (share deal)", "—" if aq.get("dtl") is None else f"{eur(aq.get('dtl'))}, {eur(aq.get('dtlRecognised'))} deducted"),
                ("Local building tax p.a.", f"{eur(bt.get('annual'))} ({'client figure' if bt.get('basis') == 'client' else 'estimated at ' + pct(bt.get('rate'), 1)})"),
                ("Tenant covenant (expected rent loss vs. market)", f"{(v.get('tenantCredit') or {}).get('covenant', '—')} ({pct((v.get('tenantCredit') or {}).get('expectedLossOnRent'), 1)})"),
            ]
            if ti.get("event"):
                ctx["deal"].append(("Title event: break-even probability", f"{pct(ti.get('breakEvenProbability'), 0)} ({ti.get('event').replace('_', ' ')})"))
            md = v.get("marketData") or {}
            ctx["market_data"] = [(k2, (f"{it['value']:.4f}" if k2 == "eurRon" else pct(it["value"])) + f" · {it.get('period', '')} · {it.get('status', '')}")
                                  for k2, it in md.items() if isinstance(it, dict) and it.get("value") is not None]
            ec = v.get("externalCheck")
            if ec:
                ctx["deal"].append(("Calibrated rate vs. audited office valuations", f"{pct(ec.get('calibratedRate'))} vs. {pct(ec['discountRateRange'][0])}–{pct(ec['discountRateRange'][1])} ({'inside' if ec.get('inRange') else 'outside'})"))
    else:
        na = "—"
        ctx["k"] = {"asking": eur(inp["price"]), "asking_m2": na, "market_value": na, "has_comp": False, "mao": "VETO",
                    "mao_m2": na, "niy": na, "irr": na, "target_irr": na, "range": na, "strategy": na}
        ctx["signal"] = None
        ctx["y"] = {"prime": na, "adjusted": na, "exit": na, "discount": na, "target": na, "source": "", "prime_range": None}
        ctx["cf"] = None
        ctx["val"] = {}
        ctx["scen"] = []
    ctx.setdefault("risk", [])
    ctx.setdefault("fin", [])
    ctx.setdefault("deal", [])
    ctx.setdefault("market_data", [])
    _v5_context(ctx, result, v, engine)
    return ctx


def _v5_context(ctx: dict, result: dict, v, engine: dict) -> None:
    """GRID Engine v5.0/5.1: Risikomatrix (P10/P50/P90, VaR 95 %, CVaR 95 %), Refinanzierung, Modellgrenzen, Tornado,
    Mietvertrags-Anatomie, Datenqualität, EPBD, Staatsanleihe, Rechts-Marker und DD-Vorbehalte. Ältere Ergebnisse: Seite entfällt."""
    r = (v or {}).get("risk") or {}
    ctx["v5"] = bool(r.get("metrics"))
    base = 9 if ctx.get("v4") else 8
    ctx["pg_v5"] = base
    ctx["pg_narr"] = base + (1 if ctx["v5"] else 0)
    ctx["pg_method"] = ctx["pg_narr"] + 1
    ctx["pg_last"] = ctx["pg_narr"] + 2
    if not ctx["v5"]:
        return
    labels = engine.get("labels") or {}
    plabels = engine.get("paramLabels") or {}
    lab = lambda c: labels.get(c, c.replace("_", " ").capitalize())
    m = r["metrics"]

    def row(name, key, kind="pct"):
        x = m.get(key)
        if not x:
            return None
        f = (lambda z: "—" if z is None else f"{z:.2f}x") if kind == "x" else (lambda z: pct(z, 1))
        return {"name": name, "p10": f(x.get("p10")), "p50": f(x.get("p50")), "p90": f(x.get("p90")), "var": f(x.get("var95")), "cvar": f(x.get("cvar95"))}

    ctx["matrix"] = [z for z in [
        row("NPV at target return / price", "npvToPrice"),
        row("Break-even price at market rate / price − 1", "breakEvenMarketToPrice"),
        row("Break-even price at target return / price − 1", "breakEvenTargetToPrice"),
        row("Unlevered IRR", "unleveredIrr"),
        row("Levered IRR", "leveredIrr"),
        row("Lowest annual DSCR", "minDscr", "x"),
    ] if z]
    reg = r.get("regimes") or {}
    fr = r.get("financing") or {}
    fi = v.get("financing") or {}
    sr = r.get("shortfallRule") or {}
    if sr.get("rule") == "lender_debt":
        rule_row = ("Lender rule (debt)", f"limit {pct((sr.get('lenderLimits') or {}).get('maxRefinancingShortfall'), 0)} of paths · {'met' if sr.get('passed') else 'not met'}")
    elif sr.get("threshold") is not None:
        rule_row = ("Worst 5 %: actual / limit", f"{pct((r.get('npvToPrice') or {}).get('es05'), 0)} / {pct(sr.get('threshold'), 0)} · {'met' if sr.get('passed') else 'not met'}")
    else:
        rule_row = None
    ctx["fin_risk"] = ([rule_row] if rule_row else []) + [
        ("Paths in the stress regime", pct(reg.get("stressShare"), 0)),
    ] + ([
        ("Covenant breach (DSCR or LTV)", pct(fr.get("pCovenantBreach"), 0)),
        ("Equity injection needed", pct(fr.get("pEquityInjection"), 0)),
        ("Refinancing shortfall at maturity", pct(fr.get("pRefinancingShortfall"), 0)),
        ("Loan term / DSCR covenant", f"{fi.get('loanTermYears')} years / {fi.get('dscrCovenant')}x"),
    ] if fr else [("Debt", "not modelled (no loan)")])
    ctx["limits"] = [{"name": plabels.get(t["key"], t["key"]), "swing": eur(t.get("swingEur")), "share": pct(t.get("swingToMao"), 1)} for t in (result.get("topLimits") or [])]
    g = v.get("guard") or {}
    status_short = {"UNVERIFIED_ASSUMPTION": "assumption", "MARKET_REPORT": "market", "CLIENT_INPUT": "client", "SECONDARY_SOURCE": "secondary", "POLICY": "policy", "VERIFIED": "verified"}
    mio = lambda z: "—" if z is None else f"{z / 1e6:.2f}".replace(".", ",")
    ctx["tornado"] = [{"name": plabels.get(t["key"], t["key"]), "status": status_short.get(t.get("calibrationStatus"), t.get("calibrationStatus")),
                       "down": mio(t.get("down")), "up": mio(t.get("up")), "swing": mio(t.get("swing"))} for t in (g.get("tornado") or [])[:6]]
    ctx["guard"] = ("Triggered: " + ", ".join(t["code"].replace("_", " ").lower() for t in g.get("triggers", [])) if g.get("triggered") else "Not triggered") + \
        f" · share of the offer spread from unverified assumptions {pct(g.get('unverifiedShare'), 0)}"
    ra = v.get("rentAnatomy") or {}
    ner = ra.get("ner") or {}
    bb = ra.get("barbell")
    ctx["anatomy"] = [
        ("Lease data", "synthetic profile from summary inputs" if ra.get("synthetic") else f"tenancy schedule, {ra.get('leases')} leases"),
        ("Expiry cluster (18 months)", "not assessed" if not bb else f"{pct(bb.get('maxShare'), 0)} of rent{' · above limit' if bb.get('flagged') else ''}"),
        ("Net effective rent, new letting", f"EUR {ner.get('nerPm2')} vs. headline EUR {ner.get('headlinePm2')} per m² ({pct(ner.get('incentiveGap'), 1)} gap" + (f"; market {pct(ner.get('marketIncentiveGap'), 1)})" if ner.get("marketIncentiveGap") is not None else ")")),
        ("Currency mismatch of tenant", "yes, EUR rent from " + str(ra.get("localCurrency")) + " revenue" if ra.get("fxMismatch") else "none identified"),
        ("Liquidity regime of the yield anchor", str((v.get("yields") or {}).get("liquidityRegime", "—")).lower()),
    ]
    dq = v.get("dataQuality") or {}
    prov_short = {"OFFICIAL_API": "official API", "UNVERIFIED_ASSUMPTION": "fallback", "COMMERCIAL_FEED": "commercial", "SUBMARKET_BENCHMARK": "benchmark"}
    ctx["dq"] = [{"series": k, "prov": prov_short.get(it.get("provenance"), it.get("provenance", "")), "period": it.get("period"), "age": "—" if it.get("ageDays") is None else f"{it['ageDays']} d",
                  "conf": it.get("confidence", "").lower(), "reason": (it.get("reason") or "").replace("_", " ")} for k, it in (dq.get("items") or {}).items()]
    ctx["dq_degraded"] = bool(dq.get("dataDegraded"))
    ep = v.get("epbd") or {}
    cap = ep.get("capex") or {}
    ctx["epbd"] = f"Energy class {ep.get('energyClass') or 'not provided'} · {'client figure, in the value' if ep.get('basis') == 'client' else 'range without energy audit, not in the value'}: best {eur(cap.get('best'))}, base {eur(cap.get('base'))}, worst {eur(cap.get('worst'))}" if ep else None
    sv = v.get("sovereign")
    ctx["sovereign"] = f"Discount rate {pct(sv.get('discountRate'))} vs. {pct(sv.get('yield'))} government bond ({sv.get('currency')}), spread {pct(sv.get('spread'))}. Plausibility check across currencies, not a floor." if sv else None
    ctx["legal_pending"] = [lab(x["code"]) for x in (result.get("legalMarkers") or [])]
    ctx["dd"] = [lab(x["code"]) for x in (result.get("ddReservations") or [])]
    cp = result.get("countryPack") or {}
    ctx["country_pack"] = f"{cp.get('name', '')} ({cp.get('iso', '')}), {cp.get('status', '')}" if cp else ""


def _texts_from_string(s: str) -> dict:
    """Gemini-Antwort als Text → Objekt. Entfernt versehentliche Code-Zäune (```json … ```)."""
    s = s.strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s)
    return json.loads(s)


def render_html(payload: dict) -> str:
    return _env.get_template(TEMPLATE_NAME).render(**build_context(payload))


def render_pdf(payload: dict) -> bytes:
    from weasyprint import HTML
    return HTML(string=render_html(payload), base_url=BASE_DIR).write_pdf()


# ── Flask-Route ───────────────────────────────────────────────────────────────
def register(app):
    @app.route("/generate-dossier", methods=["POST"])
    def generate_dossier():
        expected = os.environ.get("DOSSIER_API_KEY")
        if not expected:
            return jsonify({"error": "DOSSIER_API_KEY not configured on server"}), 503
        given = request.headers.get("x-api-key") or ""
        if not hmac.compare_digest(given.encode(), expected.encode()):
            return jsonify({"error": "Unauthorized"}), 401
        try:
            if request.form.get("engine"):
                # Make: multipart/form-data mit den Feldern engine und texts (reiner Text, kein Escaping nötig)
                payload = {"engine": request.form.get("engine"), "texts": request.form.get("texts", "")}
            else:
                payload = request.get_json(force=True, silent=False) or {}
            if isinstance(payload.get("engine"), str):
                payload["engine"] = json.loads(payload["engine"])
            if isinstance(payload.get("texts"), str):
                payload["texts"] = _texts_from_string(payload["texts"])
            pdf = render_pdf(payload)
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as e:
            return jsonify({"error": f"Invalid payload: {e}"}), 422
        except Exception as e:  # noqa: BLE001
            return jsonify({"error": f"Render failed: {e}"}), 500
        eng = payload.get("engine") or {}
        eng = json.loads(eng) if isinstance(eng, str) else eng
        ref = str(eng.get("analysisId", "dossier"))[:8].upper()
        ac = ((eng.get("resultJson") or {}).get("input") or {}).get("assetClass", "") if isinstance(eng.get("resultJson"), dict) else ""
        return send_file(io.BytesIO(pdf), download_name=f"GT_GRID_Dossier_{ac + '_' if ac else ''}{ref}.pdf", mimetype="application/pdf")
