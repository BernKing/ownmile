"""Project carrier data into customer-facing, location-free tracking milestones."""

import re
import unicodedata
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from functools import lru_cache

from ownmile.tracking.i18n import section
from ownmile.tracking.scan_details import LABELS as SCAN_DETAILS, scan_detail


_TRANSLATIONS = section("states")

_ALIASES = {
    "untracked": "pending",
    "not_found": "pending",
    "pre_transit": "info_received",
    "label_created": "info_received",
    "information_received": "info_received",
    "shipment_information_received": "info_received",
    "carrier_pickup": "picked_up",
    "collected": "picked_up",
    "transit": "in_transit",
    "customs": "customs_processing",
    "delivering": "out_for_delivery",
    "ready_for_pickup": "available_for_pickup",
    "available_for_collection": "available_for_pickup",
    "undelivered": "delivery_failed",
    "failed_attempt": "delivery_failed",
    "failed_delivery": "delivery_failed",
    "delivery_failure": "delivery_failed",
    "delivery_exception": "exception",
    "delivery_delayed": "delayed",
    "returning_to_sender": "return_in_progress",
    "returned_to_sender": "returned",
}

_ISSUES = {"available_for_pickup", "delivery_attempted", "delivery_failed", "exception",
           "delayed", "return_scheduled", "return_in_progress", "returned", "expired"}
_KEEP_VISIBLE = _ISSUES | {"customs_processing", "customs_cleared", "delivered", "out_for_delivery"}
_TRANSIT_DETAILS = _KEEP_VISIBLE | {"picked_up"}

# Common origin names help distinguish location-only records from real scans. All
# public labels come from the fixed copy above, regardless of the named location.
_LATIN_ORIGINS = (
    r"mainland china|china mainland|china|prc|chn|cn|guangdong|shenzhen|guangzhou|canton|dongguan|shanghai|beijing|pekin|"
    r"hangzhou|yiwu|ningbo|xiamen|qingdao|suzhou|wuhan|chengdu|chongqing|nanjing|"
    r"hong kong|kowloon|macau|macao|fuzhou|tianjin|changsha|wenzhou|foshan|jieyang|"
    r"shantou|zhengzhou|yantai|hainan|jiangsu|fujian|zhejiang|anhui|shandong"
)
_CHINESE_ORIGINS = (
    r"中国|深圳|广州|广东|东莞|上海|北京|杭州|义乌|宁波|厦门|青岛|苏州|武汉|成都|重庆|南京|"
    r"香港|澳门|福州|天津|长沙|温州|佛山|揭阳|汕头|郑州|烟台|海南|江苏|福建|浙江|安徽|山东"
)
# Commit each completed place name once, including names with multiple equivalent spellings.
_ORIGIN_ONLY = re.compile(
    rf"(?:[\W_]*+(?:(?:{_LATIN_ORIGINS}|{_CHINESE_ORIGINS})(?:市|省)?|p\.?r\.?c\.?))++[\W_]*+"
)
_PRIVATE_LABEL_TERMS = re.compile(
    rf"(?<![a-z0-9])(?:{_LATIN_ORIGINS}|chinese|chines[ae]s?|chin(?:y|ski|ska|skie|skich)|p\.?r\.?c\.?|"
    r"yun[\s-]?express|yanwen|cainiao|4px|china post|china ems|sf[\s-]?express|"
    r"usps|ups|fed[\s-]?ex|dhl|royal mail|ctt|correos|correos express|poczta polska|"
    r"in[\s-]?post|gls|dpd|evri|lastscanned|17[\s-]?track)(?![a-z0-9])"
)
# Common names on cross-border labels, including spelling and punctuation variants.
# Sorted longer alternatives first so adjacent words in a brand are matched together.
_ORIGIN_LABEL_ALIASES = (
    "Hong Kong", "Hongkong SAR", "Hong Kong SAR", "HK SAR", "Hong-Kong", "Macau SAR",
    "Zhong Shan", "Zhu Hai", "Hui Zhou", "Jin Hua", "Quan Zhou", "Jia Xing",
    "Nan Tong", "He Fei", "Kun Shan", "Bao An", "Long Gang", "Long Hua",
    "Fu Tian", "Ping Shan", "Ban Tian", "Qian Hai", "Pu Dong", "Bai Yun",
    "Shen Zhen", "Guang Zhou", "Dong Guan", "Shang Hai", "Bei Jing", "Pequim",
    "Peking", "Hang Zhou", "Yi Wu", "Ning Bo", "Qing Dao", "Xia Men",
    "Sichuan", "Henan", "Hebei", "Hubei", "Hunan", "Guangxi", "Jiangxi",
    "People's Republic of China", "P R China", "P R C", "ChRL", "R P Chine",
    "Sun You", "SY Post", "JS Express", "JSEXP", "Yun Express", "Yun Tu",
    "Yan Wen", "Cainiao", "4 PX", "4PX Express", "CNE Express", "UBI Smart Parcel",
    "Orange Connex", "Speed PAK", "SF Express", "S F Express", "Shun Feng",
    "China Post", "China EMS", "ePacket China", "J&T Express", "JCEX", "Wan B Express",
    "SZX", "HKG", "PVG", "HGH", "PEK", "PKX", "CGO", "XMN", "CTU", "TFU",
    "CNSZX", "CNSHA", "CNCAN", "CNNGB", "CNHGH", "CNTAO", "CNXMN", "HKHKG",
)
_LABEL_SEPARATOR = r"[\W_]*"
def _alias_pattern(alias):
    return _LABEL_SEPARATOR.join(re.findall(r"[a-z0-9]+", alias.lower()))

