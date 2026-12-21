"""
Поиск обложек книги в интернете (метапоиск картинок через библиотеку ddgs).
Картинка берётся, только если страница, с которой она взята, относится к этой книге.
Каждая обложка обрезается до пропорций 3:4 и сохраняется как JPEG 1236x1648 (Kindle Paperwhite).
"""
import asyncio
import hashlib
import re
from io import BytesIO
from typing import Dict, List, Optional

import aiohttp
from PIL import Image, ImageOps

from utils.logger import logger

try:
    from ddgs import DDGS
except ImportError:
    DDGS = None

WANT = 3                        # сколько обложек показывать пользователю
SEARCH_RESULTS = 40             # сколько картинок запрашивать у поисковика за один запрос
MAX_DOWNLOAD_TRIES = 12         # максимум кандидатов, которые пробуем скачать
BATCH = 6                       # сколько кандидатов качаем одновременно
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MIN_IMAGE_BYTES = 15 * 1024     # меньше — почти наверняка миниатюра или иконка
MAX_KEYWORDS = 3                # сколько главных слов названия проверяем на странице-источнике
MIN_KEYWORD_LEN = 3

# Целевой размер: Kindle Paperwhite, пропорции 3:4
TARGET_W = 1236
TARGET_H = 1648
TARGET_RATIO = TARGET_W / TARGET_H  # 0.75

# min_crop_w — минимальная ширина области, которую берём из картинки (качество);
# min_keep — какая доля картинки сохраняется при обрезке до 3:4 (меньше = больше потерь)
STRICT = {'min_crop_w': 600, 'min_keep': 0.7}
RELAXED = {'min_crop_w': 400, 'min_keep': 0.6}

