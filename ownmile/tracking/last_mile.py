"""Customer-safe last-mile details from the carrier's explicit handoff fields."""
import re

from ownmile.tracking.filters import _CONDITIONAL, _UNCONFIRMED, _fold

_CARRIERS = {
    "česká pošta": "Česká pošta", "ceska posta": "Česká pošta", "czech post": "Česká pošta",
    "zásilkovna": "Zásilkovna", "zasilkovna": "Zásilkovna", "packeta": "Packeta",
    "ppl": "PPL", "ppl cz": "PPL", "balíkovna": "Balíkovna", "balikovna": "Balíkovna",
    "ctt": "CTT", "pt-ctt": "CTT", "ctt correios de portugal": "CTT", "portugal post - ctt": "CTT",
    "ctt express": "CTT Express", "landmark global": "Landmark Global",
    "correos": "Correos", "correos express": "Correos Express", "seur": "SEUR",
    "inpost": "InPost", "inpost poland": "InPost", "poczta polska": "Poczta Polska",
    "dpd": "DPD", "dpd portugal": "DPD Portugal", "dpd poland": "DPD Poland",
    "gls": "GLS", "dhl": "DHL", "ups": "UPS", "fedex": "FedEx",
    "es-ctt": "CTT Express", "eco scooting": "Eco Scooting", "tourline": "Tourline",
}
_CARRIER_TOKEN = re.compile(
    "(?:" + "|".join(re.escape(name) for name in sorted(_CARRIERS, key=len, reverse=True)) + r")(?![a-z0-9])"
)
_HANDOFF = re.compile(
    r"(?:(?<!\w)(?:handed (?:over )?to|transferred to|delivered to|handover completed to|"
    r"entregue (?:a|ao|aos|para)|transferid[ao] para|(?:entregad[ao]|transferid[ao]) a(?:l)?)(?!\w)"
    r"|已(?:移交|交给|转交))"
    r"[\s:：]*(?:(?:the )?(?:(?:last[- ]mile|final[- ]mile|local|delivery|destination) (?:carrier|courier|partner)"
    r"|(?:transportadora|transportista|operador) local|transportadora de ultima milha|transportista de ultima milla"
    r"|本地(?:承运商|快递))[\s:：=\-–—]*)?[\[('“\"]*"
)
_TENTATIVE_HANDOFF = re.compile(r"\b(?:planned|proposed|pending|awaiting|planejad[ao]|previst[ao])\b[^.;!?\n]{0,65}$")
_CARRIER_TAIL = re.compile(
    r"^(?:$|[.;,:!。；，：！\])”\"]|\s+(?:for|in|at|on|with|tracking|para|em|en|no|na|com|con)\b)"
)
_UNCERTAIN_TAIL = re.compile(
    r"^[\s.,:(\-–—]*(?:\?|(?:handoff |transfer )?(?:not confirmed|unconfirmed|pending|scheduled)\b)"
)


_MESSAGE_HANDOFF = re.compile(r"Handed to (?P<carrier>.{2,60}?) as (?P<number>[A-Za-z0-9-]{6,50})\.?")
_S10 = re.compile(r"[A-Z]{2}[0-9]{9}[A-Z]{2}")
TRACKING_URLS = {"Landmark Global": "https://track.landmarkglobal.com/?search={}"}


def message_handoff(message):
    """Lastscanned's explicit handoff summary, e.g. "Handed to PT-CTT as DEMO-123"."""
    match = _MESSAGE_HANDOFF.fullmatch(message.strip()) if isinstance(message, str) else None
    if not match:
        return None
    raw, number = match["carrier"].strip(), match["number"].upper()
    carrier = _CARRIERS.get(raw.casefold())
    if carrier is None and re.fullmatch(r"[A-Z]{2}[0-9]{9}PT", number):
        carrier = "CTT"  # "the destination carrier" with a Portuguese postal number
    return {"local_provider": carrier or raw, "local_number": number}


