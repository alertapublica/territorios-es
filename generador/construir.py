"""Joins the downloaded sources and the hand-reviewed lists in fuentes/ into the catalogue.

Each datum comes from its owner (design §5): INE for codes and official names, Eurostat for NUTS
and LAU, ISO codes from the reviewed list, Wikidata for names in other languages and links. What
does not match is written to the report; nothing is chosen silently.
"""
from __future__ import annotations

import csv
import json
import re
from collections import Counter
from pathlib import Path

from territorios_es import geo
from territorios_es.text import ARTICLES, display_name, drop_article, flip_article, normalize, slugify

from .catastro import FORAL
from .eurostat import ine_code
from .wikidata import LANGS

UI_LANGS = ("es", "ca", "gl", "eu", "oc", "en")
# Kinds of comarca in fuentes/comarcas.csv, and the code system of each community's own numbering.
COMARCA_TYPES = ("comarca", "cuadrilla", "aran")
REGIONAL_COMARCA_CODES = {"09": "idescat:comarca", "02": "aragon:comarca"}
# Legal category of each minor local entity in fuentes/entidades-menores.csv, as each community's law
# names it (design §4.1).
MINOR_ENTITY_TYPES = ("concejo", "entidad_local_menor", "entidad_local_autonoma", "entitat_municipal_descentralitzada",
                      "parroquia_rural", "eatim")


class Report:
    """Discrepancies and notes, grouped by section."""

    def __init__(self):
        self.sections: dict[str, list[str]] = {}
        self.summary: dict[str, int | str] = {}

    def add(self, section: str, message: str):
        self.sections.setdefault(section, []).append(message)

    def markdown(self, limit: int = 60) -> str:
        lines = ["# Informe del generador", ""]
        lines += [f"- {key}: {value}" for key, value in self.summary.items()]
        if not self.sections:
            lines += ["", "Sin discrepancias."]
        for section, messages in sorted(self.sections.items()):
            lines += ["", f"## {section} ({len(messages)})", ""]
            lines += [f"- {m}" for m in sorted(messages)[:limit]]
            if len(messages) > limit:
                lines.append(f"- … y {len(messages) - limit} más")
        return "\n".join(lines) + "\n"


def _csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as file:
        return list(csv.DictReader(file))


def load_hand_lists(folder: Path) -> dict:
    return {
        "communities": _csv(folder / "comunidades.csv"),
        "community_names": _csv(folder / "nombres-comunidades.csv"),
        "provinces": _csv(folder / "provincias.csv"),
        "islands": _csv(folder / "islas.csv"),
        "warning_zones": _csv(folder / "zonas-aviso.csv"),
        "comarcas": _csv(folder / "comarcas.csv"),
        "comarca_members": _csv(folder / "comarcas-municipios.csv"),
        "minor_entities": _csv(folder / "entidades-menores.csv"),
        "parts": _csv(folder / "partes-bilingues.csv"),
        "aliases": _csv(folder / "alias.csv"),
        "eu": _csv(folder / "paises-ue.csv"),
        "not_countries": _csv(folder / "paises-excluidos.csv"),
        "discarded_labels": _csv(folder / "descartes-wikidata.csv"),
        "sources": json.loads((folder / "fuentes.json").read_text(encoding="utf-8")),
    }


def _single(item: dict, key: str, label: str, identity: str, report: Report) -> str | None:
    values = sorted(item["codes"].get(key, ()))
    if len(values) > 1:
        report.add("Wikidata: varios valores", f"{identity}: {label} {', '.join(values)}")
        return None
    return values[0] if values else None


# The Catastro services cut names at 30 characters and often write the article at the end
# («COVES DE VINROMA LES») or leave it out («BLAZQUEZ»).
CATASTRO_NAME_LENGTH = 30
_LOWER_ARTICLES = {a.lower() for group in ARTICLES.values() for a in group}


def _catastro_key(text: str) -> str:
    key = normalize(text.lower())  # lower case first, so that «PUEBLA, LA» flips its article
    key = drop_article(key) or key
    words = key.split(" ")
    return " ".join(words[:-1]) if len(words) > 1 and words[-1] in _LOWER_ARTICLES else key


def catastro_name_matches(dgc_name: str, names: dict) -> bool:
    """Whether the Catastro writes one of the names we have, allowing for its cut and its
    articles. Only a cross-check: the link itself is by code."""
    forms = [names["official"], names["display"], *names.get("lang", {}).values(),
             *(a["name"] for a in names.get("aliases", []))]
    parts = list(names.get("parts", {}).values())
    if len(parts) == 2:
        forms += [f"{parts[0]}/{parts[1]}", f"{parts[1]}/{parts[0]}", *parts]
    target = _catastro_key(dgc_name)
    keys = {_catastro_key(form) for form in forms}
    if len(dgc_name) >= CATASTRO_NAME_LENGTH - 1:  # a cut on a space loses the space
        cut = normalize(dgc_name.lower())
        return any(normalize(form.lower()).startswith(cut) or key.startswith(target) for form, key in
                   zip(forms, map(_catastro_key, forms)))
    return target in keys


def _other_names(item: dict | None, known: set[str], identity: str, discarded: set) -> dict[str, str]:
    """Wikidata labels that differ from the names we already have, minus the ones discarded by
    hand (fuentes/descartes-wikidata.csv). A final qualifier in brackets («Neda (A Coruña)») is
    Wikidata disambiguation, not part of the name: no official name in Spain has brackets. A
    discard matches the label with or without it."""
    if not item:
        return {}
    names = {}
    for lang, raw in sorted(item["labels"].items()):
        label = re.sub(r"\s*\([^()]*\)$", "", raw)
        if lang not in LANGS or {(identity, lang, raw), (identity, lang, label)} & discarded:
            continue
        if normalize(label) not in known:
            names[lang] = label
    return names


def _attach_wikidata(record: dict, item: dict | None, qid: str | None, report: Report):
    """QID, OSM and GeoNames of the item; nothing if the item already belongs to another territory."""
    if not item or not qid:
        return
    record["codes"]["wikidata"] = qid
    for key, system, label in (("osm", "osm:relation", "OSM"), ("geonames", "geonames", "GeoNames")):
        value = _single(item, key, label, record["id"], report)
        if value:
            record["codes"][system] = value


