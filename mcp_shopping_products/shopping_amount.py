"""Einkaufsliste: Menge exakt setzen.

install(server) registriert:
  * set_shopping_list_amount: setzt die Menge eines Produkts auf der Standard-Einkaufsliste
    auf einen festen Wert (nichts addieren oder abziehen, anders als add_to_shopping_list).
    Menge > 0: Eintrag anlegen bzw. Menge ueberschreiben, doppelte Eintraege werden zu einem
    zusammengefuehrt. Menge <= 0: alle Eintraege des Produkts werden geloescht, das Produkt
    verschwindet aus der Einkaufsliste. Eine "bald loeschen"-Vormerkung der Ingress-Oberflaeche
    (server.mark_pending_delete) wird dabei aufgehoben.
"""

import httpx


def install(server):
    mcp = server.mcp
    grocy_get = server.grocy_get
    grocy_put = server.grocy_put
    grocy_post = server.grocy_post
    GROCY_BASE = server.GROCY_BASE
    unmark_pending_delete = server.unmark_pending_delete

    @mcp.tool()
    async def set_shopping_list_amount(product_id: int, amount: float) -> dict:
        """Set the shopping-list amount of a product to an exact value (no adding/subtracting).
        amount > 0: the product ends up on Grocy's default shopping list with exactly this amount
        (created if missing, overwritten if present; duplicate entries are merged into one).
        amount <= 0: the product is removed from the shopping list completely (amount 0).
        The amount is in the same unit as add_to_shopping_list uses."""
        async with httpx.AsyncClient(timeout=15) as client:
            pr = await grocy_get(client, f"/objects/products/{product_id}")
            if pr.status_code != 200:
                return {"success": False,
                        "error": f"Produkt {product_id} nicht gefunden (Grocy {pr.status_code})"}
            name = pr.json().get("name", "")

            sl = await grocy_get(client, "/objects/shopping_list",
                                 params={"query[]": f"product_id={product_id}"})
            if sl.status_code != 200:
                return {"success": False, "error": f"Grocy returned {sl.status_code}"}
            # Standardliste = ID 1 (add-product schreibt dort hinein); Eintraege ohne Liste zaehlen dazu
            entries = sorted((e for e in sl.json() if (e.get("shopping_list_id") or 1) == 1),
                             key=lambda e: e["id"])

            async def delete_entry(entry):
                dr = await client.delete(f"{GROCY_BASE}/objects/shopping_list/{entry['id']}")
                if dr.status_code not in (200, 204):
                    raise RuntimeError(
                        f"Loeschen von Eintrag {entry['id']} fehlgeschlagen ({dr.status_code})")
                unmark_pending_delete(entry["id"])

            try:
                if amount <= 0:
                    for e in entries:
                        await delete_entry(e)
                    return {"success": True, "product_id": product_id, "name": name,
                            "amount": 0, "removed_entries": [e["id"] for e in entries]}

                if not entries:
                    r = await grocy_post(client, "/stock/shoppinglist/add-product",
                                         {"product_id": product_id, "product_amount": amount})
                    if r.status_code != 204:
                        try:
                            return {"success": False, "error": r.json().get("error_message", r.text)}
                        except Exception:
                            return {"success": False, "error": r.text}
                    return {"success": True, "product_id": product_id, "name": name,
                            "amount": amount, "created": True}

                keep, extras = entries[0], entries[1:]
                ur = await grocy_put(client, f"/objects/shopping_list/{keep['id']}",
                                     json_body={"amount": amount})
                if ur.status_code not in (200, 204):
                    return {"success": False,
                            "error": f"Aendern fehlgeschlagen ({ur.status_code}): {ur.text}"}
                unmark_pending_delete(keep["id"])  # explizit gesetzt = wieder aktiv in der Liste
                for e in extras:
                    await delete_entry(e)
                return {"success": True, "product_id": product_id, "name": name,
                        "amount": amount, "previous_amount": keep.get("amount"),
                        "merged_entries": [e["id"] for e in extras]}
            except RuntimeError as e:
                return {"success": False, "error": str(e)}
