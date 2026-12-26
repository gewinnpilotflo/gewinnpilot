from __future__ import annotations

import argparse
import json
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any


BOILERPLATE_MARKERS = [
    "Kostenlos die Gewinner-Mail",
    "Beliebte Chancen",
    "TOP-Gewinnspiele",
    "Die besten Gewinnspiele des Tages",
    "Ähnliche Gewinnspiele",
    "Weitere Gewinnspiele",
]

DATE_PATTERNS = [
    re.compile(r"Einsendeschluss(?:\s+(?:war am|ist der|ist am))?\s*:?\s*(\d{2}\.\d{2}\.\d{4})", re.IGNORECASE),
    re.compile(r"Teilnahmeschluss(?:\s+(?:war am|ist der|ist am))?\s*:?\s*(\d{2}\.\d{2}\.\d{4})", re.IGNORECASE),
    re.compile(r"\b(\d{2}\.\d{2}\.\d{4})\b"),
]

WERBUNG_PFLICHT_PATTERNS = [
    r"nur mit werbeeinwilligung",
    r"werbeeinwilligung\s+(?:ist\s+)?pflicht",
    r"newsletter[- ]?pflicht",
    r"abo[- ]?pflicht",
    r"kostenpflichtig",
    r"teilnahmegebühr",
]

WERBUNG_FREIWILLIG_PATTERNS = [
    r"werbeeinwilligung\s+(?:ist\s+)?(?:nicht erforderlich|freiwillig|kein muss)",
    r"newsletter(?:-anmeldung)?\s+(?:ist\s+)?freiwillig",
    r"ohne\s+(?:werbung|newsletter|abo|kosten)",
]

ADVENT_PATTERNS = [
    r"\badventskalender\b",
    r"\btürchen\s*\d{1,2}\b",
    r"\btuerchen\s*\d{1,2}\b",
]


def resolve_input_path(preferred: Path, fallback_names: list[str]) -> Path:
    if preferred.exists():
        return preferred
    for name in fallback_names:
        candidate = preferred.parent / name
        if candidate.exists():
            return candidate
    return preferred


def load_json_tolerant(path: Path) -> Any:
    raw = path.read_text(encoding="utf-8")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass

    array_match = re.search(r'"fundstellen"\s*:\s*\[', raw)
    if not array_match:
        raise ValueError(f"Konnte JSON in {path} nicht reparieren (kein 'fundstellen'-Array gefunden).")

    start_idx = array_match.end()
    last_obj_end = raw.rfind("},")
    if last_obj_end == -1 or last_obj_end < start_idx:
        raise ValueError(f"Konnte JSON in {path} nicht reparieren (kein vollständiges Objekt gefunden).")

    repaired = raw[: last_obj_end + 1] + "\n  ]\n}"
    return json.loads(repaired)


def clean_detail_text(text: str | None) -> str:
    if not text:
        return ""
    cleaned = text
    for marker in BOILERPLATE_MARKERS:
        idx = cleaned.find(marker)
        if idx != -1:
            cleaned = cleaned[:idx]
    return re.sub(r"\s+", " ", cleaned).strip()


def parse_german_date(value: str | None) -> date | None:
    if not value:
        return None
    value = value.strip()
    for fmt in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def extract_deadline(item: dict[str, Any], cleaned_text: str) -> date | None:
    direct = parse_german_date(item.get("deadline"))
    if direct:
        return direct

    mentions = item.get("deadline_mentions") or []
    if isinstance(mentions, list):
        for m in mentions:
            d = parse_german_date(str(m))
            if d:
                return d

    for pattern in DATE_PATTERNS:
        match = pattern.search(cleaned_text)
        if match:
            d = parse_german_date(match.group(1))
            if d and d.year >= 2025:
                return d
    return None


