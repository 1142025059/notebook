"""知识总结「忠实原文导入」：HTML→Markdown 结构保留、图片本地化与文本/截图导入。"""

import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from app.ai import article_importer as ai

URL = "https://example.com/posts/demo.html"


def png_bytes(color="red", size=(120, 80)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


ARTICLE_HTML = """<!doctype html>
<html><head>
<title>示例文章 | 示例站</title>
<meta property="og:title" content="示例文章：忠实导入">
<meta property="og:site_name" content="示例站">
<meta name="author" content="张三">
<meta property="article:published_time" content="2026-09-29T00:00:00.000Z">
</head><body>
<nav><a href="/">首页导航</a></nav>
<header class="site-header"><a href="/login">登录</a></header>
<article class="markdown-body">
  <h1 id="top"><a class="header-anchor" href="#top"><span>示例文章：忠实导入</span></a></h1>
  <p>第一段，含 <strong>加粗</strong>、<em>斜体</em>、<code>inline_code()</code>、<del>删除</del> 和 <a href="/posts/other.html">站内链接</a>。
  <p>第二段没有闭合标签
  <h2 id="toc">目录</h2>
  <ul>
    <li><a href="/posts/ch1.html">第一章 基础</a>
      <ul>
        <li><a href="#sec-1-1">1.1 小节</a></li>
      </ul>
    </li>
    <li><a href="/posts/ch2.html">第二章 进阶</a></li>
  </ul>
  <h2>1. 原理</h2>
  <p>原文段落一。</p>
  <p>原文段落二，带图片：</p>
  <figure>
    <img data-src="https://cdn.example.com/a.png" alt="img">
    <figcaption>img</figcaption>
  </figure>
  <p><img src="https://cdn.example.com/b.png" alt="流程图"></p>
  <p><img src="https://cdn.example.com/b.png" alt="重复图"></p>
  <p><img src="https://cdn.example.com/fail.png" alt="下载失败图"></p>
  <p><img src="https://cdn.example.com/avatar.png" width="24" height="24" alt="头像"></p>
  <p><a href="https://other.example.com/ref"><img src="https://cdn.example.com/c.png" alt="带链接的图"></a></p>
  <h3>1.1 小节</h3>
  <blockquote><p>引用第一行</p><p>引用第二行</p></blockquote>
  <pre><code class="language-python">print("hello")
print("```")
</code></pre>
  <table>
    <thead><tr><th>名称</th><th>说明</th></tr></thead>
    <tbody><tr><td>a|b</td><td><strong>加粗</strong>说明</td></tr></tbody>
  </table>
  <ol start="3"><li>第三项</li><li>第四项</li></ol>
  <h1>文内另一个一级标题</h1>
  <hr>
  <div class="comment-list"><p>这是一条评论，不应导入</p></div>
  <div class="share-bar">分享到微博</div>
</article>
<footer>页脚</footer>
</body></html>
"""


class ExtractArticleTest(unittest.TestCase):
    def test_structure_order_toc_images_and_metadata_are_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / "article-assets"
            fetched = []

            def fake_fetch(key, referer=""):
                fetched.append(key)
                if key.endswith("a.png"):
                    return png_bytes("red"), "image/png"
                if key.endswith("b.png"):
                    return png_bytes("green"), "image/png"
                if key.endswith("c.png"):
                    return png_bytes("blue"), "image/png"
                return None      # fail.png 下载失败

            with patch.object(ai.iu, "_fetch", lambda url: ARTICLE_HTML), \
                 patch.object(ai.iu, "_throttle", lambda host: None), \
                 patch.object(ai, "_fetch_image_bytes", fake_fetch):
                result = ai.build_faithful_summary(url=URL, assets_dir=assets)

            md = result["content"]
            self.assertEqual(result["title"], "示例文章：忠实导入")
            self.assertEqual(result["warning"], "有 1 张图片下载失败，正文中保留了原图链接")

            # 顶部：标题 + 来源信息 + 分隔线
            self.assertTrue(md.startswith(
                "# 示例文章：忠实导入\n\n"
                "> 来源：示例站  \n"
                "> 作者：张三  \n"
                "> 发布时间：2026-09-29  \n"
                f"> 原文链接：{URL}\n\n---"))

            # 标题：正文里与标题相同的 h1 被去掉，另一个 h1 降为 h2；h2/h3 顺序不变
            headings = [line for line in md.split("\n") if line.startswith("#")]
            self.assertEqual(headings, [
                "# 示例文章：忠实导入",
                "## 目录", "## 1. 原理", "### 1.1 小节", "## 文内另一个一级标题",
            ])
            self.assertEqual(md.count("# 示例文章：忠实导入"), 1)

            # 段落、行内格式、链接按原文顺序
            self.assertIn("第一段，含 **加粗**、*斜体*、`inline_code()`、~~删除~~ 和 "
                          "[站内链接](https://example.com/posts/other.html)。", md)
            self.assertIn("第二段没有闭合标签", md)
            self.assertLess(md.index("第二段没有闭合标签"), md.index("## 目录"))
            self.assertLess(md.index("原文段落一。"), md.index("原文段落二"))

            # 目录：嵌套列表与链接（相对链接转绝对）
            self.assertIn("- [第一章 基础](https://example.com/posts/ch1.html)\n"
                          "  - [1.1 小节](https://example.com/posts/demo.html#sec-1-1)\n"
                          "- [第二章 进阶](https://example.com/posts/ch2.html)", md)

            # 图片：本地化、按顺序编号、重复图片复用同一文件、小图标/评论/分享/导航不进入正文
            slug = ai.slug_for_url(URL)
            folder = assets / slug
            files = sorted(p.name for p in folder.iterdir())
            self.assertEqual(files, ["01.webp", "02.webp", "03.webp"])
            self.assertIn(f"![图1](/static/article-assets/{slug}/01.webp)", md)
            self.assertIn(f"![流程图](/static/article-assets/{slug}/02.webp)", md)
            self.assertIn(f"![重复图](/static/article-assets/{slug}/02.webp)", md)
            self.assertIn("![下载失败图](https://cdn.example.com/fail.png)", md)
            self.assertIn(f"[![带链接的图](/static/article-assets/{slug}/03.webp)]"
                          "(https://other.example.com/ref)", md)
            self.assertEqual(md.count("/01.webp"), 1)
            self.assertEqual(md.count("/02.webp"), 2)
            self.assertNotIn("avatar", md)
            self.assertNotIn("首页导航", md)
            self.assertNotIn("登录", md)
            self.assertNotIn("这是一条评论", md)
            self.assertNotIn("分享到微博", md)
            self.assertNotIn("页脚", md)
            # 无意义的 figcaption（"img"）不重复输出
            self.assertNotIn("\nimg\n", md)
            # 图片落盘为 webp
            with Image.open(folder / "01.webp") as im:
                self.assertEqual(im.format, "WEBP")
            self.assertNotIn("https://cdn.example.com/fail.png", [k for k in fetched if k is None])

            # 引用 / 代码块（内容含 ``` 时用更长围栏）/ 表格 / 有序列表起始序号 / 分隔线
            self.assertIn("> 引用第一行\n>\n> 引用第二行", md)
            self.assertIn('````python\nprint("hello")\nprint("```")\n````', md)
            self.assertIn("| 名称 | 说明 |\n| --- | --- |\n| a\\|b | **加粗**说明 |", md)
            self.assertIn("3. 第三项\n4. 第四项", md)
            self.assertIn("\n---\n", md)

    def test_title_falls_back_to_og_then_h1_then_clean_title_tag(self):
        html = "<html><head><title>只有标题标签_某站点</title></head><body><div class='content'><p>" + "正文" * 60 + "</p></div></body></html>"
        with patch.object(ai.iu, "_fetch", lambda url: html), \
             patch.object(ai.iu, "_throttle", lambda host: None):
            art = ai.extract_article(html, URL)
        self.assertEqual(art["title"], "只有标题标签")

        html2 = "<html><head><title>页面名 - 某站点</title></head><body><article><h1>文章真正标题</h1><p>" + "正文" * 60 + "</p></article></body></html>"
        with patch.object(ai.iu, "_fetch", lambda url: html2), \
             patch.object(ai.iu, "_throttle", lambda host: None):
            art2 = ai.extract_article(html2, URL)
        self.assertEqual(art2["title"], "文章真正标题")

    def test_page_without_content_raises_readable_error(self):
        html = "<html><body><script>var a=1;</script><div>太短</div></body></html>"
        with patch.object(ai.iu, "_fetch", lambda url: html), \
             patch.object(ai.iu, "_throttle", lambda host: None):
            with self.assertRaises(ai.AIError) as ctx:
                ai.build_faithful_summary(url=URL, assets_dir=Path(tempfile.gettempdir()))
        self.assertIn("没能从这个链接里提取到正文", str(ctx.exception))

    def test_slug_for_url_is_ascii_safe_and_falls_back_to_hash(self):
        self.assertEqual(ai.slug_for_url("https://www.example.com/a/b/post.html"),
                         "example-com-a-b-post")
        self.assertTrue(ai.slug_for_url("https://example.com/中文路径").startswith("example-com"))
        self.assertTrue(ai.slug_for_url("https://example.com/").startswith("example-com"))


class InlineStyleAndImageSizeTest(unittest.TestCase):
    def _convert(self, body_html: str, image_map=None, title="样式测试文章"):
        html = (
            "<html><head><title>样式测试文章</title></head><body>"
            f"<article class='markdown-body'><h1>{title}</h1>{body_html}"
            "</article></body></html>"
        )
        with patch.object(ai.iu, "_fetch", lambda url: html), \
             patch.object(ai.iu, "_throttle", lambda host: None), \
             patch.object(ai, "_fetch_image_bytes",
                          lambda key, referer="": (png_bytes("red"), "image/png")):
            page = ai.fetch_article("https://example.com/posts/style.html")
        return page["markdown"]

    def test_style_bold_italic_strike_are_preserved(self):
        md = self._convert(
            "<p>🎈我们还在文末增加了读者<span style='font-weight: bold;'>互动环节</span>，"
            "还有<span style='font-style: italic;'>斜体</span>和"
            "<span style='text-decoration: line-through;'>删除</span>，"
            "<span style='font-weight:bold;'>外层<span style='font-weight:bold;'>内层</span></span>，"
            "<span style='font-weight: 600;'>半粗</span>，<span style='font-weight: 400;'>正常</span>。</p>"
            "<p><a style='font-weight: bold;' href='/x'>加粗链接</a></p>"
            "<p style='font-weight: bold;'>整段加粗的说明</p>"
            "<h2><span style='font-weight: bold;'>标题里的粗体不重复标记</span></h2>"
        )
        self.assertIn("🎈我们还在文末增加了读者**互动环节**，", md)
        self.assertIn("*斜体*", md)
        self.assertIn("~~删除~~", md)
        self.assertIn("**外层内层**", md)
        self.assertIn("**半粗**", md)
        self.assertIn("正常", md)
        self.assertNotIn("**正常**", md)
        self.assertNotIn("****", md)
        self.assertIn("**[加粗链接](https://example.com/x)**", md)
        self.assertIn("**整段加粗的说明**", md)
        self.assertIn("## 标题里的粗体不重复标记", md)
        self.assertNotIn("## **", md)

    def test_small_flex_row_icon_keeps_width_and_stays_inline(self):
        md = self._convert(
            "<section style='display: flex;flex-flow: row;'>"
            "  <section style='display: inline-block;width: auto;'>"
            "    <section style='transform: rotateZ(15deg);'>"
            "      <section style='text-align: center;'>"
            "        <section style='display: inline-block;width: 50px;height: auto;'>"
            "          <img data-src='https://cdn.example.com/star.gif' style='width: 100%;'>"
            "        </section>"
            "      </section>"
            "    </section>"
            "  </section>"
            "  <section style='display: inline-block;width: auto;'>"
            "    <section><p style='margin: 0px;'><span>点亮</span><span style='background-color: rgb(255, 209, 0);'>“☆”星标</span><span>，不错过推送内容~</span></p></section>"
            "  </section>"
            "</section>"
        )
        line = [l for l in md.split("\n") if "点亮" in l][0]
        self.assertIn("/static/article-assets/example-com-posts-style/01.webp#w=50px~r=15deg) 点亮", line)
        self.assertIn("==#ffd100|“☆”星标==，不错过推送内容~", line)

    def test_background_highlight_and_nested_bold_are_preserved(self):
        md = self._convert(
            "<p><span style='background-color: rgb(255, 195, 0);font-weight: bold;'>一、Agent评测是什么</span></p>"
            "<p><span style='background-color: rgb(240, 240, 240);'>灰底不算高亮</span></p>"
            "<p>" + "这是一段足够长的正文内容，用来满足正文最小长度要求，确保文章能被正常提取。" * 3 + "</p>"
        )
        self.assertIn("==#ffc300|**一、Agent评测是什么**==", md)
        self.assertIn("灰底不算高亮", md)
        self.assertNotIn("灰底不算高亮==", md)
        self.assertNotIn("|灰底", md)

    def test_image_width_and_rotation_render_as_inline_style(self):
        from app.render import render_md
        html = str(render_md("![图1](/static/article-assets/a/01.webp#w=50px~r=15deg) 点亮\n\n"
                             "![图2](/static/article-assets/a/02.webp#w=30pct)\n"))
        self.assertIn('<img src="/static/article-assets/a/01.webp" class="md-inline-img" '
                      'style="width:50px;max-width:100%;transform:rotate(15deg)"', html)
        self.assertIn('<img src="/static/article-assets/a/02.webp" class="md-inline-img" '
                      'style="width:30%;max-width:100%"', html)
        self.assertNotIn("#w=", html)
        # 和文字同段的图保持行内，不会被包成独占一行的 md-figure
        self.assertIn('alt="图1"> 点亮</p>', html)
        self.assertIn('<p class="md-figure"><img', html)

    def test_mark_syntax_renders_highlight_and_keeps_raw_html_disabled(self):
        from app.render import render_md
        self.assertIn('<mark style="background-color: #ffc300">重点</mark>',
                      str(render_md("==#ffc300|重点==")))
        self.assertIn('<mark style="background-color: #ffd100">默认</mark>',
                      str(render_md("==默认==")))
        # 没有配对或带空格的 == 保持原样
        self.assertIn("a == b", str(render_md("a == b")))
        self.assertIn("&lt;script&gt;", str(render_md("<script>alert(1)</script>")))

    def test_normal_large_image_has_no_width_fragment(self):
        md = self._convert(
            "<section style='width: 100%;'>"
            "<img src='https://cdn.example.com/big.png' style='max-width: 100%;width: 100%;'>"
            "</section>"
        )
        self.assertIn("![图1](/static/article-assets/example-com-posts-style/01.webp)", md)
        self.assertNotIn("#w=", md)


class ImageFrameTest(unittest.TestCase):
    def _animated_gif_with_blank_first_frame(self) -> bytes:
        from PIL import ImageDraw
        blank = Image.new("RGBA", (120, 80), (0, 0, 0, 0))
        shown = Image.new("RGBA", (120, 80), (0, 0, 0, 0))
        ImageDraw.Draw(shown).rectangle([10, 10, 110, 70], fill=(200, 30, 30, 255))
        buf = io.BytesIO()
        blank.save(buf, "GIF", save_all=True, append_images=[shown],
                   disposal=2, loop=0, duration=50)
        return buf.getvalue()

    def test_animated_gif_is_kept_as_animated_webp(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            name = ai._save_image(self._animated_gif_with_blank_first_frame(),
                                  "image/gif", folder, "01")
            self.assertEqual(name, "01.webp")
            with Image.open(folder / "01.webp") as im:
                self.assertTrue(getattr(im, "is_animated", False))
                self.assertEqual(im.n_frames, 2)
                visible = 0
                for idx in range(im.n_frames):
                    im.seek(idx)
                    visible = max(visible, ai._visible_pixels(im.convert("RGBA")))
                self.assertGreater(visible, 100)

    def test_fully_transparent_placeholder_is_skipped(self):
        buf = io.BytesIO()
        Image.new("RGBA", (60, 40), (0, 0, 0, 0)).save(buf, "PNG")
        html = (
            "<html><head><title>占位图文章</title></head><body>"
            "<article class='markdown-body'><h1>占位图文章</h1>"
            "<p>" + "正文内容" * 30 + "</p>"
            "<p><img src='https://cdn.example.com/blank.png' alt='占位'></p>"
            "<p><img src='https://cdn.example.com/real.png' alt='真图'></p>"
            "</article></body></html>"
        )
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / "article-assets"
            with patch.object(ai.iu, "_fetch", lambda url: html), \
                 patch.object(ai.iu, "_throttle", lambda host: None), \
                 patch.object(ai, "_fetch_image_bytes",
                              lambda key, referer="": (buf.getvalue(), "image/png")
                              if key.endswith("blank.png")
                              else (png_bytes("navy"), "image/png")):
                result = ai.build_faithful_summary(
                    url="https://example.com/posts/blank.html", assets_dir=assets)
            md = result["content"]
            self.assertNotIn("blank.png", md)
            self.assertNotIn("![占位]", md)
            self.assertEqual(result["warning"], "")
            slug = ai.slug_for_url("https://example.com/posts/blank.html")
            files = sorted(p.name for p in (assets / slug).iterdir())
            self.assertEqual(files, ["01.webp"])
            self.assertIn(f"![真图](/static/article-assets/{slug}/01.webp)", md)


class FaithfulTextAndUploadTest(unittest.TestCase):
    def test_text_is_kept_verbatim_and_title_from_h1(self):
        text = "# 我的 Redis 笔记\n\n## RDB\n\n原文**加粗**内容，\n- 列表一\n- 列表二"
        draft = ai.build_faithful_summary(text=text, assets_dir=Path(tempfile.gettempdir()))
        self.assertEqual(draft["title"], "我的 Redis 笔记")
        self.assertEqual(draft["content"], text)
        self.assertEqual(draft["warning"], "")

    def test_plain_text_gets_title_heading_and_keeps_body(self):
        text = "第一行就是标题\n\n正文内容保持不变"
        draft = ai.build_faithful_summary(text=text)
        self.assertEqual(draft["title"], "第一行就是标题")
        self.assertEqual(draft["content"], "# 第一行就是标题\n\n" + text)

    def test_uploaded_images_are_saved_in_order_as_webp(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / "article-assets"
            drafts = ai.build_faithful_summary(
                text="# 截图笔记\n\n手写内容",
                uploads=[(png_bytes("red"), ".png", "1.png"),
                         (png_bytes("blue"), ".png", "2.png")],
                assets_dir=assets)
            slug = ai.slug_for_text("截图笔记", "# 截图笔记\n\n手写内容")
            self.assertEqual(drafts["title"], "截图笔记")
            self.assertIn("手写内容", drafts["content"])
            self.assertIn(f"![图1](/static/article-assets/{slug}/01.webp)", drafts["content"])
            self.assertIn(f"![图2](/static/article-assets/{slug}/02.webp)", drafts["content"])
            self.assertLess(drafts["content"].index("手写内容"),
                            drafts["content"].index("01.webp"))
            files = sorted(p.name for p in (assets / slug).iterdir())
            self.assertEqual(files, ["01.webp", "02.webp"])

    def test_upload_without_text_uses_fallback_title(self):
        with tempfile.TemporaryDirectory() as tmp:
            draft = ai.build_faithful_summary(
                uploads=[(png_bytes("green"), ".png", "only.png")],
                assets_dir=Path(tmp) / "article-assets")
            self.assertEqual(draft["title"], "未命名知识总结")
            self.assertIn("![图1](/static/article-assets/notes-", draft["content"])


class ChooseCategoryTest(unittest.TestCase):
    CATS = [(1, "MySQL"), (2, "Redis")]

    def test_fixed_category_wins_without_calling_model(self):
        from app.ai import summary_importer as si
        with patch.object(si, "classify_category",
                          side_effect=AssertionError("不应调用模型")):
            cid, warn = si.choose_category("任意", "正文", self.CATS, None, 2)
        self.assertEqual((cid, warn), (2, ""))

    def test_no_model_falls_back_to_first_category_with_warning(self):
        from app.ai import summary_importer as si
        cid, warn = si.choose_category("任意", "正文", self.CATS, [], 0)
        self.assertEqual(cid, 1)
        self.assertIn("未配置", warn)
        self.assertIn("MySQL", warn)

    def test_model_classifies_and_failure_falls_back(self):
        from app.ai import summary_importer as si
        with patch.object(si, "chat_messages",
                          lambda *a, **kw: '{"category": "Redis"}'):
            self.assertEqual(si.classify_category("Redis 持久化", "AOF", self.CATS, [("b", "k", "m")]), 2)
        with patch.object(si, "chat_messages", side_effect=ai.AIError("连不上")):
            cid, warn = si.choose_category("任意", "正文", self.CATS, [("b", "k", "m")], 0)
        self.assertEqual(cid, 1)
        self.assertIn("自动选择分类失败", warn)


if __name__ == "__main__":
    unittest.main()