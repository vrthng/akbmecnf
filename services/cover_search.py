"""
Поиск обложек книги.

Источники по порядку:
1. Каталог: обложка этой книги и других изданий (передаёт вызывающий код).
2. Open Library и Google Books: записи, название которых совпадает с книгой.
3. oz.by: страницы товаров из поиска и их og:image. Если сайт отдаёт страницу проверки
   (Verification), источник пропускается.
4. Поиск картинок в интернете (ddgs): только если обложек набралось меньше WEB_SKIP_AT_LEAST,
   и только со страниц, относящихся к книге.

Пропорции и формат картинок не меняются. Картинка сохраняется в JPEG; только слишком большие
(длинная сторона больше MAX_SIDE) уменьшаются.
"""
import asyncio
import hashlib
import re
from io import BytesIO
from typing import Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import aiohttp
from PIL import Image, ImageOps

from utils.logger import logger

try:
    from ddgs import DDGS
except ImportError:
    DDGS = None

VERSION = "v11"

WANT = 3                        # сколько обложек показывать пользователю
WEB_SKIP_AT_LEAST = 2           # если из каталога и магазинов набралось столько, интернет-поиск пропускается
SEARCH_RESULTS = 40             # сколько картинок запрашивать у поисковика за один запрос
MAX_DOWNLOAD_TRIES = 15         # максимум картинок из интернет-поиска, которые пробуем скачать
BATCH = 5                       # сколько картинок качаем одновременно
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_PAGE_BYTES = 400 * 1024     # сколько читать из страницы товара, чтобы найти og:image
MAX_SHOP_PAGES = 4              # сколько страниц товаров открывать
MAX_SIDE = 2400                 # больше по длинной стороне — уменьшаем (размер файла, не формат)
MIN_KEYWORD_LEN = 3
MAX_KEYWORDS = 4
HASH_DISTANCE = 25              # из 256 бит: меньше или равно — картинки считаются одинаковыми

# Требования к исходной картинке: (минимум байт, минимальная ширина, минимальная высота)
LIMITS_LOCAL = (3 * 1024, 120, 160)     # каталог Flibusta: допускаем мелкие обложки
LIMITS_CATALOG = (5 * 1024, 250, 375)   # Open Library, Google Books, магазин
LIMITS_WEB = (15 * 1024, 300, 450)      # интернет-поиск: только крупные картинки

TRUSTED_DOMAINS = (
    'oz.by', 'ozon.ru', 'litres.ru', 'labirint.ru', 'chitai-gorod.ru', 'book24.ru', 'bookmate.com',
    'livelib.ru', 'fantlab.ru', 'goodreads.com', 'openlibrary.org', 'books.google',
    'wikipedia.org', 'bookvoed.ru', 'mybook.ru', 'eksmo.ru', 'ast.ru', 'azbuka.ru',
    'piter.com', 'mann-ivanov-ferber.ru', 'ridero.ru', 'books.yandex.ru', 'amazon.',
    'bookbeat.', 'rusneb.ru',
)
SHOP_DOMAIN = 'oz.by'
BLOCKED = "__blocked__"         # признак того, что сайт отдал страницу проверки вместо товара

OPENLIBRARY_SEARCH = "https://openlibrary.org/search.json"
OPENLIBRARY_COVER = "https://covers.openlibrary.org/b/id/{cover_id}-L.jpg"
GOOGLE_BOOKS_SEARCH = "https://www.googleapis.com/books/v1/volumes"

OG_IMAGE_TAG = re.compile(r'<meta[^>]+(?:property|name)=["\']og:image["\'][^>]*>', re.IGNORECASE)
CONTENT_ATTR = re.compile(r'content=["\']([^"\']+)["\']', re.IGNORECASE)

STOP_WORDS = {
    'the', 'and', 'of', 'for', 'book', 'cover', 'обложка', 'книги', 'книга', 'для', 'что',
    'как', 'или', 'из', 'при', 'над', 'под', 'про', 'без', 'это', 'все',
}

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def clean_title(title: str) -> str:
    """Убирает пометки в скобках, например [litres] или (сборник)."""
    title = re.sub(r'\[[^\]]*\]|\([^)]*\)', ' ', title or '')
    return ' '.join(title.split())