_ORIGIN_LABEL_PATTERN = re.compile(
    r"(?<![a-z0-9])(?:" + "|".join(_alias_pattern(alias)
        for alias in sorted(_ORIGIN_LABEL_ALIASES, key=len, reverse=True)) + r")(?![a-z0-9])"
)
# CAN is also an English verb. Require a transport context for this airport code.
_CANTON_AIRPORT = re.compile(r"\b(?:airport|aeroporto|aeropuerto|hub|iata|flight|voo)\W+can\b|"
                             r"\bcan\W+(?:airport|aeroporto|aeropuerto|hub|terminal)\b")

_CJK = re.compile(r"[\u2e80-\u2fff\u3005-\u3007\u3040-\u312f\u31a0-\u31bf\u31f0-\u31ff\u3400-\u4dbf"
                  r"\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\U00020000-\U000323af]")
_TRADITIONAL = str.maketrans({
    "國": "国", "廣": "广", "東": "东", "義": "义", "烏": "乌", "寧": "宁", "廈": "厦", "門": "门",
    "島": "岛", "蘇": "苏", "漢": "汉", "慶": "庆", "長": "长", "溫": "温", "陽": "阳",
    "頭": "头", "鄭": "郑", "煙": "烟", "臺": "台", "發": "发", "郵": "邮", "揀": "拣", "關": "关",
    "運": "运", "遞": "递", "簽": "签", "攬": "揽", "異": "异", "誤": "误", "倉": "仓", "庫": "库",
    "單": "单", "訊": "讯", "離": "离", "轉": "转", "達": "达", "還": "还", "處": "处", "執": "执",
    "備": "备", "應": "应", "將": "将", "預": "预", "計": "计", "無": "无", "敗": "败", "戶": "户",
    "稅": "税", "繳": "缴", "釋": "释", "遲": "迟", "攔": "拦", "標": "标", "經": "经", "暫": "暂",
    "動": "动", "場": "场", "貨": "货", "現": "现", "開": "开", "過": "过", "員": "员", "驛": "驿", "請": "请",
    "遺": "遗", "網": "网", "櫃": "柜", "電": "电", "資": "资", "錄": "录", "籤": "签", "檢": "检",
})

