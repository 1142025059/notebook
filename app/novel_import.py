"""整本小说导入：后台线程抓目录与全部章节，清洗校验后逐章落库。

与 tools/import_novel.py 共用同一套规则：只取章节页的 `#neirong`，丢掉脚本、
广告容器与站点提示行，再做标题 / 字数 / 残留校验。

- 跳过 / 覆盖：`skip` 模式下库里已有的章节不再请求原站（断点续传、补缺）；
  `overwrite` 模式重新抓取并覆盖正文。
- 单章失败不拖垮整本书：写进 failed_detail 继续往后抓；连续失败达到阈值才中止。
- 安全提速：小并发预取（同时在途最多 FETCH_WORKERS 个请求），但全局请求启动
  间隔不小于 delay 秒（默认约 2.5 请求/秒）；遇到 403 / 429 立即停止任务。
- 同一站点同一时间只允许一个任务在跑；不同站点互不限制、可并行导入，
  请求限速也按站点独立，避免一个站点的限速拖慢另一个站点。
- 取消靠线程事件，已落库的章节保留；服务重启（含开发热重载）时残留的
  pending / running 任务会在启动后自动接着抓（同一任务 id，skip 模式跳过已抓章节）。
- 进度写在 novel_import_jobs 表，页面按 id 轮询 /novels/imports/{id}/status。
"""
import json
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit, urlunsplit

import httpx

from . import novel_sources as sources
from . import novels as novel_service
from .novel_sources import site_key
from .db import db, now

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
}
# 正文明令禁止残留的通用噪声（validate_chapter_text 之外再兜一层）
FORBIDDEN_FRAGMENTS = ("adsbygoogle", "<script", "本章未完")
DEFAULT_DELAY = 0.4          # 单站点最小请求间隔（秒），控制整体速率上限
FETCH_WORKERS = 3            # 章节预取并发（仅在途请求数，写库仍单线程按顺序）
MAX_CONSECUTIVE_FAILURES = 10
ALLOWED_MODES = ("skip", "overwrite")
RATE_LIMIT_STATUSES = (403, 429)
RATE_LIMIT_WAIT = 20.0       # 遇到 429 时默认冷却秒数（站点给了 Retry-After 优先用它）
RATE_LIMIT_MAX_RETRIES = 2   # 429 冷却后最多重试次数，仍 429 才判定任务失败
MAX_SITE_DELAY = 2.0         # 被限流后自动放慢的单站点请求间隔上限（秒）

_JOB_COLUMNS = {
    "title", "novel_id", "total", "done", "added", "updated", "skipped", "failed",
    "current_idx", "current_title", "status", "message", "failed_detail", "finished_at",
    "site_key", "chapter_limit",
}
_registry_lock = threading.Lock()
_cancel_events: dict[int, threading.Event] = {}
_threads: dict[int, threading.Thread] = {}
_limiter_lock = threading.Lock()
_site_limiters = {}   # site_key -> _RateLimiter（在下方类定义后使用）


def get_limiter(site: str, delay: float) -> "_RateLimiter":
    """每个站点一套节流器：多站点并行时互不排队，同站点仍守住请求间隔。"""
    site = site or "_default"
    with _limiter_lock:
        limiter = _site_limiters.get(site)
        if limiter is None or (limiter.interval > 0 and delay == 0):
            limiter = _RateLimiter(delay)
            _site_limiters[site] = limiter
        return limiter


class NovelImportError(RuntimeError):
    """导入任务级别的可读错误。"""