def infer_werbeeinwilligung(item: dict[str, Any], text_lower: str) -> str:
    current = (item.get("werbeeinwilligung") or "unklar").strip().lower()
    if current in {"pflicht", "nein", "freiwillig"}:
        return current

    for pat in WERBUNG_PFLICHT_PATTERNS:
        if re.search(pat, text_lower):
            return "pflicht"

    for pat in WERBUNG_FREIWILLIG_PATTERNS:
        if re.search(pat, text_lower):
            return "freiwillig"

    return "unklar"


def extract_prize_values(item: dict[str, Any], cleaned_text: str) -> tuple[float | None, float | None]:
    prize_items = item.get("prize_items") or []
    item_values: list[float] = []
    if isinstance(prize_items, list):
        for p in prize_items:
            if isinstance(p, dict):
                val = p.get("value_euro") or p.get("euro")
                if isinstance(val, (int, float)) and val > 0:
                    item_values.append(float(val))

    max_single = max(item_values) if item_values else None
    total = item.get("total_prize_value_euro")
    total_val = float(total) if isinstance(total, (int, float)) and total > 0 else None

    if max_single is None and total_val is not None:
        max_single = total_val

    primary = item.get("primary_prize_value")
    if isinstance(primary, (int, float)) and primary > 0:
        title_lower = (item.get("title") or "").lower()
        if primary in {1.0, 18.0, 330.0, 2026.0} and "€" not in title_lower and "euro" not in cleaned_text.lower():
            primary = None
        elif total_val and primary > total_val and total_val >= 50:
            primary = None

    if max_single is None and isinstance(primary, (int, float)) and primary > 0:
        max_single = float(primary)

    return max_single, total_val


def normalize_category(item: dict[str, Any], allowed_categories: list[str]) -> str:
    raw_cat = (item.get("kategorie") or item.get("category") or "Sonstiges").strip()
    for cat in allowed_categories:
        if cat.lower() == raw_cat.lower():
            return cat
    return "Sonstiges" if "Sonstiges" in allowed_categories else raw_cat