def _pick(qids: list[str], items: dict, key: str, report: Report, section: str) -> str | None:
    """The only current item for a code; several are reported and none is chosen."""
    current = [q for q in qids if not items[q]["dissolved"]]
    if len(current) == 1:
        return current[0]
    if len(current) > 1:
        report.add(section, f"{key}: varios elementos {', '.join(sorted(current))}; no se enlaza")
    return None


def ign_name_matches(label: str, names: dict) -> bool:
    """Whether the IGN writes one of the names we have (it puts the article in front)."""
    forms = [names["official"], names["display"], *names.get("parts", {}).values()]
    parts = list(names.get("parts", {}).values())
    if len(parts) == 2:
        forms += [f"{parts[0]}/{parts[1]}", f"{parts[1]}/{parts[0]}"]
    return normalize(label) in {normalize(form) for form in forms}


def _attach_ign(record: dict, ccaa: str, units: list[list], capitals: list[list], have_units: bool,
                have_capitals: bool, report: Report):
    """BDDAE code and capital of a municipality, cross-checked with each other."""
    identity, display = record["id"], record["names"]["display"]
    code = record["codes"]["ine:municipio"]
    unit = None
    if len(units) > 1:
        report.add("IGN: límites", f"{identity}: varias unidades ({', '.join(u[0] for u in units)}); no se enlaza")
    elif units:
        unit = units[0]
        if unit[0][2:6] != ccaa + code[:2]:
            report.add("IGN: límites", f"{identity}: la unidad {unit[0]} no es de la comunidad {ccaa}; no se enlaza")
            unit = None
        else:
            record["codes"]["ign:bddae"] = unit[0]
            if not ign_name_matches(unit[2], record["names"]):
                report.add("IGN: nombre distinto", f"{identity} «{display}»: «{unit[2]}» ({unit[0]})")
    elif have_units:
        report.add("IGN: límites", f"{identity} «{display}» no está en los límites del IGN")
    if len(capitals) > 1:
        report.add("IGN: capitales", f"{identity}: varias capitales "
                                     f"({', '.join(c[1] for c in capitals)}); no se usa ninguna")
    elif capitals:
        _, entity, label, lon, lat, altitude = capitals[0]
        record["capital"] = {"name": label, "ine": entity, "lon": lon, "lat": lat}
        if altitude is not None:
            record["capital"]["altitude"] = altitude
        if unit and not geo.contains(unit[3], lon, lat):
            report.add("IGN: capital fuera del término",
                       f"{identity} «{display}»: «{label}» ({entity}) a {geo.distance(unit[3], lon, lat):.0f} m "
                       f"del límite")
    elif have_capitals:
        report.add("IGN: capitales", f"{identity} «{display}» sin capital en el IGN")