class RateLimitError(NovelImportError):
    """源站返回限流 / 拒绝状态码。403 立刻停止；429 先冷却重试，持续 429 才停止。"""

    def __init__(self, message: str, *, status: int | None = None,
                 retry_after: float | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class _RateLimiter:
    """跨线程的请求节流：保证任意两次请求启动至少间隔 interval 秒。"""

    def __init__(self, interval: float):
        self.interval = max(0.0, float(interval or 0))
        self._lock = threading.Lock()
        self._next_at = 0.0

    def wait(self, cancel_event: threading.Event | None = None) -> bool:
        with self._lock:
            slot = max(time.monotonic(), self._next_at)
            self._next_at = slot + self.interval
        while True:
            remaining = slot - time.monotonic()
            if remaining <= 0:
                return True
            if cancel_event is not None and cancel_event.is_set():
                return False
            time.sleep(min(0.05, remaining))

    def cooldown(self, seconds: float) -> None:
        """遇到 429 时把整个站点的下一次请求时间往后推，所有线程一起暂停。"""
        seconds = max(0.0, float(seconds or 0))
        if seconds <= 0:
            return
        with self._lock:
            self._next_at = max(self._next_at, time.monotonic() + seconds)

    def tighten(self, factor: float = 1.6, cap: float = MAX_SITE_DELAY) -> None:
        """被限流后自动放慢该站点的请求节奏，降低再次触发限流的概率。"""
        with self._lock:
            if self.interval > 0:
                self.interval = min(cap, self.interval * factor)


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(str(value).strip()))
    except (TypeError, ValueError):
        return None


def _fetch_entry(client, entry: dict, retries: int, limiter: _RateLimiter,
                 cancel_event: threading.Event, source: sources.Source | None = None) -> str | None:
    """线程池里的单章任务：限速后抓取清洗；429 冷却重试；取消返回 None。"""
    for round_no in range(RATE_LIMIT_MAX_RETRIES + 1):
        if cancel_event.is_set():
            return None
        if not limiter.wait(cancel_event):
            return None
        try:
            return fetch_clean_chapter(client, entry, retries=retries, source=source)
        except RateLimitError as exc:
            if exc.status != 429 or round_no >= RATE_LIMIT_MAX_RETRIES:
                raise
            wait_s = exc.retry_after if exc.retry_after is not None else RATE_LIMIT_WAIT
            limiter.cooldown(wait_s * (round_no + 1))
            limiter.tighten()
    return None


# ---------- 抓取与清洗（与脚本共用） ----------

def canonical_url(url: str) -> str:
    """去掉片段与末尾斜杠，保证同一书页地址每次得到同一个 source_url。"""
    url = (url or "").strip()
    try:
        parts = urlsplit(url)
        path = parts.path.rstrip("/")
        return urlunsplit((parts.scheme or "https", parts.netloc, path, "", ""))
    except ValueError:
        return url.rstrip("/")


def normalize_title(text: str) -> str:
    return "".join((text or "").split())


def fetch_html(client, url: str, retries: int = 3, backoff: float = 1.0) -> str:
    """抓一页 HTML；网络错误 / 非 2xx 自动重试。"""
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            resp = client.get(url)
            if resp.status_code in RATE_LIMIT_STATUSES:
                headers = getattr(resp, "headers", None)
                retry_after = None
                if resp.status_code == 429 and headers is not None:
                    retry_after = _parse_retry_after(headers.get("Retry-After"))
                raise RateLimitError(
                    f"站点返回 HTTP {resp.status_code}，可能触发了访问限制，任务已停止"
                    "（稍后可重新导入并选择「跳过已存在章节」继续）",
                    status=resp.status_code, retry_after=retry_after,
                )
            resp.raise_for_status()
            if not resp.encoding or resp.encoding.lower() in ("iso-8859-1", "ascii"):
                resp.encoding = "utf-8"
            return resp.text
        except RateLimitError:
            raise
        except Exception as exc:  # noqa: BLE001 - 统一转成可读错误
            last_error = exc
            if attempt < retries:
                time.sleep(backoff * attempt)
    raise RuntimeError(f"抓取失败（{retries} 次重试）：{url}：{last_error}")


