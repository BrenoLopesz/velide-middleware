"""Compare display evidence only. Never use normalized words to identify a sale."""
import re
import unicodedata

from services.integration_recovery import digest


def _words(value, street=False):
    if not isinstance(value, str):
        return []
    value = re.sub(r"\bn[º°]\s*(?=\d)", " ", value, flags=re.IGNORECASE)
    normalized = unicodedata.normalize("NFKD", value.casefold())
    words = re.findall(r"\w+", "".join(c for c in normalized if not unicodedata.combining(c)))
    if street and words:
        words[0] = {"r": "rua", "av": "avenida", "trav": "travessa"}.get(words[0], words[0])
    return words


def destination_change(header, actual, payload):
    """Prefer the current structured street and number where both exist.

    A geocoder may append a city, region or postcode to the street line.
    A name, place label or map point alone cannot establish a street change.
    """
    linked = payload["_linked_source"]
    effective = (header.get("endereco") or "").strip() or actual["address"]
    here = _words(effective, street=True)
    remote = payload.get("_current_destination")
    street = _words(remote.get("street"), street=True) if isinstance(remote, dict) else []
    number = _words(remote.get("houseNumber")) if isinstance(remote, dict) else []
    original = _words(payload["_destination"], street=True)
    if street and number:
        there = street + number
        different = here[:len(there)] != there
        # A flat street line can also carry a unit, entrance or block.
        if not different and original[:len(there)] == there:
            different = here != original
    else:
        there = original
        different = here != there
    reference = _words(actual["reference"])
    district = _words(header.get("bairro"))
    if (different or reference != _words(linked.get("reference"))
            or (payload.get("_neighbourhood") and district != _words(payload["_neighbourhood"]))):
        return digest([here, there, reference, district])
    return None