def build(inputs: dict, fuentes: Path, reference_date: str) -> tuple[dict, Report, list[list[str]]]:
    """(data for territorios.json, report, Wikipedia rows [id, lang, title])."""
    report = Report()
    hand = load_hand_lists(fuentes)
    spain_items = inputs["wikidata_spain"]
    country_items = inputs["wikidata_countries"]
    articles: list[list[str]] = []
    used_qids: dict[str, str] = {}

    def claim(qid: str | None, identity: str) -> str | None:
        """A QID identifies one territory; the first (highest level) keeps it."""
        if qid is None:
            return None
        if qid in used_qids:
            report.add("Wikidata: elemento compartido",
                       f"{qid} es a la vez {used_qids[qid]} y {identity}; se queda en {used_qids[qid]}")
            return None
        used_qids[qid] = identity
        return qid

    def add_articles(identity: str, item: dict | None):
        for lang, title in sorted((item or {}).get("articles", {}).items()):
            articles.append([identity, lang, title])

    aliases: dict[str, list[dict]] = {}
    for row in hand["aliases"]:
        aliases.setdefault(row["id"], []).append({"name": row["alias"], "lang": row["lang"], "kind": row["kind"],
                                                  **({"source": row["source"]} if row["source"] else {})})

    # Countries -----------------------------------------------------------------------------------
    by_alpha2: dict[str, list[str]] = {}
    for qid, item in country_items.items():
        for code in item["codes"].get("alpha2", ()):
            by_alpha2.setdefault(code, []).append(qid)
    eu = {row["alpha2"]: row for row in hand["eu"]}
    not_countries = {row["alpha2"] for row in hand["not_countries"]}
    discarded = {(row["id"], row["lang"], row["label"]) for row in hand["discarded_labels"]}
    countries = []
    for code in sorted(by_alpha2):
        if code in not_countries:
            continue
        if not re.fullmatch(r"[A-Z]{2}", code):
            report.add("Países", f"Código ISO no válido en Wikidata: {code!r}")
            continue
        current = sorted((q for q in by_alpha2[code] if not country_items[q]["dissolved"]),
                         key=lambda q: int(q[1:]))
        if not current:
            continue
        if len(current) > 1:
            report.add("Países", f"{code}: varios elementos {', '.join(current)}; se usa {current[0]}")
        qid = current[0]
        item = country_items[qid]
        identity = f"pais:{code}"
        labels = {lang: item["labels"][lang] for lang in LANGS if lang in item["labels"]}
        official = labels.get("es") or labels.get("en") or code
        record = {"id": identity, "level": "country", "parent": None, "codes": {"iso3166-1:alpha2": code},
                  "names": {"official": official, "display": official}}
        for key, system in (("alpha3", "iso3166-1:alpha3"), ("numeric", "iso3166-1:numeric")):
            value = _single(item, key, system, identity, report)
            if value:
                record["codes"][system] = value
        _attach_wikidata(record, item, claim(qid, identity), report)
        if labels:
            record["names"]["lang"] = labels
        if aliases.get(identity):
            record["names"]["aliases"] = aliases[identity]
        record["slug"] = slugify(official)
        if code in eu:
            record["eu"] = eu[code]["eu"] == "1"
            record["eea"] = eu[code]["eea"] == "1"
        countries.append(record)
        add_articles(identity, item)
    known_countries = {r["codes"]["iso3166-1:alpha2"] for r in countries}
    if "ES" not in known_countries:
        raise ValueError("Spain is missing from the Wikidata countries")
    for code in sorted(set(eu) - known_countries):
        raise ValueError(f"EU/EEA country {code} missing from Wikidata")

    # Spanish items by code -------------------------------------------------------------------------
    by_iso: dict[str, list[str]] = {}
    by_ine: dict[str, list[str]] = {}
    for qid, item in spain_items.items():
        for code in item["codes"].get("iso", ()):
            by_iso.setdefault(code, []).append(qid)
        for code in item["codes"].get("ine", ()):
            by_ine.setdefault(code, []).append(qid)

    # Autonomous communities ----------------------------------------------------------------------
    community_names: dict[str, dict] = {}
    for row in hand["community_names"]:
        community_names.setdefault(row["ine"], {})[row["lang"]] = row
    communities, time_zone = [], {}
    for row in hand["communities"]:
        identity = f"es:autonomia:{row['ine']}"
        names = {"official": row["official"], "display": row["display"]}
        lang = {code: n["name"] for code, n in community_names.get(row["ine"], {}).items()}
        short = {code: n["short"] for code, n in community_names.get(row["ine"], {}).items() if n["short"]}
        qid = claim(_pick(by_iso.get(row["iso3166_2"], []), spain_items, row["iso3166_2"], report,
                          "Wikidata: ISO 3166-2"), identity)
        item = spain_items.get(qid) if qid else None
        if item is None:
            report.add("Wikidata: sin elemento", f"{identity} ({row['iso3166_2']})")
        else:
            nuts = item["codes"].get("nuts", set())
            if nuts and row["nuts2"] not in nuts:
                report.add("NUTS", f"{identity}: {row['nuts2']} en fuentes/, {', '.join(sorted(nuts))} en Wikidata")
            for code in ("ast", "an"):
                if code in item["labels"]:
                    lang[code] = item["labels"][code]
        names["lang"] = dict(sorted(lang.items()))
        if short:
            names["short"] = dict(sorted(short.items()))
        if aliases.get(identity):
            names["aliases"] = aliases[identity]
        record = {"id": identity, "level": "autonomous_community", "subtype": row["subtype"], "parent": "pais:ES",
                  "codes": {"ine:autonomia": row["ine"], "iso3166-2": row["iso3166_2"], "nuts": row["nuts2"]},
                  "names": names}
        _attach_wikidata(record, item, qid, report)
        record.update(slug=slugify(row["display"]), time_zone=row["time_zone"], nuts1=row["nuts2"][:3])
        time_zone[row["ine"]] = row["time_zone"]
        communities.append(record)
        add_articles(identity, item)

    # Provinces -----------------------------------------------------------------------------------
    parts_by_id = {row["id"]: row for row in hand["parts"]}

    def parts_of(identity: str, official: str) -> dict[str, str]:
        row = parts_by_id.get(identity)
        if "/" not in official:
            if row:
                report.add("Nombres bilingües", f"{identity}: «{official}» ya no es bilingüe")
            return {}
        if not row or row["official"] != official:
            report.add("Nombres bilingües", f"{identity}: «{official}» sin idiomas revisados en fuentes/partes-bilingues.csv")
            return {}
        first, second = official.split("/", 1)
        return {row["first"]: flip_article(first.strip()), row["second"]: flip_article(second.strip())}

    ine_provinces = {p: (c, n) for p, c, n in inputs.get("ine_provinces") or []}
    if not ine_provinces:
        report.add("INE: provincias", "No se pudo leer la tabla de provincias del INE para contrastarla")
    # Official population (INE, padrón at 1 January): province totals and municipalities.
    population = (inputs.get("ine_population") or {}).get("values") or {}
    provinces, province_ccaa, province_nuts = [], {}, {}
    for row in hand["provinces"]:
        identity = f"es:provincia:{row['ine']}"
        if ine_provinces:
            ccaa, ine_name = ine_provinces.get(row["ine"], (None, None))
            if ccaa != row["autonomia"] or normalize(ine_name or "") != normalize(row["official"]):
                report.add("INE: provincias", f"{identity}: fuentes/ dice {row['autonomia']} «{row['official']}», "
                                              f"el INE {ccaa} «{ine_name}»")
        names = {"official": row["official"], "display": row["display"]}
        parts = parts_of(identity, row["official"])
        if parts:
            names["parts"] = parts
        qid = claim(_pick(by_iso.get(row["iso3166_2"], []), spain_items, row["iso3166_2"], report,
                          "Wikidata: ISO 3166-2"), identity) if row["iso3166_2"] else None
        item = spain_items.get(qid) if qid else None
        known = {normalize(names["official"]), normalize(names["display"]), *map(normalize, parts.values())}
        lang = _other_names(item, known, identity, discarded)
        if lang:
            names["lang"] = lang
        if aliases.get(identity):
            names["aliases"] = aliases[identity]
        codes = {"ine:provincia": row["ine"]}
        if row["iso3166_2"]:
            codes["iso3166-2"] = row["iso3166_2"]
        if row["nuts3"]:
            codes["nuts"] = row["nuts3"]
            nuts = item["codes"].get("nuts", set()) if item else set()
            if nuts and row["nuts3"] not in nuts:
                report.add("NUTS", f"{identity}: {row['nuts3']} en fuentes/, {', '.join(sorted(nuts))} en Wikidata")
        record = {"id": identity, "level": "province", "parent": f"es:autonomia:{row['autonomia']}",
                  "codes": codes, "names": names}
        _attach_wikidata(record, item, qid, report)
        record.update(slug=slugify(row["display"]), time_zone=time_zone[row["autonomia"]])
        if row["ine"] in population:
            record["stats"] = {"population": population[row["ine"]]}
        province_ccaa[row["ine"]] = row["autonomia"]
        province_nuts[row["ine"]] = row["nuts3"]
        provinces.append(record)
        add_articles(identity, item)

    # Islands ---------------------------------------------------------------------------------------
    # Cabildos (Canarias) and consells insulars (Illes Balears) group the municipalities of their
    # province without changing their parent. The INE gives each island its code, its name and its
    # municipalities; fuentes/islas.csv adds the Wikidata item and the NUTS 3 to cross-check with.
    hand_islands = {row["ine"]: row for row in hand["islands"]}
    island_rows = inputs.get("ine_islands") or []
    island_names: dict[str, set[str]] = {}
    island_of: dict[str, tuple[str, str]] = {}  # municipality -> (island id, INE check digit)
    for island, name, code, check in island_rows:
        island_names.setdefault(island, set()).add(name)
        island_of[code] = (f"es:isla:{island}", check)
    nuts_count: dict[str, int] = {}
    for row in hand["islands"]:
        nuts_count[row["nuts3"]] = nuts_count.get(row["nuts3"], 0) + 1
    islands, island_nuts3 = [], {}
    for island in sorted(island_names):
        identity, province = f"es:isla:{island}", island[:2]
        if len(island_names[island]) > 1:
            raise ValueError(f"INE island {island} has several names: {sorted(island_names[island])}")
        if province not in province_ccaa or province_nuts[province]:
            raise ValueError(f"{identity}: province {province} is not split into islands")
        official = next(iter(island_names[island]))
        display = display_name(official)
        row = hand_islands.get(island)
        if row is None:
            report.add("Islas", f"{identity} «{display}» no está en fuentes/islas.csv")
            row = {"nuts3": "", "wikidata": ""}
        qid = row["wikidata"] or None
        if qid and not re.fullmatch(r"Q[1-9][0-9]*", qid):
            raise ValueError(f"{identity}: invalid QID {qid!r}")
        item = spain_items.get(qid) if qid else None
        if item is None or item["dissolved"]:
            report.add("Wikidata: sin elemento", f"{identity} «{display}» ({qid or 'sin QID en fuentes/islas.csv'})")
            item = None
        qid = claim(qid, identity) if item else None
        names = {"official": official, "display": display}
        lang = _other_names(item, {normalize(official), normalize(display)}, identity, discarded)
        if lang:
            names["lang"] = lang
        if aliases.get(identity):
            names["aliases"] = aliases[identity]
        codes = {"ine:isla": island}
        # The NUTS 3 is a code of the island only when it holds no other island.
        if row["nuts3"] and nuts_count[row["nuts3"]] == 1:
            codes["nuts"] = row["nuts3"]
        nuts = item["codes"].get("nuts", set()) if item else set()
        if nuts and row["nuts3"] not in nuts:
            report.add("NUTS", f"{identity}: {row['nuts3']} en fuentes/, {', '.join(sorted(nuts))} en Wikidata")
        record = {"id": identity, "level": "island", "parent": f"es:provincia:{province}", "codes": codes,
                  "names": names}
        if row["nuts3"]:
            record["nuts3"] = island_nuts3[identity] = row["nuts3"]
        _attach_wikidata(record, item, qid, report)
        record.update(slug=slugify(display), time_zone=time_zone[province_ccaa[province]])
        islands.append(record)
        add_articles(identity, item)
    for island in sorted(set(hand_islands) - set(island_names)):
        report.add("Islas", f"{island} está en fuentes/islas.csv pero no en la tabla de islas del INE")
    island_provinces = {r["parent"].rsplit(":", 1)[1] for r in islands} | {code[:2] for code in hand_islands}

    # Municipalities ------------------------------------------------------------------------------
    lau_by_ine: dict[str, str] = {}
    for lau_code in inputs.get("lau") or {}:
        code = ine_code(lau_code)
        if code is None:
            report.add("Eurostat LAU", f"Código LAU sin forma INE: {lau_code}")
        elif code in lau_by_ine:
            report.add("Eurostat LAU", f"{code}: varios códigos LAU ({lau_by_ine[code]}, {lau_code})")
        else:
            lau_by_ine[code] = lau_code
    lau = inputs.get("lau") or {}
    # Catastro: the DGC gives both codes, so the link is by code; the name is only a cross-check.
    dgc_by_ine: dict[str, list[list[str]]] = {}
    for dgc, ine, dgc_name in inputs.get("catastro") or []:
        dgc_by_ine.setdefault(ine, []).append([dgc, dgc_name])
    catastro_provinces = set(inputs.get("catastro_provinces") or [])
    if dgc_by_ine:
        expected = set(province_ccaa) - set(FORAL)
        for code in sorted(expected - catastro_provinces):
            report.add("Catastro", f"es:provincia:{code} no está en el Catastro")
        for code in sorted(catastro_provinces - expected):
            report.add("Catastro", f"El Catastro da la provincia {code}, que no se esperaba")
    # IGN: capital of each municipality (núcleos marked as such) and municipal units of the BDLJE.
    capitals_by_ine: dict[str, list[list]] = {}
    for row in inputs.get("ign_capitals") or []:
        capitals_by_ine.setdefault(row[0], []).append(row)
    units_by_ine: dict[str, list[list]] = {}
    for unit in inputs.get("ign_units") or []:
        units_by_ine.setdefault(unit[0][-5:], []).append(unit)
    area_in_m2 = inputs.get("lau_area_unit", "m2") == "m2"
    # Changes registered in the REL since the dictionary (INE): new names are applied, the previous
    # one stays as an alias; municipalities created or dissolved wait for next year's dictionary.
    renames: dict[str, list[dict]] = {}
    def changes_note(message: str):
        report.add("INE: cambios del año", message)

    ine_changes = inputs.get("ine_changes")
    if ine_changes is None:
        changes_note("No se pudo leer la página de cambios del año: los nombres son los del diccionario")
    elif ine_changes["since"] != reference_date:
        changes_note(f"La página de cambios empieza el {ine_changes['since']} y el diccionario es del "
                     f"{reference_date}: no se aplica")
    else:
        for change in ine_changes["changes"]:
            if change["kind"] in ("renamed", "corrected"):
                renames.setdefault(change["code"], []).append(change)
            else:
                verb = "creado" if change["kind"] == "created" else "desaparecido"
                changes_note(f"{change['code']} «{change['name']}» {verb} el {change['date']} ({change['other']}); "
                             f"entrará con el diccionario del año siguiente")
    # Names that were official before the dictionary (INE, changes of each year), newest first. A
    # municipality that no longer exists keeps none: it is not in the catalogue.
    former_names: dict[str, list[dict]] = {}
    for row in sorted(inputs.get("ine_former_names") or [], key=lambda r: r["until"], reverse=True):
        former_names.setdefault(row["code"], []).append(row)
    municipalities, ine_codes = [], set()
    island_nuts: dict[str, set] = {}
    for code, check, official, ccaa in inputs["municipalities"]:
        identity = f"es:municipio:{code}"
        ine_codes.add(code)
        province = code[:2]
        if province_ccaa.get(province) != ccaa:
            raise ValueError(f"{identity}: community {ccaa} does not match fuentes/provincias.csv")
        # A municipality may change twice in a year (the page puts the newest first) and two changes may share
        # a date or have none: each one goes from the name it replaces, the oldest first.
        pending, replaced = sorted(renames.pop(code, []), key=lambda c: c["date"] or ""), []
        for change in pending:
            if change["check"] != check:
                changes_note(f"{identity}: dígito de control {change['check']} en la página de "
                             f"cambios, {check} en el diccionario")
        while change := next((c for c in pending if c["previous"] == official), None):
            pending.remove(change)
            replaced.insert(0, (official, change["date"]))
            report.add("INE: nombres nuevos", f"{identity}: «{official}» → «{change['name']}» "
                                              f"(REL, {change['date'] or 'sin fecha'})")
            official = change["name"]
        for change in pending:
            if change["name"] != official:
                changes_note(f"{identity}: el cambio de «{change['previous']}» a "
                             f"«{change['name']}» no parte de «{official}»; no se aplica")
        display = display_name(official)
        names = {"official": official, "display": display}
        parts = parts_of(identity, official)
        if parts:
            names["parts"] = parts
        qid = claim(_pick(by_ine.get(code, []), spain_items, code, report, "Wikidata: código INE"), identity)
        item = spain_items.get(qid) if qid else None
        if item is None and code not in by_ine:
            report.add("Wikidata: sin elemento", f"{identity} «{display}»")
        known = {normalize(official), normalize(display), *map(normalize, parts.values())}
        lang = _other_names(item, known, identity, discarded)
        if lang:
            names["lang"] = lang
        if aliases.get(identity):
            names["aliases"] = aliases[identity]
        for former, until in replaced:  # newest first: a name used twice keeps its last date
            name = display_name(former)
            if name != display and all(name != a["name"] for a in names.get("aliases", [])):
                names["aliases"] = [*names.get("aliases", []), {
                    "name": name, "lang": None, "kind": "former_official", "source": "ine", "until": until}]
        for row in former_names.get(code, []):
            name = display_name(row["name"])
            if name != display and all(name != a["name"] for a in names.get("aliases", [])):
                names["aliases"] = [*names.get("aliases", []), {
                    "name": name, "lang": None, "kind": "former_official", "source": "ine", "until": row["until"]}]
        codes = {"ine:municipio": code, "ine:municipio:dc": code + check}
        record = {"id": identity, "level": "municipality", "parent": f"es:provincia:{province}",
                  "codes": codes, "names": names}
        stats = {}
        if code in population:
            stats["population"] = population[code]
        else:
            report.add("INE: población", f"{identity} «{display}» sin población del INE")
        if code in lau_by_ine:
            fields = lau[lau_by_ine[code]]
            codes["lau"] = lau_by_ine[code]
            nuts3 = fields.get("nuts3")
            if nuts3:
                record["nuts3"] = nuts3
                if province_nuts[province] and nuts3 != province_nuts[province]:
                    report.add("Eurostat LAU", f"{identity}: NUTS 3 {nuts3}, su provincia {province_nuts[province]}")
                if not province_nuts[province]:
                    island_nuts.setdefault(province, set()).add(nuts3)
            try:
                area = float(fields["area"])
                stats["area_km2"] = round(area / 1_000_000 if area_in_m2 else area, 3)
            except (KeyError, ValueError):
                pass
            for key in ("degurba", "coastal", "city", "fua"):
                if fields.get(key):
                    stats[key] = fields[key]
        elif lau:
            report.add("Eurostat LAU", f"{identity} «{display}» no está en la tabla LAU")
        if code in island_of:
            island, island_check = island_of[code]
            record["island"] = island
            if island_check != check:
                report.add("Islas", f"{identity} «{display}»: dígito de control {island_check} en la tabla de "
                                    f"islas, {check} en el diccionario")
            if record.get("nuts3") and island_nuts3.get(island) not in (None, record["nuts3"]):
                report.add("Islas", f"{identity} «{display}»: en {island} según el INE, pero su NUTS 3 es "
                                    f"{record['nuts3']} y el de la isla {island_nuts3[island]}")
        elif province in island_provinces and island_rows:
            report.add("Islas", f"{identity} «{display}» no está en la tabla de islas del INE")
        entries = dgc_by_ine.get(code, [])
        if len(entries) > 1:
            report.add("Catastro", f"{identity}: varios códigos DGC "
                                   f"({', '.join(e[0] for e in entries)}); no se enlaza")
        elif entries:
            dgc, dgc_name = entries[0]
            codes["dgc:municipio"] = dgc
            if not catastro_name_matches(dgc_name, names):
                report.add("Catastro: nombre distinto", f"{identity} «{display}»: «{dgc_name}» ({dgc})")
        elif province in catastro_provinces:
            report.add("Catastro", f"{identity} «{display}» no está en el Catastro")
        _attach_wikidata(record, item, qid, report)
        _attach_ign(record, ccaa, units_by_ine.get(code, []), capitals_by_ine.get(code, []),
                    bool(units_by_ine), bool(capitals_by_ine), report)
        record.update(slug=slugify(display), time_zone=time_zone[ccaa])
        if stats:
            record["stats"] = stats
        municipalities.append(record)
        add_articles(identity, item)

    # Judicial districts -----------------------------------------------------------------------------
    # The Censo Judicial (Ministerio de Justicia) gives the district of every municipality and its
    # seat. A district takes the name of its seat; its parent is the province (none crosses one) and,
    # as with the islands, its municipalities keep the province as parent.
    district_rows = inputs.get("judicial_districts") or []
    by_code = {r["codes"]["ine:municipio"]: r for r in municipalities}
    seats: dict[str, str] = {}
    for code, district, seat in district_rows:
        seats.setdefault(district, seat)
        if code not in by_code:
            report.add("Partidos judiciales", f"{code} está en el Censo Judicial (partido {district}) pero no en el "
                                              f"diccionario de municipios")
    districts = []
    for district, seat in sorted(seats.items()):
        head = by_code.get(seat)
        if head is None:
            report.add("Partidos judiciales", f"Partido {district}: su sede {seat} no está en el diccionario de "
                                              f"municipios; no se usa")
            continue
        if district[:2] not in province_ccaa:
            raise ValueError(f"Judicial district {district} of an unknown province")
        names = {"official": head["names"]["official"], "display": head["names"]["display"]}
        if "parts" in head["names"]:
            names["parts"] = dict(head["names"]["parts"])
        if aliases.get(f"es:partido:{district}"):
            names["aliases"] = aliases[f"es:partido:{district}"]
        districts.append({"id": f"es:partido:{district}", "level": "judicial_district",
                          "parent": f"es:provincia:{district[:2]}", "codes": {"mjusticia:partido": district},
                          "names": names, "seat": head["id"], "slug": head["slug"], "time_zone": head["time_zone"]})
    kept = {r["codes"]["mjusticia:partido"] for r in districts}
    for code, district, _ in district_rows:
        if code in by_code and district in kept:
            by_code[code]["judicial_district"] = f"es:partido:{district}"
    if district_rows:
        for record in municipalities:
            if "judicial_district" not in record:
                report.add("Partidos judiciales", f"{record['id']} «{record['names']['display']}» sin partido "
                                                  f"judicial en el Censo Judicial")
    else:
        report.add("Partidos judiciales", "Sin datos del Censo Judicial")

    # AEMET warning zones ------------------------------------------------------------------------------
    # Meteoalerta issues its warnings by zone. The zone of each municipality comes from the master of
    # AEMET OpenData, plus the municipalities checked by hand that it leaves out (fuentes/zonas-aviso.csv,
    # each with the AEMET page that names its zone); the name of each zone, from the table of the zone
    # boundaries. Like a judicial district, a zone groups municipalities of one province, which keep
    # the province as parent. A municipality without a zone is reported, never guessed from a map.
    zone_rows = inputs.get("aemet_municipalities") or []
    zone_names = dict(inputs.get("aemet_zones") or [])
    zone_of: dict[str, str] = {}
    for code, zone in zone_rows:
        if code in by_code:
            zone_of[code] = zone
        else:
            report.add("Zonas de aviso", f"{code} está en el maestro de AEMET (zona {zone}) pero no en el "
                                         f"diccionario de municipios")
    for row in hand["warning_zones"]:
        code, zone = row["ine"], row["zona"]
        if code in zone_of:
            report.add("Zonas de aviso", f"{code} ya está en el maestro de AEMET (zona {zone_of[code]}): sobra en "
                                         f"fuentes/zonas-aviso.csv")
        elif code not in by_code:
            report.add("Zonas de aviso", f"{code} está en fuentes/zonas-aviso.csv pero no en el diccionario de "
                                         f"municipios")
        elif zone_rows:
            zone_of[code] = zone
    members: dict[str, list[str]] = {}
    for code, zone in sorted(zone_of.items()):
        members.setdefault(zone, []).append(code)
    zones = []
    for zone, codes in sorted(members.items()):
        in_provinces = sorted({code[:2] for code in codes})
        if zone not in zone_names or len(in_provinces) != 1:
            why = "no está en la delimitación de AEMET" if zone not in zone_names else \
                f"tiene municipios de varias provincias ({', '.join(in_provinces)})"
            report.add("Zonas de aviso", f"Zona {zone}: {why}; quedan sin zona {', '.join(codes)}")
            continue
        identity, name = f"es:zona-aviso:{zone}", zone_names[zone]
        names = {"official": name, "display": name}
        if aliases.get(identity):
            names["aliases"] = aliases[identity]
        zones.append({"id": identity, "level": "warning_zone", "parent": f"es:provincia:{in_provinces[0]}",
                      "codes": {"aemet:zona": zone}, "names": names, "slug": slugify(name),
                      "time_zone": by_code[codes[0]]["time_zone"]})
        for code in codes:
            by_code[code]["warning_zone"] = identity
    if zone_rows:
        for zone in sorted(set(zone_names) - set(members)):
            report.add("Zonas de aviso", f"Zona {zone} «{zone_names[zone]}» sin municipios en el maestro de AEMET")
        for record in municipalities:
            if "warning_zone" not in record:
                report.add("Zonas de aviso", f"{record['id']} «{record['names']['display']}» sin zona de aviso de "
                                             f"AEMET")
    else:
        report.add("Zonas de aviso", "Sin datos del maestro de municipios de AEMET")

    # Comarcas -----------------------------------------------------------------------------------------
    # Only the comarcas that are a local entity: those of Catalonia (with Aran and the Lluçanès, created
    # by law in 2023 although its council will not exist until after the 2027 local elections), those of
    # Aragon, the cuadrillas of Álava and El Bierzo. fuentes/comarcas.csv lists them, reviewed against
    # the Registro de Entidades Locales; the members come every month from Idescat and Aragón Open
    # Data, by INE code, and from fuentes/comarcas-municipios.csv in Álava and El Bierzo. The parent of
    # a comarca is its community, since some cross a provincial border; municipalities keep their
    # province and also carry the field `comarca`.
    comarca_rows = {}
    for row in hand["comarcas"]:
        if not re.fullmatch(r"[0-9]{4}", row["codigo"]) or row["codigo"][:2] != row["autonomia"] \
                or row["autonomia"] not in province_ccaa.values() or row["tipo"] not in COMARCA_TYPES \
                or not re.fullmatch(r"(06[0-9]{6})?", row["rel"]) or row["codigo"] in comarca_rows:
            raise ValueError(f"fuentes/comarcas.csv: fila no válida o repetida: {row}")
        comarca_rows[row["codigo"]] = row
    by_regional = {(row["autonomia"], row["autonomico"]): code for code, row in comarca_rows.items() if row["autonomico"]}
    comarca_of: dict[str, str] = {}
    for ccaa, label, rows in (("09", "Idescat", inputs.get("idescat_comarcas")),
                              ("02", "Aragón Open Data", inputs.get("aragon_comarcas"))):
        if not rows:
            report.add("Comarcas", f"Sin datos de {label}")
        for code, number in rows or []:
            comarca = by_regional.get((ccaa, number))
            if comarca is None:
                report.add("Comarcas", f"{label}: {code} en la comarca {number}, que no está en fuentes/comarcas.csv")
            elif code not in by_code or province_ccaa[code[:2]] != ccaa:
                report.add("Comarcas", f"{label}: {code} (comarca {number}) no es un municipio de la comunidad {ccaa} "
                                       f"en el diccionario")
            else:
                comarca_of[code] = comarca
    unknown = []
    for row in hand["comarca_members"]:
        code, comarca = row["ine"], row["comarca"]
        if comarca not in comarca_rows or comarca_rows[comarca]["autonomico"] or code in comarca_of \
                or (code in by_code and province_ccaa[code[:2]] != comarca_rows[comarca]["autonomia"]):
            raise ValueError(f"fuentes/comarcas-municipios.csv: fila no válida, repetida o de otra comunidad: {row}")
        if code in by_code:
            comarca_of[code] = comarca
        else:
            unknown.append(code)
    if unknown:
        report.add("Comarcas", f"En fuentes/comarcas-municipios.csv pero no en el diccionario de municipios: "
                               f"{', '.join(unknown)}")
    comarcas = []
    comarca_size = Counter(comarca_of.values())
    empty = [f"{code} «{row['official']}»" for code, row in sorted(comarca_rows.items()) if not comarca_size[code]]
    if empty:
        report.add("Comarcas", f"Comarcas sin municipios, que no se publican: {', '.join(empty)}")
    for code, row in sorted(comarca_rows.items()):
        identity, official = f"es:comarca:{code}", row["official"]
        if not comarca_size[code]:
            continue
        names = {"official": official, "display": display_name(official)}
        parts = parts_of(identity, official)
        if parts:
            names["parts"] = parts
        if aliases.get(identity):
            names["aliases"] = aliases[identity]
        codes = {"rel:comarca": row["rel"]} if row["rel"] else {}
        if row["autonomico"]:
            codes[REGIONAL_COMARCA_CODES[row["autonomia"]]] = row["autonomico"]
        comarcas.append({"id": identity, "level": "comarca", "parent": f"es:autonomia:{row['autonomia']}",
                         "codes": codes, "names": names, "type": row["tipo"], "slug": slugify(names["display"]),
                         "time_zone": "Europe/Madrid"})
    for code, comarca in comarca_of.items():
        if comarca_size[comarca]:
            by_code[code]["comarca"] = f"es:comarca:{comarca}"
    for record in municipalities:
        code = record["codes"]["ine:municipio"]
        if "comarca" not in record and (province_ccaa[code[:2]] in ("02", "09") or code[:2] == "01"):
            report.add("Comarcas", f"{record['id']} «{record['names']['display']}» sin comarca")

    # Minor local entities ----------------------------------------------------------------------------
    # The entities below the municipality that the Registro de Entidades Locales lists (EATIM): concejos
    # of Álava and Navarra, entidades locales menores, parroquias rurales of Asturias, entidades locales
    # autónomas of Andalucía, entitats municipals descentralitzades of Catalonia. fuentes/entidades-menores.csv
    # comes from an export of the Registro reviewed by hand, with the municipality by INE code and the
    # legal category; the REL number (04, province and order) is the identifier. Its parent is the
    # municipality; no match with the population entities of the INE is assumed.
    minor_entities, minor_seen, minor_missing = [], set(), {}
    for row in hand["minor_entities"]:
        rel, code = row["rel"], row["ine"]
        if not re.fullmatch(r"04[0-9]{6}", rel) or not re.fullmatch(r"[0-9]{5}", code) or rel[2:4] != code[:2] \
                or row["tipo"] not in MINOR_ENTITY_TYPES or not row["official"].strip() or rel in minor_seen:
            raise ValueError(f"fuentes/entidades-menores.csv: fila no válida o repetida: {row}")
        minor_seen.add(rel)
        municipality = by_code.get(code)
        if municipality is None:
            minor_missing[code] = minor_missing.get(code, 0) + 1
            continue
        identity, official = f"es:entidad-menor:{rel}", row["official"]
        names = {"official": official, "display": display_name(official)}
        parts = parts_of(identity, official)
        if parts:
            names["parts"] = parts
        if aliases.get(identity):
            names["aliases"] = aliases[identity]
        minor_entities.append({"id": identity, "level": "minor_local_entity", "parent": municipality["id"],
                               "codes": {"rel:eatim": rel}, "names": names, "type": row["tipo"],
                               "slug": slugify(names["display"]), "time_zone": municipality["time_zone"]})
    for code, count in sorted(minor_missing.items()):
        report.add("Entidades locales menores", f"{code} no está en el diccionario de municipios; no se publican "
                                                f"{count} entidad(es) de fuentes/entidades-menores.csv")

    missing = [row["ine"] for row in hand["provinces"] if row["ine"] not in population]
    if missing:
        report.add("INE: población", f"Provincias sin población del INE: {', '.join(missing)}")
    for code in sorted(c for c in population if len(c) == 5 and c not in ine_codes):
        report.add("INE: población", f"{code}: población del INE ({population[code]}) de un municipio que no está "
                                     f"en el diccionario")
    for province in sorted(c for c in population if len(c) == 2):
        total = sum(v for c, v in population.items() if len(c) == 5 and c[:2] == province)
        if total != population[province]:
            report.add("INE: población", f"es:provincia:{province}: sus municipios suman {total} y el total del "
                                         f"INE es {population[province]}")
    for code in sorted(set(lau_by_ine) - ine_codes):
        fields = lau[lau_by_ine[code]]
        report.add("Eurostat LAU", f"{lau_by_ine[code]} «{fields.get('name_national', '')}» no está en el INE")
    for code in sorted(set(dgc_by_ine) - ine_codes):
        for dgc, dgc_name in dgc_by_ine[code]:
            report.add("Catastro: no está en el INE", f"{dgc} «{dgc_name}» (INE {code})")
    # A DGC code given to two municipalities identifies neither of them.
    dgc_holders: dict[str, list[dict]] = {}
    for record in municipalities:
        if "dgc:municipio" in record["codes"]:
            dgc_holders.setdefault(record["codes"]["dgc:municipio"], []).append(record)
    for dgc, records in sorted(dgc_holders.items()):
        if len(records) > 1:
            for record in records:
                del record["codes"]["dgc:municipio"]
            report.add("Catastro", f"Código DGC {dgc} en {', '.join(r['id'] for r in records)}; no se usa en ninguno")
    # Some Catastro offices (gerencias) are not provinces: Jerez, Cartagena, Gijón, Vigo, Ceuta and
    # Melilla have their own two digits, which start the DGC code and the rustic references.
    offices: dict[tuple[str, str], int] = {}
    for record in municipalities:
        dgc = record["codes"].get("dgc:municipio")
        if dgc and dgc[:2] != record["codes"]["ine:municipio"][:2]:
            key = (record["codes"]["ine:municipio"][:2], dgc[:2])
            offices[key] = offices.get(key, 0) + 1
    for (province, office), count in sorted(offices.items()):
        report.add("Notas", f"es:provincia:{province}: {count} municipio(s) con la delegación {office} del Catastro")
    for code in sorted(set(units_by_ine) - ine_codes):
        for unit_code, kind, label, _ in units_by_ine[code]:
            report.add("IGN: límites", f"{unit_code} «{label}» ({kind or 'sin tipo'}) no es un municipio del INE")
    for code in sorted(set(capitals_by_ine) - ine_codes):
        for _, entity, label, *_ in capitals_by_ine[code]:
            report.add("IGN: capitales", f"{entity} «{label}» es capital de {code}, que no está en el INE")
    for code in sorted(set(by_ine) - ine_codes):
        report.add("Wikidata: código INE", f"{code} ({', '.join(sorted(by_ine[code]))}) no está en el INE")
    for code, changes in sorted(renames.items()):
        for change in changes:
            changes_note(f"{code} «{change['name']}» (antes «{change['previous']}») no está en el diccionario")
    for code in sorted(set(island_of) - ine_codes):
        report.add("Islas", f"{code} está en la tabla de islas del INE ({island_of[code][0]}) pero no en el "
                            f"diccionario de municipios")
    with_members = {r["island"] for r in municipalities if "island" in r}
    for record in islands:
        if record["id"] not in with_members:
            report.add("Islas", f"{record['id']} sin municipios")
    for province, nuts in sorted(island_nuts.items()):
        report.add("Notas", f"es:provincia:{province} reparte sus municipios en las NUTS 3 {', '.join(sorted(nuts))}")
    for identity in sorted(set(parts_by_id) - {r["id"] for r in provinces + municipalities + comarcas + minor_entities}):
        report.add("Nombres bilingües", f"{identity} está en fuentes/partes-bilingues.csv pero no en el catálogo")
    # A Wikidata label that is the name of another municipality is either a real homonym or an
    # error in Wikidata: listed for review, never removed silently.
    by_name: dict[str, set[str]] = {}
    for record in municipalities:
        by_name.setdefault(normalize(record["names"]["display"]), set()).add(record["id"])
    for record in municipalities:
        for lang, label in record["names"].get("lang", {}).items():
            others = sorted(by_name.get(normalize(label), set()) - {record["id"]})
            if others:
                report.add("Wikidata: nombre de otro municipio",
                           f"{record['id']} «{record['names']['display']}»: {lang} «{label}» es también "
                           f"{', '.join(others)}")
    if len(countries) != 249:
        report.add("Países", f"{len(countries)} países en lugar de los 249 códigos asignados de ISO 3166-1")
    # A code from Wikidata that two territories share identifies neither of them.
    holders: dict[tuple[str, str], list[dict]] = {}
    for record in countries + communities + provinces + islands + municipalities + districts + zones + comarcas \
            + minor_entities:
        for system in ("osm:relation", "geonames"):
            if system in record["codes"]:
                holders.setdefault((system, record["codes"][system]), []).append(record)
    for (system, value), records in sorted(holders.items()):
        if len(records) > 1:
            for record in records:
                del record["codes"][system]
            report.add("Wikidata: código repetido",
                       f"{system} {value} en {', '.join(r['id'] for r in records)}; no se usa en ninguno")
    known_ids = {r["id"] for r in countries + communities + provinces + islands + municipalities + districts
                 + zones + comarcas + minor_entities}
    for identity in sorted(set(aliases) - known_ids):
        raise ValueError(f"Alias for unknown territory {identity}")

    report.summary.update({
        "Países": len(countries), "Comunidades y ciudades autónomas": len(communities),
        "Provincias": len(provinces), "Islas": len(islands), "Municipios": len(municipalities),
        "Municipios con Wikidata": sum("wikidata" in r["codes"] for r in municipalities),
        "Municipios con código LAU": sum("lau" in r["codes"] for r in municipalities),
        "Municipios con código DGC": sum("dgc:municipio" in r["codes"] for r in municipalities),
        "Municipios con nombre bilingüe": sum("parts" in r["names"] for r in municipalities),
        "Municipios con capital (IGN)": sum("capital" in r for r in municipalities),
        "Municipios con límites (IGN)": sum("ign:bddae" in r["codes"] for r in municipalities),
        "Municipios con isla": sum("island" in r for r in municipalities),
        "Partidos judiciales": len(districts),
        "Municipios con partido judicial": sum("judicial_district" in r for r in municipalities),
        "Zonas de aviso (AEMET)": len(zones),
        "Municipios con zona de aviso": sum("warning_zone" in r for r in municipalities),
        "Comarcas": len(comarcas),
        "Municipios con comarca": sum("comarca" in r for r in municipalities),
        "Entidades locales menores": len(minor_entities),
    })
    data = {"schema": 1, "reference_date": reference_date,
            "territories": countries + communities + provinces + islands + municipalities + districts + zones
                          + comarcas + minor_entities}
    return data, report, articles
