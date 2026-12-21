"""
Поиск обложек книги.

Источники по порядку:
1. Каталог: обложка этой книги и обложки других изданий (передаёт вызывающий код).
2. Open Library и Google Books: записи, название которых совпадает с книгой.
3. oz.by: страницы товаров, найденные через поиск, и их главное изображение (og:image).
4. Поиск картинок в интернете (ddgs): только если набралось меньше WEB_SKIP_AT_LEAST обложек
   и только со страниц, явно относящихся к книге.

Все обложки приводятся к пропорциям 3:4 и сохраняются как JPEG 1236x1648 (Kindle Paperwhite).
Визуально одинаковые обложки показываются один раз.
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

VERSION = "v8"

WANT = 3                        # сколько обложек показывать пользователю
WEB_SKIP_AT_LEAST = 2           # если из каталога, Open Library, Google Books и oz.by набралось столько, интернет пропускается
SEARCH_RESULTS = 40             # сколько картинок запрашивать у поисковика за один запрос
MAX_DOWNLOAD_TRIES = 15         # максимум картинок из интернет-поиска, которые пробуем скачать
BATCH = 5                       # сколько картинок качаем одновременно
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_PAGE_BYTES = 400 * 1024     # сколько читать из страницы товара, чтобы найти og:image
MAX_SHOP_PAGES = 4              # сколько страниц товаров открывать
MIN_KEYWORD_LEN = 3
MAX_KEYWORDS = 4
HASH_DISTANCE = 25              # из 256 бит: меньше или равно — картинки считаются одинаковыми

# Целевой размер: Kindle Paperwhite, пропорции 3:4
TARGET_W = 1236
TARGET_H = 1648
TARGET_RATIO = TARGET_W / TARGET_H  # 0.75

# Требования к исходной картинке: (минимум байт, минимальная ширина, минимальная высота)
LIMITS_LOCAL = (3 * 1024, 120, 160)     # каталог Flibusta: допускаем мелкие обложки
LIMITS_CATALOG = (5 * 1024, 250, 375)   # Open Library, Google Books, oz.by
LIMITS_WEB = (15 * 1024, 300, 450)      # интернет-поиск: только крупные и не миниатюры

# min_crop_w — минимальная ширина области, которую берём из картинки (качество);
# min_keep — какая доля картинки сохраняется при обрезке до 3:4 (меньше = больше потерь)
STRICT = {'min_crop_w': 600, 'min_keep': 0.7}
RELAXED = {'min_crop_w': 400, 'min_keep': 0.55}

# Сайты, где страницы относятся к конкретным книгам
TRUSTED_DOMAINS = (
    'oz.by', 'ozon.ru', 'litres.ru', 'labirint.ru', 'chitai-gorod.ru', 'book24.ru', 'bookmate.com',
    'livelib.ru', 'fantlab.ru', 'goodreads.com', 'openlibrary.org', 'books.google',
    'wikipedia.org', 'bookvoed.ru', 'mybook.ru', 'eksmo.ru', 'ast.ru', 'azbuka.ru',
    'piter.com', 'mann-ivanov-ferber.ru', 'ridero.ru', 'books.yandex.ru', 'amazon.',
    'bookbeat.', 'rusneb.ru',
)
SHOP_DOMAIN = 'oz.by'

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
    """
    Убирает из названия служебные пометки в скобках, например [litres] или (сборник).
    
    Args:
        title: Название книги
        
    Returns:
        str: Очищенное название
    """
    title = re.sub(r'\[[^\]]*\]|\([^)]*\)', ' ', title or '')
    return ' '.join(title.split())


def _words(text: str) -> List[str]:
    """
    Разбивает текст на слова в нижнем регистре (ё заменяется на е).
    
    Args:
        text: Произвольный текст
        
    Returns:
        List[str]: Список слов
    """
    return re.findall(r'[a-zа-я0-9]+', (text or '').lower().replace('ё', 'е'))


def _stem(word: str) -> str:
    """
    Берёт основу слова, чтобы совпадать с падежами («ежевичная» и «ежевичной»).
    
    Args:
        word: Слово в нижнем регистре
        
    Returns:
        str: Основа слова
    """
    return word[:max(4, len(word) - 2)] if len(word) >= 5 else word


def normalize_title(title: str) -> str:
    """
    Приводит название к виду для сравнения: без пометок в скобках, пунктуации и регистра.
    
    Args:
        title: Название книги
        
    Returns:
        str: Нормализованное название
    """
    return ' '.join(_words(clean_title(title)))


def author_tokens(authors: List[str]) -> List[str]:
    """
    Выделяет слова из имён авторов (длиной от 3 символов) для сравнения.
    
    Args:
        authors: Список авторов
        
    Returns:
        List[str]: Слова из имён авторов без повторов
    """
    tokens: List[str] = []
    for author in authors or []:
        for word in _words(author):
            if len(word) >= 3 and word not in tokens:
                tokens.append(word)
    return tokens


def title_keywords(title: str) -> List[str]:
    """
    Выбирает главные слова названия, по которым проверяется источник картинки.
    
    Алгоритм:
        1. Очищает название от пометок в скобках
        2. Берёт слова длиной от MIN_KEYWORD_LEN, кроме стоп-слов
        3. Убирает повторы и оставляет первые MAX_KEYWORDS слов
    
    Args:
        title: Название книги
        
    Returns:
        List[str]: Ключевые слова (может быть пустым)
    """
    keywords: List[str] = []
    for word in _words(clean_title(title)):
        if len(word) >= MIN_KEYWORD_LEN and word not in STOP_WORDS and word not in keywords:
            keywords.append(word)
    return keywords[:MAX_KEYWORDS]


def score_text(text: str, keywords: List[str]) -> int:
    """
    Считает, сколько ключевых слов названия встречается в тексте.
    
    Алгоритм:
        1. Находит самое длинное ключевое слово (главное слово названия)
        2. Если главного слова в тексте нет, возвращает 0
        3. Иначе возвращает число совпавших ключевых слов
    
    Args:
        text: Текст для проверки
        keywords: Ключевые слова названия
        
    Returns:
        int: Оценка совпадения; 0 означает, что текст не относится к книге
    """
    if not keywords:
        return 0
    words = _words(text)
    if not words:
        return 0

    def found(kw: str) -> bool:
        stem = _stem(kw)
        return any(w.startswith(stem) for w in words)

    primary = max(keywords, key=len)
    if not found(primary):
        return 0
    return sum(1 for kw in keywords if found(kw))


def is_trusted(url: str) -> bool:
    """
    Проверяет, что страница находится на сайте книжного магазина или базы книг.
    
    Args:
        url: Адрес страницы-источника
        
    Returns:
        bool: True, если домен из TRUSTED_DOMAINS
    """
    netloc = urlparse(url or '').netloc.lower()
    return any(domain in netloc for domain in TRUSTED_DOMAINS)


def relevance(item: Dict, keywords: List[str], a_tokens: List[str]) -> int:
    """
    Оценивает, насколько найденная картинка относится к книге. 0 — не использовать.
    
    Алгоритм:
        1. Без главного слова названия картинка отбрасывается (0)
        2. Если есть ВСЕ слова названия и (имя автора или книжный сайт), оценка 10 и выше
        3. Если сайт из TRUSTED_DOMAINS и есть главное слово названия, оценка 5
        4. Остальное отбрасывается
    
    Args:
        item: Результат поиска ddgs (поля title, url, source)
        keywords: Ключевые слова названия
        a_tokens: Слова из имён авторов
        
    Returns:
        int: Оценка релевантности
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
    """
    Формирует поисковые запросы для картинок. Кавычки не используются: с ними поиск возвращает меньше картинок.
    
    Args:
        title: Название книги
        authors: Список авторов
        
    Returns:
        List[str]: Запросы по порядку
    """
    t = clean_title(title)
    a = (authors[0] if authors else '').strip()
    queries = [f"{t}{a} обложка книги", f"{t}{a} book cover", f"{t} обложка"]
    unique = []
    for q in queries:
        q = ' '.join(q.split())
        if q not in unique:
            unique.append(q)
    return unique