# Specific issues take precedence over generic movement phrases in a scan.
_PHRASES = {
    "returned": (
        r"returned to (?:the )?(?:sender|shipper)", r"devolvid[ao] (?:ao remetente|al remitente)",
        r"已退[回还](?:寄件人|发件人|寄方)",
    ),
    "return_in_progress": (
        r"returning to (?:the )?(?:sender|shipper)", r"being returned to (?:the )?(?:sender|shipper)",
        r"em devolucao ao remetente|en devolucion al remitente", r"正在退[回还]|退回途中",
        r"en devolucion,? tu envio|en camino a la direccion del remitente",
    ),
    "return_scheduled": (
        r"(?:to be|will be) returned to (?:the )?(?:sender|shipper)",
        r"(?:sera devolvid[ao]|devolucao prevista) ao remetente|(?:sera devuelt[oa]|devolucion prevista) al remitente",
        r"将退[回还](?:寄件人|发件人|寄方)",
    ),
    "delivery_failed": (
        r"delivery (?:attempt failed|failed|unsuccessful|could not be completed)",
        r"failed delivery attempt|unsuccessful delivery(?: attempt)?|unable to deliver",
        r"attempted/unsuccessful \(physical\) delivery",
        r"(?:recipient|addressee) (?:was )?(?:absent|not at home|not available|unavailable)",
        r"tentativa de entrega (?:sem sucesso|falhada|malsucedida)|nao foi possivel entregar",
        r"intento de entrega (?:sin exito|fallido)|entrega fallida|no se pudo entregar|destinatario ausente",
        r"incidencia en el reparto",
        r"派送失败|投递失败|未能派送|未能投递|无法派送|无法投递|收件人(?:不在|不在家|不在场)",
    ),
    "delivery_attempted": (r"attempted delivery|delivery attempt recorded", r"tentativa de entrega registada|intento de entrega registrado"),
    "exception": (
        r"(?:delivery|shipment) exception|(?:incorrect|insufficient|invalid) address|(?:parcel|shipment) on hold",
        r"(?:held|detained) (?:by|at) customs|customs (?:hold|clearance failed|clearance exception)",
        r"awaiting payment of (?:customs|import) duties|customs requires (?:additional )?(?:information|documentation)",
        r"endereco incorreto|morada incorreta|retid[ao] na alfandega|problema (?:na|com a) alfandega",
        r"direccion (?:incorrecta|incompleta)|retenid[ao] en aduana|incidencia aduanera",
        r"清关(?:失败|异常)|海关(?:扣留|扣押)|待缴(?:关)?税|运输异常|地址(?:有误|错误|不详)",
    ),
    "delayed": (
        r"(?:shipment|delivery) (?:was )?delayed|delivery delay(?! (?:resolved|cleared))",
        r"entrega atrasada|atraso na entrega|retraso en la entrega|entrega retrasada",
        r"(?:运输|派送|投递)(?:延误|延迟)",
    ),
    "expired": (r"tracking expired", r"rastreio expirado"),
    "available_for_pickup": (
        r"(?:ready|available) for (?:pick[ -]?up|collection)(?! by (?:the )?(?:carrier|courier))",
        r"at (?:a |the )?collection point for pick[ -]?up",
        r"(?:aguarda|disponivel para) (?:levantamento|retirada)|pront[ao] para (?:levantamento|retirada)",
        r"(?:disponible|list[oa]) para (?:recogida|recoger|retirar)|a la espera de recogida",
        r"待自提|可自提|等待(?:收件人)?(?:自提|领取)|(?:请|可)前往(?:驿站|网点|柜台)?(?:取件|领取)",
    ),
    "out_for_delivery": (
        r"out for delivery|with (?:the )?courier for delivery", r"saiu para entrega|em distribuicao|em rota de entrega",
        r"en reparto|salio a reparto|en ruta de entrega", r"正在派送|派送中|正在投递|投递中",
    ),
    "delivered": (
        r"delivered to (?:the )?(?:recipient|addressee)|successfully delivered",
        r"entregue ao destinatario|entrega efetuada", r"entregad[ao] al destinatario|entrega realizada",
        r"已签收|已妥投|已送达收件人|收件人已取件",
    ),
    "info_received": (
        r"(?:shipping )?label created|(?:shipment|electronic shipping) (?:information|data) received",
        r"etiqueta de envio (?:criada|creada)|datos del envio recibidos|informacoes de envio recebidas",
        r"电子(?:信息|资讯|运单)(?:已收到|已接收)|已收到(?:电子信息|电子资讯|预报信息|订单信息)|运单已生成",
    ),
    "picked_up": (
        r"(?:picked up|collected|accepted) by (?:the )?carrier|carrier has (?:collected|picked up) (?:the )?parcel",
        r"recolhid[ao] pela transportadora|(?:recogid[ao]|admitid[ao]) por (?:el |la )?transportista",
        r"已揽收|揽收成功|已收寄|快递员已取件|邮局已收件",
    ),
    "customs_cleared": (
        r"(?:customs clearance completed|cleared customs|released by customs)",
        r"(?:desalfandegamento concluido|liberad[ao] pela alfandega|despacho aduanero completado|liberad[ao] por aduana)",
        r"清关(?:完成|成功)|已完成清关|海关已放行|已通关",
    ),
    "customs_processing": (
        r"customs clearance in progress|processing at customs|presented to customs|submitted to customs",
        r"em desalfandegamento|em processamento aduaneiro|em fiscalizacao aduaneira",
        r"en tramite aduanero|en proceso de despacho aduanero|presentad[ao] a aduana",
        r"清关中|清关处理中|海关(?:查验中|处理中)|(?:已)?提交海关",
    ),
    "in_transit": (
        r"in transit|em transito|en transito",
        r"(?:arrived at|departed from|processed at|left) (?:a |the )?(?:(?:origin|destination) )?(?:sorting cent(?:er|re)|carrier facility|airport)",
        rf"(?:arrived (?:at|in)|departed from|left) (?:{_LATIN_ORIGINS})",
        r"(?:handed over|tendered) to (?:the )?airline|departed (?:from )?(?:the )?origin country",
        r"(?:handed over|transferred) to (?:the )?local carrier",
        r"(?:chegou a[oa]?|saiu d[aoe]) (?:centro de triagem|aeroporto de origem)",
        r"(?:llego a(?:l)?|salio de(?:l)?) (?:centro de clasificacion|aeropuerto de origen)",
        r"运输中|转运中|(?:到达|离开|已发往)[^。；！？]{0,18}(?:分拣中心|转运中心|处理中心|机场)|已交(?:航空公司|航空运输)",
        rf"(?:到达|离开)[\s【\[]*(?:{_CHINESE_ORIGINS})",
    ),
}
_DATE = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
_TIMESTAMP = re.compile(
    _DATE + r"[Tt ][0-9]{2}:[0-9]{2}(?P<seconds>:[0-9]{2}(?:\.[0-9]{1,6})?)?"
    r"(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):?[0-5][0-9])?"
)
_UNCONFIRMED = re.compile(
    r"\b(?:not|never|if|unless|will|may|might|expected|estimated|scheduled|has yet|being|to be|"
    r"nao|previst[oa]|sera|poder[ai]|se espera|pendiente de)\b[^.;!?\n]{0,65}$"
    r"|\bno(?:\s+(?:se|ha|han|fue|esta|ser[a-z]*|podra|haya|delivery))*\s+$"
    r"|(?:尚未|还未|未|预计|即将|将于|若|如果)[^。；！？\n]{0,20}$"
)
_CONDITIONAL = re.compile(r"\s+(?:if|unless|se|si)\b|[^。；！？\n]{0,5}(?:如果|若)")
_UNINFORMATIVE = {"china mainland", "n/a", "none", "null", "unknown", "pending", "not available", "no information"}