STOP_WORDS = {
    'the', 'and', 'of', 'for', 'book', 'cover', 'обложка', 'книги', 'книга', 'для', 'что',
    'как', 'или', 'the', 'из', 'при', 'над', 'под', 'про', 'без', 'под', 'это', 'все',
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


def title_keywords(title: str) -> List[str]:
    """
    Выбирает главные слова названия, по которым проверяется страница-источник картинки.
    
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


def is_relevant(item: Dict, keywords: List[str]) -> bool:
    """
    Проверяет, что страница-источник картинки относится к книге.
    
    Алгоритм:
        1. Собирает слова из заголовка страницы, её адреса и источника
        2. Для каждого ключевого слова ищет совпадение по основе слова (учитывает падежи)
        3. Требует совпадения по всем словам, если их 1 или 2, и по 2 словам, если их больше
    
    Args:
        item: Результат поиска ddgs (поля title, url, source)
        keywords: Ключевые слова названия книги
        
    Returns:
        bool: True, если картинка относится к книге
    """
    if not keywords:
        return False
    page_words = _words(f"{item.get('title', '')}{item.get('url', '')}{item.get('source', '')}")
    if not page_words:
        return False

    matched = 0
    for kw in keywords:
        stem = kw[:max(4, len(kw) - 2)] if len(kw) >= 5 else kw
        if any(w.startswith(stem) for w in page_words):
            matched += 1

    required = len(keywords) if len(keywords) <= 2 else 2
    return matched >= required


def build_queries(title: str, authors: List[str]) -> List[str]:
    """
    Формирует поисковые запросы для картинок.
    
    Args:
        title: Название книги
        authors: Список авторов
        
    Returns:
        List[str]: Запросы по порядку: сначала на русском, затем на английском
    """
    t = clean_title(title)
    a = (authors[0] if authors else '').strip()
    return [f'"{t}" {a} обложка книги'.strip(), f'"{t}" {a} book cover'.strip()]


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
    Отбирает картинки, которые можно обрезать до 3:4 без большой потери, сохраняя порядок выдачи.
    
    Алгоритм:
        1. Пропускает картинки без URL, уже встречавшиеся и без известного размера
        2. Считает, какая ширина останется после обрезки до 3:4 (crop_w)
        3. Считает долю сохраняемой стороны (keep): 1.0 — картинка уже 3:4
        4. Оставляет картинки с crop_w >= min_crop_w и keep >= min_keep
    
    Args:
        items: Результаты поиска (уже прошедшие проверку по названию)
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


def _to_cover_jpeg(data: bytes) -> Optional[bytes]:
    """
    Приводит картинку к обложке 1236x1648 (3:4) в формате JPEG.
    
    Алгоритм:
        1. Открывает картинку и поворачивает по EXIF (телефонные фото)
        2. Переводит в RGB (убирает прозрачность PNG и палитру GIF)
        3. Обрезает по центру до пропорций 3:4
        4. Масштабирует до 1236x1648 и сохраняет как JPEG
    
    Args:
        data: Байты картинки
        
    Returns:
        Optional[bytes]: JPEG-данные или None, если картинку не удалось открыть
    """
    try:
        img = ImageOps.exif_transpose(Image.open(BytesIO(data))).convert('RGB')
    except Exception as e:
        logger.debug(f"[COVER] не удалось открыть картинку: {e!r}")
        return None

    w, h = img.size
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


async def _download(session: aiohttp.ClientSession, url: str) -> Optional[tuple]:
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
        
    Returns:
        Optional[tuple]: (JPEG-байты, 'jpg') или None
    """
    try:
        async with session.get(url, allow_redirects=True) as resp:
            if resp.status != 200:
                return None
            content_type = resp.headers.get('Content-Type', '').lower()
            if content_type and not content_type.startswith('image/'):
                return None
            data = bytearray()
            async for chunk in resp.content.iter_chunked(64 * 1024):
                data.extend(chunk)
                if len(data) > MAX_IMAGE_BYTES:
                    return None
    except Exception:
        return None

    data = bytes(data)
    if len(data) < MIN_IMAGE_BYTES or not _sniff(data):
        return None

    jpeg = await asyncio.to_thread(_to_cover_jpeg, data)
    return (jpeg, 'jpg') if jpeg else None


async def _collect(items: List[Dict], covers: List[Dict], seen_hashes: set,
                   session: aiohttp.ClientSession, want: int):
    """
    Скачивает кандидатов пачками и добавляет рабочие картинки в covers, пока не наберётся want.
    
    Args:
        items: Кандидаты по порядку выдачи
        covers: Список найденных обложек (изменяется)
        seen_hashes: Хэши уже добавленных картинок (изменяется), чтобы не было дубликатов
        session: HTTP сессия
        want: Сколько обложек нужно
    """
    for start in range(0, len(items), BATCH):
        batch = items[start:start + BATCH]
        results = await asyncio.gather(*[_download(session, it['image']) for it in batch])
        for res in results:
            if not res:
                continue
            data, ext = res
            digest = hashlib.sha1(data).hexdigest()
            if digest in seen_hashes:
                continue
            seen_hashes.add(digest)
            covers.append({'data': data, 'ext': ext, 'width': TARGET_W, 'height': TARGET_H})
            if len(covers) >= want:
                return


async def find_covers(title: str, authors: List[str], want: int = WANT) -> List[Dict]:
    """
    Находит до want обложек книги в интернете. Все обложки приведены к 3:4 (1236x1648).
    
    Алгоритм:
        1. Выделяет ключевые слова названия; без них поиск не ведётся
        2. Для каждого запроса (русский, затем английский) ищет картинки
        3. Оставляет картинки, со страниц которых видно название книги
        4. Отбирает по размеру (сначала строгие требования, затем смягчённые)
        5. Скачивает кандидатов, обрезает до 3:4, убирает дубликаты
        6. Останавливается, когда набрано want обложек или исчерпан лимит попыток
    
    Args:
        title: Название книги
        authors: Список авторов
        want: Сколько обложек нужно
        
    Returns:
        List[Dict]: Обложки {'data', 'ext', 'width', 'height'}; может быть меньше want
    """
    if DDGS is None:
        logger.error("[COVER] библиотека ddgs не установлена: добавьте ddgs в requirements.txt")
        return []

    keywords = title_keywords(title)
    if not keywords:
        logger.warning(f"[COVER] из названия '{title}' не получилось выделить ключевые слова")
        return []

    covers: List[Dict] = []
    seen_urls: set = set()
    seen_hashes: set = set()
    tried = 0

    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout, headers={'User-Agent': USER_AGENT}) as session:
        for query in build_queries(title, authors):
            items = await _search_both(query)
            relevant = [it for it in items if is_relevant(it, keywords)]
            logger.info(f"[COVER] запрос '{query}': найдено {len(items)}, "
                        f"со страницами про книгу {len(relevant)} (слова: {keywords})")

            strict = _pick(relevant, STRICT, seen_urls)
            relaxed = _pick(relevant, RELAXED, seen_urls)

            for group in (strict, relaxed):
                group = group[:MAX_DOWNLOAD_TRIES - tried]
                if not group:
                    continue
                tried += len(group)
                await _collect(group, covers, seen_hashes, session, want)
                if len(covers) >= want:
                    logger.info(f"[COVER] готово: {len(covers)} обложек")
                    return covers

            if tried >= MAX_DOWNLOAD_TRIES:
                break

    logger.info(f"[COVER] итог: {len(covers)} обложек, попыток скачивания {tried}")
    return covers
