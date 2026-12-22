"""Elektronik-Inventar in Grocy: Bauteilart, Datenblatt, Eckdaten in der Beschreibung,
Bestellnummer, Hersteller, Bezugsquelle, Enthaelt/Verbaut in.

Grundsatz (Jonathan): ALLES laeuft ueber Tags, nicht ueber Produktgruppen. Elektronik-Produkte
tragen den manuellen Tag "Elektronik" (grocy_tags.py) und werden darueber von allen
Lebensmittel-Ablaeufen (automatischer OFF-Lookup, Namenspruefung/Stammdatenpflege, Lebensmittel-
Bildsuche) ausgeschlossen - siehe JOB_EXCLUDE_TAGS in grocy_tags.py. Die Produktgruppe
"Elektronik" existiert nur zur Ordnung in der Grocy-Oberflaeche und steuert nichts.

install(server) registriert:
  * set_electronics_component: legt ein Elektronik-Bauteil an ODER aendert ein bestehendes,
    in einem Aufruf (ersetzt die fruehere Aufteilung in create_electronics_product und
    get/set_electronics_fields). Gesucht wird per product_id oder name; existiert das Produkt
    noch nicht, wird es angelegt - Tag "Elektronik" + "Stammdaten gepflegt" werden dabei ATOMAR
    zusammen mit dem Anlegen gesetzt, damit der Lebensmittel-Auto-Queue-Worker (grocy_tags.py)
    niemals ein Zeitfenster sieht, in dem das Produkt "Stammdaten gepflegt" traegt, aber noch
    nicht "Elektronik". Die Lagereinheit (server.QU_STOCK) hat Vorrang: beim Anlegen werden
    alle vier Einheitenfelder (Lager, Einkauf, Verbrauch, Preis) ueber server.units_from_stock()
    darauf gesetzt - server.QU_PURCHASE zaehlt hier nicht. Bauteilart, Hersteller,
    Bestellnummer, Bezugsquelle und Datenblatt-Link werden direkt gesetzt; "Enthaelt"/
    "Verbaut in" werden ueber contains_add/contains_remove bzw. installed_in_add/
    installed_in_remove gepflegt - nie als ganzer Text neu geschrieben, die Gegenrichtung
    (A enthaelt B <=> B ist verbaut in A) wird automatisch mitgepflegt.
  * get_electronics_component: liest ein Bauteil komplett (per product_id oder name), loest
    "Enthaelt"/"Verbaut in" zu id/name/bauteilart auf und meldet in "missing", welche
    Pflegeschritte offen sind. Ohne product_id/name: Filterliste ueber alle Elektronik-Produkte
    nach Bauteilart und/oder einem Namens-Suchbegriff, ebenfalls mit "missing" je Treffer.
  * download_product_datasheet: Datenblatt per URL herunterladen und als Datei anhaengen
    (analog den Bild-Jobs in server.py), oder - wenn kein direkter Dateidownload moeglich ist
    (die URL liefert nur eine Webseite) - nur den Link hinterlegen.

Datenblatt und Eckdaten (Jonathan): Jedes Bauteil hat ein Datenblatt (Datei und/oder Link) -
das PDF ist die verbindliche Quelle fuer alle technischen Angaben. In der normalen
Produktbeschreibung (description, NICHT ein eigenes Zusatzfeld) stehen die Eckdaten je
Bauteilart, siehe ECKDATEN_FIELDS unten (z. B. Mikrocontroller: Familie, Versorgungsspannung,
max. Strom je Pin/gesamt, Flash/RAM, Funk, Gehaeuse). Fehlen sie, holt sich der Aufrufer
(Claude) die Werte aus dem Datenblatt (PDF) und traegt sie per set_electronics_component() in
description ein; dort gehoert auch ein Hinweis, aus welchem Datenblatt die Werte stammen.
get_electronics_component() meldet fehlende Schritte ueber "missing" (moegliche Werte:
"datenblatt", "bauteilart", "eckdaten_beschreibung") und liefert bei bekannter Bauteilart und
fehlenden Eckdaten zusaetzlich "eckdaten_felder" als Ausfuellhilfe.

"Enthaelt"/"Verbaut in" (produkt_enthaelt / produkt_verbaut_in): je eine Zeile pro referenzierter
Produkt-ID, z.B. "430". Das Lesen (_parse_id_list) versteht zur Sicherheit auch das fruehere
Format "ID | Rolle: Name" (die fuehrenden Ziffern einer Zeile werden als ID gelesen), geschrieben
wird aber immer nur noch die ID.

Datenblatt als Datei: Grocy kennt fuer Zusatzfelder keinen eigenen Dateityp, der sich fuer
einen beliebigen Upload per URL eignet (geprueft 2026-12-01: ensure_fields() versucht trotzdem
zuerst den Typ "link" fuer die Link-Felder und faellt bei Ablehnung automatisch auf
"text-single-line" zurueck - das Ergebnis steht in FIELD_TYPES nach dem ersten Start im
Add-on-Log). Die Datei selbst liegt deshalb im generischen Grocy-Dateispeicher, in der dafuer
vorgesehenen festen Gruppe "equipmentmanuals" (Grocy laesst beim /files-Endpunkt nur eine feste
Liste von Gruppennamen zu - equipmentmanuals, recipepictures, productpictures, userfiles,
userpictures; ein frei erfundener Gruppenname wie "productdocuments" wird mit 400 "Invalid
file group" abgelehnt, geprueft 2026-12-01 gegen die laufende Grocy-Instanz); das Zusatzfeld
speichert nur den Dateinamen.
"""