def _words(text: str) -> List[str]:
    """Разбивает текст на слова в нижнем регистре (ё заменяется на е)."""
    return re.findall(r'[a-zа-я0-9]+', (text or '').lower().replace('ё', 'е'))


def _stem(word: str) -> str:
    """Основа слова, чтобы совпадали падежи («ежевичная» и «ежевичной»)."""
    return word[:max(4, len(word) - 2)] if len(word) >= 5 else word


def normalize_title(title: str) -> str:
    """Название для сравнения: без пометок, пунктуации и регистра."""
    return ' '.join(_words(clean_title(title)))


def author_tokens(authors: List[str]) -> List[str]:
    """Слова из имён авторов (от 3 символов) без повторов."""
    tokens: List[str] = []
    for author in authors or []:
        for word in _words(author):
            if len(word) >= 3 and word not in tokens:
                tokens.append(word)
    return tokens


def title_keywords(title: str) -> List[str]:
    """Главные слова названия (без стоп-слов), не больше MAX_KEYWORDS."""
    keywords: List[str] = []
    for word in _words(clean_title(title)):
        if len(word) >= MIN_KEYWORD_LEN and word not in STOP_WORDS and word not in keywords:
            keywords.append(word)
    return keywords[:MAX_KEYWORDS]


def score_text(text: str, keywords: List[str]) -> int:
    """Сколько ключевых слов названия есть в тексте. 0, если нет главного (самого длинного) слова."""
    if not keywords:
        return 0
    words = _words(text)
    if not words:
        return 0

    def found(kw: str) -> bool:
        stem = _stem(kw)
        return any(w.startswith(stem) for w in words)

    if not found(max(keywords, key=len)):
        return 0
    return sum(1 for kw in keywords if found(kw))


def is_trusted(url: str) -> bool:
    """Сайт книжного магазина или базы книг."""
    netloc = urlparse(url or '').netloc.lower()
    return any(domain in netloc for domain in TRUSTED_DOMAINS)


def relevance(item: Dict, keywords: List[str], a_tokens: List[str]) -> int:
    """
    Оценка картинки из интернет-поиска. 0 — не использовать.
    Без главного слова названия картинка отбрасывается. Со всеми словами названия и автором
    или на книжном сайте — 10 и выше. На книжном сайте с главным словом — 5.
    """
    if not keywords:
        return 0
    url = item.get('url', '') or ''
    words = _words(f"{item.get('title', '')}{url}{item.get('source', '')}")

    def has(word: str) -> bool:
        stem = _stem(word)
        return any(w.startswith(stem) for w in words)

    if not has(max(keywords, key=len)):
        return 0
    all_keywords = all(has(kw) for kw in keywords)
    author_hit = any(has(t) for t in a_tokens)
    trusted = is_trusted(url)
    if all_keywords and (author_hit or trusted):
        return 10 + (3 if author_hit else 0) + (2 if trusted else 0)
    if trusted:
        return 5
    return 0


def build_queries(title: str, authors: List[str]) -> List[str]:
    """Запросы для поиска картинок (без кавычек: с ними выдача меньше)."""
    t = clean_title(title)
    a = (authors[0] if authors else '').strip()
    queries = [f"{t}{a} обложка книги", f"{t}{a} book cover", f"{t} обложка"]
    unique: List[str] = []
    for q in queries:
        q = ' '.join(q.split())
        if q not in unique:
            unique.append(q)
    return unique


async def _openlibrary_covers(session: aiohttp.ClientSession, title: str, authors: List[str],
                              keywords: List[str]) -> List[Dict]:
    """Обложки из Open Library: записи, в названии которых есть все ключевые слова."""
    attempts = [{'title': clean_title(title)}]
    if authors:
        attempts.insert(0, {'title': clean_title(title), 'author': authors[0]})

    for params in attempts:
        params = dict(params, limit=10, fields='key,title,author_name,cover_i')
        try:
            async with session.get(OPENLIBRARY_SEARCH, params=params) as resp:
                if resp.status != 200:
                    logger.warning(f"[COVER] Open Library: статус {resp.status}")
                    continue
                data = await resp.json(content_type=None)
        except Exception as e:
            logger.warning(f"[COVER] Open Library: ошибка {e!r}")
            continue

        items: List[Dict] = []
        for doc in (data or {}).get('docs', []):
            cover_id = doc.get('cover_i')
            if not cover_id or score_text(doc.get('title', ''), keywords) < len(keywords):
                continue
            items.append({'image': OPENLIBRARY_COVER.format(cover_id=cover_id), 'label': 'Open Library'})
            if len(items) >= WANT:
                break
        if items:
            logger.info(f"[COVER] Open Library: подходящих обложек {len(items)} ({params})")
            return items

    logger.info("[COVER] Open Library: ничего не найдено")
    return []


