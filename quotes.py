"""Alıntıda tespit edilen satırları temizleme (saf).

Kullanıcı istekleri (``clean_quote_duplicates``):

* üst satırda zaten yazan ürün adı ve doğrulanmış tek başına kupon kodu
  satırı alıntıda tekrar durmasın,
* ürün adı üst satıra **sığdırmak için kısaltıldıysa** (``… Tespiti…``) da
  alıntıdaki TAM ad satırı silinsin; baştaki emoji (``⚡``/``📦``) silmeyi
  engellemesin,
* ürün linkini de mükemmele yakın tespit ediyoruz; link/CTA satırı
  (``👉 Ürün Linki 👈``, ``FIRSATA GİT``) da alıntıdan çıkarılabilsin — adres
  bildirimin ``👉 Ürün Linki 👈`` satırına gömülü kalır,
* ürün adında olmadığı sürece ``tanıtım``/``#reklam``/``sağlandı … içerebilir``
  gibi tanıtım yazıları silinsin,
* alıntıda mesaj kalmazsa alıntı tümüyle kalksın.

"Garanti" şartı: yalnızca emin olunan satır silinir; kuşkulu satır AYNEN kalır.
Ürün adı kaynağı KESİN değilse hiçbir satır silinmez. Fiyat satırı
(``💰 117,22 TL``) bilerek KORUNUR: mevcut testler ve doküman "alıntıda fiyat
kalır" davranışını kilitler; yalnız adın/CTA'nın/metadata'nın mükerrer kopyası
çıkarılır.
"""

from __future__ import annotations

import price_filter
import re
from collections.abc import Sequence
from keywords import normalize
from producttitle import _coupon_codes
from sanitize import (
    URL_RE,
    _blank_line_spans,
    _merge_spans,
    _remap_entities,
    _remove_spans,
    _utf16_to_index,
    clean_url,
)
from typing import Any


# ---------------------------------------------------------------------------
# Karar ölçütleri
# ---------------------------------------------------------------------------

# Tek başına kupon kodu satırı (``MODADA250``) — yalnız ``_coupon_codes``
# doğrularsa silinir.
_QUOTE_CODE_LINE_RE = re.compile(r"[A-Z0-9İĞÜŞÖÇ]{4,}")

# Kanalın sabit yönlendirme satırları ("👉 Ürün Linki 👈", "FIRSATA GİT",
# "Aşağıdaki butona tıkla…"). Ürün adı değildir. Yalnız bu CTA sözlerinden
# oluşan (emoji/noktalama dışında başka kelime taşımayan) satır silinir;
# "Tapo C200 Ürün Kılıfı" gibi adlar tek kelime yüzünden bu kurala girmez.
_QUOTE_CTA_WORDS = frozenset("""
    ürün urun ürünü urunu linki linkini linke linkten fırsata firsata fırsatı
    firsati yakala yakalayın yakalayin git gid gidin gidelim buradan
    buraya burayi buradaki aşağıdaki asagidaki aşağıda asagida butona butonu buton
    butondan tıkla tikla tıklayın tiklayin tıklayınız tiklayiniz tıklayiniz al alın
    alin satın satin hemen şimdi simdi incele gör gor kaçırma kacirma kaçırmayın
    kacirmayin kaçır kacir
""".split())

# Kanalın şablon satırları: "Onaylı satıcı Amazon", "Amazon tarafından
# sağlandı içerik", "#tanıtım", "#reklam", "#işbirliği". Ürün adı taşımazlar;
# gönderilmiş bildirim yeniden kaynak olduğunda gövdede kalıyorlardı.
_QUOTE_META_LINE_RE = re.compile(
    r"(?<![\w])(?:sağlandı|saglandı|sağlayıcı|saglayici|içerebilir|icerebilir|"
    r"sponsorlu|sponsor|tanıtım|tanitim|reklam|işbirliği|isbirligi)(?![\w])",
    re.IGNORECASE,
)
# "#tanıtım", "#reklam", "#işbirliği": etiket biçiminde de tanıtımdır.
_QUOTE_META_TAG_RE = re.compile(r"(?<![\w])#(?:tanıtım|tanitim|reklam|işbirliği|isbirligi)(?![\w])",
                                re.IGNORECASE)
