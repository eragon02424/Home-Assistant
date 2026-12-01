"""Elektronik-Inventar in Grocy: Datenblatt, Bestellnummer, Hersteller, Bezugsquelle.

Grundsatz (Jonathan): ALLES laeuft ueber Tags, nicht ueber Produktgruppen. Elektronik-Produkte
tragen den manuellen Tag "Elektronik" (grocy_tags.py) und werden darueber von allen
Lebensmittel-Ablaeufen (automatischer OFF-Lookup, Namenspruefung/Stammdatenpflege, Lebensmittel-
Bildsuche) ausgeschlossen - siehe JOB_EXCLUDE_TAGS in grocy_tags.py. Die Produktgruppe
"Elektronik" existiert nur zur Ordnung in der Grocy-Oberflaeche und steuert nichts.

install(server) registriert:
  * create_electronics_product: legt ein Elektronik-Produkt in einem Schritt an (Tag
    "Elektronik" + "Stammdaten gepflegt" werden ATOMAR zusammen mit dem Anlegen gesetzt,
    damit der Lebensmittel-Auto-Queue-Worker (grocy_tags.py) niemals ein Zeitfenster sieht,
    in dem das Produkt "Stammdaten gepflegt" traegt, aber noch nicht "Elektronik").
  * get_electronics_fields / set_electronics_fields: Bestellnummer, Hersteller, Bezugsquelle,
    Datenblatt-Link direkt lesen/setzen.
  * download_product_datasheet: Datenblatt per URL herunterladen und als Datei anhaengen
    (analog den Bild-Jobs in server.py), oder - wenn kein direkter Dateidownload moeglich ist
    (die URL liefert nur eine Webseite) - nur den Link hinterlegen.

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

import httpx

import grocy_tags

FILE_GROUP = "equipmentmanuals"
DATASHEET_FILE_FIELD = "produkt_datenblatt_datei"
DATASHEET_LINK_FIELD = "produkt_datenblatt_link"
ORDERNR_FIELD = "produkt_bestellnummer"
MANUFACTURER_FIELD = "produkt_hersteller"
SOURCE_FIELD = "produkt_bezugsquelle"

# (Zusatzfeld, Beschriftung, bevorzugter Typ) - bei Ablehnung durch Grocy faellt
# ensure_fields() auf "text-single-line" zurueck.
FIELD_SPECS = [
    (DATASHEET_FILE_FIELD, "Datenblatt (Datei)", "text-single-line"),
    (DATASHEET_LINK_FIELD, "Datenblatt (Link)", "link"),
    (ORDERNR_FIELD, "Bestellnummer", "text-single-line"),
    (MANUFACTURER_FIELD, "Hersteller", "text-single-line"),
    (SOURCE_FIELD, "Bezugsquelle", "link"),
]

DATASHEET_MAX_BYTES = 20_000_000
DATASHEET_EXTENSIONS = ("pdf", "jpg", "jpeg", "png", "webp", "doc", "docx")

FIELD_TYPES: dict = {}  # nach dem ersten Start: Feldname -> tatsaechlich angelegter Grocy-Typ
_state = {"ready": False}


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
        for name, caption, preferred_type in FIELD_SPECS:
            key = ("products", name)
            if key in existing:
                FIELD_TYPES[name] = existing[key].get("type")
                continue
            cr = await client.post(f"{GROCY_BASE}/objects/userfields", json={
                "entity": "products", "name": name, "caption": caption,
                "type": preferred_type, "show_as_column_in_tables": 0, "sort_number": 20})
            used_type = preferred_type
            if cr.status_code != 200 and preferred_type != "text-single-line":
                used_type = "text-single-line"
                cr = await client.post(f"{GROCY_BASE}/objects/userfields", json={
                    "entity": "products", "name": name, "caption": caption,
                    "type": used_type, "show_as_column_in_tables": 0, "sort_number": 20})
            FIELD_TYPES[name] = used_type if cr.status_code == 200 else None
            if cr.status_code != 200:
                print(f"[Elektronik] Userfield '{name}' konnte nicht angelegt werden: "
                      f"{cr.status_code} {cr.text[:150]}")
            elif used_type != preferred_type:
                print(f"[Elektronik] Userfield '{name}': Typ '{preferred_type}' von Grocy abgelehnt, "
                      f"'{used_type}' verwendet")
        _state["ready"] = True

    async def ensure_group(client) -> int | None:
        """Produktgruppe 'Elektronik' anlegen/finden - reine Ordnung, steuert nichts."""
        r = await grocy_get(client, "/objects/product_groups", params={"query[]": "name=Elektronik"})
        if r.status_code == 200 and r.json():
            return r.json()[0]["id"]
        cr = await grocy_post(client, "/objects/product_groups", {"name": "Elektronik"})
        if cr.status_code == 200:
            return int(cr.json()["created_object_id"])
        return None

    # ── Elektronik-Produkt anlegen ───────────────────────────────────────────
    @mcp.tool()
    async def create_electronics_product(
        name: str,
        location_id: int,
        description: str = "",
        stock_amount: float = 0,
        search_term: str = "",
        order_number: str = "",
        manufacturer: str = "",
        source: str = "",
    ) -> dict:
        """Legt ein Elektronik-Produkt in einem Schritt an. Tag 'Elektronik' und
        'Stammdaten gepflegt' werden ATOMAR zusammen mit dem Anlegen gesetzt (kein Zeitfenster,
        in dem der Lebensmittel-Auto-Queue das Produkt faelschlich fuer den OFF-Lookup einreiht).
        Mindesthaltbarkeit 'laeuft nie ab' (default_best_before_days=-1). Produktgruppe
        'Elektronik' wird automatisch angelegt/verwendet (reine Ordnung, steuert nichts).
        location_id: siehe list_locations() bzw. vorher create_location(). Bestellnummer,
        Hersteller, Bezugsquelle optional; Datenblatt separat mit download_product_datasheet()."""
        async with httpx.AsyncClient(timeout=30) as client:
            await ensure_fields(client)
            group_id = await ensure_group(client)
            body = {"name": name, "description": description, "location_id": location_id,
                    "qu_id_purchase": server.QU_PURCHASE, "qu_id_stock": server.QU_STOCK,
                    "default_best_before_days": -1}
            if group_id is not None:
                body["product_group_id"] = group_id
            r = await grocy_post(client, "/objects/products", body)
            if r.status_code != 200:
                return {"success": False, "error": f"Grocy returned {r.status_code}: {r.text[:150]}"}
            product_id = int(r.json()["created_object_id"])
            if search_term:
                server.set_search_term_local(product_id, search_term)

            # Beide Tags in EINEM Schreibvorgang setzen - kein Zwischenzustand.
            tag_body = {grocy_tags.PRODUCT_FIELD: grocy_tags._join(
                [grocy_tags.TAG_MASTERDATA, grocy_tags.TAG_ELECTRONICS])}
            tr = await grocy_put(client, f"/userfields/products/{product_id}", json_body=tag_body)
            if tr.status_code not in (200, 204):
                return {"success": False, "product_id": product_id,
                        "error": f"Produkt angelegt, Tags fehlgeschlagen: {tr.status_code}"}

            extra = {}
            if order_number:
                extra[ORDERNR_FIELD] = order_number
            if manufacturer:
                extra[MANUFACTURER_FIELD] = manufacturer
            if source:
                extra[SOURCE_FIELD] = source
            if extra:
                er = await grocy_put(client, f"/userfields/products/{product_id}", json_body=extra)
                if er.status_code not in (200, 204):
                    print(f"[Elektronik] Zusatzfelder fuer {product_id} fehlgeschlagen: {er.status_code}")

            if stock_amount:
                br = await client.post(f"{GROCY_BASE}/stock/products/{product_id}/add",
                                       json={"amount": float(stock_amount), "transaction_type": "purchase"})
                if br.status_code != 200:
                    print(f"[Elektronik] Bestand fuer {product_id} fehlgeschlagen: {br.status_code}")

        return {"success": True, "product_id": product_id, "name": name, "location_id": location_id,
                "tags": [grocy_tags.TAG_MASTERDATA, grocy_tags.TAG_ELECTRONICS],
                "stock_amount": stock_amount}

    # ── Zusatzfelder lesen/setzen ────────────────────────────────────────────
    @mcp.tool()
    async def get_electronics_fields(product_id: int) -> dict:
        """Liest die Elektronik-Zusatzfelder eines Produkts: Datenblatt (Datei und/oder Link),
        Bestellnummer, Hersteller, Bezugsquelle."""
        async with httpx.AsyncClient(timeout=15) as client:
            r = await grocy_get(client, f"/userfields/products/{product_id}")
            if r.status_code != 200:
                return {"found": False, "error": f"Grocy returned {r.status_code}"}
            uf = r.json()
        return {"found": True, "product_id": product_id,
                "datenblatt_datei": uf.get(DATASHEET_FILE_FIELD) or None,
                "datenblatt_link": uf.get(DATASHEET_LINK_FIELD) or None,
                "bestellnummer": uf.get(ORDERNR_FIELD) or None,
                "hersteller": uf.get(MANUFACTURER_FIELD) or None,
                "bezugsquelle": uf.get(SOURCE_FIELD) or None}

    @mcp.tool()
    async def set_electronics_fields(
        product_id: int,
        bestellnummer: str | None = None,
        hersteller: str | None = None,
        bezugsquelle: str | None = None,
        datenblatt_link: str | None = None,
    ) -> dict:
        """Setzt Bestellnummer/Hersteller/Bezugsquelle und/oder einen Datenblatt-Link direkt
        (ohne Download). Fuer einen Datenblatt-Download siehe download_product_datasheet().
        Nur uebergebene Felder aendern sich."""
        async with httpx.AsyncClient(timeout=15) as client:
            await ensure_fields(client)
            body = {}
            if bestellnummer is not None:
                body[ORDERNR_FIELD] = bestellnummer
            if hersteller is not None:
                body[MANUFACTURER_FIELD] = hersteller
            if bezugsquelle is not None:
                body[SOURCE_FIELD] = bezugsquelle
            if datenblatt_link is not None:
                body[DATASHEET_LINK_FIELD] = datenblatt_link
            if not body:
                return {"success": False, "error": "keine Felder uebergeben"}
            r = await grocy_put(client, f"/userfields/products/{product_id}", json_body=body)
            if r.status_code not in (200, 204):
                return {"success": False, "error": f"Grocy returned {r.status_code}"}
        return {"success": True, "product_id": product_id, **body}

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
