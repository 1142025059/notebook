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

# 正文是纯图帖 + 后面跟着「相关推荐」（另一个帖子的正文更长）——真实牛客详情页结构
PAGE_IMAGE_POST = """
<html><head><title>9.12得物JAVA一面面经_牛客网</title></head>
<body>
  <h1>9.12得物JAVA一面面经</h1>
  <div class="feed-content-text">
    <a class="subject" href="/s/1">#得物#</a> <a class="subject" href="/s/2">#秋招面试记录#</a>
  </div>
  <div class="feed-img">
    <div class="el-image"><div class="el-image__placeholder"></div></div>
    <div class="el-image"><div class="el-image__placeholder"></div></div>
    <div class="el-image"><div class="el-image__placeholder"></div></div>
  </div>
  <h2>相关推荐</h2>
  <div class="feed-content-text">
    别人的帖子正文很长很长：项目深挖、技术难点复盘、AI Coding 使用情况、JVM 内存区域、
    垃圾回收机制、CMS 过程、MySQL 淘汰策略、redis 淘汰策略、跳表实现、超买与双写一致性……
    这段才是「解析出毫不相关内容」的来源。
  </div>
  <script>window.__INITIAL_STATE__ = {"feed":{"title":"9.12得物JAVA一面面经",
    "imgMoment":[{"src":"https://uploadfiles.nowcoder.com/images/a"},
                 {"src":"https://uploadfiles.nowcoder.com/images/b"}]}};</script>
</body></html>
"""

# 图片不在 <img> 里，而在 SSR 状态 JSON 的 imgMoment 中；状态里还混着推荐帖
PAGE_STATE_IMAGES = """
<html><head><title>得物一面_牛客网</title></head><body>
<div class="feed-content-text">#得物#</div>
<script>window.__INITIAL_STATE__ = {"store":{"feed":{
  "title":"得物一面",
  "imgMoment":[{"src":"https://uploadfiles.nowcoder.com/images/a.png","width":935,"height":1620},
               {"src":"https://uploadfiles.nowcoder.com/images/b.png","width":935,"height":1620}]
},"recommend":{"title":"别人的面经","imgMoment":[{"src":"https://uploadfiles.nowcoder.com/images/x.png"}]}}};
</script></body></html>
"""

# 真实牛客详情页形态：当前帖子（contentData）没有图，唯一带图的 imgMoment
# 挂在 similarRecommend 的「顺丰科技一面」上——曾经被当成正文图转录进来，
# 拆出一堆跟本帖无关的题目。
PAGE_STATE_RECOMMEND_ONLY = """
<html><head><title>货拉拉Agent开发日常实习一面（45min）_牛客网</title></head><body>
<div class="feed-content-text">1. 自我介绍 2. 实习拷打 3. Redis为什么快</div>
<script>window.__INITIAL_STATE__ = {"prefetchData":{"2":{"contentId":"b8333a9d",
  "ssrCommonData":{"contentData":{"uuid":"b8333a9d331c47758798bd18d76873e6",
    "title":"货拉拉Agent开发日常实习一面（45min）","imgMoment":null},
   "similarRecommend":[
     {"momentData":{"uuid":"463a64c7","title":"顺丰科技27届AI开发工程师 一面面经","imgMoment":null}},
     {"momentData":{"uuid":"7f4c4c9f","title":"顺丰科技一面",
       "imgMoment":[{"src":"https://uploadfiles.nowcoder.com/images/other.png"}]}}]}}}};
</script></body></html>
"""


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