def _google_variants(url: str) -> List[str]:
    """Варианты ссылки Google Books: крупная (zoom=0) и исходная."""
    url = url.replace('http://', 'https://').replace('&edge=curl', '')
    big = url.replace('zoom=1', 'zoom=0')
    return [big, url] if big != url else [url]


async def _google_books_covers(session: aiohttp.ClientSession, title: str, authors: List[str],
                               keywords: List[str]) -> List[Dict]:
    """Обложки из Google Books API (ключ не нужен). Крупная версия первая, исходная — запасная."""
    base_q = f"intitle:{clean_title(title)}"
    attempts = []
    if authors:
        attempts.append({'q': f"{base_q} inauthor:{authors[0]}", 'langRestrict': 'ru'})
    attempts.append({'q': base_q, 'langRestrict': 'ru'})
    attempts.append({'q': base_q})

    for params in attempts:
        params = dict(params, maxResults=10, printType='books',
                      fields='items(volumeInfo(title,authors,imageLinks))')
        try:
            async with session.get(GOOGLE_BOOKS_SEARCH, params=params) as resp:
                if resp.status != 200:
                    logger.warning(f"[COVER] Google Books: статус {resp.status}")
                    continue
                data = await resp.json(content_type=None)
        except Exception as e:
            logger.warning(f"[COVER] Google Books: ошибка {e!r}")
            continue

        items: List[Dict] = []
        for entry in (data or {}).get('items', []):
            info = entry.get('volumeInfo', {}) or {}
            links = info.get('imageLinks') or {}
            url = next((links[k] for k in ('extraLarge', 'large', 'medium', 'small', 'thumbnail')
                        if links.get(k)), None)
            if not url or score_text(info.get('title', ''), keywords) < len(keywords):
                continue
            variants = _google_variants(url)
            items.append({'image': variants[0], 'alt': variants[1:], 'label': 'Google Books'})
            if len(items) >= WANT:
                break
        if items:
            logger.info(f"[COVER] Google Books: подходящих записей {len(items)} ({params.get('q')})")
            return items

    logger.info("[COVER] Google Books: ничего не найдено")
    return []


def _text_sync(query: str) -> List[Dict]:
    """Текстовый поиск через ddgs (в отдельном потоке). Поля: title, href, body."""
    return DDGS(timeout=10).text(query, region='ru-ru', safesearch='moderate', max_results=10) or []


async def _og_image(session: aiohttp.ClientSession, page_url: str):
    """
    og:image страницы товара.
    Возвращает URL картинки, None (картинки нет) или BLOCKED (сайт отдал страницу проверки).
    """
    try:
        async with session.get(page_url, allow_redirects=True) as resp:
            if resp.status != 200:
                logger.info(f"[COVER] {SHOP_DOMAIN}{page_url}: статус {resp.status}")
                return None
            raw = await resp.content.read(MAX_PAGE_BYTES)
    except Exception as e:
        logger.info(f"[COVER] {SHOP_DOMAIN}{page_url}: ошибка {e!r}")
        return None

    html = raw.decode('utf-8', errors='replace')
    tag = OG_IMAGE_TAG.search(html)
    if not tag:
        if 'verification' in html.lower():
            return BLOCKED
        logger.info(f"[COVER] {SHOP_DOMAIN}{page_url}: нет og:image")
        return None
    content = CONTENT_ATTR.search(tag.group(0))
    if not content:
        return None
    return urljoin(page_url, content.group(1).replace('&amp;', '&'))


