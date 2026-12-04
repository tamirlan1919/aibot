import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urldefrag, urljoin, urlsplit

import feedparser
import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from app.api.schemas import NewsItemCreate
from app.config import settings
from app.models import Source
from app.utils import news_id


logger = logging.getLogger(__name__)

USER_AGENT = 'Mozilla/5.0 (compatible; aibot/1.0)'
SUMMARY_LIMIT = 1000


class SiteParseException(Exception):
    pass


def _make_http() -> requests.Session:
    retry = Retry(
        total=3,
        backoff_factor=1,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=['GET'],
        respect_retry_after_header=True,
    )
    session = requests.Session()
    session.headers['User-Agent'] = USER_AGENT
    session.mount('http://', HTTPAdapter(max_retries=retry))
    session.mount('https://', HTTPAdapter(max_retries=retry))
    return session


def fetch(url: str) -> requests.Response:
    try:
        with _make_http() as http:
            resp = http.get(url, timeout=settings.http_timeout)
            resp.raise_for_status()
            return resp
    except requests.RequestException as exc:
        raise SiteParseException(f'Не удалось загрузить {url}: {exc}') from exc


def is_feed(resp: requests.Response) -> bool:
    content_type = resp.headers.get('Content-Type', '').split(';', 1)[0].lower()
    if 'rss' in content_type or 'atom' in content_type:
        return True
    if 'html' in content_type:
        return False
    head = resp.content[:2048].lstrip(b'\xef\xbb\xbf \t\r\n')
    head = re.sub(rb'^<\?xml[^>]*>\s*', b'', head, flags=re.IGNORECASE)
    head = re.sub(rb'^(?:\s*<!--.*?-->\s*)+', b'', head, flags=re.DOTALL)
    return bool(re.match(rb'<(?:rss|feed|rdf:RDF)(?:\s|>)', head, re.IGNORECASE))


def _text(markup: str | None) -> str:
    if not markup:
        return ''
    return ' '.join(BeautifulSoup(markup, 'html.parser').stripped_strings)


def _url(base_url: str, link: str | None) -> str | None:
    if not link:
        return None
    if link.strip().startswith('#'):
        return None
    absolute, _ = urldefrag(urljoin(base_url, link.strip()))
    if len(absolute) > 1024 or urlsplit(absolute).scheme not in ('http', 'https'):
        return None
    return absolute


def _entry_date(entry) -> datetime:
    parsed = entry.get('published_parsed') or entry.get('updated_parsed')
    if parsed:
        return datetime(*parsed[:6], tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


def parse_feed(content: bytes, source: Source, base_url: str | None = None) -> list[NewsItemCreate]:
    feed = feedparser.parse(content)
    if feed.bozo and not feed.entries:
        raise SiteParseException(f'Некорректная RSS/Atom-лента: {feed.bozo_exception}')
    if not feed.version and not feed.entries:
        raise SiteParseException('Ответ не является RSS/Atom-лентой')

    items: list[NewsItemCreate] = []
    for entry in feed.entries:
        title = _text(entry.get('title'))[:1024]
        if not title:
            continue
        link = _url(base_url or source.url, entry.get('link'))
        key = entry.get('id') or link
        if not key:
            continue
        summary = _text(entry.get('summary') or entry.get('description'))[:SUMMARY_LIMIT]
        items.append(NewsItemCreate(
            id=news_id('site', source.url, url=link, external_id=entry.get('id')),
            title=title,
            url=link,
            summary=summary,
            source=source.name,
            published_at=_entry_date(entry),
        ))
    return items


def _html_date(article) -> datetime:
    time_tag = article.find('time', datetime=True)
    value = time_tag.get('datetime') if time_tag else None
    if value:
        try:
            parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            try:
                parsed = parsedate_to_datetime(value)
            except (TypeError, ValueError):
                parsed = None
        if parsed:
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


def parse_html(content: bytes, source: Source, base_url: str | None = None,
               encoding: str | None = None) -> list[NewsItemCreate]:
    soup = BeautifulSoup(content, 'html.parser', from_encoding=encoding)
    articles = soup.find_all('article')
    items: list[NewsItemCreate] = []
    for article in articles:
        heading = article.find(['h1', 'h2', 'h3'])
        if not heading:
            continue
        title = heading.get_text(' ', strip=True)[:1024]
        anchor = heading.find('a', href=True) or article.find('a', href=True)
        link = _url(base_url or source.url, anchor.get('href') if anchor else None)
        if not anchor and len(articles) == 1:
            link = _url(base_url or source.url, base_url or source.url)
        if not title or not link:
            continue
        summary = ' '.join(p.get_text(' ', strip=True) for p in article.find_all('p'))[:SUMMARY_LIMIT]
        items.append(NewsItemCreate(
            id=news_id('site', source.url, url=link),
            title=title,
            url=link,
            summary=summary,
            source=source.name,
            published_at=_html_date(article),
        ))
    return items


def _linked_feeds(content: bytes, base_url: str, encoding: str | None = None) -> list[str]:
    soup = BeautifulSoup(content, 'html.parser', from_encoding=encoding)
    links: list[str] = []
    for tag in soup.find_all('link', href=True):
        if 'alternate' not in tag.get('rel', []):
            continue
        if not any(kind in tag.get('type', '').lower() for kind in ('rss', 'atom')):
            continue
        link = _url(base_url, tag['href'])
        if link and link not in links:
            links.append(link)
    return links


def _parse_site_sync(source: Source) -> list[NewsItemCreate]:
    response = fetch(source.url)
    if is_feed(response):
        items = parse_feed(response.content, source, response.url)
    else:
        content_type = response.headers.get('Content-Type', '').lower()
        if content_type and 'html' not in content_type:
            raise SiteParseException(f'Неподдерживаемый тип содержимого: {content_type}')
        for feed_url in _linked_feeds(response.content, response.url, response.encoding):
            try:
                feed_response = fetch(feed_url)
                items = parse_feed(feed_response.content, source, feed_response.url)
                break
            except SiteParseException as exc:
                logger.warning('Не удалось прочитать ленту %s: %s', feed_url, exc)
        else:
            items = parse_html(response.content, source, response.url, response.encoding)

    since = datetime.now(timezone.utc) - timedelta(hours=settings.parse_since_hours)
    return [item for item in items if item.published_at >= since][:settings.parse_limit]


async def parse_site(source: Source) -> list[NewsItemCreate]:
    """Загрузить сайт, выбрать RSS/Atom или статический HTML и вернуть новости."""
    return await asyncio.to_thread(_parse_site_sync, source)
