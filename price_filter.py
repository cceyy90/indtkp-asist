"""Fiyat ve başlık tespiti + DM fiyat kuralı.

Bu modül bot.py'den BAĞIMSIZDIR (telethon/bot içe aktarmaz); mevcut kelime
filtrelerine hiç karışmaz. Üç iş yapar:

1. ``extract_price``  – mesajdaki asıl ÜRÜN fiyatını bulur. Kupon, indirim
   tutarı, taksit, kargo, "… TL ve üzeri", eski/üstü çizili fiyat gibi tutarları
   fiyat saymaz.
2. ``extract_title``  – mesajın ürün başlığını seçer (satır puanlama).
3. ``price_matches``  – fiyat ≤ eşik mi? (DM fiyat kuralı)

Hiçbir şey bulunamazsa ``None``/boş döner; çağıran taraf sessizce geçer.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

# --------------------------------------------------------------------------
# Yardımcılar
# --------------------------------------------------------------------------


def norm(text: str) -> str:
    """Türkçe uyumlu küçük harf (İ→i, I→ı) ve boşluk sadeleştirme."""
    text = (text or "").replace("İ", "i").replace("I", "ı").lower()
    return " ".join(text.replace("\u00a0", " ").replace("\u202f", " ").split())


def utf16_to_char_index(text: str, offset: int) -> int:
    """Telegram UTF-16 konumunu Python karakter indeksine çevir."""
    units = 0
    for index, char in enumerate(text):
        if units >= offset:
            return index
        units += 2 if ord(char) > 0xFFFF else 1
    return len(text)


def strike_spans_from_entities(text: str, entities: Iterable[Any] | None) -> list[tuple[int, int]]:
    """Üstü çizili (strikethrough) metin aralıklarını karakter indeksi olarak ver."""
    spans: list[tuple[int, int]] = []
    for entity in entities or []:
        if type(entity).__name__ not in {"MessageEntityStrike"}:
            continue
        try:
            start = utf16_to_char_index(text, int(entity.offset))
            end = utf16_to_char_index(text, int(entity.offset) + int(entity.length))
        except (TypeError, ValueError, AttributeError):
            continue
        if end > start:
            spans.append((start, end))
    return spans


# --------------------------------------------------------------------------
# Tutar ayrıştırma
# --------------------------------------------------------------------------

_CUR = r"(?:TL|₺|TRY|YTL)"
_NUM = r"(?:\d{1,3}\s+bin(?:\s+\d{1,3})?|\d{1,3}(?:[.\u00a0\u202f, \t]\d{3})+(?:[,.]\d{1,2}|[,.]-)?|\d+(?:[,.]\d{1,2}|[,.]-)?)"
_LETTER = "A-Za-zÇĞİÖŞÜçğıöşü"
# Bozuk sayının başını fiyat sayma (1..299 / 1,2,3); tek son noktalama serbest.
_AMOUNT_END = r"(?!\d|[.,][\d.,])"

PRICE_RE = re.compile(
    rf"(?<![\w.,])(?:"
    rf"(?P<pre>{_CUR})\s*(?P<a1>{_NUM}){_AMOUNT_END}"
    rf"|(?P<a2>{_NUM})\s*(?P<bin>bin\s*)?(?P<cur>{_CUR}|lira)(?![{_LETTER}])(?P<suf>[’'][^\W\d_]+)?"
    rf")",
    re.IGNORECASE,
)

# "Fiyat: 1299", "💰 1.299", "2000 kuponla 50499" gibi para
# birimi yazılmayan etiketli tutarlar. Kupon/kod etiketindeki yalın sayıların
# küçük kampanya miktarlarına dönüşmesi find_candidates içinde ayrıca engellenir.
LABELED_RE = re.compile(
    rf"(?:fiyat\w*|price|sepette|net|kuponla|kuponuyla|kupon\s+ile|kodla|koduyla|kod\s+ile)"
    rf"\s*[:=\-–]?\s*(?P<a>{_NUM}){_AMOUNT_END}"
    rf"(?=\s*(?:{_CUR}|lira(?![{_LETTER}])|$|[!?,;:)\]])|\.(?![{_LETTER}]))",
    re.IGNORECASE,
)
_COUPON_LABEL_RE = re.compile(r"^(?:kuponla|kuponuyla|kupon\s+ile|kodla|koduyla|kod\s+ile)\b", re.IGNORECASE)
EMOJI_LINE_RE = re.compile(
    rf"^\s*(?:[💰🏷💵💸🔥✅💲]\ufe0f?\s*)+(?P<a>{_NUM})\s*$"
)
_BARE_NUM_LINE_RE = re.compile(rf"^\s*(?P<a>{_NUM})\s*$")
_BARE_PRICE_MIN = 500.0


def parse_amount(raw: str) -> float | None:
    """'1.299,90' / '1,299.90' / '1299' / '129,9' → float."""
    text = re.sub(r"[,.]-$", "", (raw or "").strip())   # "14.999,-" / "499.-" (kuruşsuz yazım)
    bins = re.fullmatch(r"(\d{1,3})\s+bin(?:\s+(\d{1,3}))?", text, re.IGNORECASE)
    if bins:
        tail = int(bins.group(2) or 0)
        if tail >= 1000:
            return None
        return float(int(bins.group(1)) * 1000 + tail)
    text = re.sub(r"[\s\u00a0\u202f]+", "", text)
    if not text or not re.fullmatch(r"[\d.,]+", text):
        return None
    has_dot, has_comma = "." in text, "," in text
    if has_dot and has_comma:
        decimal = "," if text.rfind(",") > text.rfind(".") else "."
        thousands = "." if decimal == "," else ","
        text = text.replace(thousands, "").replace(decimal, ".")
    elif has_dot or has_comma:
        sep = "." if has_dot else ","
        parts = text.split(sep)
        if len(parts) > 2:
            text = "".join(parts)                                   # 1.234.567
        elif len(parts[1]) == 3 and 1 <= len(parts[0]) <= 3 and parts[0] != "0":
            text = "".join(parts)                                   # 1.299 → 1299
        else:
            text = parts[0] + "." + parts[1]                        # 129,90 → 129.90
    try:
        value = float(text)
    except ValueError:
        return None
    return value if value >= 0 else None


def format_price(value: float) -> str:
    """1299 → '1.299 TL', 159.9 → '159,90 TL', 0 → '0 TL'."""
    if abs(value - round(value)) < 0.005:
        whole = f"{int(round(value)):,}".replace(",", ".")
        return f"{whole} TL"
    whole, frac = f"{value:,.2f}".split(".")
    return f"{whole.replace(',', '.')},{frac} TL"


def parse_threshold(raw: Any) -> float | None:
    """'10000', '10.000', '10.000₺', '50 tl', '10 bin' → sayı. Okunamazsa None."""
    text = norm(str(raw or ""))
    text = re.sub(r"₺|\b(?:tl|try|lira)\b", " ", text).strip()
    multiplier = 1
    if re.search(r"\bbin\b$", text):
        multiplier, text = 1000, re.sub(r"\s*bin$", "", text)
    text = text.replace(" ", "")
    value = parse_amount(text)
    if value is None:
        return None
    return value * multiplier


# --------------------------------------------------------------------------
# Fiyat bağlamı
# --------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"[^\W_]+(?:[’'][^\W_]+)?", re.UNICODE)

# Tutarın HEMEN SONRA gelen kelime(ler)i → bu tutar ürün fiyatı değildir
_AFTER_NEG = (
    "indirim", "kupon", "kod", "iade", "puan", "cashback", "hediye", "çek", "ceki", "taksit",
    "üzeri", "uzeri", "üstü", "ustu", "alışveriş", "alisveris", "kazan", "tasarruf", "fark",
    "kargo", "bonus", "promosyon", "limit", "ödül", "odul", "değerinde", "degerinde", "değer",
    "düştü", "dustu", "düşüş", "dusus", "ucuz", "avantaj", "indirimle", "aylık", "aylik",
    "teslimat", "gönderim", "gonderim", "harcama", "sepet", "tık", "tik",
)
_AFTER_OLD = ("yerine", "idi", "iken", "vardı", "vardi", "olan", "olarak satılıyordu", "liste")
# Tutardan sonra cümle biter ve büyük harfle yenisi başlarsa ("99 TL. Farklı varyantlar …",
# "349 TL! Kargo bedava") sonraki kelime tutarı nitelemez. Tek başına cümle açamayan
# edatlar ise noktadan sonra da tutara bağlıdır ("100 TL. Üzeri alışverişlerde" eşiktir).
_SENTENCE_BREAK_RE = re.compile(r"^\s*[.!?…]+\s+(?=[A-ZÇĞİÖŞÜ])")
_AFTER_NEG_BOUND = ("üzeri", "uzeri", "üstü", "ustu", "değerinde", "degerinde")
_BEFORE_NEG = (
    "taksit", "kupon", "kod", "indirim", "kargo", "iade", "puan", "hediye", "cashback", "limit",
    "fark", "tasarruf", "bonus", "promosyon", "kazanç", "kazanc", "aylık", "aylik", "ödül",
    "odul", "minimum", "min", "alışverişlerde", "alisverislerde", "harcama", "x", "×", "teslimat",
    "gönderim", "gonderim",
)
_BEFORE_OLD = ("eski", "önceki", "onceki", "liste", "piyasa", "normal", "etiket", "tavsiye", "ortalama")
_BEFORE_HISTORY = ("düşük", "dusuk", "geçmiş", "gecmis", "rekor")
_POS_LAST = frozenset(
    "ile ise olarak net sadece yalnızca yalnizca son güncel guncel şimdi simdi yeni nihai toplam kuponla koduyla kodla kuponuyla "
    "sepette fiyat fiyatı fiyati ödenecek odenecek ödeme odeme".split()
)
_HARD_NEG_BEFORE = frozenset("taksit kargo iade puan limit hediye cashback teslimat".split())
_STRONG_BEFORE = frozenset(
    "fiyat fiyatı fiyati price sepette yeni güncel guncel şimdi simdi net son nihai".split()
)
_THRESHOLD_DATIVE_RE = re.compile(
    r"^[’']\s?(?:ye|ya|e|a)\s+\d[\d.,]*\s*(?:tl|₺)?\s*(?:kupon|indirim|iade|hediye)"
    # Oranla ifade edilen eşik indirim: "450 TL'ye Sepette Ek %15 İndirim".
    # Tutar ürün fiyatı değil, kampanya eşiğidir; eskiden satır "price"
    # sayılıp gerçek fiyatla çeliştiği için başlıkta ❓ çıkıyordu.
    r"|^[’']\s?(?:ye|ya)\s+(?:sepette?\s+)?(?:ek\s+)?%\s*\d+\s*(?:\w+\s+)?indirim", re.IGNORECASE
)                                                           # "300 TL'ye 50 TL kupon" → 300 eşiktir
_THRESHOLD_LIK_RE = re.compile(r"^[’']\s*(?:lik|lık|luk|lük)\b", re.IGNORECASE)
_DATIVE_RE = re.compile(r"^[’']\s?(?:ye|ya|e|a)\b", re.IGNORECASE)
_ABLATIVE_RE = re.compile(r"^[’']\s?(?:den|dan|ten|tan)\b", re.IGNORECASE)
_MONTHLY_RE = re.compile(r"^\s*(?:/\s*ay|[x×]\s*\d)", re.IGNORECASE)
_FREE_RE = re.compile(r"(?<![\w])(?:ücretsiz|ucretsiz|bedava|free)(?![\w])", re.IGNORECASE)
_FREE_BLOCK_RE = re.compile(
    r"kargo|teslimat|gönderim|gonderim|iade|kurulum|montaj|deneme|üyelik|uyelik|aboneli|"
    r"ilk\s+ay|değişim|degisim|nakliye|hızlı|hizli|prime|"
    r"\d+\s+alana\s+\d+\s+bedava|alana\s+.*bedava",
    re.IGNORECASE,
)
_COUPON_SLASH_RE = re.compile(r"\d[\d.,]*\s*/\s*$")          # "1.000/300TL" → eşik/indirim yazımı
_COND_BEFORE_RE = re.compile(
    r"(?:\d+\s*adet(?:\s*al[ıi]m\w*)?|al[ıi]mda|al[ıi]mlarda|\d+\.\s*ürün\w*|ikinci\s+ürün\w*|"
    r"\d+\s*al\s*\d+\s*öde)\s*$"
)                                                           # "2 adet alımda 48 TL", "2. ürün 1 TL"
# "N Al M Öde" kampanyası tutarın HEMEN önünde: "3 Al 2 Öde İle: 78.79 TL",
# "2 al 1 öde ile 94 TL", "3 al 2 öde ile toplam 94 TL". Tutarın önündeki
# iki nokta/em dash gibi ayraçlar (`İle:` / `ile —`) anlamı değiştirmez;
# eski kalıp bunları görmediği için kampanya tutarı ürün fiyatı sanılıyor ve
# güçlü `💰 Fiyat:` satırıyla birlikte "iki farklı tutar" (belirsiz → ❓)
# sayılıyordu. Yalnız satır SONU aranır; "3 al 2 öde" bir cümle içinde
# geçiyorsa (ör. "3 al 2 öde fırsatı") tutar etkilenmez.
_BUY_PAY_BEFORE_RE = re.compile(r"\d+\s*al\s*\d+\s*öde\b.*$")
_BUY_PAY_TOTAL_RE = re.compile(r"\b(?:ile\s+)?toplam\s*[:=]?\s*$")
_FIRST_PARTY_RE = re.compile(r"\b1p\b")                    # Amazon (1P) son fiyatı → eski/başka fiyat
# Kampanya koşulu tutarı: "2. ürün 1 TL", "ikinci ürüne 1₺", "2. ürün: 1 TL",
# "2 al 2. 1₺", "2 alana 1 TL", "1 TL ek ürün". Bu tutar ürünün satış fiyatı
# değildir: ikinci/ek ürünün ya da bir alım koşulunun fiyatıdır. Yalnızca aynı
# satırdaki bağlamdan tanınır; "2 al 100 TL" gibi toplu fiyatlar etkilenmez.
_CAMPAIGN_BEFORE_RE = re.compile(
    r"(?:\b2\s*\.\s*|\bikinci\s+|\bek\s+)(?:ürün|urun)\w*"
    r"(?:\s+(?:fiyat\w*))?\s*[:=\-–]?\s*$"
    r"|\b\d+\s*al\s*\d+\s*\.\s*$"
    r"|\b\d+\s*al(?:ana|ınca|ırsan|ırsanız|arak)\s*[,:]?\s*$"
    # "🎁 2. Ürüne %50 İle: 477.00 TL (2 Adet Alımda)": oran indirimli İKİNCİ
    # ürünün tutarı. Eskiden oran (%50) ''condition'' sayıldığı için satır
    # atlanıyor, tutar da gerçek fiyat sanılıp "iki farklı tutar" üretiyordu
    # (başlıkta ❓). Oranlı ikinci-ürün cümlesi de kampanya tutarı sayılır.
    r"|\b\d+\s*\.\s*(?:ürüne|urune)\b.*%\s*\d+\s*(?:ile|İle|ile:)\s*[:=]?\s*$"
)
# "Kampanya: 1 TL ek ürün": yalnızca kampanya etiketli satırda ve "fiyat" kelimesi
# olmadığında tutarın sonrasına bakılır ("Kampanya fiyatı: 49,90 TL ek ürün" gerçek fiyattır).
_CAMPAIGN_EXTRA_AFTER_RE = re.compile(r"^\s*(?:ek|ikinci)\s+(?:ürün|urun)\b")
_CAMPAIGN_LABEL_RE = re.compile(r"\bkampanya\w*")
_PRICE_EMOJI_RE = re.compile(r"[💰🏷💵💸🔥✅💲🎯🔻💳]")
_HISTORY_HINT_RE = re.compile(r"\bgün|\bay\b|geçmiş|gecmis|ortalama|haftan|ayın|ayin|yılın|yilin|son \d+")


@dataclass
class Candidate:
    value: float
    shown: str
    cls: str          # price | cond | old | history | campaign | other
    strong: bool
    line: int
    start: int
    end: int = 0
    role: str = ""
    reason: str = ""


@dataclass
class PriceInfo:
    value: float | None
    shown: str
    confidence: str   # high | medium | low | none
    reason: str

    @property
    def text(self) -> str:
        return format_price(self.value) if self.value is not None else ""


def _tokens(text: str) -> list[str]:
    return [norm(match.group()) for match in _TOKEN_RE.finditer(text or "")]


def _stem_in(token: str, stems: Sequence[str]) -> bool:
    token = token.split("’")[0].split("'")[0]
    flat = norm_stem(token)
    for stem in stems:
        flat_stem = norm_stem(stem)
        if flat == flat_stem or (len(flat_stem) >= 4 and flat.startswith(flat_stem)):
            # "indirimli fiyat" gibi sıfatları engelleme sayma
            if flat_stem == "indirim" and flat.startswith("indirimli"):
                continue
            return True
    return False


def norm_stem(token: str) -> str:
    """Türkçe inceltme işaretlerini düşür (``ındırım`` → ``indirim``).

    ``norm`` Türkçe küçültme yapar (``I`` → ``ı``), bu yüzden büyük harfle
    yazılmış ``INDIRIM`` tokeni ``ındırım`` olur ve ``indirim`` köküyle
    eşleşmez. Kaynakların bir kısmı sözcükleri tamamen büyük harfle yazdığı
    için (``400 TL'ye 100 TL Indirim``) bu fark gerçek bir kaçış üretiyordu:
    indirim tutarı ürün fiyatı sayılıyordu. Sadeleştirme iki tarafa da
    uygulanır; Türkçe küçültme davranışı (``norm``) değişmez.
    """
    return token.translate(_DOTLESS_FOLD)


_DOTLESS_FOLD = str.maketrans({"ı": "i", "ş": "s", "ğ": "g", "ç": "c", "ö": "o", "ü": "u"})


# Çok satırlı kampanya: "2. ürün:" / "2 al 2." / "Ek ürün" satırının HEMEN ARDINDAKİ
# satır yalnızca bir tutarsa ("1 TL", "1₺") o tutar kampanya koşuludur. Emojili ya da
# başka kelime içeren satırlar (🏷 49,90 TL) bu kuralın dışındadır: gerçek fiyat kalır.
_BARE_AMOUNT_LINE_RE = re.compile(rf"(?:{_CUR}\s*)?{_NUM}\s*(?:{_CUR})?", re.IGNORECASE)


def _campaign_line_continues(prev_line: str | None, line: str) -> bool:
    """Önceki satır kampanya koşulunda bitiyor ve bu satır yalnız tutar mı?"""
    return bool(prev_line and _CAMPAIGN_BEFORE_RE.search(norm(prev_line))
                and _BARE_AMOUNT_LINE_RE.fullmatch(line.strip()))


def is_campaign_extra_amount(line: str, start: int, end: int, prev_line: str | None = None) -> bool:
    """``line[start:end]`` tutarı kampanya koşulu mu (ürün fiyatı değil)?

    Tutarın ÖNCESİNDEKİ aynı satır bağlamına bakar: "2. ürün", "ikinci ürün",
    "ek ürün", "2 al 2.", "2 alana". Tek başına tutar olan satır için (``prev_line``)
    bir önceki satır da kampanya koşulunda bitiyorsa tutar kampanyadır. Tutarın SONRASINA bakılmaz: "🏷
    49,90 TL 2. ürün 1 TL" satırında gerçek fiyat 49,90 TL'dir ve kampanya
    ifadesi ondan sonra gelir. ``'ye al`` ("1 TL'ye al") tek başına kampanya değildir.
    """
    if _campaign_line_continues(prev_line, line):
        return True
    before = norm(line[:start])
    if _CAMPAIGN_BEFORE_RE.search(before):
        return True
    return bool(_CAMPAIGN_EXTRA_AFTER_RE.match(norm(line[end:]))
                and _CAMPAIGN_LABEL_RE.search(before) and "fiyat" not in before)


def _classify_check_strike_and_campaign(line: str, start: int, end: int, abs_start: int, strike: Sequence[tuple[int, int]]) -> tuple[str, bool] | None:
    if any(a <= abs_start < b for a, b in strike):
        return "old", False
    if is_campaign_extra_amount(line, start, end):
        return "campaign", False
    return None


def _classify_check_threshold_and_dative(after_clean: str, after_raw: str, before_raw: str) -> tuple[str, bool] | None:
    if _THRESHOLD_DATIVE_RE.match(norm(after_clean)):
        return "other", False
    if _THRESHOLD_LIK_RE.match(after_clean) and re.search(r"alışveriş|alisveris", norm(after_clean)):
        return "other", False
    if _DATIVE_RE.match(after_clean):
        following = _tokens(_DATIVE_RE.sub("", after_clean, count=1))[:1]
        if following and following[0].startswith(("çıkmış", "cikmis", "yükselmiş", "yukselmis")):
            return "old", False
        if re.search(r"\b(?:kargo|teslimat|gönderim|gonderim)\b", norm(before_raw[-64:])):
            return "other", False
        return "price", True
    if _ABLATIVE_RE.match(after_clean):
        rest = _tokens(_ABLATIVE_RE.sub("", after_clean, count=1))[:1]
        if not (rest and rest[0].startswith("başlayan")):
            return "old", False
    if _MONTHLY_RE.match(after_raw):
        return "other", False
    return None


_PAREN_OLD_PRICE_RE = re.compile(r"^\s*[(\[]\s*(?:liste|eski|önceki|onceki|piyasa|normal|etiket|tavsiye|ortalama)\b")
_SHIPPING_NOTE_AFTER_RE = re.compile(
    r"^\s*(?:kargo|teslimat|gönderim|gonderim)\w*\s*(?::|-|–)?\s*"
    r"(?:(?:bedava|ücretsiz|ucretsiz|dahil|hariç|haric|avantaj\w*|bizden|yok)\b|[^\d\n]{0,14}\d)",
    re.IGNORECASE,
)


def _classify_check_after_tokens(after_raw: str, after_tokens: list[str]) -> tuple[str, bool] | None:
    # "1.299 TL kargo bedava" / "2.299 TL kargo 29 TL": kargo sözcüğü tutarı değil, kargo notunu niteler;
    # tutar ürün fiyatıdır. "(liste fiyatı 1.899 TL)" gibi eski-fiyat parantezi bir SONRAKİ tutarı niteler, öncekini değil
    # ("56616₺ (Bonus kartlara 12 taksit)" ise önceki tutarı niteler; o durumda eski kurallar geçerlidir).
    connector = (bool(re.match(r"^\s*[+&,;|/\-–—]", after_raw)) or bool(_SHIPPING_NOTE_AFTER_RE.match(norm(after_raw)))
                 or bool(_PAREN_OLD_PRICE_RE.match(norm(after_raw))))
    if not connector and _SENTENCE_BREAK_RE.match(after_raw):
        # Bağlaç gibi cümle sonu da ilişkiyi keser: "Farklı" tutarı niteleyen "fark"
        # değildir. Küçük harfle süren özensiz yazım ("100 TL. üzeri") eskisi gibi kalır.
        connector = not (after_tokens and _stem_in(after_tokens[0], _AFTER_NEG_BOUND))
    if not connector and after_tokens and not re.match(r"^\s*[🚚🚛]", after_raw):
        # Bare “1074 TL düştü” is commonly shorthand for the final offer price;
        # explicit discount amounts (“100 TL indirimle düştü”) still hit the
        # negative-word checks below and stay excluded.
        if after_tokens[0] in {"düştü", "dustu"}:
            return "price", True
        if _stem_in(after_tokens[0], _AFTER_NEG):
            return "other", False
        if len(after_tokens) > 1 and after_tokens[0] in {"ve", "ya", "veya"} \
                and _stem_in(after_tokens[1], _AFTER_NEG):
            return "other", False
        if _stem_in(after_tokens[0], _AFTER_OLD):
            return "old", False
    return None


def _classify_check_before_and_strong(before_tokens: list[str], before_raw: str, line: str) -> tuple[str, bool]:
    last = before_tokens[-1] if before_tokens else ""
    near = before_tokens[-2:]
    if _COUPON_SLASH_RE.search(before_raw):
        return "other", False
    if _FIRST_PARTY_RE.search(norm(before_raw[-30:])):
        return "old", False
    if _COND_BEFORE_RE.search(norm(before_raw[-40:])):
        return "cond", False
    if any(_stem_in(tok, _BEFORE_OLD) for tok in near):
        return "old", False
    if any(_stem_in(tok, _BEFORE_HISTORY) for tok in before_tokens) and _HISTORY_HINT_RE.search(norm(line)):
        return "history", False
    hard = any(tok in _HARD_NEG_BEFORE for tok in near)
    if not hard and last in _POS_LAST:
        return "price", True
    if any(_stem_in(tok, _BEFORE_NEG) for tok in near):
        return "other", False
    strong = any(tok in _STRONG_BEFORE for tok in before_tokens)
    words_outside = [tok for tok in _tokens(line) if not re.fullmatch(r"[\d.,]+", tok)]
    if _PRICE_EMOJI_RE.search(before_raw) and len(words_outside) <= 4:
        strong = True
    return "price", strong


def _classify(line: str, start: int, end: int, abs_start: int,
              strike: Sequence[tuple[int, int]]) -> tuple[str, bool]:
    """Tutarın türünü belirle. ``end`` para biriminin bittiği yerdir; 'ye/'den gibi ek ondan sonra gelir."""
    after_raw = line[end:]
    before_raw = line[:start]
    after_clean = after_raw.strip()
    before_tokens = _tokens(before_raw)[-3:]

    result = _classify_check_strike_and_campaign(line, start, end, abs_start, strike)
    if result is not None:
        return result
    result = _classify_check_threshold_and_dative(after_clean, after_raw, before_raw)
    if result is not None:
        return result
    after_tokens = _tokens(after_raw)[:2]
    result = _classify_check_after_tokens(after_raw, after_tokens)
    if result is not None:
        return result
    return _classify_check_before_and_strong(before_tokens, before_raw, line)


def _find_scan_price_re(
    line: str, index: int, offset: int, strike: Sequence[tuple[int, int]],
    prev_line: str | None, candidates: list[Candidate], seen_spans: list[tuple[int, int]],
) -> None:
    """PRICE_RE eşleşmelerini tara, sınıflandır ve aday listesine ekle."""
    for match in PRICE_RE.finditer(line):
        raw = match.group("a1") or match.group("a2")
        value = parse_amount(raw)
        if value is None:
            continue
        if match.group("bin"):
            value *= 1000
        core_end = match.end("cur") if match.group("cur") else match.end("a1")
        cls, strong = _classify(line, match.start(), core_end, offset + match.start(), strike)
        if cls in {"price", "cond"} and _campaign_line_continues(prev_line, line):
            cls, strong = "campaign", False
        candidates.append(Candidate(value, match.group().strip(), cls, strong, index, match.start(), core_end))
        seen_spans.append(match.span())


def _find_scan_labeled_re(
    line: str, index: int, offset: int, strike: Sequence[tuple[int, int]],
    candidates: list[Candidate], seen_spans: list[tuple[int, int]],
) -> None:
    """LABELED_RE / EMOJI_LINE_RE etiketli tutarları tara ve aday ekle."""
    for regex in (LABELED_RE, EMOJI_LINE_RE):
        match = regex.search(line)
        if not match:
            continue
        if any(s <= match.start("a") < e for s, e in seen_spans):
            continue
        coupon_label = regex is LABELED_RE and _COUPON_LABEL_RE.match(
            norm(line[match.start():match.start("a")])
        )
        value = parse_amount(match.group("a"))
        if value is None or value > 10_000_000:
            continue
        if coupon_label and value < 100:
            continue
        cls, _ = _classify(line, match.start("a"), match.end("a"), offset + match.start("a"), strike)
        candidates.append(Candidate(value, match.group().strip(), cls, True, index, match.start("a"), match.end("a")))


def _find_scan_bare_number(
    line: str, index: int, offset: int, strike: Sequence[tuple[int, int]],
    lines: list[str], candidates: list[Candidate], seen_spans: list[tuple[int, int]],
) -> None:
    """Parabirimsiz çıplak sayı satırını ürün bağlamı varsa fiyat adayı yap."""
    if seen_spans:
        return
    bare = _BARE_NUM_LINE_RE.fullmatch(line.strip())
    if not bare:
        return
    value = parse_amount(bare.group("a"))
    if value is None or not (_BARE_PRICE_MIN <= value <= 10_000_000):
        return
    if not _has_product_context_before(lines, index):
        return
    cls, _ = _classify(line, bare.start("a"), bare.end("a"), offset + bare.start("a"), strike)
    if cls == "price":
        candidates.append(Candidate(value, bare.group().strip(), cls, True, index, bare.start("a"), bare.end("a")))


def _find_demote_used_prices(text: str, candidates: list[Candidate]) -> None:
    """İkinci el / yenilenmiş ilanlarda 'yeni fiyatı:' etiketini eski fiyata indir."""
    used = re.search(r"\b(?:ikinci\s+el|2\s*\.\s*el|yenilenmiş|yenilenmis|refurbished|renewed)\b", norm(text))
    if not used:
        return
    lines_by_index = text.split("\n")
    references = [c for c in candidates if c.cls == "price" and re.search(
        r"\byeni\s+(?:ürün\s+)?fiyat[ıi]\s*[:=]\s*$",
        norm(lines_by_index[c.line][:c.start]),
    )]
    offers = [c for c in candidates if c not in references and c.cls == "price" and c.strong]
    if len({c.value for c in offers}) == 1 and len({c.value for c in references}) == 1:
        for c in references:
            c.cls, c.strong = "old", False


def find_candidates(text: str, strike: Sequence[tuple[int, int]] = ()) -> list[Candidate]:
    """Mesajdaki tüm fiyat adaylarını topla ve ilişkilendir."""
    candidates: list[Candidate] = []
    offset = 0
    lines = (text or "").split("\n")
    for index, line in enumerate(lines):
        prev_line = lines[index - 1] if index else None
        seen_spans: list[tuple[int, int]] = []
        _find_scan_price_re(line, index, offset, strike, prev_line, candidates, seen_spans)
        _find_scan_labeled_re(line, index, offset, strike, candidates, seen_spans)
        _find_scan_bare_number(line, index, offset, strike, lines, candidates, seen_spans)
        offset += len(line) + 1
    _find_demote_used_prices(text, candidates)
    _relate_candidates(text, candidates)
    return candidates

def _relate_handle_condition_and_sepet(c: Candidate, before: str, after: str, line: str) -> bool:
    if c.cls in {"price", "cond", "other"} and re.search(
        r"(?:ikinci\s+el|2\s*\.\s*el|yenilenmiş|yenilenmis|renewed|refurbished)\b[^/\n]*$",
        before,
    ):
        c.cls, c.role, c.strong = "price", "condition_price", True
        return True
    if c.cls in {"price", "cond", "other"} and re.fullmatch(r"sepette[*_~`\s.!]*", after):
        c.cls, c.role, c.strong = "price", "discounted", True
        return True
    if c.cls == "other" and re.fullmatch(
        r"\(\s*(?:kargo|teslimat|gönderim|gonderim)\s+(?:bedava|ücretsiz|ucretsiz)\s*\)[*_~`\s.!]*",
        after,
    ) and not re.search(r"(?:kargo|teslimat|gönderim|gonderim)\s*[:=]?\s*$", before):
        c.cls, c.role = "price", "normal"
        c.strong = bool(
            _PRICE_EMOJI_RE.search(line[:c.start])
            or re.search(r"(?:fiyat\w*|price)\s*[:=]?\s*$", before)
        )
        return True
    return False


def _relate_handle_coupon_threshold(c: Candidate, before: str, after: str, line: str, lines: list[str], clause: str, candidates: list[Candidate]) -> bool:
    if re.match(r"^[’'](?:ye|ya|e|a)\s+\d[\d.,]*\s*(?:tl|₺|try)\s*(?:kupon|indirim)", after):
        c.cls, c.role = "other", "threshold"
        return True
    if re.search(r"(?:kupon|kod)\s+(?:uygulayınca|uygulandığında|uygulandiginda)\s*$", before) and c.cls == "other":
        c.cls, c.role, c.strong = "price", "discounted", True
        return True
    if c.cls in {"price", "cond", "other"} and re.search(
        r"(?:kuponla|kuponuyla|kupon\s+ile|kodla|koduyla|kod\s+ile)\s*[:=]?\s*$",
        before,
    ):
        inner = re.split(r"[/|(]", before)[-1]
        # Kodun SAĞLADIĞI indirim miktarı ürün fiyatı değildir: "MODA200
        # koduyla 200₺ indirim". Kod sonrası tutar "indirim" ile niteleniyorsa
        # indirim tutarı say; yalnız tutar kendi başına duruyorsa kupon sonrası
        # ödenecek fiyat kabul et ("MODA200 koduyla 2477 TL").
        if re.match(r"^\s*(?:daha\s+)?indirim\b", after):
            c.cls, c.role, c.strong = "other", "discount_amount", False
            return True
        c.cls, c.strong = "price", True
        c.role = "product_coupon" if re.search(r"ürün alt", inner) else "basket_coupon" if "sepette" in inner else "discounted"
        return True
    if c.cls == "other" and len(candidates) == 1 \
            and re.fullmatch(r"kupon\s+ile[*_~`\s.!]*", after) \
            and not _TOKEN_RE.findall(before) \
            and _has_product_context_before(lines, c.line):
        c.cls, c.role, c.strong = "price", "discounted", True
        return True
    return False


def _relate_handle_threshold_words(c: Candidate, before: str, after: str, line: str, candidates: list[Candidate]) -> bool:
    # "Sepette %25 indirim ile: 1.335,75 TL" explicitly labels the following
    # amount as the payable price. Without this role it competed equally with
    # the ordinary price and made an otherwise clear single-product offer
    # ambiguous. The trailing "2 Adet Alımda" note does not change that meaning.
    if c.cls in {"price", "cond", "other"} and re.search(
        r"\bsepette\b.*%\s*\d+(?:[.,]\d+)?(?:\s+indirim(?:li)?)?\s+ile\s*[:=]?\s*$",
        before,
    ):
        c.cls, c.role, c.strong = "price", "discounted", True
        return True
    # Coupon copy often phrases a basket minimum as "2.000 TL'ye 500 TL daha
    # indirim" rather than the more easily recognized "2.000 TL ve üzeri".
    # Neither the minimum nor the discount amount is an item price.
    if c.cls in {"price", "other"} and re.match(
        r"^['’]?(?:ye|ya|e|a)\s+\d[\d.,]*\s*(?:tl|₺|try)\s+(?:daha\s+)?indirim\b", after,
    ):
        c.cls, c.role, c.strong = "other", "threshold", False
        return True
    if c.cls in {"price", "other"} and re.search(r"\d[\d.,]*\s*(?:tl|₺|try)['’]?(?:ye|ya|e|a)\s*$", before) \
            and re.match(r"^(?:daha\s+)?indirim\b", after):
        c.cls, c.role, c.strong = "other", "discount_amount", False
        return True
    if re.match(r"^(?:ve\s+)?(?:üzeri|uzeri|üstü|ustu|alışveriş|harcama)", after):
        c.cls, c.role = "other", "threshold"
        return True
    if re.match(r"^(?:kupon|indirim|kod)", after) or re.search(r"(?:kupon|indirim)\s*[:=]?\s*$", before):
        c.cls, c.role = "other", "discount_amount"
        return True
    if c.cls in {"other", "price"} and not after.strip("*_~` \t") and any(
        previous.line == c.line and previous.role == "discount_amount"
        and previous.end <= c.start
        and re.fullmatch(
            r"(?:indirimle|indirim\s+ile|indirim\s+sonrası(?:nda)?)[*_~`\s]*",
            norm(line[previous.end:c.start]),
        )
        for previous in candidates
    ):
        c.cls, c.role, c.strong = "price", "discounted", True
        return True
    if c.cls in {"price", "cond", "other"} and not after.strip("*_~` \t.!") and re.search(
        r"(?:ödeme|odeme)\s+(?:aşamasında|asamasinda)\s*[:=]?\s*$", before,
    ):
        c.cls, c.role, c.strong = "price", "discounted", True
        return True
    if c.cls in {"price", "cond", "other"} and not after.strip("*_~` \t.!") and re.search(
        r"\b(?:plus|prime)\s+(?:üyelere|üyelerine|uyelere|uyelerine)\s+özel\s*[:=]?\s*$",
        before,
    ):
        c.cls, c.role, c.strong = "price", "member_price", True
        return True
    if c.cls == "other" and re.match(
        r"^[*_~`\s]*[—–-]\s*sepette\b[^/|]*\b(?:indirim\s+kod|kupon(?:la|uyla|\s+ile|\s+kod)|kod(?:unu)?\b)", after,
    ) and (
        _PRICE_EMOJI_RE.search(line[:c.start])
        or re.search(r"(?:fiyat\w*|price)\s*[:=]?\s*$", before)
    ):
        c.cls, c.role, c.strong = "price", "normal", True
        return True
    return False


def _relate_handle_campaign_and_unit(c: Candidate, before: str, after: str) -> bool:
    if re.match(r"^seçili\s+ürün.*satın\s+aldığınızda", after):
        c.cls, c.role = "other", "threshold"
        return True
    if re.search(r"\bkampanya\s*:\s*$", before) and re.match(r"^\(\s*\d+\s*adet\s*\)", after):
        c.cls, c.role = "cond", "campaign_quantity"
        return True
    if c.cls in {"price", "cond", "other"} and re.search(
        r"\b2\s*\.\s*s[ıiuü]\s*[:=]?\s*$", before,
    ):
        c.cls, c.role, c.strong = "campaign", "campaign", False
        return True
    if re.search(r"(?:\b1\s+adet|\badedi|\btanesi|(?:adet|birim|tane)\s*(?:baş[ıi]|fiyat[ıi]))\s*[:=]?\s*$", before) and c.cls in {"price", "cond", "other"}:
        unit_prefix = re.sub(r"(?:\b1\s+adet|\badedi|\btanesi|(?:adet|birim|tane)\s*(?:baş[ıi]|fiyat[ıi]))\s*[:=]?\s*$", "", before)
        if not re.search(r"(?:kargo|taksit|teslimat)\s*[:=]?\s*$", unit_prefix):
            explicit_multi = re.search(r"\d+\s*adet\s*al[ıi]m(?:da|larda)\s*", before) \
                or re.search(r"\d+\s+al\s+\d+\s+öde\b", before)
            c.cls, c.role, c.strong = "cond", "multi_unit" if explicit_multi else "unit", True
            return True
    if _BUY_PAY_BEFORE_RE.search(before) and c.cls in {"price", "cond"}:
        total = bool(_BUY_PAY_TOTAL_RE.search(before) or re.match(r"^toplam\b", after))
        c.cls, c.role, c.strong = "cond", "multi_total" if total else "multi_unit", False
        return True
    return False


def _relate_handle_fallback_slash(c: Candidate, before: str, after: str) -> bool:
    if c.cls not in {"price", "cond"}:
        return False
    clause = re.split(r"[/|(]", before)[-1]
    multi = re.search(r"\d+\s*adet\s*al[ıi]m(?:da|larda)\s*(?:(?:(?:adet|birim|tane)\s*baş[ıi]|tanesi)\s*)?$", clause)
    unit = re.search(r"(?:(?:adet|birim|tane)\s*(?:baş[ıi]|fiyat[ıi])|tanesi)\s*[:=]?\s*$", clause)
    total = re.search(r"(?:toplam|toplamda)\s*[:=]?\s*$", clause) or re.match(r"^(?:toplam|toplamda)\b", after)
    if total and re.search(r"\d+\s*adet", clause):
        c.cls, c.role = "cond", "multi_total"
        return True
    if multi or unit:
        c.cls, c.role = "cond", "multi_unit" if multi else "unit"
        c.strong = bool(unit)
        return True
    if re.search(r"kupon(?:la|uyla|\s+uygulayınca|\s+uygulandığında)|kupon ile|koduyla|kodla", clause):
        # "… koduyla 419 TL" kupon SONRASI ödenecek tutardır. Ama tutarın
        # ARDINDAN "indirim" geliyorsa ("EFSANEKOZMO200 koduyla 200₺ indirim")
        # bu, kodun SAĞLADIĞI indirim miktarıdır; ürün fiyatı değildir.
        # Aksi halde kupon indirimi üst satıra fiyat olarak yazılıyordu.
        if re.match(r"^\s*(?:daha\s+)?indirim\b", after):
            c.cls, c.role, c.strong = "other", "discount_amount", False
            return True
        c.role = "product_coupon" if re.search(r"ürün alt", clause) else "basket_coupon" if "sepette" in clause else "discounted"
        c.strong = True
        return True
    if re.search(r"(?:yeni|net|nihai|indirimli|sepette)\s*[:=]?\s*$", clause):
        c.role = "discounted"
        return True
    return False


def _relate_refine_roles(candidates: list[Candidate], lines: list[str]) -> None:
    for c in candidates:
        line = lines[c.line]
        # Common warehouse template: “old price → current price”. The arrow is
        # explicit relation evidence; do not select the first (reference) price.
        if c.role == "normal" and any(
            previous.line == c.line and previous.end < c.start
            and re.fullmatch(r"\s*(?:→|➜|⟶|->|➔)\s*", line[previous.end:c.start])
            for previous in candidates
        ):
            c.role, c.strong = "discounted", True
        if c.role == "normal" and (
            any(unit.role == "unit" and unit.line == c.line and unit.start > c.end
                for unit in candidates)
            or any(unit.role == "multi_unit" and unit.line == c.line and unit.start > c.end
                   and re.search(r"\d+\s+al\s+\d+\s+öde\b", norm(line[c.end:unit.start]))
                   for unit in candidates)
        ):
            c.role = "pack_total"
        elif c.role == "unrelated":
            context = norm(line[max(0, c.start - 32):min(len(line), c.end + 32)])
            if re.search(r"kargo|teslimat|gönderim|gonderim", context):
                c.role = "shipping"
            elif re.search(r"cashback|nakit\s+iade|puan|bonus", context):
                c.role = "cashback"
            elif re.search(r"taksit|aylık|aylik", context):
                c.role = "installment"
        c.reason = c.role
        # A price explicitly tied to a named coupon code is the final payable
        # amount, unlike an earlier generic payment-stage discount.
        if c.role == "discounted" and re.search(
            r"\b[a-z0-9ıişğüçö]{4,}\s+kod(?:uyla|unu|u|la)?\s*$", norm(line[:c.start]),
        ):
            c.reason = "code_discounted"
    _promote_explicit_separate_multibuy_unit(candidates, lines)


def _promote_explicit_separate_multibuy_unit(
    candidates: list[Candidate], lines: list[str],
) -> None:
    """Promote only a ratio-verified, unambiguous per-unit campaign amount.

    A separate-line "2 Al 1 Öde" amount is accepted only when it equals the
    labelled base price divided by two. For larger bundles, the product title
    must also state the same pack count (e.g. "3x40"), so generic campaign
    copy cannot override the ordinary price. Multiple candidates stay closed.
    """
    normal = [
        candidate for candidate in candidates
        if candidate.cls == "price" and candidate.role == "normal" and candidate.strong
    ]
    multi = [
        candidate for candidate in candidates
        if candidate.cls == "cond" and candidate.role == "multi_unit" and not candidate.strong
    ]
    if len(normal) != 1 or len(multi) != 1:
        return
    base, unit = normal[0], multi[0]
    if base.line >= unit.line or base.value <= 0:
        return
    match = re.search(
        r"\\b(?P<buy>\\d+)\\s*al\\s*(?P<pay>\\d+)\\s*öde\\b",
        norm(lines[unit.line][:unit.start]),
    )
    if not match:
        return
    buy, pay = int(match.group("buy")), int(match.group("pay"))
    if not (buy > pay > 0):
        return
    if (buy, pay) != (2, 1):
        title_context = norm("\\n".join(lines[:base.line]))
        if not re.search(rf"\\b{buy}\\s*[x×*]\\s*\\d+\\b", title_context):
            return
    expected = base.value * pay / buy
    if abs(expected - unit.value) <= 0.011:
        unit.strong = True
        unit.reason = "multi_unit"


def _relate_candidates(text: str, candidates: list[Candidate]) -> None:
    """Yerel filtreleri koruyarak aynı teklifin tutarlarını ilişkilendir.

    cls eski tüketiciler (özellikle dedup) için korunur; role/reason metin
    dökmeden testlerde ve teşhiste kullanılabilir. Sayısal indirim hesaplamayız.
    """
    lines = text.split("\n")
    for c in candidates:
        line = lines[c.line]
        before, after = norm(line[:c.start]), norm(line[c.end:])
        c.role = {"price": "normal", "cond": "conditional", "old": "old",
                  "history": "history", "other": "unrelated", "campaign": "campaign"}[c.cls]
        if c.cls in {"old", "history"}:
            c.reason = c.role
            continue
        clause = re.split(r"[/|(—–]", before)[-1]
        # Kompakt set dökümü: "✅199TL - 2'li Alımda TERTEMİZ75 Kodu İle Set
        # Fiyatı 162TL / Adet: 54TL". Üç tutar da ``normal`` kalınca havuz üç
        # farklı değer görüp güveni low'a düşürüyor, üst satır ❓ oluyordu.
        # Yalnız bu iki dar kalıp: kupon bağlamında "Set Fiyatı" ile nitelenen
        # tutar nihai fiyattır; "/ Adet: X" ise birim dökümüdür. Parantezli
        # birim kuralı ve "adet başı/tanesi" kuralları aynen korunur.
        if c.cls in {"price", "cond"} and re.search(
            r"\b(?:kod|kupon)\w*\b.*\bset\s+fiyat[ıi]\s*[:=]?\s*$", clause,
        ):
            c.cls, c.role, c.strong, c.reason = "price", "discounted", True, "discounted"
            continue
        if c.cls == "price" and re.search(r"\badet\s*[:=]\s*$", clause) and any(
            other.line == c.line and other.end <= c.start for other in candidates
        ):
            c.cls, c.role, c.strong, c.reason = "cond", "unit", True, "unit"
            continue
        if c.cls in {"price", "cond"} and re.search(
            r"\b\d+\s*adet\s*al[ıi]mda\s+(?:adet|tanesi|birim)\s*$", clause
        ):
            c.cls, c.role, c.strong, c.reason = "cond", "multi_unit", True, "multi_unit"
            continue
        if c.cls == "price" and re.match(r"^\s*/\s*(?:adet|tane)\s*\)", after) \
                and "(" in before:
            c.cls, c.role, c.strong, c.reason = "cond", "unit", True, "unit"
            continue
        # Parantez içi birim etiketi: "36 adet askı 274 TL (7,6 TL adet)".
        # Parantezden ÖNCE gelen tutar toplamdır; parantez İÇİNDEKİ ve hemen
        # "adet/tane/birim" ile biten tutar BİRİM fiyatıdır. İkisi eşit güçte
        # olduğu için toplam "belirsiz" sayılıp üst satır "❓" kalıyordu.
        # Yalnız bu dar kalıp ele alınır: parantezsiz "274 TL 7,6 TL" yazımı
        # ve parantez içindeki öteki tutarlar etkilenmez.
        if c.cls == "price" and "(" in before and re.fullmatch(
            r"\s*(?:adet|tane|birim)\s*[).,]*\s*[*_~`]*\s*", after
        ):
            c.cls, c.role, c.strong, c.reason = "cond", "unit", True, "unit"
            continue
        if c.cls == "price" and re.match(r"^(?:ye|ya|e|a)\s+düş\w*", after):
            c.role, c.strong, c.reason = "discounted", True, "discounted"
            continue
        if c.cls == "price" and re.fullmatch(r"\s*[🏷💰💵💸💲]\ufe0f?\s*", line[:c.start]):
            c.strong = True
        if _relate_handle_condition_and_sepet(c, before, after, line):
            pass
        elif _relate_handle_coupon_threshold(c, before, after, line, lines, clause, candidates):
            pass
        elif _relate_handle_threshold_words(c, before, after, line, candidates):
            pass
        elif _relate_handle_campaign_and_unit(c, before, after):
            pass
        elif _relate_handle_fallback_slash(c, before, after):
            pass
        c.reason = c.role
    _relate_refine_roles(candidates, lines)



def ambiguous_campaign_line(line: str) -> bool:
    """Aynı satırda kampanya tutarı ile GÜÇLÜ işaretsiz (etiketsiz) başka tutar varsa ``True``.

    "1 TL 2. ürün 49,90 TL" ve "49,90 TL 2. ürün 1 TL" yapısal olarak aynıdır; hangisinin
    ürün fiyatı olduğu metinden kesin çıkmaz. Güçlü işaretli tutar ("🏷 49,90 TL",
    "Fiyat: …") güvenilir kabul edilir ve belirsizlik sayılmaz.
    """
    cands = find_candidates(line)
    campaigns = [c for c in cands if c.cls == "campaign"]
    if not campaigns:
        return False
    if any(c.role in {"multi_unit", "unit"} for c in cands):
        # "2 adet alımda 256 TL" gibi açık çoklu alım/birim bağlamı tutarı teklifi zaten
        # tanımlar; mevcut çözümleme bu satırda belirsizlik üretmez.
        return False
    plain = [c for c in cands if c.cls == "price"]
    # Güçlü işaret (🏷, "Fiyat:") yalnızca kampanya tutarından ÖNCE gelen tutara aittir;
    # sonradan gelen tutarın işareti kampanyaya ait olabilir.
    trusted = [c for c in plain if c.strong and not any(k.start < c.start for k in campaigns)]
    return bool(plain) and not trusted


_EXPLICIT_PRICE_ROLES = {
    "multi_unit", "unit", "discounted", "product_coupon", "basket_coupon",
    "condition_price", "member_price",
}


def campaign_plain_ambiguous(cands: Sequence[Candidate]) -> bool:
    """Mesajda kampanya tutarı + etiketsiz ürün tutarı var, etiketli fiyat ve açık bağlam yok.

    Etiketli (güçlü işaretli) fiyat varsa ``🏷 49,90 TL`` gibi gerçek fiyat korunur.
    Çoklu alım / nihai fiyat bağlamı (``2 adet alımda 256 TL``) varsa mevcut çözümleme
    geçerlidir. Kampanya tutarı yoksa bu kural hiç devreye girmez.
    """
    if not any(c.cls == "campaign" for c in cands):
        return False
    if any(c.role in _EXPLICIT_PRICE_ROLES for c in cands):
        return False
    if any(c.cls == "price" and c.strong for c in cands):
        return False
    return any(c.cls == "price" for c in cands)


def has_campaign_marker(text: str) -> bool:
    """Mesajda kampanya koşulu izi var mı (``2. ürün:`` satırı ya da kampanya tutarı)?"""
    if any(_CAMPAIGN_BEFORE_RE.search(norm(line)) for line in (text or "").split("\n")):
        return True
    return any(c.cls == "campaign" for c in find_candidates(text))


_PRODUCT_HEADER_RE = re.compile(r"(?<!\w)\d+\s*\.\s*ürün\s*[:：]", re.IGNORECASE)
_FEATURED_PRODUCT_RE = re.compile(r"\b(?:öne\s+çıkan|önerilen|seçili|ana)\s+ürün\b\s*[:：-]", re.IGNORECASE)
_EMOJI_NUMBER_RE = re.compile(r"[1-5]️⃣")
_LIST_MARKER_RE = re.compile(r"(?m)^[ \t]*(\d{1,2})[ \t]*[)\-–.][ \t]+(?=\S)")


def _numbered_product_blocks(text: str) -> list[tuple[int, str]]:
    """Explicit ``1. ürün:`` labels delimit products; ordinary campaign text does not."""
    matches = list(_PRODUCT_HEADER_RE.finditer(text or ""))
    if len(matches) >= 2:
        return [(match.start(), (text or "")[match.start():matches[i + 1].start() if i + 1 < len(matches) else len(text)])
                for i, match in enumerate(matches)]
    # Emoji-numbered dual offers: \"1️⃣ …  💰 1580 TL\"  \"2️⃣ … 💰 1821 TL\"
    emoji_matches = list(_EMOJI_NUMBER_RE.finditer(text or ""))
    if len(emoji_matches) >= 2:
        raw_blocks = [(m.start(), (text or "")[m.start():emoji_matches[i + 1].start() if i + 1 < len(emoji_matches) else len(text)])
                for i, m in enumerate(emoji_matches)]
        # Strip the leading emoji number ("1️⃣") so title does not retain a stray "1"
        return [(s, _EMOJI_NUMBER_RE.sub("", b, count=1).lstrip()) for s, b in raw_blocks]
    # Düz numaralı liste: "1) Ürün … 1.499 TL" / "2) Ürün … 3.999 TL". Numaralar 1'den ardışık gitmeli ve en az
    # iki blokta TL fiyatı olmalı (adım listeleri "1. Uygulamayı aç" ürün listesi sayılmaz).
    list_matches = list(_LIST_MARKER_RE.finditer(text or ""))
    if len(list_matches) >= 2 and [int(m.group(1)) for m in list_matches[:2]] == [1, 2]:
        raw = [(m.start(), (text or "")[m.end():list_matches[i + 1].start() if i + 1 < len(list_matches) else len(text)])
               for i, m in enumerate(list_matches)]
        if sum(1 for _, block in raw if PRICE_RE.search(block)) >= 2:
            return [(start, block.lstrip()) for start, block in raw]
    return []


def _selected_product_block(text: str, strike: Sequence[tuple[int, int]] = ()) -> tuple[str, list[tuple[int, str]]] | None:
    """Select one explicitly featured or uniquely priced product block, never cross-pair."""
    blocks = _numbered_product_blocks(text)
    if not blocks:
        return None
    priced: list[tuple[int, str, PriceInfo]] = []
    for start, block in blocks:
        local_strike = [(max(0, a - start), min(len(block), b - start))
                        for a, b in strike if a < start + len(block) and b > start]
        info = extract_price(block, local_strike)
        if info.value is not None and info.confidence in {"high", "medium"}:
            priced.append((start, block, info))
    featured = [(start, block, info) for start, block, info in priced
                if _FEATURED_PRODUCT_RE.search(block)]
    if len(featured) == 1:
        return featured[0][1], blocks
    if len(featured) > 1 or len(priced) != 1:
        return "", blocks
    return priced[0][1], blocks


def _extract_handle_selected_block(text: str, strike: Sequence[tuple[int, int]]) -> PriceInfo | None:
    """Numaralı ürün bloklarından tekil/öncelikli bloğu seç; belirsizse none döndür."""
    selected = _selected_product_block(text or "", strike)
    if selected is None:
        return None
    block, _ = selected
    if not block:
        return PriceInfo(None, "", "none", "birden fazla ürün bloğu: seçim belirsiz")
    start = (text or "").find(block)
    local_strike = [(max(0, a - start), min(len(block), b - start))
                    for a, b in strike if a < start + len(block) and b > start]
    return extract_price(block, local_strike)


def _extract_handle_ambiguous_lines(text: str, strike: Sequence[tuple[int, int]]) -> PriceInfo | None:
    """Kampanya ile aynı satırda etiketsiz tutar varsa satırı maskele ve tekrar dene."""
    lines = (text or "").split("\n")
    unsure = {index for index, line in enumerate(lines) if ambiguous_campaign_line(line)}
    if not unsure:
        return None
    masked = "\n".join(" " * len(line) if index in unsure else line
                       for index, line in enumerate(lines))
    info = extract_price(masked, strike)
    if info.value is None:
        return PriceInfo(None, "", "none", "kampanya ile aynı satırda etiketsiz tutar: belirsiz")
    return info


def _heading_price_pool(cands: Sequence[Candidate], text: str) -> list[Candidate] | None:
    """Başlık bloğunda fiyat varsa yalnız o ürünün tutarlarını döndür.

    Kaynak şablonu üstte bir ürünü, altında BAŞKA ürünleri listeleyebiliyor
    (``⚡ Asus Vivabook …`` → ``Prime Üyelere Özel 24.999TL`` → ``🔻Rampage
    Oyuncu Koltuğu … 6.881TL``). Havuzdaki en güçlü indirimli tutar bu durumda
    başlıktaki ürünün fiyatı değildir; başlık ile fiyat çelişir.

    Kural yalnız şu dar durumda devreye girer: ilk üç satırda BİRDEN FAZLA ürün
    bloğu var (fiyatlı satır sayısı ≥ 2) ve bu satırlardan birinde ürün bloğunda
    fiyat var. O zaman dönen havuz başlık bloğunun kendi tutarlarıdır. Tek ürünlü
    gönderiler bu kurala hiç girmez; davranışları değişmez.
    """
    lines = (text or "").split("\n")
    # Yalnız ``… TL`` taşıyan ÜRÜN satırları sayılır; "Fiyat: 519 TL / … 419 TL"
    # gibi tek ürünün fiyat bloğu bu sayıma girmez (tek ürünlü gönderi).
    product_lines = [
        index for index, line in enumerate(lines[:6])
        if PRICE_RE.search(line) and not re.search(r"fiyat\w*\s*[:=]", norm(line))
    ]
    if len(product_lines) < 2:
        return None
    leading = product_lines
    # Başlık bloğunun fiyat satırı ÇIPLAK tutar olmamalı: "Pamuk Havlu\n100 TL\
    # Cam Bardak\n200 TL" gibi eş yapılı listelerde hangi ürünün fiyatı olduğu
    # metinden çıkmaz ve belirsiz kalmalıdır. Ayırt edici işaret, fiyatın
    # yanında nitelik taşıyan sözcük bulunmasıdır ("Prime Üyelere Özel 24.999TL").
    if _BARE_AMOUNT_LINE_RE.fullmatch(lines[leading[0]].strip()):
        return None
    # Yalnız FİYAT sınıfındaki tutarlar. Eski/geçmiş fiyat ("Piyasası 27.897TL")
    # da aynı satırda durur; havuza girerse iki farklı değer görülüp sonuç
    # "belirsiz" sayılır ve doğru fiyat (24.999) `low` güvene düşüp üst satıra
    # hiç taşınmazdı. Eski fiyat zaten fiyat değildir; dışarıda bırakılır.
    local = [c for c in cands if c.line <= leading[0] and c.cls == "price"]
    if not local:
        return None
    # Fiyatın önündeki satırlar ürün adı taşımalı: kupon/duyuru başlığında
    # havuz değiştirmek gerekmiyor (o durumda zaten kupon yolu var).
    heading = " ".join(lines[: leading[0]]).strip()
    if not heading or is_generic_title(heading) or _META_WORDS_RE.search(norm(heading)):
        return None
    return local


def _extract_build_pools(cands: list[Candidate]) -> tuple[list[Candidate], list[Candidate], list[Candidate], list[Candidate]]:
    """Adayları nihai/birim havuzlarına ayır; pool öncelik sırasını koru."""
    finals = [c for c in cands if c.role in {"discounted", "product_coupon", "basket_coupon", "condition_price", "member_price"}]
    normal = [c for c in cands if c.cls == "price" and c not in finals]
    units = [c for c in cands if c.role in {"multi_unit", "unit"}]
    pool = finals or [c for c in normal if c.strong] or normal
    return finals, normal, units, pool


def _extract_select_best(pool: list[Candidate], units: list[Candidate]) -> tuple[Candidate, bool]:
    """Havuz ve birim adayları arasından en iyi fiyatı ve belirsizlik bayrağını seç."""
    coded_prices = [candidate for candidate in pool if candidate.reason == "code_discounted"]
    if len(coded_prices) == 1:
        return coded_prices[0], False
    values = {c.value for c in pool}
    best = pool[0] if pool else units[0]
    ambiguous = len(values) > 1 or (not pool and bool(units) and not best.strong)
    # Çoklu alım ("2 al 1 öde ile …", "3 Al 2 Öde İle: …") tutarı ayrı satırda
    # ise ancak "tanesi/adedi" gibi açık BİRİM işareti taşıyorsa toplamı
    # gölgeleyebilir: "519 TL" + "(2 Adet Alımda) 1 adet 369 TL" → 369.
    # Etiketsiz çoklu alım tutarı ("🎁 3 Al 2 Öde İle: 78.79 TL") başka bir
    # ürüne/kampanya duyurusuna da ait olabilir; "💰 Fiyat: 118.19 TL" gibi
    # etiketli fiyatı gölgelemez. AYNI satırdaki toplam ise bağlam kesindir
    # ("Fiyat: 189 TL / 2 al 1 öde ile 94 TL" → 94; mevcut davranış).
    # "tanesi 137 TL" gibi BİRİM dökümü ürünün kendi parçasıdır; ayrı satırda
    # da geçerlidir (mevcut davranış korunur).
    # BELİRSİZLİĞİ DOĞRULAYAN BİRİM: havuzda birden çok farklı tutar var ama
    # bu tutarlardan biri, açık birim işareti taşıyan (``tanesi 294 TL``) güçlü
    # bir adayla AYNIYSA belirsizlik yoktur: birim fiyatı hangi tutarın ürün
    # fiyatı olduğunu söyler (``🎯 344 TL / TADINDA100 koduyla 2 adet alımda
    # tanesi 294 TL`` → 294). Yalnız TEK böyle aday varsa uygulanır.
    if ambiguous and len(values) > 1:
        confirming = [c for c in units if c.strong and c.value in values]
        if len(confirming) == 1:
            best, ambiguous = confirming[0], False
    pool_lines = {c.line for c in pool}
    for c in units:
        if c.role == "multi_unit" and c.value < best.value \
                and (c.line in pool_lines or c.strong):
            best = c
        elif c.role == "unit" and c.value < best.value and c.line not in pool_lines:
            best = c
    return best, ambiguous


def _price_info_from_pool(pool: list[Candidate], units: list[Candidate]) -> PriceInfo | None:
    """Havuzdan nihai ``PriceInfo`` üret (güven ve gerekçe dahil)."""
    if not pool and not units:
        return None
    best, ambiguous = _extract_select_best(pool, units)
    confidence = "low" if ambiguous else "medium" if best.cls == "cond" or not best.strong else "high"
    reason = "discounted" if best.reason == "code_discounted" else best.reason
    return PriceInfo(best.value, best.shown, confidence, reason)


def _extract_fallback_price(cands: list[Candidate], text: str) -> PriceInfo | None:
    """Koşullu/eski/ücretsiz/kampanya fallback zincirini uygula."""
    conds = [c for c in cands if c.cls == "cond"]
    if conds:
        best = conds[0]
        return PriceInfo(best.value, best.shown, "low", best.reason)
    if not cands:
        for line in (text or "").split("\n"):
            if _FREE_RE.search(line) and not _FREE_BLOCK_RE.search(line):
                return PriceInfo(0.0, "ücretsiz", "medium", "ücretsiz/bedava")
        return PriceInfo(None, "", "none", "fiyat yok")
    fallback = [c for c in cands if c.cls in {"history", "old"}]
    if fallback:
        best = min(fallback, key=lambda c: (c.value, c.line, c.start))
        return PriceInfo(best.value, best.shown, "low", "yalnız eski/geçmiş fiyat")
    if any(c.cls == "campaign" for c in cands):
        return PriceInfo(None, "", "none", "yalnız kampanya koşulu tutarı")
    return PriceInfo(None, "", "none", "yalnız kupon/indirim/taksit tutarı")


def extract_price(text: str, strike: Sequence[tuple[int, int]] = ()) -> PriceInfo:
    """Mesajdaki ürün fiyatını seç. ``confidence`` 'low' ise filtre kullanmaz."""
    info = _extract_handle_selected_block(text, strike)
    if info is not None:
        return info
    info = _extract_handle_ambiguous_lines(text, strike)
    if info is not None:
        return info
    cands = find_candidates(text, strike)
    if campaign_plain_ambiguous(cands):
        return PriceInfo(None, "", "none", "kampanya tutarı ile etiketsiz tutar: belirsiz")
    heading_pool = _heading_price_pool(cands, text)
    if heading_pool is not None:
        info = _price_info_from_pool(heading_pool, [])
        if info is not None:
            return info
    finals, normal, units, pool = _extract_build_pools(cands)
    if pool or units:
        return _price_info_from_pool(pool, units)
    fallback = _extract_fallback_price(cands, text)
    if fallback is not None:
        return fallback
    return PriceInfo(None, "", "none", "fiyat yok")

def price_info_matches(info: PriceInfo, threshold: float | None) -> bool:
    """Return whether an already extracted real price meets an inclusive limit.

    Keeping the comparison separate lets several independent thresholds share
    one ``extract_price`` pass while guaranteeing the same confidence and
    boundary semantics as ``price_matches``.
    """
    if threshold is None or info.value is None or info.confidence not in {"high", "medium"}:
        return False
    return info.value <= threshold + 1e-9


def price_matches(text: str, threshold: float | None,
                  strike: Sequence[tuple[int, int]] = ()) -> tuple[bool, PriceInfo]:
    """Fiyat ≤ eşik ise (güvenilir tespitle) True."""
    info = extract_price(text, strike)
    return price_info_matches(info, threshold), info


# --------------------------------------------------------------------------
# Başlık
# --------------------------------------------------------------------------

_URL_RE = re.compile(r"(?:https?://|www\.|t\.me/)\S+", re.IGNORECASE)
_MENTION_RE = re.compile(r"(?<!\w)[@#][\w.]+")
_SYMBOL_RE = re.compile(
    "[\U0001F000-\U0001FFFF\u2600-\u27BF\u2B00-\u2BFF\u2190-\u21FF\u25A0-\u25FF"
    "\u2300-\u23FF\ufe0f\u200d\u20e3\u2000-\u200b\u2028-\u202f]"
)
# ``%20-22``, ``%10-12``: yağ oranı gibi ARALIK yüzdeleri tek bir yüzde değildir.
# Eski kalıp yalnız ``%20``i yutup aralığın kuyruğunu (``-22``) üründe bırakıyordu
# (``Kakao Tozu S 20-22``); aralığın tamamı tek eşleşme sayılır. Ayrıca rakamla
# BİTİŞİK yüzde (``Streci%100``) yüzde değil ürün sözünün parçasıdır: ``Streci%100``
# → ``Streci`` kırpması ``StreciPolietilen`` ile eşleşmeyi bozuyordu (koroplast_strec).
# Sondaki yüzde biçimi (``9 %``) yalnız arada BOŞLUK varken eşleşir: rakama bitişik
# ``%`` önceki kalıba girer, böylece ``S9 %20-22`` satırındaki model kodu (``S9``)
# yüzde sanılıp ürün adından düşmez (altınmarka vakası).
_PERCENT_RE = re.compile(
    r"(?<!\w)%\s*\d+(?:[.,]\d+)?(?:\s*[-–]\s*\d+(?:[.,]\d+)?)?"
    r"|\d+(?:[.,]\d+)?\s+%"
)
_LABEL_PREFIX_RE = re.compile(r"^\s*(?:ürün adı|ürün ismi|ürün|başlık|model|isim)\s*[:\-–]\s*", re.IGNORECASE)
_LEAD_TRIM_RE = re.compile(r"^[\s|:;,\-–—•·>»*_~=/\\.!?]+")
_TRAIL_TRIM_RE = re.compile(r"[\s|:;,\-–—•·>»*_~=/\\!?]+$")
_META_LABEL_RE = re.compile(r"^\s*([^\W\d_][^\d:]{0,18}?)\s*:\s*\S")
_TITLE_LABELS = frozenset({"ürün", "ürün adı", "ürün ismi", "başlık", "model", "isim"})
_META_WORDS_RE = re.compile(
    r"kupon|\bkod\b|kodu|taksit|kargo|satıcı|satici|stok|geçerli|gecerli|tarihine kadar|"
    r"fiyat geçmişi|fiyat gecmisi|en düşük|en dusuk|ortalama|yorum|(?<!\w)puan|değerlendirme|"
    r"(?<![\w-])link(?![\w-])|tıkla|tikla|sepette|iade|teslimat|ilk \d+|adet ile sınırlı|ödeme|odeme|mağaza|magaza|medyan|gerçek fırsat|gercek firsat|taraf satıcı|taraf satici|fiyat\w*\s*:|fark\s*:|son fiyat|kontrol edin|tanesi|uygula\w*|yerine|(?:adet|birim|tane)\s*(?:baş[ıi]|fiyat[ıi])",
    re.IGNORECASE,
)

DEAL_WORDS = frozenset(
    "fırsat firsat fırsatı firsati indirim indirimli indirimde kampanya kampanyası efsane süper super "
    "flaş flas şok sok son dakika ucuz yeni düştü dustu düşüş dusus fiyat fiyatı fiyati hata hatalı "
    "hatali yanlış yanlis kaçmaz kacmaz kaçırma kacirma kupon kod kodu stok stokta sınırlı sinirli "
    "bedava ücretsiz ucretsiz müthiş muthis harika inanılmaz inanilmaz muhteşem muhtesem dev bomba "
    "patladı patladi rekor tarihi en düşük dusuk taksit kargo hemen acele alın alin al kaçırmayın "
    "kacirmayin bugün bugun şimdi simdi sadece yalnızca yalnizca tl try ₺ ve ile bu da de den "
    "dan ye ya için icin sepette sepet link tıkla tikla incele git gör gor "
    "ilk adet geçerli gecerli kadar fiyatına fiyatina fiyatıyla fiyatiyla indi düşürdü dusurdu "
    "uyarı uyari dikkat önemli onemli duyuru haber güncel guncel yenilendi 3p alımda alimda tanıtım tanitim alalım alalim "
    "işbirliği isbirligi reklam medyanın medyanin "
    # Yalnız eylem/CTA sözcüklerinden oluşan satır ürün adı değildir:
    # "🛒 FIRSATI YAKALA", "YAKALA", "HEMEN AL". (Kaynak şablonu üst satıra
    # adı yazmayıp yalnız CTA bıraktığında üst başlık "YAKALA" oluyordu.)
    "yakala yakalayın yakalayin hemen koş kos tıkla tikla tıklayın tiklayin "
    "kaçırma kacirma alalım alalim".split()
)
STORES = frozenset(
    "amazon hepsiburada trendyol n11 mediamarkt teknosa vatan çiçeksepeti ciceksepeti a101 bim şok "
    "migros carrefour decathlon ikea koçtaş koctas lcw defacto boyner morhipo getir yemeksepeti "
    "steam epic gamivo ebay aliexpress temu pazarama ptt avm itopya incehesap gittigidiyor "
    "sahibinden dolap kitapyurdu d&r idefix".split()
)
_STORE_PATTERN = "|".join(re.escape(store) for store in sorted(STORES, key=len, reverse=True))
_STORE_FROM_PREFIX_RE = re.compile(
    rf"^\s*(?:{_STORE_PATTERN})['’](?:den|dan|ten|tan)\s+",
    re.IGNORECASE,
)
_STORE_LOCATIVE_PREFIX_RE = re.compile(
    rf"^(?:{_STORE_PATTERN})['’](?:de|da|te|ta)\b",
    re.IGNORECASE,
)


_STORE_NAME_AT_START_RE = re.compile(rf"^(?:{_STORE_PATTERN})\b", re.IGNORECASE)
_LOCATIVE_TAIL_RE = re.compile(r"(?:['’]\s?(?:de|da|te|ta)|\b(?:de|da|te|ta))\b\s*$", re.IGNORECASE)


def _is_bare_store_mention(plain: str) -> bool:
    """Satır yalnız ``<mağaza> … 'te/de`` kabuğu mu (ürün adı taşımıyor mu)?

    Araya giren en çok iki sözcük mağazayı niteliyor sayılır (``Migros Sanal
    Market'te``); ondan fazlası ya da sayı içeren satır ürün anlatımıdır ve
    başlık olabilir.
    """
    # Konum eki sonda da olabilir: ``Migros Sanal Market'te``. Satırın tamamı
    # mağaza adıyla başlar ve KONUM EKİYLE biter; arada yalnız mağazayı
    # niteleyen en çok iki sözcük bulunur ("Sanal Market"). Ek yoksa
    # (``Amazon Alışverişlerinizde``) satır mağaza mention'ı sayılmaz.
    match = _STORE_NAME_AT_START_RE.match(plain)
    if not match:
        return False
    rest = plain[match.end():].strip(" :,.-")
    tail = _LOCATIVE_TAIL_RE.search(rest)
    if not tail:
        return False
    middle = rest[: tail.start()].strip(" :,.-")
    return len(middle.split()) <= 2 and not re.search(r"\d", middle)


def strip_store_prefix(text: str) -> str:
    """Yalnız ``n11'den Ürün`` gibi kaynak önekini kaldır; ``N11’de`` korunur."""
    return _STORE_FROM_PREFIX_RE.sub("", text or "", count=1)


_UNIT_RE = re.compile(
    r"\b\d+(?:[.,]\d+)?\s?(?:gb|tb|mb|mah|w|kw|inç|inch|in|cm|mm|ml|lt|l|kg|gr|g|adet|'?li|'?lı|"
    r"'?lu|'?lü|hz|mp|ghz|rpm|bar|litre|metre|m|watt|volt|v|mbps|ssd|ram)\b|\d+\"",
    re.IGNORECASE,
)
_PRICE_LEAD_RE = re.compile(r"^\s*[\U0001F4B0\U0001F3F7\U0001F4B8\U0001F3AF\U0001F53B\U0001F4B3\u2705]")   # 💰 🏷 💸 🎯 🔻 💳 ✅ → fiyat satırı
# "kupon kodu KASIM150", "KASIM150 kodu ile", "KOD200 koduyla" → kupon kodu.
# Yalnız kod/kupon sözcüğüne komşu büyük-harf kodları yakalar; ürünün model
# kodu (RTX 5050, NH.QZ7EY.001) bu bağlamda geçmediği için etkilenmez.
_COUPON_CODE_CONTEXT_RE = re.compile(
    r"\b(?:[a-z0-9]{4,}\s+(?:koduyla|kodla|kodu\s+ile|kuponuyla|kuponla|kodunu\s+uygula\w*)"
    r"|(?:kupon\s+|indirim\s+|kampanya\s+)?kod\w*\s+[a-z0-9]{4,}"
    # "kodu ile 453 TL" → kod sözcüğünden sonraki EŞİK/discount cümlesi ürün
    # adı değildir; bu satır gerçek ürün satırını geçmemeli.
    r"|\bkod\w*\s+(?:ile|ile\s+gelen)\b)\b",
    re.IGNORECASE,
)
# "600 TL Üzerine 150 TL İndirim", "2000 TL ve üzeri alışverişlerde 100 TL":
# iki tutar + eşik sözcüğü + indirim → kampanya koşulu cümlesi.
_CAMPAIGN_CONDITION_LINE_RE = re.compile(
    r"\b(?:üzerine|uzerine|üstüne|ustune|ve\s+üzeri|ve\s+uzeri)\b.*\bindirim\w*\b",
    re.IGNORECASE,
)
_PRODUCT_EMOJI_RE = re.compile(r"^\s*[\U0001F6CD\U0001F6D2\U0001F4E6\U0001F48E]")   # 🛍 🛒 📦 💎 → ürün satırı
_MODEL_RE = re.compile(r"\b(?=[A-Za-z0-9\-/]*[A-Za-z])(?=[A-Za-z0-9\-/]*\d)[A-Za-z0-9\-/]{3,}\b")
_CATALOG_CONNECTION_RE = re.compile(r"\bUSB-[A-Z0-9]+\b", re.IGNORECASE)


def _remove_noise(line: str) -> str:
    line = _URL_RE.sub(" ", line)
    line = _MENTION_RE.sub(" ", line)
    line = _SYMBOL_RE.sub(" ", line)

    def keep_product_percentage(match: re.Match[str]) -> str:
        suffix = norm(line[match.end():])
        # Leading composition/feature percentages (e.g. "%0 Yağlı Yoğurt") are
        # part of a product name; discount/statistic percentages remain noise.
        composition = bool(re.fullmatch(r"%\s*(?:0|100)", match.group())
                           and re.match(r"\s*(?:yer\s+f[ıi]st[ıi]ğ[ıi]|kakao|pamuk|doğal)\b", suffix))
        # Yağ oranı gibi ARALIK yüzdesi ("%10-12 Yağ") ürünün özelliğidir; kaynakta
        # aralık işareti çoğu zaman düşer ("Natürel -12 Yağ"). Yalnız sayı taşıyan
        # bu tür bir ölçü sözü indirimi/istatistiği değil ürünü niteler.
        if re.search(r"\b(?:yağ|yag|yağlı|yagli|kakao|pamuk|polyester|polietilen|poliüretan)\b", suffix) \
                and not re.search(r"indirim|altında|fark|tasarruf", suffix):
            return match.group()
        if (not line[:match.start()].strip() or composition) and re.search(r"[^\W\d_]", suffix) \
                and not re.search(r"indirim|altında|fark|tasarruf", suffix):
            return match.group()
        return " "

    line = _PERCENT_RE.sub(keep_product_percentage, line)
    line = _LABEL_PREFIX_RE.sub("", line)
    return " ".join(line.split())


_TAG_RE = re.compile(r"^\s*[\[(]\s*([^\])\n]{1,25}?)\s*[\])]\s*")


def _strip_tags(text: str) -> str:
    """Baştaki "[Amazon]" / "(Kupon)" gibi etiketleri sil (içi yalnız fırsat/mağaza sözcüğüyse)."""
    while True:
        match = _TAG_RE.match(text)
        if not match:
            return text
        words = [norm(w) for w in _TOKEN_RE.findall(match.group(1))]
        if words and all(w in DEAL_WORDS or w in STORES for w in words):
            text = text[match.end():]
        else:
            return text


_EDGE_JUNK = "!?.,:;|-–—•/ "


def _strip_edge_price(line: str) -> str:
    """Satırın en başındaki/sonundaki fiyatı sil; ortadaki (ör. kupon "1.000/300TL") kalsın."""
    text = line.rstrip()
    matches = list(PRICE_RE.finditer(text))
    if matches:
        last = matches[-1]
        if last.end() >= len(text.rstrip(_EDGE_JUNK)) and not text[:last.start()].rstrip().endswith("/"):
            text = text[:last.start()]
    matches = list(PRICE_RE.finditer(text))
    if matches:
        first = matches[0]
        if first.start() <= len(text) - len(text.lstrip(_EDGE_JUNK)):
            text = text[first.end():]
    return text.strip()


def _trim_edges(line: str) -> str:
    """Baş/sondaki fırsat sözcüklerini, kenar fiyatını ve ayraçları temizle (ürün adı ortada kalır)."""
    line = _STOCK_LEAD_RE.sub("", strip_store_prefix(_strip_tags(line)))

    def bare(word: str) -> str:
        return norm(re.sub(r"^[^\w]+|[^\w]+$", "", word))

    words = line.split()
    changed = True
    while changed and words:
        changed = False
        current = " ".join(words)
        stripped = _strip_edge_price(current)          # önce kenar fiyatı ("… 5.399 TL"), sonra sözcükler
        if stripped != current:
            words, changed = stripped.split(), True
            continue
        preserve_descriptor = bare(words[0]) in {"yeni", "super", "ilk"} and len(words) >= 3
        if (bare(words[0]) in DEAL_WORDS and not preserve_descriptor) or not bare(words[0]):
            words.pop(0)
            changed = True
        elif bare(words[-1]) in DEAL_WORDS or bare(words[-1]) in STORES or not bare(words[-1]):
            words.pop()
            changed = True
    line = " ".join(words)
    line = _LEAD_TRIM_RE.sub("", line)
    line = _TRAIL_TRIM_RE.sub("", line)
    return line.strip()


def _segments(line: str) -> list[str]:
    parts = re.split(r"\s[|•·]\s|\s[–—]\s", line)
    return [part for part in parts if part.strip()]


_GENERIC_TITLE_RE = re.compile(
    r"^(?:yoğun\s+ilgi\s+görüyor\s*$|durum\s*:|(?:yeni\s+)?depo\s+ürünü|(?:yeni\s+)?depo\s+urunu|yorum\s*:|takip\s+kuponu\b|kampanya(?:lar)?\s*(?::|\d)|(?:\d+\s*g(?:ün)?\s+)?medyan\b|"
    # Kaynak şablonlarının sabit CTA/uyarı cümlesi ürün adı değildir:
    # "🚀 Fiyat her an değişebilir, kaçırma!" satırı, gerçek ürün adından
    # (uzun olduğu için uzunluk cezası alan) daha yüksek puan alıp başlık
    # olabiliyordu. Yalnız bu kalıplar; içinde ürün/marka geçen satır değil.
    r"(?:fiyat\s+)?her\s+an\s+değişebilir|fiyat\s+her\s+an\s+değişebilir|"
    r"(?:fiyat\s+)?değişebilir\s*,?\s*kaçırma|kaçırma\s*!?\s*$|"
    r"(?:anlık|anlik) indirim|bildirimlerinizi|\d+\s+adet kaldı|"
    r"ürün\s+altından\s+(?:aktif|etkinleştir)\w*|"
    r"(?:sepete\s+)?\d+\s+adet(?:\s+sepete)?\s+ekle\w*|"
    r"(?:başlangıç|baslangic|bitiş|bitis|tarih)\s*:|"
    r"(?:amazon|n11|trendyol|hepsiburada)\s+indirim kuponu\s*$|"
    r"sohbet\s+(?:grubumuz|kanalımız)(?:\s+(?:için|icin))?\s*$|"
    # ÜRÜN ADI OLMAYAN TANITIM CÜMLELERİ (5. parti):
    #   "Uygun fiyatlı oyuncu kulaklığı" — kategori anlatımı, ürün değil;
    #     gerçek ad alıntıda ("✅Gamepower Fujin …").
    #   "Parfüm fiyatları çok iyi, kod hızlı tükenir" — teaser cümlesi.
    #   "Enes ÖZEN GERÇEK İNDİRİMLER" — kanal imzası.
    #   "Mavi Sepette %30'a Varan İndirim" — kampanya başlığı (kupon kodu satırı).
    # Hepsi DAR: satırın tamamı bu kalıba uymalı, içinde marka/model geçen
    # satır ("Uygun fiyatlı Fujin kulaklık") buraya girmez.
    r"mesajı(?:\s+(?:gör|gor|beğen|begen)\w*)?(?:\s+\d+)?\s*$|"
    # Bildirimin kendi "👉 Ürün Linki 👈" satırı ("Mesajı Gör" gibi) ürün adı değildir:
    # açılış taraması eski bildirimleri okurken bu satırdan tekrar anahtarı kurmamalı.
    r"ürün\s+linki(?:\s+\d+)?\s*$|"
    r"(?:bu\s+)?(?:fiyat\s+)?uzun\s+sürmez|stoklar\s+tükenmeden|aşağıdaki\s+butona|"
    # "Kaçırılmayacak fırsat!" gibi CTA cümlesi ürün adı değildir; başlık
    # seçicisi bunu kırpıp "Kaçırılmayacak" diye çöp başlık üretiyordu.
    r"kaçırılmayacak(?:\s+fırsat)?\s*!?\s*$|kacirilmayacak(?:\s+firsat)?\s*!?\s*$|"
    # Kupon/kod başlığı ürün adı değildir: "indirimi USPA500 koduyla",
    # "Sepet indirimi ➕ USPA500 koduyla". Kalıp satırın BAŞINDAN başlar;
    # "Polar Hırka … koduyla" gibi ürün cümleleri buraya girmez.
    r"(?:sepette?\s+)?(?:indirim\w*(?:\s*[\u2795+])?\s+)?(?:[\u2795+]\s*)?[a-z0-9][a-z0-9_-]*\s+"
    r"(?:koduyla|kodla|kodu\s+ile|kuponuyla|kuponla|kodunu\s+uygula\w*)"
    r"(?:\s+(?:fiyat\w*\s*)?(?:\d[\d.,]*\s*(?:tl|₺|try)|₺\s*\d[\d.,]*))?\s*$|.*kodunu\s+uygula\w*\s*$)",
    re.IGNORECASE,
)
_CONDITION_WORDS = frozenset(
    "tekli alımda alimda alımı alimi alım alim adet tane al alana birine ine "
    "ikincisi ikinci ürün urun ile ve tek fiyatına fiyatina geliyor civarına civarina".split()
)


# Varyant/renk seçimi NOTU ürün adı değildir: "✅ Siyah Renk seçeneği var",
# "Renk seçenekleri mevcut". Kaynaklar bu satırı ürün adının altına ayrıca
# yazıyor; ✅ bonusu (+4) yüzünden gerçek adı geçip üst başlık "Siyah Renk
# seçeneği var" oluyordu (kullanıcı bildirimi, Rampage).
#
# KURAL DAR: not, satırın TAMAMI olmalı. Eski kalıp sözcük grubunu satırın
# HERHANGİ bir yerinde arıyordu; gerçek ürün adının SONUNDAKİ parantez eki
# ("… Polar Hırka(Renkler Mevcut)") satırı "varyant notu" yapıp ürün adını
# `is_generic_title` ile öldürüyordu — U.S. Polo hırkası üst başlık yerine
# "₺519 — indirimi USPA500 koduyla" seçiliyordu (kullanıcı bildirimi).
# Not her zaman tek başına, kısa bir satırdır (≤6 söz); çentik/emoji serbest.
# ÜRÜN ADI OLMAYAN TANITIM CÜMLELERİ (5. parti). Hepsi SATIRIN TAMAMINI
# kapsar; içinde marka/model geçen satır ("Uygun fiyatlı Fujin kulaklık")
# buraya girmez — o yüzden ayrı bir ``fullmatch`` kalıbı.
#   "Uygun fiyatlı oyuncu kulaklığı" — kategori anlatımı; gerçek ad alıntıda
#     ("✅Gamepower Fujin …") ve tavanda kesilmiyor, yani kaybedilmiyor.
#   "Parfüm fiyatları çok iyi, kod hızlı tükenir" — teaser cümlesi.
#   "Enes ÖZEN GERÇEK İNDİRİMLER" — kanal imzası.
_PROMO_LINE_RE = re.compile(
    r"(?:uygun\s+fiyatli?\s+(?:(?:oyuncu|oyun|ev|mutfak|bebek|kişisel|kisisel)\s+)?"
    r"(?:kulaklığı|kulakligi|ürün|urun|ürünler|urunler|seçenek|secenek|seçim|secim)?"
    r"|[a-zçğıöşü]+\s+fiyatlar[ıi]\s+(?:çok|pek)\s+iyi[,;\s].*kod.*tüken\w*"
    r"|[a-zçğıöşüı]+\s+(?:özen|ozen)\s+.*gerçek\s+indirimler)",
    re.IGNORECASE,
)


def _is_promo_line(plain: str) -> bool:
    """Satır TAMAMEN tanıtım/teaser cümlesi mi (ürün adı değil)?"""
    return bool(_PROMO_LINE_RE.fullmatch((plain or "").strip(" ()[]{}.,:;!-")))


_VARIANT_NOTE_RE = re.compile(
    r"^(?:[^\w]*(?:renk|reng|beden|boyut|varyant|seçenek|secenek|option)\w*"
    r"(?:\s+[^\W\d_]\w*){0,3}\s+(?:seçene\w*|secene\w*|mevcut|seçin|secin)"
    r"|(?:[^\w]*[^\W\d_]\w*){0,2}\s+(?:seçeneğ\w*|seceneg\w*)\s+var"
    # "Var" ile biten kısa satır yalnız stok/durum bildirimi olabilir: tek söz
    # ("Yedek Var") ya da son sözü "var" olan iki söz. "Şarj Kablosu Var"
    # (ürün) buraya GİRMEZ.
    r"|(?:[^\w]*[^\W\d_]\w*\s+){0,1}var\s*$"
    # "Kulaklık Siyah Renk Seçenekleri" ürün adıdır: bu alternatif yalnız satır
    # RENK ile BAŞLIYORSA devreye girer (her konumda arayınca ürün adını eler).
    r"|(?:[^\w]*(?:(?:\d+|tüm|tum|farklı|farkli|birçok|bircok|çeşitli|cesitli)\s+)?(?:renk|reng)\w*\s+seçene\w*)"
    r"|(?:diğer|diger)\s+(?:renk|reng|beden|boyut)\w*(?:\s+\w+){0,3}\s+(?:için|icin)\s+bak\w*\w*)"
    r"(?:.*(?:için|icin|bak\w*)|(?:\s+[^\W\d_]\w*){1,2}\s*)?$",
    re.IGNORECASE,
)


def _is_variant_note(text: str) -> bool:
    """Satır TÜMÜYLE varyant/renk/beden bildirimi mi (ürün kimliği değil)?

    Yalnızca kısa ve tamamen bildirim cümlesi olan satırlar sayılır; ürün adına
    eklenmiş "(Renkler Mevcut)" gibi bir sonek satırı bu kurala girmez.
    """
    plain = norm(_remove_noise(text)).strip(" ()[]{}.,:;!-")
    if not plain or len(plain.split()) > 6:
        return False
    return bool(_VARIANT_NOTE_RE.match(plain))


# Kupon/kod BAŞLIĞI ürün adı değildir: "indirimi USPA500 koduyla",
# "🛍️ Sepet indirimi ➕ TADIM100 koduyla", "Yeni indirim kodu KASIM150 geldi".
# Eski kalıp yalnız kod sözcüğünün satır SONUNDA olduğu hâlleri yakalıyordu;
# "Sepet indirimi ➕ USPA500 koduyla" satırı kupon kodunu taşıdığı için +2
# model bonusu alıp gerçek ürün adını (3.0) geçiyor (3.5) ve üst başlık
# "₺519 — Sepet indirimi ➕ USPA500 koduyla" oluyordu (kullanıcı bildirimi).
# Ölçüt: satırda kod/kupon bağlamı VAR ve indirim sözcüğü ürün sözünden önce
# geliyor. "Kulaklık TADIM100 koduyla alınır" gibi ürün cümleleri korunur
# (indirim sözcüğü yok / ürün sözü başta).
# Lead yalnız İNDİRİM/KUPON/KAMPANYA sözüyle başlar. ``kod…`` tek başına
# yetmez: "KOD200 koduyla 3 adet alımda 250 TL" bir KOŞUL satırıdır ve tekrar
# anahtarı olarak işe yarar ("KOD200 koduyla 3"); onu elemek birleştirmeyi
# bozuyordu. "indirimi USPA500 koduyla" ise başlık olmamalı.
_COUPON_TITLE_LEAD_RE = re.compile(
    r"^(?:sepet\w*\s+)?(?:indirim\w*|kupon\w*|kampanya\w*)"
    r"(?:\s*[\u2795+]\s*(?:indirim\w*|kupon\w*|kampanya\w*))*\s*",
    re.IGNORECASE,
)


def _is_coupon_code_line(plain: str) -> bool:
    """Satır kupon/kod BAŞLIĞI mı (indirim sözüyle başlar + kod taşır)?"""
    return bool(_COUPON_CODE_CONTEXT_RE.search(plain)
                and _COUPON_TITLE_LEAD_RE.match(plain))


def is_generic_title(text: str) -> bool:
    """Reject standalone conditions/statistics/CTA, not product pack sizes.

    Numeric tokens previously earned model/quantity bonuses, allowing e.g.
    '3 adet alımda' to outrank a long real product name. Such a fragment is
    unsafe as a dedup identity even when it is the only available text.
    """
    plain = norm(_remove_noise(text)).strip(" ()[]{}.,:;!-")
    if not plain or plain in STORES or _GENERIC_TITLE_RE.search(plain):
        return True
    if _is_variant_note(plain):
        return True
    if _is_promo_line(plain):
        return True
    if _ALERT_TITLE_RE.search(plain):
        # "Akakçe Takip Bildirimi": ürün adı değil (başlık olmasın) ama alıntıda
        # tek içerik olabilir; ``_line_is_strict_product`` bunu ayrıca eler.
        return True
    if _is_coupon_code_line(plain):
        return True
    if _STORE_LOCATIVE_PREFIX_RE.match(plain) and re.search(r"\b\d+\s+alana\s+\d+\b", plain):
        # Mağaza + BOGO + kupon kodu satırı ürün kimliği değildir. Arama
        # temizliği ``bedava``yı kaldırsa bile kalan ``1 alana 1`` yakalanır.
        return True
    if _is_bare_store_mention(plain):
        # "📢 Migros Sanal Market'te" yalnız mağaza + konum ekidir; ürün adı
        # değildir. Bu satır kısa olduğu için başlık puanlamasında eşitlikte
        # (en erken satır kuralıyla) gerçek ürün satırını geçiyordu.
        # ``Migros'ta Demlik ve Bardak Siyah Çay …`` gibi satırlar ürün/sözcük
        # taşıdığı için bu kurala girmez.
        return True
    first_word = plain.split(maxsplit=1)[0] if plain else ""
    if first_word in STORES and re.search(r"\btanıtım\b", plain):
        # ``Amazon tanıtım @kanal GOOGLE`` ve ``n11 (Satıcı: n11)
        # Tanıtım`` mağaza/kanal metadata'sıdır; başındaki 🛍️ ve içindeki
        # sayısal mağaza adı bunları gerçek ürün adından daha yüksek puanlayabiliyordu.
        return True
    if re.search(r"\bseçili ürünlerde\b", plain):
        # Arama sorgusu ``Sepette 2.ye %50 İndirim`` kısmını temizledikten
        # sonra bile kalan ``Seçili ürünlerde…`` kampanya metadata'sıdır;
        # indirim/kupon kelimesinin artık görünmesi gerekmez.
        return True
    if re.search(r"\b(?:çıkmıştı|cikmisti|tekrar)\b", plain) \
            and re.search(r"\b(?:sepette|kargo|teslimat|paket\w*|ödemek|alabilirsiniz)\b", plain):
        return True
    if "bildirimlerinizi aç" in plain or "bildirimlerinizi ac" in plain:
        return True
    words = re.findall(r"[^\W\d_]+", PRICE_RE.sub(" ", plain))
    if not words or all(w in _CONDITION_WORDS or w in DEAL_WORDS or w in STORES for w in words):
        return True
    # TEK sözcüklü, çok kısa (≤2 harf) satırlar ürün adı değildir: kaynak
    # şablonunun bozuk artığı (``ia ❓``, ``/ia``) üst başlığa taşınıyordu.
    # Kısa MARKA/kısaltma adları ("LG TV", "TV", "PC") KORUNUR: ham satırda
    # BÜYÜK harfle yazılmışsa tekrar anahtarı olarak değerlidir; ``norm``
    # zaten küçük harfe indirdiği için ham metne bakmak gerekir.
    if len(words) != 1 or len(words[0]) > 2:
        return False
    raw_word = _remove_noise(text).strip(" ()[]{}.,:;!-").split(maxsplit=1)
    return not (raw_word and raw_word[0].isupper())


def _is_noise(text: str) -> bool:
    if is_generic_title(text):
        return True
    tokens = [norm(re.sub(r"^[^\w]+|[^\w]+$", "", word)) for word in text.split()]
    tokens = [tok for tok in tokens if tok]
    if not tokens or not re.search(r"[^\W\d_]", text):
        return True
    return all(tok in DEAL_WORDS or tok in STORES for tok in tokens)


def _has_product_context_before(lines: Sequence[str], line_index: int) -> bool:
    """Kuponlu yalın tutardan önce bağımsız bir ürün satırı bulunduğunu doğrula."""
    for raw in reversed(list(lines[:line_index])):
        if not raw.strip() or _URL_RE.search(raw):
            continue
        cleaned = _trim_edges(_remove_noise(raw))
        if cleaned and not _is_noise(cleaned):
            return True
    return False


def _score_line(raw: str, cleaned: str, position: int, hint_tokens: set[str], lead_product: bool = False) -> float:
    words = cleaned.split()
    count = len(words)
    if count == 0:
        return -99.0
    score = 0.0
    # "1000TL" gibi bitişik yazılmış tutar model kodu değildir; aksi halde kampanya
    # satırı ("… 1000TL seçili ürün satın aldığınızda …") ürün adını geçer.
    # KUPON KODU da model kodu değildir: "Yeni indirim kodu KASIM150 geldi" satırı
    # KASIM150 sayesinde +3 alıp gerçek ürün adını geçiyordu. Kod, kod/kupon
    # sözcüğüyle birlikte ya da "… koduyla/kodla" diye geçiyorsa bonus verilmez;
    # gerçek model kodu (RTX 5050, NH.QZ7EY.001, 512GB) bu kalıba girmez.
    model_scan = PRICE_RE.sub(" ", cleaned)
    if _COUPON_CODE_CONTEXT_RE.search(norm(model_scan)):
        model_scan = _COUPON_CODE_CONTEXT_RE.sub(" ", norm(model_scan))
    if _MODEL_RE.search(model_scan):
        score += 3
    if _UNIT_RE.search(cleaned):
        score += 2
    if 2 <= count <= 16:
        score += 1.5
    elif count == 1:
        score -= 1
    if 12 <= len(cleaned) <= 120:
        score += 1
    if len(cleaned) > 170:
        # Uzun Amazon başlıkları (Apple Watch 196 karakter) gerçek üründür; model/birim
        # barındırıyorsa ağır ceza verme — yoksa kısa meta satır (Depo Ürünü) kazanır.
        if len(cleaned) <= 240 and (_MODEL_RE.search(cleaned) or _UNIT_RE.search(cleaned)):
            score -= 0.5
        else:
            score -= 3
    plain = _SYMBOL_RE.sub("", raw).strip()
    label = _META_LABEL_RE.match(plain)
    if label and norm(label.group(1)) not in _TITLE_LABELS and len(label.group(1).split()) <= 2:
        score -= 3
    if _META_WORDS_RE.search(norm(plain)):
        score -= 3
    # Bazı kanallar ürün adını ``✅ Kapüşonlu Uzun Kollu …`` diye işaretler.
    # Sayı/fiyat/kampanya metadatası taşımayan açıklayıcı satırı fiyat emojisi
    # diye cezalandırma; sayısal ``✅ 1.100TL - S/4XL`` kalıbı eski kuralda kalır.
    checkmark_product = (
        raw.lstrip().startswith("✅") and count >= 4
        and not any(char.isdigit() for char in cleaned)
        and not PRICE_RE.search(raw) and not _META_WORDS_RE.search(norm(plain))
        and not _is_variant_note(plain)
    )
    if lead_product or checkmark_product:
        score += 4
    elif _PRICE_LEAD_RE.match(raw):
        score -= 3                       # "💰 2 adet alımda 250₺" gibi fiyat satırı başlık olmasın
    elif count <= 4 and PRICE_RE.search(raw):
        score -= 3                       # "✅1.100TL - S/4XL Arası Bedenler" gibi kısa fiyat satırı
    if _CAMPAIGN_CONDITION_LINE_RE.search(norm(cleaned)):
        # "600 TL Üzerine 150 TL İndirim sağlar" bir kampanya KOŞULUDUR, ürün
        # adı değildir. Kupon duyurusunda bu satır, aynı iletideki gerçek ürün
        # adından daha yüksek puan alıp başlık oluyordu. Genel başlık saymak
        # (is_generic_title) doğru değil: aynı cümle kupon kimliği (dedup
        # anahtarı) olarak da kullanılıyor. Yalnız BAŞLIK puanı düşürülür.
        score -= 4
    if cleaned.isupper() and count <= 3:
        score -= 2
    if sum(ch.isdigit() for ch in cleaned) > len(cleaned) * 0.5:
        score -= 3
    if raw.lstrip().startswith(("•", "-", "*", "✔", "✅", "▪", "➡", "👉")) and position > 0 \
            and not checkmark_product:
        score -= 1
    score += {0: 2.0, 1: 1.0, 2: 0.5}.get(position, 0)
    if hint_tokens and count >= 3:
        line_tokens = {norm(w) for w in words}
        overlap = len(line_tokens & hint_tokens) / max(1, len(line_tokens))
        if overlap >= 0.5:
            score += 3
    return score


def priced_catalog_title(text: str) -> str:
    """Extract a catalog name following a leading price/financing parenthesis."""
    line = next((s.strip() for s in (text or "").splitlines() if s.strip()), "")
    match = PRICE_RE.search(line)
    if not match or _SYMBOL_RE.sub("", line[:match.start()]).strip():
        return ""
    rest = line[match.end():].lstrip()
    if not rest.startswith("("):
        return ""
    depth = 0
    for i, char in enumerate(rest):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                financing, rest = rest[1:i], rest[i + 1:].strip()
                break
    else:
        return ""
    if not re.search(r"taksit|banka|indirim|peşin|pesin", norm(financing)):
        return ""
    # Marka adı iki harften kısa olabilir ("Acer Nitro …" başlık harfi büyük,
    # kalanı küçük). Eski kural en az İKİ ardışık büyük harf istiyordu; bu yüzden
    # yalnız GIGABYTE/ASUS gibi tamamı büyük yazılmış markalar katalog yolundan
    # geçiyor, "Acer Nitro ANV15-52 …" geçemiyor ve fiyat parantezinin içindeki
    # taksit metni başlık olarak seçilebiliyordu. Ölçüt artık "başlık harfi büyük
    # ve gerçek bir ürün/model izi var".
    if (len(rest.split()) < 4 or not re.match(r"[A-ZÇĞİÖŞÜ]", rest)
            or not _MODEL_RE.search(rest)):
        return ""
    return rest


def _title_handle_special(text: str, hints: Sequence[str] = (), limit: int = 160) -> str | None:
    """Katalog fiyatı ve numaralı ürün bloklarını özel olarak çöz; devam gerekiyorsa None döndür."""
    catalog = priced_catalog_title(text)
    if catalog:
        return extract_title(catalog, hints, limit)
    selected = _selected_product_block(text or "")
    if selected is not None:
        block, _ = selected
        if not block:
            return ""
        block = _PRODUCT_HEADER_RE.sub("", block, count=1)
        block = _FEATURED_PRODUCT_RE.sub("", block, count=1)
        return extract_title(block, hints, limit)
    return None


def _title_hint_tokens(hints: Sequence[str]) -> set[str]:
    """Hint kelimelerinden normalleştirilmiş token kümesi oluştur."""
    tokens: set[str] = set()
    for hint in hints or ():
        tokens.update(norm(w) for w in _TOKEN_RE.findall(hint or ""))
    return tokens


def _title_piece_best_for_line(raw: str, pieces: list[str], position: int, hint_tokens: set[str]) -> tuple[float, str] | None:
    """Bir satır içindeki parçalar arasından en yüksek puanlı başlık adayını seç."""
    best: tuple[float, str] | None = None
    for piece_index, piece in enumerate(pieces):
        cleaned = _trim_edges(_remove_noise(piece))
        combined_prefix = ""
        if piece_index and (
            _UNIT_RE.search(cleaned)
            or (_MODEL_RE.search(cleaned) and not PRICE_RE.search(pieces[piece_index - 1]))
        ):
            prefix = _trim_edges(_remove_noise(pieces[piece_index - 1]))
            if prefix and not _is_noise(prefix) and not _META_WORDS_RE.search(norm(prefix)):
                combined_prefix = prefix
                cleaned = f"{prefix} – {cleaned}"
        if is_generic_title(piece) or _is_noise(cleaned):
            continue
        score = _score_line(raw, cleaned, position, hint_tokens, bool(_PRODUCT_EMOJI_RE.match(raw)))
        if combined_prefix and not _MODEL_RE.search(combined_prefix) \
                and _MODEL_RE.search(cleaned[len(combined_prefix):]):
            score += 1.0
        if best is None or score > best[0]:
            best = (score, cleaned)
    return best


def _title_collect_entries(lines: list[str], hint_tokens: set[str]) -> list[tuple[float, int, str, str]]:
    """Satırları parçalara ayır, temizle, puanla ve aday listesini topla."""
    entries: list[tuple[float, int, str, str]] = []
    position = 0
    for index, raw in enumerate(lines):
        if not raw.strip():
            continue
        if re.match(r"^\s*📂\ufe0f?", raw):
            position += 1
            continue
        pieces = _segments(raw)
        best = _title_piece_best_for_line(raw, pieces, position, hint_tokens)
        if best is not None:
            entries.append((best[0], index, best[1], raw))
        position += 1
    return entries


def _title_pick_best(
    entries: list[tuple[float, int, str, str]], target: int = 160,
) -> tuple[int, str] | None:
    """En yüksek puanlı adayı seç; düşük güven (<1.0) ise en erken satıra düş.

    ``target`` yalnız EŞİT puanlı satırların sırasını belirler (bkz.
    ``extract_title``): önce puan, sonra "ürün adına benzeme" (uzunluk),
    sonra satır sırası. Tek başına en yüksek puanlı satır her zaman kazanır;
    düşük güven yolu ve dönen değerler değişmez.
    """
    if not entries:
        return None
    entries.sort(key=lambda item: (-item[0], -_title_length_rank(item[2], target), item[1]))
    score, index, title, _ = entries[0]
    if score < 1.0:
        title = next((entry[2] for entry in sorted(entries, key=lambda item: item[1])), "")
        index = next((entry[1] for entry in sorted(entries, key=lambda item: item[1])), index)
    return index, title


def _title_drop_signature_entries(
    entries: list[tuple[float, int, str, str]],
) -> list[tuple[float, int, str, str]]:
    """Kanal imzası satırlarını başlık adaylarından çıkar (hepsi imzaysa dokunma).

    Kaynak şablonu ürün adını uzun ve "ağır" yazdığında (uzunluk cezası, ``|``
    ile bölünen parçalar, 16 sözden fazla) imza satırı en yüksek puanı alıp üst
    başlık ``₺6.171 — YAKALA`` oluyordu. İmza satırı ürün adı DEĞİLDİR; hiç
    ürün adayı kalmazsa (ileti gerçekten yalnız imza taşıyor) eski davranış
    korunur ve liste aynen döner.
    """
    kept = [item for item in entries if not _is_channel_signature_title(item[3])]
    return kept or entries


def _title_try_short_extension(title: str, index: int, lines: list[str]) -> str:
    """Kısa marka başlığını hemen alt satırla tamamlamayı dene (≤2 kelime → devam)."""
    nxt = lines[index + 1]
    if not nxt.strip() or re.match(r"^\s*📂\ufe0f?", nxt):
        return title
    cleaned = _trim_edges(_remove_noise(nxt))
    if cleaned and not _is_noise(cleaned) and not _META_WORDS_RE.search(norm(nxt)) \
            and not _META_LABEL_RE.match(nxt) and len(cleaned.split()) <= 12:
        return f"{title} {cleaned}"
    return title


def _title_try_continuation(title: str, index: int, lines: list[str]) -> str:
    """Önceki satırdan devam eden (+/& veya küçük harf) başlığı birleştir."""
    prev = lines[index - 1]
    cleaned = _trim_edges(_remove_noise(prev))
    continuation = re.sub(r"^[+&]\s*", "", title)
    if re.match(r"^\s*📂\ufe0f?", prev):
        return title
    if not (cleaned and len(cleaned.split()) <= 2 and not _is_noise(cleaned)
            and not _META_WORDS_RE.search(norm(prev)) and not _META_LABEL_RE.match(prev)
            and not cleaned.endswith(":")):
        return title
    return f"{cleaned} {continuation}"


_SPEC_LEAD_RE = re.compile(
    r"^\s*\d+(?:[.,]\d+)?\s?(?:gb|tb|mb|mah|inç|inc|inch|cm|mm|ml|lt|litre|kg|gr|w|kw|hz|mp|ghz|adet|'?li|'?lı|"
    r"'?lu|'?lü)\b|^\s*\d+(?:[.,]\d+)?\s?\"",
    re.IGNORECASE,
)
_BRAND_LINE_RE = re.compile(r"^\s*(?:marka|brand)\s*[:\-–]\s*(.+?)\s*$", re.IGNORECASE)
_MODEL_LABEL_LINE_RE = re.compile(r"^\s*(?:model|ürün adı|ürün ismi|ürün)\s*[:\-–]", re.IGNORECASE)


def _title_try_spec_join(title: str, index: int, lines: list[str]) -> str:
    """Teknik özellik satırı ("256 GB Doğal Titanyum") tek başına ad seçildiyse üstündeki ürün adıyla birleştir;
    ad satırı seçilmiş ve hemen altı özellik satırıysa altını ekle. Marka:/Model: etiketli çiftte markayı başa al."""
    if _MODEL_LABEL_LINE_RE.match(lines[index]) and index > 0:
        brand = _BRAND_LINE_RE.match(lines[index - 1])
        if brand and norm(brand.group(1)) not in norm(title):
            return f"{brand.group(1).strip()} {title}"
    if _SPEC_LEAD_RE.match(title) and index > 0 and lines[index - 1].strip():
        prev = lines[index - 1]
        cleaned = _trim_edges(_remove_noise(prev))
        if (cleaned and len(cleaned.split()) >= 2 and not _is_noise(cleaned) and not _META_WORDS_RE.search(norm(prev))
                and not _META_LABEL_RE.match(prev) and not _SPEC_LEAD_RE.match(cleaned)
                and not re.match(r"^\s*📂\ufe0f?", prev) and not PRICE_RE.search(prev)):
            return f"{cleaned} {title}"
    if index + 1 < len(lines) and lines[index + 1].strip() and _SPEC_LEAD_RE.match(lines[index + 1]):
        nxt = _trim_edges(_remove_noise(lines[index + 1]))
        if (nxt and len(nxt.split()) <= 6 and not _is_noise(nxt) and not PRICE_RE.search(lines[index + 1])
                and not _META_WORDS_RE.search(norm(lines[index + 1])) and not _META_LABEL_RE.match(lines[index + 1])):
            return f"{title} {nxt}"
    return title


def _title_extend_with_neighbors(title: str, index: int, lines: list[str]) -> str:
    """Kısa başlığı komşu satırlarla tamamla: marka+devam veya önceki satır continuations."""
    joined = _title_try_spec_join(title, index, lines)
    if joined != title:
        return joined
    if len(title.split()) <= 2 and index + 1 < len(lines):
        return _title_try_short_extension(title, index, lines)
    if index > 0 and (re.match(r"[a-zçğıöşü\d]", title) or title.lstrip().startswith(("+", "&"))
                      or lines[index].lstrip().startswith(("+", "&"))) and lines[index - 1].strip():
        return _title_try_continuation(title, index, lines)
    return title


# --- Yabancı para birimi (YALNIZCA gösterim) -----------------------------------------------------
# AliExpress/Amazon gibi yurt dışı fırsatlarda tutar $/€/£ ile gelir. Bunlar TL fiyat süzgeçlerine (alt/üst sınır,
# fiyat düşüşü, tekrar karşılaştırması) KARIŞMAZ: PriceInfo üretmez; yalnızca üst satırda "$12,99" diye gösterilir.
_FNUM = r"(?:\d{1,3}(?:[.,]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)"
FOREIGN_PRICE_RE = re.compile(
    rf"(?<![\w.,])(?:(?P<sym>[$€£])\s?(?P<a1>{_FNUM})(?![\d.,]*\d\s?(?:TL|₺))"
    rf"|(?P<a2>{_FNUM})\s?(?P<code>[$€£](?!\s?\d)|USD|EUR|GBP|(?:dolar|euro|sterlin)(?:[’']?[^\W\d_]*)))(?![^\W\d_])",
    re.IGNORECASE,
)
_FOREIGN_SYMBOL = {"$": "$", "usd": "$", "dolar": "$", "€": "€", "eur": "€", "euro": "€", "£": "£", "gbp": "£", "sterlin": "£"}
_FOREIGN_BEFORE_NEG_RE = re.compile(
    r"(?:kargo|gönderim|gonderim|teslimat|kupon|indirim|taksit|min\.?|bedeli|ücreti|ucreti|üzeri|üzerine|limit"
    r"|(?:eski|önceki|onceki|liste|piyasa|normal|etiket|tavsiye)(?:\s+fiyat\w*)?)\W{0,8}$", re.IGNORECASE)
_FOREIGN_AFTER_NEG_RE = re.compile(
    r"^\W{0,3}(?:(?:kargo|teslimat|gönderim)\w*(?!\W{0,3}(?:bedava|ücretsiz|ucretsiz|dahil|hariç|haric))"
    r"|kupon|indirim|off\b|taksit|ücreti\b|ucreti\b|üzeri|üzerine|iade)", re.IGNORECASE)
_FOREIGN_LABEL_RE = re.compile(r"(?:fiyat\w*|price|şimdi|simdi|now|sadece|yalnızca|only)\W{0,4}$", re.IGNORECASE)


def parse_foreign_amount(raw: str) -> float | None:
    """"12.99", "12,99", "1.299,50", "1,299.50", "1.299" (binlik) → float."""
    text = (raw or "").strip()
    if not text or not re.fullmatch(_FNUM, text):
        return None
    if "," in text and "." in text:
        decimal = "," if text.rfind(",") > text.rfind(".") else "."
    else:
        separator = "," if "," in text else "." if "." in text else ""
        parts = text.split(separator) if separator else [text]
        # tek ayraç: son bölüm tam 3 hane ise binlik ("1.299"), değilse ondalık ("12,99")
        decimal = separator if separator and not (len(parts[-1]) == 3 and len(parts) >= 2) else ""
    if decimal:
        whole, _, frac = text.rpartition(decimal)
        value = float(re.sub(r"[.,]", "", whole) + "." + frac)
    else:
        value = float(re.sub(r"[.,]", "", text))
    return value if value > 0 else None


def extract_foreign_price(text: str) -> tuple[float, str] | None:
    """Metindeki tek ve güvenli yabancı para tutarı: (değer, "$"/"€"/"£"); belirsizse None.

    Kargo/kupon/indirim/eski-fiyat/taksit gibi bağlamdaki tutarlar atlanır. Birden fazla farklı tutar kalırsa
    yalnızca "Fiyat/Price/Şimdi/Now" etiketlisi seçilir; yine belirsizse yanlış fiyat yazmamak için None döner.
    """
    clean = re.sub(r"https?://\S+|www\.\S+", " ", text or "")
    found: list[tuple[float, str, bool]] = []
    for match in FOREIGN_PRICE_RE.finditer(clean):
        raw = match.group("a1") or match.group("a2")
        value = parse_foreign_amount(raw)
        symbol = _FOREIGN_SYMBOL.get(norm((match.group("sym") or match.group("code") or "")).split("’")[0].split("'")[0].strip())
        if value is None or symbol is None:
            continue
        line_start = clean.rfind("\n", 0, match.start()) + 1
        before = clean[line_start:match.start()][-16:]
        after = clean[match.end():clean.find("\n", match.end()) if "\n" in clean[match.end():] else len(clean)][:16]
        if _FOREIGN_BEFORE_NEG_RE.search(before) or _FOREIGN_AFTER_NEG_RE.match(after):
            continue
        found.append((value, symbol, bool(_FOREIGN_LABEL_RE.search(before))))
    distinct = {(value, symbol) for value, symbol, _ in found}
    if len(distinct) == 1:
        return next(iter(distinct))
    labeled = {(value, symbol) for value, symbol, label in found if label}
    return next(iter(labeled)) if len(labeled) == 1 else None


_PRICE_LABEL_TAIL_RE = re.compile(
    r"(?:\b(?:fiyat|fiyatı|fiyati|price|şimdi|simdi|sadece|yalnızca|yalnizca|sepette|net|toplam|ödenecek)\b\s*[:=\-–]?\s*"
    r"(?:\d[\d.,]*\s*[-–]?\s*)*|[-–]\s*)+$",
    re.IGNORECASE,
)
_PRICE_LEAD_LABEL_RE = re.compile(
    r"^(?:\W*(?:fiyat|fiyatı|fiyati|price|şimdi|simdi|sadece|yalnızca|yalnizca|sepette|net|toplam)\b\s*[:=\-–]?\s*)+$",
    re.IGNORECASE,
)
_LIST_PREFIX_RE = re.compile(r"^\s*\d{1,2}\s*(?:\)|[-–]\s)\s*(?=[^\W\d_])")
_STOCK_LEAD_RE = re.compile(r"^\s*(?:stokta|stoklarda)\s+var\b[\s!:.\-–—|]*", re.IGNORECASE)
_PRICE_TAIL_JUNK_RE = re.compile(r"^(?:[’'][^\W\d_]+|\s*[\-–—|:;,()\[\]]+)*\s*")


_CAMPAIGN_WORDS_RE = re.compile(
    r"kupon|indirim|üzeri|üzerine|alımda|alimda|\bkod\w*|altında|altinda|üzerinde|taksit|toplam|peşin|pesin|ödeme|odeme|"
    r"aşamasında|asamasinda|alışveriş|alisveris|sepette|kampanya|\btık|\btik|\böde\b|\bode\b",
    re.IGNORECASE,
)
_URL_LIKE_RE = re.compile(r"\S+\.\S+/\S*|\bwww\.\S+|\bhttps?://\S+", re.IGNORECASE)
_DANGLING_TAIL_RE = re.compile(r"\s+(?:için|icin|ile|ve|ama|fakat|veya)$", re.IGNORECASE)


def _cut_inline_price(title: str) -> str:
    """Ürün başlığının ortasında kalan fiyat ifadesini ve ardındaki fiyat cümlesini at.

    "Bosch Çamaşır Makinesi 899 TL yerine" → "Bosch Çamaşır Makinesi";
    "Fiyat:1299TL Philips Tıraş Makinesi" → "Philips Tıraş Makinesi". Fiyat üst satırda ayrıca yazılır; başlıkta
    kalması tekrar ve gürültü demektir. Kupon/kampanya cümleleri (başlığın kendisi kampanya koşuludur), kısa
    ya da dengesiz parçalar ve meta metinler DEĞİŞTİRİLMEZ: emin olunmayan başlık aynen kalır.
    """
    matches = [m for m in (PRICE_RE.search(title or ""), FOREIGN_PRICE_RE.search(title or "")) if m]
    if not matches:
        return title
    match = min(matches, key=lambda m: m.start())
    head = title[:match.start()]
    tail = title[match.end():]
    head_clean = _PRICE_LABEL_TAIL_RE.sub("", head).rstrip(" -–—|:;,(\t")
    words = head_clean.split()
    if re.search(r"[^\W\d_]", head_clean) and not _PRICE_LEAD_LABEL_RE.match(head_clean):
        if (_CAMPAIGN_WORDS_RE.search(norm(head_clean)) or head_clean.count("(") != head_clean.count(")")
                or head_clean.count('"') % 2 or head_clean.endswith(("`", "(", "[", '"', "'", "«", "“", "/"))
                or "<" in head_clean):
            return title
        tail_letters = bool(re.search(r"[^\W\d_]", _URL_LIKE_RE.sub(" ", tail)))
        if len(words) >= 2 or (len(words) == 1 and not tail_letters):
            if len(words) < 5 and _CAMPAIGN_WORDS_RE.search(norm(tail)):
                return title
            return _DANGLING_TAIL_RE.sub("", head_clean)
        return title
    # Fiyat (etiketiyle) başta: etiket+fiyat atılır, ürün adı sonrasındadır.
    if _CAMPAIGN_WORDS_RE.search(norm(title)):
        return title
    rest = _PRICE_TAIL_JUNK_RE.sub("", tail, count=1).strip()
    return rest if re.search(r"[^\W\d_]", rest) else title


def _title_finalize(title: str, limit: int) -> str:
    """Boşlukları normalize et ve limit aşımında kimlik koruyarak kırp."""
    cut = _cut_inline_price(" ".join(title.split()))
    if cut != " ".join(title.split()):
        cut = _trim_edges(cut) or cut     # fiyatın yanında kalan "sadece/bugün" gibi süs sözcükleri de gitsin
    title = " ".join(cut.split())
    title = _LIST_PREFIX_RE.sub("", title, count=1) or title     # "1) Samsung Buds" → "Samsung Buds"
    tail = _PRICE_LABEL_TAIL_RE.search(title)
    if tail and re.search(r"fiyat|price", tail.group(0), re.IGNORECASE) and title[:tail.start()].strip():
        title = title[:tail.start()].rstrip(" -–—|:;,(")
    if len(title) > limit:
        identity_extension = limit >= 160 and bool(
            _MODEL_RE.search(title[limit:]) or _CATALOG_CONNECTION_RE.search(title)
        )
        if not identity_extension or len(title) > limit + 80:
            cut = title[:limit].rsplit(" ", 1)[0].rstrip(" ,.-–|")
            title = cut + "…"
    return title


def extract_title(text: str, hints: Sequence[str] = (), limit: int = 160) -> str:
    """Mesajdan ürün başlığını seç. Bulamazsa boş döner.

    Seçim satır puanlamasıyla yapılır (``_title_pick_best`` → en yüksek puan,
    eşitlikte en üst satır). Uzun bir gerçek ürün adı (Amazon başlığı) ile kısa
    bir şablon/metadata satırı EŞİT puanda kalırsa kısa satır kazanıyordu
    ("🗓️ 365 Günün …" başlık oluyordu). Bu yüzden yalnız başlık SEÇİMİNDE —
    bayrak, config veya başka bir çağıran için hiçbir şey değişmeden — eşitliği
    belirleyen ``len(cleaned)`` küçük bir ölçüt olarak eklenir: aynı puanlı
    satırlar arasında ürün adına daha çok benzeyen (en az 12 karakter, en çok
    ``limit``) kazanır. Üst satıra yazılan metin ``_title_finalize`` ile her
    zamanki gibi kırpılır.
    """
    special = _title_handle_special(text, hints, limit)
    if special is not None:
        return special
    hint_tokens = _title_hint_tokens(hints)
    lines = (text or "").split("\n")
    entries = _title_collect_entries(lines, hint_tokens)
    if not entries:
        return ""
    picked = _title_pick_best(_title_drop_signature_entries(entries), target=limit)
    assert picked is not None
    index, title = picked
    title = _title_extend_with_neighbors(title, index, lines)
    title, _repaired = _title_repair_source(title, lines, index, limit)
    # (Eski kod burada ``_title_finalize``ı iki kez çağırıp aynı sonucu
    # karşılaştırıyordu — tautoloji; tek çağrı yeter.)
    return _title_finalize(title, limit)


def _title_repair_source(
    title: str, lines: Sequence[str], index: int, limit: int,
) -> tuple[str, bool]:
    """Kesilmiş kaynak başlığı, aynı adı TAM taşıyan başka bir satırdan onar.

    Kaynak şablonu üst satırda adı eksik bırakıyor (``… 55x57 cm (1 x 40``,
    ``… Meyve ve Sebze``) ama aynı iletide tam adı da yazıyor
    (``… (1 x 40 Adet)``, ``… Sebze Saklama, Kullan At Streç Film 25 mt``).
    Kırpılmış satır başlık seçildiğinde üst satıra yarım ad yazılıyordu.
    Onarım yalnız şu dar koşullarda yapılır:

    * başlık ``limit``e SIĞIYOR (kırpma zorunlu değil): kaynak satır kısa ama
      sonu kesik (eşleşmemiş parantez) ya da tavanın hemen altında kalıyor,
    * BAŞKA bir satır kesik başlığın sözleriyle BAŞLIYOR ve en çok 14 söz
      ekliyor (``Adet)``, kapanış parantezi, kısa kuyruk),
    * o satırın tamamı ``limit``e sığıyor (``limit`` + ``limit // 8``),
    * tamamlanacak satırın kendisi fiyat/CTA/metadata satırı değil.

    Böylece yalnız "yarım kalan ad" tamamlanır; eşleşme yoksa ad aynen kalır.
    İkinci değer, onarımın uygulanıp uygulanmadığını söyler.
    """
    raw = lines[index] if 0 <= index < len(lines) else ""
    finalized_len = len(_title_finalize(title, limit))
    if finalized_len >= limit:
        return title, False
    opened = re.search(r"\([^)]*$", title) is not None
    if not opened and finalized_len < limit - 12:
        # Kaynak satır sonu kesik görünmüyor ve tavana yakın değil: gerçekten
        # kısa bir ad; tamamlamanın tek meşru biçimi "sayıdan sonra gelen
        # çokluk sözü"dür (``… 65x80cm 10`` → ``… 10 Adet``). Aşağıdaki dar
        # kalıp dışında hiçbir satır bu kademede kullanılmaz.
        stem_tokens = _quote_line_tokens(title)
        for other in lines:
            stripped = other.strip()
            if not stripped or stripped == raw.strip():
                continue
            cleaned = _title_line_plain(stripped)
            tokens = _quote_line_tokens(cleaned)
            if len(tokens) != len(stem_tokens) + 1 or tokens[:-1] != stem_tokens:
                continue
            if tokens[-1] not in {"adet", "li", "lı", "lu", "lü"}:
                continue
            if PRICE_RE.search(stripped) or _URL_RE.search(stripped) or _cta_or_meta(stripped):
                continue
            if len(cleaned) > limit + limit // 8:
                continue
            return cleaned, True
        return title, False
    candidate_options: list[str] = []
    for other in lines:
        stripped = other.strip()
        if not stripped or stripped == raw.strip():
            continue
        cleaned = _title_line_plain(stripped)
        if len(cleaned) <= len(title) or not cleaned.startswith(title):
            continue
        tail = cleaned[len(title):]
        if not re.match(r"[\s)\]]", tail):
            continue
        if _TOKEN_RE.findall(tail) and len(_TOKEN_RE.findall(tail)) > 14:
            continue
        if len(cleaned) > limit + limit // 8:
            continue
        if PRICE_RE.search(stripped) or _URL_RE.search(stripped) or _cta_or_meta(stripped):
            continue
        candidate_options.append(cleaned)
    if not candidate_options:
        return title, False
    # Birden çok tamamlayıcı varsa en KISA olanı seç (adın kendisi, devamı
    # olmayan sözler eklenmez); eşitlik varsa hiçbirini uygulama.
    unique = sorted(set(candidate_options), key=len)
    if len(unique) > 1 and len(unique[0]) == len(unique[1]):
        return title, False
    return unique[0], True


def _cta_or_meta(line: str) -> bool:
    """Satır CTA/metadata mı (başlık tamamlamada kullanılmaz)."""
    plain = norm(_SYMBOL_RE.sub(" ", line))
    return bool(_QUOTE_META_LINE_RE.search(plain))


def _title_line_plain(raw: str) -> str:
    """Satırın ad metni: emoji/kenar fiyatı/kenar süsleri atılmış hâli.

    ``_trim_edges`` paket adedini (``Adet``) ``DEAL_WORDS`` üzerinden atabildiği
    için burada yalnız üst satır için kullanılan hafif temizlik yapılır: emoji,
    baştaki/sondaki fiyat, etiket ve süs sözcükleri. Adın parçası olan
    ``(1 x 40 Adet)`` gibi sözler KORUNUR.
    """
    text = _SYMBOL_RE.sub(" ", raw or "")
    text = _strip_edge_price(text)
    text = _LABEL_PREFIX_RE.sub("", text)
    text = _LEAD_TRIM_RE.sub("", text)
    text = _TRAIL_TRIM_RE.sub("", text)
    return " ".join(text.split())


def _title_length_rank(title: str, target: int = 160) -> int:
    """Eşit puanlı satırlarda ürün adına benzerlik: 12…``target`` karakter → 1."""
    return int(12 <= len(title or "") <= max(12, target))

_QUOTE_META_LINE_RE = re.compile(
    r"\b(?:onaylı\s+satıcı|onayli\s+satici|sağlandı|saglandı|sağlayıcı|saglayici|"
    r"içerebilir|icerebilir|sponsorlu|sponsor|reklam|işbirliği|isbirligi|"
    r"tanıtım|tanitim)\b",
    re.IGNORECASE,
)


def _quote_line_tokens(raw: str) -> list[str]:
    """Karşılaştırma için satırın kelimeleri (emoji/noktalama düşer, Türkçe küçük harf)."""
    return [norm(word) for word in _TOKEN_RE.findall(_SYMBOL_RE.sub(" ", raw))]


def _token_variants(word: str) -> set[str]:
    """``word``ün eşleşme biçimleri: yüzde/kalıp işaretleri ve kesme kırpmaları.

    Kaynak satır ile üst satıra yazılan ad aynı ürün sözünde farklı yazılıyor:
    ``Streci%100 Polietilen`` (alıntı) ↔ ``Streci Polietilen`` (üst satır; kaynak
    ``%100``ü düşürmüş) ve ``%10-12`` ↔ ``-12``. Karşılaştırma yalnız KELİME
    eşitliğiyle yapıldığında bu üç kırpma biçimi "başka ürün" sanılıyordu;
    bu yardımcı iki yazımı ortak bir biçime indirger.
    """
    token = norm(word or "")
    if not token:
        return set()
    variants = {token}
    # "streci%100" → "streci", "streci%100" → "streci100": üst satır hangi
    # yazımı taşıyorsa biri tutar (kaynak yüzdeyi düşürmüş ya da düşürmemiş).
    if "%" in token:
        head, _, tail = token.partition("%")
        variants.add(head)
        variants.add(head + tail)
    # "10-12" ↔ "12": kaynak üst satıra aralığın yalnız kuyruğunu yazmış.
    if re.fullmatch(r"\d+\s*-\s*\d+", token):
        variants.add(re.sub(r"^\d+\s*-\s*", "", token))
    # "1x40" ↔ "1" / "40": kaynak "x" kalıbını düşürebiliyor.
    if re.match(r"^\d+x\d+", token):
        variants.update(part for part in re.split(r"x", token, maxsplit=1) if part)
    return variants


_GLUED_PERCENT_RE = re.compile(r"(?<=\w)%\s*\d+(?:[.,]\d+)?")


def _compare_tokens(text: str) -> list[str]:
    """Karşılaştırma kelimeleri: sözcüğe BİTİŞİK yüzde (``Streci%100``) düşer.

    ``Streci%100 Polietilen`` (alıntı) ile ``Streci Polietilen`` (üst satır)
    aynı addır; kaynak yüzdeyi üst satıra taşımamıştır. ``%``/rakam ayrı
    kelime sayıldığı için ham karşılaştırma "fazla kelime" sanıyordu.
    """
    return _quote_line_tokens(_GLUED_PERCENT_RE.sub("", text or ""))


def _line_tokens_match_title(raw: str, title: str, *, prefix_only: bool = False) -> bool:
    """Satırın kelimeleri üst satırdaki adla (kırpma toleransıyla) aynı mı?

    ``prefix_only`` doğruysa satır adın ÖNEKİ olabilir (ad sığdırma/kırpma
    yüzünden kısa kalmış); yanlışsa kelime sayıları eşit olmalıdır. Her iki
    durumda da kelimeler ``_token_variants`` üzerinden karşılaştırılır.
    """
    raw_tokens = _compare_tokens(raw)
    title_tokens = _compare_tokens(title)
    if not raw_tokens or not title_tokens:
        return False
    if not prefix_only and len(raw_tokens) != len(title_tokens):
        return False
    # Kırpma iki yönde de olabilir: üst satır için KISALTILMIŞ ad (``… (1 x 40``
    # satırın öneki) ya da kaynağın kısa yazdığı ad (satır adın öneki). Kısa
    # taraf uzun tarafın kelime öneki olmalı.
    if prefix_only and len(raw_tokens) != len(title_tokens):
        shorter, longer = ((raw_tokens, title_tokens) if len(raw_tokens) < len(title_tokens)
                           else (title_tokens, raw_tokens))
        if longer[:len(shorter)] != shorter:
            return False
        # Fazladan söz taşıyan taraf adın devamı olmalı: tam cümle/metadata
        # değil. Uzun kuyruk (ürün listesi) belirsizlik sayılır.
        if len(longer) - len(shorter) > 24:
            return False
    # Kısa taraf uzun tarafın öneki olmalı; kırpma SONDADIR, başta olan
    # farklılık başka bir satır/ürün demektir.
    for left, right in zip(raw_tokens, title_tokens):
        if not (_token_variants(left) & _token_variants(right)):
            return False
    return True


def _line_is_strict_product(raw: str, title: str, *, tolerant: bool = False) -> bool:
    """Satır TEK bir ürün adı mı (fiyat/etiket/kupon/metadata yok, kırpılmamış)?

    Alıntıdan satır silme kararı için: satırdaki KELİMELER başlığın
    kelimeleriyle birebir aynı olmalı (yalnız emoji/noktalama düşmüş); "Fırsat",
    mağaza adı, "Ürün:" etiketi gibi kırpılan sözler varsa satırın tamamını
    silmek güvenli değildir. ``title`` satırın KENDİ başlığıdır (ör. ``⚡ ``/
    ``📦 `` emojisi düşmüş ad); baştaki emoji ayrıca elenir, böylece aynı
    kural emojili satırlar için de geçerlidir.
    """
    if not title or len(title.split()) < 2 or is_generic_title(raw) or _is_noise(title):
        return False
    plain = norm(raw)
    # Eski/çoklu paylaşım rozetleri ("🔥 3 kaynakta paylaşıldı!",
    # "📌 Kaynaklar: A, B") ürün adı DEĞİLDİR; üst başlıkla aynı sözleri
    # taşısalar bile alıntıdan silinmezler.
    if re.search(r"\b(?:kaynakta|kaynaklar|paylaşıldı)\b", plain):
        return False
    # Kanal tanıtımı / açıklama / çıplak alan adı satırları da ürün adı değil:
    # "Açıklama satırı", "📣 Diğer kanallarımız için TAZEFIRSAT.com". Bunlar
    # başlık seçicisine girebilir; alıntı temizliği için fazla risklidir.
    # ``takip`` ÇIPLAK aranmaz: ürün cümlelerinde sık geçiyor ("Lens Takip",
    # "Stok Takip Cihazı", "Takip Kuponu"). Kanal anlamı yalnız kanal/takip
    # kalıbında (`bizi takip edin`, `kanalı takip et`) geçerlidir; kelimeler
    # arasında boşluk sınırı vardır, "Lens Takip" yakalanmaz.
    if re.search(
        r"\b(?:açıklama|aciklama|satır|satir|kanalımız|kanallarımız|kanalim|kanallar|"
        r"katılın|katilin|tanıtım|tanitim)\b", plain,
    ) or re.search(r"\b[\w-]+\.(?:com|net|org|biz|co|tr|io)\b", plain):
        return False
    if re.search(r"\b(?:bizi|bizi\s+)?takip\s+(?:edin|et|edebilirsiniz|etmeyi)\b|"
                 r"\btakip\s+(?:için|icin)\b|\bkanal\w*\s+takip\b", plain):
        return False
    # Kanalın sabit şablon satırları ("🗓️ 365 Günün En Düşük Fiyatı",
    # "🏪 Onaylı satıcı Amazon ✅", "📢 @kanal #tanıtım", "ℹ️ … sağlandı
    # içerik … içerebilir") ürün adı DEĞİLDİR. Üst başlık addan kırpıldığında
    # bu satırlar alıntıda kalırsa "neden ürün adını silmedi?" görüntüsü
    # doğuyordu; dar kalıp yalnız bu metadata sözlerini hedefler.
    if _QUOTE_META_LINE_RE.search(plain):
        return False
    # Koşul/placeholder satırları da ürün adı sayılmaz: "Prime üyelerine özel",
    # "İkinci El", "Ürün X", "Ürün Adı Pro", "Kalem Set 2. ürün", test notları.
    # ``sıfır`` tek başına placeholder İŞARETİ DEĞİLDİR: gerçek ürün cümlelerinde
    # sık geçiyor ("Sıfır Yanık Garantisi", "Sıfır Km", "Sıfırlanabilir").
    # Eski kalıp satırın TAMAMINI reddediyordu; Philips PerfectCare ütüsünün
    # "… Sıfır Yanık Garantisi …" satırı bu yüzden hiç ad kaynağı olamıyordu
    # (kullanıcı bildirimi: "📦" satırı alıntıda kaldı). Placeholder anlamı
    # YALNIZ kısa/salt satırlarda geçerlidir ("Sıfır", "Ürün X").
    if re.search(
        r"\b(?:ürün|ikinci\s+el|negatif|boş|bozuk|girdiler|politika|korunur)\b", plain,
    ) or re.search(r"\bprime\s+üyelerine\s+özel\b", plain):
        return False
    if re.search(r"\bsıfır\b", plain) and len(plain.split()) <= 4:
        return False
    # Etiket/değer biçimindeki zaman satırı ürün adı değildir:
    # "⏰ Amazon'a göre fırsat bitişi: 27.11.2026 23:55". Satırın KENDİ başlığı
    # (etiket + ilk değer) ile karşılaştırıldığında birebir eşleşiyordu ve
    # ``title_source_lines`` ikinci bir "ad kaynağı" sanıp her şeyi
    # belirsizleştiriyordu (DeFacto vakası). Yalnız bu iki dar söz aranır.
    if re.search(r"\b(?:bitiş\w*|bitis\w*|başlangıç|baslangic|son\s+tarih|kalan\s+süre)\b.*[:=]",
                 plain):
        return False
    if re.search(r"\b(?:itibarıyla|itibariyla|itibaren)\b", plain):
        return False
    if PRICE_RE.search(raw) or _URL_RE.search(raw) or _MENTION_RE.search(raw) \
            or _META_WORDS_RE.search(norm(raw)) \
            or _COUPON_CODE_CONTEXT_RE.search(norm(raw)):
        return False
    if tolerant:
        # Yalnız SON koşullar gevşetilir: ``%100``/aralık yüzdesi gibi bir söz
        # adın parçasıysa satır elenmez, kırpma/bitişik-yüzde toleranslı kelime
        # eşleşmesi aranır (``_compare_tokens`` bitişik yüzdeyi düşürür).
        # Yüzde tek başına burada geçerli DEĞİLDİR: eşleşme olmadan yalnız
        # "%50 indirim" satırı zaten başlıkla eşleşmez.
        return _line_tokens_match_title(raw, title, prefix_only=False)
    if _PERCENT_RE.search(raw):
        # Yüzde TEK BAŞINA reddetme nedeni DEĞİLDİR: kaynak ürün adına oran
        # ekleyebiliyor (``… Koltuk Altı,%88 Doğal İçerik …``) ve üst satırda
        # oran yok. Oran sözleri atıldıktan sonra kalan sözler adla BİREBİR
        # aynıysa satır yine de üst satırdaki adın kendisidir (bilgi kaybı yok:
        # ad zaten üst satırda yazılı). Farklı söz varsa reddedilir.
        return _words_without_yuzde(raw) == _words_without_yuzde(title) \
            and bool(_words_without_yuzde(raw))
    raw_words = _quote_line_tokens(raw)
    title_words = [norm(word) for word in _TOKEN_RE.findall(title)]
    return bool(raw_words) and raw_words == title_words


_SYMBOL_ONLY_RE = re.compile(r"[^\w]+", re.UNICODE)


def _line_is_edge_title_variant(raw: str, product_title: str) -> bool:
    """Satır, üst satırdaki adın emoji/harf dışı ekler dışında AYNISI mı?

    ``Amazon Platinum - Amazon İndirimleri - Depo Fırsatları`` satırı gibi
    kanal imzaları, addaki ortak kelimeler (amazon, fırsatları) yüzünden
    kelime önekine takılabiliyordu. Bu kontrol, satırın harf/rakam dizisinin
    üst satırdakiyle BİREBİR aynı olmasını ister (emoji, tire, noktalama
    sayılmaz); ortak kelime yeterli değildir.
    """
    raw_plain = _SYMBOL_ONLY_RE.sub("", norm(raw))
    title_plain = _SYMBOL_ONLY_RE.sub("", norm(product_title))
    return bool(raw_plain) and len(raw_plain) >= 8 and raw_plain == title_plain


def _words_start_with(words: Sequence[str], prefix: Sequence[str]) -> bool:
    """``words``, kelime bazında ``prefix`` ile başlıyor mu? (boş prefix: hayır)"""
    return bool(prefix) and len(words) >= len(prefix) and list(words[:len(prefix)]) == list(prefix)


def _strip_quote_prefix(raw: str) -> str:
    """Satırın başındaki emoji/etiket ve FİYAT: ``⚡ Tapo C200 …`` → ``Tapo C200 …``.

    Kaynak şablonları ürün satırını ``⚡``/``📦``/``🛍️`` ile işaretler. Alıntıda
    bu emoji ürün adının parçası değildir; satır silinince bilgi kaybı olmaz.

    Bazı şablonlar adı fiyatla aynı satıra yazıyor (``⚡ 2.997 TL - Koorui
    E1512A …``): adın KENDİSİNİ çıkarmak için fiyat öneki de atılır. Çağıran
    bu sonucu yalnızca "satırın adı bu mu" kararında kullanır; satırın fiyat
    taşıdığı bilgisi ayrıca (``PRICE_RE``) korunur.
    """
    return _LEAD_TRIM_RE.sub("", _SYMBOL_RE.sub(" ", raw)).strip()


def _strip_price_prefix(raw: str) -> str:
    """Satırın başındaki fiyat: ``⚡ 2.997 TL - Koorui …`` → ``Koorui …``.

    Bazı şablonlar adı fiyatla AYNI satıra yazıyor. Bu yardımcı yalnız "satırın
    adı bu mu" kararlarında kullanılır; satır fiyat taşıdığı için alıntıdan yine
    silinmez (``quotes.py`` fiyat satırını koşulsuz korur). Fiyat dışında metin
    kalmıyorsa satır olduğu gibi döner.
    """
    text = (_strip_quote_prefix(raw) or "").strip()
    if not text:
        return text
    match = PRICE_RE.match(text)
    if not match:
        return text
    tail = text[match.end():].lstrip(" -–—:|•·,")
    return tail if _TOKEN_RE.search(tail) else text


def _strip_trailing_ellipsis(text: str) -> str:
    return (text or "").rstrip().rstrip("…").rstrip(" ,.;:-–—|").strip()


_YUZDE_TOKEN_RE = re.compile(r"%\s*\d+")


def _tokens_without_yuzde(text: str) -> list[str]:
    """``_compare_tokens`` eşdeğeri, oran sözleri atılmış (``%88``)."""
    return [token for token in _compare_tokens(_YUZDE_TOKEN_RE.sub(" ", text or ""))
            if "%" not in token]


def _words_without_yuzde(text: str) -> list[str]:
    """Satır sözlerinden ``%88`` gibi oranları at (konumlu, söz üretmez)."""
    return [norm(word) for word in _TOKEN_RE.findall(_YUZDE_TOKEN_RE.sub(" ", text or ""))]


def _quote_title_fragment(raw: str, line_title: str, product_title: str) -> bool:
    """Satır başlığın KIRPILMIŞ hâli mi (``başlık…``)?

    Kaynak, üst satıra sığdırmak için ürün adını keser (``… Bebek Ağlaması
    Tespiti…``). Tam eşitlik arayan eski kural bu satırı silmiyordu; alıntıda
    üst satırın aynısı ikinci kez duruyordu. Kesme mekanizması yalnız TEK YÖNLÜ
    kabul edilir: satır, üst satıra yazılan adın ÖNEKİ olmalı; fazladan söz
    taşıyan satır (ürün listesi devamı) silinmez.
    """
    raw_words = _quote_line_tokens(raw)
    title_words = [norm(word) for word in _TOKEN_RE.findall(product_title)]
    if len(raw_words) < 2 or not title_words or len(raw_words) > len(title_words):
        return False
    if raw_words != title_words[:len(raw_words)]:
        return False
    # Satırda kırpma izi olmalı ("…" ya da "..."): aksi halde başka bir ürünün
    # kısa adı da önek sayılırdı.
    return "…" in raw or "..." in raw


def _segments_are_product_text(segments: Sequence[str], line_title: str) -> bool:
    """Bölünmüş satırın her parçası temiz ürün metni mi (ilk parça ad)?

    Fiyat, URL, bahis/CTA, kanal imzası ya da metadata taşıyan parça varsa
    satırın TAMAMI silinemez (bilgi kaybı olur): çağıran ``False`` alır.
    """
    first = _quote_line_tokens(segments[0])
    expected = _quote_line_tokens(line_title) or _quote_line_tokens(_strip_quote_prefix(segments[0]))
    if not first or first != expected:
        return False
    # İLK parça da KATI ürün süzgecinden geçmeli. Eski hâlde yalnız "satırın
    # sözleri ``line_title`` ile aynı mı" bakılıyordu; çoklu paylaşım rozeti
    # ("📌 3 kere paylaşıldı: A | B | C") ``|`` ile bölününce ilk parçası
    # ``line_title``a eşit çıkıyor ve rozet "ürün adı satırı" sayılıyordu.
    # Rozet hedef listesine girince ``title_source_lines`` belirsizleşiyor
    # (2 hedef) ve GERÇEK ad satırı hiç silinmiyordu (Sleepy/Bingo/Molfix6).
    if not _line_is_strict_product(segments[0], line_title):
        return False
    for part in segments:
        if PRICE_RE.search(part) or _URL_RE.search(part) or _cta_or_meta(part) \
                or _QUOTE_META_LINE_RE.search(norm(part)):
            return False
    return True


def _line_is_quote_title(raw: str, line_title: str, product_title: str) -> bool:
    """Alıntıdan silinebilir ürün adı satırı mı? (tam eşleşme ya da kırpılmış önek)

    ``_line_is_strict_product`` kararı DEĞİŞTİRİLMEZ; yalnız iki durumda
    gevşetilir: satırın başındaki emoji (``⚡``/``📦``) ve üst satıra sığdırma
    için kesilmiş ad (``başlık…``). İkisi de bilgi kaybı yaratmaz: satırın
    taşıdığı tüm sözler üst satırda zaten yazıyor.

    Satırın "ürün adı" sayılması için ``_line_is_strict_product`` kuralı
    yine de koşulur; ancak satır üst satırda yazandan FAZLA söz taşıyorsa
    (kırpılmış üst satır + ``İç Mekan Wi-Fi Güvenlik Kamerası``) birebir
    eşitlik aranmaz: satırın ÖNEKİ üst satırla aynı olmalı ve satırın kendi
    başlığı (``line_title``) satırın sözlerini tam tüketmelidir. Böylece
    ``📦 Selpak …`` gibi emojili satırlar da eşleşir.
    """
    if _line_is_strict_product(raw, line_title):
        return True
    # ``|``/``•`` ile bölünmüş satır: kaynak şablonu adı ve özellik listesini
    # ayırıyor ve ``line_title`` yalnız İLK parça oluyor ("ASUS PRO H810T-CSM
    # Intel LGA1851 ITX Anakart | Intel H810 LGA1851 DDR5 … Lisansı!"). Katı
    # kural tüm satırın sözlerini adla birebir karşılaştırdığı için reddediyor.
    # Satırın TÜM parçaları temiz ürün metniyse (fiyat/URL/CTA/kanal imzası
    # yok) ve ilk parça adın kendisiyse satır ad kaynağıdır.
    segments = _segments(raw)
    if len(segments) > 1 and _segments_are_product_text(segments, line_title):
        return True
    if not product_title or is_generic_title(raw) or _is_noise(line_title):
        return False
    # Satır, üst satıra YAZILAN addan UZUNSA ve tam adı taşıyorsa kaynaktır:
    # üst satır tavanda kesilmiştir (``… Kapsül Kahve 18`` vs ``… 18 Adet``).
    # Kırpılmış ``line_title`` katı kuralı geçemediği için bu kontrol gerekir.
    # Üst satırla AYNI satır buraya girmez (``🔥 başlık`` gibi CTA/kısa
    # satırlar kaynak sanılmasın): satır adı gerçekten UZATMALI.
    if (len(_quote_line_tokens(raw)) > len(_quote_line_tokens(line_title))
            and _line_tokens_match_title(raw, product_title, prefix_only=False)
            and _line_is_strict_product(raw, raw)):
        return True
    stripped = _strip_quote_prefix(raw)
    if _line_is_strict_product(stripped, line_title):
        return True
    # ``line_title`` üst başlık için KIRPILMIŞ olabilir (56 sözlük ad → 55 söz);
    # katı kural satırın son sözünü ("Adet") tüketemez. Satırın sözleri
    # ``line_title``ın öneki + ürün son eki ise ("… Paketi 124" → "… 124 Adet")
    # satır yine de ad kaynağıdır. Yalnız ``line_title`` öneki tutuyorsa ve
    # satır temiz ürün metniyse (fiyat/URL/CTA/rozet yok) kabul edilir.
    if (_line_tokens_match_title(stripped, line_title, prefix_only=True)
            and _line_is_strict_product(stripped, _strip_trailing_ellipsis(stripped))
            and not _cta_or_meta(stripped)):
        extra = len(_quote_line_tokens(stripped)) - len(_quote_line_tokens(line_title))
        if 0 < extra <= 3:
            return True
    # Alıntı satırı ``line_title`` ile AYNI sözleri taşıyor ama ARADA bir yüzde/
    # oran sözü var (``… Koltuk Altı,%88 Doğal İçerik …`` ↔ üst satır ``… Koltuk
    # Altı, Doğal İçerik …``). Satır üst başlığa söz EKLEMİYOR; yalnız kaynağın
    # yazdığı oran farkı. Üst satır zaten aynı adı taşıdığı için satır mükerrerdir.
    if (_line_is_strict_product(stripped, _strip_trailing_ellipsis(stripped))
            and not _cta_or_meta(stripped)
            and _words_without_yuzde(stripped) == _words_without_yuzde(line_title)):
        return True
    # Fiyat önekli ad satırı (``⚡ 2.997 TL - Koorui …``): fiyat atılınca satır
    # üst satırdaki adın kendisidir. Satır yine de fiyat taşıdığı için
    # alıntıdan silinmez (bkz. ``quotes.py``); bu yalnız "kaynak bu mu" bilgisi.
    price_stripped = _strip_price_prefix(raw)
    if price_stripped != stripped and _line_is_strict_product(price_stripped, line_title):
        return True
    if not _line_is_strict_product(stripped, _strip_trailing_ellipsis(line_title)):
        return False
    if _line_is_edge_title_variant(raw, product_title):
        return True
    return _quote_title_fragment(stripped, _strip_trailing_ellipsis(product_title))


def _line_is_quote_source(raw: str, line_title: str, product_title: str) -> bool:
    """Satır, üst satıra yazılan adın kaynağı mı? (bkz. ``_line_is_quote_title``)"""
    return _line_is_quote_title(raw, line_title, product_title)


def title_source_line(
    text: str, hints: Sequence[str] = (), limit: int = 160, title: str = "",
    source_name: str = "",
) -> tuple[int, str, str] | None:
    """``extract_title`` başlığı TEK bir satırdan güvenle çıkardıysa o satırı ver.

    Alıntıdaki ürün adı satırını silmek için kullanılır (bk. ``quotes.py``
    ``quoted_detected_line_spans``). "Garanti" koşulu: yalnızca karar kesinse
    ``(satır no, ham satır, başlık)`` döner; aksi halde ``None``. Kesin saymak
    için:

    * özel yol (katalog fiyatı / numaralı ürün bloğu) devreye girmemeli,
    * seçilen satır `` | ``/`` — `` ile parçalara bölünmemeli, başlık komşu
      satırlarla genişletilmemeli ve kırpılmamalı,
    * satırda fiyat/URL/etiket/yüzde/kupon kodu/metadata olmamalı,
    * ileti içinde BAŞKA bir ürün adı satırı olmamalı (``Pamuk Havlu /\n
      100 TL / Cam Bardak / 200 TL`` gibi çok ürünlü listeler korunur).

    İki çalışma biçimi vardır:

    ``title`` boş (geriye dönük): en yüksek puanlı satır kazanır ve o satır
    katı ürün adı olmalıdır (eski davranış birebir aynı).

    ``title`` dolu (üretim): üst satıra GERÇEKTEN yazılan ad verilir. Hedef,
    o adın kendisini taşıyan satırdır:

    * tam eşleşme,
    * baştaki emoji (``⚡``/``📦``) düşünce eşleşme,
    * üst satır için KIRPILMIŞ ad (``… Tespiti…``) → alıntıdaki TAM ad satırı
      (yalnız tek yönlü önek; fazladan söz taşıyan satır silinmez).

    Bu biçimde "en yüksek puan" koşulu aranmaz: kaynak şablonu üstte
    ``₺899 — Ürün …`` biçiminde bir başlık satırı da taşıyabilir ve o satır
    (fiyat içerdiği için) silinemez; hedef yine de tek ve kesindir. Bunun
    yerine hedefin TEK olması ve ona rakip BAŞKA bir ürün adı satırı
    bulunmaması aranır. Rakip sayılmayanlar: fiyat taşıyan satırlar (üst
    başlık/preamble), kanalın kendi adı (``source_name``) ve metadata
    satırları (``_line_is_strict_product`` zaten eler).

    Böylece emin olunmayan satır alıntıda kalır; hiçbir ürün bilgisi
    tespit edilmeden silinmez.
    """
    if _title_handle_special(text, hints, limit) is not None:
        return None
    lines = (text or "").split("\n")
    entries = _title_collect_entries(lines, _title_hint_tokens(hints))
    if not entries:
        return None

    wanted = _strip_trailing_ellipsis(title)
    if wanted:
        targets = _title_quote_targets(entries, wanted, source_name)
        # FİYAT taşımayan adaylar arasında TEK satır varsa o kesindir: fiyat
        # satırı (``₺899 — …``) alıntıdan zaten silinmez (``quotes.py`` fiyat
        # satırını korur), belirsiziği o yaratmamalı.
        free = [item for item in targets if not PRICE_RE.search(item[3])]
        if len(free) == 1:
            targets = free
        if len(targets) != 1:
            return None
        target = targets[0]
        if _competitor_product_lines(entries, target, source_name):
            return None
        index, line_title, raw = target[1], target[2], target[3]
        if _title_extend_with_neighbors(line_title, index, lines) != line_title:
            return None
        # Üst satıra yazılan ad sığdırma/kırpma yüzünden kısa olabilir; satır
        # o adla BAŞLAMALI (kelime bazında, tek yönlü).
        if not _words_start_with(_quote_line_tokens(raw), _quote_line_tokens(wanted)):
            return None
        if len(_segments(raw)) != 1:
            # ``|`` ile bölünmüş satırda ilk parça adın tamamıysa (``ASUS PRO … |
            # Intel H810 … Lisansı!``) satır kaynaktır.
            segments = _segments(raw)
            if not (len(segments) > 1 and _line_tokens_match_title(segments[0], wanted, prefix_only=True)):
                return None
        return index, raw, line_title

    strict = [item for item in entries if item[0] >= 1.0 and _line_is_strict_product(item[3], item[2])]
    if len(strict) != 1:
        return None
    entries.sort(key=lambda item: (-item[0], item[1]))
    score, index, line_title, raw = entries[0]
    if score < 1.0 or (len(entries) > 1 and entries[1][0] >= score) \
            or (index, line_title) != (strict[0][1], strict[0][2]):
        return None
    if _title_extend_with_neighbors(line_title, index, lines) != line_title:
        return None
    if _title_finalize(line_title, limit) != line_title or len(_segments(raw)) != 1:
        return None
    return index, raw, line_title


def _line_word_identical(raw: str, product_title: str) -> bool:
    """Satırın kelimeleri üst satırdaki adın kelimeleriyle AYNI mı?

    ``⚽ DeFacto …`` + alıntıdaki ``📦 DeFacto …``: emoji dışında tek söz
    farkı yoktur. Karşılaştırma tam eşitliktir; ``_line_is_quote_source`` gibi
    kırpılmış önek/parça toleransları burada UYGULANMAZ. Böylece
    ``Pamuk Havlu`` / ``Cam Bardak`` gibi iki ayrı ürün satırı "aynı adın
    kopyası" sayılmaz (o durumda hiçbir satır silinmez).
    """
    raw_words = _quote_line_tokens(raw)
    title_words = [norm(word) for word in _TOKEN_RE.findall(product_title or "")]
    if not raw_words or not title_words:
        return False
    if raw_words == title_words:
        return True
    # ``|``/``•`` ile bölünmüş satırda İLK parça adın tamamı olabilir
    # ("ASUS PRO H810T-CSM … Anakart | Intel H810 LGA1851 … Lisansı!"). Üst
    # satırdaki ad ilk parçayla birebir aynıysa satır adın kaynağıdır; kalan
    # parçalar özellik listesidir ve alıntıda tekrar etmemeli.
    segments = _segments(raw)
    if len(segments) > 1:
        first_words = _quote_line_tokens(segments[0])
        return bool(first_words) and first_words == title_words
    return False


def _line_word_matches_title(raw: str, product_title: str, *, prefix_only: bool = True) -> bool:
    """Satırın SÖZLERİ üst satırdaki adla aynı mı (kırpma toleranslı)?

    ``_line_tokens_match_title`` ile aynı karşılaştırma, fakat satırın tüm
    sözleri ürün adı sayılır: fiyat/URL/metadata/CTA yok, emoji dışında tek
    fark kırpma. Tüm anlamsal süzgeçler (ürün/ikinci el placeholder'ı, kanal
    tanıtımı, fiyat/URL/yüzde/kupon/metadata) aynen
    ``_line_is_strict_product`` içinde kalır; yalnız son "kelimeler birebir
    aynı" koşulu gevşetilir. Karar yine TEK satıra bağlıdır.
    """
    if not product_title or len(product_title.split()) < 2:
        return False
    if is_generic_title(raw) or not _line_is_strict_product(raw, product_title, tolerant=True):
        return False
    return _line_tokens_match_title(raw, product_title, prefix_only=prefix_only)


def _title_quote_targets(
    entries: Sequence[tuple[float, int, str, str]], wanted: str, source_name: str = "",
) -> list[tuple[float, int, str, str]]:
    """Üst satırdaki adı güvenle andıran adaylar (kanal imzası elenmiş).

    Dönen liste HENÜZ kesin değildir: birden çok farklı satır üst satırdaki adı
    andırıyorsa hangisinin silineceği belirsizdir. Kesinlik kararını
    ``title_source_lines`` (birebir kopya çiftlerini çözer) ve
    ``title_source_line`` (tek hedef ister) verir.

    İki kademe: (1) ``_line_is_quote_source`` (katı, mevcut davranış),
    (2) satırın TÜM sözleri adla (kırpma toleranslı) aynı
    (``_line_word_matches_title``). İkinci kademe yalnız ad satırının
    ``%``/model kodu gibi bir söz yüzünden katı süzgeçten düştüğü hâllerde
    devreye girer; satır emin değilse hiçbir şey silinmez.
    """
    # KANAL İMZASI hedef değildir: ``indirimalarmi Sıcak Fırsatlar`` gibi
    # yalnız kanal sözlerinden oluşan satır, ad metniyle kelime öneki paylaştığı
    # için katı süzgeçten geçebiliyor. Bu satır silinse kanal imzası kaybolur ve
    # asıl ad satırı alıntıda kalır.
    def raw_of(item: tuple[float, int, str, str]) -> str:
        return item[3]

    def _is_quote_exact(item: tuple[float, int, str, str], wanted_title: str) -> bool:
        return _line_word_identical(item[3], wanted_title)

    def _is_price_prefixed_source(item: tuple[float, int, str, str]) -> bool:
        """Fiyat önekli ad satırı (``⚡ 2.997 TL - Koorui …``) kaynak mı?

        Ad satırında fiyat da var; satır alıntıdan SİLİNMEZ (fiyat kuralı) ama
        üst satırdaki adın kaynağı olduğu kesinleşmeli ki ``title_source_lines``
        doğru satırı bildirsin. Baştaki fiyat atılınca satır adın kendisidir.
        """
        stripped = _strip_price_prefix(item[3])
        if stripped == _strip_quote_prefix(item[3]):
            return False
        return (_line_is_strict_product(stripped, _strip_price_prefix(item[2]))
                and not _is_channel_signature(item[3]))

    def _is_source(item: tuple[float, int, str, str]) -> bool:
        """Satır üst satırdaki adın kaynağı mı? (puan kapısı YOK)

        Puan eşiği (≥1.0) üst başlık SEÇİMİ için anlamlıdır; "bu satır üst
        satırdaki adın kaynağı mı" sorusu için değil. Çok uzun bir ürün adı
        uzunluk cezası yüzünden eksi puan alabiliyor (Thrustmaster: ``-2.5``)
        ve satır hiç hedef sayılmıyordu. Kural yine katı: satır, üst satıra
        YAZILAN adın kendisini taşımalı.
        """
        return ((_line_is_quote_source(item[3], item[2], wanted)
                 and not _is_channel_signature(item[3]))
                or _is_price_prefixed_source(item))

    targets = [item for item in entries if _is_source(item)]
    if not targets:
        # Katı süzgeç, ad satırı ``%``/model kodu gibi bir söz taşıdığında
        # hiçbir satırı hedef göstermez (``Streci %100 Polietilen``). O zaman
        # SÖZLERİ adla birebir aynı olan (kırpma toleransı olmayan) satırlar
        # hedef sayılır; kırpılmış adın toleransı ikinci kademededir.
        targets = [item for item in entries
                   if item[0] >= 1.0 and _line_word_matches_title(item[3], wanted, prefix_only=False)
                   and not _is_channel_signature(item[3])]
    # Kanal İMZASI hiçbir kademede hedef değildir. ``source_name`` verilmediğinde
    # (canlı akışta kaynak adı çoğu zaman yok) ``Amazon Platinum - Amazon
    # İndirimleri - Depo Fırsatları`` gibi satırlar ad sözlerini paylaştığı için
    # hedef listesine girebiliyor ve GERÇEK ad satırıyla birlikte belirsizlik
    # doğuruyordu (Philips PerfectCare: 📦 satırı silinmiyordu).
    targets = [item for item in targets
               if not _is_channel_signature(raw_of(item)) or _is_quote_exact(item, wanted)]
    # Kanalın kendisi de üst satırdaki adı taşıyabilir (kaynak adı satırı);
    # ``source_name`` verildiğinde o satır hedef DEĞİLDİR.
    source = norm(source_name).strip(" .,:;!-") if source_name else ""
    if source:
        targets = [item for item in targets
                   if norm(_strip_trailing_ellipsis(item[3])).strip(" .,:;!-") != source]
    return targets


# Kaynak/izleme BAŞLIĞI: "Akakçe Takip Bildirimi", "Fiyat Alarmı", "Stok
# Bildirimi". Ürün adı değildir ama alıntıdaki TEK içerik satırıysa silinmesi
# bilgi kaybıdır (kullanıcı: "alıntıda mesaj kalmazsa komple kaldır" kuralı
# zaten boşalan alıntıyı atar; burada satır başka bir şeyle birlikte duruyor).
_ALERT_TITLE_RE = re.compile(
    r"\b(?:takip|fiyat|stok|alarm|bildirim)\w*\s+(?:bildirim|alarm|uyarı|takip)\w*\b",
    re.IGNORECASE,
)


_CHANNEL_SIGNATURE_WORDS = frozenset(
    "sadece paylaşım paylasim onemli önemli tek grup sıcak sicak firsatlar fırsatlar "
    "fırsatları firsatlari firsatz "
    "indirimalarmi indirim fırsat firsat kanal kanalı kanali kampanya depo platinum "
    "amazon indirimleri amp tr "
    # Kategori/kanal başlıkları: "Kadın Moda İndirimleri", "Erkek Moda
    # İndirimleri". Bu sözler TEK BAŞINA ürün adı olabilir ("Kadın Çanta");
    # imza sayılmak için satırın TÜM sözlerinin imza sözü olması gerekir.
    "kadın kadin erkek moda "
    # CTA fiilleri: "👉 FIRSATA GİT", "Ürün Linki", "Hemen Bak".
    "git bak incele tıkla tikla al".split()
)


def _is_channel_signature(raw: str) -> bool:
    """Satır yalnız kanal/parola sözlerinden mi oluşuyor?

    ``Fırsatlar (Sadece Paylaşım)``, ``indirimalarmi Sıcak Fırsatlar``,
    ``Amazon Platinum - Amazon İndirimleri - Depo Fırsatları``, ``İNDİRİM &
    FIRSAT TR 🛍| Kampanya & Sıcak Fırsatlar``: bunlar ürün adı değil,
    kaynağın imzasıdır. Ürün sözüyle karışan satır (``Sıcak Fırsat Kettle``)
    buraya GİRMEZ: tüm sözler imza sözlerinden oluşmalı.

    Neden önemli: bu satırlar üst başlık adayı seçildiğinde (kaynak şablonu
    ürün adını uzun/ağır yazdığında imza daha yüksek puan alabiliyor) üst
    satır ``₺6.171 — YAKALA`` gibi anlamsız kalıyor ve TEKRAAR BİRLEŞTİRME
    bütün farklı ürünleri tek bildirimde topluyordu.
    """
    words = [norm(word) for word in _TOKEN_RE.findall(_SYMBOL_RE.sub(" ", raw or ""))]
    words = [word for word in words if word]
    return bool(words) and len(words) <= 8 \
        and all(_is_signature_word(word) for word in words)


# İmza sözlerinin gerçekten gördüğümüz çekim ekleri: "fırsata", "fırsatlar",
# "indirimleri", "modası". Başka ek kırpılmaz.
_SIGNATURE_SUFFIXES = ("lar", "ler", "ta", "te", "a", "e", "ı", "i", "u", "ü", "sı", "si")


def _is_signature_word(word: str) -> bool:
    """Söz kanal imzası sözü mü? Türkçe ÇEKİM eklerini de kabul et.

    ``FIRSAT`` imza sözüdür; şablonun CTA'sı ``FIRSATA GİT`` der (yönelme
    eki). Ekleri kırpıp kökü imza listesinde ararız; böylece "FIRSATA GİT"
    üst başlık olmaz (eskiden ``FIRSATA`` diye kırpılıyordu). Rastgele
    eşleşme olmasın diye yalnız 1-3 harflik bilinen ekler denenir.
    """
    if word in _CHANNEL_SIGNATURE_WORDS:
        return True
    # Yalnız BİLİNEN çekim ekleri kırpılır; "al" → "alarm" gibi rastgele
    # eşleşmeler olmasın ("alarm", "kadınlar" imza DEĞİLDİR). Ek uzunluğu
    # kadar kırpılır: "fırsat"+"a" → "fırsat".
    for suffix in _SIGNATURE_SUFFIXES:
        if word.endswith(suffix) and len(word) > len(suffix) + 3 \
                and word[:-len(suffix)] in _CHANNEL_SIGNATURE_WORDS:
            return True
    return False


def _is_channel_signature_title(raw: str) -> bool:
    """Üst başlık için imza sayılan satır: kanal imzası ya da kanal ana hatı.

    ``_is_channel_signature`` tek başına yetmez: şablon imzayı `` | ``
    ayırıcıyla birleştirebiliyor (``İNDİRİM &amp; FIRSAT TR 🛍| Kampanya &
    Sıcak Fırsatlar`` → ilk parça ``İNDİRİM &amp; FIRSAT TR 🛍``) ve bu parça
    imza sözleri dışında söz taşımaz. Başlık SEÇİMİNDE daha geniş olan bu
    kural kullanılır; satır silme kararı yine ``_is_channel_signature``.
    """
    if _is_channel_signature(raw):
        return True
    for part in _segments(raw):
        if _is_channel_signature(part):
            continue
        words = [norm(word) for word in _TOKEN_RE.findall(_SYMBOL_RE.sub(" ", part))]
        words = [word for word in words if word]
        if not words or not all(word in _CHANNEL_SIGNATURE_WORDS for word in words):
            return False   # en az bir parça "bilinmeyen" → imza değil
    return True


def _title_looks_unstable(title: str, wanted: str, limit: int = 160) -> bool:
    """Üst satırdaki ad, alıntıdaki kaynak satırla BİREBİR eşleşemeyecek kadar
    oynak mı? (kırpma toleranslı ikinci kademe için ön koşul)

    İmzalar: ad ``…``/``...`` ile bitiyor, ad içinde kapanmamış parantez var
    (``… (1 x 40``), ya da ad ``limit``e yakın/aşkın (``… Meyve ve Sebze…``).
    Kesik/oynak görünmeyen kısa adlar (``Ürün X``, ``iPhone 15``,
    ``Kalem Set 2. ürün``) bu kademeye girmez. (Eski ``%`` + model kodu
    imzası kaldırıldı: o adlar artık birinci kademede birebir bulunuyor;
    bkz. ``_line_is_strict_product(tolerant=True)``.)
    """
    if not wanted:
        return False
    if (title or "").rstrip().endswith(("…", "...")):
        return True
    if re.search(r"\([^)]*$", wanted):
        return True
    return len(wanted) >= limit - 8


def _title_quote_targets_tolerant(
    entries: Sequence[tuple[float, int, str, str]], wanted: str, source_name: str = "",
) -> list[tuple[float, int, str, str]]:
    """Katı süzgeci geçemeyen ama SÖZLERİ adla aynı olan aday satırlar.

    ``_title_quote_targets`` yalnız ``_line_is_quote_source``ten geçenleri
    döndürür; ad satırı ``%100``/model kodu gibi bir söz taşıdığında oradan
    düşer. Burada satırın tüm sözleri (fiyat/URL/CTA yok) üst satırdaki adla
    kırpma toleransıyla karşılaştırılır. Karar yine çağıranda: tek satır
    eşleşmeli ve rakip ürün adı bulunmamalı.
    """
    targets = [item for item in entries
               if item[0] >= 1.0 and _line_word_matches_title(item[3], wanted)]
    source = norm(source_name).strip(" .,:;!-") if source_name else ""
    if source:
        targets = [item for item in targets
                   if norm(_strip_trailing_ellipsis(item[3])).strip(" .,:;!-") != source]
    return targets


def title_source_lines(
    text: str, hints: Sequence[str] = (), limit: int = 160, title: str = "",
    source_name: str = "",
) -> list[tuple[int, str, str]]:
    """Alıntıdaki TÜM güvenilir ad kaynağı satırları (bkz. ``title_source_line``).

    ``title_source_line`` tek satırla çalışır ve kaynak şablonu adı iki satıra
    yazdığında (üst ``⚽`` satırı + alıntıdaki ``📦`` satırı) belirsizlik sayıp
    ``None`` dönüyordu; alıntıda ad kalıyordu. Burada aynı adı taşıyan kopyalar
    birlikte döner. Kurallar ``title_source_line`` ile aynıdır:

    * özel yol devreye girmemeli, rakip başka bir ürün adı satırı olmamalı,
    * her satır adla (kelime bazında) BAŞLAMALI, komşularla genişletilmemeli
      ve `` | ``/`` — `` ile parçalanmamalı,

    tek fark: aynı adı taşıyan birden çok satır hedef sayılır. ``title`` boşsa
    eski (tek satır) davranışı korunur.
    """
    if _title_handle_special(text, hints, limit) is not None:
        return []
    lines = (text or "").split("\n")
    entries = _title_collect_entries(lines, _title_hint_tokens(hints))
    if not entries:
        return []
    wanted = _strip_trailing_ellipsis(title)
    if not wanted:
        single = title_source_line(text, hints, limit)
        return [single] if single else []
    targets = _title_quote_targets(entries, wanted, source_name)
    # Aynı adın BİREBİR kopyaları (emoji dışında tek söz farkı yok) birlikte
    # hedeftir: ``⚽ DeFacto …`` + alıntıdaki ``📦 DeFacto …``. Kopya olmayan
    # başka bir hedef varsa (``Pamuk Havlu`` + ``Cam Bardak``) belirsizlik
    # sürer: hiçbiri silinmez.
    picked = _title_pick_sources(targets, wanted, lines, entries, source_name, exact_only=True)
    if not picked and _title_looks_unstable(title, wanted, limit):
        # İKİNCİ KADEME: üst satıra sığdırma/kırpma yüzünden ad hiçbir satırla
        # birebir aynı değil (``…HyperSpeed…``, ``Natürel %10-12``,
        # ``… (1 x 40`` ↔ ``… (1 x 40 Adet)``). Yalnız ad GERÇEKTEN kesik
        # görünüyorsa (``…`` ile bitiyor, parantezi kapanmamış ya da kaynak
        # satır ``limit``i aşıyor) denenir: kırpma toleranslı kelime
        # eşleşmesi + TEK satır koşulu.
        tolerant = _title_quote_targets_tolerant(entries, wanted, source_name)
        picked = _title_pick_sources(tolerant, wanted, lines, entries, source_name, exact_only=False)
    if not picked and wanted:
        # ÜÇÜNCÜ KADEME: ad, fiyatla birlikte TEK bir satırda duruyor
        # (``₺2.786 — Einhell …``, ``₺4.160 — Razer …``). Bu satır fiyat
        # taşıdığı için alıntıdan SİLİNMEZ; burada yalnız "üst satırdaki adın
        # kaynağı bu satırdır" bilgisi kesinleşir. Fiyatın kendisi üst satırda
        # zaten yazıyor olduğundan bilgi kaybı olmaz.
        picked = _title_cost_line_sources(lines, wanted, source_name, entries)
    if not picked:
        # ÜÇÜNCÜ KADEME: üst satıra yazılan ad fiyatla birlikte TEK bir satırda
        # duruyor (``₺138 — Çiftçi Nohut 1 Kg``). O satır silinmez (fiyat da
        # taşır) ama üst satırın kaynağı olduğu KESİNLEŞİR: bu bilgiyi
        # ``_title_source_line_indexes`` kullanır. Burada dönen satır "silinecek"
        # anlamına gelmez; ``quotes`` fiyat satırını korur.
        picked = _title_cost_line_sources(lines, wanted, source_name, entries)
    return picked


def _title_pick_sources(
    targets: Sequence[tuple[float, int, str, str]], wanted: str, lines: list[str],
    entries: Sequence[tuple[float, int, str, str]], source_name: str, *, exact_only: bool,
    self_limit: int = 160,
) -> list[tuple[int, str, str]]:
    """``targets`` içinden üst satırdaki adın kaynaklarını seç (tek kademe).

    ``exact_only`` doğruyken yalnız BİREBİR kopya satırlar (eski davranış
    birebir korunur), yanlışken üst satır için KIRPILMIŞ/TAM adı taşıyan tek
    satır (toleranslı kelime eşleşmesi). Yarışan farklı adaylar varsa hiçbiri
    silinmez (belirsizlik korunur).
    """
    if exact_only:
        # FİYAT satırı (``₺899 — Tapo …``) adın kopyası gibi görünse de alıntıdan
        # zaten silinmez; onu "kopya" saymak gerçek kopyayla (``⚡ Tapo …``)
        # belirsizlik yaratıp HİÇBİR satırın silinmemesine yol açıyordu.
        # Fiyat taşıyan adaylar yalnız "kaynak" bilgisi için tutulur.
        chosen: list[tuple[float, int, str, str]] = []
        free = [item for item in targets if not PRICE_RE.search(item[3])]
        # Fiyat satırı alıntıdan zaten silinmez (``quotes.py``). Yalnız "kaynak
        # bu mu" bilgisi için kullanılır; bu yüzden fiyatlı adayları da aynı
        # yarışa sokarız — ama ÖNCE fiyatsız (silinebilir) adaylara bakarız.
        for pool in (free, list(targets)):
            if not pool:
                continue
            identical = [item for item in pool if _line_word_identical(item[3], wanted)]
            if identical:
                chosen = identical
                break
            tolerant = [item for item in pool
                        if _line_tokens_match_title(item[3], wanted, prefix_only=True)
                        # Fiyat önekli ad satırı (``⚡ 2.997 TL - Koorui …``):
                        # fiyat atılınca satırın kendisi üst satırdaki addır.
                        or _line_tokens_match_title(_strip_price_prefix(item[3]), wanted,
                                                    prefix_only=True)
                        # Kaynak adına oran eklemiş olabilir (``…,%88 Doğal
                        # İçerik …`` ↔ üst satır ``…, Doğal İçerik …``); oran
                        # sözleri atılınca satır adın kendisidir.
                        or (_tokens_without_yuzde(item[3]) == _tokens_without_yuzde(wanted)
                            and bool(_tokens_without_yuzde(item[3])))]
            if len(tolerant) > 1:
                # Birden çok satır fiyat önekini atınca adın kendisi oluyorsa
                # (``₺2.997 — Koorui …`` üst satırı + ``⚡ 2.997 TL - Koorui …``)
                # mükerrer olan, üst satır OLMAYAN satırdır: üst satır zaten
                # görünürde ve alıntıdan silinmez. Onu seç.
                index_zero = [item for item in tolerant if item[1] != 0]
                if len(index_zero) == 1:
                    tolerant = index_zero
            if len(tolerant) == 1:
                # Tek toleranslı aday: satır üst satırdaki adın kırpılmış hâlini
                # ya da kuyruk eklenmiş tam hâlini taşır. Rakip ürün kontrolü
                # aşağıda aynen çalışır.
                chosen = tolerant
                break
        if not chosen:
            return []
    else:
        # Kırpılmış ad (``… (1 x 40``) hiçbir satırla birebir aynı değildir;
        # satır adın TAMAMINI ya da kırpılmış hâlini taşır. Yalnız TEK satır
        # toleranslı eşleşiyorsa kabul edilir.
        chosen = [item for item in targets if _line_tokens_match_title(item[3], wanted, prefix_only=True)]
        if len(chosen) != 1:
            return []
    chosen_indexes = [item[1] for item in chosen]
    for item in chosen:
        if _competitor_product_lines(entries, item, source_name, chosen_indexes):
            return []
    picked: list[tuple[int, str, str]] = []
    for item in chosen:
        index, line_title, raw = item[1], item[2], item[3]
        # ``_title_extend_with_neighbors`` farklı bir DÖNÜŞ değeri verdiyse satır
        # komşusuyla birleşiyor demektir. Üst satırdaki ad KIRPILMIŞSA (``…Vlog'lar…``)
        # bu beklenen bir durumdur: satır kırpma artığını taşır ve üst satır zaten
        # sözlerin tamamını yazıyor. Kırpılmamış adlarda eski güvence aynen kalır.
        if not _title_looks_unstable("", wanted, self_limit) \
                and _title_extend_with_neighbors(line_title, index, lines) != line_title:
            continue
        if not (_line_tokens_match_title(raw, wanted, prefix_only=True)
                # Fiyat önekli ad satırı (``⚡ 2.997 TL - Koorui …``).
                or _line_tokens_match_title(_strip_price_prefix(raw), wanted, prefix_only=True)
                # Kaynak adına oran eklemiş (``…,%88 Doğal İçerik …``).
                or (_tokens_without_yuzde(raw) == _tokens_without_yuzde(wanted)
                    and bool(_tokens_without_yuzde(raw)))):
            continue
        # ``|``/``•`` ile bölünmüş satır: kaynak şablonu adı ve özellik listesini
        # ayırıyor (``ASUS PRO … Anakart | Intel H810 … Control Center Express
        # Lisansı!``). İLK parça adın tamamıysa satırın tamamı adı mı taşıyor?
        # Evet — üst satır o adı zaten yazıyor; satır alıntıda tekrar etmemeli.
        # Parçalardan biri adla BAŞLAMIYORSA satır karışık metindir, dokunma.
        segments = _segments(raw)
        if len(segments) > 1 and not _line_tokens_match_title(segments[0], wanted, prefix_only=True):
            continue
        picked.append((index, raw, line_title))
    return picked


def _title_cost_line_sources(
    lines: Sequence[str], wanted: str, source_name: str,
    entries: Sequence[tuple[float, int, str, str]],
) -> list[tuple[int, str, str]]:
    """Üst satırdaki adı FİYATLA birlikte taşıyan tek satırı bul.

    ``₺138 — Çiftçi Nohut 1 Kg`` / ``₺2.689 — Philips Baristina …``: kaynak
    şablonu adı fiyatla aynı satıra yazıyor. Bu satır FİYAT taşıdığı için
    alıntıdan SİLİNMEZ (kullanıcı kuralı: fiyat satırı korunur); burada yalnız
    "üst satırdaki adın kaynağı bu satırdır" bilgisi kesinleştirilir. Emin
    olunmayan satır dönmez: fiyat eki dışındaki sözler adın sözleriyle birebir
    aynı olmalı, başka rakip ürün adı satırı bulunmamalıdır.
    """
    source = norm(source_name).strip(" .,:;!-") if source_name else ""
    title_tokens = _quote_line_tokens(wanted)
    if len(title_tokens) < 2:
        return []
    picked: list[tuple[int, str, str]] = []
    for index, raw in enumerate(lines):
        stripped = (raw or "").strip()
        if not stripped:
            continue
        if source and norm(_strip_trailing_ellipsis(stripped)).strip(" .,:;!-") == source:
            continue
        # Satırın ad metni: emoji ve fiyat eki dışında kalan sözler.
        # Yalnız FİYAT taşıyan satır: bu kademenin varlık sebebi fiyatla aynı
        # satırda duran addır. Fiyatsız satırlar üstteki iki kademede çözülür.
        if not PRICE_RE.search(stripped):
            continue
        plain = _title_line_plain(stripped)
        if not plain or is_generic_title(stripped) or _is_noise(plain):
            continue
        if _line_tokens_match_title(plain, wanted, prefix_only=True):
            picked.append((index, stripped, plain))
    if len(picked) != 1:
        return []
    item = picked[0]
    if _competitor_product_lines(entries, (1.0, item[0], item[2], item[1]), source_name, [item[0]]):
        return []
    return picked


def _competitor_product_lines(
    entries: Sequence[tuple[float, int, str, str]],
    target: tuple[float, int, str, str], source_name: str = "",
    same_title_lines: Sequence[int] = (),
) -> list[tuple[float, int, str, str]]:
    """Hedef dışında, silinemeyecek BAŞKA bir ürün adı satırı var mı?

    ``Pamuk Havlu / 100 TL / Cam Bardak / 200 TL`` gibi çok ürünlü listelerde
    hangi satırın üst başlığa ait olduğu belirsizdir; hiçbir satır silinmez.
    Fiyat taşıyan satır (``₺899 — Ürün``), kanalın kendi adı (``source_name``)
    ve metadata satırları rakip sayılmaz: bunlar ürün adı değildir.

    ``same_title_lines`` üst satırdaki adı AYNEN taşıyan öteki kopyaların satır
    numaralarıdır (``⚽ DeFacto …`` + alıntıdaki ``📦 DeFacto …``): aynı adın
    kopyası rakip değildir, ikisi de mükerrerdir.
    """
    source = norm(source_name).strip(" .,:;!-") if source_name else ""
    ignored = set(same_title_lines)
    competitors = []
    for item in entries:
        if item[1] == target[1] or item[1] in ignored:
            continue
        score, _, line_title, raw = item
        if score < 1.0 or not _line_is_strict_product(raw, line_title):
            continue
        if PRICE_RE.search(raw):          # üst başlık / fiyat satırı: ad değil
            continue
        if source and norm(_strip_trailing_ellipsis(raw)).strip(" .,:;!-") == source:
            continue                      # kanal imzası
        # KANAL İMZASI ad değildir: ``indirimalarmi Sıcak Fırsatlar``,
        # ``Fırsatlar (Sadece Paylaşım)`` gibi yalnız kanal/parola sözlerinden
        # oluşan satır. Ürün sözüyle karışan satır (``Sıcak Fırsat Kettle``)
        # bu kalıba girmez; yalnız TÜM sözler imza sözüyse elenir.
        if _is_channel_signature(raw):
            continue
        competitors.append(item)
    return competitors


def analyze(text: str, strike: Sequence[tuple[int, int]] = (),
            hints: Sequence[str] = ()) -> tuple[str, PriceInfo]:
    """(başlık, fiyat bilgisi) — bildirim üst bloğu için."""
    return extract_title(text, hints), extract_price(text, strike)
