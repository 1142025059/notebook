"""把网络小说的前若干章抓到 Notebook 本地书库（清洗广告后入库）。

用法（在项目根目录执行）：
    .venv/Scripts/python.exe tools/import_novel.py https://www.51shucheng.net/wangluo/guzhenren
    .venv/Scripts/python.exe tools/import_novel.py <书页地址> --chapters 10 --delay 0.4

做的事：
1. 抓书页（目录页）→ 书名 / 作者 / 简介 / 全部章节链接；
2. 依次抓前 N 章（默认 10），只取正文容器 `#neirong`，丢脚本 / 广告 / 站点提示行；
3. 校验完整性：章节数、标题与目录一致、正文字数、无残留广告 / HTML；任何一章
   不通过就整批不写库，退出码 1；
4. 生成封面（原站没有封面图时用 Pillow 画一张 3:4 封面）落盘
   `data/files/novels/<id>/cover.jpg`；
5. 幂等入库：同一 source_url 复用同一本书，章节按 (novel_id, idx) upsert。

抓取与清洗规则和网页版「整本书导入」共用 app/novel_import.py，本脚本保留
「只抓前 N 章、全部通过才写库」的严格模式；整本书后台导入走网页。
抓取走直连（trust_env=False），不受本机代理环境变量影响。
"""
import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

from app import novels as novel_service  # noqa: E402
from app.db import db, init_db  # noqa: E402
from app.novel_import import (  # noqa: E402
    FORBIDDEN_FRAGMENTS,
    HEADERS,
    canonical_url,
    fetch_html,
    normalize_title,
)


def fetch_chapters(client: httpx.Client, index_chapters: list[dict], limit: int,
                   delay: float, retries: int) -> tuple[list[dict], list[str]]:
    """抓取并清洗前 limit 章，返回 (成功章节, 失败原因列表)。"""
    chapters: list[dict] = []
    failures: list[str] = []
    for entry in index_chapters[:limit]:
        idx, url, toc_title = entry["idx"], entry["url"], entry["title"]
        try:
            html = fetch_html(client, url, retries=retries)
            parsed = novel_service.parse_chapter_page(html)
            if not parsed["found"]:
                raise RuntimeError("页面里找不到正文容器 #neirong")
            cleaned = novel_service.clean_chapter_text(parsed["raw_text"])
            page_title = parsed["title"] or toc_title
            if normalize_title(page_title) != normalize_title(toc_title):
                raise RuntimeError(
                    f"章节页标题与目录不一致：目录「{toc_title}」 / 页面「{page_title}」"
                )
            issues = novel_service.validate_chapter_text(cleaned)
            for bad in FORBIDDEN_FRAGMENTS:
                if bad.lower() in cleaned.lower():
                    issues.append(f"残留站点标识「{bad}」")
            if issues:
                raise RuntimeError("；".join(issues))
            raw_paragraphs = [ln for ln in parsed["raw_text"].splitlines() if ln.strip()]
            paragraphs = novel_service.split_paragraphs(cleaned)
            chapters.append({
                "idx": idx,
                "url": url,
                "title": toc_title,
                "content": cleaned,
                "word_count": novel_service.count_words(cleaned),
                "raw_chars": novel_service.count_words(parsed["raw_text"]),
                "removed_lines": max(0, len(raw_paragraphs) - len(paragraphs)),
                "paragraphs": len(paragraphs),
            })
        except Exception as exc:  # noqa: BLE001
            failures.append(f"第 {idx} 章《{toc_title}》：{exc}")
        if delay > 0:
            time.sleep(delay)
    return chapters, failures