def fetch_clean_chapter(client, entry: dict, retries: int = 3, attempts: int = 2,
                        source: sources.Source | None = None) -> str:
    """抓取并清洗一章；校验不通过时再试一次，仍失败抛出可读错误。

    source 为空时沿用旧的 #neirong 规则（兼容旧调用与测试）；
    传入 source 时由其按站点结构选用 HTML 容器或 JSON 接口。
    """
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            if source is not None:
                cleaned, page_title = source.extract_chapter(client, entry, retries=retries)
            else:
                html = fetch_html(client, entry["url"], retries=retries)
                parsed = novel_service.parse_chapter_page(html)
                if not parsed["found"]:
                    raise NovelImportError("页面里找不到正文容器 #neirong")
                cleaned = novel_service.clean_chapter_text(parsed["raw_text"])
                page_title = parsed["title"] or entry["title"]
                if normalize_title(page_title) != normalize_title(entry["title"]):
                    raise NovelImportError(
                        f"章节页标题与目录不一致：目录「{entry['title']}」 / 页面「{page_title}」"
                    )
            issues = novel_service.validate_chapter_text(cleaned)
            for bad in FORBIDDEN_FRAGMENTS:
                if bad.lower() in cleaned.lower():
                    issues.append(f"残留站点标识「{bad}」")
            if issues:
                raise NovelImportError("；".join(issues))
            return cleaned
        except RateLimitError:
            raise
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(0.4)
    raise NovelImportError(str(last_error))


# ---------- 任务表读写 ----------

def create_job(conn, url: str, mode: str = "skip", limit: int = 0) -> int:
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        raise NovelImportError("请填写 http:// 或 https:// 开头的书页链接")
    try:
        if not urlsplit(url).netloc:
            raise NovelImportError("链接格式不对，请填写完整的 http:// 或 https:// 书页链接")
    except ValueError as exc:
        raise NovelImportError("链接格式不对，请检查后重试") from exc
    if mode not in ALLOWED_MODES:
        raise NovelImportError("重复章节处理方式只能是 skip 或 overwrite")
    try:
        limit = int(limit or 0)
    except (TypeError, ValueError) as exc:
        raise NovelImportError("只导入前 N 章里的 N 必须是数字") from exc
    if limit < 0 or limit > 10000:
        raise NovelImportError("只导入前 N 章里的 N 需在 0 到 10000 之间（0 表示整本）")
    ts = now()
    cur = conn.execute(
        "INSERT INTO novel_import_jobs (url, site_key, chapter_limit, mode, status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, 'pending', ?, ?)",
        (canonical_url(url), sources.site_key(url), limit, mode, ts, ts),
    )
    return cur.lastrowid


def get_job(conn, job_id: int):
    row = conn.execute("SELECT * FROM novel_import_jobs WHERE id = ?", (job_id,)).fetchone()
    return dict(row) if row else None


def active_job(conn, site: str | None = None):
    """查进行中的任务；传 site 时只看同站点（不同站点允许并行）。"""
    if site:
        row = conn.execute(
            "SELECT * FROM novel_import_jobs WHERE status IN ('pending', 'running') "
            "AND site_key = ? ORDER BY id DESC LIMIT 1",
            (site,),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM novel_import_jobs WHERE status IN ('pending', 'running') "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
    return dict(row) if row else None


def active_jobs(conn) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM novel_import_jobs WHERE status IN ('pending', 'running') "
        "ORDER BY id DESC"
    ).fetchall()]


def recent_jobs(conn, limit: int = 5) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM novel_import_jobs ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    return [dict(r) for r in rows]


def update_job(conn, job_id: int, **fields) -> None:
    bad = set(fields) - _JOB_COLUMNS
    if bad:
        raise ValueError(f"unknown job fields: {sorted(bad)}")
    fields.setdefault("updated_at", now())
    sets = ", ".join(f"{col} = ?" for col in fields)
    params = list(fields.values()) + [job_id]
    conn.execute(f"UPDATE novel_import_jobs SET {sets} WHERE id = ?", params)