def _phrase_pattern(phrase):
    return re.compile(r"(?<!\w)(?:" + phrase + r")(?!\w)" if phrase.isascii() else phrase)


_PHRASE_PATTERNS = {
    state: tuple(_phrase_pattern(phrase) for phrase in phrases)
    for state, phrases in _PHRASES.items()
}


_CAMEL_RE = re.compile(r"([a-z0-9])([A-Z])")
_SPACE_RE = re.compile(r"[\s-]+")
_LANG_SPLIT_RE = re.compile(r"[-_]")
_DATE_RE = re.compile(_DATE)


@lru_cache(maxsize=8192)
def _fold(value):
    if value.isascii():
        return value.lower()
    text = unicodedata.normalize("NFKD", value.casefold()).translate(_TRADITIONAL)
    return "".join(character for character in text if unicodedata.category(character) not in {"Mn", "Cf"})


def _keywords(values):
    if not values:
        return ()
    return tuple(_fold(word.strip()) for word in values if isinstance(word, str) and word.strip())


@lru_cache(maxsize=1024)
def _safe_status_label_cached(text, keywords):
    normalized = _fold(text)
    return not (_CJK.search(normalized) or _PRIVATE_LABEL_TERMS.search(normalized)
                or _ORIGIN_LABEL_PATTERN.search(normalized) or _CANTON_AIRPORT.search(normalized)
                or any(word in normalized for word in keywords))