def validate_batch(chapters: list[dict], expected_count: int) -> list[str]:
    """整批校验，返回问题列表。"""
    problems: list[str] = []
    if len(chapters) != expected_count:
        problems.append(f"期望 {expected_count} 章，实际拿到 {len(chapters)} 章")
    if [c["idx"] for c in chapters] != list(range(1, len(chapters) + 1)):
        problems.append("章节序号不是从 1 开始连续递增")
    urls = [c["url"] for c in chapters]
    if len(set(urls)) != len(urls):
        problems.append("存在重复的章节地址")
    titles = [normalize_title(c["title"]) for c in chapters]
    if len(set(titles)) != len(titles):
        problems.append("存在重复的章节标题")
    for c in chapters:
        if not c["content"] or not c["paragraphs"]:
            problems.append(f"第 {c['idx']} 章正文为空")
        # 内容不完整的典型特征：清洗后字数相比原文骤减
        if c["raw_chars"] > 0 and c["word_count"] < c["raw_chars"] * 0.7:
            problems.append(
                f"第 {c['idx']} 章清洗后字数异常（原文 {c['raw_chars']} → {c['word_count']}）"
            )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="抓取网络小说并清洗入库")
    parser.add_argument("url", help="书页（目录页）地址")
    parser.add_argument("--chapters", type=int, default=10, help="抓取前多少章，默认 10")
    parser.add_argument("--delay", type=float, default=0.35, help="每章之间的间隔秒数")
    parser.add_argument("--timeout", type=float, default=25.0, help="单次请求超时秒数")
    parser.add_argument("--retries", type=int, default=3, help="单页抓取失败重试次数")
    parser.add_argument("--cover", default="", help="指定本地封面图片（jpg/png/webp）")
    parser.add_argument("--refresh-cover", action="store_true", help="重新生成 / 覆盖封面")
    args = parser.parse_args(argv)

    if args.chapters < 1:
        print("--chapters 至少为 1", file=sys.stderr)
        return 2
    if args.retries < 1:
        print("--retries 至少为 1", file=sys.stderr)
        return 2

    book_url = canonical_url(args.url)
    if not book_url.startswith(("http://", "https://")):
        print("请提供 http/https 开头的书页地址", file=sys.stderr)
        return 2

    init_db()
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=args.timeout,
                      trust_env=False) as client:
        try:
            index_html = fetch_html(client, book_url, retries=args.retries)
        except Exception as exc:  # noqa: BLE001
            print(f"目录页抓取失败：{exc}", file=sys.stderr)
            return 1
        info = novel_service.parse_book_index(index_html, book_url)
        if not info["title"]:
            print("解析失败：目录页里找不到书名", file=sys.stderr)
            return 1
        if not info["chapters"]:
            print("解析失败：目录页里找不到章节列表", file=sys.stderr)
            return 1

        total_in_index = len(info["chapters"])
        wanted = min(args.chapters, total_in_index)
        if wanted < args.chapters:
            print(f"提示：目录只有 {total_in_index} 章，将全部抓取", file=sys.stderr)
        print(f"《{info['title']}》 作者：{info['author'] or '未知'}；"
              f"目录共 {total_in_index} 章，本次抓取前 {wanted} 章…")
        chapters, failures = fetch_chapters(client, info["chapters"], wanted,
                                            args.delay, args.retries)

    if failures:
        print("\n抓取失败，整批不写入：")
        for line in failures:
            print(f"  - {line}")
        return 1

    problems = validate_batch(chapters, wanted)
    if problems:
        print("\n完整性校验未通过，整批不写入：")
        for line in problems:
            print(f"  - {line}")
        return 1

    # 全部通过才落库：书 + 章节 + 封面在一个事务里完成
    with db() as conn:
        existing = novel_service.find_novel_by_source(conn, book_url)
        novel_id = novel_service.upsert_novel(
            conn,
            title=info["title"],
            author=info["author"],
            description=info["description"],
            source_url=book_url,
        )
        for ch in chapters:
            novel_service.upsert_chapter(conn, novel_id, ch["idx"], ch["title"],
                                         ch["content"], ch["url"])
        tagline = (info["description"] or "").splitlines()[0] if info["description"] else ""
        cover_path = novel_service.ensure_cover(conn, novel_id, info["title"], info["author"],
                                                tagline, args.cover, args.refresh_cover)

    # 入库后复核：从库里读回章节数与字数
    with db() as conn:
        rows = conn.execute(
            "SELECT idx, title, word_count FROM novel_chapters WHERE novel_id = ? ORDER BY idx",
            (novel_id,),
        ).fetchall()
    db_titles = [r["title"] for r in rows[:wanted]]
    db_ok = len(rows) >= wanted and db_titles == [c["title"] for c in chapters]

    print("\n抓取与清洗报告")
    print("-" * 56)
    for c in chapters:
        print(f"  [{c['idx']:>2}] {c['title']}  {c['word_count']} 字 / {c['paragraphs']} 段"
              f"  （原文 {c['raw_chars']} 字，剔除噪声/重复行 {c['removed_lines']} 行）")
    print("-" * 56)
    print(f"  章节：{len(chapters)}/{wanted} 抓取成功，标题与目录一致 {len(chapters)}/{wanted}")
    print(f"  字数：合计 {sum(c['word_count'] for c in chapters)} 字，"
          f"最少 {min(c['word_count'] for c in chapters)} 字，"
          f"最多 {max(c['word_count'] for c in chapters)} 字")
    print("  清洁：无广告 / 站点标识 / HTML 残留")
    print(f"  入库：novel_id={novel_id}（{'已存在，已更新' if existing else '新建'}），"
          f"封面 {cover_path.relative_to(ROOT).as_posix()}")
    print(f"  复核：数据库读回 {len(rows)} 章，标题序列{'一致' if db_ok else '不一致'}")
    return 0 if db_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