async def _openlibrary_covers(session: aiohttp.ClientSession, title: str, authors: List[str],
                              keywords: List[str]) -> List[Dict]:
    """
    Находит обложки книги в Open Library.
    
    Алгоритм:
        1. Ищет книгу по названию и первому автору; если ничего нет, ищет только по названию
        2. Оставляет записи, где в названии есть все ключевые слова
        3. Возвращает ссылки на обложки этих записей (до WANT штук)
    
    Args:
        session: HTTP сессия
        title: Название книги
        authors: Список авторов
        keywords: Ключевые слова названия
        
    Returns:
        List[Dict]: Кандидаты {'image': URL, 'label': источник}
    """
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
            if not cover_id:
                continue
            if score_text(doc.get('title', ''), keywords) < len(keywords):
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
    """
    Готовит варианты ссылки на обложку Google Books: крупную (zoom=0) и исходную.
    
    Args:
        url: Ссылка из imageLinks
        
    Returns:
        List[str]: Ссылки по порядку попыток
    """
    url = url.replace('http://', 'https://').replace('&edge=curl', '')
    big = url.replace('zoom=1', 'zoom=0')
    return [big, url] if big != url else [url]


async def _google_books_covers(session: aiohttp.ClientSession, title: str, authors: List[str],
                               keywords: List[str]) -> List[Dict]:
    """
    Находит обложки книги в Google Books API (бесплатно, ключ не нужен).
    
    Алгоритм:
        1. Ищет книгу по заголовку и автору на русском языке, затем без ограничения языка
        2. Оставляет записи, в названии которых есть все ключевые слова
        3. Для каждой записи берёт крупную обложку; исходная ссылка идёт запасным вариантом
    
    Args:
        session: HTTP сессия
        title: Название книги
        authors: Список авторов
        keywords: Ключевые слова названия
        
    Returns:
        List[Dict]: Кандидаты {'image': URL, 'alt': [запасные URL], 'label': источник}
    """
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
            if not url:
                continue
            if score_text(info.get('title', ''), keywords) < len(keywords):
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
    """
    Синхронный текстовый поиск через ddgs (запускается в отдельном потоке).
    
    Args:
        query: Поисковый запрос
        
    Returns:
        List[Dict]: Результаты (поля title, href, body)
    """
    return DDGS(timeout=10).text(query, region='ru-ru', safesearch='moderate', max_results=10) or []