def safe_status_label(text, keywords=()):
    """Check that a merchant label contains no recognized origin or carrier references."""
    if not isinstance(text, str) or not text.strip():
        return False
    return _safe_status_label_cached(text, _keywords(keywords))


@lru_cache(maxsize=1024)
def _code_str(value):
    key = _CAMEL_RE.sub(r"\1_\2", value.strip())
    key = _SPACE_RE.sub("_", key.lower())
    return key if key in _TRANSLATIONS["en"] else _ALIASES.get(key)


def _code(value):
    if not isinstance(value, str):
        return None
    return _code_str(value)


@lru_cache(maxsize=4096)
def _scan_state_str(value):
    state = _code_str(value)
    if state and state not in {"unknown", "pending"}:
        return state
    text = _fold(value)
    for state, patterns in _PHRASE_PATTERNS.items():
        for pattern in patterns:
            for match in pattern.finditer(text):
                # Check nearby negation without copying and rescanning the entire record for each phrase.
                start = match.start()
                if not (_UNCONFIRMED.search(text, max(0, start - 256), start)
                        or _CONDITIONAL.match(text, match.end())):
                    return state
    return None


def _scan_state(value):
    if not isinstance(value, str):
        return None
    return _scan_state_str(value)


def _text_state(value):
    # Carrier storage groups planned and active returns into the same open state.
    state = _scan_state(value)
    return "return_in_progress" if state == "return_scheduled" else state


# CTT events whose description was never translated ("needs translation"). They repeat around
# real scans (arrival, departure, delivery attempts) and carry no information of their own.
_PLACEHOLDER_EVENTS = {"necessita traducao"}


def _placeholder_event(descriptions):
    texts = [_fold(value).strip(" .,:;!?()[]{}") for value in descriptions if isinstance(value, str) and value.strip()]
    return bool(texts) and all(text in _PLACEHOLDER_EVENTS for text in texts)


@lru_cache(maxsize=4096)
def _meaningful_description_str(value):
    text = _fold(value).strip(" .,:;!?()[]{}")
    return (text not in _UNINFORMATIVE and not _ORIGIN_ONLY.fullmatch(text)
            and not text.startswith(("https://", "http://")) and any(character.isalpha() for character in text))


def _meaningful_description(value):
    if not isinstance(value, str):
        return False
    return _meaningful_description_str(value)