_QUOTE_TOKEN_RE = re.compile(r"[^\W_]+(?:['’][^\W_]+)?", re.UNICODE)
# Yalnız emoji/bezemelerden oluşan satır (``👇👇 … 👇👇``).
_QUOTE_SYMBOL_LINE_RE = re.compile(r"^[^\w]+$", re.UNICODE)

# Satırda tıklanabilir bağlantı/etiket olup olmadığını anlamak için.
_QUOTE_LINK_ENTITY_KINDS = frozenset({
    "MessageEntityUrl", "MessageEntityMention", "MessageEntityMentionName",
    "MessageEntityTextMention", "MessageEntityHashtag", "MessageEntityCashtag",
    "MessageEntityEmail", "MessageEntityPhone", "MessageEntityBotCommand",
    "MessageEntityBankCard",
})


def quoted_code_lines(text: str) -> set[str]:
    """Tek başına duran ve ``_coupon_codes`` ile DOĞRULANMIŞ kod satırları.

    ``TERTEMİZ75`` gibi bağlamı olmayan tek satırlar ``_coupon_codes`` tarafından
    tanınmıyorsa "tespit edemedik" sayılır ve SİLİNMEZ (kullanıcı şartı).
    """
    codes = {normalize(code) for code in _coupon_codes(text or "")}
    if not codes:
        return set()
    return {
        line for line in (text or "").splitlines()
        if _QUOTE_CODE_LINE_RE.fullmatch(line.strip())
        and normalize(line.strip()) in codes
    }


def _line_link_urls(text: str, start: int, end: int, entities: Sequence[Any]) -> set[str]:
    """Satıra oturan bağlantıların adresleri (gizli hyperlink + görünür URL)."""
    urls = {clean_url(url).rstrip("/").lower() for url in URL_RE.findall(text[start:end])}
    for entity in entities:
        url = entity.get("url") if isinstance(entity, dict) else getattr(entity, "url", None)
        if not url:
            continue
        offset = entity.get("offset", 0) if isinstance(entity, dict) else getattr(entity, "offset", 0)
        length = entity.get("length", 0) if isinstance(entity, dict) else getattr(entity, "length", 0)
        try:
            e_start = _utf16_to_index(text, int(offset or 0))
            e_end = _utf16_to_index(text, int(offset or 0) + int(length or 0))
        except (TypeError, ValueError):
            continue
        if e_start < end and e_end > start:
            urls.add(clean_url(url).rstrip("/").lower())
    return urls


def _line_has_link(text: str, start: int, end: int, entities: Sequence[Any]) -> bool:
    """Satır tıklanabilir bir bağlantı/etiket taşıyor mu? Öyleyse silinmez."""
    raw = text[start:end]
    if URL_RE.search(raw) or "@" in raw or "#" in raw:
        return True
    for entity in entities:
        if isinstance(entity, dict):
            url = entity.get("url")
            kind = entity.get("type")
            offset, length = entity.get("offset", 0), entity.get("length", 0)
        else:
            url = getattr(entity, "url", None)
            kind = type(entity).__name__
            offset, length = getattr(entity, "offset", 0), getattr(entity, "length", 0)
        if not (url or kind in _QUOTE_LINK_ENTITY_KINDS):
            continue
        try:
            e_start = _utf16_to_index(text, int(offset or 0))
            e_end = _utf16_to_index(text, int(offset or 0) + int(length or 0))
        except (TypeError, ValueError):
            continue
        if e_start < end and e_end > start:
            return True
    return False


def _line_urls(text: str, start: int, end: int, entities: Sequence[Any]) -> set[str]:
    """Satıra oturan GERÇEK adresler (görünür URL ve gizli hyperlink)."""
    return {url for url in _line_link_urls(text, start, end, entities) if url}


def _link_is_carried(text: str, start: int, end: int, entities: Sequence[Any],
                     carried_urls: Sequence[str]) -> bool:
    """Satırdaki HER bağlantı başka yerde (ek/klavye) taşınıyor mu?

    Silinen satır bir adresin TEK taşıyıcısı olmamalıdır. ``carried_urls``
    çağıranın (``composer``) ürün linki eki / gömülü adres kümesidir. Bir URL
    birebir eşleşmiyorsa aynı SİTE (alan adı + yol) yeter: ürün butonu ile
    alıntıdaki gizli link izleme parametreleriyle (tag, ref) farklılaşabilir;
    buton aynı ürün sayfasına gider.
    """
    urls = _line_link_urls(text, start, end, entities)
    if not urls:
        return True
    carried = {clean_url(url).rstrip("/").lower() for url in carried_urls if url}
    return all(_url_carried(url, carried) for url in urls)


