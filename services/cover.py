"""
Работа с обложкой EPUB: проверка наличия обложки и добавление новой.
"""
import asyncio
import os
import re
import shutil
import zipfile
from typing import Optional, Tuple

import aiohttp

from utils.logger import logger

COVER_ID = "added-cover"
MEDIA_TYPES = {"jpg": "image/jpeg", "png": "image/png", "gif": "image/gif"}
MAX_COVER_BYTES = 5 * 1024 * 1024


def _ext_from(content_type: str, url: str) -> str:
    """
    Определяет расширение обложки по MIME-типу или по URL.
    
    Алгоритм:
        1. Смотрит на Content-Type ответа
        2. Если он не подошёл, смотрит на расширение в URL
        3. По умолчанию возвращает jpg
    
    Args:
        content_type: Значение заголовка Content-Type (без параметров)
        url: URL обложки
        
    Returns:
        str: jpg, png или gif
    """
    if content_type == "image/png":
        return "png"
    if content_type == "image/gif":
        return "gif"
    if content_type in ("image/jpeg", "image/jpg"):
        return "jpg"
    ext = os.path.splitext(url.split("?")[0])[1].lower().lstrip(".")
    if ext == "jpeg":
        return "jpg"
    return ext if ext in MEDIA_TYPES else "jpg"


async def fetch_cover(session: aiohttp.ClientSession, url: str) -> Optional[Tuple[bytes, str]]:
    """
    Скачивает изображение обложки.
    
    Алгоритм:
        1. Выполняет GET запрос по URL обложки
        2. Читает ответ частями и прерывает загрузку при превышении MAX_COVER_BYTES
        3. Определяет расширение файла
        4. Возвращает байты и расширение или None
    
    Args:
        session: HTTP сессия
        url: URL обложки
        
    Returns:
        Optional[Tuple[bytes, str]]: (данные изображения, расширение) или None при ошибке
    """
    try:
        async with session.get(url, allow_redirects=True) as resp:
            if resp.status != 200:
                logger.warning(f"Обложка недоступна: {url}, статус {resp.status}")
                return None
            content_type = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
            data = bytearray()
            async for chunk in resp.content.iter_chunked(64 * 1024):
                data.extend(chunk)
                if len(data) > MAX_COVER_BYTES:
                    logger.warning(f"Обложка слишком большая: {url}")
                    return None
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        logger.warning(f"Ошибка загрузки обложки {url}: {e!r}")
        return None

    return bytes(data), _ext_from(content_type, url)


def _opf_path(zf: zipfile.ZipFile) -> Optional[str]:
    """
    Находит путь к OPF-файлу (корневому описанию книги) внутри EPUB.
    
    Алгоритм:
        1. Читает META-INF/container.xml
        2. Берёт значение атрибута full-path
    
    Args:
        zf: Открытый EPUB как ZIP архив
        
    Returns:
        Optional[str]: Путь к OPF внутри архива или None
    """
    try:
        xml = zf.read("META-INF/container.xml").decode("utf-8", "replace")
    except KeyError:
        return None
    match = re.search(r'full-path="([^"]+)"', xml)
    return match.group(1) if match else None


def unwrap_epub(path: str, workdir: str) -> Optional[str]:
    """
    Возвращает путь к настоящему EPUB. Flibusta может отдать EPUB, упакованный в ZIP.
    
    Алгоритм:
        1. Проверяет, что файл — ZIP архив (заголовок PK)
        2. Если внутри есть mimetype = application/epub+zip, это уже EPUB
        3. Иначе ищет внутри архива файл с расширением .epub и извлекает его
        4. Возвращает путь к EPUB или None
    
    Args:
        path: Путь к скачанному файлу
        workdir: Временная папка для извлечённого файла
        
    Returns:
        Optional[str]: Путь к EPUB или None, если файл не EPUB
    """
    with open(path, "rb") as f:
        if f.read(2) != b"PK":
            return None
    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
        if "mimetype" in names and zf.read("mimetype").strip() == b"application/epub+zip":
            return path
        inner = next((n for n in names if n.lower().endswith(".epub")), None)
        if not inner:
            return None
        out = os.path.join(workdir, "book.epub")
        with zf.open(inner) as src, open(out, "wb") as dst:
            shutil.copyfileobj(src, dst)
        return out


def epub_has_cover(path: str) -> bool:
    """
    Проверяет, есть ли в EPUB обложка.
    
    Алгоритм:
        1. Находит OPF файл
        2. Ищет meta name="cover" или элемент с properties="cover-image"
    
    Args:
        path: Путь к EPUB
        
    Returns:
        bool: True, если обложка уже есть
    """
    with zipfile.ZipFile(path) as zf:
        opf = _opf_path(zf)
        if not opf:
            return False
        text = zf.read(opf).decode("utf-8", "replace")
    return bool(re.search(r'<(?:\w+:)?meta\b[^>]*\bname="cover"', text)
                or re.search(r'properties="[^"]*cover-image', text))


def add_cover_to_epub(src: str, dst: str, cover_bytes: bytes, ext: str) -> bool:
    """
    Создаёт новый EPUB с добавленной обложкой.
    
    Алгоритм:
        1. Находит OPF файл и папку, в которой он лежит
        2. Добавляет в manifest элемент изображения с properties="cover-image"
        3. Добавляет в metadata <meta name="cover"> со ссылкой на него
        4. Копирует все файлы архива в новый, заменяя OPF и добавляя изображение
        5. Файл mimetype остаётся первым и без сжатия, как того требует формат EPUB
    
    Args:
        src: Путь к исходному EPUB
        dst: Путь к новому EPUB
        cover_bytes: Байты изображения обложки
        ext: Расширение изображения (jpg, png, gif)
        
    Returns:
        bool: True, если EPUB создан
    """
    with zipfile.ZipFile(src) as zin:
        opf = _opf_path(zin)
        if not opf:
            logger.warning("В EPUB не найден container.xml / OPF")
            return False

        opf_dir = os.path.dirname(opf)
        cover_name = f"cover-added.{ext}"
        cover_path = f"{opf_dir}/{cover_name}" if opf_dir else cover_name
        opf_text = zin.read(opf).decode("utf-8", "replace")

        if not re.search(r"</(?:\w+:)?manifest\s*>", opf_text) or not re.search(r"</(?:\w+:)?metadata\s*>", opf_text):
            logger.warning("В OPF не найдены manifest или metadata")
            return False

        item = f'<item id="{COVER_ID}" href="{cover_name}" media-type="{MEDIA_TYPES[ext]}" properties="cover-image"/>'
        meta = f'<meta name="cover" content="{COVER_ID}"/>'
        new_text = re.sub(r"(</(?:\w+:)?manifest\s*>)", lambda m: item + m.group(1), opf_text, count=1)
        new_text = re.sub(r"(</(?:\w+:)?metadata\s*>)", lambda m: meta + m.group(1), new_text, count=1)

        with zipfile.ZipFile(dst, "w") as zout:
            for info in zin.infolist():
                if info.filename == opf:
                    data = new_text.encode("utf-8")
                else:
                    data = zin.read(info.filename)
                compress = zipfile.ZIP_STORED if info.filename == "mimetype" else zipfile.ZIP_DEFLATED
                zout.writestr(info.filename, data, compress_type=compress)
            zout.writestr(cover_path, cover_bytes, compress_type=zipfile.ZIP_DEFLATED)

    logger.info(f"Обложка добавлена в EPUB: {dst}")
    return True