def _label(state, lang):
    language = _LANG_SPLIT_RE.split(lang.strip().lower(), maxsplit=1)[0] if isinstance(lang, str) else ""
    return _TRANSLATIONS.get(language, _TRANSLATIONS["en"])[state]


def public_status(status, lang):
    """Return localized wording for an observed carrier status."""
    return _label(canonical_status(status), lang)


def canonical_status(status):
    return _code(status) or "unknown"


@lru_cache(maxsize=8192)
def _public_time_str(value):
    value = value.strip()
    try:
        if _DATE_RE.fullmatch(value):
            return date.fromisoformat(value).isoformat()
        timestamp = _TIMESTAMP.fullmatch(value)
        if timestamp:
            # Retain the reported offset and avoid adding an assumed timezone.
            value = value.replace("z", "Z").replace("Z", "+00:00")
            precision = "auto" if timestamp["seconds"] else "minutes"
            return datetime.fromisoformat(value).isoformat(timespec=precision)
    except ValueError:
        pass
    return None


def _public_time(value):
    if not isinstance(value, str):
        return None
    return _public_time_str(value)


def public_eta(value):
    """Return only the reported calendar date of a valid carrier estimate."""
    normalized = _public_time(value)
    return normalized[:10] if normalized else None


def public_milestones(events, hide_keywords=(), *, include_details=False, return_both=False):
    """Return validated times and safe states from customer-visible carrier events."""
    if not isinstance(events, Iterable):
        return ([], []) if return_both else []
    keywords = _keywords(hide_keywords)
    public = []
    seen = set()
    visible = [] if return_both else None
    seen_visible = set() if return_both else None
    for event in events:
        if not isinstance(event, Mapping):
            continue
        time = _public_time(event.get("time"))
        if not time:
            continue
        state = _code(event.get("status"))
        t0, t1 = event.get("text"), event.get("description")
        descriptions = (t0, t1)
        if _placeholder_event(descriptions):
            continue
        text_state = _scan_state(t0) or _scan_state(t1)
        if (state in {None, "unknown", "pending"}
                or state == "in_transit" and text_state in _TRANSIT_DETAILS
                or state == "exception" and text_state in _ISSUES
                or state in {"returned", "return_in_progress"} and text_state == "return_scheduled"
                or state == "returned" and text_state == "return_in_progress"):
            state = text_state or state
        if state in {None, "unknown", "pending"} and (_meaningful_description(t0) or _meaningful_description(t1)):
            state = "carrier_update"
        detail = None
        if include_details and state in {"in_transit", "carrier_update"}:
            detail = scan_detail(t0) or scan_detail(t1)
            if detail is None and isinstance(event.get("detail"), str) and event["detail"] in SCAN_DETAILS["en"]:
                detail = event["detail"]
        identity = (time, state, detail)
        if state is None or state == "unknown":
            continue
        if return_both:
            item = None
            if identity not in seen:
                seen.add(identity)
                item = {"time": time, "status": state}
                if detail:
                    item["detail"] = detail
                public.append(item)
            if identity not in seen_visible:
                hidden = False
                if keywords and state not in _KEEP_VISIBLE:
                    searchable = _fold(" ".join(
                        event[field] for field in ("text", "description", "location", "status")
                        if isinstance(event.get(field), str)
                    ))
                    hidden = any(word in searchable for word in keywords)
                if not hidden:
                    seen_visible.add(identity)
                    if item is None:
                        item = {"time": time, "status": state}
                        if detail:
                            item["detail"] = detail
                    visible.append(item)
            continue
        if identity in seen:
            continue
        if keywords and state not in _KEEP_VISIBLE:
            searchable = _fold(" ".join(
                event[field] for field in ("text", "description", "location", "status")
                if isinstance(event.get(field), str)
            ))
            if any(word in searchable for word in keywords):
                continue
        seen.add(identity)
        item = {"time": time, "status": state}
        if detail:
            item["detail"] = detail
        public.append(item)
    return (public, visible) if return_both else public