def _url_carried(url: str, carried: set[str]) -> bool:
    """``url`` (ya da aynı ürün sayfası/ASIN) ``carried`` kümesinde mi?"""
    key = clean_url(url).rstrip("/").lower()
    if key in carried:
        return True
    base = _url_page(key)
    if base and any(_url_page(item) == base for item in carried):
        return True
    asin = _amazon_asin(key)
    return bool(asin) and any(_amazon_asin(item) == asin for item in carried)


def _amazon_asin(url: str) -> str:
    """Extract an ASIN only from an Amazon product URL."""
    host = re.match(r"(?:https?://)?(?:www\\.)?([^/?#]+)", url or "")
    if not host or not host.group(1).startswith("amazon."):
        return ""
    match = re.search(r"/(?:dp|gp/product)/([a-z0-9]{10})(?:[/?#]|$)", url, re.I)
    return match.group(1).upper() if match else ""


def _url_page(url: str) -> str:
    """Alan adı + yol: izleme sorgusu atılır (``…/dp/B0X?tag=…`` → ``…/dp/b0x``)."""
    match = re.match(r"(?:[a-z]+://)?([^/?#]+)([^?#]*)", url or "")
    if not match:
        return ""
    host = match.group(1).removeprefix("www.")
    return host + match.group(2).rstrip("/")


def _cta_line(line: str) -> bool:
    """Satır yalnız CTA sözlerinden mi oluşuyor? (``👉 Ürün Linki 👈``)"""
    stripped = price_filter._strip_quote_prefix(line)
    if not stripped:
        return False
    words = [normalize(word) for word in _QUOTE_TOKEN_RE.findall(stripped)]
    return bool(words) and len(words) <= 6 and all(word in _QUOTE_CTA_WORDS for word in words)


def _meta_line(line: str) -> bool:
    """Satır kanalın tanıtım/metadata satırı mı? (``tanıtım``, ``sağlandı``)

    Kullanıcı isteği: ürün adının parçası OLMADIĞI sürece tanıtım sözü taşıyan
    satır alıntıda durmasın. Ürün adını taşıyan satır ``quoted_detected_line_spans``
    içinde elenir (başlık kelimeleriyle kesişim), burada yalnız söz aranır.
    """
    plain = normalize(price_filter._SYMBOL_RE.sub(" ", line))
    return bool(_QUOTE_META_LINE_RE.search(plain) or _QUOTE_META_TAG_RE.search(plain))


def _dead_line(line: str) -> bool:
    """Ürün adı taşımayan, yalnız bezeme satırı mı? (``👇👇 … 👇👇``)"""
    stripped = price_filter._strip_quote_prefix(line)
    return bool(stripped) and bool(_QUOTE_SYMBOL_LINE_RE.fullmatch(stripped))


# "👉 Amazon'da incele", "🛒 Ürüne git": CTA fiili + SATICI/mağaza adı. Ürün adı
# değildir (kullanıcı isteği: tespit edilen link/CTA satırı alıntıda kalmasın).
# Dar tutulur: satırın TÜM sözleri ya CTA sözü ya mağaza/ürün sözüdür; böylece
# "Tapo C200 Ürün Kılıfı" gibi adlar korunur.
_QUOTE_BROWSE_VERB_RE = re.compile(
    r"(?<![\w])(?:incele|g[öo]r|git|a[çc]|ziyaret\s+et)(?![\w])", re.IGNORECASE)
_QUOTE_STORE_WORD_RE = re.compile(
    r"(?<![\w])(?:amazon|hepsiburada|trendyol|n11|magaza|mağaza|satıcı|satici|"
    r"urun|ürün|link|site|sayfa|mağazası|magazasi)\w*(?:['’]\w+)?", re.IGNORECASE)
# "ürüne git" gibi çekimli CTA sözleri (``_QUOTE_CTA_WORDS`` yalın hâlleri
# taşır: ürün/urun). Yalnız ekler düşürülür, yeni söz eklenmez.
_QUOTE_CTA_STEM_RE = re.compile(
    r"^(?:ürün|urun|fırsat|firsat|link)(?:e|a|i|ı|u|ü|üne|una)?$", re.IGNORECASE)