def process_items(
    items: list[dict[str, Any]],
    rules: dict[str, Any],
    ref_date: date,
) -> list[dict[str, Any]]:
    min_value = float(rules.get("mindestwertEuro", 50))
    allowed_categories = list(rules.get("kategorien") or [])
    forbid_newsletter = rules.get("newsletterPflicht") is False
    forbid_werbung = rules.get("werbeeinwilligungPflicht") is False
    forbid_kosten = rules.get("versteckteKosten") is False
    forbid_abo = rules.get("abonnementPflicht") is False

    results: list[dict[str, Any]] = []

    for item in items:
        entry = dict(item)
        cleaned_text = clean_detail_text(entry.get("detail_text"))
        text_lower = f"{entry.get('title', '')} {cleaned_text}".lower()

        entry["detail_text_bereinigt"] = cleaned_text
        entry["kategorie_normalisiert"] = normalize_category(entry, allowed_categories)

        deadline = extract_deadline(entry, cleaned_text)
        entry["deadline_parsed"] = deadline.isoformat() if deadline else None
        is_expired = bool(deadline and deadline < ref_date)

        # Adventskalender nach dem 24.12. nur behalten, wenn Rest-/Zusatzverlosung genannt wird
        is_advent = any(re.search(p, text_lower) for p in ADVENT_PATTERNS)
        has_extra_draw = bool(re.search(r"(rest|zusatz|nach)-?verlosung", text_lower))
        advent_expired = bool(
            is_advent
            and (ref_date.month, ref_date.day) > (12, 24)
            and not has_extra_draw
        )
        if advent_expired:
            is_expired = True

        entry["status_zeit"] = "beendet" if is_expired else ("laufend_oder_offen" if deadline else "unbekannt")

        werbung = infer_werbeeinwilligung(entry, text_lower)
        entry["werbeeinwilligung_parsed"] = werbung

        max_single, total_val = extract_prize_values(entry, cleaned_text)
        entry["max_einzelwert_euro"] = max_single
        entry["gesamtwert_euro"] = total_val

        reasons: list[str] = []
        if is_expired:
            reasons.append("adventskalender_abgelaufen" if advent_expired and not deadline else f"beendet_vor_{ref_date.isoformat()}")
        if forbid_werbung and werbung == "pflicht":
            reasons.append("werbeeinwilligung_pflicht")
        if forbid_newsletter and re.search(r"\bnewsletter[- ]?pflicht\b", text_lower):
            reasons.append("newsletter_pflicht")
        if forbid_abo and re.search(r"\babo[- ]?pflicht\b", text_lower):
            reasons.append("abo_pflicht")
        if forbid_kosten and re.search(r"\b(kostenpflichtig|teilnahmegebühr|versteckte kosten)\b", text_lower):
            reasons.append("kosten_pflicht")
        if max_single is not None and max_single < min_value:
            reasons.append(f"unter_mindestwert_{int(min_value)}eur")

        if reasons:
            entry["filter_entscheidung"] = "ausgeschlossen"
            entry["filter_gruende"] = reasons
        elif deadline is None or werbung == "unklar" or max_single is None:
            entry["filter_entscheidung"] = "manuell_pruefen"
            entry["filter_gruende"] = [
                flag
                for flag, cond in [
                    ("deadline_fehlt", deadline is None),
                    ("werbeeinwilligung_unklar", werbung == "unklar"),
                    ("wert_unklar", max_single is None),
                ]
                if cond
            ]
        else:
            entry["filter_entscheidung"] = "freigegeben"
            entry["filter_gruende"] = []

        results.append(entry)

    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Bereinigt und filtert fundstellen.json anhand von Quellen.json.")
    parser.add_argument("--fundstellen", type=Path, default=Path("fundstellen.json"))
    parser.add_argument("--quellen", type=Path, default=Path("quellen.json"))
    parser.add_argument("--output", type=Path, default=Path("fundstellen_bereinigt.json"))
    parser.add_argument("--ref-date", type=str, default=None, help="ISO-Datum (Standard: heutiges Datum)")
    args = parser.parse_args()

    ref_date = date.fromisoformat(args.ref_date) if args.ref_date else date.today()
    quellen_path = resolve_input_path(args.quellen, ["Quellen.json"])
    fundstellen_path = resolve_input_path(args.fundstellen, ["Fundstellen.json"])

    quellen_data = json.loads(quellen_path.read_text(encoding="utf-8"))
    rules = quellen_data.get("suchregeln") or {}
    quellen_liste = quellen_data.get("quellen") or []

    fundstellen_data = load_json_tolerant(fundstellen_path)
    raw_items = fundstellen_data.get("fundstellen") if isinstance(fundstellen_data, dict) else fundstellen_data
    if not isinstance(raw_items, list):
        raise ValueError(f"Ungültiges Format in {fundstellen_path}.")

    processed = process_items(raw_items, rules, ref_date)

    vorhandene_quellen = {str(x.get("quelle", "")).strip().lower() for x in processed}
    fehlende_quellen = [
        q.get("name")
        for q in quellen_liste
        if str(q.get("name", "")).strip().lower() not in vorhandene_quellen
    ]

    summary = {
        "referenzdatum": ref_date.isoformat(),
        "eingang_anzahl": len(raw_items),
        "freigegeben": sum(1 for x in processed if x["filter_entscheidung"] == "freigegeben"),
        "manuell_pruefen": sum(1 for x in processed if x["filter_entscheidung"] == "manuell_pruefen"),
        "ausgeschlossen": sum(1 for x in processed if x["filter_entscheidung"] == "ausgeschlossen"),
        "fehlende_quellen_aus_quellen_json": fehlende_quellen,
    }

    payload = {
        "meta": summary,
        "suchregeln": rules,
        "fundstellen": processed,
    }

    tmp_path = args.output.with_suffix(args.output.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(args.output)

    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