import base64
import re

import httpx

import grocy_tags

FILE_GROUP = "equipmentmanuals"
DATASHEET_FILE_FIELD = "produkt_datenblatt_datei"
DATASHEET_LINK_FIELD = "produkt_datenblatt_link"
ORDERNR_FIELD = "produkt_bestellnummer"
MANUFACTURER_FIELD = "produkt_hersteller"
SOURCE_FIELD = "produkt_bezugsquelle"
BAUTEILART_FIELD = "produkt_bauteilart"
CONTAINS_FIELD = "produkt_enthaelt"
INSTALLED_IN_FIELD = "produkt_verbaut_in"

BAUTEILART_OPTIONS = [
    "Board", "Mikrocontroller", "Spannungsregler", "Sensor", "Aktor", "LED",
    "Widerstand", "Kondensator", "Transistor/MOSFET", "Stecker/Kabel", "Sonstiges",
]

# Eckdaten je Bauteilart, die in der Produktbeschreibung stehen sollen (Quelle: Datenblatt).
# "Sonstiges" hat bewusst keine festen Eckdaten.
ECKDATEN_FIELDS = {
    "Mikrocontroller": "Familie, Versorgungsspannung, max. Strom je Pin/gesamt, Flash/RAM, Funk, Gehaeuse",
    "Board": "Mikrocontroller, Regler (Typ + max. Strom), Eingangsspannung, nutzbare/Sonderpins, Abmessungen, Anschluss",
    "Spannungsregler": "Typ, Ausgangsspannung, max. Strom, Eingangsbereich, Dropout/Wirkungsgrad, Gehaeuse",
    "Sensor": "Messgroesse, Schnittstelle, Versorgungsspannung, Messbereich/Genauigkeit, I2C-Adresse",
    "Aktor": "Art, Betriebsspannung, Strom/Leistung, Ansteuerung",
    "LED": "Farbe, Durchlassspannung, Nenn-/Maximalstrom, Bauform, adressierbar",
    "Widerstand": "Wert, Toleranz, Leistung, Bauform",
    "Kondensator": "Wert, Toleranz, Spannungsfestigkeit, Bauform",
    "Transistor/MOSFET": "Typ, max. Spannung/Strom, Gate-Schwelle/Rds(on) bzw. hFE, Gehaeuse, 3,3-V-Logikpegel",
    "Stecker/Kabel": "Typ, Polzahl, Rastermass, Strombelastbarkeit",
}