# Yalnız görünür adres taşıyan satır (``🔗 https://onu.al/fizd``). Adres zaten
# ekteki ürün satırına gömülüyorsa alıntıda ikinci kez yazılması gereksizdir;
# tek taşıyıcıysa satır korunur (bkz. ``_link_is_carried``).
_QUOTE_URL_LINE_RE = re.compile(
    r"^\s*(?:[^\w\s]+\s*)*(?:https?://|www\.)\S+\s*$", re.IGNORECASE,
)


def _quote_cta_word(word: str) -> bool:
    """``word`` bir CTA sözü mü (yalın ya da çekimli)?"""
    return word in _QUOTE_CTA_WORDS or bool(_QUOTE_CTA_STEM_RE.match(word))


def _browse_cta_line(line: str) -> bool:
    """Satır "mağazada incele/git/gör" CTA'sı mı? (``👉 Amazon'da incele``)"""
    stripped = price_filter._strip_quote_prefix(line)
    if not stripped or price_filter.PRICE_RE.search(line):
        return False
    words = [normalize(word) for word in _QUOTE_TOKEN_RE.findall(stripped)]
    if not words or len(words) > 6:
        return False
    # İki imza yeterli: CTA fiili ("incele/git/gör") ya da ürüne yönlendiren
    # söz ("Link", "Fırsat") + mağaza/ürün/link sözü. İkisi de yoksa satır
    # ürün adı olabilir; dokunulmaz.
    if not _QUOTE_STORE_WORD_RE.search(stripped):
        return False
    cta_prefix = bool(_QUOTE_CTA_STEM_RE.search(stripped) or _QUOTE_BROWSE_VERB_RE.search(stripped))
    if not (cta_prefix or _QUOTE_BROWSE_VERB_RE.search(stripped)):
        # "🛒 Hepsiburada Link !" gibi satırlar CTA fiili taşımaz ama ürüne
        # götüren "link" sözünü taşır; yalnız tek başına mağaza adı
        # ("🛍️ Amazon") yeterli değildir.
        return bool(re.search(r"(?<![\w])(?:link|linki|linke)(?![\w])", normalize(stripped)))
    return all(_quote_cta_word(word) or bool(_QUOTE_STORE_WORD_RE.fullmatch(word))
               for word in words)


def _url_line(line: str) -> bool:
    """Satır yalnız bir adres mi? (``🔗 https://onu.al/fizd``)"""
    return bool(_QUOTE_URL_LINE_RE.match(line or ""))


def _title_words(text: str) -> list[str]:
    return [normalize(word) for word in _QUOTE_TOKEN_RE.findall(text or "")]


