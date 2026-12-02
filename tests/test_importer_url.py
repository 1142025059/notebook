import time
import unittest
from unittest.mock import patch

from app.ai import importer_url
from app.ai.importer_url import _check_url, extract_content, fetch_url_text
from app.ai.llm import AIError


PAGE_WITH_KNOWN = """
<html><head><title>B站 一二面凉经_牛客网</title></head>
<body>
  <nav><a href="/">首页</a><a href="/jobs">职位</a></nav>
  <h1>B站 一二面凉经</h1>
  <div class="feed-content-text">
    11.19 一面<br />1. 告警表是如何设计的，表字段包括哪些？<br />
    2. kafka 消息重复，下游是如何做幂等的？<br />
    八股：数据库问到了隔离级别、多版本并发控制、explain 关键字段。
  </div>
  <div class="comment-list">
    <div>用户A：太强了，膜拜大佬，这个面经很有价值，请问最后去哪个公司了呀</div>
  </div>
  <footer>Copyright 牛客网</footer>
</body></html>
"""

PAGE_GENERIC = """
<html><head><title>Redis 面经</title><script>var a = "脚本里的文字不该出现";</script></head>
<body>
  <div class="layout">
    <div class="sidebar"><a href="/1">分类一</a><a href="/2">分类二</a></div>
    <article>
      <p>一面问了缓存穿透、缓存击穿和缓存雪崩的区别，以及布隆过滤器怎么用。</p>
      <p>还问了 Redis 持久化 RDB 与 AOF 的取舍，主从复制的全量同步过程。</p>
      <p>手撕：用 Redis 实现一个分布式锁，要考虑到锁续期和误删的问题。</p>
    </article>
  </div>
</body></html>
"""

PAGE_EMPTY = "<html><head><title>登录</title></head><body><div>请先登录</div></body></html>"


class ExtractContentTest(unittest.TestCase):
    def test_known_container_skips_nav_and_comments(self):
        title, text = extract_content(PAGE_WITH_KNOWN)
        self.assertIn("一二面凉经", title)
        self.assertIn("告警表是如何设计的", text)
        self.assertIn("kafka 消息重复", text)
        # 导航、评论、页脚都不该混进正文
        self.assertNotIn("职位", text)
        self.assertNotIn("膜拜大佬", text)
        self.assertNotIn("Copyright", text)

    def test_generic_fallback_picks_article(self):
        _title, text = extract_content(PAGE_GENERIC)
        self.assertIn("缓存穿透", text)
        self.assertIn("分布式锁", text)
        self.assertNotIn("脚本里的文字", text)
        self.assertNotIn("分类一", text)

    def test_br_becomes_newline(self):
        _title, text = extract_content(PAGE_WITH_KNOWN)
        self.assertIn("11.19 一面\n", text)

    def test_blank_page_yields_short_text(self):
        _title, text = extract_content(PAGE_EMPTY)
        self.assertLess(len(text), 80)


class UrlGuardTest(unittest.TestCase):
    def test_adds_scheme(self):
        self.assertEqual(_check_url("www.nowcoder.com/feed/1"),
                         "https://www.nowcoder.com/feed/1")

    def test_strips_fragment(self):
        self.assertEqual(_check_url("https://a.com/p#part"), "https://a.com/p")

    def test_rejects_non_http(self):
        with self.assertRaises(AIError):
            _check_url("file:///etc/passwd")

    def test_rejects_local_hosts(self):
        for url in ("http://127.0.0.1:8000/", "http://localhost/",
                    "http://192.168.1.10/x", "http://10.0.0.1/"):
            with self.assertRaises(AIError):
                _check_url(url)


class FetchUrlTextTest(unittest.TestCase):
    def setUp(self):
        importer_url._CACHE.clear()
        importer_url._HOST_LAST.clear()

    def test_returns_header_and_body(self):
        with patch("app.ai.importer_url._fetch", return_value=PAGE_WITH_KNOWN):
            text = fetch_url_text("https://www.nowcoder.com/feed/main/detail/35c1")
        self.assertIn("来源链接：https://www.nowcoder.com/feed/main/detail/35c1", text)
        self.assertIn("标题：B站 一二面凉经_牛客网", text)
        self.assertIn("告警表是如何设计的", text)

    def test_raises_when_body_too_short(self):
        with patch("app.ai.importer_url._fetch", return_value=PAGE_EMPTY):
            with self.assertRaises(AIError):
                fetch_url_text("https://example.com/login")

    def test_same_link_reuses_cache(self):
        with patch("app.ai.importer_url._fetch", return_value=PAGE_WITH_KNOWN) as fetch:
            first = fetch_url_text("https://www.nowcoder.com/feed/main/detail/35c1")
            second = fetch_url_text("https://www.nowcoder.com/feed/main/detail/35c1")
        self.assertEqual(first, second)
        self.assertEqual(fetch.call_count, 1)   # 重复点解析不再打扰对方站点

    def test_failed_fetch_is_not_cached(self):
        with patch.object(importer_url, "MIN_HOST_INTERVAL", 0.0), \
             patch("app.ai.importer_url._fetch", return_value=PAGE_EMPTY) as fetch:
            for _ in range(2):
                with self.assertRaises(AIError):
                    fetch_url_text("https://example.com/login")
        self.assertEqual(fetch.call_count, 2)

    def test_same_host_is_throttled(self):
        with patch.object(importer_url, "MIN_HOST_INTERVAL", 0.05), \
             patch("app.ai.importer_url._fetch", return_value=PAGE_WITH_KNOWN):
            fetch_url_text("https://example.com/a")
            start = time.monotonic()
            fetch_url_text("https://example.com/b")
            elapsed = time.monotonic() - start
        self.assertGreaterEqual(elapsed, 0.04)


if __name__ == "__main__":
    unittest.main()