async def _og_image(session: aiohttp.ClientSession, page_url: str) -> Optional[str]:
    """
    Берёт главное изображение страницы товара из мета-тега og:image.
    
    Алгоритм:
        1. Загружает начало страницы (не больше MAX_PAGE_BYTES)
        2. Ищет тег <meta property="og:image" content="...">
        3. Возвращает абсолютный URL картинки или None
    
    Args:
        session: HTTP сессия
        page_url: Адрес страницы товара
        
    Returns:
        Optional[str]: URL картинки или None
    """
    try:
        async with session.get(page_url, allow_redirects=True) as resp:
            if resp.status != 200:
                logger.info(f"[COVER] {SHOP_DOMAIN} страница {page_url}: статус {resp.status}")
                return None
            raw = await resp.content.read(MAX_PAGE_BYTES)
    except Exception as e:
        logger.info(f"[COVER] {SHOP_DOMAIN} страница {page_url}: ошибка {e!r}")
        return None

    html = raw.decode('utf-8', errors='replace')
    tag = OG_IMAGE_TAG.search(html)
    if not tag:
        logger.info(f"[COVER] {SHOP_DOMAIN} страница {page_url}: нет og:image")
        return None
    content = CONTENT_ATTR.search(tag.group(0))
    if not content:
        return None
    return urljoin(page_url, content.group(1).replace('&amp;', '&'))


async def _shop_covers(session: aiohttp.ClientSession, title: str, authors: List[str],
                       keywords: List[str]) -> List[Dict]:
    """
    Находит обложки книги на oz.by: ищет страницы товаров через поисковик и берёт og:image.
    
    Алгоритм:
        1. Ищет через ddgs запрос «название автор site:oz.by»
        2. Оставляет только страницы oz.by, где в заголовке или адресе есть все ключевые слова
        3. Открывает до MAX_SHOP_PAGES страниц и берёт их главное изображение
    
    Args:
        session: HTTP сессия
        title: Название книги
        authors: Список авторов
        keywords: Ключевые слова названия
        
    Returns:
        List[Dict]: Кандидаты {'image': URL, 'label': источник}
    """
    if DDGS is None:
        return []

    author = authors[0] if authors else ''
    query = ' '.join(f"{clean_title(title)}{author} site:{SHOP_DOMAIN}".split())
    try:
        hits = await asyncio.wait_for(asyncio.to_thread(_text_sync, query), timeout=40)
    except Exception as e:
        logger.warning(f"[COVER] {SHOP_DOMAIN}: ошибка поиска страниц ({query!r}): {e!r}")
        return []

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

    logger.info(f"[COVER] {SHOP_DOMAIN}: страниц товаров {len(pages)} (запрос {query!r})")

    images: List[Optional[str]] = await asyncio.gather(*[_og_image(session, p) for p in pages])
    items: List[Dict] = []
    for img in images:
        if img and img not in [i['image'] for i in items]:
            items.append({'image': img, 'label': SHOP_DOMAIN})
    logger.info(f"[COVER] {SHOP_DOMAIN}: картинок найдено {len(items)}")
    return items