def quoted_detected_line_spans(
    text: str, entities: Sequence[Any], product_title: str, hints: Sequence[str] = (),
    source_name: str = "", carried_urls: Sequence[str] = (),
) -> list[tuple[int, int]]:
    """Alıntıdan silinecek satırların karakter aralıkları (satır sonu hariç).

    Karar üst satıra yazılan adın KAYNAK satırı üzerinden verilir
    (``price_filter.title_source_line``; ``title``/``source_name`` ile). Ad
    kaynağı kesinleştiyse şu satırlar da çıkarılır:

    * üst satırdaki adın kendisi (tam, emojili ya da üst satır için kırpılmış
      hâlinin TAM karşılığı),
    * ürün linki/CTA satırı (``👉 Ürün Linki 👈``, ``FIRSATA GİT``),
    * tanıtım/metadata satırı (``tanıtım``, ``#reklam``, ``sağlandı …
      içerebilir``) — ürün adının kelimelerini taşımıyorsa,
    * ürün adı taşımayan bezeme satırı (``👇👇 … 👇👇``).

    Bağlantı taşıyan satır yalnız adresi BAŞKA yerde de taşınıyorsa
    (``carried_urls``: ürün linki eki) silinir; böylece hiçbir adresin tek
    taşıyıcısı silinmez. Ad kaynağı kesin değilse hiçbir şey silinmez.
    """
    if not (text or "").strip() or not (product_title or "").strip():
        return []
    # Üst satırdaki adı taşıyan TÜM güvenilir satırlar: kaynak şablonu adı hem
    # üst satıra hem alıntıya yazabiliyor (``⚽ DeFacto …`` + ``📦 DeFacto …``).
    # Eski tek-satır kuralı bu durumu belirsiz sayıp hiçbirini silmiyordu.
    picked_list = price_filter.title_source_lines(
        text, hints, title=product_title, source_name=source_name,
    )
    # Kupon kodu satırı başlıktan BAĞIMSIZ doğrulanır (``_coupon_codes``):
    # üst satır ürün değil kampanya başlığı olsa da kod satırı mükerrerdir.
    # Tanıtım/CTA/bezeme satırları da başlıktan bağımsızdır (kullanıcı isteği:
    # ürün adında olmadıkça "tanıtım" alıntıda kalmasın); ürün adı satırını
    # silmek ise ad kaynağının kesin olmasını gerektirir.
    codes = quoted_code_lines(text)
    wanted: set[str] = set(codes)
    wanted.update(picked[1] for picked in picked_list)
    title = price_filter._strip_trailing_ellipsis(product_title)
    title_words = _title_words(title)
    spans: list[tuple[int, int]] = []
    for match in re.finditer(r"[^\n]+", text):
        line = match.group(0)
        start, end = match.start(), match.end()
        if line in wanted:
            reason = "title"
        elif _cta_line(line):
            reason = "cta"
        elif _meta_line(line):
            # Metadata sözü taşıyan satır üst satırdaki adın kelimelerini de
            # taşıyorsa ürün adının parçasıdır: "Tapo C200 tanıtım" gibi.
            reason = "" if set(_title_words(line)) & set(title_words) else "meta"
        elif _dead_line(line):
            reason = "dead"
        elif _browse_cta_line(line):
            reason = "cta"
        elif _url_line(line):
            reason = "url"
        else:
            continue
        if not reason:
            continue
        # FİYAT satırı korunur (mevcut davranış ve doküman): üst satırdaki adın
        # kendisi ya da CTA/metadata olsa bile tutar taşıyan satır
        # (``💰 117,22 TL``, ``🏷️ 12.999 TL (Son 6 Ayın En Düşük Fiyatı)``)
        # olduğu gibi kalır. Kaynak şablonu adı fiyatla aynı satıra yazıyorsa
        # (``₺138 — Çiftçi Nohut 1 Kg``) o satır da silinmez: fiyat bilgisi
        # taşıyan tek satır olabilir.
        if price_filter.PRICE_RE.search(line):
            # İstisna (4. parti, Koorui): fiyatlı satır aynı zamanda üst satırdaki
            # adın MÜKERRERİ ise ve TAŞIDIĞI fiyat üst satırda/diğer satırlarda
            # zaten yazılıysa satır silinebilir: fiyat kaybı yok, mükerrer ad
            # gider. Farklı bir fiyat taşıyan satır (indirim/ikinci el) korunur.
            if reason != "title" or not _price_is_carried(text, match, title_words):
                continue
        if line in codes and _line_has_link(text, start, end, entities):
            continue   # linkli kod satırı: kodun kendisi tek taşıyıcıdır
        if reason == "cta":
            # Yalnız CTA/placeholder satırı ("👉 Ürün Linki 👈", "👉 Amazon'da
            # incele") link taşısa da silinebilir: adres ekin ürün satırında ya
            # da bot klavyesinde duruyorsa bilgi kaybı yoktur. Bu satır ürün
            # adı taşımaz.
            if not _link_is_carried(text, start, end, entities, carried_urls):
                continue
        elif reason == "url":
            # Yalnız adres taşıyan satır (``🔗 https://onu.al/fizd``). Kullanıcı
            # isteği: tespit edilen link satırı alıntıda kalmasın (hem yer kaplıyor
            # hem ürün adı kısaltmasını artırıyor). Adres ekte/klavyede taşınıyorsa
            # silinir; tek taşıyıcıysa satır ve adres yerinde kalır.
            if not _link_is_carried(text, start, end, entities, carried_urls):
                continue
        elif reason == "meta":
            # Tanıtım satırı: gerçek bir adres (URL ya da gizli hyperlink)
            # taşıyorsa dokunma. "#tanıtım"/"@kanal" etiketi tanıtımın kendi
            # parçasıdır; kanal adı bildirimin alt satırında zaten yazıyor.
            if _line_urls(text, start, end, entities):
                continue
        elif _line_has_link(text, start, end, entities) \
                and not _link_is_carried(text, start, end, entities, carried_urls):
            # Linkli ürün adı satırı normalde alıntının tek taşıyıcısıdır,
            # silinmez. Kullanıcı kuralı: ad VE link ikisi de güvenle tespit
            # edildiyse (ad kaynağı ``title_source_lines`` ile kesin, üst
            # satırdaki ad zaten yazılı; adres de ekte/klavyede taşınıyor)
            # satır alıntıdan çıkarılır. Adres taşınmıyorsa satır kalır.
            continue
        spans.append((start, end))
    # Satır sonu da gitsin: ardında boş satır kalmasın (alıntıda zaten boş
    # satır varsa o kendi biçimiyle durur).
    # Silinen satırların toplamı iletiyi BOŞALTMIYORSA (kalan metinde harf/rakam
    # varsa) uygulanır; üst satır bu metni zaten taşıdığı için çift görüntü
    # oluşmaz. Tümüyle boşalan alıntı ``strip_quoted_detected_lines`` içinde
    # "alıntı komple kalksın" kuralına dönüşür.
    cleaned_spans: list[tuple[int, int]] = []
    for start, end in spans:
        if text[end:end + 1] == "\n":
            end += 1
        elif start > 0 and text[start - 1] == "\n":
            start -= 1
        cleaned_spans.append((start, end))
    return cleaned_spans