def parse_failed_detail(raw: str) -> list[dict]:
    try:
        data = json.loads(raw or "[]")
        return data if isinstance(data, list) else []
    except (ValueError, TypeError):
        return []


def active_count() -> int:
    """正在进行（排队 / 抓取中）的导入任务数；侧栏红色角标用它。"""
    with db() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM novel_import_jobs WHERE status IN ('pending', 'running')"
        ).fetchone()
        return int(row["c"])


def resume_interrupted(conn) -> list[int]:
    """服务启动时调用：上次进程留下的排队 / 抓取中任务自动接续（同一个任务 id）。

    skip 模式会跳过已抓到的章节，基本无缝续传；overwrite 模式则从头重抓。
    """
    rows = conn.execute(
        "SELECT id FROM novel_import_jobs WHERE status IN ('pending', 'running') ORDER BY id"
    ).fetchall()
    ids = [r["id"] for r in rows]
    if ids:
        conn.execute(
            "UPDATE novel_import_jobs SET status = 'pending', message = ?, updated_at = ? "
            "WHERE status IN ('pending', 'running')",
            ("服务重启，自动继续抓取…", now()),
        )
    return ids


def reset_job_for_resume(conn, job_id: int, *, clear_limit: bool = False) -> None:
    """把失败 / 取消（或还有失败章节）的任务重新排回队列，计数清零后重跑。

    clear_limit=True 时同时清掉「只导入前 N 章」的限制，改成继续导入整本。
    """
    fields = dict(
        status="pending", message="准备重新开始…", finished_at="",
        done=0, added=0, updated=0, skipped=0, failed=0, current_idx=0,
        current_title="", failed_detail="[]",
    )
    if clear_limit:
        fields["chapter_limit"] = 0
    update_job(conn, job_id, **fields)


def job_percent(job: dict) -> str:
    """进度百分比文案：保留 1 位小数并去掉多余的 0，大书前几章也能看到变化。"""
    total = int(job.get("total") or 0)
    done = int(job.get("done") or 0)
    if total <= 0:
        return "0"
    value = min(100.0, round(done * 100 / total, 1))
    text = f"{value:.1f}"
    return text.rstrip("0").rstrip(".") or "0"


def job_payload(job: dict) -> dict:
    total = int(job.get("total") or 0)
    done = int(job.get("done") or 0)
    percent = min(100.0, round(done * 100 / total, 1)) if total else 0.0
    payload = {k: job.get(k) for k in (
        "id", "url", "site_key", "chapter_limit", "mode", "status", "title", "novel_id",
        "total", "done", "added", "updated", "skipped", "failed", "current_idx",
        "current_title", "message", "created_at", "updated_at", "finished_at",
    )}
    payload["percent"] = percent
    payload["percent_text"] = job_percent(job)
    payload["failed_detail"] = parse_failed_detail(job.get("failed_detail") or "[]")
    return payload


# ---------- 后台任务 ----------

def _new_client(timeout: float = 25.0):
    return httpx.Client(headers=HEADERS, follow_redirects=True, timeout=timeout,
                        trust_env=False)


def _sleep(seconds: float, cancel_event: threading.Event) -> bool:
    """可被取消打断的等待；被取消返回 False。"""
    end = time.time() + seconds
    while time.time() < end:
        if cancel_event.is_set():
            return False
        time.sleep(min(0.05, max(0.0, end - time.time())))
    return not cancel_event.is_set()


def _format_elapsed(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} 秒"
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} 分 {sec} 秒"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时 {minutes} 分"


def _cancel_job(job_id: int, counts: dict) -> None:
    with db() as conn:
        update_job(
            conn, job_id, status="cancelled",
            message=(f"已取消：新增 {counts['added']} 章，更新 {counts['updated']} 章，"
                     f"跳过 {counts['skipped']} 章；已入库的章节会保留"),
            done=counts["done"], added=counts["added"], updated=counts["updated"],
            skipped=counts["skipped"], failed=counts["failed"], finished_at=now(),
        )