def confirmed_handoff(descriptions):
    """Return one allowlisted recipient when the supplied records agree on a completed handoff."""
    carriers = set()
    for description in descriptions:
        if not isinstance(description, str):
            continue
        text = _fold(description).strip()
        for action in _HANDOFF.finditer(text):
            prefix = text[:action.start()]
            if _UNCONFIRMED.search(prefix) or _TENTATIVE_HANDOFF.search(prefix):
                continue
            recipient = _CARRIER_TOKEN.match(text, action.end())
            if recipient:
                tail = text[recipient.end():]
                if (_CARRIER_TAIL.match(tail) and not _UNCERTAIN_TAIL.match(tail)
                        and not _CONDITIONAL.match(" " + tail.lstrip(" ,:(["))):
                    carriers.add(_CARRIERS[recipient[0]])
    return carriers.pop() if len(carriers) == 1 else None


def record(conn, row, info, *, structured=True):
    if (structured and isinstance(info, dict) and not info.get("local_provider")
            and isinstance(info.get("local_number"), str) and re.fullmatch(r"[A-Z]{2}[0-9]{9}PT", info["local_number"])):
        # 17TRACK often omits the provider for Portuguese postal numbers (local_key 0); the
        # UPU format itself identifies CTT.
        info = {**info, "local_provider": "CTT"}
    if not isinstance(info, dict) or not isinstance(info.get("local_provider"), str):
        return False
    raw = info["local_provider"].strip()
    if not raw:
        return False
    carrier = _CARRIERS.get(raw.casefold())
    if not structured and not carrier:
        return False
    number = info.get("local_number")
    digits = re.sub("[^0-9]", "", number) if isinstance(number, str) and re.fullmatch(r"[A-Za-z0-9-]{6,50}", number) else ""
    suffix = digits[-4:] if carrier and len(digits) >= 4 else None
    # Legacy rows contain four digits. Portuguese postal references can also support
    # a direct customer link when the provider explicitly identifies the final carrier.
    if carrier == "CTT" and isinstance(number, str) and re.fullmatch(r"[A-Z]{2}[0-9]{9}PT", number):
        suffix = number
    if carrier in TRACKING_URLS and isinstance(number, str) and _S10.fullmatch(number):
        suffix = number  # A public international number the carrier's own site tracks.
    # A structured but unsupported carrier suppresses weaker inferred handoffs.
    cursor = conn.execute("""
        INSERT INTO shipment_last_mile(shop, number, carrier, suffix)
        SELECT shop, number, ?, ? FROM shipments s
        WHERE shop=? AND upper(trim(number))=? AND coalesce(carrier,'')=?
          AND NOT EXISTS (SELECT 1 FROM shipments t WHERE t.shop<>s.shop AND upper(trim(t.number))=?)
        ON CONFLICT(shop,number) DO UPDATE SET carrier=excluded.carrier, suffix=excluded.suffix
        WHERE (? OR (carrier=excluded.carrier AND length(excluded.suffix)=13 AND coalesce(length(suffix),0)<13))
          AND (carrier IS NOT excluded.carrier OR
               (excluded.suffix IS NOT NULL AND suffix IS NOT excluded.suffix))
    """, (carrier or "", suffix, row["shop"], row["number"], row["source_carrier"], row["number"], structured))
    return cursor.rowcount > 0


def details(conn, shop, number):
    row = conn.execute("SELECT carrier,suffix FROM shipment_last_mile WHERE shop=? AND number=?",
                       (shop, number)).fetchone()
    if not row or row[0] not in _CARRIERS.values():
        return None
    if row[0] == "CTT" and re.fullmatch(r"[A-Z]{2}[0-9]{9}PT", row[1] or ""):
        return {"carrier": "CTT", "masked_number": None, "postal_number": row[1]}
    if row[0] in TRACKING_URLS and _S10.fullmatch(row[1] or ""):
        return {"carrier": row[0], "masked_number": None, "tracking_number": row[1],
                "tracking_url": TRACKING_URLS[row[0]].format(row[1])}
    masked = "•••• " + row[1] if row[1] and re.fullmatch("[0-9]{4}", row[1]) else None
    return {"carrier": row[0], "masked_number": masked}