def _price_is_carried(text: str, match: re.Match[str],
                      title_words: Sequence[str]) -> bool:
    """Fiyatlı ad satırının fiyatı BAŞKA bir satırda da yazılı mı?

    Koorui: ``₺2.997 — Koorui …`` + ``⚡ 2.997 TL - Koorui …``. Alıntıdaki ad
    satırı mükerrerdir; fiyatı üst satırda (3.000'in üst değil, 2.997) zaten
    var. Yalnız bu durumda satır silinebilir; ``💰 12.999 TL`` gibi fiyat
    TAŞIYAN tek satır her zaman korunur.

    ÜRÜN KİMLİĞİ (güvenlik): "başka satırda aynı tutar var" yetmez — aynı
    tutarı taşıyan BAŞKA bir ürün (``Xiaomi Buds`` / ``Xiaomi Watch 5 599 TL``)
    tek ortak marka sözü yüzünden satırı sildirememeli. Silme yetkisi yalnız
    şu iki durumda verilir:

    1. satırın ÜRÜN SÖZLERİNİN TAMAMI diğer satırda geçiyor (satır, o satırın
       ürün kimliğini birebir taşıyor), ya da
    2. ``title_words`` diğer satırın kimliğini TAM kapsıyor (uzun alıntı adı,
       üst satırdaki kısa adı aynen taşıyor).
    """
    line = match.group(0)
    others = [ln for m in re.finditer(r"[^\n]+", text) if m.start() != match.start()
              for ln in [m.group(0)]]
    if not others:
        return False
    line_numbers = _price_numbers(line)
    if not line_numbers:
        return False
    line_words = _product_words(line)
    if not line_words:
        return False
    title_set = {word for word in title_words if word} - _PRICE_STOP_WORDS
    for other in others:
        if not line_numbers <= _price_numbers(other):
            continue     # tutar başka satırda yazılı değil
        other_words = _product_words(other)
        if _identity_is_duplicate(line_words, other_words):
            return True
        if title_set and _identity_is_duplicate(title_set, other_words):
            return True
    return False


def _identity_is_duplicate(source: set[str], other: set[str]) -> bool:
    """Kaynak kimlik, diğer satırın kimliğinin MÜKERRERİ mi?

    İki koşul birlikte: (1) kaynağın tüm kimlik sözleri diğer satırda geçer,
    (2) diğer satır kaynağa MODEL/MARKA EKLEMEZ — yani geriye kalan söz bir
    ürün kimliği taşımaz.

    Ölçüm (korpustan): gerçek mükerrerlerde fazla söz **0**
    (``Koorui E1512A Monitör`` = ``⚡ 2.997 TL - Koorui E1512A Monitör``);
    aynı markayı paylaşan farklı üründe fazla söz **≥1**
    (``Xiaomi Buds`` / ``Xiaomi Buds 5 Pro`` → ``pro``; ``Kettle`` /
    ``Bosch Kettle`` → ``bosch``). Eski alt-küme testi bunları "mükerrer"
    sayıp fiyatlı satırı sildirebiliyordu.
    """
    if not source or not source <= other:
        return False
    return not other - source