async def _shop_covers(session: aiohttp.ClientSession, title: str, authors: List[str],
                       keywords: List[str]) -> List[Dict]:
    """
    Обложки с oz.by: страницы товаров ищутся через ddgs (site:oz.by), у каждой берётся og:image.
    При странице проверки источник отключается на текущий поиск.
    """
    if DDGS is None:
        return []

    parts = [clean_title(title)] + ([authors[0]] if authors else []) + [f"site:{SHOP_DOMAIN}"]
    query = ' '.join(p for p in parts if p)
    logger.info(f"[COVER] {SHOP_DOMAIN}: поисковый запрос {query!r}")
    try:
        hits = await asyncio.wait_for(asyncio.to_thread(_text_sync, query), timeout=40)
    except Exception as e:
        logger.warning(f"[COVER] {SHOP_DOMAIN}: ошибка поиска страниц {e!r}")
        return []

    logger.info(f"[COVER] {SHOP_DOMAIN}: ответ поиска, сайты: "
                f"{[urlparse(h.get('href') or '').netloc for h in hits[:6]]}")

    pages: List[str] = []
    for hit in hits:
        href = hit.get('href') or ''
        if SHOP_DOMAIN not in urlparse(href).netloc.lower():
            continue
        if score_text(f"{hit.get('title', '')}{href}", keywords) < len(keywords):
            continue
        if href not in pages:
            pages.append(href)
        if len(pages) >= MAX_SHOP_PAGES:
            break
    logger.info(f"[COVER] {SHOP_DOMAIN}: страниц товаров для проверки {len(pages)}")

    items: List[Dict] = []
    for page in pages:
        image = await _og_image(session, page)
        if image == BLOCKED:
            logger.warning(f"[COVER] {SHOP_DOMAIN} отдал страницу проверки (Verification): источник пропущен")
            break
        if image and image not in [i['image'] for i in items]:
            items.append({'image': image, 'label': SHOP_DOMAIN})
    logger.info(f"[COVER] {SHOP_DOMAIN}: картинок найдено {len(items)}")
    return items


def _search_sync(query: str, layout: Optional[str]) -> List[Dict]:
    """Поиск картинок через ddgs (в отдельном потоке)."""
    kwargs = {'region': 'ru-ru', 'safesearch': 'moderate', 'max_results': SEARCH_RESULTS}
    if layout:
        kwargs['layout'] = layout
    return DDGS(timeout=10).images(query, **kwargs) or []


async def _search(query: str, layout: Optional[str]) -> List[Dict]:
    """Асинхронная обёртка над поиском картинок; при ошибке возвращает пустой список."""
    try:
        return await asyncio.wait_for(asyncio.to_thread(_search_sync, query, layout), timeout=40)
    except Exception as e:
        logger.warning(f"[COVER] ошибка поиска картинок ('{query}', layout={layout}): {e!r}")
        return []


async def _search_both(query: str) -> List[Dict]:
    """Вертикальные и обычные результаты без дубликатов по URL; вертикальные первыми."""
    tall, any_layout = await asyncio.gather(_search(query, 'Tall'), _search(query, None))
    merged, seen = [], set()
    for item in tall + any_layout:
        url = item.get('image')
        if url and url not in seen:
            seen.add(url)
            merged.append(item)
    return merged