# (Zusatzfeld, Beschriftung, bevorzugter Typ, Preset-Config oder None) - bei Ablehnung des
# bevorzugten Typs durch Grocy faellt ensure_fields() auf "text-single-line" zurueck.
FIELD_SPECS = [
    (DATASHEET_FILE_FIELD, "Datenblatt (Datei)", "text-single-line", None),
    (DATASHEET_LINK_FIELD, "Datenblatt (Link)", "link", None),
    (ORDERNR_FIELD, "Bestellnummer", "text-single-line", None),
    (MANUFACTURER_FIELD, "Hersteller", "text-single-line", None),
    (SOURCE_FIELD, "Bezugsquelle", "link", None),
    (BAUTEILART_FIELD, "Bauteilart", "preset-list", "\n".join(BAUTEILART_OPTIONS)),
    (CONTAINS_FIELD, "Enthaelt", "text-multi-line", None),
    (INSTALLED_IN_FIELD, "Verbaut in", "text-multi-line", None),
]

DATASHEET_MAX_BYTES = 20_000_000
DATASHEET_EXTENSIONS = ("pdf", "jpg", "jpeg", "png", "webp", "doc", "docx")

# Heuristik: unter dieser Laenge (Klartext ohne HTML) gilt die Beschreibung als "keine
# Eckdaten enthalten" - kann nicht pruefen, OB die Werte stimmen, nur ob ueberhaupt
# nennenswerter Text da ist.
MIN_ECKDATEN_CHARS = 30

_ID_LINE_RE = re.compile(r"^\s*(\d+)")

FIELD_TYPES: dict = {}  # nach dem ersten Start: Feldname -> tatsaechlich angelegter Grocy-Typ
_state = {"ready": False}


def _parse_id_list(value) -> list:
    """Liest eine Produkt-ID-Liste, eine ID pro Zeile. Versteht zur Sicherheit auch das
    fruehere Format 'ID | Rolle: Name' (nur die fuehrenden Ziffern jeder Zeile zaehlen)."""
    ids = []
    for line in (value or "").splitlines():
        m = _ID_LINE_RE.match(line)
        if not m:
            continue
        pid = int(m.group(1))
        if pid not in ids:
            ids.append(pid)
    return ids


def _format_id_list(ids: list) -> str:
    return "\n".join(str(i) for i in ids)


def _missing_hints(prod: dict, uf: dict) -> list:
    """Welche Pflegeschritte fehlen noch: 'datenblatt', 'bauteilart', 'eckdaten_beschreibung'."""
    missing = []
    if not ((uf.get(DATASHEET_FILE_FIELD) or "").strip() or (uf.get(DATASHEET_LINK_FIELD) or "").strip()):
        missing.append("datenblatt")
    bauteilart = uf.get(BAUTEILART_FIELD) or None
    if not bauteilart:
        missing.append("bauteilart")
    if len(grocy_tags._plain(prod.get("description") or "")) < MIN_ECKDATEN_CHARS:
        missing.append("eckdaten_beschreibung")
    return missing


