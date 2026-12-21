"""Объявления общины Обреновац. Лента нужна для поиска, доказательство даёт страница."""
import asyncio
import re
from datetime import UTC, datetime

from bs4 import BeautifulSoup, Tag

from relocant_media.collectors.base import ArticleBatchError, RawItem
from relocant_media.collectors.venue_feed import VenueFeedCollector, parse_venue_feed

SOURCE_ID = "obrenovac_news"
ARTICLE = re.compile(r"https://obrenovac\.rs/[a-z0-9]+(?:-[a-z0-9]+)+/")
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_RSS_NAMES = {
    "Мон": "Mon", "Туе": "Tue", "Wед": "Wed", "Вед": "Wed", "Тху": "Thu", "Фри": "Fri",
    "Сат": "Sat", "Сун": "Sun", "Јан": "Jan", "Феб": "Feb", "Мар": "Mar", "Апр": "Apr",
    "Маy": "May", "Мај": "May", "Јун": "Jun", "Јул": "Jul", "Ауг": "Aug", "Сеп": "Sep",
    "Оцт": "Oct", "Нов": "Nov", "Дец": "Dec",
}


def _publication_date(value: str | None) -> datetime | None:
    # Сайт иногда транслитерирует даже английские сокращения в pubDate.
    # Меняем только два имени внутри даты, не текст, адрес или часовой пояс.
    if not value or not (match := re.fullmatch(
        r"(\w{3}), (\d{1,2}) (\w{3}) (\d{4} \d{2}:\d{2}:\d{2} [+-]\d{4})", value,
    )):
        return None
    weekday, day, month, rest = match.groups()
    try:
        number = _MONTHS.index(_RSS_NAMES.get(month, month)) + 1
        stamp = datetime.strptime(f"{day} {number:02d} {rest}", "%d %m %Y %H:%M:%S %z")
    except ValueError:
        return None
    if _WEEKDAYS[stamp.weekday()] != _RSS_NAMES.get(weekday, weekday):
        return None
    return stamp.astimezone(UTC)


def _one(page: BeautifulSoup, selector: str) -> Tag:
    tags = page.select(selector, limit=2)
    if len(tags) != 1:
        raise ValueError("Неоднозначная разметка объявления Обреноваца")
    return tags[0]


def _stamp(value: object) -> datetime:
    # На кириллической версии страницы шаблон переводит разделитель T в Т.
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}[TТ]\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})", value,
    ):
        raise ValueError("Нет даты публикации с часовым поясом")
    return datetime.fromisoformat(value.replace("Т", "T")).astimezone(UTC)


def parse_notice(html: str, url: str, *, feed_time: datetime | None = None) -> RawItem:
    page = BeautifulSoup(html, "html.parser")
    # На сайте две канонические ссылки, отличающиеся только замыкающим слешем.
    canonical = [tag.get("href") for tag in page.select('link[rel="canonical"]')]
    links = canonical + [tag.get("content") for tag in page.select('meta[property="og:url"]')]
    if (not ARTICLE.fullmatch(url) or url not in canonical
            or any(link not in (url, url[:-1]) for link in links)):
        raise ValueError("Ссылка не совпадает со страницей объявления")
    published = _stamp(_one(page, 'meta[property="article:published_time"]').get("content"))
    visible = _stamp(_one(page, "main time.entry-date.published").get("datetime"))
    if (published != visible or published > datetime.now(UTC)
            or feed_time is not None and feed_time != published):
        raise ValueError("Не подтверждена дата публикации Обреноваца")
    title = _one(page, "main .post_title.entry-title").get_text(" ", strip=True)
    content = _one(page, "main .post_content")
    for tag in content.select("script, style, form, noscript, nav, [hidden]"):
        tag.decompose()
    body = content.get_text(" ", strip=True)
    if not title or len(body) < 120:
        raise ValueError("Нет полного текста объявления Обреноваца")
    return RawItem(SOURCE_ID, url, url, title, body, published, published_at_precision="instant")


class ObrenovacNewsCollector(VenueFeedCollector):
    _deadline: float | None = None
    empty_reason = "no_recent_announcements"

    async def _entries(self, *, discover: bool = True) -> list[RawItem]:
        # Лента WordPress сохраняет прошлые объявления даже в дни без новостей.
        # Пустой или посторонний ответ не подтверждает отсутствие свежих записей.
        feed = self._source.extraction.feed_url
        if feed != "https://obrenovac.rs/feed/":
            raise ValueError("Неизвестный адрес ленты Обреноваца")
        xml = await self._fetch(feed)
        if not re.search(r"<rss(?:\s|>)", xml):
            raise ValueError("Обреновац не вернул ленту RSS")
        def date(value: str | None) -> datetime | None:
            stamp = _publication_date(value)
            if stamp is None:
                self._record_failure(feed, ValueError("Неизвестная дата в ленте Обреноваца"))
            return stamp

        entries = parse_venue_feed(xml, self._source, discover=discover, publication_date=date)
        if not entries:
            raise ValueError("Нет записей Обреноваца с подтверждёнными ссылкой и датой")
        return entries

    async def collect(self) -> list[RawItem]:
        self._deadline = asyncio.get_running_loop().time() + 25
        try:
            return await super().collect()
        except ValueError as error:
            if self.item_failures:
                raise ArticleBatchError(
                    "Не удалось прочитать объявления Обреноваца", self.item_failures,
                ) from error
            raise
        finally:
            self._deadline = None

    async def _fetch(self, url: str) -> str:
        # Общий предел на ленту и все её страницы. Ошибка одной страницы
        # остаётся в item_failures, уже проверенные объявления сохраняются.
        loop = asyncio.get_running_loop()
        deadline = self._deadline if self._deadline is not None else loop.time() + 25
        try:
            if loop.time() >= deadline:
                raise TimeoutError
            async with asyncio.timeout_at(deadline):
                return await super()._fetch(url)
        except TimeoutError as error:
            raise ValueError("Истекло время чтения объявлений Обреноваца") from error

    async def _collect_article(
        self, url: str, entry: RawItem | None, *, require_page: bool = False,
        gallery_calendar: str | None = None,
    ) -> RawItem:
        if self._source.id != SOURCE_ID or not ARTICLE.fullmatch(url):
            raise ValueError("Ожидается ссылка на новость Обреноваца")
        # Без выбора языка первый и последующие ответы различаются даже
        # в обозначениях единиц. Сохраняем оригинал, не заменяем буквы сами.
        return parse_notice(await self._fetch(url + "?rstr=cyr"), url,
                            feed_time=entry.published_at if entry else None)

    async def collect_url(self, url: str, *, require_page: bool = False) -> RawItem:
        return await self._collect_article(url, None, require_page=True)