def run_job(job_id: int, *, delay: float = DEFAULT_DELAY, retries: int = 3,
            timeout: float = 25.0, workers: int = FETCH_WORKERS,
            client_factory=None, cancel_event: threading.Event | None = None) -> None:
    """执行一个导入任务。正常由后台线程调用；测试里可同步调用并注入假客户端。

    delay 是单站点最小请求启动间隔（秒），workers 是同时在途的预取请求数；
    写库和进度更新仍按目录顺序在单线程里完成。
    """
    cancel_event = cancel_event or threading.Event()
    factory = client_factory or (lambda: _new_client(timeout))
    with db() as conn:
        job = get_job(conn, job_id)
        if job is None or job["status"] not in ("pending", "running"):
            return
        url, mode = job["url"], job["mode"]
        site = job.get("site_key") or sources.site_key(url)
        chapter_limit = int(job.get("chapter_limit") or 0)
        # 每次执行（含重启后自动续传、手动重跑）计数都清零重算：skip 模式会很快把已有章节计进「跳过」
        update_job(conn, job_id, status="running", message="正在读取目录…",
                   done=0, added=0, updated=0, skipped=0, failed=0,
                   current_idx=0, current_title="", failed_detail="[]")

    started = time.time()
    counts = {"done": 0, "added": 0, "updated": 0, "skipped": 0, "failed": 0}
    failed_detail: list[dict] = []
    consecutive_failures = 0
    try:
        client = factory()
        try:
            index_html = fetch_html(client, url, retries=retries)
            source = sources.detect_source(client, index_html, url, retries=retries)
            source.prepare(client, retries=retries)
            info = source.info
            chapters = source.chapters[:chapter_limit] if chapter_limit else source.chapters

            with db() as conn:
                novel_id = novel_service.upsert_novel(
                    conn, title=info["title"], author=info["author"],
                    description=info["description"], source_url=url,
                )
                tagline = (info["description"] or "").splitlines()[0] if info["description"] else ""
                novel_service.ensure_cover(conn, novel_id, info["title"], info["author"], tagline)
                existing = {
                    r["idx"] for r in conn.execute(
                        "SELECT idx FROM novel_chapters WHERE novel_id = ?", (novel_id,)
                    ).fetchall()
                }
                # skip 模式先把已存在章节直接计进「跳过」：续传时进度不会从 0 重新爬，
                # 也省掉逐章写库
                skip_count = 0
                if mode == "skip":
                    skip_count = sum(1 for entry in chapters if entry["idx"] in existing)
                    counts["skipped"] = skip_count
                    counts["done"] = skip_count
                update_job(conn, job_id, title=info["title"], novel_id=novel_id,
                           total=len(chapters), done=counts["done"],
                           skipped=counts["skipped"], message="正在抓取章节…")

            workers = max(1, int(workers or 1))
            pending = [
                entry for entry in chapters
                if not (mode == "skip" and entry["idx"] in existing)
            ]
            limiter = get_limiter(site, delay)
            inflight: deque = deque()
            next_pos = 0
            executor = ThreadPoolExecutor(max_workers=workers,
                                          thread_name_prefix="novel-fetch")

            def submit_more() -> None:
                nonlocal next_pos
                while next_pos < len(pending) and len(inflight) < workers:
                    entry = pending[next_pos]
                    next_pos += 1
                    future = executor.submit(
                        _fetch_entry, client, entry, retries, limiter, cancel_event, source
                    )
                    inflight.append((entry, future))

            try:
                submit_more()
                while inflight:
                    if cancel_event.is_set():
                        _cancel_job(job_id, counts)
                        return
                    entry, future = inflight.popleft()
                    # 等这一章时也盯着取消：不阻塞到慢请求超时
                    while not future.done():
                        if cancel_event.is_set():
                            _cancel_job(job_id, counts)
                            return
                        time.sleep(0.05)
                    idx, toc_title = entry["idx"], entry["title"]
                    try:
                        content = future.result()
                    except RateLimitError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - 单章失败继续，记录到任务里
                        counts["failed"] += 1
                        counts["done"] += 1
                        consecutive_failures += 1
                        failed_detail.append({
                            "idx": idx, "title": toc_title, "error": str(exc)[:300],
                        })
                        with db() as conn:
                            update_job(
                                conn, job_id, done=counts["done"], failed=counts["failed"],
                                failed_detail=json.dumps(failed_detail, ensure_ascii=False),
                                current_idx=idx, current_title=toc_title,
                            )
                        if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                            raise NovelImportError(
                                f"连续 {consecutive_failures} 章抓取失败，任务中止（已抓到的章节保留）"
                            )
                    else:
                        if content is None:
                            _cancel_job(job_id, counts)
                            return
                        existed = idx in existing
                        if existed:
                            counts["updated"] += 1
                        else:
                            counts["added"] += 1
                            existing.add(idx)
                        counts["done"] += 1
                        consecutive_failures = 0
                        with db() as conn:
                            novel_service.upsert_chapter(conn, novel_id, idx, toc_title,
                                                         content, entry["url"])
                            update_job(
                                conn, job_id, done=counts["done"], added=counts["added"],
                                updated=counts["updated"], skipped=counts["skipped"],
                                failed=counts["failed"], current_idx=idx,
                                current_title=toc_title,
                            )
                    submit_more()
            finally:
                # 取消 / 中止时不等还在途的请求：最多 workers 个，结果直接丢弃
                executor.shutdown(wait=False, cancel_futures=True)

            elapsed = _format_elapsed(time.time() - started)
            parts = [f"新增 {counts['added']} 章"]
            if counts["updated"]:
                parts.append(f"更新 {counts['updated']} 章")
            if counts["skipped"]:
                parts.append(f"跳过已存在 {counts['skipped']} 章")
            if counts["failed"]:
                parts.append(f"失败 {counts['failed']} 章（重新导入并选「跳过」只会补抓失败的章节）")
            message = f"导入完成：{'，'.join(parts)}，耗时 {elapsed}"
            with db() as conn:
                update_job(conn, job_id, status="done", message=message,
                           done=counts["done"], added=counts["added"],
                           updated=counts["updated"], skipped=counts["skipped"],
                           failed=counts["failed"], failed_detail=json.dumps(
                               failed_detail, ensure_ascii=False),
                           finished_at=now())
        finally:
            close = getattr(client, "close", None)
            if callable(close):
                close()
    except Exception as exc:  # noqa: BLE001 - 任务级失败落到任务表里给页面看
        elapsed = _format_elapsed(time.time() - started)
        with db() as conn:
            update_job(
                conn, job_id, status="failed",
                message=f"导入失败（{elapsed}）：{exc}",
                done=counts["done"], added=counts["added"], updated=counts["updated"],
                skipped=counts["skipped"], failed=counts["failed"],
                failed_detail=json.dumps(failed_detail, ensure_ascii=False),
                finished_at=now(),
            )
    finally:
        with _registry_lock:
            _cancel_events.pop(job_id, None)
            _threads.pop(job_id, None)


def spawn_job(job_id: int, *, delay: float = DEFAULT_DELAY,
              workers: int = FETCH_WORKERS) -> None:
    """起一个守护线程执行任务；函数立即返回，进度看任务表。"""
    event = threading.Event()
    thread = threading.Thread(
        target=run_job, args=(job_id,),
        kwargs={"delay": delay, "workers": workers, "cancel_event": event},
        name=f"novel-import-{job_id}", daemon=True,
    )
    with _registry_lock:
        _cancel_events[job_id] = event
        _threads[job_id] = thread
    thread.start()


def request_cancel(job_id: int) -> bool:
    """通知后台任务停止；返回是否找到了正在运行的线程。"""
    with _registry_lock:
        event = _cancel_events.get(job_id)
    if event is None:
        return False
    event.set()
    return True