def _search_sync(query: str, layout: Optional[str]) -> List[Dict]:
    """
    Синхронный поиск картинок через ddgs (запускается в отдельном потоке).
    
    Args:
        query: Поисковый запрос
        layout: Раскладка изображений ('Tall' для вертикальных) или None
        
    Returns:
        List[Dict]: Результаты поиска ddgs
    """
    kwargs = {'region': 'ru-ru', 'safesearch': 'moderate', 'max_results': SEARCH_RESULTS}
    if layout:
        kwargs['layout'] = layout
    return DDGS(timeout=10).images(query, **kwargs) or []


async def _search(query: str, layout: Optional[str]) -> List[Dict]:
    """
    Асинхронная обёртка над поиском картинок. При любой ошибке возвращает пустой список.
    
    Args:
        query: Поисковый запрос
        layout: Раскладка изображений или None
        
    Returns:
        List[Dict]: Результаты поиска
    """
    try:
        return await asyncio.wait_for(asyncio.to_thread(_search_sync, query, layout), timeout=40)
    except Exception as e:
        logger.warning(f"[COVER] ошибка поиска картинок ('{query}', layout={layout}): {e!r}")
        return []


async def _search_both(query: str) -> List[Dict]:
    """
    Ищет картинки двумя способами одновременно (вертикальные и без фильтра) и объединяет
    результаты без дубликатов по URL; вертикальные идут первыми.
    
    Args:
        query: Поисковый запрос
        
    Returns:
        List[Dict]: Объединённые результаты
    """
    tall, any_layout = await asyncio.gather(_search(query, 'Tall'), _search(query, None))
    merged, seen = [], set()
    for item in tall + any_layout:
        url = item.get('image')
        if url and url not in seen:
            seen.add(url)
            merged.append(item)
    return merged