def install(server):
    mcp = server.mcp
    grocy_get = server.grocy_get
    grocy_put = server.grocy_put
    grocy_post = server.grocy_post
    GROCY_BASE = server.GROCY_BASE

    async def ensure_fields(client):
        if _state["ready"]:
            return
        r = await grocy_get(client, "/objects/userfields")
        existing = {(f["entity"], f["name"]): f for f in r.json()} if r.status_code == 200 else {}
        for name, caption, preferred_type, config in FIELD_SPECS:
            key = ("products", name)
            field = existing.get(key)
            if field is None:
                body = {"entity": "products", "name": name, "caption": caption,
                        "type": preferred_type, "show_as_column_in_tables": 0, "sort_number": 20}
                if config is not None:
                    body["config"] = config
                cr = await client.post(f"{GROCY_BASE}/objects/userfields", json=body)
                used_type = preferred_type
                if cr.status_code != 200 and preferred_type != "text-single-line":
                    used_type = "text-single-line"
                    body["type"] = used_type
                    body.pop("config", None)
                    cr = await client.post(f"{GROCY_BASE}/objects/userfields", json=body)
                FIELD_TYPES[name] = used_type if cr.status_code == 200 else None
                if cr.status_code != 200:
                    print(f"[Elektronik] Userfield '{name}' konnte nicht angelegt werden: "
                          f"{cr.status_code} {cr.text[:150]}")
                elif used_type != preferred_type:
                    print(f"[Elektronik] Userfield '{name}': Typ '{preferred_type}' von Grocy abgelehnt, "
                          f"'{used_type}' verwendet")
            else:
                FIELD_TYPES[name] = field.get("type")
                if config is not None and (field.get("config") or "") != config:
                    await grocy_put(client, f"/objects/userfields/{field['id']}", json_body={"config": config})
        _state["ready"] = True

    async def ensure_group(client):
        """Produktgruppe 'Elektronik' anlegen/finden - reine Ordnung, steuert nichts."""
        r = await grocy_get(client, "/objects/product_groups", params={"query[]": "name=Elektronik"})
        if r.status_code == 200 and r.json():
            return r.json()[0]["id"]
        cr = await grocy_post(client, "/objects/product_groups", {"name": "Elektronik"})
        if cr.status_code == 200:
            return int(cr.json()["created_object_id"])
        return None

    async def load_product_index(client) -> dict:
        """Alle Produkte inkl. Zusatzfelder, indiziert nach ID (Grocy liefert userfields
        eingebettet in /objects/products, siehe grocy_tags.load_entity)."""
        r = await grocy_get(client, "/objects/products")
        if r.status_code != 200:
            return {}
        return {p["id"]: p for p in r.json()}

    async def write_id_field(client, product_id, field, ids):
        await grocy_put(client, f"/userfields/products/{product_id}", json_body={field: _format_id_list(ids)})

    async def apply_relation(client, index, product_id, field, add_ids, remove_ids, other_field) -> list:
        """Pflegt ein Beziehungsfeld (Enthaelt/Verbaut in) UND die Gegenrichtung beim jeweils
        anderen Produkt. Vorhandene Reihenfolge bleibt stabil, neue IDs werden angehaengt,
        Duplikate werden vermieden."""
        add_ids, remove_ids = add_ids or [], remove_ids or []
        current = _parse_id_list((index.get(product_id, {}).get("userfields") or {}).get(field))
        for pid in add_ids:
            if pid not in current:
                current.append(pid)
        current = [pid for pid in current if pid not in remove_ids]
        await write_id_field(client, product_id, field, current)

        for pid in set(add_ids) | set(remove_ids):
            other = _parse_id_list((index.get(pid, {}).get("userfields") or {}).get(other_field))
            changed = False
            if pid in add_ids and product_id not in other:
                other.append(product_id)
                changed = True
            if pid in remove_ids and product_id in other:
                other = [x for x in other if x != product_id]
                changed = True
            if changed:
                await write_id_field(client, pid, other_field, other)
        return current

    # ── Elektronik-Bauteil anlegen oder aendern ──────────────────────────────
    @mcp.tool()
    async def set_electronics_component(
        product_id: int | None = None,
        name: str | None = None,
        location_id: int | None = None,
        description: str = "",
        stock_amount: float = 0,
        search_term: str = "",
        bauteilart: str | None = None,
        hersteller: str | None = None,
        bestellnummer: str | None = None,
        bezugsquelle: str | None = None,
        datenblatt_link: str | None = None,
        contains_add: list[int] | None = None,
        contains_remove: list[int] | None = None,
        installed_in_add: list[int] | None = None,
        installed_in_remove: list[int] | None = None,
    ) -> dict:
        """Legt ein Elektronik-Bauteil an ODER aendert ein bestehendes - in einem Aufruf.
        Suche ueber product_id (muss existieren) ODER name (existiert der Name noch nicht,
        wird das Produkt neu angelegt - dafuer ist location_id Pflicht, siehe list_locations();
        Tag 'Elektronik' + 'Stammdaten gepflegt' werden ATOMAR mit dem Anlegen gesetzt, kein
        Zeitfenster fuer den Lebensmittel-Auto-Queue-Worker). Mindesthaltbarkeit beim Anlegen
        'laeuft nie ab'. Die Lagereinheit (server.QU_STOCK) hat Vorrang: beim Anlegen werden
        alle vier Einheitenfelder darauf gesetzt (server.units_from_stock, server.QU_PURCHASE
        zaehlt hier nicht). bauteilart wird gegen eine feste Liste validiert (BAUTEILART_OPTIONS,
        siehe get_electronics_component() ohne Produkt fuer die erlaubten Werte).

        description (das normale Grocy-Beschreibungsfeld, kein Zusatzfeld) sollte die Eckdaten
        des Bauteils enthalten - siehe ECKDATEN_FIELDS je Bauteilart (z. B. Mikrocontroller:
        Familie, Versorgungsspannung, max. Strom je Pin/gesamt, Flash/RAM, Funk, Gehaeuse).
        Verbindliche Quelle fuer diese Werte ist immer das Datenblatt (PDF, Datei oder Link);
        in der Beschreibung sollte stehen, aus welchem Datenblatt die Werte stammen. Fehlen die
        Eckdaten, zuerst aus dem Datenblatt extrahieren und dann hier eintragen - siehe
        get_electronics_component() fuer "missing"/"eckdaten_felder" als Hinweis, was noch fehlt.

        contains_add/contains_remove (dieses Bauteil enthaelt jene Produkt-IDs) und
        installed_in_add/installed_in_remove (dieses Bauteil ist in jenen Produkt-IDs verbaut)
        pflegen die Gegenrichtung automatisch mit (A enthaelt B <=> B ist verbaut in A);
        referenzierte Produkt-IDs muessen existieren. Nur uebergebene Felder aendern sich."""
        if product_id is None and not name:
            return {"success": False, "error": "product_id oder name angeben"}
        if bauteilart is not None and bauteilart not in BAUTEILART_OPTIONS:
            return {"success": False,
                    "error": f"Unbekannte Bauteilart '{bauteilart}'. Erlaubt: {BAUTEILART_OPTIONS}"}

        async with httpx.AsyncClient(timeout=30) as client:
            await ensure_fields(client)
            created = False
            if product_id is not None:
                pr = await grocy_get(client, f"/objects/products/{product_id}")
                if pr.status_code != 200:
                    return {"success": False, "error": f"Produkt {product_id} nicht gefunden."}
            else:
                exact = await grocy_get(client, "/objects/products", params={"query[]": f"name={name}"})
                if exact.status_code == 200 and exact.json():
                    product_id = exact.json()[0]["id"]
                else:
                    if location_id is None:
                        return {"success": False,
                                "error": "Neues Produkt: location_id ist Pflicht (siehe list_locations())."}
                    group_id = await ensure_group(client)
                    body = {"name": name, "description": description, "location_id": location_id,
                            "default_best_before_days": -1, **server.units_from_stock(server.QU_STOCK)}
                    if group_id is not None:
                        body["product_group_id"] = group_id
                    r = await grocy_post(client, "/objects/products", body)
                    if r.status_code != 200:
                        return {"success": False, "error": f"Grocy returned {r.status_code}: {r.text[:150]}"}
                    product_id = int(r.json()["created_object_id"])
                    created = True
                    if search_term:
                        server.set_search_term_local(product_id, search_term)

                    # Beide Tags in EINEM Schreibvorgang setzen - kein Zwischenzustand.
                    tag_body = {grocy_tags.PRODUCT_FIELD: grocy_tags._join(
                        [grocy_tags.TAG_MASTERDATA, grocy_tags.TAG_ELECTRONICS])}
                    tr = await grocy_put(client, f"/userfields/products/{product_id}", json_body=tag_body)
                    if tr.status_code not in (200, 204):
                        return {"success": False, "product_id": product_id,
                                "error": f"Produkt angelegt, Tags fehlgeschlagen: {tr.status_code}"}

                    if stock_amount:
                        br = await client.post(f"{GROCY_BASE}/stock/products/{product_id}/add",
                                               json={"amount": float(stock_amount), "transaction_type": "purchase"})
                        if br.status_code != 200:
                            print(f"[Elektronik] Bestand fuer {product_id} fehlgeschlagen: {br.status_code}")

            # Bestehendes Produkt (ueber product_id oder name gefunden): Beschreibung nur
            # aendern, wenn explizit uebergeben (sonst bliebe sie unberuehrt). Beim Neuanlegen
            # steht description bereits im create-Body oben, hier nichts mehr zu tun.
            if description and not created:
                dr = await grocy_put(client, f"/objects/products/{product_id}",
                                     json_body={"description": description})
                if dr.status_code not in (200, 204):
                    return {"success": False, "product_id": product_id,
                            "error": f"Grocy returned {dr.status_code} beim Setzen der Beschreibung"}

            index = await load_product_index(client)
            ref_ids = set((contains_add or []) + (contains_remove or [])
                          + (installed_in_add or []) + (installed_in_remove or []))
            if product_id in ref_ids:
                return {"success": False, "product_id": product_id,
                        "error": "Produkt kann sich nicht selbst referenzieren."}
            missing_refs = sorted(ref_ids - set(index))
            if missing_refs:
                return {"success": False, "product_id": product_id,
                        "error": f"Referenzierte Produkt-ID(s) existieren nicht: {missing_refs}"}

            extra = {}
            if bauteilart is not None:
                extra[BAUTEILART_FIELD] = bauteilart
            if hersteller is not None:
                extra[MANUFACTURER_FIELD] = hersteller
            if bestellnummer is not None:
                extra[ORDERNR_FIELD] = bestellnummer
            if bezugsquelle is not None:
                extra[SOURCE_FIELD] = bezugsquelle
            if datenblatt_link is not None:
                extra[DATASHEET_LINK_FIELD] = datenblatt_link
            if extra:
                er = await grocy_put(client, f"/userfields/products/{product_id}", json_body=extra)
                if er.status_code not in (200, 204):
                    return {"success": False, "product_id": product_id,
                            "error": f"Grocy returned {er.status_code}"}

            contains_ids = None
            if contains_add or contains_remove:
                contains_ids = await apply_relation(client, index, product_id, CONTAINS_FIELD,
                                                    contains_add, contains_remove, INSTALLED_IN_FIELD)
            installed_in_ids = None
            if installed_in_add or installed_in_remove:
                installed_in_ids = await apply_relation(client, index, product_id, INSTALLED_IN_FIELD,
                                                         installed_in_add, installed_in_remove, CONTAINS_FIELD)

        result = {"success": True, "product_id": product_id, "created": created}
        if extra:
            result["fields"] = extra
        if description:
            result["description"] = description
        if contains_ids is not None:
            result["contains"] = contains_ids
        if installed_in_ids is not None:
            result["installed_in"] = installed_in_ids
        return result

    # ── Elektronik-Bauteil lesen / Filterliste ───────────────────────────────
    @mcp.tool()
    async def get_electronics_component(
        product_id: int | None = None,
        name: str | None = None,
        bauteilart: str | None = None,
        search_term: str | None = None,
    ) -> dict:
        """Liest ein Elektronik-Bauteil komplett (per product_id ODER name): Bauteilart,
        Hersteller, Bestellnummer, Bezugsquelle, Datenblatt (Datei und/oder Link), Beschreibung
        (soll die Eckdaten enthalten, siehe ECKDATEN_FIELDS) sowie 'Enthaelt'/'Verbaut in'
        aufgeloest (je Eintrag id, name, bauteilart). "missing" listet offene Pflegeschritte:
        'datenblatt' (keine Datei und kein Link), 'bauteilart' (nicht gesetzt),
        'eckdaten_beschreibung' (Beschreibung zu kurz/leer - Werte aus dem Datenblatt holen und
        per set_electronics_component() eintragen). Ist 'eckdaten_beschreibung' offen und die
        Bauteilart bekannt, liefert 'eckdaten_felder' die fuer diese Bauteilart erwarteten Werte.
        Ohne product_id/name: Filterliste ueber alle Elektronik-Produkte (Tag 'Elektronik'),
        optional nach bauteilart (z. B. 'Spannungsregler', siehe BAUTEILART_OPTIONS fuer die
        erlaubten Werte) und/oder search_term (Teilstring im Namen, Gross-/Kleinschreibung
        egal); liefert je Treffer id, name, bauteilart, verbaut_in, missing."""
        if bauteilart is not None and bauteilart not in BAUTEILART_OPTIONS:
            return {"error": f"Unbekannte Bauteilart '{bauteilart}'. Erlaubt: {BAUTEILART_OPTIONS}"}

        async with httpx.AsyncClient(timeout=30) as client:
            index = await load_product_index(client)

            if product_id is not None or name:
                if product_id is not None:
                    prod = index.get(product_id)
                    if prod is None:
                        return {"found": False, "error": f"Produkt {product_id} nicht gefunden."}
                else:
                    matches = [p for p in index.values() if p.get("name") == name]
                    if not matches:
                        return {"found": False, "error": f"Produkt '{name}' nicht gefunden."}
                    prod = matches[0]
                    product_id = prod["id"]
                uf = prod.get("userfields") or {}

                def resolve(ids):
                    out = []
                    for pid in ids:
                        p = index.get(pid)
                        out.append({"id": pid, "name": p.get("name") if p else None,
                                   "bauteilart": ((p.get("userfields") or {}).get(BAUTEILART_FIELD) or None)
                                   if p else None})
                    return out

                missing = _missing_hints(prod, uf)
                result = {"found": True, "product_id": product_id, "name": prod.get("name"),
                          "description": prod.get("description") or None,
                          "bauteilart": uf.get(BAUTEILART_FIELD) or None,
                          "hersteller": uf.get(MANUFACTURER_FIELD) or None,
                          "bestellnummer": uf.get(ORDERNR_FIELD) or None,
                          "bezugsquelle": uf.get(SOURCE_FIELD) or None,
                          "datenblatt_datei": uf.get(DATASHEET_FILE_FIELD) or None,
                          "datenblatt_link": uf.get(DATASHEET_LINK_FIELD) or None,
                          "contains": resolve(_parse_id_list(uf.get(CONTAINS_FIELD))),
                          "installed_in": resolve(_parse_id_list(uf.get(INSTALLED_IN_FIELD))),
                          "missing": missing}
                if "eckdaten_beschreibung" in missing and uf.get(BAUTEILART_FIELD) in ECKDATEN_FIELDS:
                    result["eckdaten_felder"] = ECKDATEN_FIELDS[uf.get(BAUTEILART_FIELD)]
                return result

            term = (search_term or "").strip().lower()
            results = []
            for p in index.values():
                uf = p.get("userfields") or {}
                if grocy_tags.TAG_ELECTRONICS not in grocy_tags._split(uf.get(grocy_tags.PRODUCT_FIELD)):
                    continue
                art = uf.get(BAUTEILART_FIELD) or None
                if bauteilart is not None and art != bauteilart:
                    continue
                if term and term not in (p.get("name") or "").lower():
                    continue
                results.append({"id": p["id"], "name": p.get("name"), "bauteilart": art,
                                "verbaut_in": _parse_id_list(uf.get(INSTALLED_IN_FIELD)),
                                "missing": _missing_hints(p, uf)})
        results.sort(key=lambda x: x["id"])
        return {"count": len(results), "results": results}

    # ── Datenblatt per URL ───────────────────────────────────────────────────
    @mcp.tool()
    async def download_product_datasheet(product_id: int, url: str) -> dict:
        """Laedt ein Datenblatt per URL herunter und haengt es an (analog den Bild-Jobs):
        direkte Dateilinks (insb. .pdf) werden als Datei im Grocy-Dateispeicher abgelegt und der
        abgeleitete Tag 'Datenblatt hinterlegt' setzt sich danach selbst (naechster refresh_tags/
        list_products_by_tags). Liefert die URL nur eine Webseite statt einer Datei (z. B. eine
        Produktseite des Herstellers ohne direkten PDF-Link), wird stattdessen nur der Link
        hinterlegt - das zaehlt fuer den Tag ebenfalls als 'Datenblatt hinterlegt'."""
        async with httpx.AsyncClient(timeout=30) as client:
            await ensure_fields(client)
            try:
                r = await client.get(url, headers={"User-Agent": server.OFF_USER_AGENT},
                                     follow_redirects=True)
            except Exception as e:
                return {"success": False, "error": f"Download Fehler: {e}"}
            content_type = r.headers.get("content-type", "").lower()
            if not r.is_success or "text/html" in content_type:
                lr = await grocy_put(client, f"/userfields/products/{product_id}",
                                     json_body={DATASHEET_LINK_FIELD: url})
                if lr.status_code not in (200, 204):
                    return {"success": False, "error": f"Grocy returned {lr.status_code}"}
                return {"success": True, "product_id": product_id, "stored_as": "link", "url": url}
            if len(r.content) > DATASHEET_MAX_BYTES:
                return {"success": False, "error": f"Datei zu gross ({len(r.content)} bytes)"}
            ext = url.split(".")[-1].split("?")[0].lower()
            if ext not in DATASHEET_EXTENSIONS:
                ext = "pdf" if "pdf" in content_type else "bin"
            filename = f"datenblatt_{product_id}.{ext}"
            fname_b64 = base64.b64encode(filename.encode()).decode()
            await client.delete(f"{GROCY_BASE}/files/{FILE_GROUP}/{fname_b64}")
            upr = await grocy_put(client, f"/files/{FILE_GROUP}/{fname_b64}",
                                  content=r.content, headers={"Content-Type": "application/octet-stream"})
            if upr.status_code not in (200, 204):
                return {"success": False, "error": f"Grocy Upload fehlgeschlagen: {upr.status_code}"}
            fr = await grocy_put(client, f"/userfields/products/{product_id}",
                                 json_body={DATASHEET_FILE_FIELD: filename, DATASHEET_LINK_FIELD: url})
            if fr.status_code not in (200, 204):
                return {"success": False, "error": f"Grocy returned {fr.status_code}"}
        return {"success": True, "product_id": product_id, "stored_as": "file",
                "filename": filename, "url": url}

    # ── Aufraeum-Hook fuer server.delete_product() ───────────────────────────
    async def _cleanup_product_references(client, deleted_product_id: int):
        """Entfernt deleted_product_id aus 'Enthaelt'/'Verbaut in' aller anderen Produkte,
        damit nach dem Loeschen keine toten IDs stehen bleiben."""
        index = await load_product_index(client)
        for field in (CONTAINS_FIELD, INSTALLED_IN_FIELD):
            for p in index.values():
                if p["id"] == deleted_product_id:
                    continue
                ids = _parse_id_list((p.get("userfields") or {}).get(field))
                if deleted_product_id in ids:
                    await write_id_field(client, p["id"], field,
                                         [i for i in ids if i != deleted_product_id])

    server._product_delete_hook = _cleanup_product_references
