import asyncio
import re
import xml.etree.ElementTree as ET
from typing import List, Dict, Optional, Tuple
from urllib.parse import urljoin

import aiohttp

import config
from utils.logger import logger

ATOM_NS = {'atom': 'http://www.w3.org/2005/Atom'}
ATOM = '{http://www.w3.org/2005/Atom}'

AUTHOR_BOOKS_PAGE_SIZE = 20     # столько книг на странице каталога автора
AUTHOR_FETCH_CONCURRENCY = 5    # сколько страниц каталога грузить одновременно
AUTHOR_SEARCH_PAGES = 3         # сколько страниц выдачи поиска авторов смотреть для одного слова
AUTHOR_PAGE_THRESHOLD = 10      # если на странице >= стольких авторов, смотрим следующие страницы
MAX_AUTHORS_LIST = 40           # сколько авторов показывать в списке

RETRY_STATUSES = (429, 500, 502, 503, 504)  # временные ошибки сервера, при которых запрос повторяется
FEED_RETRIES = 3                            # сколько повторов делать (паузы 1, 2, 4 секунды)


class FlibustaOPDS:

    def __init__(self):
        """
        Инициализация клиента OPDS для работы с Flibusta.
        
        Алгоритм:
            1. Устанавливает базовый URL для OPDS API
            2. Инициализирует переменную сессии как None
        """
        self.base_url = config.FLIBUSTA_OPDS_BASE_URL
        self.session = None

    async def _get_session(self):
        """
        Получить или создать HTTP сессию для запросов.
        
        Алгоритм:
            1. Проверяет наличие активной сессии
            2. Если сессии нет или она закрыта, создает новую с таймаутом
            3. Возвращает активную сессию
        
        Returns:
            aiohttp.ClientSession: HTTP сессия для выполнения запросов
        """
        if self.session is None or self.session.closed:
            logger.debug("Создание новой HTTP сессии")
            timeout = aiohttp.ClientTimeout(total=config.REQUEST_TIMEOUT)
            self.session = aiohttp.ClientSession(timeout=timeout)
        return self.session

    async def close(self):
        """
        Закрыть HTTP сессию.
        
        Алгоритм:
            1. Проверяет наличие активной сессии
            2. Если сессия открыта, закрывает ее
        """
        if self.session and not self.session.closed:
            logger.debug("Закрытие HTTP сессии")
            await self.session.close()

    def _parse_opds_entry(self, entry_elem) -> Optional[Dict]:
        """
        Парсит XML элемент entry из OPDS каталога в словарь с данными книги.
        
        Алгоритм:
            1. Извлекает базовую информацию (id, title, authors, updated, content)
            2. Обрабатывает все ссылки из элемента entry
            3. Определяет URL книги, обложки и ссылки для скачивания
            4. Извлекает ID книги из различных источников
            5. Формирует словарь с данными книги
        
        Args:
            entry_elem: XML элемент entry из OPDS каталога
            
        Returns:
            Optional[Dict]: Словарь с данными книги или None при ошибке парсинга
        """
        try:
            namespace = {'atom': 'http://www.w3.org/2005/Atom'}

            entry_id = entry_elem.find('atom:id', namespace) or entry_elem.find('{http://www.w3.org/2005/Atom}id')
            title_elem = entry_elem.find('atom:title', namespace) or entry_elem.find(
                '{http://www.w3.org/2005/Atom}title')
            author_elems = entry_elem.findall('atom:author/atom:name', namespace) or entry_elem.findall(
                '{http://www.w3.org/2005/Atom}author/{http://www.w3.org/2005/Atom}name')
            updated_elem = entry_elem.find('atom:updated', namespace) or entry_elem.find(
                '{http://www.w3.org/2005/Atom}updated')
            content_elem = entry_elem.find('atom:content', namespace) or entry_elem.find(
                '{http://www.w3.org/2005/Atom}content')

            links = entry_elem.findall('atom:link', namespace) or entry_elem.findall(
                '{http://www.w3.org/2005/Atom}link')

            book_data = {
                'id': entry_id.text if entry_id is not None else None,
                'title': title_elem.text if title_elem is not None else 'Без названия',
                'authors': [author.text for author in author_elems] if author_elems else [],
                'updated': updated_elem.text if updated_elem is not None else None,
                'content': content_elem.text if content_elem is not None else '',
                'download_links': {},
                'book_url': None,
                'cover_url': None
            }

            for link in links:
                rel = link.get('rel', '')
                href = link.get('href', '')
                type_attr = link.get('type', '')

                if rel == 'alternate' or 'html' in type_attr:
                    if href.startswith('http'):
                        book_data['book_url'] = href
                    else:
                        book_data['book_url'] = urljoin(config.FLIBUSTA_BASE_URL, href)

                if (rel == 'http://opds-spec.org/image' or
                        rel == 'x-stanza-cover-image'):
                    if not book_data.get('cover_url'):
                        if href.startswith('http'):
                            book_data['cover_url'] = href
                        else:
                            book_data['cover_url'] = urljoin(config.FLIBUSTA_BASE_URL, href)
                elif rel == 'http://opds-spec.org/thumbnail' or rel == 'x-stanza-cover-image-thumbnail':
                    if not book_data.get('cover_url'):
                        if href.startswith('http'):
                            book_data['cover_url'] = href
                        else:
                            book_data['cover_url'] = urljoin(config.FLIBUSTA_BASE_URL, href)

                if ('download' in rel or
                        'acquisition' in rel or
                        'opds-spec.org/acquisition' in rel or
                        rel.startswith('http://opds-spec.org/acquisition')):
                    fmt = self._detect_format(href, type_attr)
                    if fmt:
                        if href.startswith('http'):
                            book_data['download_links'][fmt] = href
                        else:
                            book_data['download_links'][fmt] = urljoin(config.FLIBUSTA_BASE_URL, href)

                    if not book_data.get('book_id'):
                        match = re.search(r'/b/(\d+)', href)
                        if match:
                            book_data['book_id'] = match.group(1)

            if not book_data['book_url']:
                book_id = self._extract_book_id(book_data['id'])
                if book_id:
                    book_data['book_url'] = f"{config.FLIBUSTA_BOOK_URL}/{book_id}"

            return book_data
        except Exception as e:
            logger.error(f"Ошибка парсинга entry: {e}", exc_info=True)
            return None

    def _extract_book_id(self, entry_id: str) -> Optional[str]:
        """
        Извлекает ID книги из строки идентификатора entry.
        
        Алгоритм:
            1. Проверяет наличие entry_id
            2. Разбивает строку по двоеточию и извлекает последнюю часть
            3. Проверяет, является ли извлеченная часть числом
            4. Если не удалось, ищет паттерн /b/число в строке
            5. Возвращает найденный ID или None
        
        Args:
            entry_id: Строка идентификатора entry из OPDS
            
        Returns:
            Optional[str]: ID книги или None, если не найден
        """
        if not entry_id:
            return None
        parts = entry_id.split(':')
        if len(parts) >= 3:
            book_id = parts[-1]
            if book_id.isdigit():
                return book_id
        if '/b/' in entry_id:
            match = re.search(r'/b/(\d+)', entry_id)
            if match:
                return match.group(1)
        return None

    def _detect_format(self, href: str, content_type: str) -> Optional[str]:
        """
        Определяет формат файла по URL и типу контента.
        
        Алгоритм:
            1. Приводит href и content_type к нижнему регистру
            2. Проверяет наличие паттернов форматов в href и content_type
            3. Возвращает найденный формат (fb2, epub, mobi, pdf, txt, rtf, html)
            4. Возвращает None, если формат не определен
        
        Args:
            href: URL ссылки на файл
            content_type: MIME-тип контента
            
        Returns:
            Optional[str]: Формат файла или None, если не определен
        """
        href_lower = href.lower()
        type_lower = content_type.lower()

        format_map = {
            'fb2': ['/fb2', 'fb2', 'fictionbook'],
            'epub': ['/epub', 'epub'],
            'mobi': ['/mobi', 'mobi', 'mobipocket'],
            'pdf': ['/pdf', 'pdf'],
            'txt': ['/txt', 'txt', 'text/plain'],
            'rtf': ['/rtf', 'rtf'],
            'html': ['/html', 'html']
        }

        for fmt, patterns in format_map.items():
            if any(pattern in href_lower or pattern in type_lower for pattern in patterns):
                return fmt

        return None

    # ------------------------------------------------------------------
    # Общие вспомогательные методы для работы с лентами
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_query(query: str) -> str:
        """
        Нормализует поисковый запрос: убирает лишние пробелы и кавычки по краям
        и приводит всё к нижнему регистру.
        
        Args:
            query: Исходный запрос пользователя
            
        Returns:
            str: Нормализованный запрос в нижнем регистре
        """
        return ' '.join(query.split()).strip().strip('"«»\'').lower()

    @staticmethod
    def _norm(text: str) -> str:
        """
        Приводит текст к виду для локального сравнения: нижний регистр, «ё» -> «е».
        
        Args:
            text: Исходный текст
            
        Returns:
            str: Нормализованный текст
        """
        return text.lower().replace('ё', 'е')

    async def _get_feed(self, url: str, params: Optional[Dict] = None, retries: int = FEED_RETRIES):
        """
        Загружает OPDS-ленту и возвращает корневой XML элемент.
        
        Алгоритм:
            1. Выполняет GET запрос
            2. При временной ошибке сервера (429, 500, 502, 503, 504), сетевой ошибке,
               таймауте или битом ответе повторяет запрос до `retries` раз
               с паузами 1, 2, 4 секунды
            3. Проверяет статус и парсит XML
            4. Возвращает корень или None, если все попытки неудачны
        
        Args:
            url: URL ленты
            params: Параметры запроса (опционально)
            retries: Сколько раз повторить запрос при временной ошибке
            
        Returns:
            Optional[Element]: Корневой элемент ленты или None
        """
        session = await self._get_session()
        for attempt in range(retries + 1):
            last = attempt >= retries
            try:
                async with session.get(url, params=params) as response:
                    logger.info(f"[SEARCH v8] GET {response.url} -> {response.status}")
                    if response.status in RETRY_STATUSES and not last:
                        logger.warning(f"[SEARCH v8] временная ошибка {response.status}, "
                                       f"повтор {attempt + 1}/{retries} через {2 ** attempt} с")
                    elif response.status != 200:
                        return None
                    else:
                        content = await response.text()
                        return ET.fromstring(content)
            except ET.ParseError as e:
                if last:
                    logger.error(f"Ошибка парсинга XML ({url}): {e}")
                    return None
                logger.warning(f"[SEARCH v8] битый ответ, повтор {attempt + 1}/{retries}: {e}")
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                if last:
                    logger.error(f"Ошибка запроса ({url}): {e!r}")
                    return None
                logger.warning(f"[SEARCH v8] сетевая ошибка {e!r}, повтор {attempt + 1}/{retries}")
            await asyncio.sleep(2 ** attempt)
        return None

    @staticmethod
    def _feed_entries(root) -> list:
        """
        Возвращает список entry из ленты.
        
        Args:
            root: Корневой элемент ленты
            
        Returns:
            list: Список XML элементов entry
        """
        return root.findall('.//atom:entry', ATOM_NS) or root.findall(f'.//{ATOM}entry')

    @staticmethod
    def _entry_links(entry) -> list:
        """
        Возвращает список ссылок внутри entry.
        
        Args:
            entry: XML элемент entry
            
        Returns:
            list: Список XML элементов link
        """
        return entry.findall('atom:link', ATOM_NS) or entry.findall(f'{ATOM}link')

    @staticmethod
    def _entry_text(entry, tag: str) -> str:
        """
        Возвращает текст дочернего элемента entry (title, id, content и т.д.).
        
        Args:
            entry: XML элемент entry
            tag: Имя тега без пространства имён
            
        Returns:
            str: Текст элемента или пустая строка
        """
        elem = entry.find(f'atom:{tag}', ATOM_NS)
        if elem is None:
            elem = entry.find(f'{ATOM}{tag}')
        return elem.text.strip() if elem is not None and elem.text else ''

    @staticmethod
    def _feed_next_href(root) -> Optional[str]:
        """
        Ищет ссылку на следующую страницу ленты (rel="next").
        
        Args:
            root: Корневой элемент ленты
            
        Returns:
            Optional[str]: href следующей страницы или None
        """
        for link in root.findall('atom:link', ATOM_NS) or root.findall(f'{ATOM}link'):
            if link.get('rel') == 'next':
                return link.get('href')
        return None

    def _books_from_feed(self, root, seen_ids: set, limit: int, current: int) -> List[Dict]:
        """
        Извлекает книги из ленты, пропуская каталоги и дубликаты.
        
        Алгоритм:
            1. Перебирает entry ленты
            2. Пропускает каталоги и записи без ссылки на скачивание
            3. Парсит entry в данные книги
            4. Определяет ID книги (из id записи или из ссылки на скачивание)
            5. Пропускает книги, ID которых уже встречался
            6. Останавливается, когда набрано limit (с учётом current)
        
        Args:
            root: Корневой элемент ленты
            seen_ids: Множество уже добавленных ID книг (изменяется)
            limit: Максимальное число книг
            current: Сколько книг уже набрано
            
        Returns:
            List[Dict]: Новые книги из этой ленты
        """
        books: List[Dict] = []
        for entry in self._feed_entries(root):
            has_download_link = False
            is_catalog = False

            for link in self._entry_links(entry):
                rel = link.get('rel', '')
                link_type = link.get('type', '')

                if rel.startswith('http://opds-spec.org/acquisition'):
                    has_download_link = True

                if ('catalog' in link_type.lower() and 'atom+xml' in link_type.lower()
                        and 'acquisition' not in rel):
                    is_catalog = True

            if is_catalog or not has_download_link:
                continue

            book_data = self._parse_opds_entry(entry)
            if not book_data:
                continue

            book_id = self._extract_book_id(book_data.get('id', '')) or book_data.get('book_id')
            if book_id:
                if book_id in seen_ids:
                    continue
                seen_ids.add(book_id)
                book_data['book_id'] = book_id

            books.append(book_data)
            if current + len(books) >= limit:
                break
        return books

    async def _fetch_books(self, url: str, params: Optional[Dict], limit: int, max_pages: int = 3) -> List[Dict]:
        """
        Загружает книги из ленты поиска с поддержкой нескольких страниц.
        
        Алгоритм:
            1. Загружает ленту
            2. Извлекает книги
            3. Если набрано меньше limit, берёт следующую страницу:
               по ссылке rel="next", а иначе через pageNumber
            4. Останавливается при достижении limit, при отсутствии новых книг
               или при достижении max_pages
        
        Args:
            url: URL ленты
            params: Параметры запроса (для поиска) или None
            limit: Максимальное число книг
            max_pages: Максимальное число запросов
            
        Returns:
            List[Dict]: Найденные книги
        """
        base_url = url
        base_params = dict(params) if params else None
        results: List[Dict] = []
        seen_ids: set = set()
        page = 0

        for _ in range(max_pages):
            root = await self._get_feed(url, params)
            if root is None:
                break

            new_books = self._books_from_feed(root, seen_ids, limit, len(results))
            results.extend(new_books)

            if len(results) >= limit or not new_books:
                break

            next_href = self._feed_next_href(root)
            if next_href:
                url = urljoin(config.FLIBUSTA_BASE_URL, next_href)
                params = None
            elif base_params is not None:
                page += 1
                url = base_url
                params = dict(base_params, pageNumber=page)
            else:
                break

        return results

    # ------------------------------------------------------------------
    # Поиск по названию
    # ------------------------------------------------------------------

    async def search_books(self, query: str, limit: int = config.MAX_SEARCH_RESULTS) -> List[Dict]:
        """
        Поиск книг ПО НАЗВАНИЮ через OPDS API Flibusta.
        
        Алгоритм:
            1. Приводит запрос к нижнему регистру
            2. Выполняет поиск searchType=books (с подгрузкой следующих страниц)
            3. Возвращает не более limit книг
        
        Args:
            query: Поисковый запрос (название книги)
            limit: Максимальное количество результатов (по умолчанию из config)
            
        Returns:
            List[Dict]: Список словарей с данными найденных книг
        """
        q = self._normalize_query(query)
        logger.info(f"[SEARCH v8] поиск по КНИГЕ: '{query}' -> '{q}', limit={limit}")
        try:
            results = await self._fetch_books(
                f"{self.base_url}/search", {'searchTerm': q, 'searchType': 'books'}, limit
            )
            logger.info(f"Поиск по названию завершен: найдено {len(results)} книг по запросу '{query}'")
            return results[:limit]
        except Exception as e:
            logger.error(f"Ошибка поиска по названию для запроса '{query}': {e}", exc_info=True)
            return []

    # ------------------------------------------------------------------
    # Поиск по автору
    # ------------------------------------------------------------------

    async def _search_authors_page(self, term: str, page: int) -> Optional[List[Dict]]:
        """
        Загружает одну страницу выдачи поиска авторов (searchType=authors).
        
        Алгоритм:
            1. Запрашивает страницу выдачи (для страницы > 0 добавляет pageNumber)
            2. Для каждой записи берёт ID автора (tag:author:<id>), имя и число книг
               (из текста вида «158 книг»)
        
        Args:
            term: Одно слово для поиска (Flibusta ищет по началу фамилии и по псевдонимам)
            page: Номер страницы выдачи, начиная с 0
            
        Returns:
            Optional[List[Dict]]: Список словарей {'id', 'name', 'count'} или None при ошибке
        """
        params = {'searchTerm': term, 'searchType': 'authors'}
        if page > 0:
            params['pageNumber'] = page
        root = await self._get_feed(f"{self.base_url}/search", params)
        if root is None:
            return None

        authors: List[Dict] = []
        for entry in self._feed_entries(root):
            match = re.search(r'author:(\d+)', self._entry_text(entry, 'id'))
            name = self._entry_text(entry, 'title')
            if not match or not name:
                continue
            count_match = re.search(r'(\d+)', self._entry_text(entry, 'content'))
            authors.append({
                'id': match.group(1),
                'name': name,
                'count': int(count_match.group(1)) if count_match else 0
            })
        return authors

    def _score_authors(self, authors: List[Dict], matched: Dict[str, set], nwords: List[str]) -> List[Dict]:
        """
        Сортирует найденных авторов по релевантности.
        
        Алгоритм:
            1. found_by: по скольким словам запроса Flibusta вернула этого автора
               (это учитывает псевдонимы: Роулинг находится по слову «гэлбрейт»)
            2. name_hits: сколько слов запроса есть в имени автора (для подсказки)
            3. Сортирует: сначала по found_by, затем по name_hits, затем по числу книг
        
        Args:
            authors: Кандидаты {'id', 'name', 'count'}
            matched: Для каждого ID автора — множество слов запроса, по которым он найден
            nwords: Слова запроса в нормализованном виде
            
        Returns:
            List[Dict]: Отсортированный список авторов
        """
        scored = []
        for author in authors:
            tokens = re.findall(r"\w+", self._norm(author['name']))
            name_hits = sum(1 for w in nwords if any(t.startswith(w) for t in tokens))
            found_by = len(matched.get(author['id'], ()))
            scored.append((found_by, name_hits, author))

        scored.sort(key=lambda x: (-x[0], -x[1], -x[2]['count'], x[2]['name']))
        return [author for _, _, author in scored]

    async def search_authors(self, query: str) -> List[Dict]:
        """
        Ищет авторов по имени, фамилии или псевдониму.
        
        Flibusta сопоставляет слово запроса с началом фамилии или с псевдонимом автора,
        поэтому каждое слово ищется отдельно, а результаты объединяются. Локально авторы
        не отбрасываются по имени: если Flibusta вернула автора по слову, он попадает в список.
        
        Алгоритм:
            1. Разбивает запрос на слова (не более 3)
            2. Параллельно ищет каждое слово (страница 0)
            3. Если на странице много авторов, догружает ещё страницы этого слова
            4. Объединяет авторов по ID и сортирует по релевантности (_score_authors)
            5. Возвращает до MAX_AUTHORS_LIST авторов
        
        Args:
            query: Запрос пользователя (имя, фамилия или псевдоним автора)
            
        Returns:
            List[Dict]: Список авторов {'id', 'name', 'count'}
        """
        q = self._normalize_query(query)
        words: List[str] = []
        for w in re.findall(r"[\w'-]+", q):
            if w not in words:
                words.append(w)
        words = words[:3]
        if not words:
            return []
        nwords = [self._norm(w) for w in words]
        logger.info(f"[SEARCH v8] поиск АВТОРОВ: '{query}' -> слова {words}")

        try:
            found: Dict[str, Dict] = {}
            matched: Dict[str, set] = {}

            def collect(term: str, page_list: Optional[List[Dict]]):
                for author in page_list or []:
                    found.setdefault(author['id'], author)
                    matched.setdefault(author['id'], set()).add(term)

            first_pages = await asyncio.gather(*[self._search_authors_page(w, 0) for w in words])
            for w, page_list in zip(words, first_pages):
                collect(w, page_list)

            need_more = [w for w, lst in zip(words, first_pages)
                         if lst and len(lst) >= AUTHOR_PAGE_THRESHOLD]
            if need_more:
                tasks = [self._search_authors_page(w, p)
                         for w in need_more for p in range(1, AUTHOR_SEARCH_PAGES)]
                more_pages = await asyncio.gather(*tasks)
                idx = 0
                for w in need_more:
                    for _ in range(1, AUTHOR_SEARCH_PAGES):
                        collect(w, more_pages[idx])
                        idx += 1

            ranked = self._score_authors(list(found.values()), matched, nwords)
            logger.info(f"[SEARCH v8] авторов найдено: {len(ranked)}, "
                        f"топ: {[(a['name'], len(matched.get(a['id'], ()))) for a in ranked[:3]]}")
            return ranked[:MAX_AUTHORS_LIST]
        except Exception as e:
            logger.error(f"Ошибка поиска авторов для запроса '{query}': {e}", exc_info=True)
            return []

    async def _fetch_author_catalog(self, author_id: str, catalog: str, max_pages: int, limit: int) -> List[Dict]:
        """
        Загружает книги автора из каталога (alphabet / time) со всех страниц.
        
        Алгоритм:
            1. Загружает страницу 0 (URL без номера)
            2. Если книги есть, параллельно загружает страницы 1..max_pages-1
               (URL с номером страницы в конце, не более AUTHOR_FETCH_CONCURRENCY одновременно)
            3. Собирает книги в порядке страниц, пропуская дубликаты
        
        Args:
            author_id: ID автора на Flibusta
            catalog: Имя каталога автора ('alphabet' или 'time')
            max_pages: Сколько страниц каталога загружать
            limit: Максимальное число книг
            
        Returns:
            List[Dict]: Книги автора
        """
        base = f"{self.base_url}/author/{author_id}/{catalog}"
        seen_ids: set = set()

        root0 = await self._get_feed(base)
        if root0 is None:
            return []
        results = self._books_from_feed(root0, seen_ids, limit, 0)
        if not results:
            return []

        if max_pages > 1 and len(results) < limit:
            sem = asyncio.Semaphore(AUTHOR_FETCH_CONCURRENCY)

            async def load(n: int):
                async with sem:
                    return await self._get_feed(f"{base}/{n}")

            roots = await asyncio.gather(*[load(n) for n in range(1, max_pages)])
            failed = 0
            for root in roots:
                if root is None:
                    failed += 1
                    continue
                results.extend(self._books_from_feed(root, seen_ids, limit, len(results)))
                if len(results) >= limit:
                    break
            if failed:
                logger.warning(f"[SEARCH v8] автор {author_id}: не удалось загрузить страниц: {failed}")

        return results

    async def get_author_books(self, author_id: str, total_hint: int = 0, limit: Optional[int] = None) -> List[Dict]:
        """
        Возвращает все книги автора (до limit).
        
        Алгоритм:
            1. Определяет, сколько страниц нужно: по числу книг автора (total_hint) и limit
            2. Загружает каталог «по алфавиту» (alphabet)
            3. Если он пуст или недоступен, пробует каталог «по дате» (time)
        
        Args:
            author_id: ID автора на Flibusta
            total_hint: Число книг автора из результатов поиска авторов (0, если неизвестно)
            limit: Максимальное число книг (по умолчанию config.MAX_AUTHOR_BOOKS)
            
        Returns:
            List[Dict]: Книги автора
        """
        limit = limit or getattr(config, 'MAX_AUTHOR_BOOKS', 400)
        max_pages = max(1, -(-limit // AUTHOR_BOOKS_PAGE_SIZE))
        if total_hint > 0:
            max_pages = min(max_pages, -(-total_hint // AUTHOR_BOOKS_PAGE_SIZE) + 1)

        logger.info(f"[SEARCH v8] книги автора {author_id}: ожидается {total_hint}, страниц до {max_pages}")
        try:
            for catalog in ('alphabet', 'time'):
                books = await self._fetch_author_catalog(author_id, catalog, max_pages, limit)
                if books:
                    logger.info(f"[SEARCH v8] автор {author_id}: каталог '{catalog}', книг {len(books)}")
                    return books[:limit]
                logger.warning(f"[SEARCH v8] автор {author_id}: каталог '{catalog}' пуст или недоступен")
            return []
        except Exception as e:
            logger.error(f"Ошибка загрузки книг автора {author_id}: {e}", exc_info=True)
            return []

    # ------------------------------------------------------------------
    # Информация о книге
    # ------------------------------------------------------------------

    async def get_book_info(self, book_id: str) -> Optional[Dict]:
        """
        Получает подробную информацию о книге по её ID.
        
        Алгоритм:
            1. Получает HTTP сессию
            2. Пытается найти книгу через поиск по ID
            3. Если не найдено, запрашивает напрямую через OPDS API
            4. Если не найдено, парсит HTML страницу книги
            5. Извлекает название, авторов, обложку и ссылки для скачивания
            6. Возвращает словарь с данными книги или пустой словарь
        
        Args:
            book_id: ID книги в системе Flibusta
            
        Returns:
            Optional[Dict]: Словарь с данными книги или None при ошибке
        """
        session = await self._get_session()
        logger.debug(f"Получение информации о книге с ID: {book_id}")

        try:
            search_url = f"{self.base_url}/search"
            params = {
                'searchTerm': book_id,
                'searchType': 'books'
            }

            try:
                logger.debug(f"Попытка найти книгу через поиск по ID: {book_id}")
                async with session.get(search_url, params=params) as response:
                    if response.status == 200:
                        content = await response.text()
                        root = ET.fromstring(content)

                        namespace = {'atom': 'http://www.w3.org/2005/Atom'}
                        entries = root.findall('.//atom:entry', namespace) or root.findall(
                            './/{http://www.w3.org/2005/Atom}entry')

                        for entry in entries:
                            entry_id = entry.find('atom:id', namespace) or entry.find('{http://www.w3.org/2005/Atom}id')
                            if entry_id is not None:
                                extracted_id = self._extract_book_id(entry_id.text)
                                if extracted_id == book_id:
                                    links = entry.findall('atom:link', namespace) or entry.findall(
                                        '{http://www.w3.org/2005/Atom}link')
                                    has_download_link = False

                                    for link in links:
                                        rel = link.get('rel', '')
                                        if (
                                                'acquisition' in rel and 'opds-spec.org/acquisition' in rel) or rel.startswith(
                                                'http://opds-spec.org/acquisition'):
                                            has_download_link = True
                                            break

                                    if has_download_link:
                                        book_data = self._parse_opds_entry(entry)
                                        if book_data:
                                            title = book_data.get('title', '')
                                            if title and title not in ['Новинки', 'По авторам', 'По сериям',
                                                                       'По жанрам', 'Моя полка']:
                                                book_data['book_id'] = book_id
                                                book_data['book_url'] = f"{config.FLIBUSTA_BASE_URL}/b/{book_id}"
                                                logger.debug(f"Книга {book_id} найдена через поиск")
                                                return book_data
            except Exception as e:
                logger.warning(f"Ошибка получения информации о книге {book_id} через поиск: {e}")

            opds_book_url = f"{self.base_url}/book/{book_id}"
            logger.debug(f"Попытка получить информацию о книге через OPDS API: {opds_book_url}")

            try:
                async with session.get(opds_book_url) as response:
                    if response.status == 200:
                        content = await response.text()
                        root = ET.fromstring(content)

                        namespace = {'atom': 'http://www.w3.org/2005/Atom'}
                        entry = root.find('atom:entry', namespace) or root.find('{http://www.w3.org/2005/Atom}entry')

                        if entry:
                            links = entry.findall('atom:link', namespace) or entry.findall(
                                '{http://www.w3.org/2005/Atom}link')
                            has_download_link = False
                            is_catalog = False

                            for link in links:
                                rel = link.get('rel', '')
                                link_type = link.get('type', '')

                                if ('acquisition' in rel and 'opds-spec.org/acquisition' in rel) or rel.startswith(
                                        'http://opds-spec.org/acquisition'):
                                    has_download_link = True

                                if 'catalog' in link_type.lower() and 'atom+xml' in link_type.lower() and 'acquisition' not in rel:
                                    is_catalog = True

                            if is_catalog or not has_download_link:
                                logger.warning(f"Получен каталог вместо книги для ID {book_id}")
                            else:
                                book_data = self._parse_opds_entry(entry)
                                if book_data:
                                    title = book_data.get('title', '')
                                    if title and title not in ['Новинки', 'По авторам', 'По сериям', 'По жанрам',
                                                               'Моя полка']:
                                        book_data['book_id'] = book_id
                                        book_data['book_url'] = f"{config.FLIBUSTA_BASE_URL}/b/{book_id}"
                                        logger.debug(f"Книга {book_id} найдена через OPDS API: '{title}'")
                                        return book_data
            except Exception as e:
                logger.warning(f"Ошибка получения информации о книге {book_id} через OPDS API: {e}")

            book_url = f"{config.FLIBUSTA_BASE_URL}/b/{book_id}"
            logger.debug(f"Попытка получить информацию о книге через HTML парсинг: {book_url}")
            try:
                async with session.get(book_url) as response:
                    if response.status == 200:
                        html_content = await response.text()

                        cover_url = None
                        cover_patterns = [
                            r'<img[^>]*src="([^"]*cover[^"]*)"[^>]*>',
                            r'<img[^>]*src="([^"]*image[^"]*)"[^>]*>',
                            r'<img[^>]*class="[^"]*cover[^"]*"[^>]*src="([^"]*)"[^>]*>',
                            r'<img[^>]*class="[^"]*book[^"]*"[^>]*src="([^"]*)"[^>]*>',
                        ]
                        for pattern in cover_patterns:
                            cover_match = re.search(pattern, html_content, re.IGNORECASE)
                            if cover_match:
                                cover_url = cover_match.group(1)
                                if not cover_url.startswith('http'):
                                    cover_url = urljoin(config.FLIBUSTA_BASE_URL, cover_url)
                                break

                        title_match = re.search(r'<h1[^>]*class="title"[^>]*>(.*?)</h1>', html_content, re.DOTALL)
                        if not title_match:
                            title_match = re.search(r'<h1[^>]*>(.*?)</h1>', html_content, re.DOTALL)

                        title = None
                        if title_match:
                            title = re.sub(r'<[^>]+>', '', title_match.group(1)).strip()
                            title = re.sub(r'\s+', ' ', title)
                            title = re.sub(r'\s*\([^)]*\)\s*$', '', title)

                        authors = []
                        author_block_patterns = [
                            r'<div[^>]*class="[^"]*author[^"]*"[^>]*>(.*?)</div>',
                            r'Автор[^:]*:\s*<a[^>]*href="/a/\d+"[^>]*>(.*?)</a>',
                            r'<a[^>]*href="/a/\d+"[^>]*class="[^"]*author[^"]*"[^>]*>(.*?)</a>',
                        ]

                        found_authors = False
                        for pattern in author_block_patterns:
                            matches = re.findall(pattern, html_content, re.IGNORECASE | re.DOTALL)
                            if matches:
                                for match in matches:
                                    if isinstance(match, tuple):
                                        match = match[-1]
                                    author_text = re.sub(r'<[^>]+>', '', match).strip()
                                    if author_text and author_text not in authors:
                                        authors.append(author_text)
                                if authors:
                                    found_authors = True
                                    break

                        if not found_authors:
                            content_match = re.search(r'<div[^>]*id="content"[^>]*>(.*?)</div>', html_content,
                                                      re.DOTALL | re.IGNORECASE)
                            if not content_match:
                                content_match = re.search(r'<div[^>]*class="[^"]*content[^"]*"[^>]*>(.*?)</div>',
                                                          html_content, re.DOTALL | re.IGNORECASE)

                            search_content = content_match.group(1) if content_match else html_content

                            author_matches = re.findall(r'<a[^>]*href="/a/(\d+)"[^>]*>(.*?)</a>', search_content)
                            if author_matches:
                                nav_words = ['Все', 'А', 'Б', 'В', 'Г', 'Д', 'Е', 'Ж', 'З', 'И', 'Й', 'К', 'Л', 'М',
                                             'Н', 'О', 'П', 'Р', 'С', 'Т', 'У', 'Ф', 'Х', 'Ц', 'Ч', 'Ш', 'Щ', 'Э', 'Ю',
                                             'Я']
                                for author_id, author_name in author_matches:
                                    author_text = re.sub(r'<[^>]+>', '', author_name).strip()
                                    if author_text and author_text not in nav_words:
                                        if author_text not in authors:
                                            authors.append(author_text)
                                        if len(authors) >= 3:
                                            break

                        download_links = {}

                        content_match = re.search(r'<div[^>]*id="content"[^>]*>(.*?)</div>', html_content,
                                                  re.DOTALL | re.IGNORECASE)
                        if not content_match:
                            content_match = re.search(r'<div[^>]*class="[^"]*content[^"]*"[^>]*>(.*?)</div>',
                                                      html_content, re.DOTALL | re.IGNORECASE)

                        search_content = content_match.group(1) if content_match else html_content

                        format_patterns = [
                            r'href="([^"]*/b/' + re.escape(
                                book_id) + r'/(fb2|epub|mobi|pdf|txt|rtf|html|djvu)(?:\?[^"]*)?)"',
                            r'href="([^"]*/b/\d+/(fb2|epub|mobi|pdf|txt|rtf|html|djvu)(?:\?[^"]*)?)"',
                            r'href=["\']([^"\']*/b/' + re.escape(
                                book_id) + r'/(fb2|epub|mobi|pdf|txt|rtf|html|djvu)(?:\?[^"\']*)?)["\']',
                        ]

                        all_format_links = []
                        for pattern in format_patterns:
                            matches = re.findall(pattern, html_content, re.IGNORECASE)
                            if matches:
                                all_format_links = matches
                                break

                        for link_data in all_format_links:
                            if isinstance(link_data, tuple):
                                link, fmt = link_data
                            else:
                                link = link_data
                                fmt_match = re.search(r'/(fb2|epub|mobi|pdf|txt|rtf|html|djvu)(?:\?|$)', link,
                                                      re.IGNORECASE)
                                if not fmt_match:
                                    continue
                                fmt = fmt_match.group(1)

                            fmt_lower = fmt.lower()
                            if fmt_lower not in download_links:
                                if book_id in link:
                                    clean_link = link.split('?')[0].split('"')[0].split("'")[0]
                                    if not clean_link.startswith('http'):
                                        clean_link = urljoin(config.FLIBUSTA_BASE_URL, clean_link)
                                    download_links[fmt_lower] = clean_link

                        if not download_links:
                            download_section = re.search(
                                r'(<a[^>]*href="[^"]*/b/' + re.escape(book_id) + r'/[^"]*"[^>]*>.*?</a>)', html_content,
                                re.IGNORECASE | re.DOTALL)
                            if download_section:
                                section_content = download_section.group(1)
                                format_links = re.findall(r'href="([^"]*/b/' + re.escape(
                                    book_id) + r'/(fb2|epub|mobi|pdf|txt|rtf|html|djvu))', section_content,
                                                          re.IGNORECASE)
                                for link, fmt in format_links:
                                    fmt_lower = fmt.lower()
                                    if fmt_lower not in download_links:
                                        clean_link = link.split('?')[0]
                                        if not clean_link.startswith('http'):
                                            clean_link = urljoin(config.FLIBUSTA_BASE_URL, clean_link)
                                        download_links[fmt_lower] = clean_link

                        if title and title not in ['Новинки', 'По авторам', 'По сериям', 'По жанрам', 'Моя полка']:
                            book_data = {
                                'id': f"tag:book:{book_id}",
                                'book_id': book_id,
                                'book_url': book_url,
                                'download_links': download_links,
                                'title': title,
                                'authors': authors,
                                'cover_url': cover_url
                            }

                            logger.debug(f"Книга {book_id} найдена через HTML парсинг: '{title}'")
                            return book_data
            except Exception as e:
                logger.warning(f"Ошибка парсинга HTML страницы для книги {book_id}: {e}")

            book_data = {
                'id': f"tag:book:{book_id}",
                'book_id': book_id,
                'book_url': book_url,
                'download_links': {},
                'title': None,
                'authors': []
            }

            logger.warning(f"Не удалось получить полную информацию о книге {book_id}, возвращаются базовые данные")
            return book_data
        except Exception as e:
            logger.error(f"Критическая ошибка получения информации о книге {book_id}: {e}", exc_info=True)
            return None

    def get_book_download_url(self, book_id: str, file_type: str = 'fb2') -> str:
        """
        Формирует URL для скачивания книги в указанном формате.
        
        Алгоритм:
            1. Приводит file_type к нижнему регистру
            2. Формирует URL по шаблону: BASE_URL/b/BOOK_ID/FILE_TYPE
        
        Args:
            book_id: ID книги в системе Flibusta
            file_type: Формат файла (fb2, epub, mobi, pdf, txt, rtf, html)
            
        Returns:
            str: URL для скачивания книги
        """
        return f"{config.FLIBUSTA_BOOK_URL}/{book_id}/{file_type.lower()}"

    def get_available_formats(self, book_data: Dict) -> List[str]:
        """
        Извлекает список доступных форматов для скачивания книги.
        
        Алгоритм:
            1. Проверяет наличие ключа 'download_links' в данных книги
            2. Если ссылки есть, возвращает список ключей (форматов)
            3. Если ссылок нет, возвращает пустой список
        
        Args:
            book_data: Словарь с данными книги
            
        Returns:
            List[str]: Список доступных форматов (fb2, epub, mobi и т.д.)
        """
        if 'download_links' in book_data and book_data['download_links']:
            return list(book_data['download_links'].keys())
        return []