# Fiyat/tutar sözleri ürün kimliği değildir; karşılaştırmada sayılmazlar.
_PRICE_STOP_WORDS = frozenset(
    "tl try fiyat fiyati fiyatı adet kurus kuruş".split()
)


def _product_words(text: str) -> set[str]:
    """Satırdaki ÜRÜN sözleri: TUTAR aralıkları ve tutar sözleri çıkarılmış.

    Yalnız para birimi taşıyan sayılar tutardır. Çıplak sayı model numarasıdır
    (``Xiaomi Buds 5``, ``iPhone 15``, ``128 GB``) ve kimliğe KATILIR; para
    birimini isteğe bağlı sayan eski kalıp ``Buds 5``teki ``5``i siliyor ve
    ``Buds`` ↔ ``Buds 5`` çiftini yanlışlıkla "mükerrer" yapıyordu.
    """
    plain = text or ""
    for found in _PRICE_SPAN_RE.finditer(plain):
        plain = plain.replace(found.group(0), " ")
    return set(_title_words(plain)) - _PRICE_STOP_WORDS


# Tutar aralığı: para birimi ÖNDE (``₺2.997``) ya da ARKADA (``2.997 TL``)
# olmalı; ikisi de yoksa sayı model numarasıdır ve silinmez.
_PRICE_SPAN_RE = re.compile(
    r"(?:₺\s*\d+(?:[.,]\d+)*|\d+(?:[.,]\d+)*\s*(?:tl|try|₺))", re.IGNORECASE)


def _price_numbers(line: str) -> set[str]:
    """Satırdaki tutarların normalize edilmiş hâli (``2.997`` / ``2997``)."""
    numbers: set[str] = set()
    for match in price_filter.PRICE_RE.finditer(line or ""):
        for token in re.findall(r"\d+(?:[.,]\d+)*", match.group(0)):
            digits = re.sub(r"[.,]", "", token)
            if digits:
                numbers.add(digits.lstrip("0") or "0")
    return numbers


def _promo_line_removed(text: str, spans: Sequence[tuple[int, int]]) -> bool:
    """Silinen aralıklar arasında tanıtım/CTA/bezeme satırı var mı?"""
    for match in re.finditer(r"[^\n]+", text):
        if not any(start <= match.start() < end for start, end in spans):
            continue
        line = match.group(0)
        if _cta_line(line) or _meta_line(line) or _dead_line(line):
            return True
    return False


def strip_quoted_detected_lines(
    text: str, entities: Sequence[Any], product_title: str, hints: Sequence[str] = (),
    source_name: str = "", carried_urls: Sequence[str] = (),
) -> tuple[str, list[Any]]:
    """Tespit edilen ad/kod/link/tanıtım satırlarını alıntıdan çıkar.

    Alıntı bu satırlardan sonra BOŞ kalıyorsa (kullanıcı isteği: "alıntı mesajda
    mesaj kalmazsa alıntıyı komple kaldırabiliriz") tümü boşaltılır: dönen metin
    ``""`` olur ve çağıran blok alıntıyı hiç kurmaz.

    Silme aralıkları karakter indeksidir; ``_remap_entities`` ve
    ``_blank_line_spans`` temizlikte kullanılan güvenli yolu yeniden kullanır:
    gizli hyperlink'ler kendi etiketlerinde kalır, artan boş satırlar sıkışır.
    """
    spans = quoted_detected_line_spans(
        text, entities, product_title, hints, source_name, carried_urls,
    )
    if not spans:
        return text, list(entities)
    merged = _merge_spans(spans)
    cleaned = _remove_spans(text, merged)
    remapped = _remap_entities(text, cleaned, entities, merged)
    blank = _blank_line_spans(cleaned)
    if blank:
        compact = _remove_spans(cleaned, blank)
        remapped = _remap_entities(cleaned, compact, remapped, blank)
        cleaned = compact
    if not cleaned.strip():
        # Kullanıcı isteği: "alıntıda mesaj kalmazsa alıntıyı komple kaldırabiliriz".
        # Bu yalnız TANITIM/CTA satırları da çıkarıldığında geçerlidir; sadece ürün
        # adı satırı çıkıp alıntı boşalıyorsa (tek satırlık alıntı) eski güvence
        # korunur ve hiçbir satır silinmez.
        if not _promo_line_removed(text, merged):
            return text, list(entities)
        return "", []
    return cleaned, remapped