def _to_int(value) -> int:
    """
    Безопасно приводит значение к int.
    
    Args:
        value: Число или строка
        
    Returns:
        int: Число или 0
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _pick(items: List[Dict], rules: Dict, seen_urls: set) -> List[Dict]:
    """
    Отбирает картинки, которые можно обрезать до 3:4 без большой потери, сохраняя порядок.
    
    Алгоритм:
        1. Пропускает картинки без URL, уже встречавшиеся и без известного размера
        2. Считает, какая ширина останется после обрезки до 3:4 (crop_w)
        3. Считает долю сохраняемой стороны (keep): 1.0 — картинка уже 3:4
        4. Оставляет картинки с crop_w >= min_crop_w и keep >= min_keep
    
    Args:
        items: Результаты поиска (уже отсортированные по релевантности)
        rules: Требования (STRICT или RELAXED)
        seen_urls: Уже использованные URL (изменяется)
        
    Returns:
        List[Dict]: Подходящие картинки
    """
    picked = []
    for item in items:
        url = item.get('image')
        if not url or url in seen_urls:
            continue
        w, h = _to_int(item.get('width')), _to_int(item.get('height'))
        if not w or not h:
            continue
        aspect = w / h
        keep = min(aspect, TARGET_RATIO) / max(aspect, TARGET_RATIO)
        crop_w = min(w, h * TARGET_RATIO)
        if crop_w < rules['min_crop_w'] or keep < rules['min_keep']:
            continue
        seen_urls.add(url)
        picked.append(item)
    return picked


def _sniff(data: bytes) -> Optional[str]:
    """
    Определяет формат картинки по первым байтам. Поддерживаются JPEG, PNG и GIF.
    
    Args:
        data: Содержимое файла
        
    Returns:
        Optional[str]: 'jpg', 'png', 'gif' или None
    """
    if data.startswith(b'\xff\xd8\xff'):
        return 'jpg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'png'
    if data[:4] == b'GIF8':
        return 'gif'
    return None


def _to_cover_jpeg(data: bytes, min_w: int, min_h: int) -> Optional[bytes]:
    """
    Приводит картинку к обложке 1236x1648 (3:4) в формате JPEG.
    
    Алгоритм:
        1. Открывает картинку и поворачивает по EXIF (телефонные фото)
        2. Отбрасывает картинки меньше min_w x min_h (низкое качество)
        3. Переводит в RGB (убирает прозрачность PNG и палитру GIF)
        4. Обрезает по центру до пропорций 3:4 и масштабирует до 1236x1648
    
    Args:
        data: Байты картинки
        min_w: Минимальная ширина исходной картинки
        min_h: Минимальная высота исходной картинки
        
    Returns:
        Optional[bytes]: JPEG-данные или None, если картинку не удалось открыть или она мелкая
    """
    try:
        img = ImageOps.exif_transpose(Image.open(BytesIO(data))).convert('RGB')
    except Exception as e:
        logger.debug(f"[COVER] не удалось открыть картинку: {e!r}")
        return None

    w, h = img.size
    if w < min_w or h < min_h:
        logger.info(f"[COVER] отброшена мелкая картинка {w}x{h} (нужно от {min_w}x{min_h})")
        return None

    if w / h > TARGET_RATIO:
        new_w = round(h * TARGET_RATIO)
        left = (w - new_w) // 2
        img = img.crop((left, 0, left + new_w, h))
    else:
        new_h = round(w / TARGET_RATIO)
        top = (h - new_h) // 2
        img = img.crop((0, top, w, top + new_h))

    img = img.resize((TARGET_W, TARGET_H), Image.Resampling.LANCZOS)
    out = BytesIO()
    img.save(out, format='JPEG', quality=90, optimize=True)
    return out.getvalue()


def _ahash(jpeg: bytes) -> Optional[int]:
    """
    Считает «отпечаток» картинки (average hash 16x16, 256 бит): одинаковые по виду картинки
    в разном разрешении дают близкие отпечатки.
    
    Args:
        jpeg: Байты картинки
        
    Returns:
        Optional[int]: Отпечаток или None, если картинку не удалось открыть
    """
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
                    verbose: bool = False) -> Optional[Tuple[bytes, str]]:
    """
    Скачивает картинку, проверяет её и приводит к обложке 3:4.
    
    Алгоритм:
        1. Скачивает с ограничением размера
        2. Отбрасывает слишком маленькие файлы и файлы не-картинок
        3. Проверяет формат по сигнатуре
        4. Обрезает и масштабирует до TARGET_W x TARGET_H (в отдельном потоке)
    
    Args:
        session: HTTP сессия
        url: Адрес картинки
        limits: (минимум байт, минимальная ширина, минимальная высота)
        verbose: Писать ли в лог причину неудачи
        
    Returns:
        Optional[Tuple[bytes, str]]: (JPEG-байты, 'jpg') или None
    """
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
            logger.info(f"[COVER] {url}: файл слишком мал или не картинка ({len(data)} байт)")
        return None

    jpeg = await asyncio.to_thread(_to_cover_jpeg, data, min_w, min_h)
    return (jpeg, 'jpg') if jpeg else None


async def _download_first(session: aiohttp.ClientSession, item: Dict, limits: Tuple[int, int, int],
                          verbose: bool) -> Optional[Tuple[bytes, str]]:
    """
    Скачивает картинку кандидата; если основная ссылка не сработала, пробует запасные (item['alt']).
    
    Args:
        session: HTTP сессия
        item: Кандидат с ключами 'image' и, возможно, 'alt'
        limits: Требования к исходной картинке
        verbose: Писать ли в лог причину неудачи
        
    Returns:
        Optional[Tuple[bytes, str]]: (JPEG-байты, 'jpg') или None
    """
    for url in [item['image']] + list(item.get('alt') or []):
        res = await _download(session, url, limits, verbose=verbose)
        if res:
            return res
    return None


async def _collect(items: List[Dict], covers: List[Dict], seen_hashes: set, seen_ahashes: list,
                   session: aiohttp.ClientSession, want: int, limits: Tuple[int, int, int],
                   verbose: bool = False):
    """
    Скачивает кандидатов пачками и добавляет рабочие картинки в covers, пока не наберётся want.
    Дубликаты (одинаковые файлы и визуально одинаковые картинки) добавляются один раз.
    
    Args:
        items: Кандидаты по порядку (ключи 'image', 'alt', 'label')
        covers: Список найденных обложек (изменяется)
        seen_hashes: SHA1 уже добавленных картинок (изменяется)
        seen_ahashes: Отпечатки уже добавленных картинок (изменяется)
        session: HTTP сессия
        want: Сколько обложек нужно
        limits: Требования к исходной картинке
        verbose: Писать ли в лог причины отказа
    """
    for start in range(0, len(items), BATCH):
        batch = items[start:start + BATCH]
        results = await asyncio.gather(
            *[_download_first(session, it, limits, verbose) for it in batch]
        )
        for item, res in zip(batch, results):
            if not res:
                continue
            data, ext = res
            digest = hashlib.sha1(data).hexdigest()
            if digest in seen_hashes:
                continue
            ahash = await asyncio.to_thread(_ahash, data)
            if ahash is not None and any(bin(ahash ^ k).count('1') <= HASH_DISTANCE for k in seen_ahashes):
                logger.info(f"[COVER] пропущен дубликат ({item.get('label', '')})")
                continue
            seen_hashes.add(digest)
            if ahash is not None:
                seen_ahashes.append(ahash)
            covers.append({'data': data, 'ext': ext, 'width': TARGET_W, 'height': TARGET_H,
                           'label': item.get('label', '')})
            if len(covers) >= want:
                return


async def find_covers(title: str, authors: List[str], want: int = WANT,
                      local_sources: Optional[List[Dict]] = None) -> List[Dict]:
    """
    Находит до want обложек книги. Все обложки приведены к 3:4 (1236x1648).
    
    Алгоритм:
        1. Обложки из каталога (эта книга и другие издания), переданные в local_sources
        2. Open Library, затем Google Books, затем oz.by (записи проверяются по названию)
        3. Если набралось WEB_SKIP_AT_LEAST обложек или больше, поиск картинок пропускается
        4. Иначе поиск картинок: страницы оцениваются по релевантности, нерелевантные отбрасываются
        5. Отбор по размеру (сначала строгие требования, затем смягчённые), скачивание,
           обрезка до 3:4, удаление дубликатов
        6. Остановка, когда набрано want обложек или исчерпан лимит попыток
    
    Args:
        title: Название книги
        authors: Список авторов
        want: Сколько обложек нужно
        local_sources: Ссылки на обложки из каталога [{'url', 'label'}]
        
    Returns:
        List[Dict]: Обложки {'data', 'ext', 'width', 'height', 'label'}; может быть меньше want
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
            logger.warning(f"[COVER] из названия '{title}' не получилось выделить ключевые слова")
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
            logger.info(f"[COVER] обложек найдено {len(covers)}, поиск картинок в интернете пропущен")
            return covers

        if DDGS is None:
            logger.error("[COVER] библиотека ddgs не установлена: добавьте ddgs в requirements.txt")
            return covers

        for query in build_queries(title, authors):
            items = await _search_both(query)

            for sample in items[:5]:
                logger.info(f"[COVER]   пример: «{(sample.get('title') or '')[:70]}» | "
                            f"{urlparse(sample.get('url') or '').netloc} | "
                            f"{sample.get('width')}x{sample.get('height')}")

            scored = []
            for it in items:
                score = relevance(it, keywords, a_tokens)
                if score > 0:
                    domain = urlparse(it.get('url') or '').netloc.replace('www.', '')
                    it['label'] = f"интернет, {domain}" if domain else "интернет"
                    scored.append((score, it))
            scored.sort(key=lambda x: -x[0])  # стабильная сортировка: при равных оценках порядок выдачи
            relevant = [it for _, it in scored]

            logger.info(f"[COVER] запрос '{query}': найдено {len(items)}, подошло по релевантности "
                        f"{len(relevant)} (слова: {keywords}, автор: {a_tokens})")

            strict = _pick(relevant, STRICT, seen_urls)
            relaxed = _pick(relevant, RELAXED, seen_urls)

            for group in (strict, relaxed):
                group = group[:MAX_DOWNLOAD_TRIES - tried]
                if not group:
                    continue
                tried += len(group)
                await _collect(group, covers, seen_hashes, seen_ahashes, session, want, LIMITS_WEB)
                if len(covers) >= want:
                    logger.info(f"[COVER] готово: {len(covers)} обложек")
                    return covers

            if tried >= MAX_DOWNLOAD_TRIES:
                break

    logger.info(f"[COVER] итог: {len(covers)} обложек, попыток скачивания из поиска {tried}")
    return covers


logger.info(f"[COVER] cover_search {VERSION} загружен (каталог, Open Library, Google Books, {SHOP_DOMAIN}, интернет)")