class ImagePostTest(unittest.TestCase):
    def test_first_known_container_wins_over_recommendations(self):
        """第一个命中的容器才是正文；后面的「相关推荐」不能抢走正文位置。"""
        page = importer_url.extract_page(PAGE_IMAGE_POST)
        self.assertIn("得物", page["text"])
        self.assertNotIn("项目深挖", page["text"])
        self.assertLess(len(page["text"]), 80)   # 纯图帖正文只有话题标签

    def test_empty_first_container_falls_back_to_longest(self):
        """第一个容器只是占位（无字无图）时，退回文字最多的容器——知乎这类页面的形态。"""
        html = """
        <html><head><title>问题_知乎</title></head><body>
          <div class="RichText">（问题描述占位）</div>
          <div class="RichText">回答正文：分布式锁要考虑锁续期、误删、可重入，以及 Redis 主从切换后的安全性。</div>
        </body></html>
        """
        page = importer_url.extract_page(html)
        self.assertIn("分布式锁", page["text"])

    def test_state_images_match_post_title(self):
        page = importer_url.extract_page(PAGE_STATE_IMAGES)
        self.assertEqual(page["images"], [
            "https://uploadfiles.nowcoder.com/images/a.png",
            "https://uploadfiles.nowcoder.com/images/b.png",
        ])

    def test_state_images_ignore_recommend_subtree(self):
        """推荐帖的图不是正文图：唯一带图的帖子在 similarRecommend 里时一张都不取。"""
        page = importer_url.extract_page(PAGE_STATE_RECOMMEND_ONLY)
        self.assertEqual(page["images"], [])
        self.assertIn("Redis为什么快", page["text"])

    def test_state_images_match_url_detail_id(self):
        """链接里的帖子 ID 命中时直接采用，不受标题写法影响。"""
        html = """
        <html><head><title>标题写法对不上_牛客网</title></head><body>
        <div class="feed-content-text">1. 自我介绍</div>
        <script>window.__INITIAL_STATE__ = {"prefetchData":{"2":{"ssrCommonData":{
          "contentData":{"uuid":"b8333a9d331c47758798bd18d76873e6","title":"标题写法对不上",
            "imgMoment":[{"src":"https://uploadfiles.nowcoder.com/images/mine.png"}]},
          "similarRecommend":[{"momentData":{"uuid":"7f4c4c9f","title":"别人的面经",
            "imgMoment":[{"src":"https://uploadfiles.nowcoder.com/images/other.png"}]}}]}}}};
        </script></body></html>
        """
        page = importer_url.extract_page(
            html, "https://www.nowcoder.com/feed/main/detail/b8333a9d331c47758798bd18d76873e6")
        self.assertEqual(page["images"],
                         ["https://uploadfiles.nowcoder.com/images/mine.png"])

    def test_short_post_does_not_fall_back_to_other_post(self):
        """正文短又没图时，不能退到推荐帖（另一类容器）上把别人的面经当正文。"""
        html = """
        <html><head><title>短帖_牛客网</title></head><body>
          <div class="feed-content-text">1. 自我介绍</div>
          <div class="feed-post-content-940356115794018304">
            别人的面经：项目深挖、技术难点复盘、JVM 内存区域、垃圾回收机制、MySQL 淘汰策略。
          </div>
        </body></html>
        """
        page = importer_url.extract_page(html)
        self.assertIn("自我介绍", page["text"])
        self.assertNotIn("项目深挖", page["text"])

    def test_container_images_skip_data_uri_and_icons(self):
        html = """
        <html><head><title>t</title></head><body>
          <div class="markdown-body">
            <p>正文文字</p>
            <img src="data:image/png;base64,AAAA">
            <img src="/static/logo.png">
            <img src="https://cdn.example.com/a.jpg">
            <img src="//cdn.example.com/b.png">
          </div>
        </body></html>
        """
        page = importer_url.extract_page(html, "https://example.com/post/1")
        self.assertEqual(page["images"], [
            "https://cdn.example.com/a.jpg",
            "https://cdn.example.com/b.png",
        ])

    def test_page_as_text_notes_image_only_post(self):
        page = {"url": "https://a.com/p", "title": "t", "text": "", "images": ["x"] * 3}
        text = importer_url.page_as_text(page)
        self.assertIn("3 张图片", text)
        self.assertIn("来源链接：https://a.com/p", text)

    def test_fetch_images_keeps_order_and_caps(self):
        got = []

        def fake(url, referer=""):
            got.append(url)
            return (b"x" * 10, ".png")

        with patch.object(importer_url, "_throttle", lambda host: None), \
                patch.object(importer_url, "_fetch_image", fake):
            shots = importer_url.fetch_images(
                ["https://cdn.example.com/%d.png" % i for i in range(9)])
        self.assertEqual(len(shots), importer_url.MAX_IMAGES)
        self.assertEqual(len(got), importer_url.MAX_IMAGES)

    def test_fetch_images_skips_non_image(self):
        with patch.object(importer_url, "_throttle", lambda host: None), \
                patch.object(importer_url, "_fetch_image", lambda url, referer="": None):
            self.assertEqual(importer_url.fetch_images(["https://a.com/x.png"]), [])

    def test_fetch_images_rejects_local_hosts(self):
        called = []
        with patch.object(importer_url, "_throttle", lambda host: None), \
                patch.object(importer_url, "_fetch_image",
                             lambda url, referer="": called.append(url) or (b"x", ".png")):
            shots = importer_url.fetch_images(["http://127.0.0.1:8000/a.png"])
        self.assertEqual(shots, [])
        self.assertEqual(called, [])


    def test_image_cache_avoids_second_download(self):
        calls = []

        class Resp:
            headers = {"Content-Type": "image/png"}

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, size=-1):
                return b"\x89PNG" + b"x" * 64

        class Opener:
            def open(self, req, timeout=0):
                calls.append(req.full_url)
                return Resp()

        importer_url._IMG_CACHE.clear()
        with patch.object(importer_url, "_throttle", lambda host: None), \
                patch.object(importer_url.urllib.request, "build_opener",
                             lambda *a, **k: Opener()):
            first = importer_url.fetch_images(["https://cdn.example.com/a.png"])
            second = importer_url.fetch_images(["https://cdn.example.com/a.png"])
        self.assertEqual(len(first), 1)
        self.assertEqual(first, second)
        self.assertEqual(len(calls), 1)     # 第二次命中缓存，没有再打扰图床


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