def _to_int(value) -> int:
    """Безопасное приведение к int."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _prefilter_by_size(items: List[Dict], min_w: int, min_h: int) -> List[Dict]:
    """
    Отбрасывает результаты, у которых поисковик сообщил размер меньше минимального.
    Результаты без размера остаются: их размер проверится после скачивания.
    """
    kept = []
    for item in items:
        w, h = _to_int(item.get('width')), _to_int(item.get('height'))
        if w and h and (w < min_w or h < min_h):
            continue
        kept.append(item)
    return kept


def _sniff(data: bytes) -> Optional[str]:
    """Формат по сигнатуре: JPEG, PNG или GIF."""
    if data.startswith(b'\xff\xd8\xff'):
        return 'jpg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'png'
    if data[:4] == b'GIF8':
        return 'gif'
    return None


def to_jpeg_cover(data: bytes, min_w: int = 1, min_h: int = 1) -> Optional[Tuple[bytes, int, int]]:
    """
    Превращает картинку в JPEG для обложки без изменения пропорций.

    Алгоритм:
        1. Открывает картинку и поворачивает по EXIF (телефонные фото)
        2. Отбрасывает картинки меньше min_w x min_h
        3. Прозрачность заменяет белым фоном, всё переводит в RGB
        4. Если длинная сторона больше MAX_SIDE, уменьшает пропорционально
        5. Сохраняет JPEG

    Args:
        data: Байты картинки
        min_w: Минимальная ширина исходной картинки
        min_h: Минимальная высота исходной картинки

    Returns:
        Optional[Tuple[bytes, int, int]]: (JPEG-байты, исходная ширина, исходная высота) или None
    """
    try:
        img = ImageOps.exif_transpose(Image.open(BytesIO(data)))
        img.load()
    except Exception as e:
        logger.debug(f"[COVER] не удалось открыть картинку: {e!r}")
        return None

    w, h = img.size
    if w < min_w or h < min_h:
        logger.info(f"[COVER] отброшена мелкая картинка {w}x{h} (нужно от {min_w}x{min_h})")
        return None

    if img.mode in ('RGBA', 'LA') or (img.mode == 'P' and 'transparency' in img.info):
        rgba = img.convert('RGBA')
        background = Image.new('RGB', rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.split()[-1])
        img = background
    else:
        img = img.convert('RGB')

    scale = min(1.0, MAX_SIDE / max(img.size))
    if scale < 1.0:
        img = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))),
                         Image.Resampling.LANCZOS)

    out = BytesIO()
    img.save(out, format='JPEG', quality=92, optimize=True)
    return out.getvalue(), w, h


def _ahash(jpeg: bytes) -> Optional[int]:
    """Отпечаток картинки (average hash 16x16) для поиска визуальных дубликатов."""
    try:
        img = Image.open(BytesIO(jpeg)).convert('L').resize((16, 16), Image.Resampling.BOX)
    except Exception:
        return None
    pixels = img.tobytes()
    avg = sum(pixels) / len(pixels)
    bits = 0
    for p in pixels:
        bits = (bits << 1) | (1 if p >= avg else 0)
    return bits


async def _download(session: aiohttp.ClientSession, url: str, limits: Tuple[int, int, int],
                    verbose: bool = False) -> Optional[Tuple[bytes, int, int]]:
    """Скачивает картинку, проверяет размер и формат, приводит к JPEG."""
    min_bytes, min_w, min_h = limits
    try:
        async with session.get(url, allow_redirects=True) as resp:
            if resp.status != 200:
                if verbose:
                    logger.info(f"[COVER] {url}: статус {resp.status}")
                return None
            content_type = resp.headers.get('Content-Type', '').lower()
            if content_type and not content_type.startswith('image/'):
                if verbose:
                    logger.info(f"[COVER] {url}: не картинка ({content_type})")
                return None
            data = bytearray()
            async for chunk in resp.content.iter_chunked(64 * 1024):
                data.extend(chunk)
                if len(data) > MAX_IMAGE_BYTES:
                    return None
    except Exception as e:
        if verbose:
            logger.info(f"[COVER] {url}: ошибка {e!r}")
        return None

    data = bytes(data)
    if len(data) < min_bytes or not _sniff(data):
        if verbose:
            logger.info(f"[COVER] {url}: слишком мал или не картинка ({len(data)} байт)")
        return None

    return await asyncio.to_thread(to_jpeg_cover, data, min_w, min_h)


async def _download_first(session: aiohttp.ClientSession, item: Dict, limits: Tuple[int, int, int],
                          verbose: bool) -> Optional[Tuple[bytes, int, int]]:
    """Основная ссылка кандидата, а если не сработала — запасные (alt)."""
    for url in [item['image']] + list(item.get('alt') or []):
        res = await _download(session, url, limits, verbose=verbose)
        if res:
            return res
    return None


async def _collect(items: List[Dict], covers: List[Dict], seen_hashes: set, seen_ahashes: list,
                   session: aiohttp.ClientSession, want: int, limits: Tuple[int, int, int],
                   verbose: bool = False):
    """Скачивает кандидатов пачками, добавляет рабочие, пропускает дубликаты, пока не наберётся want."""
    for start in range(0, len(items), BATCH):
        batch = items[start:start + BATCH]
        results = await asyncio.gather(*[_download_first(session, it, limits, verbose) for it in batch])
        for item, res in zip(batch, results):
            if not res:
                continue
            jpeg, w, h = res
            digest = hashlib.sha1(jpeg).hexdigest()
            if digest in seen_hashes:
                continue
            ahash = await asyncio.to_thread(_ahash, jpeg)
            if ahash is not None and any(bin(ahash ^ k).count('1') <= HASH_DISTANCE for k in seen_ahashes):
                logger.info(f"[COVER] пропущен визуальный дубликат ({item.get('label', '')})")
                continue
            seen_hashes.add(digest)
            if ahash is not None:
                seen_ahashes.append(ahash)
            covers.append({'data': jpeg, 'ext': 'jpg', 'width': w, 'height': h,
                           'label': item.get('label', '')})
            if len(covers) >= want:
                return


async def find_covers(title: str, authors: List[str], want: int = WANT,
                      local_sources: Optional[List[Dict]] = None) -> List[Dict]:
    """
    Находит до want обложек книги в порядке: каталог, Open Library, Google Books, oz.by,
    и только если мало, интернет-поиск картинок. Пропорции картинок не меняются.
    """
    keywords = title_keywords(title)
    a_tokens = author_tokens(authors)

    covers: List[Dict] = []
    seen_urls: set = set()
    seen_hashes: set = set()
    seen_ahashes: list = []
    tried = 0

    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout, headers={'User-Agent': USER_AGENT}) as session:
        if local_sources:
            items = [{'image': s['url'], 'label': s.get('label', '')} for s in local_sources if s.get('url')]
            await _collect(items, covers, seen_hashes, seen_ahashes, session, want, LIMITS_LOCAL, verbose=True)
            logger.info(f"[COVER] из каталога: источников {len(items)}, уникальных обложек {len(covers)}")
            if len(covers) >= want:
                return covers

        if not keywords:
            logger.warning(f"[COVER] из названия {title!r} не выделились ключевые слова")
            return covers

        ol_items = await _openlibrary_covers(session, title, authors, keywords)
        await _collect(ol_items, covers, seen_hashes, seen_ahashes, session, want, LIMITS_CATALOG)
        logger.info(f"[COVER] после Open Library: {len(covers)}")
        if len(covers) >= want:
            return covers

        gb_items = await _google_books_covers(session, title, authors, keywords)
        await _collect(gb_items, covers, seen_hashes, seen_ahashes, session, want, LIMITS_CATALOG)
        logger.info(f"[COVER] после Google Books: {len(covers)}")
        if len(covers) >= want:
            return covers

        shop_items = await _shop_covers(session, title, authors, keywords)
        await _collect(shop_items, covers, seen_hashes, seen_ahashes, session, want, LIMITS_CATALOG)
        logger.info(f"[COVER] после {SHOP_DOMAIN}: {len(covers)}")
        if len(covers) >= want:
            return covers

        if len(covers) >= WEB_SKIP_AT_LEAST:
            logger.info(f"[COVER] обложек найдено {len(covers)}, интернет-поиск картинок пропущен")
            return covers

        if DDGS is None:
            logger.error("[COVER] ddgs не установлен: добавьте ddgs в requirements.txt")
            return covers

        for query in build_queries(title, authors):
            items = await _search_both(query)
            for sample in items[:5]:
                logger.info(f"[COVER] пример: {(sample.get('title') or '')[:70]!r} | "
                            f"{urlparse(sample.get('url') or '').netloc} | "
                            f"{sample.get('width')}x{sample.get('height')}")

            scored = []
            for it in items:
                score = relevance(it, keywords, a_tokens)
                if score > 0:
                    domain = urlparse(it.get('url') or '').netloc.replace('www.', '')
                    it['label'] = f"интернет, {domain}" if domain else "интернет"
                    scored.append((score, it))
            scored.sort(key=lambda x: -x[0])
            relevant = [it for _, it in scored]

            logger.info(f"[COVER] запрос {query!r}: найдено {len(items)}, по релевантности {len(relevant)} "
                        f"(слова: {keywords}, автор: {a_tokens})")

            candidates = [it for it in _prefilter_by_size(relevant, LIMITS_WEB[1], LIMITS_WEB[2])
                          if it.get('image') not in seen_urls]
            group = candidates[:MAX_DOWNLOAD_TRIES - tried]
            for it in group:
                seen_urls.add(it['image'])
            tried += len(group)
            if group:
                await _collect(group, covers, seen_hashes, seen_ahashes, session, want, LIMITS_WEB)
            if len(covers) >= want:
                logger.info(f"[COVER] готово: {len(covers)} обложек")
                return covers
            if tried >= MAX_DOWNLOAD_TRIES:
                break

    logger.info(f"[COVER] итог: {len(covers)} обложек, попыток из интернет-поиска {tried}")
    return covers


logger.info(f"[COVER] cover_search {VERSION} загружен (без требований к формату)")
