async def search_books(self, query: str, limit: int = config.MAX_SEARCH_RESULTS) -> List[Dict]:
        """
        Выполняет поиск книг через OPDS API Flibusta с поддержкой нескольких страниц.
        
        Алгоритм:
            1. Получает HTTP сессию
            2. Выполняет GET запрос к OPDS API
            3. Парсит XML ответ и фильтрует каталоги
            4. Парсит каждую entry в данные книги, пропуская дубликаты
            5. Если набрано меньше limit, запрашивает следующую страницу:
               по ссылке rel="next", а если её нет, через параметр pageNumber
            6. Останавливается, когда достигнут limit, страницы закончились
               или новая страница не добавила книг
            7. Возвращает список найденных книг
        
        Args:
            query: Поисковый запрос (название книги или автор)
            limit: Максимальное количество результатов (по умолчанию из config)
            
        Returns:
            List[Dict]: Список словарей с данными найденных книг
        """
        session = await self._get_session()
        ns = {'atom': 'http://www.w3.org/2005/Atom'}
        atom = '{http://www.w3.org/2005/Atom}'

        search_url = f"{self.base_url}/search"
        url = search_url
        params = {'searchTerm': query, 'searchType': 'books'}
        page = 0
        max_pages = 5  # защита от бесконечного цикла
        results: List[Dict] = []
        seen_ids = set()

        logger.info(f"[SEARCH v2] старт: запрос='{query}', limit={limit}")

        try:
            for request_no in range(1, max_pages + 1):
                async with session.get(url, params=params) as response:
                    logger.info(f"[SEARCH v2] запрос #{request_no}: {response.url} -> статус {response.status}")
                    if response.status != 200:
                        break
                    content = await response.text()

                try:
                    root = ET.fromstring(content)
                except ET.ParseError as e:
                    logger.error(f"Ошибка парсинга XML для запроса '{query}': {e}", exc_info=True)
                    break

                entries = root.findall('.//atom:entry', ns) or root.findall(f'.//{atom}entry')

                feed_links = root.findall('atom:link', ns) or root.findall(f'{atom}link')
                feed_rels = [(l.get('rel'), l.get('href')) for l in feed_links]
                logger.info(f"[SEARCH v2] запрос #{request_no}: entries={len(entries)}, ссылки фида={feed_rels}")

                if not entries:
                    break

                new_count = 0
                for entry in entries:
                    links = entry.findall('atom:link', ns) or entry.findall(f'{atom}link')
                    has_download_link = False
                    is_catalog = False

                    for link in links:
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

                    book_id = self._extract_book_id(book_data.get('id', ''))
                    if book_id:
                        if book_id in seen_ids:
                            continue
                        seen_ids.add(book_id)
                        book_data['book_id'] = book_id

                    results.append(book_data)
                    new_count += 1

                    if len(results) >= limit:
                        break

                logger.info(f"[SEARCH v2] запрос #{request_no}: новых книг={new_count}, всего={len(results)}")

                if len(results) >= limit or new_count == 0:
                    break

                # Следующая страница: сначала rel="next", иначе pageNumber
                next_href = None
                for link in feed_links:
                    if link.get('rel') == 'next':
                        next_href = link.get('href')
                        break

                if next_href:
                    url = urljoin(config.FLIBUSTA_BASE_URL, next_href)
                    params = None  # URL уже содержит параметры запроса
                else:
                    page += 1
                    url = search_url
                    params = {'searchTerm': query, 'searchType': 'books', 'pageNumber': page}

            logger.info(f"Поиск завершен: найдено {len(results)} книг по запросу '{query}'")
            return results

        except aiohttp.ClientError as e:
            logger.error(f"Ошибка HTTP запроса при поиске '{query}': {e}", exc_info=True)
            return results
        except Exception as e:
            logger.error(f"Ошибка поиска для запроса '{query}': {e}", exc_info=True)
            return results
