import asyncio
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from requests import Response

from app.models import Source, SourceType
from app.news_parser.sites import SiteParseException, is_feed, parse_feed, parse_html, parse_site


def response(url: str, content: bytes, content_type: str) -> Response:
    result = Response()
    result.url = url
    result._content = content
    result.headers['Content-Type'] = content_type
    result.status_code = 200
    return result


class SiteParserTests(unittest.TestCase):
    def setUp(self):
        self.source = Source(type=SourceType.site, name='Example', url='https://example.test/news')

    def test_is_feed_distinguishes_html_and_xml(self):
        self.assertFalse(is_feed(response('https://example.test', b'<html></html>', 'text/html')))
        self.assertTrue(is_feed(response('https://example.test/rss', b'', 'application/rss+xml')))
        self.assertTrue(is_feed(response('https://example.test/rss', b'<?xml version="1.0"?><rss></rss>', 'application/xml')))
        self.assertTrue(is_feed(response('https://example.test/rss', b'<!-- feed --><rss></rss>', 'application/xml')))
        self.assertFalse(is_feed(response('https://example.test/map', b'<urlset></urlset>', 'application/xml')))

    def test_feed_returns_all_entries_and_prefers_publication_date(self):
        content = b'''<feed xmlns="http://www.w3.org/2005/Atom">
            <entry><title>First</title><id>one</id><link href="/one"/>
                <summary><![CDATA[<p>Some <b>text</b></p>]]></summary>
                <published>2026-12-01T10:00:00Z</published>
                <updated>2026-12-04T10:00:00Z</updated>
            </entry>
            <entry><title>Second</title><id>two</id><link href="/two"/></entry>
        </feed>'''
        items = parse_feed(content, self.source, 'https://example.test/feed')
        self.assertEqual([item.title for item in items], ['First', 'Second'])
        self.assertEqual(items[0].url, 'https://example.test/one')
        self.assertEqual(items[0].summary, 'Some text')
        self.assertEqual(items[0].published_at, datetime(2026, 12, 1, 10, tzinfo=timezone.utc))
        self.assertEqual(items[0].source, 'Example')
        self.assertEqual(items[0].id, parse_feed(content, self.source)[0].id)

    def test_empty_feed_returns_list_and_malformed_feed_fails(self):
        self.assertEqual(parse_feed(b'<rss><channel></channel></rss>', self.source), [])
        with self.assertRaises(SiteParseException):
            parse_feed(b'not a feed', self.source)

    def test_html_articles_have_absolute_links_and_dates(self):
        content = b'''<html><body>
            <article><h2><a href="/one#comments">First</a></h2>
                <time datetime="2026-12-04T12:00:00+03:00"></time><p>Summary</p></article>
            <article><h2><a href="/two">Second</a></h2><p>More</p></article>
            <article><h2><a href="javascript:alert(1)">Invalid</a></h2></article>
        </body></html>'''
        items = parse_html(content, self.source)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].url, 'https://example.test/one')
        self.assertEqual(items[0].summary, 'Summary')
        self.assertEqual(items[0].published_at.utcoffset().total_seconds(), 10800)

    def test_site_discovers_linked_feed(self):
        page = response('https://example.test/news', b'''<html><head>
            <link rel="alternate" type="application/rss+xml" href="/rss"/>
            </head><body><article><h2><a href="/html">HTML</a></h2></article></body></html>''', 'text/html')
        feed = response('https://example.test/rss', b'''<rss version="2.0"><channel>
            <item><title>RSS</title><link>https://example.test/rss-item</link></item>
            </channel></rss>''', 'application/rss+xml')
        with patch('app.news_parser.sites.fetch', side_effect=[page, feed]) as fetch:
            items = asyncio.run(parse_site(self.source))
        self.assertEqual([item.title for item in items], ['RSS'])
        self.assertEqual(fetch.call_args_list[1].args[0], 'https://example.test/rss')

    def test_site_reads_direct_feed(self):
        feed = response('https://example.test/news', b'''<rss version="2.0"><channel>
            <item><title>Direct</title><link>https://example.test/direct</link></item>
            </channel></rss>''', 'application/rss+xml')
        with patch('app.news_parser.sites.fetch', return_value=feed) as fetch:
            items = asyncio.run(parse_site(self.source))
        self.assertEqual([item.title for item in items], ['Direct'])
        fetch.assert_called_once_with('https://example.test/news')

    def test_site_falls_back_to_html_if_linked_feed_fails(self):
        page = response('https://example.test/news', b'''<html><head>
            <link rel="alternate" type="application/rss+xml" href="/rss"/>
            </head><body><article><h2><a href="/html">HTML</a></h2></article></body></html>''', 'text/html')
        with patch('app.news_parser.sites.fetch', side_effect=[page, SiteParseException('offline')]):
            items = asyncio.run(parse_site(self.source))
        self.assertEqual([item.title for item in items], ['HTML'])


if __name__ == '__main__':
    unittest.main()
