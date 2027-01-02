import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from .ai import chat_turn
from .ai import tts as tts_service
from .ai import usage as usage_service
from .ai.capabilities import (DEFAULT_PROMPT_ROLE, get_capability,
                              get_default_scheme, get_prompt_role, get_prompt_roles,
                              get_scheme, get_schemes, is_tts, supports_thinking,
                              supports_tools, uses_embeddings, visible_capabilities)
from .ai.kb_tools import DEFAULT_TOOL_NAMES, TOOL_NAMES, tool_catalog
from .ai.tool_settings import (MAX_STEPS_LIMIT, MIN_STEPS, clamp_steps,
                               get_enabled_tool_names, get_max_steps,
                               save_agent_settings)
from .ai.importer import parse_questions
from .ai.article_importer import crawl_summary
from .ai.importer_url import (MIN_TEXT as MIN_URL_TEXT, fetch_images, fetch_page,
                             page_as_text)
from .ai.importer_vision import IMAGE_EXTS, MAX_IMAGE_BYTES, MAX_IMAGES, transcribe_image
from .ai.llm import (
    AIError,
    MODEL_KIND_EMBEDDING,
    MODEL_KIND_LABELS,
    capability_model_kind,
    check_provider,
    fingerprint,
    get_active_scheme,
    get_capability_configs,
    get_context_window,
    get_exposed_model,
    get_exposed_models,
    get_provider,
    get_providers,
    is_configured,
    list_model_infos,
    resolve_configs,
    set_active_scheme,
    test_chat_model,
    test_embedding_model,
)
from .ai.resume_quiz import MAX_USER_CHARS, build_messages, stream_turn
from .ai.qa_chat import build_messages as build_qa_messages
from .ai.knowledge_agent import (AgentError, MAX_STEPS as MAX_AGENT_STEPS,
                                 brief_args_json, build_messages as build_agent_messages,
                                 prepare_history, run as run_knowledge_agent)
from .ai.resume_ask import build_messages as build_resume_ask_messages
from .ai.summary_ask import (build_messages as build_summary_ask_messages,
                             build_rag_messages as build_summary_ask_rag_messages,
                             build_no_recall_messages as build_summary_ask_no_recall_messages,
                             build_scope_messages as build_summary_ask_scope_messages,
                             build_scope_rag_messages as build_summary_ask_scope_rag_messages)
from .ai.reviewer import review_answer, stream_review
from .ai.reference_answer import generate_reference, stream_reference
from .ai.reference_debate import (MAX_USER_CHARS as MAX_REFERENCE_DEBATE_CHARS,
                                  build_messages as build_reference_debate_messages,
                                  stream_turn as stream_reference_debate_turn)
from .ai.review_debate import (MAX_USER_CHARS as MAX_DEBATE_CHARS,
                               VERDICT_LABELS as DEBATE_VERDICT_LABELS,
                               build_messages as build_debate_messages,
                               stream_turn as stream_debate_turn)
from .api import router as api_router
from . import daily as daily_service
from . import novel_import
from . import novels as novel_service
from . import gallery as gallery_service
from . import mcp_admin
from . import promptgen as promptgen_service
from . import segments as segment_service
from . import similarity as similarity_service
from . import summary_rag
from . import trash as trash_service
from .db import backup_to, db, init_db, now, ROOT
from .imports import (BatchError, approve_all_pending, approve_batch, approve_item,
                      clear_processed_batches, count_pending_batches, delete_batch,
                      delete_item, get_batch_detail, list_batches,
                      list_pending_batches, reject_batch, save_item)
from .summaries import (SummaryError, clear_summary_views, create_summary,
                        create_summary_annotation, delete_summary_annotation,
                        get_summary, list_recent_summary_views,
                        list_summaries, list_summary_annotations,
                        load_summary_categories, next_summary, prev_summary,
                        record_summary_view, update_summary,
                        update_summary_annotation)
from .knowledge import (
    KnowledgeError,
    MAX_FILE_BYTES,
    check_folder,
    extract_html_file,
    extract_pdf,
    fetch_url,
    source_dir,
)
from .questions import (apply_answer_version, apply_reference_version,
                        apply_review_version, bulk_create_questions, clear_answer,
                        clear_reference_answer, clear_views, create_answer_version,
                        create_reference_version, create_review_version,
                        delete_answer_version, delete_reference_version,
                        delete_review_version, ensure_question_set, get_category,
                        get_question, get_reference_answer, list_answer_versions,
                        list_recent_views, list_reference_versions,
                        list_review_versions, list_source_view, load_categories,
                        normalize_list_source, record_view,
                        save_answer, save_reference_answer, upsert_reference_answer)
from .render import clean_empty_headings, first_line, render_md, render_md_with_toc

BASE_DIR = Path(__file__).resolve().parent
LIST_SOURCE_FILES_DIR = ROOT / "data" / "files" / "list_sources"
log = logging.getLogger(__name__)
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
templates.env.filters["md"] = render_md
templates.env.filters["first_line"] = first_line


def static_version(name: str) -> str:
    """静态资源版本号（取文件修改时间），文件一变 URL 就变，浏览器缓存自动失效。"""
    path = BASE_DIR / "static" / name
    try:
        return str(int(path.stat().st_mtime))
    except OSError:
        return "0"


templates.env.globals["static_v"] = static_version
templates.env.globals["cover_v"] = novel_service.novel_cover_version


def _filesize(n: int) -> str:
    if n >= 1024 * 1024:
        return f"{n / 1024 / 1024:.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n} B"


def _fromjson(raw: str) -> dict:
    try:
        return json.loads(raw) if raw else {}
    except (ValueError, TypeError):
        return {}


templates.env.filters["filesize"] = _filesize
templates.env.filters["fromjson"] = _fromjson

STATUS_LABELS = {"normal": "待解决", "mastered": "已掌握", "wrong": "错题"}
TYPE_LABELS = {"pdf": "PDF", "url": "网页", "folder": "文件夹"}

# 题目列表的排序方式。空字符串＝默认顺序（最近更新的在前）；score＝按模型打分从低到高，
# 未打分的题按 -1 分算，统一排在已打分的题目后面（模型还没评过，优先级最低）。
LIST_SORTS = {"": "默认", "score": "打分"}

# 评审评分档位；AI 给出初始分数，人工可改
SCORE_LABELS = {
    0: "0 · 完全错误",
    1: "1 · 明显错误，但部分正确",
    2: "2 · 无明显错误，但明显不完整",
    3: "3 · 覆盖大部分要点，少量遗漏",
    4: "4 · 基本正确，表达有所欠缺",
    5: "5 · 完全正确且表达良好",
}

def _start_rag_warmup() -> None:
    """后台预热 RAG 资源（分词缓存 / jieba / 本地 bge-m3），避免首次召回等模型冷加载。

    单元测试（unittest / pytest）不预热：省掉每次建 TestClient 都加载 2GB 模型的开销。
    也可以用环境变量 NB_DISABLE_RAG_WARMUP=1 显式关闭。
    """
    if os.environ.get("NB_DISABLE_RAG_WARMUP", "").strip().lower() in ("1", "true", "yes"):
        return
    if "unittest" in sys.modules or "pytest" in sys.modules:
        return

    def run():
        try:
            summary_rag.warmup()
        except Exception:  # noqa: BLE001
            log.warning("RAG 后台预热失败", exc_info=True)

    threading.Thread(target=run, name="rag-warmup", daemon=True).start()


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    # 老库升级：把示例动态图槽位同步到当前版本（GIF 版），再补上战锤 40K 模块。
    # 版本号记在 app_settings，只有版本落后时才替换，不会每次启动都覆盖。
    with db() as conn:
        promptgen_service.sync_video_defaults(conn)
        promptgen_service.sync_wh40k_defaults(conn)
        # 只补不删：往已有槽位里追加后来新增的示例片段（例如新的风格）
        promptgen_service.sync_extra_fragments(conn)
        # 上次进程退出时没跑完的小说导入任务：重启后在后台自动接着抓（同一个任务 id）
        resume_jobs = novel_import.resume_interrupted(conn)
    for job_id in resume_jobs:
        novel_import.spawn_job(job_id)
    _start_rag_warmup()
    yield


app = FastAPI(title="Notebook", lifespan=lifespan)
app.include_router(api_router)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


# ---------- 通用辅助 ----------

def redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def safe_back(raw: str, fallback: str) -> str:
    """只接受站内相对路径，避免被改造成外部跳转。"""
    raw = (raw or "").strip()
    if raw.startswith("/") and not raw.startswith("//"):
        return raw
    return fallback


def with_params(url: str, **params) -> str:
    """在跳转地址上补查询参数（空值跳过），保留原有参数。"""
    params = {key: value for key, value in params.items() if value}
    if not params:
        return url
    return url + ("&" if "?" in url else "?") + urlencode(params)


def build_url(base: str, status: str = "", q: str = "", category: int = 0,
              sort: str = "") -> str:
    """在 base 路径上拼筛选参数；category 仅总览页使用。"""
    params = {}
    if category:
        params["category"] = category
    if status:
        params["status"] = status
    if q:
        params["q"] = q
    if sort:
        params["sort"] = sort
    return base + (f"?{urlencode(params)}" if params else "")


def page(request: Request, template: str, **ctx):
    ctx.setdefault("status_labels", STATUS_LABELS)
    ctx.setdefault("score_labels", SCORE_LABELS)
    ctx.setdefault("type_labels", TYPE_LABELS)
    # 侧栏「导入任务」的红色数字角标：全站每个页面都用，统一在渲染入口补上
    if "novel_import_active_count" not in ctx:
        ctx["novel_import_active_count"] = novel_import.active_count()
    return templates.TemplateResponse(request, template, ctx)


# ---------- 题库：分类网格首页 ----------

# 分类网格的排序方式。manual 是用户拖出来的顺序（持久化在 modules.sort_order），
# pending 只是「这次看得见」的临时视图：只影响渲染顺序，不回写 sort_order，
# 所以切回 manual 一定还是原来手工排的顺序。
CATEGORY_SORT_MODES = ("manual", "pending")


@app.get("/")
def home(request: Request, sort: str = ""):
    # 排序方式记在 cookie 里：从侧栏点回来还是上次选的那种，不用每次重选
    sort_mode = sort if sort in CATEGORY_SORT_MODES else request.cookies.get("cat_sort", "")
    if sort_mode not in CATEGORY_SORT_MODES:
        sort_mode = "manual"

    with db() as conn:
        categories = load_categories(conn)
        stats = conn.execute(
            "SELECT COUNT(*) AS total, "
            "COALESCE(SUM(status = 'normal'), 0) AS normal, "
            "COALESCE(SUM(status = 'mastered'), 0) AS mastered, "
            "COALESCE(SUM(status = 'wrong'), 0) AS wrong FROM questions"
        ).fetchone()
        pending_batches = list_pending_batches(conn, limit=5)
        pending_count = count_pending_batches(conn)

    if sort_mode == "pending":
        # 待解决多的在前；数量相同保持手工顺序（sorted 稳定，load_categories 已按 sort_order 排好）
        categories = sorted(categories, key=lambda c: -(c["normal"] or 0))

    response = page(request, "home.html", categories=categories, stats=stats,
                    pending_batches=pending_batches, pending_count=pending_count,
                    sort_mode=sort_mode)
    if sort in CATEGORY_SORT_MODES:
        response.set_cookie("cat_sort", sort_mode, max_age=3600 * 24 * 365,
                            path="/", samesite="lax")
    return response


# ---------- 审批：MCP 提交的题目/知识总结待审批批次 ----------

def _approval_redirect(batch_id: int | None, back: str, **params):
    """审批操作后回到来源链：列表或详情都带上 back，最终能回题库/知识总结。"""
    params["back"] = back
    base = f"/approvals/{batch_id}" if batch_id else "/approvals"
    return redirect(f"{base}?{urlencode(params)}")


@app.get("/approvals")
def approval_list_page(request: Request, back: str = ""):
    back = safe_back(back, "/")
    with db() as conn:
        pending = list_batches(conn, "pending")
        history = (list_batches(conn, "completed", limit=50)
                   + list_batches(conn, "rejected", limit=50))
    history.sort(key=lambda b: b["created_at"], reverse=True)
    history = history[:50]
    pending_total = sum(b["pending"] for b in pending)
    return page(request, "approval_list.html", pending=pending, history=history,
                pending_total=pending_total, back=back,
                note=request.query_params.get("note", ""),
                error=request.query_params.get("error", ""))


@app.get("/approvals/{batch_id}")
def approval_detail_page(request: Request, batch_id: int, back: str = ""):
    back = safe_back(back, "/")
    with db() as conn:
        detail = get_batch_detail(conn, batch_id)
        categories = load_categories(conn)
    if detail is None:
        return _approval_redirect(None, back)
    return page(request, "approval_detail.html", batch=detail["batch"],
                items=detail["items"], categories=categories, back=back,
                note=request.query_params.get("note", ""),
                error=request.query_params.get("error", ""))


@app.post("/approvals/items/{item_id}/action")
def approval_item_action(item_id: int, action: str = Form(...),
                         category_id: int = Form(0), title: str = Form(""),
                         content: str = Form(""), reference: str | None = Form(None),
                         back: str = Form("")):
    back = safe_back(back, "/")
    with db() as conn:
        row = conn.execute(
            "SELECT batch_id FROM import_items WHERE id = ?", (item_id,)
        ).fetchone()
    if row is None:
        return _approval_redirect(None, back)
    batch_id = row["batch_id"]

    if action not in ("save", "approve", "delete"):
        return _approval_redirect(batch_id, back, error="未知操作")
    created_ids: list = []
    try:
        with db() as conn:
            if action == "delete":
                result = delete_item(conn, item_id)
                if result["batch_deleted"]:
                    return _approval_redirect(None, back, note="批次已清空并删除")
                note = "已删除该条目"
            elif action == "save":
                save_item(conn, item_id, category_id, title, content, reference)
                note = "已保存修改"
            else:
                result = approve_item(conn, item_id, category_id, title, content,
                                      reference)
                note = "该条目已入库" if result.get("already") else "已入库"
                if not result.get("already") and result.get("kind") == "question":
                    created_ids = [result["target_id"]]
    except (BatchError, ValueError) as exc:
        return _approval_redirect(batch_id, back, error=str(exc))
    if created_ids:
        similarity_service.on_questions_saved(created_ids)
    return _approval_redirect(batch_id, back, note=note)


@app.post("/approvals/{batch_id}/approve-all")
def approval_approve_all(batch_id: int, back: str = Form("")):
    back = safe_back(back, "/")
    created_ids: list = []
    try:
        with db() as conn:
            result = approve_batch(conn, batch_id)
            created_ids = result.get("created_ids") or []
    except (BatchError, ValueError) as exc:
        return _approval_redirect(batch_id, back, error=str(exc))
    if created_ids:
        similarity_service.on_questions_saved(created_ids)
    return _approval_redirect(batch_id, back, note=f"已入库 {result['approved']} 条")


@app.post("/approvals/approve-all")
def approval_approve_all_pending(back: str = Form("")):
    """审批列表页的「全部入库」：把所有待审批批次一次性全部通过。"""
    back = safe_back(back, "/")
    created_ids: list = []
    try:
        with db() as conn:
            result = approve_all_pending(conn)
            created_ids = result.get("created_ids") or []
    except (BatchError, ValueError) as exc:
        return _approval_redirect(None, back, error=str(exc))
    if created_ids:
        similarity_service.on_questions_saved(created_ids)
    return _approval_redirect(
        None, back,
        note=f"已入库 {result['approved']} 条（{result['batches']} 批）",
    )


@app.post("/approvals/{batch_id}/reject")
def approval_reject(batch_id: int, back: str = Form("")):
    back = safe_back(back, "/")
    try:
        with db() as conn:
            count = reject_batch(conn, batch_id)
    except (BatchError, ValueError) as exc:
        return _approval_redirect(batch_id, back, error=str(exc))
    return _approval_redirect(None, back, note=f"已驳回 {count} 条")


@app.post("/approvals/{batch_id}/delete")
def approval_delete_history(batch_id: int, back: str = Form("")):
    """删除已处理批次的审批记录，不删除已入库内容。"""
    back = safe_back(back, "/")
    try:
        with db() as conn:
            delete_batch(conn, batch_id)
    except (BatchError, ValueError) as exc:
        return _approval_redirect(None, back, error=str(exc))
    return _approval_redirect(None, back, note="已删除审批记录")


@app.post("/approvals/history/clear")
def approval_clear_history(back: str = Form("")):
    """一键清空已处理审批记录，不删除已入库内容。"""
    back = safe_back(back, "/")
    with db() as conn:
        count = clear_processed_batches(conn)
    return _approval_redirect(None, back, note=f"已清空 {count} 条审批记录")


# ---------- MCP：服务端总览（只读） ----------

@app.get("/mcp")
async def mcp_page(request: Request):
    """探测本机 MCP 服务端、列出对外工具、汇总 MCP 提交的审批批次。"""
    info = await mcp_admin.probe()

    def load():
        with db() as conn:
            return mcp_admin.recent_batches(conn), mcp_admin.batch_stats(conn)

    batches, stats = await run_in_threadpool(load)
    return page(request, "mcp.html", info=info, batches=batches, stats=stats,
                snippets=mcp_admin.client_snippets(info["url"]))


@app.get("/export")
def export_data():
    """导出数据：整库备份成 SQLite 文件，由浏览器弹出保存对话框选择位置。"""
    filename = f"notebook_{datetime.now().strftime('%y%m%d%H%M%S')}.db"
    tmp_path = Path(tempfile.gettempdir()) / filename
    backup_to(tmp_path)
    return FileResponse(tmp_path, filename=filename, media_type="application/octet-stream",
                        background=BackgroundTask(os.remove, tmp_path))


class PreviewIn(BaseModel):
    text: str = ""


@app.post("/markdown/preview")
def markdown_preview(body: PreviewIn):
    """编辑器预览：用和最终展示完全相同的渲染引擎出 HTML，所见即所得。"""
    return {"html": render_md(body.text)}


# ---------- AI 配置：全局配置（提供商）+ 能力多配置降级 + 多提示词激活 ----------

@app.get("/ai-config")
def ai_config_page(request: Request):
    """能力列表：每个能力一张小卡片（标题 + 简短介绍 + 配置概况），点进去做实际配置。"""
    cards = []
    with db() as conn:
        # 语音播报没有「配置几条模型」，卡片上显示的是当前音色和引擎
        tts_settings = tts_service.load_settings(conn)
    for cap in visible_capabilities():
        if is_tts(cap["key"]):
            cards.append({
                **cap, "configured": True, "count": 0, "model": "",
                "state_text": (
                    f"{tts_service.voice_label(tts_settings['edge_voice'])} · "
                    f"{tts_service.ENGINE_LABELS.get(tts_settings['engine'], '自动')}"
                ),
            })
            continue
        active_scheme = get_active_scheme(cap["key"])
        configs = get_capability_configs(cap["key"], active_scheme)
        complete = [
            c for c in configs
            if (c["base_url"] or "").strip() and (c["api_key"] or "").strip()
            and (c["model"] or "").strip()
        ]
        cards.append({**cap, "configured": bool(complete),
                      "model": complete[0]["model"] if complete else "",
                      "count": len(complete)})
    return page(request, "ai_config.html", cards=cards)


def _fmt_tokens(n: int) -> str:
    """把 token 数写成页面上的紧凑档位：200000 → 200k、1000000 → 1M。"""
    if n >= 1_000_000:
        return f"{n / 1_000_000:g}M"
    if n >= 1000:
        return f"{round(n / 1000):d}k"
    return str(n)


def _decorate_exposed_models(models: list[dict]) -> list[dict]:
    """给暴露模型补上页面展示用字段（上下文档位、用途标签、所选下拉档位）。"""
    for m in models:
        window = int(m.get("context_window") or 0)
        m["window_label"] = _fmt_tokens(window) if window else "默认"
        m["kind_label"] = MODEL_KIND_LABELS.get(m.get("kind") or "", m.get("kind") or "")
    return models


def _exposed_model_groups(models: list[dict]) -> list[dict]:
    """把暴露模型按所属全局配置分组，页面用 optgroup / 分组列表展示。"""
    groups: list[dict] = []
    for m in models:
        if not groups or groups[-1]["id"] != m["provider_id"]:
            groups.append({
                "id": m["provider_id"],
                "name": m["provider_name"],
                "models": [],
            })
        groups[-1]["models"].append(m)
    return groups


@app.get("/usage")
def usage_page(request: Request):
    """用量监控：每次真正打到模型 / 语音接口的调用都在这里留一行。

    金额按 ai_prices 的单价估算；没填单价的模型只统计 token / 字符，金额记 0。
    """
    today_start = date.today().strftime("%Y-%m-%d") + " 00:00:00"
    week_start = (date.today() - timedelta(days=6)).strftime("%Y-%m-%d") + " 00:00:00"
    month_start = (date.today() - timedelta(days=29)).strftime("%Y-%m-%d") + " 00:00:00"

    with db() as conn:
        today = usage_service.totals(conn, today_start)
        week = usage_service.totals(conn, week_start)
        month = usage_service.totals(conn, month_start)
        whole = usage_service.totals(conn)
        daily = {row["day"]: row for row in usage_service.daily(conn, 30)}
        caps = usage_service.by_capability(conn, month_start)
        models = usage_service.by_model(conn, month_start)
        recent = usage_service.recent(conn, 60)
        price_map = usage_service.price_map(conn)
        known = usage_service.known_models(conn)

    # 补上空白天，柱状图才是连续的一条时间轴
    days = []
    peak = 0.0
    for i in range(29, -1, -1):
        day = (date.today() - timedelta(days=i)).strftime("%Y-%m-%d")
        row = daily.get(day) or {"day": day, "calls": 0, "cost": 0.0}
        days.append(dict(row))
        peak = max(peak, float(row["cost"] or 0))
    for row in days:
        row["height"] = round(float(row["cost"] or 0) / peak * 100, 1) if peak else 0

    for row in caps:
        row["label"] = usage_service.capability_label(row["capability"])

    return page(request, "usage.html",
                today=today, week=week, month=month, whole=whole,
                days=days, caps=caps, models=models, recent=recent,
                price_map=price_map, known=known,
                saved_note=request.query_params.get("note", ""),
                error=request.query_params.get("error", ""))


@app.post("/usage/prices")
async def usage_prices_save(request: Request):
    """保存单价：按页面上的行序读，模型名放在 hidden 里，避免名字里的符号搞坏表单字段。"""
    form = await request.form()
    count = 0
    with db() as conn:
        while f"m{count}_name" in form:
            name = (form.get(f"m{count}_name") or "").strip()
            if name:
                usage_service.save_price(
                    conn, name,
                    form.get(f"m{count}_in"),
                    form.get(f"m{count}_out"),
                    form.get(f"m{count}_chars"),
                    cache_hit_per_1m=form.get(f"m{count}_hit"),
                )
            count += 1
    return RedirectResponse(f"/usage?{urlencode({'note': f'已保存 {count} 个模型的单价'})}",
                            status_code=303)


@app.post("/usage/purge")
def usage_purge(days: int = Form(90)):
    """清理旧流水：默认保留 90 天，看长期趋势用不到更早的明细。"""
    with db() as conn:
        removed = usage_service.purge(conn, max(1, days))
    return RedirectResponse(f"/usage?{urlencode({'note': f'已清理 {removed} 条早于 {days} 天的记录'})}",
                            status_code=303)


def _render_ai_providers(request: Request, note: str = "", error: str = ""):
    with db() as conn:
        model_counts = {
            row["provider_id"]: row["c"]
            for row in conn.execute(
                "SELECT provider_id, COUNT(*) AS c FROM ai_provider_models GROUP BY provider_id"
            )
        }
        refs = {
            row["provider_id"]: row["c"]
            for row in conn.execute(
                "SELECT m.provider_id, COUNT(*) AS c "
                "FROM ai_capability_configs c "
                "JOIN ai_provider_models m ON m.id = c.model_id "
                "GROUP BY m.provider_id"
            )
        }
        models_by_provider: dict[int, list[str]] = {}
        for row in conn.execute(
            "SELECT provider_id, model FROM ai_provider_models ORDER BY id"
        ):
            models_by_provider.setdefault(row["provider_id"], []).append(row["model"])
    return page(request, "ai_config_providers.html", providers=get_providers(),
                refs=refs, model_counts=model_counts,
                models_by_provider=models_by_provider, note=note, error=error)


def _render_provider_detail(request: Request, provider_id: int,
                            note: str = "", error: str = ""):
    """全局配置详情：维护该提供商暴露出去的模型白名单，并查看被哪些能力引用。"""
    provider = get_provider(provider_id)
    if provider is None:
        return _render_ai_providers(request, error="全局配置不存在")
    models = _decorate_exposed_models(get_exposed_models(provider_id=provider_id))
    with db() as conn:
        ref_rows = conn.execute(
            "SELECT c.model_id, c.capability FROM ai_capability_configs c "
            "JOIN ai_provider_models m ON m.id = c.model_id "
            "WHERE m.provider_id = ? ORDER BY c.id",
            (provider_id,),
        ).fetchall()
    ref_by_model: dict[int, list[str]] = {}
    for row in ref_rows:
        ref_by_model.setdefault(row["model_id"], []).append(row["capability"])
    for m in models:
        caps = ref_by_model.get(m["id"], [])
        names: list[str] = []
        for key in caps:
            cap = get_capability(key)
            name = cap["name"] if cap else key
            if name not in names:
                names.append(name)
        m["ref_count"] = len(caps)
        m["ref_names"] = names
        window = int(m.get("context_window") or 0)
        if window in CONTEXT_WINDOW_TIERS:
            m["window_select"] = str(window)
            m["window_custom"] = ""
        else:
            m["window_select"] = "custom"
            m["window_custom"] = window
    replace_targets = {
        m["id"]: [t for t in models if t["id"] != m["id"] and t["kind"] == m["kind"]]
        for m in models
    }
    return page(request, "ai_config_provider_detail.html", provider=provider,
                models=models, note=note, error=error,
                replace_targets=replace_targets,
                context_tiers=[(tier, _fmt_tokens(tier)) for tier in CONTEXT_WINDOW_TIERS],
                kind_labels=MODEL_KIND_LABELS)


@app.get("/ai-config/providers")
def ai_providers_page(request: Request):
    """全局配置：接口地址 + API Key 的提供商列表，每个点进去维护暴露模型。"""
    return _render_ai_providers(request)


@app.get("/ai-config/providers/{provider_id}")
def ai_provider_detail_page(request: Request, provider_id: int):
    return _render_provider_detail(request, provider_id)


def _provider_form_values(form):
    return (
        (form.get("name") or "").strip()[:40],
        (form.get("base_url") or "").strip().rstrip("/"),
        (form.get("api_key") or "").strip(),
    )


def _validate_provider(name: str, base: str, key: str) -> str:
    if not name:
        return "全局配置名称不能为空"
    if not base:
        return "接口地址（Base URL）不能为空"
    if "://" not in base:
        return "接口地址要带 http:// 或 https://，例如 https://api.deepseek.com/v1"
    if not key:
        return "API Key 不能为空"
    if "://" in key:
        return "API Key 里带 ://，像是把接口地址贴到了 Key 框里，检查一下两个框"
    return ""


@app.post("/ai-config/providers")
async def ai_provider_create(request: Request):
    form = await request.form()
    name, base, key = _provider_form_values(form)
    error = _validate_provider(name, base, key)
    if error:
        return _render_ai_providers(request, error=error)
    ts = now()
    with db() as conn:
        conn.execute(
            "INSERT INTO ai_providers (name, base_url, api_key, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (name, base, key, ts, ts),
        )
    return _render_ai_providers(request, note=f"已新建全局配置「{name}」")


@app.post("/ai-config/providers/{provider_id}/update")
async def ai_provider_update(provider_id: int, request: Request):
    provider = get_provider(provider_id)
    if provider is None:
        return _render_ai_providers(request, error="全局配置不存在")
    form = await request.form()
    name, base, key = _provider_form_values(form)
    return_to = (form.get("return_to") or "").strip()
    error = _validate_provider(name, base, key)
    if error:
        if return_to == "detail":
            return _render_provider_detail(request, provider_id, error=error)
        return _render_ai_providers(request, error=error)
    with db() as conn:
        conn.execute(
            "UPDATE ai_providers SET name = ?, base_url = ?, api_key = ?, updated_at = ? WHERE id = ?",
            (name, base, key, now(), provider_id),
        )
    note = f"已更新全局配置「{name}」"
    if return_to == "detail":
        return _render_provider_detail(request, provider_id, note=note)
    return _render_ai_providers(request, note=note)


@app.post("/ai-config/providers/{provider_id}/delete")
def ai_provider_delete(provider_id: int, request: Request):
    provider = get_provider(provider_id)
    if provider is None:
        return _render_ai_providers(request, error="全局配置不存在")
    with db() as conn:
        ref = conn.execute(
            "SELECT COUNT(*) AS c FROM ai_capability_configs c "
            "JOIN ai_provider_models m ON m.id = c.model_id "
            "WHERE m.provider_id = ?",
            (provider_id,),
        ).fetchone()["c"]
        if ref:
            return _render_ai_providers(
                request,
                error=f"「{provider['name']}」的暴露模型还被 {ref} 处能力配置引用，"
                      "先到对应能力页取消引用再删",
            )
        conn.execute("DELETE FROM ai_providers WHERE id = ?", (provider_id,))
    return _render_ai_providers(request, note=f"已删除全局配置「{provider['name']}」")


@app.post("/ai-config/providers/{provider_id}/test")
def ai_provider_test(provider_id: int):
    """全局配置连通性测试：拉一次 /models，验证地址 / Key / 网络。"""
    provider = get_provider(provider_id)
    if provider is None:
        return {"ok": False, "note": "全局配置不存在", "ms": 0}
    started = time.perf_counter()
    ok, note = check_provider(provider["base_url"], provider["api_key"])
    return {"ok": ok, "note": note, "ms": int((time.perf_counter() - started) * 1000)}


# ---------- 全局配置暴露的模型（白名单） ----------

def _window_form_value(form) -> tuple[int, str]:
    """解析上下文窗口表单（档位或自定义），返回 (tokens, error)。"""
    raw = (form.get("context_window") or "").strip()
    if raw == "custom":
        raw = (form.get("context_window_custom") or "").strip()
        if not raw:
            return 0, "选择了自定义上下文窗口，请填写 token 数"
    if not raw:
        return 200_000, ""
    try:
        value = int(raw)
    except ValueError:
        return 0, "上下文窗口要填整数（tokens）"
    if value <= 0 or value > 10_000_000:
        return 0, "上下文窗口需在 1 ~ 10,000,000（tokens）之间"
    return value, ""


def _exposed_model_form_values(form) -> tuple[str, str, str]:
    return (
        (form.get("model") or "").strip()[:120],
        (form.get("kind") or "chat").strip(),
        (form.get("note") or "").strip()[:120],
    )


def _validate_exposed_model(model: str, kind: str, window_error: str) -> str:
    if not model:
        return "模型名不能为空"
    if kind not in MODEL_KIND_LABELS:
        return "模型用途不合法"
    return window_error


def _model_reference_capabilities(conn, model_id: int) -> list[str]:
    return [row["capability"] for row in conn.execute(
        "SELECT DISTINCT capability FROM ai_capability_configs WHERE model_id = ?",
        (model_id,),
    ).fetchall()]


@app.post("/ai-config/providers/{provider_id}/models")
async def ai_provider_model_create(provider_id: int, request: Request):
    """给全局配置新增一条暴露模型；各能力之后只能从这份白名单里引用。"""
    provider = get_provider(provider_id)
    if provider is None:
        return _render_ai_providers(request, error="全局配置不存在")
    form = await request.form()
    model, kind, note = _exposed_model_form_values(form)
    window, window_error = _window_form_value(form)
    error = _validate_exposed_model(model, kind, window_error)
    if error:
        return _render_provider_detail(request, provider_id, error=error)
    ts = now()
    with db() as conn:
        if conn.execute(
            "SELECT 1 FROM ai_provider_models WHERE provider_id = ? AND model = ?",
            (provider_id, model),
        ).fetchone():
            return _render_provider_detail(
                request, provider_id, error=f"该全局配置已暴露模型「{model}」")
        conn.execute(
            "INSERT INTO ai_provider_models "
            "(provider_id, model, kind, context_window, note, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (provider_id, model, kind, window, note, ts, ts),
        )
    label = MODEL_KIND_LABELS.get(kind, kind)
    return _render_provider_detail(
        request, provider_id,
        note=f"已暴露{label}「{model}」（上下文 {_fmt_tokens(window)}）")


@app.post("/ai-config/providers/{provider_id}/models/{model_id}/update")
async def ai_provider_model_update(provider_id: int, model_id: int, request: Request):
    """修改一条暴露模型。

    能力配置只存 model_id，所以这里改模型名（如 1017 → 1214）或上下文窗口，
    所有引用它的能力立即同步生效，不需要逐个能力去改。
    """
    provider = get_provider(provider_id)
    if provider is None:
        return _render_ai_providers(request, error="全局配置不存在")
    existing = get_exposed_model(model_id)
    if existing is None or existing["provider_id"] != provider_id:
        return _render_provider_detail(request, provider_id, error="暴露模型不存在")
    form = await request.form()
    model, kind, note = _exposed_model_form_values(form)
    window, window_error = _window_form_value(form)
    error = _validate_exposed_model(model, kind, window_error)
    if error:
        return _render_provider_detail(request, provider_id, error=error)
    with db() as conn:
        if conn.execute(
            "SELECT 1 FROM ai_provider_models WHERE provider_id = ? AND model = ? AND id != ?",
            (provider_id, model, model_id),
        ).fetchone():
            return _render_provider_detail(
                request, provider_id, error=f"该全局配置已暴露模型「{model}」")
        refs = _model_reference_capabilities(conn, model_id)
        if kind != existing["kind"] and refs:
            mismatched = []
            for key in refs:
                cap = get_capability(key)
                name = cap["name"] if cap else key
                if capability_model_kind(key) != kind:
                    mismatched.append(name)
            if mismatched:
                return _render_provider_detail(
                    request, provider_id,
                    error=f"「{existing['model']}」还被 {'、'.join(mismatched)} 引用，"
                          "不能修改模型用途；先到对应能力页取消引用")
        conn.execute(
            "UPDATE ai_provider_models "
            "SET model = ?, kind = ?, context_window = ?, note = ?, updated_at = ? "
            "WHERE id = ?",
            (model, kind, window, note, now(), model_id),
        )
    if existing["model"] != model:
        note_text = f"已将「{existing['model']}」替换为「{model}」"
        if refs:
            note_text += f"，{len(refs)} 处能力引用立即生效"
    else:
        note_text = f"已更新暴露模型「{model}」"
        if refs:
            note_text += f"，{len(refs)} 处能力引用立即生效"
    return _render_provider_detail(request, provider_id, note=note_text)


@app.post("/ai-config/providers/{provider_id}/models/{model_id}/replace")
async def ai_provider_model_replace(provider_id: int, model_id: int, request: Request):
    """一键替换：把源暴露模型的全部能力引用改指向当前全局配置里已有的另一个模型。

    与「编辑」不同，这里不新建/改名模型，而是把引用整体迁移到目标模型上：
    - 逐个能力把 model_id 从源改为目标，原有优先级顺序保持不变；
    - 同一能力（同方案）已经引用了目标模型时，源那条自动去重（避免同一模型降级两次）；
    - 迁移完成后移除源暴露模型，列表里只保留目标模型。
    """
    provider = get_provider(provider_id)
    if provider is None:
        return _render_ai_providers(request, error="全局配置不存在")
    source = get_exposed_model(model_id)
    if source is None or source["provider_id"] != provider_id:
        return _render_provider_detail(request, provider_id, error="暴露模型不存在")
    form = await request.form()
    raw_target = (form.get("target_model_id") or "").strip()
    if not raw_target:
        return _render_provider_detail(
            request, provider_id, error="先选择要替换成的目标模型")
    try:
        target_id = int(raw_target)
    except ValueError:
        return _render_provider_detail(
            request, provider_id, error="目标模型参数不合法，请重试")
    if target_id == model_id:
        return _render_provider_detail(
            request, provider_id, error="目标模型不能是当前模型自己")
    target = get_exposed_model(target_id)
    if target is None or target["provider_id"] != provider_id:
        return _render_provider_detail(
            request, provider_id, error="目标模型不存在或不属于当前全局配置，请刷新页面重试")
    if target["kind"] != source["kind"]:
        kind_label = MODEL_KIND_LABELS.get(source["kind"], source["kind"])
        return _render_provider_detail(
            request, provider_id,
            error=f"只能替换为同用途的{kind_label}，「{target['model']}」用途不一致")
    ts = now()
    with db() as conn:
        ref_rows = conn.execute(
            "SELECT id, capability, scheme, sort_order FROM ai_capability_configs "
            "WHERE model_id = ? ORDER BY capability, scheme, sort_order, id",
            (model_id,),
        ).fetchall()
        existing_target = {
            (r["capability"], r["scheme"])
            for r in conn.execute(
                "SELECT capability, scheme FROM ai_capability_configs WHERE model_id = ?",
                (target_id,),
            ).fetchall()
        }
        moved = 0
        deduped = 0
        affected: set[tuple[str, str]] = set()
        for row in ref_rows:
            key = (row["capability"], row["scheme"])
            affected.add(key)
            if key in existing_target:
                # 同一能力同方案已经引用了目标模型：删掉源这条，避免重复降级
                conn.execute("DELETE FROM ai_capability_configs WHERE id = ?", (row["id"],))
                deduped += 1
            else:
                conn.execute(
                    "UPDATE ai_capability_configs SET model_id = ?, updated_at = ? WHERE id = ?",
                    (target_id, ts, row["id"]),
                )
                existing_target.add(key)
                moved += 1
        # 合并后把每个受影响的能力方案优先级重新编号（保持原顺序，不断号）
        for capability, scheme in affected:
            left = conn.execute(
                "SELECT id FROM ai_capability_configs "
                "WHERE capability = ? AND scheme = ? ORDER BY sort_order, id",
                (capability, scheme),
            ).fetchall()
            for order, row in enumerate(left):
                conn.execute(
                    "UPDATE ai_capability_configs SET sort_order = ? WHERE id = ?",
                    (order, row["id"]),
                )
        conn.execute("DELETE FROM ai_provider_models WHERE id = ?", (model_id,))

    total = len(ref_rows)
    if total:
        note_text = (
            f"已将「{source['model']}」的 {total} 处能力引用全部替换为「{target['model']}」"
        )
        if deduped:
            note_text += f"（其中 {moved} 处改指向目标，{deduped} 处因已引用目标模型自动去重）"
        note_text += "，原暴露模型已移除"
    else:
        note_text = f"「{source['model']}」未被能力引用，已从暴露模型移除"
    return _render_provider_detail(request, provider_id, note=note_text)


@app.post("/ai-config/providers/{provider_id}/models/{model_id}/delete")
def ai_provider_model_delete(provider_id: int, model_id: int, request: Request):
    if get_provider(provider_id) is None:
        return _render_ai_providers(request, error="全局配置不存在")
    existing = get_exposed_model(model_id)
    if existing is None or existing["provider_id"] != provider_id:
        return _render_provider_detail(request, provider_id, error="暴露模型不存在")
    with db() as conn:
        refs = _model_reference_capabilities(conn, model_id)
        if refs:
            return _render_provider_detail(
                request, provider_id,
                error=f"「{existing['model']}」还被 {len(refs)} 个能力引用，"
                      "先到对应能力页取消引用再删",
            )
        conn.execute("DELETE FROM ai_provider_models WHERE id = ?", (model_id,))
    return _render_provider_detail(
        request, provider_id, note=f"已删除暴露模型「{existing['model']}」")


@app.post("/ai-config/model-test")
async def ai_model_test(request: Request):
    """模型连通性测试。

    优先按暴露模型 model_id 取地址 / Key / 模型名，按模型用途（对话 / 向量）选接口；
    兼容旧的 provider_id + model 表单参数。向量模型走 /embeddings，对话模型走
    /chat/completions。
    """
    form = await request.form()
    raw_mid = (form.get("model_id") or "").strip()
    capability = (form.get("capability") or "").strip()
    if raw_mid:
        try:
            model_id = int(raw_mid)
        except ValueError:
            return {"ok": False, "note": "模型引用参数不合法", "ms": 0}
        exposed = get_exposed_model(model_id)
        if exposed is None:
            return {"ok": False, "note": "暴露模型不存在", "ms": 0}
        base = (exposed["base_url"] or "").strip().rstrip("/")
        key = (exposed["api_key"] or "").strip()
        model = (exposed["model"] or "").strip()
        embedding = (capability_model_kind(capability) == MODEL_KIND_EMBEDDING
                     if capability else exposed["kind"] == MODEL_KIND_EMBEDDING)
        started = time.perf_counter()
        if embedding:
            ok, note = test_embedding_model(base, key, model)
        else:
            ok, note = test_chat_model(base, key, model)
        return {"ok": ok, "note": note, "ms": int((time.perf_counter() - started) * 1000)}
    raw_id = (form.get("provider_id") or "").strip()
    model = (form.get("model") or "").strip()
    if not raw_id:
        return {"ok": False, "note": "先选择全局配置", "ms": 0}
    try:
        provider_id = int(raw_id)
    except ValueError:
        return {"ok": False, "note": "全局配置参数不合法", "ms": 0}
    provider = get_provider(provider_id)
    if provider is None:
        return {"ok": False, "note": "全局配置不存在", "ms": 0}
    started = time.perf_counter()
    if uses_embeddings(capability):
        ok, note = test_embedding_model(provider["base_url"], provider["api_key"], model)
    else:
        ok, note = test_chat_model(provider["base_url"], provider["api_key"], model)
    return {"ok": ok, "note": note, "ms": int((time.perf_counter() - started) * 1000)}


def _render_tts_config(request: Request, saved_note: str = "", error: str = ""):
    """语音播报配置页：引擎 / 音色 / 语速 / 是否连题干一起念。

    这个能力没有接口地址和 API Key（edge-tts 不需要），所以不走
    ai_config_detail.html 那套「全局配置 + 模型」的表单。
    """
    with db() as conn:
        settings = tts_service.load_settings(conn)
    return page(
        request, "ai_config_tts.html",
        cap=get_capability("tts"),
        settings=settings,
        edge_voice_groups=tts_service.edge_voice_groups(),
        qwen_voice_groups=tts_service.qwen_voice_groups(),
        providers=get_providers(),
        rate_choices=tts_service.RATE_CHOICES,
        engine_labels=tts_service.ENGINE_LABELS,
        current_voice_label=tts_service.voice_label(settings["edge_voice"]),
        cache=tts_service.cache_stats(),
        saved_note=saved_note,
        error=error,
    )


def _render_ai_config_detail(request: Request, capability: str, scheme: str = "",
                             saved_note: str = "", error: str = ""):
    cap = get_capability(capability)
    schemes = get_schemes(capability)
    active_scheme = get_active_scheme(capability)
    selected_scheme = scheme or active_scheme
    scheme_info = get_scheme(capability, selected_scheme)
    if scheme_info is None:
        selected_scheme = get_default_scheme(capability)
        scheme_info = get_scheme(capability, selected_scheme)
    configs = get_capability_configs(capability, selected_scheme)
    model_kind = capability_model_kind(capability)
    exposed_models = _decorate_exposed_models(get_exposed_models(kind=model_kind))
    model_groups = _exposed_model_groups(exposed_models)
    with db() as conn:
        prompts = conn.execute(
            "SELECT id, capability, scheme, role, name, content, is_active, updated_at "
            "FROM ai_prompts WHERE capability = ? AND scheme = ? "
            "ORDER BY role, is_active DESC, id",
            (capability, selected_scheme),
        ).fetchall()
    prompt_groups = []
    for role in get_prompt_roles(capability, selected_scheme):
        items = [p for p in prompts if p["role"] == role["key"]]
        prompt_groups.append({
            "role": role,
            "prompts": items,
            "active_name": next((p["name"] for p in items if p["is_active"]), ""),
        })
    prompt_summary = " · ".join(
        f"{group['role']['name']}：{group['active_name'] or '未配置'}"
        for group in prompt_groups
    )
    # 智能体能力：可用工具按读/写分组，勾选项来自 ai_capability_settings.tools；
    # 轮数上限同表 max_steps，没配过就用代码默认值（MAX_AGENT_STEPS）
    tool_groups: list[dict] = []
    enabled_tools: list[str] = []
    step_settings: dict = {}
    if supports_tools(capability):
        tool_groups = tool_catalog()
        with db() as conn:
            saved_tools = get_enabled_tool_names(conn, capability)
            saved_steps = get_max_steps(conn, capability)
        enabled_tools = list(DEFAULT_TOOL_NAMES) if saved_tools is None else saved_tools
        step_settings = {
            "value": clamp_steps(saved_steps, MAX_AGENT_STEPS),
            "default": MAX_AGENT_STEPS,
            "min": MIN_STEPS,
            "max": MAX_STEPS_LIMIT,
            "configured": saved_steps is not None,
        }
    complete = [
        c for c in configs
        if (c["base_url"] or "").strip() and (c["api_key"] or "").strip()
        and (c["model"] or "").strip()
    ]
    return page(
        request, "ai_config_detail.html",
        cap=cap, configs=configs, model_groups=model_groups,
        model_kind_label=MODEL_KIND_LABELS.get(model_kind, model_kind),
        has_exposed_models=bool(exposed_models),
        schemes=schemes, selected_scheme=selected_scheme,
        scheme_info=scheme_info, active_scheme=active_scheme,
        is_active_scheme=(selected_scheme == active_scheme),
        prompt_groups=prompt_groups, prompt_summary=prompt_summary,
        configured=bool(complete), config_count=len(complete),
        primary_model=complete[0]["model"] if complete else "",
        tool_groups=tool_groups, enabled_tools=enabled_tools,
        tool_total=sum(len(g["tools"]) for g in tool_groups),
        step_settings=step_settings,
        saved_note=saved_note, error=error,
    )


@app.get("/settings")
def legacy_settings_url():
    return RedirectResponse("/ai-config", status_code=307)


@app.get("/ai-config/models")
def ai_config_models(provider_id: int = 0):
    """某全局配置（提供商）的模型列表（GET /models 转发），供配置行异步选择。"""
    provider = get_provider(provider_id) if provider_id else None
    if provider is None:
        return {"ok": False, "models": [], "fp": "", "provider_id": provider_id,
                "note": "未找到该全局配置"}
    base = (provider["base_url"] or "").strip().rstrip("/")
    key = (provider["api_key"] or "").strip()
    if not base or not key:
        return {"ok": False, "models": [], "fp": "", "provider_id": provider_id,
                "note": "该全局配置的接口地址 / API Key 不完整"}
    try:
        infos = list_model_infos(base, key)
        contexts = {m["id"]: m["context_window"] for m in infos if m["context_window"]}
        note = f"已按「{provider['name']}」获取 {len(infos)} 个可用模型"
        if contexts:
            note += f"，其中 {len(contexts)} 个声明了最大上下文"
        else:
            note += "；该提供商未声明模型最大上下文，档位按 1M 估算"
        return {"ok": True, "models": [m["id"] for m in infos], "contexts": contexts,
                "fp": fingerprint(base, key), "provider_id": provider_id, "note": note}
    except AIError as exc:
        return {"ok": False, "models": [], "contexts": {}, "fp": "",
                "provider_id": provider_id, "note": str(exc)}


@app.get("/ai-config/{capability}")
def ai_config_detail_page(request: Request, capability: str):
    cap = get_capability(capability)
    if cap is None:
        return redirect("/ai-config")
    if cap.get("hidden"):
        # 由所属模块自己维护的能力（相似题向量模型）：配置入口在那边
        return redirect(cap.get("owner_url") or "/ai-config")
    if is_tts(capability):
        # 语音播报没有 API 配置/提示词，渲染单独一页
        return _render_tts_config(
            request,
            saved_note=request.query_params.get("note", ""),
            error=request.query_params.get("error", ""),
        )
    return _render_ai_config_detail(
        request, capability, scheme=request.query_params.get("scheme", ""))


@app.post("/ai-config/{capability}/tools")
async def ai_capability_tools_save(capability: str, request: Request):
    """保存智能体的可用工具与轮数上限：全不勾表示这个智能体不查资料。"""
    if get_capability(capability) is None:
        return redirect("/ai-config")
    if not supports_tools(capability):
        return _render_ai_config_detail(request, capability, error="该能力不支持配置工具")
    form = await request.form()
    picked = [name for name in form.getlist("tools") if name in TOOL_NAMES]
    with db() as conn:
        saved = save_agent_settings(conn, capability, picked,
                                    form.get("max_steps"), MAX_AGENT_STEPS)
    note = f"已保存：{len(saved['tools'])} 个工具 · 最多 {saved['max_steps']} 轮"
    if not saved["tools"]:
        note = f"已保存：全部工具关闭（不检索知识库）· 最多 {saved['max_steps']} 轮"
    return _render_ai_config_detail(request, capability, saved_note=note)


@app.post("/ai-config/{capability}/scheme")
def ai_capability_scheme_set(request: Request, capability: str, scheme: str = Form(...)):
    """切换能力当前方案；配置和提示词都按方案独立保存。"""
    if get_capability(capability) is None:
        return redirect("/ai-config")
    if get_scheme(capability, scheme) is None:
        return _render_ai_config_detail(request, capability, error="评审方案不存在")
    set_active_scheme(capability, scheme)
    return redirect(f"/ai-config/{capability}?scheme={scheme}")


MAX_CONFIG_ROWS = 10
CONTEXT_WINDOW_TIERS = (200_000, 500_000, 1_000_000)  # 上下文预算快选档位


@app.post("/ai-config/{capability}/configs")
async def ai_capability_configs_save(capability: str, request: Request):
    """保存该能力某方案的模型引用：只能引用全局配置暴露的模型，按表单顺序写优先级。"""
    cap = get_capability(capability)
    if cap is None:
        return redirect("/ai-config")
    form = await request.form()
    scheme = (form.get("scheme") or "").strip() or get_active_scheme(capability)
    if get_scheme(capability, scheme) is None:
        return _render_ai_config_detail(request, capability, error="评审方案不存在")
    model_ids = form.getlist("model_id")
    expected_kind = capability_model_kind(capability)
    expected_label = MODEL_KIND_LABELS.get(expected_kind, expected_kind)
    rows: list[int] = []
    seen: set[int] = set()
    for idx, raw in enumerate(model_ids):
        raw = (raw or "").strip()
        if not raw:
            continue   # 空行：忽略
        try:
            model_id = int(raw)
        except ValueError:
            return _render_ai_config_detail(
                request, capability, scheme,
                error=f"第 {idx + 1} 条配置的模型引用不合法，请重新选择")
        exposed = get_exposed_model(model_id)
        if exposed is None:
            return _render_ai_config_detail(
                request, capability, scheme,
                error=f"第 {idx + 1} 条配置引用的暴露模型不存在，请重新选择")
        if exposed["kind"] != expected_kind:
            return _render_ai_config_detail(
                request, capability, scheme,
                error=f"第 {idx + 1} 条配置选了「{exposed['model']}」，"
                      f"该能力需要{expected_label}，请到全局配置换一个")
        if model_id in seen:
            return _render_ai_config_detail(
                request, capability, scheme,
                error=f"第 {idx + 1} 条配置重复引用了模型「{exposed['model']}」，请只保留一条")
        seen.add(model_id)
        rows.append(model_id)
        if len(rows) > MAX_CONFIG_ROWS:
            return _render_ai_config_detail(
                request, capability, scheme,
                error=f"最多保存 {MAX_CONFIG_ROWS} 条模型引用")
    ts = now()
    with db() as conn:
        conn.execute(
            "DELETE FROM ai_capability_configs WHERE capability = ? AND scheme = ?",
            (capability, scheme),
        )
        for order, model_id in enumerate(rows):
            conn.execute(
                "INSERT INTO ai_capability_configs "
                "(capability, scheme, model_id, sort_order, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (capability, scheme, model_id, order, ts, ts),
            )
    scheme_info = get_scheme(capability, scheme)
    label = f"「{scheme_info['name']}」" if len(get_schemes(capability)) > 1 and scheme_info else ""
    saved_note = (f"已保存{label} {len(rows)} 条模型引用，按从上到下的顺序依次优先"
                  if rows else f"已清空{label}的模型引用，该方案在重新配置前不可用")
    return _render_ai_config_detail(request, capability, scheme, saved_note=saved_note)


def _prompt_row(conn, capability: str, prompt_id: int):
    return conn.execute(
        "SELECT id, capability, scheme, role, name, content, is_active FROM ai_prompts "
        "WHERE id = ? AND capability = ?",
        (prompt_id, capability),
    ).fetchone()


def _prompt_form_values(form):
    return (
        (form.get("name") or "").strip()[:40],
        (form.get("content") or "").replace("\r\n", "\n").strip(),
    )


def _validate_prompt(name: str, content: str) -> str:
    if not name:
        return "提示词名称不能为空"
    if not content:
        return "提示词内容不能为空"
    if len(content) > 50_000:
        return "提示词超过 5 万字符上限，精简一下再保存"
    return ""


def _prompt_role_from_form(form, capability: str, scheme: str):
    role = (form.get("role") or "").strip() or DEFAULT_PROMPT_ROLE
    return role if get_prompt_role(capability, role, scheme) is not None else None


def _prompt_role_label(capability: str, scheme: str, role: str) -> str:
    info = get_prompt_role(capability, role, scheme)
    name = info["name"] if info else role
    return f"「{name}」" if len(get_prompt_roles(capability, scheme)) > 1 else ""


def _prompt_scheme_from_form(form, capability: str) -> str:
    scheme = (form.get("scheme") or "").strip() or get_active_scheme(capability)
    return scheme if get_scheme(capability, scheme) is not None else ""


@app.post("/ai-config/{capability}/prompts")
async def ai_prompt_create(capability: str, request: Request):
    """在指定方案下新建一份提示词；该角色还没有激活提示词时自动激活。"""
    if get_capability(capability) is None:
        return redirect("/ai-config")
    form = await request.form()
    scheme = _prompt_scheme_from_form(form, capability)
    if not scheme:
        return _render_ai_config_detail(request, capability, error="评审方案不存在")
    role = _prompt_role_from_form(form, capability, scheme)
    if role is None:
        return _render_ai_config_detail(request, capability, scheme, error="提示词角色不存在")
    name, content = _prompt_form_values(form)
    error = _validate_prompt(name, content)
    if error:
        return _render_ai_config_detail(request, capability, scheme, error=error)
    ts = now()
    with db() as conn:
        if conn.execute(
            "SELECT 1 FROM ai_prompts "
            "WHERE capability = ? AND scheme = ? AND role = ? AND name = ?",
            (capability, scheme, role, name),
        ).fetchone():
            return _render_ai_config_detail(
                request, capability, scheme,
                error=f"该方案角色下已存在名为「{name}」的提示词")
        active = conn.execute(
            "SELECT 1 FROM ai_prompts "
            "WHERE capability = ? AND scheme = ? AND role = ? AND is_active = 1",
            (capability, scheme, role),
        ).fetchone()
        conn.execute(
            "INSERT INTO ai_prompts "
            "(capability, scheme, role, name, content, is_active, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (capability, scheme, role, name, content, 0 if active else 1, ts, ts),
        )
    label = _prompt_role_label(capability, scheme, role)
    note = f"已新建{label}提示词「{name}」" + ("" if active else "，并设为当前激活")
    return _render_ai_config_detail(request, capability, scheme, saved_note=note)


@app.post("/ai-config/{capability}/prompts/{prompt_id}/update")
async def ai_prompt_update(capability: str, prompt_id: int, request: Request):
    if get_capability(capability) is None:
        return redirect("/ai-config")
    form = await request.form()
    scheme = _prompt_scheme_from_form(form, capability)
    name, content = _prompt_form_values(form)
    error = _validate_prompt(name, content)
    if error:
        return _render_ai_config_detail(request, capability, scheme, error=error)
    with db() as conn:
        row = _prompt_row(conn, capability, prompt_id)
        if row is None:
            return _render_ai_config_detail(request, capability, scheme, error="提示词不存在")
        scheme = row["scheme"]
        if get_prompt_role(capability, row["role"], scheme) is None:
            return _render_ai_config_detail(
                request, capability, scheme, error="这份提示词属于已停用的旧角色，不能再编辑")
        if conn.execute(
            "SELECT 1 FROM ai_prompts "
            "WHERE capability = ? AND scheme = ? AND role = ? AND name = ? AND id != ?",
            (capability, scheme, row["role"], name, prompt_id),
        ).fetchone():
            return _render_ai_config_detail(
                request, capability, scheme,
                error=f"该方案角色下已存在名为「{name}」的提示词")
        conn.execute(
            "UPDATE ai_prompts SET name = ?, content = ?, updated_at = ? WHERE id = ?",
            (name, content, now(), prompt_id),
        )
    return _render_ai_config_detail(
        request, capability, scheme,
        saved_note=f"已保存提示词「{name}」，下一次调用立即生效")


@app.post("/ai-config/{capability}/prompts/{prompt_id}/activate")
def ai_prompt_activate(capability: str, prompt_id: int, request: Request):
    if get_capability(capability) is None:
        return redirect("/ai-config")
    with db() as conn:
        row = _prompt_row(conn, capability, prompt_id)
        if row is None:
            return _render_ai_config_detail(request, capability, error="提示词不存在")
        scheme = row["scheme"]
        if get_prompt_role(capability, row["role"], scheme) is None:
            return _render_ai_config_detail(
                request, capability, scheme, error="这份提示词属于已停用的旧角色，不能激活")
        conn.execute(
            "UPDATE ai_prompts SET is_active = 0 "
            "WHERE capability = ? AND scheme = ? AND role = ?",
            (capability, scheme, row["role"]),
        )
        conn.execute("UPDATE ai_prompts SET is_active = 1, updated_at = ? WHERE id = ?",
                     (now(), prompt_id))
    return _render_ai_config_detail(
        request, capability, scheme,
        saved_note=f"已激活提示词「{row['name']}」，下一次调用立即生效")


@app.post("/ai-config/{capability}/prompts/{prompt_id}/delete")
def ai_prompt_delete(capability: str, prompt_id: int, request: Request):
    if get_capability(capability) is None:
        return redirect("/ai-config")
    with db() as conn:
        row = _prompt_row(conn, capability, prompt_id)
        if row is None:
            return _render_ai_config_detail(request, capability, error="提示词不存在")
        scheme = row["scheme"]
        if get_prompt_role(capability, row["role"], scheme) is None:
            return _render_ai_config_detail(
                request, capability, scheme, error="这份提示词属于已停用的旧角色，不能删除")
        count = conn.execute(
            "SELECT COUNT(*) AS c FROM ai_prompts "
            "WHERE capability = ? AND scheme = ? AND role = ?",
            (capability, scheme, row["role"]),
        ).fetchone()["c"]
        if count <= 1:
            label = _prompt_role_label(capability, scheme, row["role"]) or "该角色"
            return _render_ai_config_detail(
                request, capability, scheme, error=f"{label}至少保留一份提示词，不能全部删掉")
        conn.execute("DELETE FROM ai_prompts WHERE id = ?", (prompt_id,))
        if row["is_active"]:
            nxt = conn.execute(
                "SELECT id FROM ai_prompts "
                "WHERE capability = ? AND scheme = ? AND role = ? ORDER BY id LIMIT 1",
                (capability, scheme, row["role"]),
            ).fetchone()
            conn.execute("UPDATE ai_prompts SET is_active = 1 WHERE id = ?", (nxt["id"],))
    return _render_ai_config_detail(
        request, capability, scheme, saved_note=f"已删除提示词「{row['name']}」")


# ---------- 相似题索引：配置与维护 ----------

def _similar_redirect(note: str = "", error: str = "") -> RedirectResponse:
    params = {}
    if note:
        params["note"] = note
    if error:
        params["error"] = error
    query = ("?" + urlencode(params)) if params else ""
    return redirect("/similarity" + query)


@app.get("/similarity")
def similarity_page(request: Request, note: str = "", error: str = ""):
    """相似题索引的配置页：覆盖情况 + 向量模型 + 增量维护 + 新建题目时的自动入库策略。"""
    with db() as conn:
        data = similarity_service.stats(conn)
    exposed = _decorate_exposed_models(get_exposed_models(kind=MODEL_KIND_EMBEDDING))
    return page(request, "similarity.html", note=note, error=error,
                model_groups=_exposed_model_groups(exposed),
                model_config=similarity_service.embedding_config(),
                **data)


@app.post("/similarity/model")
def similarity_model_save(model_id: str = Form("")):
    """保存语义召回用的向量模型：只能引用全局配置暴露的向量模型。

    接口地址 / API Key / 模型名 / 上下文窗口都归「AI 配置 · 全局配置」维护，
    这里只记一条 model_id 引用——相似题模块不出现第二处填 Key 或手填模型名的地方。
    """
    raw = (model_id or "").strip()
    if not raw:
        return _similar_redirect(error="先到「AI 配置 · 全局配置」暴露一个向量模型，再来这里引用")
    try:
        mid = int(raw)
    except ValueError:
        return _similar_redirect(error="模型引用参数不合法")
    exposed = get_exposed_model(mid)
    if exposed is None:
        return _similar_redirect(error="所选的暴露模型不存在，请刷新页面重试")
    if exposed["kind"] != MODEL_KIND_EMBEDDING:
        return _similar_redirect(error="所选模型不是向量模型，请选择用途为「向量模型」的条目")
    similarity_service.save_embedding_config(mid)
    return _similar_redirect(
        note=f"向量模型已引用「{exposed['model']}」，点「增量生成语义索引」开始建向量")


def _checked(value: str) -> str:
    """复选框 → "1"/"0"。浏览器勾选才提交值，但显式传 "0"/"false" 也算关，
    不能只判断「有没有值」——字符串 "0" 是真值，会把它当成勾上。"""
    return "1" if (value or "").strip().lower() in ("1", "on", "true", "yes") else "0"


@app.post("/similarity/settings")
def similarity_settings_save(auto_keyword: str = Form(""), auto_vector: str = Form("")):
    """保存「新建题目时是否直接入索引」的两个开关。"""
    with db() as conn:
        similarity_service.set_setting(
            conn, similarity_service.SETTING_AUTO_KEYWORD, _checked(auto_keyword))
        similarity_service.set_setting(
            conn, similarity_service.SETTING_AUTO_VECTOR, _checked(auto_vector))
    return _similar_redirect(note="自动入库策略已保存")


@app.post("/similarity/keywords")
def similarity_rebuild_keywords():
    """增量补关键词索引：只处理没入库 / 题干改过的题，纯本地，不花钱。"""
    with db() as conn:
        result = similarity_service.rebuild_keywords(conn)
    return _similar_redirect(
        note=f"关键词索引已更新 {result['updated']} 题（共 {result['total']} 题）")


@app.post("/similarity/vectors")
def similarity_rebuild_vectors(limit: int = Form(400)):
    """增量生成语义索引：会调用向量模型，按题计费，只在点按钮时发生。"""
    with db() as conn:
        result = similarity_service.index_vectors(conn, limit=max(1, min(limit, 2000)))
    if result.get("busy"):
        return _similar_redirect(
            note="上一轮还在生成中，这次没有重复调用模型；等它跑完再点")
    if result.get("error"):
        return _similar_redirect(error=result["error"])
    if not result.get("updated"):
        return _similar_redirect(note=f"语义索引已经是最新的（模型 {result.get('model', '')}）")
    tail = f"，还有 {result['pending'] - result['updated']} 题待处理" if result["pending"] > result["updated"] else ""
    return _similar_redirect(
        note=f"语义索引已更新 {result['updated']} 题，模型 {result.get('model', '')}{tail}")


# ---------- 题目列表：总览 / 单个分类 ----------

def render_question_list(request: Request, category_id: int = 0,
                         status: str = "", q: str = "", sort: str = ""):
    if status not in STATUS_LABELS:
        status = "normal"  # 默认展示待解决题目
    if sort not in LIST_SORTS:
        sort = ""
    q = q.strip()

    with db() as conn:
        current = None
        if category_id:
            current = get_category(conn, category_id)
            if current is None:
                return redirect("/")

        sql = """
            SELECT q.*, m.name AS category_name, s.name AS set_name, r.score AS score
            FROM questions q JOIN modules m ON m.id = q.module_id
            LEFT JOIN question_sets s ON s.id = q.set_id
            LEFT JOIN reviews r ON r.question_id = q.id
            WHERE 1 = 1
        """
        args: list = []
        if current is not None:
            sql += " AND q.module_id = ?"
            args.append(current["id"])
        if status:
            sql += " AND q.status = ?"
            args.append(status)
        if q:
            sql += " AND q.title LIKE ?"
            args.append(f"%{q}%")
        if sort == "score":
            # 低分排前面（最该补的先看到）。未打分的按 -1 分算、优先级最低：
            # 若直接拿 -1 参与升序，它们会霸占列表最前面（-1 < 0），反而成了最高优先级，
            # 所以先按「有没有分」分组，让已打分的整体在前，未打分的统一落到最后。
            sql += (" ORDER BY (r.score IS NULL) ASC, COALESCE(r.score, -1) ASC,"
                    " q.updated_at DESC, q.id DESC")
        else:
            sql += " ORDER BY q.updated_at DESC, q.id DESC"

        counts = {r[0]: r[1] for r in conn.execute(
            "SELECT status, COUNT(*) FROM questions"
            + (" WHERE module_id = ?" if current is not None else "")
            + " GROUP BY status",
            ((current["id"],) if current is not None else ()),
        )}
        questions = conn.execute(sql, args).fetchall()
        trash = trash_service.state(conn)

    base = f"/categories/{current['id']}" if current is not None else "/overview"
    tab_urls = {key: build_url(base, key, q, sort=sort) for key in STATUS_LABELS}
    back = build_url(base, status, q, sort=sort)
    # 列表里的题目链接带上来源与精确返回地址，详情页的面包屑/返回据此只走一条链
    q_suffix = "?" + urlencode(
        {"from": "category", "back": back} if current is not None else {"back": back}
    )

    return page(
        request, "question_list.html",
        questions=questions, current=current, counts=counts,
        total=sum(counts.values()), status=status, q=q, sort=sort,
        sort_labels=LIST_SORTS,
        tab_urls=tab_urls, base=base, back=back, q_suffix=q_suffix,
        trash=trash,
    )


@app.get("/overview")
def overview(request: Request, category: int = 0, status: str = "", q: str = "",
             sort: str = ""):
    # 总览页的 category 只是筛选条件，不改变页面结构
    if category:
        return RedirectResponse(
            build_url(f"/categories/{category}", status, q.strip(), sort=sort),
            status_code=307,
        )
    return render_question_list(request, 0, status, q, sort)


@app.get("/categories/{category_id}")
def category_page(request: Request, category_id: int, status: str = "", q: str = "",
                  sort: str = ""):
    return render_question_list(request, category_id, status, q, sort)


# ---------- 浏览历史：打开题目详情就记一条，一题一条、按时间倒序 ----------

@app.get("/history")
def question_history(request: Request):
    with db() as conn:
        views = list_recent_views(conn)
    return page(request, "question_history.html", views=views)


@app.post("/history/clear")
def question_history_clear():
    with db() as conn:
        clear_views(conn)
    return redirect("/history")


# ---------- 清单：导入时填的标题，一批题目挂在一个标题下 ----------

def _save_list_source_image(raw: bytes, ext: str, original_name: str) -> dict | None:
    """保存清单来源图片（按内容 hash 命名，重复上传只存一份）。"""
    ext = (ext or "").lower()
    if ext not in IMAGE_EXTS:
        return None
    filename = hashlib.sha1(raw).hexdigest() + ext
    dest_dir = LIST_SOURCE_FILES_DIR
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        path = dest_dir / filename
        if not path.exists():
            path.write_bytes(raw)
    except OSError:
        log.warning("保存清单来源图片失败：%s", filename, exc_info=True)
        return None
    name = Path(original_name or "").name.strip() or filename
    return {"filename": filename, "name": name[:200]}


def _build_ai_import_source(url: str, text: str, images: list[dict]) -> dict:
    """按本次 AI 导入实际给的输入生成清单来源（单项即对应类型，多项为混合导入）。"""
    url = (url or "").strip()
    text = text or ""
    parts = int(bool(url)) + int(bool(text)) + int(bool(images))
    if parts > 1:
        typ = "mixed"
    elif url:
        typ = "link"
    elif images:
        typ = "image"
    elif text:
        typ = "text"
    else:
        typ = "manual"
    return normalize_list_source({"type": typ, "url": url, "text": text, "images": images})


def _source_from_form(form) -> dict | None:
    """批量创建页回传的来源隐藏域；手动创建页没有这些字段，返回 None（按手动导入）。"""
    typ = (form.get("source_type") or "").strip().lower()
    if typ not in ("manual", "link", "image", "text", "mixed"):
        return None
    src = normalize_list_source({
        "type": typ,
        "url": form.get("source_url") or "",
        "text": form.get("source_text") or "",
        "images": form.get("source_images") or "[]",
    })
    # 图片只认确实落在来源目录里的文件，避免脏路径进入清单
    if src["images"]:
        kept = [im for im in src["images"]
                if (LIST_SOURCE_FILES_DIR / im["filename"]).is_file()]
        if len(kept) != len(src["images"]):
            src = normalize_list_source({
                "type": src["type"], "url": src["url"], "text": src["text"], "images": kept,
            })
    return src


@app.get("/list-sources/{filename}")
def list_source_file(filename: str):
    """清单来源图片：只允许来源目录下的 hash 文件名，禁止路径穿越。"""
    if not re.fullmatch(r"[0-9a-f]{40}\.(png|jpg|jpeg|webp)", filename):
        raise HTTPException(status_code=404, detail="来源图片不存在")
    path = LIST_SOURCE_FILES_DIR / filename
    if not path.is_file():
        raise HTTPException(status_code=404, detail="来源图片不存在")
    return FileResponse(path, media_type=IMAGE_EXTS.get(path.suffix.lower(), "application/octet-stream"),
                        headers={"Cache-Control": "private, max-age=86400"})


@app.get("/lists")
def set_list_page(request: Request):
    """题目清单列表：每行一个清单标题，点进去看清单下的所有题目。"""
    with db() as conn:
        rows = conn.execute(
            """
            SELECT s.*, COUNT(q.id) AS total,
                   SUM(CASE WHEN q.status = 'mastered' THEN 1 ELSE 0 END) AS mastered,
                   SUM(CASE WHEN q.status = 'wrong' THEN 1 ELSE 0 END) AS wrong
            FROM question_sets s
            LEFT JOIN questions q ON q.set_id = s.id
            GROUP BY s.id
            ORDER BY s.updated_at DESC, s.id DESC
            """
        ).fetchall()
        free_count = conn.execute(
            "SELECT COUNT(*) AS c FROM questions WHERE set_id IS NULL"
        ).fetchone()["c"]
    sets = []
    for row in rows:
        item = dict(row)
        item["source"] = list_source_view(row)
        sets.append(item)
    return page(request, "set_list.html", sets=sets, free_count=free_count)


@app.get("/lists/{set_id}")
def set_detail_page(request: Request, set_id: int, status: str = ""):
    """单个清单：展示清单下的所有题目（可跨分类），按导入顺序排列；可按状态筛选。

    与分类页同一约定：状态无效/缺省时默认展示待解决，没有「全部」视图。
    """
    if status not in STATUS_LABELS:
        status = "normal"
    with db() as conn:
        current_row = conn.execute(
            "SELECT * FROM question_sets WHERE id = ?", (set_id,)
        ).fetchone()
        if current_row is None:
            return redirect("/lists")
        current = dict(current_row)
        current["source"] = list_source_view(current_row)
        questions = conn.execute(
            """
            SELECT q.*, m.name AS category_name
            FROM questions q JOIN modules m ON m.id = q.module_id
            WHERE q.set_id = ? AND q.status = ?
            ORDER BY q.id
            """,
            (set_id, status),
        ).fetchall()
        # 计数始终是整个清单的口径，筛选后 tab 上仍能看到各状态的真实数量
        counts = {r[0]: r[1] for r in conn.execute(
            "SELECT status, COUNT(*) FROM questions WHERE set_id = ? GROUP BY status",
            (set_id,),
        )}
        trash = trash_service.state(conn)
    back = build_url(f"/lists/{set_id}", status)
    base = f"/lists/{set_id}"
    tab_urls = {key: build_url(base, key) for key in STATUS_LABELS}
    # 从清单进详情：面包屑走「题库/清单/题目」，返回回到当前筛选下的清单页
    q_suffix = "?" + urlencode({"from": "list", "back": back})
    return page(request, "set_detail.html", current=current, questions=questions,
                counts=counts, total=sum(counts.values()), status=status,
                tab_urls=tab_urls, back=back, q_suffix=q_suffix, trash=trash)


@app.post("/lists/{set_id}/delete")
def set_delete(set_id: int, cascade: str = Form("")):
    """删除清单。默认只解除关联（FK ON DELETE SET NULL），题目保留；
    勾选级联时清单下的题目逐道删除——先进垃圾箱，垃圾箱满了的直接彻底删除。"""
    with db() as conn:
        if conn.execute("SELECT id FROM question_sets WHERE id = ?", (set_id,)).fetchone() is None:
            return redirect("/lists")
        trashed = permanent = 0
        if cascade:
            ids = [r["id"] for r in conn.execute(
                "SELECT id FROM questions WHERE set_id = ? ORDER BY id", (set_id,))]
            for question_id in ids:
                result = trash_service.move_question(conn, question_id)
                if result.get("trashed"):
                    trashed += 1
                elif result.get("ok"):
                    permanent += 1
        conn.execute("DELETE FROM question_sets WHERE id = ?", (set_id,))
    if not cascade:
        return redirect("/lists")
    note = f"已删除清单，{trashed} 道题放进垃圾箱"
    if permanent:
        note += f"，{permanent} 道题因垃圾箱已满直接彻底删除"
    return redirect(with_params("/lists", note=note))


# ---------- 知识总结：标题 + Markdown 正文，复用题库分类 ----------

@app.get("/summaries")
def summary_home(request: Request):
    with db() as conn:
        categories = load_summary_categories(conn)
        total = conn.execute(
            "SELECT COUNT(*) AS c FROM knowledge_summaries"
        ).fetchone()["c"]
        pending_batches = list_pending_batches(conn, limit=5)
        pending_count = count_pending_batches(conn)
        qa_state = _summary_ask_page_state(conn, get_scope_ask_session(conn, "global"))
    return page(request, "summary_home.html", categories=categories, total=total,
                pending_batches=pending_batches, pending_count=pending_count,
                qa_scope="global",
                qa_send_url="/summaries/ask/send",
                qa_stop_url="/summaries/ask/stop",
                qa_sessions_url="/summaries/ask/sessions",
                qa_delete_url="/summaries/ask/sessions/current/delete",
                qa_scope_name="全部知识总结",
                qa_delete_title="删除当前会话（全部知识总结范围，同时删除该会话的全部聊天记录）",
                qa_delete_confirm="删除当前会话？该会话的全部聊天记录将永久删除，不可恢复。",
                qa_history_delete_confirm="删除这条历史会话？该会话的全部聊天记录将永久删除，不可恢复。",
                qa_input_placeholder="就全部知识总结提问，如「哪些主题最近更新了？」",
                qa_empty_text="还没有对话。可以直接提问，也可以从这些开始：",
                qa_empty_chips=["用三句话概括全部知识总结覆盖了哪些主题",
                                "哪些主题的总结最多、最值得优先复习？",
                                "把最近更新的几篇总结串起来讲讲"],
                qa_has_content=total > 0,
                **qa_state)


@app.get("/summaries/categories/{category_id}")
def summary_category_page(request: Request, category_id: int, q: str = ""):
    with db() as conn:
        current = get_category(conn, category_id)
        if current is None:
            return redirect("/summaries")
        summaries = list_summaries(conn, category_id, q)
        trash = trash_service.state(conn)
        category_total = conn.execute(
            "SELECT COUNT(*) AS c FROM knowledge_summaries WHERE module_id = ?",
            (category_id,),
        ).fetchone()["c"]
        qa_state = _summary_ask_page_state(
            conn, get_scope_ask_session(conn, "category", category_id))
    return page(request, "summary_list.html", current=current,
                summaries=summaries, q=q.strip(), trash=trash,
                category_total=category_total,
                qa_scope="category",
                qa_send_url=f"/summaries/categories/{category_id}/ask/send",
                qa_stop_url=f"/summaries/categories/{category_id}/ask/stop",
                qa_sessions_url=f"/summaries/categories/{category_id}/ask/sessions",
                qa_delete_url=f"/summaries/categories/{category_id}/ask/sessions/current/delete",
                qa_scope_name=current["name"],
                qa_delete_title="删除当前会话（这个分类范围，同时删除该会话的全部聊天记录）",
                qa_delete_confirm="删除当前会话？该会话的全部聊天记录将永久删除，不可恢复。",
                qa_history_delete_confirm="删除这条历史会话？该会话的全部聊天记录将永久删除，不可恢复。",
                qa_input_placeholder="就这个分类下的总结提问，如「这个分类有哪些高频考点？」",
                qa_empty_text="还没有对话。可以直接提问，也可以从这些开始：",
                qa_empty_chips=["用三句话概括这个分类的核心内容",
                                "这个分类下有哪些高频考点？",
                                "这个分类里的总结有哪些容易混淆的地方？"],
                qa_has_content=category_total > 0,
                **qa_state)


# ---------- 知识总结浏览历史：打开总结详情就记一条，一篇一条、按时间倒序 ----------

@app.get("/summaries/history")
def summary_history(request: Request):
    with db() as conn:
        views = list_recent_summary_views(conn)
    return page(request, "summary_history.html", views=views)


@app.post("/summaries/history/clear")
def summary_history_clear():
    with db() as conn:
        clear_summary_views(conn)
    return redirect("/summaries/history")


@app.get("/summaries/chunks")
def summary_chunks_page(request: Request, q: str = "", category: int = 0,
                        status: str = "", page_number: int = Query(1, alias="page")):
    """分块管理：总览全部知识总结使用的分块策略、分块结果与召回支持信息。

    与单篇弹窗、题目召回共用 summary_rag.parse_units / split_rule，不另存一份切块结果。
    支持标题/分类搜索、按知识库分类与分块状态筛选，以及每页 10 条分页。
    """
    keyword = (q or "").strip()
    keyword_lower = keyword.lower()
    page_size = 10
    with db() as conn:
        rows = conn.execute(
            "SELECT s.id, s.title, s.content, s.updated_at, s.module_id, "
            "m.name AS category_name "
            "FROM knowledge_summaries s LEFT JOIN modules m ON m.id = s.module_id "
            "ORDER BY s.updated_at DESC, s.id DESC"
        ).fetchall()
        categories = load_summary_categories(conn)
    valid_category_ids = {c["id"] for c in categories}
    category_id = category if category in valid_category_ids else 0
    status_filter = status if status in ("chunked", "unchunked") else ""

    # 全量计算一次：统计卡片看全库，表格按条件筛选后再分页
    all_items = []
    for row in rows:
        category_name = row["category_name"] or "未分类"
        content = row["content"] or ""
        units = summary_rag.parse_units(content)
        rule = summary_rag.split_rule(content)
        chunk_chars = sum(len(unit["content"]) for unit in units)
        chunk_count = len(units)
        all_items.append({
            "id": row["id"],
            "module_id": row["module_id"],
            "title": row["title"],
            "category_name": category_name,
            "updated_at": row["updated_at"] or "",
            "rule": rule,
            "chunked": chunk_count > 0,
            "chunk_count": chunk_count,
            "content_chars": len(content),
            "chunk_chars": chunk_chars,
            "lost_chars": max(0, len(content) - chunk_chars),
        })

    total_docs = len(all_items)
    chunked_docs = sum(1 for item in all_items if item["chunked"])
    unchunked_docs = total_docs - chunked_docs
    total_chunks = sum(item["chunk_count"] for item in all_items)
    h3_docs = sum(
        1 for item in all_items
        if item["chunked"] and item["rule"]["mode"] == "heading"
        and item["rule"]["level"] == 3
    )
    h2_docs = sum(
        1 for item in all_items
        if item["chunked"] and item["rule"]["mode"] == "heading"
        and item["rule"]["level"] == 2
    )
    paragraph_docs = sum(
        1 for item in all_items
        if item["chunked"] and item["rule"]["mode"] == "paragraph"
    )

    filtered = []
    for item in all_items:
        if keyword_lower and (
            keyword_lower not in (item["title"] or "").lower()
            and keyword_lower not in item["category_name"].lower()
        ):
            continue
        if category_id and item["module_id"] != category_id:
            continue
        if status_filter == "chunked" and not item["chunked"]:
            continue
        if status_filter == "unchunked" and item["chunked"]:
            continue
        filtered.append(item)

    total_filtered = len(filtered)
    filtered_chunked = sum(1 for item in filtered if item["chunked"])
    filtered_unchunked = total_filtered - filtered_chunked
    total_pages = max(1, (total_filtered + page_size - 1) // page_size)
    current_page = max(1, min(page_number, total_pages))
    start = (current_page - 1) * page_size
    page_items = filtered[start:start + page_size]

    def chunk_page_url(target_page: int) -> str:
        params = []
        if keyword:
            params.append(("q", keyword))
        if category_id:
            params.append(("category", category_id))
        if status_filter:
            params.append(("status", status_filter))
        if target_page > 1:
            params.append(("page", target_page))
        return "/summaries/chunks" + ("?" + urlencode(params) if params else "")

    if total_pages <= 9:
        page_numbers = list(range(1, total_pages + 1))
    else:
        page_numbers = sorted({
            n for n in (1, total_pages, current_page - 1, current_page, current_page + 1)
            if 1 <= n <= total_pages
        })
    page_links = []
    previous_number = 0
    for number in page_numbers:
        if previous_number and number - previous_number > 1:
            page_links.append({"gap": True})
        page_links.append({
            "n": number,
            "url": chunk_page_url(number),
            "current": number == current_page,
        })
        previous_number = number

    return page(
        request,
        "summary_chunks.html",
        items=page_items,
        q=keyword,
        category_id=category_id,
        status_filter=status_filter,
        categories=categories,
        has_filters=bool(keyword or category_id or status_filter),
        total_docs=total_docs,
        chunked_docs=chunked_docs,
        unchunked_docs=unchunked_docs,
        total_chunks=total_chunks,
        total_content_chars=sum(item["content_chars"] for item in all_items),
        total_chunk_chars=sum(item["chunk_chars"] for item in all_items),
        total_lost_chars=sum(item["lost_chars"] for item in all_items),
        h3_docs=h3_docs,
        h2_docs=h2_docs,
        paragraph_docs=paragraph_docs,
        heading_docs=h3_docs + h2_docs,
        total_filtered=total_filtered,
        filtered_chunked=filtered_chunked,
        filtered_unchunked=filtered_unchunked,
        page_size=page_size,
        current_page=current_page,
        total_pages=total_pages,
        pagination_start=start + 1 if total_filtered else 0,
        pagination_end=min(start + page_size, total_filtered),
        page_links=page_links,
        prev_url=chunk_page_url(current_page - 1) if current_page > 1 else "",
        next_url=chunk_page_url(current_page + 1) if current_page < total_pages else "",
        recall_strategies=summary_rag.RETRIEVAL_STRATEGIES,
        recall_short_labels=[
            {"vector": "向量", "keyword": "BM25", "hybrid": "混合"}.get(key, label)
            for key, label in summary_rag.RETRIEVAL_STRATEGIES
        ],
        default_recall_label=summary_rag.MODE_LABELS.get(
            summary_rag.DEFAULT_RETRIEVAL_MODE, summary_rag.DEFAULT_RETRIEVAL_MODE),
        default_qa_label=summary_rag.MODE_LABELS.get(
            summary_rag.DEFAULT_QA_MODE, summary_rag.DEFAULT_QA_MODE),
    )


@app.get("/summaries/search")
def summary_search_page(request: Request, q: str = "", mode: str = "",
                        top_k: str = "", category: int = 0,
                        summary: int = 0):
    """知识检索：从「AI 问答」里拆出来的独立题目检索模块（不调用大模型）。

    按题目级切块在全部知识总结、指定分类或单篇知识总结里召回题目与对应回答，
    支持 BM25 关键词、本地 bge-m3 向量与 RRF 混合召回；结果直接展示在页面上，
    不写入任何问答会话。传 summary 时只检索这一篇（从知识总结详情页进入）。
    """
    query = (q or "").strip()[:500]
    valid_modes = {key for key, _ in summary_rag.RETRIEVAL_STRATEGIES}
    mode_key = mode if mode in valid_modes else summary_rag.DEFAULT_RETRIEVAL_MODE
    raw_top_k = (top_k or "").strip()
    top_k_value = (int(raw_top_k) if raw_top_k.isdigit()
                   and int(raw_top_k) in summary_rag.TOP_K_CHOICES
                   else summary_rag.DEFAULT_TOP_K)
    with db() as conn:
        categories = load_summary_categories(conn)
        valid_category_ids = {c["id"] for c in categories}
        # 单篇范围优先于分类：从文章详情页进来时只在这篇总结里检索
        single = get_summary(conn, summary) if summary else None
        summary_id = single["id"] if single is not None else 0
        summary_title = single["title"] if single is not None else ""
        category_id = (category if not summary_id
                       and category in valid_category_ids else 0)
        category_name = next(
            (c["name"] for c in categories if c["id"] == category_id), "")
        error = ""
        results = []
        scope_label = ""
        units_total = 0
        searched = bool(query)
        if searched:
            if summary_id:
                scope, scope_error = _load_summary_scope(
                    conn, SCOPE_SUMMARY, summary_id)
                scope_type = SCOPE_SUMMARY
            elif category_id:
                scope, scope_error = _load_summary_scope(
                    conn, SCOPE_CATEGORY, category_id)
                scope_type = SCOPE_CATEGORY
            else:
                scope, scope_error = _load_summary_scope(conn, SCOPE_GLOBAL, 0)
                scope_type = SCOPE_GLOBAL
            if scope is None:
                error = scope_error
            elif not scope["summaries"]:
                if scope_type == SCOPE_CATEGORY:
                    error = "这个分类下还没有知识总结"
                elif scope_type == SCOPE_SUMMARY:
                    error = "这篇知识总结不存在"
                else:
                    error = "还没有知识总结"
                scope_label = scope["scope_label"]
            else:
                scope_label = scope["scope_label"]
                try:
                    if scope_type == SCOPE_SUMMARY:
                        # 单篇用 retrieve_top 按篇走缓存，并补上来源三元组与分类/全局一致
                        summary_row = scope["summaries"][0]
                        results = summary_rag.retrieve_top(
                            summary_row["id"], summary_row["content"], query,
                            mode_key, top_k_value)
                        for item in results:
                            item["summary_id"] = summary_row["id"]
                            item["summary_title"] = summary_row["title"]
                            item["category_name"] = (
                                summary_row.get("category_name") or "")
                    else:
                        results = summary_rag.retrieve_scope(
                            scope["summaries"], query, mode_key, top_k_value,
                            scope_type=scope_type,
                        )
                    units_total = results[0].get("units_total", 0) if results else 0
                except summary_rag.RagError as exc:
                    error = str(exc)
    if summary_id:
        back_url = f"/summaries/{summary_id}"
    elif category_id:
        back_url = f"/summaries/categories/{category_id}"
    else:
        back_url = "/summaries"
    return page(
        request, "summary_search.html",
        q=query,
        mode=mode_key,
        mode_label=summary_rag.MODE_LABELS.get(mode_key, mode_key),
        top_k=top_k_value,
        categories=categories,
        category_id=category_id,
        category_name=category_name,
        summary_id=summary_id,
        summary_title=summary_title,
        back_url=back_url,
        modes=summary_rag.RETRIEVAL_STRATEGIES,
        top_k_choices=summary_rag.TOP_K_CHOICES,
        results=results,
        error=error,
        searched=searched,
        scope_label=scope_label,
        units_total=units_total,
    )


@app.get("/summaries/new")
def summary_new_page(request: Request, category: int = 0):
    with db() as conn:
        categories = load_categories(conn)
        current = get_category(conn, category) if category else None
    back = f"/summaries/categories/{category}" if current else "/summaries"
    return page(request, "summary_form.html", categories=categories, summary=None,
                selected_category=category if current else 0, error="",
                title="", content="", back=back)


@app.post("/summaries")
def summary_create(category_id: int = Form(...), title: str = Form(""),
                   content: str = Form(""), back: str = Form("")):
    back = safe_back(back, "/summaries")
    with db() as conn:
        try:
            summary_id = create_summary(conn, category_id, title, content, source="web")
        except SummaryError as exc:
            categories = load_categories(conn)
            return page(request, "summary_form.html", categories=categories, summary=None,
                        selected_category=category_id, error=str(exc),
                        title=title, content=content, back=back)
    return redirect(f"/summaries/{summary_id}?created=1")


@app.get("/summaries/crawl")
def summary_crawl_page(request: Request, category: int = 0, back: str = ""):
    with db() as conn:
        categories = load_categories(conn)
    valid_ids = {c["id"] for c in categories}
    selected = category if category in valid_ids else 0
    default_back = f"/summaries/categories/{selected}" if selected else "/summaries"
    back_url = safe_back(back, default_back)
    return page(request, "summary_crawl.html", categories=categories,
                selected_category=selected, error="", url="", back=back_url)


@app.post("/summaries/crawl")
async def summary_crawl(request: Request):
    """内容爬取：只接收文章链接，按原文结构转成知识总结初稿，预览确认后保存。"""
    form = await request.form()
    url = (form.get("url") or "").strip()
    raw_category = (form.get("category_id") or "").strip()
    back = safe_back(form.get("back") or "", "/summaries")

    with db() as conn:
        categories = load_categories(conn)
    valid_ids = {c["id"] for c in categories}
    try:
        selected_category = int(raw_category) if raw_category else 0
    except (TypeError, ValueError):
        selected_category = 0
    if selected_category not in valid_ids:
        selected_category = 0

    def render_crawl(error: str):
        return page(request, "summary_crawl.html", categories=categories,
                    selected_category=selected_category, error=error,
                    url=url, back=back)

    if not categories:
        return render_crawl("还没有分类，请先回知识总结首页新建一个分类")
    if not url:
        return render_crawl("请填写要爬取的文章链接")
    if not selected_category:
        return render_crawl("请选择归档分类")

    try:
        built = await run_in_threadpool(crawl_summary, url)
    except AIError as exc:
        return render_crawl(str(exc))

    return page(request, "summary_crawl_draft.html", categories=categories,
                selected_category=selected_category, title=built["title"],
                content=built["content"], warning=built.get("warning") or "",
                error="", back=back,
                crawl_url="/summaries/crawl?" + urlencode({"back": back}))


@app.post("/summaries/crawl/save")
def summary_crawl_save(request: Request, category_id: int = Form(...),
                       title: str = Form(""), content: str = Form(""),
                       back: str = Form("")):
    back = safe_back(back, "/summaries")
    with db() as conn:
        categories = load_categories(conn)
        try:
            summary_id = create_summary(conn, category_id, title, content, source="crawl")
        except SummaryError as exc:
            valid_ids = {c["id"] for c in categories}
            selected = category_id if category_id in valid_ids else (
                categories[0]["id"] if categories else 0)
            return page(request, "summary_crawl_draft.html", categories=categories,
                        selected_category=selected, title=title, content=content,
                        warning="", error=str(exc), back=back,
                        crawl_url="/summaries/crawl?" + urlencode({"back": back}))
    return redirect(f"/summaries/{summary_id}?created=1")


class SummaryAnnotationIn(BaseModel):
    start_offset: int = 0
    end_offset: int = 0
    quote: str = ""
    note: str = ""


class SummaryAnnotationUpdateIn(BaseModel):
    note: str = ""


class SummarySegmentIn(BaseModel):
    start_offset: int = 0
    end_offset: int = 0
    quote: str = ""


@app.get("/summaries/{summary_id}")
def summary_detail_page(request: Request, summary_id: int, back: str = ""):
    with db() as conn:
        summary = get_summary(conn, summary_id)
        if summary is None:
            return redirect("/summaries")
        # 打开详情就记一条浏览历史：一篇只留一条，重复访问只刷新时间
        record_summary_view(conn, summary_id)
        # 「AI 问答」按需建会话：没问过就没有记录，页面照常能读
        qa_state = _summary_ask_page_state(
            conn, get_summary_ask_session(conn, summary_id))
        annotations = [dict(row) for row in list_summary_annotations(conn, summary_id)]
        segments = [dict(row) for row in segment_service.list_summary_segments(conn, summary_id)]
        trash = trash_service.state(conn)
        # 「上一个 / 下一个」按列表页顺序取同分类的相邻两篇，没有就不显示按钮
        nxt = next_summary(conn, summary_id, summary["module_id"])
        prv = prev_summary(conn, summary_id, summary["module_id"])
        summary_html, toc = render_md_with_toc(summary["content"])
    # 从浏览历史进来时带 ?back=/summaries/history，「返回」和上/下一篇都回到历史列表
    explicit_back = safe_back(back, "")
    back_url = explicit_back or f"/summaries/categories/{summary['module_id']}"
    back_query = f"?{urlencode({'back': explicit_back})}" if explicit_back else ""
    return page(request, "summary_detail.html", summary=summary,
                summary_html=summary_html, toc=toc,
                trash=trash,
                next_summary=nxt, prev_summary=prv,
                back_url=back_url, back_query=back_query,
                qa_scope="summary",
                qa_send_url=f"/summaries/{summary_id}/ask/send",
                qa_stop_url=f"/summaries/{summary_id}/ask/stop",
                qa_sessions_url=f"/summaries/{summary_id}/ask/sessions",
                qa_delete_url=f"/summaries/{summary_id}/ask/sessions/current/delete",
                qa_scope_name=summary["title"],
                qa_delete_title="删除当前会话（这篇总结范围，同时删除该会话的全部聊天记录）",
                qa_delete_confirm="删除当前会话？该会话的全部聊天记录将永久删除，不可恢复。",
                qa_history_delete_confirm="删除这条历史会话？该会话的全部聊天记录将永久删除，不可恢复。",
                qa_input_placeholder="就这篇内容提问，如「为什么这里要做存算分离？」",
                qa_empty_text="还没有对话。可以直接提问，也可以从这些开始：",
                qa_empty_chips=["用三句话概括这篇的核心结论",
                                "文中的关键设计权衡是什么？",
                                "有哪些容易踩坑的地方？"],
                qa_has_content=True,
                annotations=annotations,
                segments=segments,
                **qa_state)


@app.get("/summaries/{summary_id}/annotations")
def summary_annotations_list(summary_id: int):
    with db() as conn:
        if get_summary(conn, summary_id) is None:
            return JSONResponse({"ok": False, "error": "知识总结不存在"}, status_code=404)
        rows = [dict(row) for row in list_summary_annotations(conn, summary_id)]
    return {"ok": True, "annotations": rows}


@app.post("/summaries/{summary_id}/annotations")
def summary_annotation_create(summary_id: int, body: SummaryAnnotationIn):
    with db() as conn:
        if get_summary(conn, summary_id) is None:
            return JSONResponse({"ok": False, "error": "知识总结不存在"}, status_code=404)
        try:
            annotation = create_summary_annotation(
                conn, summary_id, body.start_offset, body.end_offset,
                body.quote, body.note)
        except SummaryError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return {"ok": True, "annotation": annotation}


@app.post("/summaries/{summary_id}/annotations/{annotation_id}/update")
def summary_annotation_update(summary_id: int, annotation_id: int,
                              body: SummaryAnnotationUpdateIn):
    with db() as conn:
        if get_summary(conn, summary_id) is None:
            return JSONResponse({"ok": False, "error": "知识总结不存在"}, status_code=404)
        try:
            annotation = update_summary_annotation(
                conn, summary_id, annotation_id, body.note)
        except SummaryError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        if annotation is None:
            return JSONResponse({"ok": False, "error": "批注不存在"}, status_code=404)
    return {"ok": True, "annotation": annotation}


@app.post("/summaries/{summary_id}/annotations/{annotation_id}/delete")
def summary_annotation_delete(summary_id: int, annotation_id: int):
    with db() as conn:
        if get_summary(conn, summary_id) is None:
            return JSONResponse({"ok": False, "error": "知识总结不存在"}, status_code=404)
        if not delete_summary_annotation(conn, summary_id, annotation_id):
            return JSONResponse({"ok": False, "error": "批注不存在"}, status_code=404)
    return {"ok": True}


@app.get("/summaries/{summary_id}/segments")
def summary_segments_list(summary_id: int):
    with db() as conn:
        if get_summary(conn, summary_id) is None:
            return JSONResponse({"ok": False, "error": "知识总结不存在"}, status_code=404)
        rows = [dict(row) for row in segment_service.list_summary_segments(conn, summary_id)]
    return {"ok": True, "segments": rows}


@app.post("/summaries/{summary_id}/segments")
def summary_segment_create(summary_id: int, body: SummarySegmentIn):
    with db() as conn:
        if get_summary(conn, summary_id) is None:
            return JSONResponse({"ok": False, "error": "知识总结不存在"}, status_code=404)
        try:
            segment, existed = segment_service.create_summary_segment(
                conn, summary_id, body.start_offset, body.end_offset, body.quote)
        except segment_service.SegmentError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return {"ok": True, "segment": segment, "existed": existed}


@app.post("/summaries/{summary_id}/segments/{segment_id}/delete")
def summary_segment_delete(summary_id: int, segment_id: int):
    with db() as conn:
        if get_summary(conn, summary_id) is None:
            return JSONResponse({"ok": False, "error": "知识总结不存在"}, status_code=404)
        if not segment_service.delete_summary_segment(conn, summary_id, segment_id):
            return JSONResponse({"ok": False, "error": "段落分割不存在"}, status_code=404)
    return {"ok": True}


@app.get("/summaries/{summary_id}/chunks")
def summary_chunks(summary_id: int):
    """查看这篇文章当前的题目切块结果（与召回共用 parse_units，只读）。"""
    with db() as conn:
        summary = get_summary(conn, summary_id)
    if summary is None:
        return JSONResponse({"ok": False, "error": "知识总结不存在"}, status_code=404)
    units = summary_rag.parse_units(summary["content"])
    return {
        "ok": True,
        "summary_id": summary_id,
        "summary_title": summary["title"],
        "rule": summary_rag.split_rule(summary["content"]),
        "total": len(units),
        "units": [
            {
                "index": unit["index"],
                "title": unit["title"],
                "section": unit["section"],
                "chars": len(unit["content"]),
                "content": unit["content"],
            }
            for unit in units
        ],
    }


@app.get("/summaries/{summary_id}/edit")
def summary_edit_page(request: Request, summary_id: int):
    with db() as conn:
        summary = get_summary(conn, summary_id)
        categories = load_categories(conn)
    if summary is None:
        return redirect("/summaries")
    return page(request, "summary_form.html", categories=categories, summary=summary,
                selected_category=summary["module_id"], error="",
                title=summary["title"], content=summary["content"],
                back=f"/summaries/{summary_id}")


@app.post("/summaries/{summary_id}/update")
def summary_update(summary_id: int, category_id: int = Form(...),
                   title: str = Form(""), content: str = Form(""),
                   back: str = Form("")):
    back = safe_back(back, f"/summaries/{summary_id}")
    with db() as conn:
        try:
            ok = update_summary(conn, summary_id, category_id, title, content)
        except SummaryError as exc:
            summary = get_summary(conn, summary_id)
            categories = load_categories(conn)
            if summary is None:
                return redirect("/summaries")
            return page(request, "summary_form.html", categories=categories, summary=summary,
                        selected_category=category_id, error=str(exc),
                        title=title, content=content, back=back)
    if not ok:
        return redirect("/summaries")
    return redirect(f"/summaries/{summary_id}")


@app.post("/summaries/{summary_id}/delete")
def summary_delete(summary_id: int, back: str = Form("")):
    """删知识总结同样先进垃圾箱；垃圾箱满了就直接彻底删除。"""
    back = safe_back(back, "/summaries")
    with db() as conn:
        result = trash_service.move_summary(conn, summary_id)
    note = trash_service.move_note(result)
    return redirect(with_params(back, note=note))


# ---------- 垃圾箱：删掉的内容先放这里，可恢复；再删一次才彻底删除 ----------

@app.get("/trash")
def trash_page(request: Request, note: str = "", error: str = ""):
    with db() as conn:
        items = trash_service.list_items(conn)
        state = trash_service.state(conn)
    return page(request, "trash.html", items=items, trash=state,
                kind_labels=trash_service.KIND_LABELS, note=note, error=error)


@app.post("/trash/{item_id}/restore")
def trash_restore(item_id: int):
    with db() as conn:
        try:
            result = trash_service.restore(conn, item_id)
        except trash_service.TrashError as exc:
            return redirect(with_params("/trash", error=str(exc)))
    # 恢复的题目等于重新入库：按相似题索引的开关补一下（失败只记日志，不影响恢复）
    if result["kind"] == "question":
        similarity_service.on_questions_saved([result["target_id"]])
    label = trash_service.KIND_LABELS.get(result["kind"], "内容")
    note = f"已恢复{label}「{trash_service.short_title(result['title'])}」"
    if result["category_fallback"]:
        note += f"，原分类已删除，已放进「{trash_service.FALLBACK_CATEGORY}」"
    return redirect(with_params("/trash", note=note + "。"))


@app.post("/trash/{item_id}/delete")
def trash_delete(item_id: int):
    """在垃圾箱里再删一次 = 彻底删除，不可恢复。"""
    with db() as conn:
        ok = trash_service.purge(conn, item_id)
    if not ok:
        return redirect(with_params("/trash", error="这条记录已经不在垃圾箱里了"))
    return redirect(with_params("/trash", note="已彻底删除，无法恢复。"))


@app.post("/trash/clear")
def trash_clear():
    with db() as conn:
        count = trash_service.clear(conn)
    if not count:
        return redirect(with_params("/trash", note="垃圾箱本来就是空的。"))
    return redirect(with_params("/trash", note=f"已清空垃圾箱，彻底删除 {count} 项。"))


@app.post("/trash/capacity")
def trash_capacity(value: str = Form("")):
    with db() as conn:
        try:
            capacity = trash_service.set_capacity(conn, value)
        except trash_service.TrashError as exc:
            return redirect(with_params("/trash", error=str(exc)))
    return redirect(with_params("/trash", note=f"垃圾箱容量已设为 {capacity} 项。"))


# ---------- 分类 ----------

@app.post("/modules")
def create_category(name: str = Form(...), back: str = Form("")):
    name = name.strip()
    if not name:
        return redirect(safe_back(back, "/"))
    try:
        with db() as conn:
            # 新分类排到末尾，不打乱已拖拽过的顺序
            conn.execute(
                "INSERT INTO modules (name, sort_order, created_at) "
                "VALUES (?, COALESCE((SELECT MAX(sort_order) FROM modules) + 1, 0), ?)",
                (name, now()),
            )
    except Exception:
        return redirect(safe_back(back, "/"))
    return redirect(safe_back(back, "/"))


@app.post("/modules/{category_id}/update")
def update_category(category_id: int, name: str = Form(...), back: str = Form("")):
    name = name.strip()
    if not name:
        return redirect(safe_back(back, "/"))
    try:
        with db() as conn:
            conn.execute("UPDATE modules SET name = ? WHERE id = ?", (name, category_id))
    except Exception:
        return redirect(safe_back(back, "/"))
    return redirect(safe_back(back, "/"))


@app.post("/modules/{category_id}/delete")
def delete_category(category_id: int, back: str = Form("")):
    with db() as conn:
        category = get_category(conn, category_id)
        if category is None:
            return redirect(safe_back(back, "/"))
        used = conn.execute("SELECT COUNT(*) AS c FROM questions WHERE module_id = ?", (category_id,)).fetchone()["c"]
        kcount = conn.execute("SELECT COUNT(*) AS c FROM knowledge_sources WHERE module_id = ?", (category_id,)).fetchone()["c"]
        scount = conn.execute("SELECT COUNT(*) AS c FROM knowledge_summaries WHERE module_id = ?", (category_id,)).fetchone()["c"]
        # 审批历史也引用分类：保留历史，分类有导入记录时同样不允许删除，避免外键报错。
        imported = conn.execute(
            "SELECT (SELECT COUNT(*) FROM import_batches WHERE default_category_id = ?) + "
            "(SELECT COUNT(*) FROM import_items WHERE category_id = ?) AS c",
            (category_id, category_id),
        ).fetchone()["c"]
        if used or kcount or scount or imported:
            return redirect(safe_back(back, f"/categories/{category_id}"))
        conn.execute("DELETE FROM modules WHERE id = ?", (category_id,))
    return redirect(safe_back(back, "/"))


class ReorderIn(BaseModel):
    ids: list[int]


@app.post("/modules/reorder")
def reorder_categories(body: ReorderIn):
    """首页拖拽换位后，前端把卡片新顺序整体提交到这里。"""
    with db() as conn:
        for pos, category_id in enumerate(body.ids):
            conn.execute("UPDATE modules SET sort_order = ? WHERE id = ?", (pos, category_id))
    return {"ok": True}


@app.get("/modules/{category_id}")
def legacy_category_url(category_id: int):
    return RedirectResponse(f"/categories/{category_id}", status_code=307)


# ---------- 题目：新建 / 编辑 ----------

@app.get("/questions/new")
def question_new(request: Request, category: int = 0):
    with db() as conn:
        categories = load_categories(conn)
        # 从分类页进入时分类已确定，表单里不再显示分类选择
        fixed = get_category(conn, category) if category else None
    ids = [c["id"] for c in categories]
    default = category if category in ids else (ids[0] if ids else 0)
    return page(request, "question_batch.html", categories=categories,
                rows=[{"category_id": default, "title": ""}], error="",
                fixed_category=fixed, set_title="", source=None)


@app.post("/questions")
async def question_create(request: Request):
    form = await request.form()
    cat_values = form.getlist("category_id")
    titles = form.getlist("title")
    set_title = (form.get("set_title") or "").strip()
    source = _source_from_form(form)

    with db() as conn:
        categories = load_categories(conn)
        # 固定分类模式下带着这个隐藏域回来，校验出错时保持无分类选择的重渲染
        fixed_raw = form.get("fixed_category_id", "")
        try:
            fixed = get_category(conn, int(fixed_raw)) if fixed_raw else None
        except (TypeError, ValueError):
            fixed = None
    valid_ids = {c["id"] for c in categories}
    fallback = categories[0]["id"] if categories else 0

    rows: list[dict] = []
    errors: list[str] = []
    if not titles:
        errors.append("请至少填写一道题")
    elif len(cat_values) != len(titles):
        errors.append("表单数据不完整，请重试")

    for i, (cat, title) in enumerate(zip(cat_values, titles), start=1):
        try:
            category_id = int(cat)
        except (TypeError, ValueError):
            category_id = 0
        title = clean_empty_headings(title.strip())
        rows.append({
            "category_id": category_id if category_id in valid_ids else fallback,
            "title": title,
        })
        if not title:
            errors.append(f"第 {i} 行题干不能为空")
        elif category_id not in valid_ids:
            errors.append(f"第 {i} 行的分类不存在")

    if errors:
        return page(request, "question_batch.html", categories=categories,
                    rows=rows, error="；".join(dict.fromkeys(errors)),
                    fixed_category=fixed, set_title=set_title, source=source)

    with db() as conn:
        # 填了清单标题：这一批题目都挂到该清单下，同名清单复用同一行（来源随清单保存）
        created, _set_id = bulk_create_questions(conn, rows, set_title, source=source)

    # 事务提交后再维护相似索引：按配置开关决定要不要入关键词库 / 语义库
    similarity_service.on_questions_saved([qid for qid, _ in created])

    category_ids = {cid for _, cid in created}
    target = f"/categories/{category_ids.pop()}" if len(category_ids) == 1 else "/overview"
    return redirect(target)


# ---------- AI 一键导入：粘贴文本 → LLM 拆题 → 批量页人工微调 ----------

@app.get("/questions/ai-import")
def question_ai_import_page(request: Request):
    return page(request, "question_ai_import.html", error="", text="", url="", set_title="")


@app.post("/questions/ai-import")
async def question_ai_import(request: Request):
    form = await request.form()
    text = (form.get("text") or "").strip()
    url = (form.get("url") or "").strip()
    set_title = (form.get("set_title") or "").strip()
    uploads = [f for f in form.getlist("images") if getattr(f, "filename", "")]
    if not text and not url and not uploads:
        return page(request, "question_ai_import.html",
                    error="请粘贴文本、填写链接或上传图片", text="", url="",
                    set_title=set_title)
    if len(uploads) > MAX_IMAGES:
        return page(request, "question_ai_import.html",
                    error=f"一次最多上传 {MAX_IMAGES} 张图片", text=text, url=url,
                    set_title=set_title)

    # 图片先读入内存并校验；读取多 1 字节用于判断是否超限
    images = []
    for upload in uploads:
        ext = Path(upload.filename or "").suffix.lower()
        if ext not in IMAGE_EXTS:
            return page(request, "question_ai_import.html",
                        error=f"不支持的图片格式：{ext or '无扩展名'}（仅支持 png / jpg / jpeg / webp）",
                        text=text, url=url, set_title=set_title)
        raw = await upload.read(MAX_IMAGE_BYTES + 1)
        if len(raw) > MAX_IMAGE_BYTES:
            return page(request, "question_ai_import.html",
                        error=f"图片「{upload.filename}」超过 10MB，请压缩后再上传",
                        text=text, url=url, set_title=set_title)
        images.append((raw, ext, upload.filename or f"image-{len(images) + 1}{ext}"))

    with db() as conn:
        categories = load_categories(conn)
    if not categories:
        return redirect("/")

    try:
        parts = []
        link_shots: list[tuple[bytes, str]] = []
        # 链接抓正文是阻塞的纯 HTTP，放线程池里跑；抓不到正文直接报错，
        # 不会把导航/评论之类的垃圾丢给拆题模型。
        if url:
            link_page = await run_in_threadpool(fetch_page, url)
            # 正文就是几张截图的帖子（牛客很常见）：图片链接在页面里单独取，
            # 直接下载下来和用户上传的截图一起送进图片识别。
            if link_page["images"]:
                link_shots = await run_in_threadpool(
                    fetch_images, link_page["images"], url)
                if not link_shots and len(link_page["text"]) < MIN_URL_TEXT:
                    raise AIError(
                        f"这个链接的正文是 {len(link_page['images'])} 张图片，但图片没能下载下来；"
                        f"请打开页面截图后用 Ctrl+V 粘贴")
            parts.append(page_as_text(link_page))
        if text:
            parts.append(text)
        # 上传的图片优先，其次才是链接里的图片；总数封顶，避免一条链接触发十几次模型调用
        shots = [(raw, ext) for raw, ext, _ in images] + link_shots
        shots = shots[:MAX_IMAGES]
        if shots:
            vcfgs = resolve_configs("importer_vision")
            # 视觉转录是同步阻塞的 LLM 调用，放线程池里跑，别卡住事件循环；
            # 多张图并发转录，耗时取最慢的一张。
            parts.extend(await asyncio.gather(*[
                run_in_threadpool(transcribe_image, raw, ext, cfgs=vcfgs)
                for raw, ext in shots
            ]))
        cfgs = resolve_configs("importer")
        rows, ai_warning = await run_in_threadpool(
            parse_questions, "\n\n".join(parts),
            [(c["id"], c["name"]) for c in categories], cfgs)
    except AIError as exc:
        return page(request, "question_ai_import.html", error=str(exc), text=text,
                    url=url, set_title=set_title)

    # 上传的截图落盘为清单来源（链接帖里的图片仍只算链接来源，不单独存）
    saved_images = []
    for raw, ext, name in images:
        saved = _save_list_source_image(raw, ext, name)
        if saved:
            saved_images.append(saved)
    source = _build_ai_import_source(url, text, saved_images)

    # 清单标题带进批量创建页预填，用户还可以在那里改；来源信息用隐藏域一起带过去
    return page(request, "question_batch.html", categories=categories,
                rows=rows, error="", fixed_category=None, ai_count=len(rows),
                ai_warning=ai_warning, set_title=set_title, source=source)


@app.get("/questions/random")
def question_random():
    """随机抽一道待解决的题直接进详情页；没有待解决的题目就回题库首页。

    路由要注册在 /questions/{question_id} 之前，否则 random 会被当成 id 校验成 422。
    """
    with db() as conn:
        row = conn.execute(
            "SELECT id FROM questions WHERE status = 'normal' ORDER BY RANDOM() LIMIT 1"
        ).fetchone()
    return redirect(f"/questions/{row['id']}" if row else "/")


QUESTION_SEARCH_TOP_K_CHOICES = (5, 10, 20)
QUESTION_SEARCH_DEFAULT_TOP_K = 10


@app.get("/questions/search")
def question_search_page(request: Request, q: str = "", category: int = 0,
                         top_k: str = ""):
    """题目检索：按用户输入的搜索词，用题干向量检索相关题目（不用先选中某道题）。

    路由要注册在 /questions/{question_id} 之前，否则 search 会被当成题号。
    """
    query = (q or "").strip()[:500]
    with db() as conn:
        categories = load_categories(conn)
        valid_ids = {c["id"] for c in categories}
        category_id = category if category in valid_ids else 0
        current = get_category(conn, category_id) if category_id else None
        scope_label = f"分类「{current['name']}」" if current else "全部分类"
        raw_top_k = (top_k or "").strip()
        top_k_value = (int(raw_top_k) if raw_top_k.isdigit()
                       and int(raw_top_k) in QUESTION_SEARCH_TOP_K_CHOICES
                       else QUESTION_SEARCH_DEFAULT_TOP_K)
        coverage = similarity_service.search_coverage(conn, module_id=category_id)
        error = ""
        results = []
        searched = bool(query)
        if searched:
            outcome = similarity_service.search_questions(
                conn, query, limit=top_k_value, module_id=category_id)
            results = outcome.get("items") or []
            error = outcome.get("error") or ""
            coverage = {"total": outcome["total"], "indexed": outcome["indexed"],
                        "missing": outcome["missing"], "model": outcome["model"]}
    return page(
        request, "question_search.html",
        q=query,
        category_id=category_id,
        categories=categories,
        top_k=top_k_value,
        top_k_choices=QUESTION_SEARCH_TOP_K_CHOICES,
        status_labels=STATUS_LABELS,
        results=results,
        error=error,
        searched=searched,
        scope_label=scope_label,
        total=coverage["total"],
        indexed=coverage["indexed"],
        missing=coverage["missing"],
        model=coverage["model"],
    )


@app.get("/questions/{question_id}/edit")
def question_edit(request: Request, question_id: int):
    origin, from_back = question_origin(request)
    with db() as conn:
        categories = load_categories(conn)
        question = get_question(conn, question_id)
        if question is None:
            return redirect("/")
    detail_url = question_url(question_id, origin, from_back)
    edit_url = f"/questions/{question_id}/edit" + (
        f"?{urlencode({'from': origin, 'back': from_back})}" if from_back else ""
    )
    return page(request, "question_form.html", question=question, categories=categories,
                category_id=question["module_id"], action=f"/questions/{question_id}/update",
                detail_url=detail_url, edit_url=edit_url)


@app.post("/questions/{question_id}/update")
def question_update(question_id: int, category_id: int = Form(...), title: str = Form(...),
                    status: str = Form("normal"), detail: str = Form(""),
                    edit_url: str = Form("")):
    title = clean_empty_headings(title.strip())
    if not title:
        return redirect(safe_back(edit_url, f"/questions/{question_id}/edit"))
    if status not in STATUS_LABELS:
        status = "normal"
    with db() as conn:
        if get_question(conn, question_id) is None:
            return redirect("/")
        conn.execute(
            "UPDATE questions SET module_id = ?, title = ?, status = ?, updated_at = ? WHERE id = ?",
            (category_id, title, status, now(), question_id),
        )
    # 题干或分类改过，原来的索引就不能用了：按开关重算这一题
    similarity_service.on_questions_saved([question_id])
    return redirect(safe_back(detail, f"/questions/{question_id}"))


@app.post("/questions/{question_id}/status")
def question_status(question_id: int, status: str = Form(...), back: str = Form("")):
    target = safe_back(back, f"/questions/{question_id}")
    if status not in STATUS_LABELS:
        return redirect(target)
    with db() as conn:
        conn.execute("UPDATE questions SET status = ?, updated_at = ? WHERE id = ?", (status, now(), question_id))
    return redirect(target)


@app.post("/questions/{question_id}/delete")
def question_delete(question_id: int, back: str = Form("")):
    """删题先进垃圾箱（可恢复）；垃圾箱满了就直接彻底删除，回执里说明。"""
    with db() as conn:
        question = get_question(conn, question_id)
        if question is None:
            return redirect("/")
        category_id = question["module_id"]
        result = trash_service.move_question(conn, question_id)
    note = trash_service.move_note(result)
    return redirect(with_params(safe_back(back, f"/categories/{category_id}"), note=note))


# ---------- 题目详情 / 回答 ----------

# 题目详情的两种进入路径：题库（分类）下、清单下。面包屑与「返回」只走
# 其中一条，不做 题库/分类/清单/题目 的串联——从哪进的题就回哪去。
QUESTION_ORIGINS = ("category", "list")


def question_url(question_id: int, origin: str = "", back: str = "") -> str:
    """题目详情地址：来源和精确返回地址一起带上，改状态/保存后仍回到原列表。"""
    params = {}
    if origin in QUESTION_ORIGINS:
        params["from"] = origin
    if back:
        params["back"] = back
    return f"/questions/{question_id}" + (f"?{urlencode(params)}" if params else "")


def question_origin(request: Request) -> tuple[str, str]:
    """读详情页的进入来源；from 非法时当作直接打开（默认按题目所属分类回退）。"""
    origin = request.query_params.get("from", "")
    if origin not in QUESTION_ORIGINS:
        origin = ""
    return origin, safe_back(request.query_params.get("back", ""), "")


@app.get("/questions/{question_id}")
def question_detail(request: Request, question_id: int):
    origin, from_back = question_origin(request)
    with db() as conn:
        question = get_question(conn, question_id)
        if question is None:
            return redirect("/")
        category = get_category(conn, question["module_id"])
        # 题目挂了清单就把清单查出来：只有从清单进来的才把清单放进面包屑，
        # 从题库进来不该绕道清单
        question_set = None
        if question["set_id"]:
            question_set = conn.execute(
                "SELECT id, name FROM question_sets WHERE id = ?", (question["set_id"],)
            ).fetchone()
        answer = conn.execute("SELECT * FROM answers WHERE question_id = ?", (question_id,)).fetchone()
        # 持久化版本：与回答解耦的只读快照，最新在前
        versions = list_answer_versions(conn, question_id)
        review = conn.execute("SELECT * FROM reviews WHERE question_id = ?", (question_id,)).fetchone()
        # 评审的持久化版本：同样是只读快照，整份评审一起存（含思考过程）
        review_versions = list_review_versions(conn, question_id)
        debates = [dict(row) for row in conn.execute(
            "SELECT id, role, content, verdict, changed, model, reasoning, created_at "
            "FROM review_debates WHERE question_id = ? ORDER BY id",
            (question_id,),
        )]
        # 参考答案与评审各自独立：可以为空（没有行），也可以只有它没有评审
        reference = get_reference_answer(conn, question_id)
        reference_versions = list_reference_versions(conn, question_id)
        reference_debates = [dict(row) for row in conn.execute(
            "SELECT id, role, content, verdict, changed, model, reasoning, created_at "
            "FROM reference_answer_debates WHERE question_id = ? ORDER BY id",
            (question_id,),
        )]
        # 打开详情就记一条浏览历史：一题只留一条，重复访问只刷新时间
        record_view(conn, question_id)
        trash = trash_service.state(conn)
        # 语音播报的默认引擎/音色：播放条和朗读按钮都要用
        tts = tts_service.load_settings(conn)
    # 面包屑只保留一条链：题库/分类/题目 或 题库/清单/题目；
    # 清单不在了就退回分类那条链，避免点进去落到空页面
    if origin == "list" and question_set is not None:
        parent = {"label": question_set["name"], "url": f"/lists/{question_set['id']}"}
    else:
        origin = "category"
        parent = {"label": category["name"], "url": f"/categories/{category['id']}"}
    back_url = from_back or parent["url"]
    detail_url = question_url(question_id, origin, from_back)
    sep = "&" if "?" in detail_url else "?"

    edit = request.query_params.get("edit", "")
    return page(request, "question_detail.html", question=question, category=category,
                question_set=question_set, parent=parent, origin=origin,
                back_url=back_url, detail_url=detail_url,
                edit_answer_url=f"{detail_url}{sep}edit=answer",
                edit_review_url=f"{detail_url}{sep}edit=review",
                edit_reference_url=f"{detail_url}{sep}edit=reference",
                answer=answer, review=review,
                versions=versions, review_versions=review_versions,
                reference=reference, reference_versions=reference_versions,
                tts=tts,
                tts_voice_label=tts_service.voice_label(tts["edge_voice"]),
                tts_qwen_label=tts_service.qwen_voice_label(tts["qwen_voice"]),
                note=request.query_params.get("note", ""),
                error=request.query_params.get("error", ""),
                debates=debates, debate_verdict_labels=DEBATE_VERDICT_LABELS,
                reference_debates=reference_debates,
                thinking_available=supports_thinking("reviewer"),
                debate_thinking_available=supports_thinking("review_debate"),
                reference_thinking_available=supports_thinking("reference_answer"),
                reference_debate_thinking_available=supports_thinking(
                    "reference_answer_debate"),
                edit_answer=edit == "answer", edit_review=edit == "review",
                edit_reference=edit == "reference",
                trash=trash,
                ai_error=request.query_params.get("ai_error", ""),
                ai_done=request.query_params.get("ai_done", ""),
                reference_error=request.query_params.get("reference_error", ""),
                reference_done=request.query_params.get("reference_done", ""))


@app.get("/questions/{question_id}/similar")
def question_similar(question_id: int, limit: int = 5):
    """同分类内最像的几道题。

    只在点「相似题」按钮时请求：打开详情页不预热、不自动算，页面上也没有
    任何会顺带触发它的路径。检索本身不调模型，语义那一路读的是已经存好的
    向量；没建语义索引就只用关键词。
    """
    with db() as conn:
        return similarity_service.search(
            conn, question_id, limit=max(1, min(int(limit or 5), 10)))


@app.post("/questions/{question_id}/answer")
def answer_save(question_id: int, content: str = Form(""), detail: str = Form("")):
    target = safe_back(detail, f"/questions/{question_id}")
    with db() as conn:
        # 回答与评审相互独立：改回答不清掉评审，
        # 评审是否过时由 reviewed_answer_updated_at 与回答 updated_at 比对展示
        result = save_answer(conn, question_id, content)
        # 清空后保存 = 删掉这份回答（编辑页是「所写即所得」，不留旧内容）
        if result == "empty":
            clear_answer(conn, question_id)
    if result == "missing":
        return redirect("/")
    return redirect(target)


class AnswerAutosaveIn(BaseModel):
    content: str = ""


@app.post("/questions/{question_id}/answer/autosave")
def answer_autosave(question_id: int, body: AnswerAutosaveIn):
    """编辑回答时边写边存：没有草稿层，输入的内容就是正式回答。

    清空编辑器等于删掉这份回答，详情页回到「尚未填写回答」。
    """
    with db() as conn:
        if get_question(conn, question_id) is None:
            raise HTTPException(status_code=404, detail="题目不存在")
        result = save_answer(conn, question_id, body.content)
        if result == "empty":
            clear_answer(conn, question_id)
    return {"ok": True, "saved_at": now()}


# ---------- 回答版本：用户主动持久化，只读快照 ----------
# 回答是「随时可改的一份」，版本是「用户主动留下的若干份」：只有点「持久化回答」
# 才新增，之后编辑回答不影响它，它本身也不能被编辑，只能删除或拿来覆盖当前回答。

def _version_back(detail: str, question_id: int, stay: int = 0,
                  edit: str = "answer", **params) -> str:
    """版本操作后跳回原页面；params 作为查询参数带回，供页面顶部显示结果提示。

    stay=1 表示从编辑页点的按钮，回到编辑态继续写，而不是跳回展示态；
    edit 指明回到哪个编辑态（回答 / 评审）。
    """
    url = safe_back(detail, f"/questions/{question_id}")
    if stay:
        params["edit"] = edit
    if params:
        url += ("&" if "?" in url else "?") + urlencode(params)
    return url


@app.post("/questions/{question_id}/answer/versions")
def answer_version_create(question_id: int, content: str | None = Form(None),
                          detail: str = Form(""), stay: int = 0):
    """把当前回答存成一个版本；编辑页提交时带上正在编辑的内容，先落库再快照。"""
    with db() as conn:
        result = create_answer_version(conn, question_id, content)
        total = len(list_answer_versions(conn, question_id))
    if result == "missing":
        return redirect("/")
    if result == "empty":
        return redirect(_version_back(
            detail, question_id, stay, error="还没有回答内容，先写点东西再持久化。"))
    if result == "same":
        return redirect(_version_back(
            detail, question_id, stay, note="当前回答与最新版本一致，没有重复记录。"))
    return redirect(_version_back(
        detail, question_id, stay,
        note=f"已持久化为 v{total}，之后修改回答不会影响这个版本。"))


@app.post("/questions/{question_id}/answer/versions/{version_id}/apply")
def answer_version_apply(question_id: int, version_id: int, detail: str = Form(""),
                         stay: int = 0):
    """用版本内容覆盖当前回答；版本本身原样保留，之后还能再覆盖回来。"""
    with db() as conn:
        result = apply_answer_version(conn, question_id, version_id)
    if result == "missing":
        return redirect(_version_back(
            detail, question_id, stay, error="这个版本不存在或已被删除。"))
    if result == "same":
        return redirect(_version_back(
            detail, question_id, stay, note="当前回答已经是这个版本的内容，没有改动。"))
    if result == "empty":
        return redirect(_version_back(
            detail, question_id, stay, error="这个版本没有内容，无法覆盖当前回答。"))
    return redirect(_version_back(
        detail, question_id, stay, note="已用该版本覆盖当前回答，版本本身保持不变。"))


@app.post("/questions/{question_id}/answer/versions/{version_id}/delete")
def answer_version_delete(question_id: int, version_id: int, detail: str = Form(""),
                          stay: int = 0):
    """删掉一个版本；当前回答不受影响。"""
    with db() as conn:
        deleted = delete_answer_version(conn, question_id, version_id)
    if not deleted:
        return redirect(_version_back(
            detail, question_id, stay, error="这个版本不存在或已被删除。"))
    return redirect(_version_back(
        detail, question_id, stay, note="已删除该版本，当前回答不受影响。"))


# ---------- 评审：AI 只负责填入，人工可随时修改 ----------

def _upsert_review(conn, question_id: int, score: int, comment: str, standard_answer: str,
                   reviewed_answer_updated_at: str, provider: str = "", model: str = "",
                   reasoning: str = "", core_idea: str = "") -> None:
    conn.execute(
        """
        INSERT INTO reviews (question_id, score, comment, standard_answer, core_idea,
                             reasoning, reviewed_answer_updated_at, provider, model,
                             created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(question_id) DO UPDATE SET
            score = excluded.score, comment = excluded.comment,
            standard_answer = excluded.standard_answer,
            core_idea = excluded.core_idea,
            reasoning = excluded.reasoning,
            reviewed_answer_updated_at = excluded.reviewed_answer_updated_at,
            provider = excluded.provider, model = excluded.model,
            created_at = excluded.created_at
        """,
        (question_id, score, comment, standard_answer, core_idea, reasoning,
         reviewed_answer_updated_at, provider, model, now()),
    )


def _get_answer(conn, answer_id: int):
    return conn.execute("SELECT id, question_id, updated_at FROM answers WHERE id = ?",
                        (answer_id,)).fetchone()


def _save_review_fields(conn, question_id: int, score: int, comment: str,
                        standard_answer: str, core_idea: str) -> None:
    """人工保存评审的落库口径：分数没改就保留 AI 的思考过程，改了就清掉。

    思考过程描述的是「AI 当时怎么想的」：结论没变时留着可回看；分数被人改了，
    再挂一段和结论对不上的思考只会误导。
    """
    answer = conn.execute("SELECT updated_at FROM answers WHERE question_id = ?",
                          (question_id,)).fetchone()
    existing = conn.execute(
        "SELECT score, reasoning FROM reviews WHERE question_id = ?",
        (question_id,),
    ).fetchone()
    keep_reasoning = bool(existing and existing["score"] == score)
    _upsert_review(
        conn, question_id, score, clean_empty_headings(comment.strip()),
        clean_empty_headings(standard_answer.strip()),
        answer["updated_at"] if answer else "",
        reasoning=existing["reasoning"] if keep_reasoning else "",
        core_idea=core_idea.strip(),
    )


@app.post("/questions/{question_id}/review/save")
def review_save(question_id: int, score: int = Form(...), comment: str = Form(""),
                standard_answer: str = Form(""), core_idea: str = Form(""),
                detail: str = Form("")):
    """人工保存评审：评分、评价、标准回答、核心思路都可以手动填写和修改，不依赖回答存在。"""
    target = safe_back(detail, f"/questions/{question_id}")
    if score not in SCORE_LABELS:
        return redirect(target)
    with db() as conn:
        if get_question(conn, question_id) is None:
            return redirect("/")
        _save_review_fields(conn, question_id, score, comment, standard_answer, core_idea)
    return redirect(target)


# ---------- 评审版本：用户主动持久化，只读快照 ----------
# 评审是「随时可改的一份」（人工编辑 / AI 重新填入 / 辩论修订都会改它），
# 版本是「用户主动留下的若干份」：只有点「持久化评审」才新增，之后改评审不影响它，
# 它本身也不能被编辑，只能删除或拿来覆盖当前评审。

@app.post("/questions/{question_id}/review/versions")
def review_version_create(question_id: int, score: str = Form(""), comment: str = Form(""),
                          standard_answer: str = Form(""), core_idea: str = Form(""),
                          detail: str = Form(""), stay: int = 0):
    """把当前评审存成一个版本；编辑页提交时带上正在编辑的内容，先落库再快照。"""
    with db() as conn:
        if get_question(conn, question_id) is None:
            return redirect("/")
        if stay:
            # 编辑态：表单里是正在写的内容，先按人工保存的口径落库再快照。
            # 评分是必填项，没选就等于没有可持久化的评审。
            if score.strip() not in {str(v) for v in SCORE_LABELS}:
                return redirect(_version_back(
                    detail, question_id, stay, "review",
                    error="还没选评分，先选一个分数再持久化。"))
            _save_review_fields(conn, question_id, int(score), comment,
                                standard_answer, core_idea)
        result = create_review_version(conn, question_id)
        total = len(list_review_versions(conn, question_id))
    if result == "empty":
        return redirect(_version_back(
            detail, question_id, stay, "review",
            error="还没有评审内容，先填一份评审再持久化。"))
    if result == "same":
        return redirect(_version_back(
            detail, question_id, stay, "review",
            note="当前评审与最新版本一致，没有重复记录。"))
    return redirect(_version_back(
        detail, question_id, stay, "review",
        note=f"已持久化为 v{total}，之后修改评审不会影响这个版本。"))


@app.post("/questions/{question_id}/review/versions/{version_id}/apply")
def review_version_apply(question_id: int, version_id: int, detail: str = Form(""),
                         stay: int = 0):
    """用版本内容覆盖当前评审；版本本身原样保留，之后还能再覆盖回来。"""
    with db() as conn:
        result = apply_review_version(conn, question_id, version_id)
    if result == "missing":
        return redirect(_version_back(
            detail, question_id, stay, "review", error="这个版本不存在或已被删除。"))
    if result == "same":
        return redirect(_version_back(
            detail, question_id, stay, "review",
            note="当前评审已经是这个版本的内容，没有改动。"))
    return redirect(_version_back(
        detail, question_id, stay, "review",
        note="已用该版本覆盖当前评审，版本本身保持不变。"))


@app.post("/questions/{question_id}/review/versions/{version_id}/delete")
def review_version_delete(question_id: int, version_id: int, detail: str = Form(""),
                          stay: int = 0):
    """删掉一个版本；当前评审不受影响。"""
    with db() as conn:
        deleted = delete_review_version(conn, question_id, version_id)
    if not deleted:
        return redirect(_version_back(
            detail, question_id, stay, "review", error="这个版本不存在或已被删除。"))
    return redirect(_version_back(
        detail, question_id, stay, "review", note="已删除该版本，当前评审不受影响。"))


def _review_back(back: str, question_id: int, **params) -> str:
    """评审操作后跳回原页面；params 作为查询参数带回，供页面顶部显示结果提示。"""
    url = safe_back(back, f"/questions/{question_id}")
    if params:
        url += ("&" if "?" in url else "?") + urlencode(params)
    return url


@app.post("/answers/{answer_id}/review")
def answer_review(answer_id: int, back: str = Form("")):
    """AI 填入：一次调用生成评分 / 评价 / 标准回答 / 核心思路写入库，之后仍可手动修改。"""
    with db() as conn:
        row = conn.execute(
            """
            SELECT a.id, a.content, a.updated_at, a.question_id, q.title, m.name AS category_name
            FROM answers a JOIN questions q ON q.id = a.question_id JOIN modules m ON m.id = q.module_id
            WHERE a.id = ?
            """,
            (answer_id,),
        ).fetchone()
        if row is None:
            return redirect("/")
        question_id = row["question_id"]

    try:
        result = review_answer(row["title"], row["content"], row["category_name"])
    except AIError as exc:
        # 失败原因带回页面顶部提示（未配置 AI、调用失败、返回不符合约定等），不再静默
        return redirect(_review_back(back, question_id, ai_error=str(exc)))

    with db() as conn:
        _upsert_review(
            conn, question_id, result.score, result.comment, result.standard_answer,
            row["updated_at"], result.provider, result.model,
            reasoning=result.reasoning,
            core_idea=result.core_idea,
        )
    return redirect(_review_back(back, question_id, ai_done="1"))


@app.post("/answers/{answer_id}/review/stream")
def answer_review_stream(answer_id: int, back: str = Form(""), thinking: int = Form(0)):
    """AI 填入流式版：delta 外发模型增量文本，前端弹层实时展示生成过程。

    收完后用与同步版相同的口径解析、落库，done 事件带跳转地址；中途失败
    或客户端断开都不落库，已有评审保持不动。

    thinking=1 是前端「思考模式」按钮的逐次开关：请求显式打开深度思考，
    思考段以 reasoning 事件外发并在页面折叠展示，同时随评审一起落库。
    """
    with db() as conn:
        row = conn.execute(
            """
            SELECT a.id, a.content, a.updated_at, a.question_id, q.title, m.name AS category_name
            FROM answers a JOIN questions q ON q.id = a.question_id JOIN modules m ON m.id = q.module_id
            WHERE a.id = ?
            """,
            (answer_id,),
        ).fetchone()
    if row is None:
        return {"ok": False, "error": "回答不存在"}
    question_id = row["question_id"]
    think = bool(thinking) and supports_thinking("reviewer")

    def sse():
        try:
            for event in stream_review(row["title"], row["content"],
                                       row["category_name"], thinking=think):
                kind = event["type"]
                if kind == "status":
                    yield _sse_event("status", {"text": event["text"]})
                elif kind == "reasoning":
                    yield _sse_event("reasoning", {"t": event["text"]})
                elif kind == "delta":
                    yield _sse_event("delta", {"t": event["text"]})
                elif kind == "result":
                    result = event["result"]
                    with db() as conn:
                        _upsert_review(
                            conn, question_id, result.score, result.comment,
                            result.standard_answer, row["updated_at"],
                            result.provider, result.model,
                            reasoning=result.reasoning,
                            core_idea=result.core_idea,
                        )
                    yield _sse_event("done", {
                        "redirect": _review_back(back, question_id, ai_done="1"),
                        "score": result.score,
                    })
        except AIError as exc:
            yield _sse_event("error", {"error": str(exc)})

    return StreamingResponse(
        sse(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------- 评审辩论：对已有评审提问 / 质疑，只有「质疑成立」才改评审 ----------

def _apply_debate_review(conn, question_id: int, result) -> bool:
    """把「质疑成立」的修订评审写回 reviews，返回是否真的动了内容。

    分数、评价、标准回答、核心思路一起覆盖；评审针对的回答版本、模型都不动——
    改的是结论本身。思考过程只解释「上一次 AI 评审怎么想的」，评审被改了
    就清掉，否则页面上会挂一段和当前结论对不上的思考。
    """
    row = conn.execute("SELECT * FROM reviews WHERE question_id = ?",
                       (question_id,)).fetchone()
    if row is None:
        return False
    comment = clean_empty_headings(result.comment.strip())
    standard_answer = clean_empty_headings(result.standard_answer.strip())
    core_idea = (result.core_idea or "").strip() or (row["core_idea"] or "")
    changed = (
        row["score"] != result.score
        or (row["comment"] or "") != comment
        or (row["standard_answer"] or "") != standard_answer
        or (row["core_idea"] or "") != core_idea
    )
    reasoning = "" if changed else (row["reasoning"] or "")
    conn.execute(
        """
        UPDATE reviews SET score = ?, comment = ?, standard_answer = ?, core_idea = ?,
                           reasoning = ?
        WHERE question_id = ?
        """,
        (result.score, comment, standard_answer, core_idea, reasoning, question_id),
    )
    return changed


class DebateSendIn(BaseModel):
    content: str = ""
    # 思考模式：按轮开关，前端随本轮发言一起下发；只影响这一轮的辩论
    thinking: bool = False


@app.post("/questions/{question_id}/review/debate/stream")
def review_debate_stream(question_id: int, body: DebateSendIn):
    """辩论一轮：SSE 流式回传 AI 的回应，done 事件带结论和是否改了评审。

    结论只有三种：explain（只解释）、accept（质疑成立并改评审）、reject
    （质疑不成立）。explain / reject 绝不碰 reviews；accept 的修订内容要先
    过和评审同一套校验，不合法整轮作废、不落库，用户消息也回滚。

    thinking=True（前端「思考模式」按钮）时请求带 enable_thinking，思考段以
    reasoning 事件外发并在弹层里折叠展示，同时随这一轮记录落库。
    """
    content = (body.content or "").strip()
    if not content:
        return {"ok": False, "error": "先写下你的疑问或质疑"}
    if len(content) > MAX_DEBATE_CHARS:
        return {"ok": False, "error": f"内容太长了（最多 {MAX_DEBATE_CHARS} 字）"}
    think = bool(body.thinking) and supports_thinking("review_debate")

    with db() as conn:
        row = conn.execute(
            """
            SELECT q.id, q.title, m.name AS category_name, a.content AS answer_content,
                   r.score, r.comment, r.standard_answer, r.core_idea
            FROM questions q JOIN modules m ON m.id = q.module_id
            LEFT JOIN answers a ON a.question_id = q.id
            LEFT JOIN reviews r ON r.question_id = q.id
            WHERE q.id = ?
            """,
            (question_id,),
        ).fetchone()
        if row is None:
            return {"ok": False, "error": "题目不存在"}
        if row["score"] is None:
            return {"ok": False, "error": "这道题还没有评审，先让 AI 填入或手动填写评审"}
        history = [
            {"role": m["role"], "content": m["content"], "verdict": m["verdict"]}
            for m in conn.execute(
                "SELECT role, content, verdict FROM review_debates "
                "WHERE question_id = ? ORDER BY id",
                (question_id,),
            )
        ]
        user_created = now()
        user_msg_id = conn.execute(
            "INSERT INTO review_debates (question_id, role, content, created_at) "
            "VALUES (?, 'user', ?, ?)",
            (question_id, content, user_created),
        ).lastrowid

    review = {
        "score": row["score"], "comment": row["comment"],
        "standard_answer": row["standard_answer"], "core_idea": row["core_idea"],
    }
    answer_content = row["answer_content"] or ""

    def rollback():
        with db() as conn:
            conn.execute("DELETE FROM review_debates WHERE id = ?", (user_msg_id,))

    def sse():
        try:
            try:
                cfgs = resolve_configs("review_debate")
                messages = build_debate_messages(
                    row["title"], row["category_name"], answer_content,
                    review, history, content,
                )
            except AIError as exc:
                rollback()
                yield _sse_event("error", {"error": str(exc)})
                return

            gen = None
            try:
                gen = stream_debate_turn(messages, cfgs, review, thinking=think)
                while True:
                    try:
                        event = next(gen)
                    except StopIteration as stop:
                        result = stop.value
                        break
                    kind = event["type"]
                    yield _sse_event("reasoning" if kind == "reasoning" else "delta",
                                     {"t": event["text"]})
            except GeneratorExit:
                # 客户端中途断开：本轮没有结论，回滚用户消息保持对话一致
                if gen is not None:
                    gen.close()
                rollback()
                raise
            except AIError as exc:
                rollback()
                yield _sse_event("error", {"error": str(exc)})
                return

            with db() as conn:
                changed = False
                if result.changed:
                    changed = _apply_debate_review(conn, question_id, result)
                ai_created = now()
                conn.execute(
                    "INSERT INTO review_debates (question_id, role, content, verdict, "
                    "changed, model, reasoning, created_at) "
                    "VALUES (?, 'assistant', ?, ?, ?, ?, ?, ?)",
                    (question_id, result.reply, result.verdict, 1 if changed else 0,
                     result.model, result.reasoning, ai_created),
                )
            yield _sse_event("done", {
                "reply": result.reply,
                "verdict": result.verdict,
                "verdict_label": DEBATE_VERDICT_LABELS.get(result.verdict, result.verdict),
                "changed": changed,
                "score": result.score,
                "reasoning": result.reasoning,
                # 前端据此把这两条直接追加到页面上的「辩论记录」，不必刷新
                "model": result.model or "",
                "created_at": ai_created,
                "user_created_at": user_created,
            })
        finally:
            pass

    return StreamingResponse(
        sse(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/questions/{question_id}/review/debate/clear")
def review_debate_clear(question_id: int, back: str = Form("")):
    """清空这道题的辩论记录；评审内容不动。"""
    with db() as conn:
        if get_question(conn, question_id) is None:
            return redirect("/")
        conn.execute("DELETE FROM review_debates WHERE question_id = ?", (question_id,))
    return redirect(safe_back(back, f"/questions/{question_id}"))


# ---------- 参考答案：AI 只负责生成，人工可随时改写 ----------
# 和评审是两件事：评审要拿用户回答去对照打分，参考答案只看题目。所以这一套
# 不依赖回答存在，也没有分数；其余能力（生成、持久化版本、编辑、思考模式、
# 辩论）与评审一一对应。

def _reference_back(back: str, question_id: int, **params) -> str:
    """参考答案操作后跳回原页面；params 作为查询参数带回，供页面顶部显示结果提示。"""
    url = safe_back(back, f"/questions/{question_id}")
    if params:
        url += ("&" if "?" in url else "?") + urlencode(params)
    return url


@app.post("/questions/{question_id}/reference/save")
def reference_save(question_id: int, content: str = Form(""),
                   detail: str = Form("")):
    """人工保存参考答案；清空后保存等于删掉这份参考答案。"""
    target = safe_back(detail, f"/questions/{question_id}")
    with db() as conn:
        if get_question(conn, question_id) is None:
            return redirect("/")
        result = save_reference_answer(conn, question_id, content)
        if result == "empty":
            clear_reference_answer(conn, question_id)
    return redirect(target)


@app.post("/questions/{question_id}/reference/ai")
def reference_generate(question_id: int, back: str = Form("")):
    """AI 生成同步版（无 JS 时的兜底）：一次调用写回，之后仍可手动改写。"""
    with db() as conn:
        row = conn.execute(
            """
            SELECT q.id, q.title, m.name AS category_name
            FROM questions q JOIN modules m ON m.id = q.module_id
            WHERE q.id = ?
            """,
            (question_id,),
        ).fetchone()
    if row is None:
        return redirect("/")

    try:
        result = generate_reference(row["title"], row["category_name"])
    except AIError as exc:
        return redirect(_reference_back(
            back, question_id, reference_error=str(exc)))

    with db() as conn:
        upsert_reference_answer(
            conn, question_id, result.content,
            reasoning=result.reasoning, provider=result.provider, model=result.model,
        )
    return redirect(_reference_back(back, question_id, reference_done="1"))


@app.post("/questions/{question_id}/reference/ai/stream")
def reference_generate_stream(question_id: int, back: str = Form(""),
                              thinking: int = Form(0)):
    """AI 生成流式版：delta 外发模型增量文本，前端弹层实时展示生成过程。

    收完后解析落库，done 事件带跳转地址；中途失败或客户端断开都不落库，
    已有参考答案保持不动。thinking=1 是前端「思考模式」按钮的逐次开关。
    """
    with db() as conn:
        row = conn.execute(
            """
            SELECT q.id, q.title, m.name AS category_name
            FROM questions q JOIN modules m ON m.id = q.module_id
            WHERE q.id = ?
            """,
            (question_id,),
        ).fetchone()
    if row is None:
        return {"ok": False, "error": "题目不存在"}
    think = bool(thinking) and supports_thinking("reference_answer")

    def sse():
        try:
            for event in stream_reference(row["title"], row["category_name"],
                                          thinking=think):
                kind = event["type"]
                if kind == "status":
                    yield _sse_event("status", {"text": event["text"]})
                elif kind == "reasoning":
                    yield _sse_event("reasoning", {"t": event["text"]})
                elif kind == "delta":
                    yield _sse_event("delta", {"t": event["text"]})
                elif kind == "result":
                    result = event["result"]
                    with db() as conn:
                        upsert_reference_answer(
                            conn, question_id, result.content,
                            reasoning=result.reasoning,
                            provider=result.provider, model=result.model,
                        )
                    yield _sse_event("done", {
                        "redirect": _reference_back(back, question_id,
                                                    reference_done="1"),
                    })
        except AIError as exc:
            yield _sse_event("error", {"error": str(exc)})

    return StreamingResponse(
        sse(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------- 参考答案版本：用户主动持久化，只读快照 ----------

@app.post("/questions/{question_id}/reference/versions")
def reference_version_create(question_id: int, content: str = Form(""),
                             detail: str = Form(""), stay: int = 0):
    """把当前参考答案存成一个版本；编辑态提交时带上正在写的内容，先落库再快照。"""
    with db() as conn:
        if get_question(conn, question_id) is None:
            return redirect("/")
        result = create_reference_version(conn, question_id, content if stay else None)
        total = len(list_reference_versions(conn, question_id))
    if result == "empty":
        return redirect(_version_back(
            detail, question_id, stay, "reference",
            error="还没有参考答案内容，先写点东西再持久化。"))
    if result == "same":
        return redirect(_version_back(
            detail, question_id, stay, "reference",
            note="当前参考答案与最新版本一致，没有重复记录。"))
    return redirect(_version_back(
        detail, question_id, stay, "reference",
        note=f"已持久化为 v{total}，之后修改参考答案不会影响这个版本。"))


@app.post("/questions/{question_id}/reference/versions/{version_id}/apply")
def reference_version_apply(question_id: int, version_id: int,
                            detail: str = Form(""), stay: int = 0):
    """用版本内容覆盖当前参考答案；版本本身原样保留，之后还能再覆盖回来。"""
    with db() as conn:
        result = apply_reference_version(conn, question_id, version_id)
    if result == "missing":
        return redirect(_version_back(
            detail, question_id, stay, "reference",
            error="这个版本不存在或已被删除。"))
    if result == "same":
        return redirect(_version_back(
            detail, question_id, stay, "reference",
            note="当前参考答案已经是这个版本的内容，没有改动。"))
    return redirect(_version_back(
        detail, question_id, stay, "reference",
        note="已用该版本覆盖当前参考答案，版本本身保持不变。"))


@app.post("/questions/{question_id}/reference/versions/{version_id}/delete")
def reference_version_delete(question_id: int, version_id: int,
                             detail: str = Form(""), stay: int = 0):
    """删掉一个版本；当前参考答案不受影响。"""
    with db() as conn:
        deleted = delete_reference_version(conn, question_id, version_id)
    if not deleted:
        return redirect(_version_back(
            detail, question_id, stay, "reference",
            error="这个版本不存在或已被删除。"))
    return redirect(_version_back(
        detail, question_id, stay, "reference",
        note="已删除该版本，当前参考答案不受影响。"))


# ---------- 参考答案辩论：对答案本身提问 / 质疑，只有「质疑成立」才改答案 ----------

def _apply_reference_debate(conn, question_id: int, result) -> bool:
    """把「质疑成立」的改写内容写回 reference_answers，返回是否真的换了内容。

    参考答案没有分数和评语，改的就是正文本身。思考过程只解释「上一次生成时
    怎么想的」，正文被换了就清掉，否则页面上会挂一段和当前内容对不上的思考。
    生成方 / 模型保持原样：这里记的是这份答案最初由谁写的。
    """
    row = get_reference_answer(conn, question_id)
    if row is None:
        return False
    content = clean_empty_headings(result.content.strip())
    if not content:
        return False
    changed = (row["content"] or "") != content
    if not changed:
        return False
    conn.execute(
        "UPDATE reference_answers SET content = ?, reasoning = '', updated_at = ? "
        "WHERE question_id = ?",
        (content, now(), question_id),
    )
    return True


class ReferenceDebateIn(BaseModel):
    content: str = ""
    # 思考模式：按轮开关，前端随本轮发言一起下发；只影响这一轮的辩论
    thinking: bool = False


@app.post("/ai-config/tts/settings")
async def ai_tts_settings_save(request: Request):
    """保存语音播报设置。这个能力不调大模型，保存不会产生费用。"""
    form = await request.form()
    with db() as conn:
        saved = tts_service.save_settings(conn, {key: form.get(key) for key in form.keys()})
    note = (f"已保存：{tts_service.ENGINE_LABELS.get(saved['engine'], '自动')}"
            f" · {tts_service.voice_label(saved['edge_voice'])}")
    return RedirectResponse(f"/ai-config/tts?{urlencode({'note': note})}", status_code=303)


@app.post("/ai-config/tts/cache/clear")
def ai_tts_cache_clear():
    """清空合成缓存：换音色/改答案之后旧文件就没用了，随时可以删。"""
    count = tts_service.clear_cache()
    return RedirectResponse(
        f"/ai-config/tts?{urlencode({'note': f'已清理 {count} 段缓存'})}",
        status_code=303,
    )


# 一次朗读最多送多少段 / 多少字：防止有人把整本书贴进来合成
TTS_MAX_SEGMENTS = 60
TTS_MAX_CHARS = 12000
_TTS_VOICE_RE = re.compile(r"^[a-zA-Z]{2,3}-[A-Za-z0-9-]{2,24}Neural$")
_TTS_RATE_RE = re.compile(r"^[+-]\d{1,3}%$")


@app.post("/tts/build")
async def tts_build(request: Request):
    """整篇合成：逐段合成后拼成一个 mp3，返回一条可直接拖动的音轨。

    这是业界常规做法——对外只给一个完整音频文件，播放、拖动、缓存复用都由
    这个文件负责，前端不需要做分段调度。段落信息（字符数）另外返回，前端按
    字数比例算出各段的起始时间，用来在进度条上标刻度、点段落跳转。

    命中整篇缓存时瞬间返回；否则逐段合成（单段缓存仍然有效，重复段不重合成）。
    """
    try:
        payload = await request.json()
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="请求体不是合法 JSON")
    texts = payload.get("texts") or []
    engine = (payload.get("engine") or "edge").strip()
    if engine not in tts_service.SERVER_ENGINES:
        engine = "edge"
    voice = (payload.get("voice") or "").strip()
    rate = (payload.get("rate") or "+0%").strip()
    if not isinstance(texts, list) or not texts:
        raise HTTPException(status_code=400, detail="没有要合成的文本")
    segments = [str(t or "").strip() for t in texts][:TTS_MAX_SEGMENTS]
    segments = [t for t in segments if t]
    if not segments:
        raise HTTPException(status_code=400, detail="没有要合成的文本")
    total_chars = sum(len(t) for t in segments)
    if total_chars > TTS_MAX_CHARS:
        raise HTTPException(status_code=400, detail="这段内容太长了，先只念一部分")

    # qwen 走 DashScope 原生接口：音色和模型都取自「语音播报」页的设置，
    # 连接信息引用「全局配置」，不在这个请求里传 Key
    provider = None
    model = ""
    if engine == "qwen":
        with db() as conn:
            settings = tts_service.load_settings(conn)
        # 试听时前端会传当前选中的音色（还没保存），所以以请求里的为准
        voice = (payload.get("voice") or "").strip() or settings["qwen_voice"]
        if voice not in tts_service.QWEN_VOICE_IDS:
            raise HTTPException(status_code=400, detail="这个 qwen 音色不在可用列表中")
        model = settings["qwen_model"]
        rate = ""
        if not settings["qwen_provider_id"]:
            raise HTTPException(status_code=400,
                                detail="还没选全局配置：到「AI 配置 → 语音播报」里选一个再试")
        provider = get_provider(int(settings["qwen_provider_id"]))
        if provider is None:
            raise HTTPException(status_code=400, detail="选中的全局配置不存在了，重新选一个")
        if not (provider.get("base_url") or "").strip() or not (provider.get("api_key") or "").strip():
            raise HTTPException(status_code=400, detail="全局配置缺接口地址或 API Key")
    else:
        if not _TTS_VOICE_RE.match(voice):
            raise HTTPException(status_code=400, detail="音色名称不合法")
        if not _TTS_RATE_RE.match(rate):
            raise HTTPException(status_code=400, detail="语速参数不合法")

    def sse():
        total = len(segments)
        name = tts_service.full_audio_name(segments, voice, rate, engine)
        cached = tts_service.resolve_audio(name) is not None
        yield _sse_event("progress", {"i": 0, "total": total, "cached": cached})
        if cached:
            yield _sse_event("ready", {
                "url": f"/tts/audio/{name}",
                "chars": total_chars,
                "cached": True,
                "engine": engine,
                "blocks": [{"chars": len(t)} for t in segments],
            })
            return

        parts = [b""] * len(segments)
        # 并发合成：6 段串行要 9 秒左右，等太久用户会以为卡死；而且拖到那时
        # 浏览器的「用户触发」已经过期，自动播放会被拦。4 路并发把等待压到 3 秒内。
        with ThreadPoolExecutor(max_workers=min(4, len(segments))) as pool:
            if engine == "qwen":
                futures = {
                    pool.submit(tts_service.synthesize_qwen, text, voice,
                                provider["base_url"], provider["api_key"], model): idx
                    for idx, text in enumerate(segments)
                }
            else:
                futures = {
                    pool.submit(tts_service.synthesize_edge, text, voice, rate): idx
                    for idx, text in enumerate(segments)
                }
            finished = 0
            for future in as_completed(futures):
                idx = futures[future]
                try:
                    result = future.result()
                except tts_service.TTSError as exc:
                    yield _sse_event("error", {"error": str(exc)})
                    return
                parts[idx] = result if engine == "qwen" else result[0]
                finished += 1
                yield _sse_event("progress", {"i": finished, "total": total, "cached": False})
        # WAV 每段都有 RIFF 头，必须拆开重拼；mp3 是纯帧序列，直接字节相接
        blob = tts_service.wav_concat(parts) if engine == "qwen" else b"".join(parts)
        if not blob:
            yield _sse_event("error", {"error": "合成结果为空"})
            return
        tts_service.save_full(name, blob)
        yield _sse_event("ready", {
            "url": f"/tts/audio/{name}",
            "chars": total_chars,
            "cached": False,
            "engine": engine,
            "blocks": [{"chars": len(t)} for t in segments],
        })

    return StreamingResponse(
        sse(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/tts/prepare")
async def tts_prepare(request: Request):
    """把前端切好的句子逐段合成 mp3，用 SSE 边合成边下发。

    为什么逐段下发：一份参考答案 6~10 句，全部合成完要好几秒。第一段回来就能
    开播，后面的边播边到；命中缓存的段几乎不花时间。
    """
    try:
        payload = await request.json()
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="请求体不是合法 JSON")
    texts = payload.get("texts") or []
    voice = (payload.get("voice") or "").strip()
    rate = (payload.get("rate") or "+0%").strip()
    if not isinstance(texts, list) or not texts:
        raise HTTPException(status_code=400, detail="没有要合成的文本")
    segments = [str(t or "").strip() for t in texts][:TTS_MAX_SEGMENTS]
    segments = [t for t in segments if t]
    if not segments:
        raise HTTPException(status_code=400, detail="没有要合成的文本")
    if sum(len(t) for t in segments) > TTS_MAX_CHARS:
        raise HTTPException(status_code=400, detail="这段内容太长了，先只念一部分")
    if not _TTS_VOICE_RE.match(voice):
        raise HTTPException(status_code=400, detail="音色名称不合法")
    if not _TTS_RATE_RE.match(rate):
        raise HTTPException(status_code=400, detail="语速参数不合法")

    def sse():
        index = 0
        chars = 0
        for src, text in enumerate(segments):
            # 前端一句一般在 300 字以内；这里再兜一层 600 字硬上限（多数 TTS 的上限）
            for piece in tts_service.split_long(text, tts_service.SEGMENT_HARD_LIMIT):
                try:
                    name = tts_service.audio_name(piece, voice, rate)
                    _, cached = tts_service.ensure_audio(piece, voice, rate)
                except tts_service.TTSError as exc:
                    yield _sse_event("error", {"error": str(exc)})
                    return
                chars += len(piece)
                yield _sse_event("seg", {
                    "i": index, "src": src,
                    "url": f"/tts/audio/{name}",
                    "chars": len(piece), "cached": cached,
                })
                index += 1
        yield _sse_event("done", {"segments": index, "chars": chars})

    return StreamingResponse(
        sse(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/tts/audio/{name}")
def tts_audio(name: str):
    """取合成好的 mp3。文件名是内容哈希，可以放心长缓存。"""
    path = tts_service.resolve_audio(name)
    if path is None:
        raise HTTPException(status_code=404, detail="音频不存在或已清理")
    return FileResponse(
        path,
        media_type="audio/wav" if path.suffix == ".wav" else "audio/mpeg",
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


@app.post("/questions/{question_id}/reference/debate/stream")
def reference_debate_stream(question_id: int, body: ReferenceDebateIn):
    """参考答案辩论一轮：SSE 流式回传 AI 的回应，done 事件带结论和是否改了答案。

    结论三种：explain（只解释）、accept（质疑成立并改写答案）、reject
    （质疑不成立）。explain / reject 绝不碰 reference_answers；accept 但改写内容
    为空时整轮作废、不落库，用户消息也回滚。
    """
    content = (body.content or "").strip()
    if not content:
        return {"ok": False, "error": "先写下你的疑问或质疑"}
    if len(content) > MAX_REFERENCE_DEBATE_CHARS:
        return {"ok": False, "error": f"内容太长了（最多 {MAX_REFERENCE_DEBATE_CHARS} 字）"}
    think = bool(body.thinking) and supports_thinking("reference_answer_debate")

    with db() as conn:
        row = conn.execute(
            """
            SELECT q.id, q.title, m.name AS category_name, a.content AS answer_content,
                   r.content AS reference_content
            FROM questions q JOIN modules m ON m.id = q.module_id
            LEFT JOIN answers a ON a.question_id = q.id
            LEFT JOIN reference_answers r ON r.question_id = q.id
            WHERE q.id = ?
            """,
            (question_id,),
        ).fetchone()
        if row is None:
            return {"ok": False, "error": "题目不存在"}
        if row["reference_content"] is None:
            return {"ok": False, "error": "这道题还没有参考答案，先生成或填写一份再来辩论"}
        history = [
            {"role": m["role"], "content": m["content"], "verdict": m["verdict"]}
            for m in conn.execute(
                "SELECT role, content, verdict FROM reference_answer_debates "
                "WHERE question_id = ? ORDER BY id",
                (question_id,),
            )
        ]
        user_created = now()
        user_msg_id = conn.execute(
            "INSERT INTO reference_answer_debates "
            "(question_id, role, content, created_at) VALUES (?, 'user', ?, ?)",
            (question_id, content, user_created),
        ).lastrowid

    answer_content = row["answer_content"] or ""
    reference_content = row["reference_content"] or ""

    def rollback():
        with db() as conn:
            conn.execute("DELETE FROM reference_answer_debates WHERE id = ?",
                         (user_msg_id,))

    def sse():
        try:
            try:
                cfgs = resolve_configs("reference_answer_debate")
                messages = build_reference_debate_messages(
                    row["title"], row["category_name"], answer_content,
                    reference_content, history, content,
                )
            except AIError as exc:
                rollback()
                yield _sse_event("error", {"error": str(exc)})
                return

            gen = None
            try:
                gen = stream_reference_debate_turn(messages, cfgs, thinking=think)
                while True:
                    try:
                        event = next(gen)
                    except StopIteration as stop:
                        result = stop.value
                        break
                    kind = event["type"]
                    yield _sse_event("reasoning" if kind == "reasoning" else "delta",
                                     {"t": event["text"]})
            except GeneratorExit:
                # 客户端中途断开：本轮没有结论，回滚用户消息保持对话一致
                if gen is not None:
                    gen.close()
                rollback()
                raise
            except AIError as exc:
                rollback()
                yield _sse_event("error", {"error": str(exc)})
                return

            with db() as conn:
                changed = False
                if result.changed:
                    changed = _apply_reference_debate(conn, question_id, result)
                ai_created = now()
                conn.execute(
                    "INSERT INTO reference_answer_debates "
                    "(question_id, role, content, verdict, changed, model, reasoning, "
                    " created_at) VALUES (?, 'assistant', ?, ?, ?, ?, ?, ?)",
                    (question_id, result.reply, result.verdict, 1 if changed else 0,
                     result.model, result.reasoning, ai_created),
                )
            yield _sse_event("done", {
                "reply": result.reply,
                "verdict": result.verdict,
                "verdict_label": DEBATE_VERDICT_LABELS.get(result.verdict, result.verdict),
                "changed": changed,
                "reasoning": result.reasoning,
                "model": result.model or "",
                "created_at": ai_created,
                "user_created_at": user_created,
            })
        finally:
            pass

    return StreamingResponse(
        sse(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/questions/{question_id}/reference/debate/clear")
def reference_debate_clear(question_id: int, back: str = Form("")):
    """清空这道题的参考答案辩论记录；参考答案内容不动。"""
    with db() as conn:
        if get_question(conn, question_id) is None:
            return redirect("/")
        conn.execute("DELETE FROM reference_answer_debates WHERE question_id = ?",
                     (question_id,))
    return redirect(safe_back(back, f"/questions/{question_id}"))


# ---------- 简历问答：导入简历 → AI 出题草稿 → 编辑后加入题库 ----------

RESUME_FILES_DIR = ROOT / "data" / "files" / "resumes"


def get_resume(conn, resume_id: int):
    return conn.execute("SELECT * FROM resumes WHERE id = ?", (resume_id,)).fetchone()


def get_resume_question(conn, rq_id: int):
    return conn.execute("SELECT * FROM resume_questions WHERE id = ?", (rq_id,)).fetchone()


def get_resume_chat(conn, resume_id: int) -> list:
    return conn.execute(
        "SELECT * FROM resume_chat_messages WHERE resume_id = ? ORDER BY id",
        (resume_id,),
    ).fetchall()


def _run_resume_extraction(conn, resume_id: int) -> None:
    """解析简历文本写回该行。失败只记录 status/error，原始件保留，可重新解析。"""
    row = conn.execute("SELECT * FROM resumes WHERE id = ?", (resume_id,)).fetchone()
    if row is None:
        return
    ts = now()
    try:
        if row["source_type"] == "pdf":
            content, meta = extract_pdf(ROOT / row["file_path"])
        else:
            content, meta = extract_html_file(ROOT / row["file_path"])
    except KnowledgeError as exc:
        conn.execute(
            "UPDATE resumes SET status = 'failed', error = ?, updated_at = ? WHERE id = ?",
            (str(exc), ts, resume_id),
        )
    except Exception as exc:  # 未预期异常也收敛为解析失败，不让上传接口 500
        conn.execute(
            "UPDATE resumes SET status = 'failed', error = ?, updated_at = ? WHERE id = ?",
            (f"{type(exc).__name__}: {exc}"[:200], ts, resume_id),
        )
    else:
        conn.execute(
            "UPDATE resumes SET status = 'ready', error = '', content = ?, meta = ?, updated_at = ? WHERE id = ?",
            (content, json.dumps(meta, ensure_ascii=False), ts, resume_id),
        )


@app.get("/resumes")
def resume_list_page(request: Request):
    """简历列表：每行一份简历，点进去预览简历并管理 AI 出的题。"""
    with db() as conn:
        resumes = conn.execute(
            """
            SELECT r.*, COUNT(rq.id) AS total,
                   SUM(CASE WHEN rq.question_id IS NOT NULL THEN 1 ELSE 0 END) AS added
            FROM resumes r
            LEFT JOIN resume_questions rq ON rq.resume_id = r.id
            GROUP BY r.id
            ORDER BY r.updated_at DESC, r.id DESC
            """
        ).fetchall()
    return page(request, "resume_list.html", resumes=resumes)


@app.post("/resumes/upload")
async def resume_upload(file: UploadFile = File(None)):
    filename = Path(file.filename or "").name if file else ""
    parts = filename.lower().rsplit(".", 1)
    ext = parts[1] if len(parts) == 2 else ""
    if ext not in ("html", "htm", "pdf"):
        return redirect("/resumes")
    source_type = "pdf" if ext == "pdf" else "html"
    with db() as conn:
        # 先落库拿到 id，再落盘到 data/files/resumes/<id>/source.<type>
        ts = now()
        cur = conn.execute(
            "INSERT INTO resumes (name, source_type, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (filename, source_type, ts, ts),
        )
        resume_id = cur.lastrowid
        dest_dir = RESUME_FILES_DIR / str(resume_id)
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"source.{source_type}"

        size = 0
        overflow = False
        with dest.open("wb") as out:
            while True:
                chunk = await file.read(1 << 20)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_FILE_BYTES:
                    overflow = True
                    break
                out.write(chunk)
        if overflow or size == 0:
            shutil.rmtree(dest_dir, ignore_errors=True)
            conn.execute("DELETE FROM resumes WHERE id = ?", (resume_id,))
            return redirect("/resumes")
        conn.execute(
            "UPDATE resumes SET file_path = ?, file_size = ? WHERE id = ?",
            (dest.relative_to(ROOT).as_posix(), size, resume_id),
        )
        _run_resume_extraction(conn, resume_id)
    return redirect("/resumes")


def render_resume_detail(request: Request, resume_id: int, error: str = ""):
    with db() as conn:
        current = get_resume(conn, resume_id)
        if current is None:
            return redirect("/resumes")
        categories = load_categories(conn)
        questions = conn.execute(
            "SELECT * FROM resume_questions WHERE resume_id = ? ORDER BY id",
            (resume_id,),
        ).fetchall()
    pending_count = sum(1 for q in questions if q["question_id"] is None)
    edit_id = request.query_params.get("edit", "")
    add_id = request.query_params.get("add", "")
    return page(
        request, "resume_detail.html",
        current=current, categories=categories, questions=questions,
        pending_count=pending_count, added_count=len(questions) - pending_count,
        error=error, back=f"/resumes/{resume_id}",
        edit_id=int(edit_id) if edit_id.isdigit() else 0,
        add_id=int(add_id) if add_id.isdigit() else 0,
    )


@app.get("/resumes/{resume_id}")
def resume_detail_page(request: Request, resume_id: int):
    return render_resume_detail(request, resume_id)


@app.get("/resumes/{resume_id}/file")
def resume_file(resume_id: int):
    with db() as conn:
        item = get_resume(conn, resume_id)
    if item is None or not item["file_path"]:
        return redirect(f"/resumes/{resume_id}")
    path = ROOT / item["file_path"]
    if not path.is_file():
        return redirect(f"/resumes/{resume_id}")
    if item["source_type"] == "pdf":
        return FileResponse(path, media_type="application/pdf")
    # 上传的 HTML 在 iframe 沙箱里展示：CSP 禁掉脚本，只保留样式和图片，
    # 防止简历文件里夹带的代码在站内运行
    headers = {
        "Content-Security-Policy":
            "default-src 'none'; style-src 'unsafe-inline' data: http: https:; "
            "img-src data: http: https:; font-src data: http: https:"
    }
    return FileResponse(path, media_type="text/html", headers=headers)


@app.get("/resumes/{resume_id}/content")
def resume_content_page(request: Request, resume_id: int):
    """解析文本预览：看简历放进聊天上下文（system 的「## 简历全文」段）的原文形式。"""
    with db() as conn:
        current = get_resume(conn, resume_id)
        if current is None:
            return redirect("/resumes")
    return page(request, "resume_content.html", current=current)


@app.post("/resumes/{resume_id}/refresh")
def resume_refresh(resume_id: int):
    with db() as conn:
        if get_resume(conn, resume_id) is None:
            return redirect("/resumes")
        _run_resume_extraction(conn, resume_id)
    return redirect(f"/resumes/{resume_id}")


@app.get("/resumes/{resume_id}/quiz")
def resume_quiz_page(request: Request, resume_id: int):
    """AI 面试对话窗口：候选人主动开场，面试官逐题提问，题目自动存为草稿。"""
    with db() as conn:
        current = get_resume(conn, resume_id)
        if current is None:
            return redirect("/resumes")
        messages = get_resume_chat(conn, resume_id)
        usage = _last_chat_usage(conn, "resume_chat_messages", "resume_id", resume_id)
        context_window = get_context_window("resume_quiz")
        messages = _messages_with_billing(conn, messages, "resume_quiz", context_window)
    return page(request, "resume_quiz.html", current=current, messages=messages,
                usage=usage, context_window=context_window)


class QuizSendIn(BaseModel):
    content: str = ""
    turn_id: str = ""     # 客户端生成本轮 id，停止接口按它找到并撤销这一轮
    thinking: bool = False  # 本轮是否开深度思考（聊天框旁的按钮决定，逐轮下发）
    # 知识总结 AI 问答的召回策略、模式与检索数量。
    # chat_mode: retrieval=检索模式（不调模型，只返回题目入口）/ qa=问答模式（调模型回答）
    # mode: full / vector / keyword / hybrid / none（仅问答模式）；answer 保留兼容旧请求（无 chat_mode 时据此推断）
    mode: str = "full"
    answer: bool = True
    chat_mode: str = ""
    top_k: int = 0   # 0 / 缺省 = 未指定（按会话上次的数量；没有则默认 TOP5）


def _sse_event(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _normalize_turn_id(raw: str) -> str:
    raw = (raw or "").strip()
    return raw[:64] or uuid.uuid4().hex


def _last_chat_usage(conn, table: str, key_col: str, key_val: int) -> dict | None:
    """最近一条 assistant 消息的 token 用量（聊天页上下文指示用）；没有就返回 None。"""
    row = conn.execute(
        f"SELECT prompt_tokens, completion_tokens FROM {table} "
        f"WHERE {key_col} = ? AND role = 'assistant' ORDER BY id DESC LIMIT 1",
        (key_val,),
    ).fetchone()
    if row is None or not (row["prompt_tokens"] or row["completion_tokens"]):
        return None
    return {
        "prompt_tokens": row["prompt_tokens"] or 0,
        "completion_tokens": row["completion_tokens"] or 0,
        "total_tokens": (row["prompt_tokens"] or 0) + (row["completion_tokens"] or 0),
    }


def _billing_for_reply(reply: dict, capability: str) -> dict:
    """按本轮真实 usage 与实际连上的模型生成计费快照。

    失败只记 warning 返回空 dict——计费展示不能影响回答本身落库。
    """
    try:
        norm = usage_service.normalize_usage(reply.get("usage"))
        model = reply.get("model") or ""
        base_url = reply.get("base_url") or ""
        if not model:
            try:
                cfgs = resolve_configs(capability)
                if cfgs:
                    base_url, _, model = cfgs[0]
            except AIError:
                pass
        with db() as conn:
            return usage_service.build_billing(
                conn, capability=capability, model=model, base_url=base_url,
                prompt_tokens=norm["prompt_tokens"],
                completion_tokens=norm["completion_tokens"],
                cache_hit_tokens=norm["cache_hit_tokens"],
                cache_miss_tokens=norm["cache_miss_tokens"],
                cache_reported=norm["cache_reported"],
                context_window=get_context_window(capability),
            )
    except Exception:  # noqa: BLE001
        log.warning("生成本轮计费快照失败", exc_info=True)
        return {}


def _billing_json(reply: dict) -> str:
    bill = reply.get("billing") or {}
    return json.dumps(bill, ensure_ascii=False) if bill else ""


def _messages_with_billing(conn, messages, capability: str,
                           context_window: int) -> list[dict]:
    """消息行转 dict，并给 assistant 消息补上计费快照供页面渲染。

    新消息直接用落库时的 billing 快照；老消息没有快照但有 token 用量时，
    按当前单价估算（缓存明细未知按全部未命中），弹层会注明是估算值。
    """
    model = ""
    try:
        cfgs = resolve_configs(capability)
        if cfgs:
            model = cfgs[0][2]
    except AIError:
        pass
    out = []
    for msg in messages:
        row = dict(msg)
        bill = {}
        if row.get("role") == "assistant":
            raw = row.get("billing") or ""
            if raw:
                try:
                    bill = json.loads(raw)
                except (TypeError, ValueError):
                    bill = {}
            if not bill and (row.get("prompt_tokens") or row.get("completion_tokens")):
                bill = usage_service.build_billing(
                    conn, capability=capability, model=model,
                    prompt_tokens=row.get("prompt_tokens") or 0,
                    completion_tokens=row.get("completion_tokens") or 0,
                    cache_reported=False, context_window=context_window,
                    estimated=True,
                )
            row["billing_json"] = (json.dumps(bill, ensure_ascii=False) if bill else "")
            raw_recall = row.get("recall") or ""
            recall = {}
            if raw_recall:
                try:
                    recall = json.loads(raw_recall)
                except (TypeError, ValueError):
                    recall = {}
            row["recall"] = recall if isinstance(recall, dict) else {}
        out.append(row)
    return out


def _chat_turn_sse(*, turn_id: str, user_msg_id: int, capability: str,
                   build, store, thinking: bool = False,
                   retrieve=None, direct=None, on_drop=None,
                   status=None) -> StreamingResponse:
    """一轮聊天回复的 SSE 外壳（知识问答 / 简历询问 / 知识总结问答共用）。

    调用方已经把用户消息乐观落库，这里负责：解析配置并拼上下文（build）、
    流式下发 say 的增量与思考段、结束后落库回复（store）。build() 抛 AIError
    （如能力还没配置）或模型调用失败时，删掉本轮用户消息并下发 error 事件，
    保证库里的对话始终是完整的 user/assistant 对。

    用户点停止、或中途断开时不删提问：把已经下发的正文拼起来交给
    store(reply, partial=True) 落库，刷新后半截回答仍在。partial=True 只写
    回答本身，不产生题目草稿这类副产物。若断开时还没有任何正文（例如还在
    召回阶段），也保留提问并补一条占位回答，绝不让这一轮从对话里消失。

    store(reply) 返回要附加到 done 事件的数据（如 question_saved），聊天页
    据此提示「已沉淀草稿」这类副产物。

    status：str 或 callable，在召回前先下发一条 status 事件，更新界面上的
    「正在思考…」提示（如首次向量召回需要本地编码题目）。
    retrieve() -> (pre_events, meta)：在拼上下文/调模型前执行（如 RAG 召回），
    pre_events 是先行下发的 SSE 事件（如 recall），meta 会并入本轮 reply
    （如 recall 引用），落库与 done 事件都能带上。
    direct() -> reply：不走模型的路径（如关闭回答只返回召回题目），先落库再
    下发 recall/done；此时不解析模型配置、不调用 stream_turn。
    on_drop(conn)：失败回滚用户消息后在同一事务里清理附加状态（如首轮选定的
    召回模式）。
    """
    turn = chat_turn.register(_normalize_turn_id(turn_id))
    partial_say: list[str] = []
    partial_reasoning: list[str] = []
    turn_meta: dict = {}

    def drop_user_message():
        with db() as conn:
            conn.execute("DELETE FROM qa_chat_messages WHERE id = ?", (user_msg_id,))
            if on_drop is not None:
                try:
                    on_drop(conn)
                except Exception:  # noqa: BLE001
                    log.exception("回滚本轮附加状态失败")

    STOPPED_EMPTY_REPLY = "（已停止生成，本轮没有输出）"

    def finish_stopped() -> bool:
        """停止 / 断连收尾：有正文存正文，一个字都没生成也存占位回答。

        提问永远不删：刷新后仍能看到这一轮，不会出现「上下文凭空消失」。
        返回是否已落库。
        """
        say = "".join(partial_say).strip() or STOPPED_EMPTY_REPLY
        reply = {"say": say, "question": "", "done": False,
                 "reasoning": "".join(partial_reasoning), "usage": None,
                 "billing": {}, **turn_meta}
        try:
            turn.store_now(lambda: store(reply, partial=True))
            return True
        except Exception:      # 收尾失败也不该把停止请求变成 500
            log.exception("保存停止时的回复失败")
            return False

    def done_payload(reply: dict, saved) -> dict:
        return {
            "reply": reply["say"],
            "reasoning": (reply.get("reasoning") or "").strip(),
            "usage": reply.get("usage"),
            "billing": reply.get("billing") or {},
            "recall": reply.get("recall") or {},
            **(saved or {}),
        }

    def sse():
        stored = False
        try:
            reply = None
            pre_events: list[tuple[str, dict]] = []
            try:
                if status is not None:
                    msg = status() if callable(status) else status
                    if msg:
                        yield _sse_event("status", {"t": msg})
                if retrieve is not None:
                    pre_events, meta = retrieve()
                    turn_meta.update(meta or {})
                if direct is not None:
                    # 不调用模型的路径（如 RAG 关闭回答：只返回召回题目）
                    reply = direct()
                    reply.update(turn_meta)
                    reply.setdefault("billing", {})
                    reply.setdefault("usage", None)
                else:
                    cfgs = resolve_configs(capability)
                    messages = build()
            except AIError as exc:
                drop_user_message()
                yield _sse_event("error", {"error": str(exc)})
                return

            if reply is not None:
                # 先落库再下发事件：即使客户端在写回前断开，刷新后仍是完整的一轮
                saved = turn.finish(lambda: store(reply))
                if saved is None:
                    # 检索期间点了停止但结果已经出来：照样落库，避免留下没有回答的提问
                    saved = turn.store_now(lambda: store(reply))
                if saved is None:
                    yield _sse_event("stopped", {})
                    return
                stored = True
                for ev_name, ev_payload in pre_events:
                    yield _sse_event(ev_name, ev_payload)
                yield _sse_event("done", done_payload(reply, saved))
                return

            for ev_name, ev_payload in pre_events:
                yield _sse_event(ev_name, ev_payload)

            try:
                # stream_turn：yield (kind, 文本)，kind 为 say / reasoning；
                # 返回最终解析结果（漂移时自动重试/降级）
                gen = stream_turn(messages, cfgs, thinking=thinking,
                                  capability=capability)
                while True:
                    try:
                        kind, text = next(gen)
                    except StopIteration as st:
                        reply = st.value
                        break
                    if turn.cancelled:
                        gen.close()
                        stored = finish_stopped()
                        yield _sse_event("stopped", {})
                        return
                    if kind == "reasoning":
                        partial_reasoning.append(text)
                        yield _sse_event("reasoning", {"t": text})
                    else:
                        partial_say.append(text)
                        yield _sse_event("delta", {"t": text})
            except GeneratorExit:
                # 客户端中途断开：已生成的部分照样留着，刷新后还能看到
                stored = finish_stopped()
                raise
            except AIError as exc:
                if turn.cancelled:      # 停止先到、错误后到：按停止收尾
                    stored = finish_stopped()
                    yield _sse_event("stopped", {})
                    return
                drop_user_message()
                yield _sse_event("error", {"error": str(exc)})
                return

            reply["billing"] = _billing_for_reply(reply, capability)
            reply.update(turn_meta)
            saved = turn.finish(lambda: store(reply))
            if saved is None:
                # 停止信号和生成完成撞在一起：回答已经完整生成，照样落库
                saved = turn.store_now(lambda: store(reply))
                if saved is None:
                    yield _sse_event("stopped", {})
                    return
                stored = True
                yield _sse_event("stopped", {})
                return
            stored = True
            yield _sse_event("done", done_payload(reply, saved))
        except GeneratorExit:
            # 召回阶段 / 下发引用时断连：提问保留并补占位回答，别让这一轮消失
            if not stored:
                finish_stopped()
            raise
        finally:
            chat_turn.unregister(turn)

    return StreamingResponse(
        sse(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/resumes/{resume_id}/quiz/send")
def resume_quiz_send(resume_id: int, body: QuizSendIn):
    """候选人发一条消息：用户消息先落库，面试官回复以 SSE 流式返回。

    delta 事件外发 say 的增量文本；模型回完后解析完整 JSON，回复与题目
    草稿落库，done 事件带上最终气泡内容（say 没带问题时补上题干，保证
    聊天里看得到题）。中途失败回滚用户消息并发 error 事件；用户点停止时
    保留提问，把已经说出来的半截回答落库。
    """
    content = clean_empty_headings(body.content.strip())[:MAX_USER_CHARS]
    with db() as conn:
        resume = get_resume(conn, resume_id)
        if resume is None:
            return {"ok": False, "error": "简历不存在"}
        if not content:
            return {"ok": False, "error": "消息内容为空"}
        if resume["status"] != "ready" or not resume["content"].strip():
            return {"ok": False, "error": "简历还没有解析出文本内容，无法进行面试"}
        history = [
            {"role": m["role"], "content": m["content"]}
            for m in get_resume_chat(conn, resume_id)
        ]
        cur = conn.execute(
            "INSERT INTO resume_chat_messages (resume_id, role, content, created_at) "
            "VALUES (?, 'user', ?, ?)",
            (resume_id, content, now()),
        )
        user_msg_id = cur.lastrowid

    turn = chat_turn.register(_normalize_turn_id(body.turn_id))
    partial_say: list[str] = []

    def save_partial():
        """停止收尾：面试官已经说出来的半截话照样落库，刷新后还在。"""
        say = "".join(partial_say).strip()
        if not say:
            return

        def store_partial():
            with db() as conn:
                conn.execute(
                    "INSERT INTO resume_chat_messages "
                    "(resume_id, role, content, created_at) "
                    "VALUES (?, 'assistant', ?, ?)",
                    (resume_id, say, now()),
                )
                conn.execute("UPDATE resumes SET updated_at = ? WHERE id = ?",
                             (now(), resume_id))

        try:
            turn.store_now(store_partial)
        except Exception:      # 收尾失败也不该把停止请求变成 500
            log.exception("保存停止时的部分回答失败")

    def sse():
        try:
            try:
                cfgs = resolve_configs("resume_quiz")
                messages = build_messages(
                    resume["content"],
                    history + [{"role": "user", "content": content}],
                    budget_tokens=get_context_window("resume_quiz"),
                )
            except AIError as exc:
                with db() as conn:
                    conn.execute("DELETE FROM resume_chat_messages WHERE id = ?", (user_msg_id,))
                yield _sse_event("error", {"error": str(exc)})
                return

            try:
                # stream_turn：yield (kind, 文本)，kind 为 say / reasoning；
                # 返回最终解析结果（漂移时自动重试/降级）；
                # 面试出题调高采样温度，让开场切入点和提问路线每次都不一样。
                # 出题不开思考模式，reasoning 事件理论上不会出现，忽略即可。
                gen = stream_turn(messages, cfgs, temperature=0.8)
                while True:
                    try:
                        kind, text = next(gen)
                    except StopIteration as st:
                        reply = st.value
                        break
                    if turn.cancelled:
                        gen.close()
                        save_partial()
                        yield _sse_event("stopped", {})
                        return
                    if kind == "say":
                        partial_say.append(text)
                        yield _sse_event("delta", {"t": text})
            except GeneratorExit:
                # 客户端中途断开：已生成的部分照样留着，刷新后还能看到
                save_partial()
                raise
            except AIError as exc:
                if turn.cancelled:      # 停止先到、错误后到：按停止收尾
                    save_partial()
                    yield _sse_event("stopped", {})
                    return
                with db() as conn:
                    conn.execute("DELETE FROM resume_chat_messages WHERE id = ?", (user_msg_id,))
                yield _sse_event("error", {"error": str(exc)})
                return

            usage = reply.get("usage") or {}
            # 题目本身就是本轮对话内容的一部分：say 没带问题时补上，保证聊天里看得到题
            stored = reply["say"]
            if reply["question"] and reply["question"] not in reply["say"]:
                stored = reply["say"] + "\n\n" + reply["question"]
            reply["billing"] = _billing_for_reply(reply, "resume_quiz")

            def store(partial=False):
                with db() as conn:
                    conn.execute(
                        "INSERT INTO resume_chat_messages (resume_id, role, content, "
                        "prompt_tokens, completion_tokens, billing, created_at) "
                        "VALUES (?, 'assistant', ?, ?, ?, ?, ?)",
                        (resume_id, stored, usage.get("prompt_tokens", 0) or 0,
                         usage.get("completion_tokens", 0) or 0,
                         _billing_json(reply), now()),
                    )
                    question_saved = False
                    if not partial and reply["question"] and conn.execute(
                        "SELECT id FROM resume_questions WHERE resume_id = ? AND title = ?",
                        (resume_id, reply["question"]),
                    ).fetchone() is None:
                        ts = now()
                        conn.execute(
                            "INSERT INTO resume_questions (resume_id, title, created_at, updated_at) "
                            "VALUES (?, ?, ?, ?)",
                            (resume_id, reply["question"], ts, ts),
                        )
                        question_saved = True
                    conn.execute("UPDATE resumes SET updated_at = ? WHERE id = ?",
                                 (now(), resume_id))
                return {"question_saved": question_saved}

            saved = turn.finish(store)
            if saved is None:      # 落库前用户点了停止：不写回复
                yield _sse_event("stopped", {})
                return
            yield _sse_event("done", {"reply": stored,
                                      "question_saved": saved["question_saved"],
                                      "done": reply["done"], "usage": reply.get("usage"),
                                      "billing": reply.get("billing") or {}})
        finally:
            chat_turn.unregister(turn)

    return StreamingResponse(
        sse(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/resumes/{resume_id}/quiz/reset")
def resume_quiz_reset(resume_id: int):
    """重新开始：清空对话，由候选人重新开场；已问出的题目草稿保留。"""
    with db() as conn:
        if get_resume(conn, resume_id) is None:
            return redirect("/resumes")
        conn.execute("DELETE FROM resume_chat_messages WHERE resume_id = ?", (resume_id,))
    return redirect(f"/resumes/{resume_id}/quiz")


@app.post("/resumes/{resume_id}/quiz/stop")
def resume_quiz_stop(body: QuizSendIn):
    """停止本轮生成：置取消标记，生成器把已经生成的部分落库后收尾。"""
    return {"ok": True, "stopped": chat_turn.cancel(body.turn_id)}


# ---------- 简历询问 AI：复用知识问答的能力，以简历为上下文 ----------

def _get_or_create_resume_ask_session(conn, resume) -> int:
    """每份简历一个「询问 AI」会话，不存在则创建（空会话，由用户开场）。"""
    row = conn.execute(
        "SELECT id FROM qa_sessions WHERE resume_id = ?", (resume["id"],)
    ).fetchone()
    if row:
        return row["id"]
    ts = now()
    cur = conn.execute(
        "INSERT INTO qa_sessions (resume_id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
        (resume["id"], resume["name"], ts, ts),
    )
    return cur.lastrowid


@app.get("/resumes/{resume_id}/ask")
def resume_ask_page(request: Request, resume_id: int):
    """询问 AI 对话窗口：以简历全文为上下文，用户提问、AI 流式解答。"""
    with db() as conn:
        current = get_resume(conn, resume_id)
        if current is None:
            return redirect("/resumes")
        session_id = _get_or_create_resume_ask_session(conn, current)
        messages = get_qa_chat(conn, session_id)
        usage = _last_chat_usage(conn, "qa_chat_messages", "session_id", session_id)
        context_window = get_context_window("resume_ask")
        messages = _messages_with_billing(conn, messages, "resume_ask", context_window)
    return page(request, "resume_qa.html", current=current, messages=messages,
                usage=usage, context_window=context_window)


@app.post("/resumes/{resume_id}/ask/send")
def resume_ask_send(resume_id: int, body: QuizSendIn):
    """用户发一条提问：以简历全文为上下文，AI 回答以 SSE 流式返回。

    独立能力 resume_ask（配置与提示词均独立），流式协议与解析复用知识问答
    的实现，模型整理出的知识性问题题干存为该简历的面试题草稿；失败时回滚
    用户消息，用户点停止时保留提问与已生成的部分。
    """
    content = clean_empty_headings(body.content.strip())[:MAX_USER_CHARS]
    with db() as conn:
        resume = get_resume(conn, resume_id)
        if resume is None:
            return {"ok": False, "error": "简历不存在"}
        if not content:
            return {"ok": False, "error": "消息内容为空"}
        if resume["status"] != "ready" or not resume["content"].strip():
            return {"ok": False, "error": "简历还没有解析出文本内容，无法询问"}
        # 思考模式只给知识问答 / Agent / 知识总结问答，简历问答固定关闭
        thinking = False
        session_id = _get_or_create_resume_ask_session(conn, resume)
        history = [
            {"role": m["role"], "content": m["content"]}
            for m in get_qa_chat(conn, session_id)
        ]
        cur = conn.execute(
            "INSERT INTO qa_chat_messages (session_id, role, content, created_at) "
            "VALUES (?, 'user', ?, ?)",
            (session_id, content, now()),
        )
        user_msg_id = cur.lastrowid

    def build():
        return build_resume_ask_messages(
            history + [{"role": "user", "content": content}],
            resume_text=resume["content"],
            budget_tokens=get_context_window("resume_ask"),
        )

    def store(reply, partial=False):
        usage = reply.get("usage") or {}
        # 协议漂移（模型没按 JSON 收尾）时 question 会丢：用户消息本身是
        # 问句的话，兜底用原话做草稿题干，保证知识性问题不漏沉淀。
        # partial（用户中途停止）只留已经生成的正文档，不沉淀草稿。
        draft_title = "" if partial else (
            reply["question"] or _fallback_draft_title(content, reply))
        with db() as conn:
            conn.execute(
                "INSERT INTO qa_chat_messages (session_id, role, content, "
                "reasoning, prompt_tokens, completion_tokens, billing, created_at) "
                "VALUES (?, 'assistant', ?, ?, ?, ?, ?, ?)",
                (session_id, reply["say"], (reply.get("reasoning") or "").strip(),
                 usage.get("prompt_tokens", 0) or 0,
                 usage.get("completion_tokens", 0) or 0,
                 _billing_json(reply), now()),
            )
            question_saved = False
            if draft_title and conn.execute(
                "SELECT id FROM resume_questions WHERE resume_id = ? AND title = ?",
                (resume_id, draft_title),
            ).fetchone() is None:
                ts = now()
                conn.execute(
                    "INSERT INTO resume_questions "
                    "(resume_id, title, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?)",
                    (resume_id, draft_title, ts, ts),
                )
                question_saved = True
            conn.execute(
                "UPDATE qa_sessions SET updated_at = ? WHERE id = ?",
                (now(), session_id),
            )
        return {"question_saved": question_saved}

    return _chat_turn_sse(turn_id=body.turn_id, user_msg_id=user_msg_id,
                          capability="resume_ask", build=build, store=store,
                          thinking=thinking)


@app.post("/resumes/{resume_id}/ask/reset")
def resume_ask_reset(resume_id: int):
    """重新开始：清空对话，由用户重新开场；已沉淀的题目草稿保留。"""
    with db() as conn:
        if get_resume(conn, resume_id) is None:
            return redirect("/resumes")
        row = conn.execute(
            "SELECT id FROM qa_sessions WHERE resume_id = ?", (resume_id,)
        ).fetchone()
        if row:
            conn.execute("DELETE FROM qa_chat_messages WHERE session_id = ?", (row["id"],))
    return redirect(f"/resumes/{resume_id}/ask")


@app.post("/resumes/{resume_id}/ask/stop")
def resume_ask_stop(body: QuizSendIn):
    """停止本轮生成：置取消标记，生成器把已经生成的部分落库后收尾。"""
    return {"ok": True, "stopped": chat_turn.cancel(body.turn_id)}


@app.post("/resumes/questions/{rq_id}/update")
def resume_question_update(rq_id: int, title: str = Form(...)):
    title = clean_empty_headings(title.strip())
    with db() as conn:
        row = get_resume_question(conn, rq_id)
    if row is None or not title:
        return redirect(f"/resumes/{row['resume_id']}" if row else "/resumes")
    with db() as conn:
        conn.execute(
            "UPDATE resume_questions SET title = ?, updated_at = ? WHERE id = ?",
            (title, now(), rq_id),
        )
    return redirect(f"/resumes/{row['resume_id']}")


@app.post("/resumes/questions/{rq_id}/delete")
def resume_question_delete(rq_id: int):
    with db() as conn:
        row = get_resume_question(conn, rq_id)
        if row is None:
            return redirect("/resumes")
        conn.execute("DELETE FROM resume_questions WHERE id = ?", (rq_id,))
    return redirect(f"/resumes/{row['resume_id']}")


@app.post("/resumes/{resume_id}/add-bank")
def resume_add_bank(resume_id: int, category_id: int = Form(...), rq: int = Form(0),
                    set_title: str = Form("")):
    """草稿加入题库变成正式题目：rq 指定单道（行内按钮），不传则加入全部未加入的草稿。"""
    with db() as conn:
        if get_resume(conn, resume_id) is None:
            return redirect("/resumes")
        if get_category(conn, category_id) is None:
            return redirect(f"/resumes/{resume_id}")
        if rq:
            rows = conn.execute(
                "SELECT * FROM resume_questions WHERE resume_id = ? AND id = ? AND question_id IS NULL",
                (resume_id, rq),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM resume_questions WHERE resume_id = ? AND question_id IS NULL ORDER BY id",
                (resume_id,),
            ).fetchall()
        # 填了清单标题：这批题目挂到该清单下，同名清单复用同一行
        set_id = ensure_question_set(conn, set_title)
        ts = now()
        created_ids = []
        for row in rows:
            cur = conn.execute(
                "INSERT INTO questions (module_id, set_id, title, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (category_id, set_id, row["title"], ts, ts),
            )
            created_ids.append(cur.lastrowid)
            conn.execute(
                "UPDATE resume_questions SET question_id = ?, updated_at = ? WHERE id = ?",
                (cur.lastrowid, ts, row["id"]),
            )
    similarity_service.on_questions_saved(created_ids)
    return redirect(f"/resumes/{resume_id}")


@app.post("/resumes/{resume_id}/delete")
def resume_delete(resume_id: int):
    with db() as conn:
        if get_resume(conn, resume_id) is None:
            return redirect("/resumes")
        conn.execute("DELETE FROM resumes WHERE id = ?", (resume_id,))
    shutil.rmtree(RESUME_FILES_DIR / str(resume_id), ignore_errors=True)
    return redirect("/resumes")


# ---------- 知识问答：多会话，用户提问、AI 解答，问题沉淀为草稿 ----------

def get_qa_session(conn, session_id: int):
    return conn.execute("SELECT * FROM qa_sessions WHERE id = ?", (session_id,)).fetchone()


def get_qa_chat(conn, session_id: int) -> list:
    return conn.execute(
        "SELECT * FROM qa_chat_messages WHERE session_id = ? ORDER BY id",
        (session_id,),
    ).fetchall()


def _fallback_draft_title(content: str, reply: dict) -> str:
    """协议漂移时的草稿题干兜底：用户原话是问句就原样沉淀（截 200 字）。

    模型正常返回时 question 已是整理好的题干，不走这里；漂移轮的回答
    能靠降级保住，但 question 大概率丢失，而用户的问句本身就在手上，
    直接拿来当题干比漏沉淀更合适——闲聊（没有问号）不会命中。
    """
    if reply.get("drifted") and ("？" in content or "?" in content):
        return content[:200]
    return ""


@app.get("/qa")
def qa_list_page(request: Request):
    with db() as conn:
        sessions = conn.execute(
            "SELECT s.*, COUNT(q.id) AS total, "
            "COALESCE(SUM(q.question_id IS NOT NULL), 0) AS added "
            "FROM qa_sessions s LEFT JOIN qa_questions q ON q.session_id = s.id "
            # 挂在简历 / 知识总结下的会话从各自页面进入，不混进知识问答列表
            "WHERE s.resume_id IS NULL AND s.summary_id IS NULL "
            "AND COALESCE(s.scope_type, '') = '' "
            "GROUP BY s.id ORDER BY s.updated_at DESC"
        ).fetchall()
    return page(request, "qa_list.html", sessions=sessions)


@app.post("/qa/create")
def qa_create(name: str = Form("")):
    name = clean_empty_headings(name.strip())[:80] or f"问答 {now()[:16]}"
    with db() as conn:
        ts = now()
        cur = conn.execute(
            "INSERT INTO qa_sessions (name, created_at, updated_at) VALUES (?, ?, ?)",
            (name, ts, ts),
        )
        session_id = cur.lastrowid
    return redirect(f"/qa/{session_id}")


def render_qa_session(request: Request, session_id: int):
    with db() as conn:
        current = get_qa_session(conn, session_id)
        if current is None:
            return redirect("/qa")
        if current["resume_id"]:
            # 简历下的「询问 AI」会话从简历页进入，不混进知识问答列表
            return redirect(f"/resumes/{current['resume_id']}/ask")
        if current["summary_id"]:
            # 知识总结下的「AI 问答」会话从总结详情页进入，同理不混进来
            return redirect(f"/summaries/{current['summary_id']}")
        if current["scope_type"] == "category":
            return redirect(f"/summaries/categories/{current['scope_category_id']}")
        if current["scope_type"] == "global":
            return redirect("/summaries")
        messages = get_qa_chat(conn, session_id)
        usage = _last_chat_usage(conn, "qa_chat_messages", "session_id", session_id)
        context_window = get_context_window("qa_chat")
        messages = _messages_with_billing(conn, messages, "qa_chat", context_window)
        questions = conn.execute(
            "SELECT * FROM qa_questions WHERE session_id = ? ORDER BY id",
            (session_id,),
        ).fetchall()
        categories = load_categories(conn)
    pending_count = sum(1 for q in questions if q["question_id"] is None)
    edit_id = request.query_params.get("edit", "")
    add_id = request.query_params.get("add", "")
    return page(
        request, "qa_session.html",
        current=current, messages=messages, questions=questions, categories=categories,
        pending_count=pending_count, added_count=len(questions) - pending_count,
        usage=usage, context_window=context_window,
        thinking_available=supports_thinking("qa_chat"),
        back=f"/qa/{session_id}",
        edit_id=int(edit_id) if edit_id.isdigit() else 0,
        add_id=int(add_id) if add_id.isdigit() else 0,
    )


@app.get("/qa/{session_id}")
def qa_session_page(request: Request, session_id: int):
    return render_qa_session(request, session_id)


@app.post("/qa/{session_id}/send")
def qa_send(session_id: int, body: QuizSendIn):
    """用户发一条提问：用户消息先落库，AI 回答以 SSE 流式返回。

    delta 事件外发 say（回答正文，Markdown）的增量文本；模型回完后解析
    完整 JSON，把用户本轮的问题题干存为该会话的问题草稿。中途失败回滚
    用户消息并发 error 事件；用户点停止时保留提问与已经生成的部分。
    """
    content = clean_empty_headings(body.content.strip())[:MAX_USER_CHARS]
    with db() as conn:
        session = get_qa_session(conn, session_id)
        if session is None:
            return {"ok": False, "error": "会话不存在"}
        if not content:
            return {"ok": False, "error": "消息内容为空"}
        # 深度思考由聊天框旁的按钮按轮决定，不落配置
        thinking = bool(body.thinking) and supports_thinking("qa_chat")
        history = [
            {"role": m["role"], "content": m["content"]}
            for m in get_qa_chat(conn, session_id)
        ]
        cur = conn.execute(
            "INSERT INTO qa_chat_messages (session_id, role, content, created_at) "
            "VALUES (?, 'user', ?, ?)",
            (session_id, content, now()),
        )
        user_msg_id = cur.lastrowid

    def build():
        return build_qa_messages(
            history + [{"role": "user", "content": content}],
            budget_tokens=get_context_window("qa_chat"),
        )

    def store(reply, partial=False):
        usage = reply.get("usage") or {}
        # 协议漂移（模型没按 JSON 收尾）时 question 会丢：用户消息本身是
        # 问句的话，兜底用原话做草稿题干，保证知识性问题不漏沉淀。
        # partial（用户中途停止）只留已经生成的正文档，不沉淀草稿。
        draft_title = "" if partial else (
            reply["question"] or _fallback_draft_title(content, reply))
        with db() as conn:
            conn.execute(
                "INSERT INTO qa_chat_messages (session_id, role, content, "
                "reasoning, prompt_tokens, completion_tokens, billing, created_at) "
                "VALUES (?, 'assistant', ?, ?, ?, ?, ?, ?)",
                (session_id, reply["say"], (reply.get("reasoning") or "").strip(),
                 usage.get("prompt_tokens", 0) or 0,
                 usage.get("completion_tokens", 0) or 0,
                 _billing_json(reply), now()),
            )
            question_saved = False
            if draft_title and conn.execute(
                "SELECT id FROM qa_questions WHERE session_id = ? AND title = ?",
                (session_id, draft_title),
            ).fetchone() is None:
                ts = now()
                conn.execute(
                    "INSERT INTO qa_questions "
                    "(session_id, title, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?)",
                    (session_id, draft_title, ts, ts),
                )
                question_saved = True
            conn.execute(
                "UPDATE qa_sessions SET updated_at = ? WHERE id = ?",
                (now(), session_id),
            )
        return {"question_saved": question_saved}

    return _chat_turn_sse(turn_id=body.turn_id, user_msg_id=user_msg_id,
                          capability="qa_chat", build=build, store=store,
                          thinking=thinking)


@app.post("/qa/{session_id}/stop")
def qa_stop(body: QuizSendIn):
    """停止本轮生成：置取消标记，生成器把已经生成的部分落库后收尾。"""
    return {"ok": True, "stopped": chat_turn.cancel(body.turn_id)}


@app.post("/qa/{session_id}/reset")
def qa_reset(session_id: int):
    """重新开始：清空对话，由用户重新开场；已沉淀的问题草稿保留。"""
    with db() as conn:
        if get_qa_session(conn, session_id) is None:
            return redirect("/qa")
        conn.execute("DELETE FROM qa_chat_messages WHERE session_id = ?", (session_id,))
    return redirect(f"/qa/{session_id}")


# ---------- 知识总结问答：单篇 / 分类 / 全局范围 ----------

SCOPE_SUMMARY = "summary"
SCOPE_CATEGORY = "category"
SCOPE_GLOBAL = "global"
SUMMARY_ASK_HISTORY_PAGE_SIZE = 10


def _summary_ask_scope_where(scope_type: str, scope_id: int, alias: str = ""):
    """某个知识总结问答范围的会话过滤条件（返回 SQL 片段与参数）。"""
    p = f"{alias}." if alias else ""
    if scope_type == SCOPE_SUMMARY:
        return (f"{p}summary_id = ? AND COALESCE({p}scope_type, '') = ''",
                (scope_id,))
    if scope_type == SCOPE_CATEGORY:
        return (f"{p}scope_type = 'category' AND {p}scope_category_id = ?",
                (scope_id,))
    return f"{p}scope_type = 'global'", ()


def _ask_session_matches_scope(row, scope_type: str, scope_id: int) -> bool:
    if row is None:
        return False
    if scope_type == SCOPE_SUMMARY:
        return (row["summary_id"] == scope_id
                and (row["scope_type"] or "") == "")
    if scope_type == SCOPE_CATEGORY:
        return (row["scope_type"] == "category"
                and row["scope_category_id"] == scope_id)
    return row["scope_type"] == "global"


def _get_ask_scope_state(conn, scope_type: str, scope_id: int):
    return conn.execute(
        "SELECT * FROM qa_summary_ask_state WHERE scope_type = ? AND scope_id = ?",
        (scope_type, scope_id),
    ).fetchone()


def _set_ask_scope_current(conn, scope_type: str, scope_id: int,
                           session_id: int | None) -> None:
    """记录某个知识总结问答范围当前选中的会话；None 表示刚新建的空白会话。"""
    ts = now()
    state = _get_ask_scope_state(conn, scope_type, scope_id)
    if state is None:
        conn.execute(
            "INSERT INTO qa_summary_ask_state "
            "(scope_type, scope_id, current_session_id, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (scope_type, scope_id, session_id, ts),
        )
    else:
        conn.execute(
            "UPDATE qa_summary_ask_state SET current_session_id = ?, updated_at = ? "
            "WHERE scope_type = ? AND scope_id = ?",
            (session_id, ts, scope_type, scope_id),
        )


def _get_current_ask_session(conn, scope_type: str, scope_id: int):
    state = _get_ask_scope_state(conn, scope_type, scope_id)
    if state is not None:
        sid = state["current_session_id"]
        if not sid:
            return None
        row = conn.execute("SELECT * FROM qa_sessions WHERE id = ?", (sid,)).fetchone()
        return row if _ask_session_matches_scope(row, scope_type, scope_id) else None
    # 兼容尚未写入当前会话指针的旧数据 / 测试直接插入的会话：取该范围最后活跃的一场。
    where, params = _summary_ask_scope_where(scope_type, scope_id)
    return conn.execute(
        f"SELECT * FROM qa_sessions WHERE {where} "
        "ORDER BY updated_at DESC, id DESC LIMIT 1",
        params,
    ).fetchone()


def get_summary_ask_session(conn, summary_id: int):
    """这篇总结当前选中的「AI 问答」会话；还没问过或刚新建空白会话返回 None。"""
    return _get_current_ask_session(conn, SCOPE_SUMMARY, summary_id)


def get_scope_ask_session(conn, scope_type: str, category_id: int = 0):
    """分类 / 全局范围当前选中的「AI 问答」会话；没有返回 None。"""
    if scope_type == SCOPE_CATEGORY:
        return _get_current_ask_session(conn, SCOPE_CATEGORY, category_id)
    if scope_type == SCOPE_GLOBAL:
        return _get_current_ask_session(conn, SCOPE_GLOBAL, 0)
    return None


def _get_or_create_summary_ask_session(conn, summary) -> int:
    row = get_summary_ask_session(conn, summary["id"])
    if row:
        return row["id"]
    ts = now()
    cur = conn.execute(
        "INSERT INTO qa_sessions (summary_id, name, top_k, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (summary["id"], summary["title"], summary_rag.DEFAULT_TOP_K, ts, ts),
    )
    return cur.lastrowid


def _create_scope_ask_session(conn, scope_type: str, scope_id: int,
                              scope_name: str) -> int:
    ts = now()
    if scope_type == SCOPE_SUMMARY:
        cur = conn.execute(
            "INSERT INTO qa_sessions (summary_id, name, top_k, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (scope_id, scope_name, summary_rag.DEFAULT_TOP_K, ts, ts),
        )
    elif scope_type == SCOPE_CATEGORY:
        cur = conn.execute(
            "INSERT INTO qa_sessions (scope_type, scope_category_id, name, top_k, "
            "created_at, updated_at) VALUES ('category', ?, ?, ?, ?, ?)",
            (scope_id, f"{scope_name} · AI 问答", summary_rag.DEFAULT_TOP_K, ts, ts),
        )
    else:
        cur = conn.execute(
            "INSERT INTO qa_sessions (scope_type, name, top_k, created_at, updated_at) "
            "VALUES ('global', ?, ?, ?, ?)",
            (f"{scope_name} · AI 问答", summary_rag.DEFAULT_TOP_K, ts, ts),
        )
    return cur.lastrowid


def _load_summary_scope(conn, scope_type: str, scope_id: int):
    """加载问答范围（单篇 / 分类 / 全局）及其会话，返回 (scope, error)。"""
    if scope_type == SCOPE_SUMMARY:
        row = get_summary(conn, scope_id)
        if row is None:
            return None, "知识总结不存在"
        summary = dict(row)
        return {
            "scope_type": SCOPE_SUMMARY,
            "scope_id": scope_id,
            "scope_name": summary["title"],
            "scope_label": f"这篇总结《{summary['title']}》",
            "summaries": [summary],
            "session": get_summary_ask_session(conn, scope_id),
        }, ""
    if scope_type == SCOPE_CATEGORY:
        current = get_category(conn, scope_id)
        if current is None:
            return None, "分类不存在"
        rows = conn.execute(
            "SELECT s.id, s.module_id, s.title, s.content, s.updated_at, "
            "m.name AS category_name "
            "FROM knowledge_summaries s JOIN modules m ON m.id = s.module_id "
            "WHERE s.module_id = ? ORDER BY s.updated_at DESC, s.id DESC",
            (scope_id,),
        ).fetchall()
        return {
            "scope_type": SCOPE_CATEGORY,
            "scope_id": scope_id,
            "scope_name": current["name"],
            "scope_label": f"分类「{current['name']}」",
            "summaries": [dict(r) for r in rows],
            "session": get_scope_ask_session(conn, SCOPE_CATEGORY, scope_id),
        }, ""
    rows = conn.execute(
        "SELECT s.id, s.module_id, s.title, s.content, s.updated_at, "
        "m.name AS category_name "
        "FROM knowledge_summaries s JOIN modules m ON m.id = s.module_id "
        "ORDER BY m.sort_order, m.id, s.updated_at DESC, s.id DESC"
    ).fetchall()
    return {
        "scope_type": SCOPE_GLOBAL,
        "scope_id": 0,
        "scope_name": "全部知识总结",
        "scope_label": "全部知识总结",
        "summaries": [dict(r) for r in rows],
        "session": get_scope_ask_session(conn, SCOPE_GLOBAL),
    }, ""


def _summary_ask_page_state(conn, session) -> dict:
    """页面首屏需要的问答状态（单篇 / 分类 / 全局三个页面共用）。

    检索题目已拆成独立的「知识检索」模块（/summaries/search）；「AI 问答」只做问答，
    策略只认问答的五种（全文召回 / 向量 / BM25 / 混合 / 不召回），默认全文召回。
    """
    messages = get_qa_chat(conn, session["id"]) if session else []
    # 检索策略每轮都可自由切换：会话里记最近一次选择作为刷新后的默认值。
    if session and messages:
        stored_mode = session["retrieval_mode"] or ""
        qa_mode = (stored_mode if stored_mode in summary_rag.QA_MODE_KEYS
                   else summary_rag.DEFAULT_QA_MODE)
        qa_top_k = summary_rag.normalize_top_k(session["top_k"])
    else:
        # 未开始时默认：全文召回 + TOP5
        qa_mode = summary_rag.DEFAULT_QA_MODE
        qa_top_k = summary_rag.DEFAULT_TOP_K
    usage = (_last_chat_usage(conn, "qa_chat_messages", "session_id", session["id"])
             if session else None)
    context_window = get_context_window("summary_ask")
    messages = _messages_with_billing(conn, messages, "summary_ask", context_window)
    return {
        "messages": messages,
        "usage": usage,
        "context_window": context_window,
        "thinking_available": supports_thinking("summary_ask"),
        "qa_strategies": summary_rag.QA_MODES,
        "top_k_choices": summary_rag.TOP_K_CHOICES,
        "qa_default_top_k": summary_rag.DEFAULT_TOP_K,
        "qa_default_mode": summary_rag.DEFAULT_QA_MODE,
        "qa_mode": qa_mode,
        "qa_mode_label": summary_rag.MODE_LABELS.get(qa_mode, qa_mode),
        "qa_top_k": qa_top_k,
    }


def _summary_recall_payload(results: list[dict], top_k: int) -> dict:
    """知识总结召回的引用载荷（SSE recall 事件 / 落库 / 历史渲染共用）。

    顶层保留第一道题的引用字段（兼容旧 UI / 旧测试），新增 items 列表，每项
    带正文 content（点击题目入口后展开「题目 + 对应回答」用）。
    """
    if not results:
        return {}
    items = []
    for i, result in enumerate(results, 1):
        item = summary_rag.citation(result)
        item["rank"] = item.get("rank") or i
        item["content"] = result.get("content") or ""
        items.append(item)
    payload = summary_rag.citation(results[0])
    payload.update({"top_k": top_k, "count": len(items), "items": items})
    return payload


def _recall_history_text(raw) -> str:
    """把检索模式留下的 recall JSON 还原成可读正文，供后续问答的历史上下文使用。

    检索模式不调模型，assistant 消息的 content 为空；切到问答模式后如果直接跳过，
    上一轮召回的题目与参考正文就会从上下文里消失。这里按界面展示的内容还原成一段
    assistant 文本，保证「检索 ↔ 问答」切换后上下文不断档。
    """
    if not raw:
        return ""
    try:
        payload = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(payload, dict):
        return ""
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        items = [payload] if payload.get("title") else []
    blocks: list[str] = []
    for i, item in enumerate(items, 1):
        if not isinstance(item, dict):
            continue
        title = (item.get("title") or "").strip()
        body = (item.get("content") or "").strip()
        if not title and not body:
            continue
        meta = []
        if item.get("category_name"):
            meta.append(f"知识库：{item['category_name']}")
        if item.get("summary_title"):
            meta.append(f"文章：《{item['summary_title']}》")
        head = f"### 上轮召回 {i}：{title or '未命名题目'}"
        if meta:
            head += "（" + "，".join(meta) + "）"
        blocks.append(head + ("\n\n" + body if body else ""))
    if not blocks:
        return ""
    return ("（上一轮是检索模式，没有调用模型生成回答；以下是当时召回的题目与参考正文，"
            "保留为后续问答的历史上下文）\n\n" + "\n\n".join(blocks))


def _summary_ask_scope_send(scope_type: str, scope_id: int,
                            body: QuizSendIn):
    """知识总结问答发送（单篇 / 分类 / 全局共用，仅检索范围不同）。"""
    content = clean_empty_headings(body.content.strip())[:MAX_USER_CHARS]
    started_at = time.monotonic()   # 计时：从请求进来到结果完全返回（前端另有实时计时）
    with db() as conn:
        scope, error = _load_summary_scope(conn, scope_type, scope_id)
        if scope is None:
            return {"ok": False, "error": error}
        if not content:
            return {"ok": False, "error": "消息内容为空"}
        summaries = scope["summaries"]
        if not summaries:
            return {
                "ok": False,
                "error": "这个分类下还没有知识总结" if scope_type == SCOPE_CATEGORY else "还没有知识总结",
            }
        session_row = scope["session"]
        if session_row is None:
            session_id = _create_scope_ask_session(
                conn, scope_type, scope_id, scope["scope_name"])
        else:
            session_id = session_row["id"]
        # 把当前范围指向这条会话：刚新建的空白会话在首次发送时落成实体会话，
        # 旧会话继续留在 qa_sessions 里供「历史会话」查看。
        _set_ask_scope_current(conn, scope_type, scope_id, session_id)
        session_row = conn.execute(
            "SELECT retrieval_mode, answer_enabled, top_k FROM qa_sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        history_rows = get_qa_chat(conn, session_id)
        # 给模型的对话历史：检索模式留下的空 assistant 消息用 recall 里的题目与正文还原，
        # 真正没有内容的才跳过；合并相邻同角色消息，保证切换模式后历史仍符合对话格式。
        history = []
        for m in history_rows:
            text = m["content"] or ""
            if m["role"] == "assistant" and not text.strip():
                text = _recall_history_text(m["recall"])
            if not text.strip():
                continue
            if history and history[-1]["role"] == m["role"]:
                history[-1]["content"] += "\n\n" + text
            else:
                history.append({"role": m["role"], "content": text})
        has_history = bool(history_rows)
        stored_mode = (session_row["retrieval_mode"] if session_row else "") or ""
        # 对话模式每轮可自由切换：显式 chat_mode 优先；旧请求只有 answer 时据此推断
        chat_mode = (body.chat_mode if body.chat_mode in ("retrieval", "qa")
                     else ("qa" if body.answer else "retrieval"))
        requested_mode = (body.mode or "").strip()
        if chat_mode == "retrieval":
            # 检索模式只有三种 RAG 策略；全文召回 / 不召回 / 非法值回到会话上次的合法策略，否则默认混合召回
            if requested_mode in summary_rag.RAG_MODES:
                mode = requested_mode
            elif stored_mode in summary_rag.RAG_MODES:
                mode = stored_mode
            else:
                mode = summary_rag.DEFAULT_RETRIEVAL_MODE
            answer = False
        else:
            if requested_mode in summary_rag.QA_MODE_KEYS:
                mode = requested_mode
            elif stored_mode in summary_rag.QA_MODE_KEYS:
                mode = stored_mode
            else:
                mode = summary_rag.DEFAULT_QA_MODE
            answer = True
        if body.top_k:
            top_k = summary_rag.normalize_top_k(body.top_k)
        elif has_history and session_row is not None:
            top_k = summary_rag.normalize_top_k(session_row["top_k"])
        else:
            top_k = summary_rag.DEFAULT_TOP_K
        # 深度思考由问答框旁的按钮按轮决定；检索模式不调用模型，思考失效
        thinking = bool(body.thinking) and supports_thinking("summary_ask") and answer
        # 对话模式与策略都按轮生效：记下这轮的选择，刷新页面时作为默认显示
        conn.execute(
            "UPDATE qa_sessions SET retrieval_mode = ?, answer_enabled = ?, top_k = ? "
            "WHERE id = ?",
            (mode, 1 if answer else 0, top_k, session_id),
        )
        cur = conn.execute(
            "INSERT INTO qa_chat_messages (session_id, role, content, created_at) "
            "VALUES (?, 'user', ?, ?)",
            (session_id, content, now()),
        )
        user_msg_id = cur.lastrowid
        conn.execute(
            "UPDATE qa_sessions SET updated_at = ? WHERE id = ?",
            (now(), session_id),
        )

    def reset_mode_if_empty(conn):
        """首轮失败回滚后消息为空：把刚选定的模式 / 策略 / 数量也复位，允许重新选择。"""
        if conn.execute(
            "SELECT 1 FROM qa_chat_messages WHERE session_id = ? LIMIT 1", (session_id,)
        ).fetchone() is None:
            conn.execute(
                "UPDATE qa_sessions SET retrieval_mode = '', answer_enabled = 1, top_k = ? "
                "WHERE id = ?",
                (summary_rag.DEFAULT_TOP_K, session_id),
            )

    history_with_user = list(history)
    if history_with_user and history_with_user[-1]["role"] == "user":
        # 上一轮是检索模式（留下 user 但无回答）：把本轮提问接在同一条 user 消息后
        history_with_user[-1] = {
            "role": "user",
            "content": history_with_user[-1]["content"] + "\n\n" + content,
        }
    else:
        history_with_user.append({"role": "user", "content": content})

    def build():
        if scope_type == SCOPE_SUMMARY:
            summary = summaries[0]
            return build_summary_ask_messages(
                history_with_user, summary["title"], summary["content"],
                budget_tokens=get_context_window("summary_ask"),
            )
        return build_summary_ask_scope_messages(
            history_with_user, scope["scope_label"], summaries,
            budget_tokens=get_context_window("summary_ask"),
        )

    def store(reply, partial=False):
        usage = reply.get("usage") or {}
        recall = reply.get("recall") or {}
        elapsed_ms = max(0, int((time.monotonic() - started_at) * 1000))
        with db() as conn:
            conn.execute(
                "INSERT INTO qa_chat_messages (session_id, role, content, "
                "reasoning, prompt_tokens, completion_tokens, billing, recall, "
                "elapsed_ms, created_at) "
                "VALUES (?, 'assistant', ?, ?, ?, ?, ?, ?, ?, ?)",
                (session_id, reply["say"], (reply.get("reasoning") or "").strip(),
                 usage.get("prompt_tokens", 0) or 0,
                 usage.get("completion_tokens", 0) or 0,
                 _billing_json(reply),
                 json.dumps(recall, ensure_ascii=False) if recall else "",
                 elapsed_ms, now()),
            )
            conn.execute(
                "UPDATE qa_sessions SET updated_at = ? WHERE id = ?",
                (now(), session_id),
            )
        return {}

    def build_no_recall():
        return build_summary_ask_no_recall_messages(
            history_with_user, budget_tokens=get_context_window("summary_ask"),
        )

    if mode == "none":
        # 问答模式 · 不召回：不检索、不带总结正文，也不发 recall 事件，只凭对话历史作答
        return _chat_turn_sse(
            turn_id=body.turn_id, user_msg_id=user_msg_id,
            capability="summary_ask", build=build_no_recall, store=store,
            thinking=thinking, on_drop=reset_mode_if_empty,
        )

    if mode == "full":
        return _chat_turn_sse(
            turn_id=body.turn_id, user_msg_id=user_msg_id,
            capability="summary_ask", build=build, store=store,
            thinking=thinking, on_drop=reset_mode_if_empty,
        )

    recall_holder: dict = {}

    def retrieve():
        try:
            if scope_type == SCOPE_SUMMARY:
                summary = summaries[0]
                results = summary_rag.retrieve_top(
                    summary["id"], summary["content"], content, mode, top_k)
                # 单篇问答也补上来源三元组（知识库 / 文章 / 题目），与分类、全局展示一致
                for item in results:
                    item["summary_id"] = summary["id"]
                    item["summary_title"] = summary["title"]
                    item["category_name"] = summary.get("category_name") or ""
            else:
                results = summary_rag.retrieve_scope(
                    summaries, content, mode, top_k, scope_type=scope_type)
        except summary_rag.RagError as exc:
            raise AIError(str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            log.exception("知识总结 RAG 召回失败")
            raise AIError(f"召回失败：{exc}") from exc
        recall_holder["results"] = results
        payload = _summary_recall_payload(results, top_k)
        events = [("recall", payload)] if payload else []
        return events, ({"recall": payload} if payload else {})

    def build_rag():
        results = recall_holder.get("results") or []
        if scope_type == SCOPE_SUMMARY:
            summary = summaries[0]
            return build_summary_ask_rag_messages(
                history_with_user, summary["title"], results,
                budget_tokens=get_context_window("summary_ask"),
            )
        return build_summary_ask_scope_rag_messages(
            history_with_user, scope["scope_label"], results,
            budget_tokens=get_context_window("summary_ask"),
        )

    def status_text():
        if scope_type == SCOPE_SUMMARY:
            summary = summaries[0]
            return summary_rag.retrieval_status(summary["id"], summary["content"], mode)
        return summary_rag.scope_retrieval_status(summaries, mode, scope["scope_label"])

    def direct_recall():
        """检索模式：不调用模型，也不展开正文；只靠 recall 里的题目入口展示。

        有召回结果时 reply 留空（界面不渲染空气泡）；一道都没召回才给一句提示。
        """
        results = recall_holder.get("results") or []
        say = "" if results else "没有召回到相关题目。"
        return {"say": say, "question": "", "done": False, "usage": None,
                "billing": {}, "reasoning": ""}

    return _chat_turn_sse(
        turn_id=body.turn_id, user_msg_id=user_msg_id,
        capability="summary_ask", build=build_rag, store=store,
        thinking=thinking, retrieve=retrieve,
        status=status_text,
        direct=None if answer else direct_recall,
        on_drop=reset_mode_if_empty,
    )


@app.post("/summaries/{summary_id}/ask/send")
def summary_ask_send(summary_id: int, body: QuizSendIn):
    """用户就这篇总结提一个问题：检索模式或问答模式，SSE 流式返回。"""
    return _summary_ask_scope_send(SCOPE_SUMMARY, summary_id, body)


@app.post("/summaries/categories/{category_id}/ask/send")
def summary_category_ask_send(category_id: int, body: QuizSendIn):
    """用户就这个分类下的全部总结提问，检索范围是分类内全部总结。"""
    return _summary_ask_scope_send(SCOPE_CATEGORY, category_id, body)


@app.post("/summaries/ask/send")
def summary_global_ask_send(body: QuizSendIn):
    """用户就全部知识总结提问，检索范围是所有总结。"""
    return _summary_ask_scope_send(SCOPE_GLOBAL, 0, body)


def _wants_json(request: Request) -> bool:
    return "application/json" in (request.headers.get("accept") or "")


def _summary_ask_scope_exists(conn, scope_type: str, scope_id: int) -> bool:
    if scope_type == SCOPE_SUMMARY:
        return get_summary(conn, scope_id) is not None
    if scope_type == SCOPE_CATEGORY:
        return get_category(conn, scope_id) is not None
    return True


def _summary_ask_scope_not_found(scope_type: str) -> str:
    if scope_type == SCOPE_SUMMARY:
        return "这篇知识总结不存在"
    if scope_type == SCOPE_CATEGORY:
        return "这个分类不存在"
    return ""


def _summary_ask_scope_page_url(scope_type: str, scope_id: int) -> str:
    if scope_type == SCOPE_SUMMARY:
        return f"/summaries/{scope_id}#summary-qa"
    if scope_type == SCOPE_CATEGORY:
        return f"/summaries/categories/{scope_id}#summary-qa"
    return "/summaries#summary-qa"


def _history_session_title(first_content, fallback_name) -> str:
    """历史会话列表标题：优先第一条用户提问，去掉引用块前缀，过长截断。"""
    text = first_content or ""
    if "【问题】" in text:
        text = text.split("【问题】", 1)[1]
    text = " ".join(text.split()).strip()
    if not text:
        text = (fallback_name or "未命名会话").strip()
    return text if len(text) <= 40 else text[:40] + "…"


def _summary_ask_sessions_page(conn, scope_type: str, scope_id: int,
                               current_id, page: int = 1) -> dict:
    """某个问答范围的历史会话分页（每页 10 条，按最后会话时间从新到旧，最新的在最上面）。"""
    page_size = SUMMARY_ASK_HISTORY_PAGE_SIZE
    where, params = _summary_ask_scope_where(scope_type, scope_id, "s")
    base = (
        f"FROM qa_sessions s WHERE {where} "
        "AND EXISTS (SELECT 1 FROM qa_chat_messages m WHERE m.session_id = s.id)"
    )
    total = conn.execute(f"SELECT COUNT(*) AS c {base}", params).fetchone()["c"]
    pages = max(1, (total + page_size - 1) // page_size)
    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 1
    page = max(1, min(page, pages))
    rows = conn.execute(
        "SELECT s.id, s.name, s.created_at, s.updated_at, "
        "(SELECT COUNT(*) FROM qa_chat_messages m WHERE m.session_id = s.id) "
        "AS message_count, "
        "(SELECT m.content FROM qa_chat_messages m WHERE m.session_id = s.id "
        "AND m.role = 'user' ORDER BY m.id LIMIT 1) AS first_user_content "
        f"{base} ORDER BY s.updated_at DESC, s.id DESC LIMIT ? OFFSET ?",
        (*params, page_size, (page - 1) * page_size),
    ).fetchall()
    sessions = [{
        "id": row["id"],
        "title": _history_session_title(row["first_user_content"], row["name"]),
        "name": row["name"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "message_count": row["message_count"],
        "is_current": bool(current_id is not None and row["id"] == current_id),
    } for row in rows]
    return {
        "ok": True,
        "page": page,
        "page_size": page_size,
        "pages": pages,
        "total": total,
        "sessions": sessions,
    }


def _summary_ask_sessions_list_impl(scope_type: str, scope_id: int, page: int = 1):
    with db() as conn:
        if not _summary_ask_scope_exists(conn, scope_type, scope_id):
            return JSONResponse(
                {"ok": False, "error": _summary_ask_scope_not_found(scope_type)},
                status_code=404,
            )
        current = _get_current_ask_session(conn, scope_type, scope_id)
        current_id = current["id"] if current else None
        return _summary_ask_sessions_page(conn, scope_type, scope_id, current_id, page)


def _summary_ask_new_session_impl(scope_type: str, scope_id: int, request: Request):
    """新建会话：不删除任何旧会话，只把当前指针置空（界面显示空白会话）。"""
    wants_json = _wants_json(request)
    with db() as conn:
        if not _summary_ask_scope_exists(conn, scope_type, scope_id):
            if wants_json:
                return JSONResponse(
                    {"ok": False, "error": _summary_ask_scope_not_found(scope_type)},
                    status_code=404,
                )
            return redirect("/summaries")
        _set_ask_scope_current(conn, scope_type, scope_id, None)
    if wants_json:
        return {"ok": True}
    return redirect(_summary_ask_scope_page_url(scope_type, scope_id))


def _summary_ask_select_session_impl(scope_type: str, scope_id: int,
                                     session_id: int, request: Request):
    """切换到某条历史会话作为当前会话（不改动它的最后会话时间）。"""
    wants_json = _wants_json(request)
    with db() as conn:
        if not _summary_ask_scope_exists(conn, scope_type, scope_id):
            if wants_json:
                return JSONResponse(
                    {"ok": False, "error": _summary_ask_scope_not_found(scope_type)},
                    status_code=404,
                )
            return redirect("/summaries")
        row = conn.execute(
            "SELECT * FROM qa_sessions WHERE id = ?", (session_id,)
        ).fetchone()
        if not _ask_session_matches_scope(row, scope_type, scope_id):
            if wants_json:
                return JSONResponse({"ok": False, "error": "会话不存在"}, status_code=404)
            return redirect(_summary_ask_scope_page_url(scope_type, scope_id))
        _set_ask_scope_current(conn, scope_type, scope_id, session_id)
    if wants_json:
        return {"ok": True}
    return redirect(_summary_ask_scope_page_url(scope_type, scope_id))


def _summary_ask_delete_session_impl(scope_type: str, scope_id: int,
                                     request: Request, session_id: int | None = None):
    """物理删除会话（含全部消息）。

    session_id 为 None 删除当前会话；否则删除指定的历史会话。删除当前会话后
    当前范围回到空白会话，其他历史会话不受影响。
    """
    wants_json = _wants_json(request)
    with db() as conn:
        if not _summary_ask_scope_exists(conn, scope_type, scope_id):
            if wants_json:
                return JSONResponse(
                    {"ok": False, "error": _summary_ask_scope_not_found(scope_type)},
                    status_code=404,
                )
            return redirect("/summaries")
        current = _get_current_ask_session(conn, scope_type, scope_id)
        if session_id is None:
            target = current
            deleted_current = True
        else:
            target = conn.execute(
                "SELECT * FROM qa_sessions WHERE id = ?", (session_id,)
            ).fetchone()
            if not _ask_session_matches_scope(target, scope_type, scope_id):
                if wants_json:
                    return JSONResponse({"ok": False, "error": "会话不存在"}, status_code=404)
                return redirect(_summary_ask_scope_page_url(scope_type, scope_id))
            deleted_current = bool(current is not None and current["id"] == target["id"])
        if target is not None:
            conn.execute("DELETE FROM qa_sessions WHERE id = ?", (target["id"],))
            if deleted_current:
                _set_ask_scope_current(conn, scope_type, scope_id, None)
    if wants_json:
        payload = {"ok": True}
        if session_id is not None:
            payload["deleted_current"] = deleted_current
        return payload
    return redirect(_summary_ask_scope_page_url(scope_type, scope_id))


# ---------- 知识总结问答：会话管理接口（单篇 / 分类 / 全局） ----------

@app.get("/summaries/{summary_id}/ask/sessions")
def summary_ask_sessions(summary_id: int, page: int = 1):
    return _summary_ask_sessions_list_impl(SCOPE_SUMMARY, summary_id, page)


@app.get("/summaries/categories/{category_id}/ask/sessions")
def summary_category_ask_sessions(category_id: int, page: int = 1):
    return _summary_ask_sessions_list_impl(SCOPE_CATEGORY, category_id, page)


@app.get("/summaries/ask/sessions")
def summary_global_ask_sessions(page: int = 1):
    return _summary_ask_sessions_list_impl(SCOPE_GLOBAL, 0, page)


@app.post("/summaries/{summary_id}/ask/sessions/new")
def summary_ask_new_session(summary_id: int, request: Request):
    return _summary_ask_new_session_impl(SCOPE_SUMMARY, summary_id, request)


@app.post("/summaries/categories/{category_id}/ask/sessions/new")
def summary_category_ask_new_session(category_id: int, request: Request):
    return _summary_ask_new_session_impl(SCOPE_CATEGORY, category_id, request)


@app.post("/summaries/ask/sessions/new")
def summary_global_ask_new_session(request: Request):
    return _summary_ask_new_session_impl(SCOPE_GLOBAL, 0, request)


@app.post("/summaries/{summary_id}/ask/sessions/current/delete")
def summary_ask_delete_current_session(summary_id: int, request: Request):
    return _summary_ask_delete_session_impl(SCOPE_SUMMARY, summary_id, request)


@app.post("/summaries/categories/{category_id}/ask/sessions/current/delete")
def summary_category_ask_delete_current_session(category_id: int, request: Request):
    return _summary_ask_delete_session_impl(SCOPE_CATEGORY, category_id, request)


@app.post("/summaries/ask/sessions/current/delete")
def summary_global_ask_delete_current_session(request: Request):
    return _summary_ask_delete_session_impl(SCOPE_GLOBAL, 0, request)


@app.post("/summaries/{summary_id}/ask/sessions/{session_id}/select")
def summary_ask_select_session(summary_id: int, session_id: int, request: Request):
    return _summary_ask_select_session_impl(SCOPE_SUMMARY, summary_id, session_id, request)


@app.post("/summaries/categories/{category_id}/ask/sessions/{session_id}/select")
def summary_category_ask_select_session(category_id: int, session_id: int, request: Request):
    return _summary_ask_select_session_impl(SCOPE_CATEGORY, category_id, session_id, request)


@app.post("/summaries/ask/sessions/{session_id}/select")
def summary_global_ask_select_session(session_id: int, request: Request):
    return _summary_ask_select_session_impl(SCOPE_GLOBAL, 0, session_id, request)


@app.post("/summaries/{summary_id}/ask/sessions/{session_id}/delete")
def summary_ask_delete_session(summary_id: int, session_id: int, request: Request):
    return _summary_ask_delete_session_impl(SCOPE_SUMMARY, summary_id, request, session_id)


@app.post("/summaries/categories/{category_id}/ask/sessions/{session_id}/delete")
def summary_category_ask_delete_session(category_id: int, session_id: int, request: Request):
    return _summary_ask_delete_session_impl(SCOPE_CATEGORY, category_id, request, session_id)


@app.post("/summaries/ask/sessions/{session_id}/delete")
def summary_global_ask_delete_session(session_id: int, request: Request):
    return _summary_ask_delete_session_impl(SCOPE_GLOBAL, 0, request, session_id)


# 旧入口兼容：现在等同于「删除当前会话」（物理删除会话及其消息）。
@app.post("/summaries/{summary_id}/ask/clear")
def summary_ask_clear(summary_id: int, request: Request):
    return _summary_ask_delete_session_impl(SCOPE_SUMMARY, summary_id, request)


@app.post("/summaries/categories/{category_id}/ask/clear")
def summary_category_ask_clear(category_id: int, request: Request):
    return _summary_ask_delete_session_impl(SCOPE_CATEGORY, category_id, request)


@app.post("/summaries/ask/clear")
def summary_global_ask_clear(request: Request):
    return _summary_ask_delete_session_impl(SCOPE_GLOBAL, 0, request)


def _summary_ask_stop_impl(body: QuizSendIn):
    return {"ok": True, "stopped": chat_turn.cancel(body.turn_id)}


@app.post("/summaries/{summary_id}/ask/stop")
def summary_ask_stop(body: QuizSendIn):
    """停止本轮生成：置取消标记，生成器把已经生成的部分落库后收尾。"""
    return _summary_ask_stop_impl(body)


@app.post("/summaries/categories/{category_id}/ask/stop")
def summary_category_ask_stop(category_id: int, body: QuizSendIn):
    return _summary_ask_stop_impl(body)


@app.post("/summaries/ask/stop")
def summary_global_ask_stop(body: QuizSendIn):
    return _summary_ask_stop_impl(body)


# ---------- 聊天上下文调试：下一次发送会拼装的完整 messages ----------

async def _context_draft(request: Request) -> str:
    """上下文调试页的草稿参数：POST 时取表单，按发送路径同样清洗 / 截断。"""
    if request.method != "POST":
        return ""
    form = await request.form()
    return clean_empty_headings((form.get("draft") or "").strip())[:MAX_USER_CHARS]


def _context_one_line(text: str, limit: int = 70) -> str:
    """取消息的第一行当标题：去掉 markdown 前缀，过长截断。"""
    for line in (text or "").splitlines():
        line = line.strip().lstrip("#>*-+ \t").strip()
        if line:
            return line if len(line) <= limit else line[:limit] + "…"
    return "（空消息）"


def _context_turns(messages: list[dict], draft: str = "") -> list[dict]:
    """把按发送顺序排列的 messages 按「用户提问」切成若干轮，供调试页折叠。

    - 首个 user 之前的内容（system 提示词）单独成一组，标成「提示词」；
    - 每个 user 消息开启新一轮，带上它之后的所有 assistant / tool；
    - 末尾的草稿（role=user）自成一组，标「待发送」；
    - tool 消息从对应 assistant 的 tool_calls 里反查「工具名 + 参数摘要」，
      这样轮次展开前也能大致看出这轮查了什么，轮次摘要里还能直接数出调了几次。
    """
    labels: dict[str, str] = {}
    for m in messages:
        for call in m.get("tool_calls") or []:
            fn = call.get("function") or {}
            name = fn.get("name") or ""
            brief = brief_args_json(name, fn.get("arguments") or "")
            labels[call.get("id") or ""] = f"{name} {brief}".strip()

    turns: list[dict] = []
    for i, m in enumerate(messages):
        role = m.get("role") or "user"
        is_draft = bool(draft) and i == len(messages) - 1 and role == "user"
        if not turns or role == "user":
            turns.append({
                "kind": "user" if role == "user" else "system",
                "no": 0, "question": "", "draft": is_draft,
                "messages": [], "chars": 0, "tools": 0,
            })
        turn = turns[-1]
        text = m.get("content") or ""
        turn["messages"].append(dict(
            m, label=labels.get(m.get("tool_call_id") or "", ""), is_draft=is_draft))
        turn["chars"] += len(text)
        if role == "tool":
            turn["tools"] += 1
        if role == "user" and not turn["question"]:
            turn["question"] = _context_one_line(text)

    no = 0
    for turn in turns:
        if turn["kind"] == "user":
            no += 1
            turn["no"] = no
        turn["count"] = len(turn["messages"])
        turn["chars_label"] = (f"{turn['chars'] / 1000:.1f}k" if turn["chars"] >= 1000
                               else str(turn["chars"]))
    return turns


def _render_chat_context(request: Request, *, capability: str, chat_title: str,
                         chat_url: str, messages: list[dict], history_count: int,
                         draft: str, usage: dict | None, has_resume: bool,
                         note: str = ""):
    """渲染「下一次发送的完整上下文」调试页（与发送共用同一套 build 函数）。"""
    configs = get_capability_configs(capability)
    complete = [
        c for c in configs
        if (c["base_url"] or "").strip() and (c["api_key"] or "").strip()
        and (c["model"] or "").strip()
    ]
    kept = max(0, len(messages) - 1)   # 减去 system，剩下的是实际保留的历史 + 草稿
    expected = history_count + (1 if draft else 0)
    turns = _context_turns(messages, draft)
    return page(
        request, "chat_context.html",
        capability=capability, cap=get_capability(capability),
        model=complete[0]["model"] if complete else "（未配置）",
        chat_title=chat_title, chat_url=chat_url, messages=messages,
        turns=turns, turn_count=sum(1 for t in turns if t["kind"] == "user"),
        context_window=get_context_window(capability), usage=usage,
        draft=draft, has_resume=has_resume, note=note,
        total_chars=sum(len(m["content"]) for m in messages),
        dropped=max(0, expected - kept),
    )


@app.api_route("/qa/{session_id}/context", methods=["GET", "POST"])
async def qa_context_page(request: Request, session_id: int):
    """调试：展示下一次发送给 LLM 的完整上下文（含输入框草稿）。"""
    draft = await _context_draft(request)
    with db() as conn:
        session = get_qa_session(conn, session_id)
        if session is None:
            return redirect("/qa")
        if session["resume_id"]:
            return redirect(f"/resumes/{session['resume_id']}/ask/context")
        history = [
            {"role": m["role"], "content": m["content"]}
            for m in get_qa_chat(conn, session_id)
        ]
        usage = _last_chat_usage(conn, "qa_chat_messages", "session_id", session_id)
    send = history + ([{"role": "user", "content": draft}] if draft else [])
    messages = build_qa_messages(send, budget_tokens=get_context_window("qa_chat"))
    return _render_chat_context(
        request, capability="qa_chat", chat_title=session["name"],
        chat_url=f"/qa/{session_id}", messages=messages, history_count=len(history),
        draft=draft, usage=usage, has_resume=False,
    )


@app.api_route("/resumes/{resume_id}/ask/context", methods=["GET", "POST"])
async def resume_ask_context_page(request: Request, resume_id: int):
    """调试：简历询问 AI 下一次发送的完整上下文。"""
    draft = await _context_draft(request)
    with db() as conn:
        resume = get_resume(conn, resume_id)
        if resume is None:
            return redirect("/resumes")
        session_id = _get_or_create_resume_ask_session(conn, resume)
        history = [
            {"role": m["role"], "content": m["content"]}
            for m in get_qa_chat(conn, session_id)
        ]
        usage = _last_chat_usage(conn, "qa_chat_messages", "session_id", session_id)
    send = history + ([{"role": "user", "content": draft}] if draft else [])
    messages = build_resume_ask_messages(
        send, resume_text=resume["content"], budget_tokens=get_context_window("resume_ask"))
    return _render_chat_context(
        request, capability="resume_ask", chat_title=resume["name"],
        chat_url=f"/resumes/{resume_id}/ask", messages=messages,
        history_count=len(history), draft=draft, usage=usage,
        has_resume=bool(resume["content"].strip()),
    )


@app.api_route("/resumes/{resume_id}/quiz/context", methods=["GET", "POST"])
async def resume_quiz_context_page(request: Request, resume_id: int):
    """调试：面试出题下一次发送的完整上下文。"""
    draft = await _context_draft(request)
    with db() as conn:
        resume = get_resume(conn, resume_id)
        if resume is None:
            return redirect("/resumes")
        history = [
            {"role": m["role"], "content": m["content"]}
            for m in get_resume_chat(conn, resume_id)
        ]
        usage = _last_chat_usage(conn, "resume_chat_messages", "resume_id", resume_id)
    send = history + ([{"role": "user", "content": draft}] if draft else [])
    messages = build_messages(resume["content"], send,
                              budget_tokens=get_context_window("resume_quiz"))
    return _render_chat_context(
        request, capability="resume_quiz", chat_title=resume["name"],
        chat_url=f"/resumes/{resume_id}/quiz", messages=messages,
        history_count=len(history), draft=draft, usage=usage,
        has_resume=bool(resume["content"].strip()),
    )


@app.post("/qa/questions/{rq_id}/update")
def qa_question_update(rq_id: int, title: str = Form(...)):
    title = clean_empty_headings(title.strip())
    with db() as conn:
        row = conn.execute("SELECT * FROM qa_questions WHERE id = ?", (rq_id,)).fetchone()
    if row is None or not title:
        return redirect(f"/qa/{row['session_id']}" if row else "/qa")
    with db() as conn:
        conn.execute(
            "UPDATE qa_questions SET title = ?, updated_at = ? WHERE id = ?",
            (title, now(), rq_id),
        )
    return redirect(f"/qa/{row['session_id']}")


@app.post("/qa/questions/{rq_id}/delete")
def qa_question_delete(rq_id: int):
    with db() as conn:
        row = conn.execute("SELECT * FROM qa_questions WHERE id = ?", (rq_id,)).fetchone()
        if row is None:
            return redirect("/qa")
        conn.execute("DELETE FROM qa_questions WHERE id = ?", (rq_id,))
    return redirect(f"/qa/{row['session_id']}")


@app.post("/qa/{session_id}/add-bank")
def qa_add_bank(session_id: int, category_id: int = Form(...), rq: int = Form(0),
                set_title: str = Form("")):
    """草稿加入题库变成正式题目：rq 指定单道（行内按钮），不传则加入全部未加入的草稿。"""
    with db() as conn:
        if get_qa_session(conn, session_id) is None:
            return redirect("/qa")
        if get_category(conn, category_id) is None:
            return redirect(f"/qa/{session_id}")
        if rq:
            rows = conn.execute(
                "SELECT * FROM qa_questions WHERE session_id = ? AND id = ? AND question_id IS NULL",
                (session_id, rq),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM qa_questions WHERE session_id = ? AND question_id IS NULL ORDER BY id",
                (session_id,),
            ).fetchall()
        # 填了清单标题：这批题目挂到该清单下，同名清单复用同一行
        set_id = ensure_question_set(conn, set_title)
        ts = now()
        created_ids = []
        for row in rows:
            cur = conn.execute(
                "INSERT INTO questions (module_id, set_id, title, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (category_id, set_id, row["title"], ts, ts),
            )
            created_ids.append(cur.lastrowid)
            conn.execute(
                "UPDATE qa_questions SET question_id = ?, updated_at = ? WHERE id = ?",
                (cur.lastrowid, ts, row["id"]),
            )
    similarity_service.on_questions_saved(created_ids)
    return redirect(f"/qa/{session_id}")


@app.post("/qa/{session_id}/delete")
def qa_delete(session_id: int):
    with db() as conn:
        if get_qa_session(conn, session_id) is None:
            return redirect("/qa")
        conn.execute("DELETE FROM qa_sessions WHERE id = ?", (session_id,))
    return redirect("/qa")


# ---------- 知识问答 Agent ----------

def get_agent_session(conn, session_id: int):
    return conn.execute(
        "SELECT * FROM agent_sessions WHERE id = ?", (session_id,)
    ).fetchone()


def load_agent_sources(conn) -> list[dict]:
    """Agent 的可检索范围：整个知识库里已就绪的来源。

    content 一并取出（网页 / PDF 的全文在库里），文件夹来源只看 uri，
    真正读文件发生在工具调用时。
    """
    rows = conn.execute(
        "SELECT id, name, source_type, uri, content FROM knowledge_sources "
        "WHERE status = 'ready' ORDER BY id"
    ).fetchall()
    return [dict(row) for row in rows]


def get_agent_history(conn, session_id: int) -> list:
    """会话的完整 transcript（user / assistant / tool）。

    tool_calls 与 tool_call_id 必须一起查出来：重放历史时 assistant(tool_calls)
    与 tool 消息要成对，缺了就只能发一条 tool_call_id 为空的工具消息；
    「查看上下文」页也靠它给工具结果标上工具名。
    """
    return conn.execute(
        "SELECT id, role, content, reasoning, tool_calls, tool_call_id, "
        "step_count, prompt_tokens, completion_tokens, created_at "
        "FROM agent_messages WHERE session_id = ? ORDER BY id",
        (session_id,),
    ).fetchall()


def _steps_by_message(conn, session_id: int) -> dict:
    """把本会话的工具轨迹按消息分组，供页面在回答上方折叠展示。"""
    rows = conn.execute(
        "SELECT s.* FROM agent_steps s "
        "JOIN agent_messages m ON m.id = s.message_id "
        "WHERE m.session_id = ? ORDER BY s.message_id, s.seq",
        (session_id,),
    ).fetchall()
    grouped: dict[int, list] = {}
    for row in rows:
        grouped.setdefault(row["message_id"], []).append(row)
    return grouped


@app.get("/agent")
def agent_list_page(request: Request):
    """知识问答 Agent 的会话列表。"""
    with db() as conn:
        sessions = conn.execute(
            "SELECT s.*, "
            "  (SELECT COUNT(*) FROM agent_messages m WHERE m.session_id = s.id) AS total, "
            "  (SELECT COUNT(*) FROM agent_messages m WHERE m.session_id = s.id "
            "     AND m.role = 'user') AS asked "
            "FROM agent_sessions s ORDER BY s.updated_at DESC"
        ).fetchall()
        source_count = conn.execute(
            "SELECT COUNT(*) AS c FROM knowledge_sources WHERE status = 'ready'"
        ).fetchone()["c"]
    return page(request, "agent_list.html", sessions=sessions,
                source_count=source_count)


@app.post("/agent/create")
def agent_create(name: str = Form("")):
    name = clean_empty_headings(name.strip())[:80] or f"问答 {now()[:16]}"
    with db() as conn:
        ts = now()
        cur = conn.execute(
            "INSERT INTO agent_sessions (name, created_at, updated_at) VALUES (?, ?, ?)",
            (name, ts, ts),
        )
        session_id = cur.lastrowid
    return redirect(f"/agent/{session_id}")


def _round_message_id(step: dict, ids: list[int], fallback: int) -> int:
    """工具轨迹挂回它那一轮的 assistant（transcript 下标 → 落库后的 id）。"""
    index = step.get("round")
    if isinstance(index, int) and 0 <= index < len(ids):
        return ids[index]
    return fallback


def _legacy_turn_segments(assistants, steps):
    """老数据的一轮：最后一条 assistant 存的是全文，轨迹也全挂在它上面。

    把前面几轮的正文从全文里依次剥掉，再按各轮 tool_calls 的数量把轨迹分
    回去，老会话也能按真实顺序显示。任何一处对不上就返回 None，调用方退回
    不拆的版式（宁可少显示一段，也不猜错顺序）。
    """
    if len(assistants) < 2 or not steps:
        return None
    if (assistants[-1]["tool_calls"] or "").strip():
        return None
    rest = assistants[-1]["content"] or ""
    segments = []
    cursor = 0
    for row in assistants[:-1]:
        text = row["content"] or ""
        if text.strip():
            if rest.startswith(text):
                rest = rest[len(text):]
            elif rest.startswith(text.strip()):
                rest = rest[len(text.strip()):]
            else:
                return None
        try:
            count = len(json.loads(row["tool_calls"] or "[]"))
        except ValueError:
            return None
        segments.append((text, steps[cursor:cursor + count]))
        cursor += count
    if cursor != len(steps):
        return None
    segments.append((rest.lstrip("\n"), []))
    return segments


TOOL_VERBS = {"grep": "搜索", "read": "读取", "list_files": "浏览"}


def _step_view(step) -> dict:
    """一条工具轨迹 → 页面要用的字段（动词、参数摘要、结果、耗时）。"""
    keys = step.keys()
    result = (step["result"] or "") if "result" in keys else ""
    first = result.splitlines()[0].strip() if result.strip() else ""
    tool = step["tool"]
    return {
        "seq": step["seq"],
        "tool": tool,
        "verb": TOOL_VERBS.get(tool, tool),
        "args_brief": brief_args_json(tool, step["args"]),
        "ok": bool(step["ok"]),
        "summary": first[:160],
        "result": result,
        "ms": int(step["ms"] or 0) if "ms" in keys else 0,
        "round": 0,
    }


def _trace_meta(steps: list[dict]) -> dict:
    """一组工具调用的摘要：次数、轮数、失败数、耗时、各类工具各几次。"""
    verbs: dict[str, int] = {}
    for step in steps:
        verbs[step["verb"]] = verbs.get(step["verb"], 0) + 1
    return {
        "calls": len(steps),
        "rounds": len({step["round"] for step in steps if step["round"]}),
        "failed": sum(1 for step in steps if not step["ok"]),
        "ms": sum(step["ms"] for step in steps),
        "verbs": [{"verb": verb, "count": count} for verb, count in verbs.items()],
    }


def _agent_turn_bubbles(turn_rows, steps_by_msg, max_steps):
    """一轮里的 assistant 消息 → 页面气泡（正文与它自己的轨迹按顺序交错）。

    模型经常「先说一句 → 调工具 → 接着说」，所以不能把轨迹整轮折叠到回答
    上方：每一轮的正文和那一轮的工具调用算一组，按发生顺序排下来。思考过程
    也按轮挂回各自那一段，不拼成一坨塞在最上面。
    """
    assistants = [row for row in turn_rows if row["role"] == "assistant"]
    if not assistants:
        return []
    legacy = _legacy_turn_segments(
        assistants, steps_by_msg.get(assistants[-1]["id"], []))
    segments = legacy
    if segments is None:
        segments = [((row["content"] or ""), steps_by_msg.get(row["id"], []),
                     (row["reasoning"] or "").strip())
                    for row in assistants]

    # 连着几轮埋头查资料（中间一个字没说）：并成一个轨迹块，
    # 和聊天页流式时一样——只有「说过话」才算一段的边界。chunks 记住每条
    # 轨迹属于第几轮，界面上才能画出「第 N 轮」的分隔
    merged = []
    for index, item in enumerate(segments):
        text = item[0] or ""
        step_rows = item[1]
        reasoning = item[2] if len(item) > 2 else ""
        round_no = index + 1
        if not text.strip() and not step_rows:
            continue        # 只有空正文又没有轨迹的消息不占位置
        if not text.strip() and merged:
            merged[-1]["chunks"].append((round_no, step_rows))
            if reasoning:
                merged[-1]["reasoning"] = (merged[-1]["reasoning"] + "\n" + reasoning).strip()
            continue
        merged.append({"content": text, "reasoning": reasoning,
                       "chunks": [(round_no, step_rows)]})

    bubbles = []
    for item in merged:
        views = []
        for round_no, step_rows in item["chunks"]:
            for step in step_rows:
                view = _step_view(step)
                view["round"] = round_no
                views.append(view)
        bubbles.append({
            "role": "assistant",
            "content": item["content"],
            "reasoning": item["reasoning"].strip(),
            "steps": views,
            "trace": _trace_meta(views) if views else None,
        })
    if not bubbles:
        return []
    # 老数据整轮只有一份思考（挂在最后一条上）：放回第一段，别丢了
    if legacy is not None:
        reasoning = (assistants[-1]["reasoning"] or "").strip()
        if reasoning and not bubbles[0]["reasoning"]:
            bubbles[0]["reasoning"] = reasoning
    # 「到达上限」提示挂在最后一段带轨迹的气泡上；被用户中途停止的那一轮
    # 最后一段本身就带轨迹（没有收尾回答），不能当成「到上限」来标
    if (sum(len(bubble["steps"]) for bubble in bubbles) >= max_steps
            and not bubbles[-1]["steps"]):
        for bubble in reversed(bubbles):
            if bubble["steps"]:
                bubble["capped"] = True
                break
    return bubbles


def render_agent_session(request: Request, session_id: int):
    with db() as conn:
        current = get_agent_session(conn, session_id)
        if current is None:
            return redirect("/agent")
        rows = get_agent_history(conn, session_id)
        steps = _steps_by_message(conn, session_id)
        usage = _last_chat_usage(conn, "agent_messages", "session_id", session_id)
        sources = load_agent_sources(conn)
        agent_steps = clamp_steps(get_max_steps(conn, "knowledge_agent"), MAX_AGENT_STEPS)

    # 按提问切轮：一轮里的 tool 消息是给模型看的检索结果，不进气泡；
    # assistant 的正文与它自己的轨迹按发生顺序交错渲染
    turns: list[list] = []
    for row in rows:
        if row["role"] == "user" or not turns:
            turns.append([])
        turns[-1].append(row)

    messages = []
    for turn in turns:
        if turn[0]["role"] == "user":
            messages.append({"role": "user", "content": turn[0]["content"] or ""})
        messages.extend(_agent_turn_bubbles(turn, steps, agent_steps))
    return page(
        request, "agent_session.html",
        current=current, messages=messages, usage=usage,
        sources=sources,
        context_window=get_context_window("knowledge_agent"),
        max_steps=agent_steps,
        configured=is_configured("knowledge_agent"),
        thinking_available=supports_thinking("knowledge_agent"),
        back=f"/agent/{session_id}",
    )


@app.get("/agent/{session_id}")
def agent_session_page(request: Request, session_id: int):
    return render_agent_session(request, session_id)


@app.api_route("/agent/{session_id}/context", methods=["GET", "POST"])
async def agent_context_page(request: Request, session_id: int):
    """调试：展示下一次发给模型的完整上下文。

    system 里带着本次可检索的知识库清单，所以这里能直接看到模型「知道哪些来源」。
    工具轨迹不在其中——历史只回放问答正文。
    """
    draft = await _context_draft(request)
    with db() as conn:
        session = get_agent_session(conn, session_id)
        if session is None:
            return redirect("/agent")
        budget = get_context_window("knowledge_agent")
        history = prepare_history(get_agent_history(conn, session_id), budget)
        sources = load_agent_sources(conn)
        usage = _last_chat_usage(conn, "agent_messages", "session_id", session_id)
        tool_names = get_enabled_tool_names(conn, "knowledge_agent")
    messages = build_agent_messages(sources, history, draft, tool_names)
    for message in messages:
        if (message["role"] == "assistant" and message.get("tool_calls")
                and not (message.get("content") or "").strip()):
            # 只带 tool_calls、没有正文的 assistant：给它一个可读的展示文本
            message["display"] = "\n".join(
                f"[调用 {call['function']['name']}] {call['function']['arguments']}"
                for call in message["tool_calls"]
            )
    return _render_chat_context(
        request, capability="knowledge_agent", chat_title=session["name"],
        chat_url=f"/agent/{session_id}", messages=messages,
        history_count=len(history), draft=draft, usage=usage, has_resume=False,
        note="与 Codex / Claude Code 一样，历史里包含上一轮的工具调用与结果，"
             "所以追问能直接引用上一轮读到的代码。本轮即将发生的检索不在这里——"
             "它们要等这次请求返回后才会追加进历史。历史超预算时先压缩旧工具输出，"
             "再从最早整轮丢弃。",
    )


@app.post("/agent/{session_id}/send")
def agent_send(session_id: int, body: QuizSendIn):
    """用户发一条问题：先落库，再以 SSE 回传 Agent 的取数过程与回答。

    事件：step（开始调工具）/ tool（工具结束）/ delta（回答增量）/ done / error / stopped。
    与知识问答的区别是中间会穿插工具事件——页面据此实时显示它查了什么。
    """
    content = clean_empty_headings(body.content.strip())[:MAX_USER_CHARS]
    with db() as conn:
        session = get_agent_session(conn, session_id)
        if session is None:
            return {"ok": False, "error": "会话不存在"}
        if not content:
            return {"ok": False, "error": "消息内容为空"}
        budget = get_context_window("knowledge_agent")
        history = prepare_history(get_agent_history(conn, session_id), budget)
        sources = load_agent_sources(conn)
        # 深度思考由聊天框旁的按钮按轮决定，不落配置
        thinking = bool(body.thinking) and supports_thinking("knowledge_agent")
        cur = conn.execute(
            "INSERT INTO agent_messages (session_id, role, content, created_at) "
            "VALUES (?, 'user', ?, ?)",
            (session_id, content, now()),
        )
        user_msg_id = cur.lastrowid

    turn = chat_turn.register(_normalize_turn_id(body.turn_id))
    partial_rounds: list[dict] = [{"text": [], "steps": []}]
    partial_reasoning: list[str] = []

    def note_text(piece: str) -> None:
        # 工具调用之后又出正文 = 模型进了下一轮，另起一段
        if partial_rounds[-1]["steps"]:
            partial_rounds.append({"text": [], "steps": []})
        partial_rounds[-1]["text"].append(piece)

    def store_partial():
        """停止收尾：把界面上已经显示出来的正文与轨迹按轮落库。

        不还原完整的 assistant/tool transcript——停止的那一轮本来就没有
        「完整」可言；但每轮的正文和它自己的轨迹要分开存，刷新后仍按
        「正文 → 工具 → 正文」的真实顺序显示。
        """
        rows = [("".join(rnd["text"]).strip(), rnd["steps"]) for rnd in partial_rounds]
        rows = [item for item in rows if item[0] or item[1]]
        if not any(text for text, _ in rows):
            return          # 一个字都没出：不留半轮
        with db() as conn:
            ts = now()
            msg_id = None
            first_id = None
            for text, steps in rows:
                cur = conn.execute(
                    "INSERT INTO agent_messages (session_id, role, content, created_at) "
                    "VALUES (?, 'assistant', ?, ?)",
                    (session_id, text, ts),
                )
                msg_id = cur.lastrowid
                if first_id is None:
                    first_id = msg_id
                if steps:
                    conn.execute(
                        "UPDATE agent_messages SET step_count = ? WHERE id = ?",
                        (len(steps), msg_id))
                    conn.executemany(
                        "INSERT INTO agent_steps "
                        "(message_id, seq, tool, args, ok, result, ms, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        [(msg_id, s["seq"], s["tool"], s["args"],
                          1 if s["ok"] else 0, s["result"], int(s.get("ms") or 0), ts)
                         for s in steps],
                    )
            # 思考过程是整轮流出来的：挂在第一段上，和界面上思考块的位置一致
            conn.execute(
                "UPDATE agent_messages SET reasoning = ? WHERE id = ?",
                ("".join(partial_reasoning).strip(), first_id or msg_id))
            conn.execute("UPDATE agent_sessions SET updated_at = ? WHERE id = ?",
                         (now(), session_id))

    def save_partial():
        try:
            turn.store_now(store_partial)
        except Exception:      # 收尾失败也不该把停止请求变成 500
            log.exception("保存停止时的部分回答失败")

    def sse():
        try:
            try:
                cfgs = resolve_configs("knowledge_agent")
                with db() as conn:
                    tool_names = get_enabled_tool_names(conn, "knowledge_agent")
                    agent_steps = clamp_steps(get_max_steps(conn, "knowledge_agent"),
                                              MAX_AGENT_STEPS)
                gen = run_knowledge_agent(sources, history, content, cfgs,
                                          budget_tokens=budget,
                                          tool_names=tool_names,
                                          max_steps=agent_steps,
                                          thinking=thinking)
            except (AIError, AgentError) as exc:
                with db() as conn:
                    conn.execute("DELETE FROM agent_messages WHERE id = ?", (user_msg_id,))
                yield _sse_event("error", {"error": str(exc)})
                return

            try:
                while True:
                    try:
                        kind, payload = next(gen)
                    except StopIteration as stop:
                        result = stop.value
                        break
                    if turn.cancelled:
                        gen.close()
                        save_partial()
                        yield _sse_event("stopped", {})
                        return
                    if kind == "text":
                        note_text(payload)
                        yield _sse_event("delta", {"t": payload})
                    elif kind == "reasoning":
                        partial_reasoning.append(payload)
                        yield _sse_event("reasoning", {"t": payload})
                    elif kind == "step":
                        partial_rounds[-1]["steps"].append({
                            "seq": payload["seq"], "tool": payload["tool"],
                            "args": payload.get("args") or "", "ok": True,
                            "result": "", "ms": 0})
                        yield _sse_event("step", payload)
                    else:
                        for rnd in partial_rounds:
                            for item in rnd["steps"]:
                                if item["seq"] == payload.get("seq"):
                                    item["ok"] = bool(payload.get("ok"))
                                    item["result"] = payload.get("result") or \
                                        payload.get("summary") or ""
                                    item["ms"] = int(payload.get("ms") or 0)
                        yield _sse_event("tool", payload)
            except GeneratorExit:
                # 客户端中途断开：已生成的部分照样留着，刷新后还能看到
                save_partial()
                raise
            except (AIError, AgentError) as exc:
                if turn.cancelled:      # 停止先到、错误后到：按停止收尾
                    save_partial()
                    yield _sse_event("stopped", {})
                    return
                with db() as conn:
                    conn.execute("DELETE FROM agent_messages WHERE id = ?", (user_msg_id,))
                yield _sse_event("error", {"error": str(exc)})
                return

            usage = result.get("usage") or {}
            steps = result.get("steps") or []
            transcript = result.get("messages") or []

            def store():
                """把本轮 transcript（assistant / tool 消息）按顺序落库。

                每条 assistant 只存它自己那一轮的正文，工具轨迹挂回同一轮——
                页面才能按「正文 → 工具 → 正文」的真实顺序画出来（见
                _agent_turn_bubbles）。token 用量、总轮数与思考过程记在最后
                一条 assistant 上：用量页只关心「最近一次请求」。
                """
                with db() as conn:
                    ts = now()
                    msg_id = None       # 最后一条 assistant（用量与思考挂它）
                    ids = []            # transcript 下标 → 落库后的消息 id
                    for row in transcript:
                        cur = conn.execute(
                            "INSERT INTO agent_messages "
                            "(session_id, role, content, reasoning, tool_calls, "
                            " tool_call_id, created_at) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (session_id, row["role"], row.get("content") or "",
                             row.get("reasoning") or "",
                             json.dumps(row["tool_calls"], ensure_ascii=False)
                             if row.get("tool_calls") else "",
                             row.get("tool_call_id") or "", ts),
                        )
                        ids.append(cur.lastrowid)
                        if row["role"] == "assistant":
                            msg_id = cur.lastrowid
                    if msg_id is None:      # 兜底：极端情况下没有 transcript 也不能丢回答
                        cur = conn.execute(
                            "INSERT INTO agent_messages "
                            "(session_id, role, content, reasoning, created_at) "
                            "VALUES (?, 'assistant', ?, ?, ?)",
                            (session_id, result["answer"],
                             (result.get("reasoning") or "").strip(), ts))
                        msg_id = cur.lastrowid
                    conn.execute(
                        "UPDATE agent_messages SET step_count = ?, prompt_tokens = ?, "
                        "completion_tokens = ? WHERE id = ?",
                        (len(steps), usage.get("prompt_tokens", 0) or 0,
                         usage.get("completion_tokens", 0) or 0, msg_id),
                    )
                    if steps:
                        conn.executemany(
                            "INSERT INTO agent_steps "
                            "(message_id, seq, tool, args, ok, result, ms, created_at) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            [(_round_message_id(s, ids, msg_id), s["seq"], s["tool"],
                              s["args"], 1 if s["ok"] else 0, s["result"],
                              int(s.get("ms") or 0), ts)
                             for s in steps],
                        )
                    conn.execute(
                        "UPDATE agent_sessions SET updated_at = ? WHERE id = ?",
                        (now(), session_id),
                    )
                return {"message_id": msg_id}

            saved = turn.finish(store)
            if saved is None:
                yield _sse_event("stopped", {})
                return
            yield _sse_event("done", {
                "reply": result["answer"],
                "reasoning": (result.get("reasoning") or "").strip(),
                "steps": [{"seq": s["seq"], "tool": s["tool"], "ok": s["ok"]} for s in steps],
                "rounds": result.get("rounds") or 0,
                "truncated": result.get("truncated", False),
                "usage": usage or None,
            })
        finally:
            chat_turn.unregister(turn)

    return StreamingResponse(
        sse(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/agent/{session_id}/stop")
def agent_stop(session_id: int, body: QuizSendIn):
    return {"ok": True, "stopped": chat_turn.cancel(body.turn_id)}


@app.post("/agent/{session_id}/reset")
def agent_reset(session_id: int):
    """重新开始：清空对话与轨迹（检索范围始终是整个知识库，无需重置）。"""
    with db() as conn:
        if get_agent_session(conn, session_id) is None:
            return redirect("/agent")
        conn.execute("DELETE FROM agent_messages WHERE session_id = ?", (session_id,))
    return redirect(f"/agent/{session_id}")


@app.post("/agent/{session_id}/delete")
def agent_delete(session_id: int):
    with db() as conn:
        conn.execute("DELETE FROM agent_sessions WHERE id = ?", (session_id,))
    return redirect("/agent")


# ---------- 知识库 ----------

def k_url(base: str, stype: str = "", q: str = "") -> str:
    params = {}
    if stype:
        params["stype"] = stype
    if q:
        params["q"] = q
    return base + (f"?{urlencode(params)}" if params else "")


def _run_extraction(conn, source_id: int) -> None:
    """执行内容解析并写回该行。失败只记录 status/error，保留已有内容。"""
    row = conn.execute("SELECT * FROM knowledge_sources WHERE id = ?", (source_id,)).fetchone()
    if row is None:
        return
    ts = now()
    try:
        if row["source_type"] == "pdf":
            content, meta = extract_pdf(ROOT / row["file_path"])
        elif row["source_type"] == "url":
            content, meta = fetch_url(row["uri"])
        else:
            # 文件夹只登记地址：确认目录还在就行，不读取、不聚合内容
            content, meta = "", check_folder(Path(row["uri"]))
    except KnowledgeError as exc:
        conn.execute(
            "UPDATE knowledge_sources SET status = 'failed', error = ?, updated_at = ? WHERE id = ?",
            (str(exc), ts, source_id),
        )
        return
    except Exception as exc:  # 未预期异常也收敛为解析失败，不让录入接口 500
        conn.execute(
            "UPDATE knowledge_sources SET status = 'failed', error = ?, updated_at = ? WHERE id = ?",
            (f"{type(exc).__name__}: {exc}"[:200], ts, source_id),
        )
        return
    # 网页解析成功后，若名称还是录入时的占位（URL 本身），改用网页标题
    rename = meta.get("title") if (row["source_type"] == "url" and row["name"] == row["uri"]) else None
    if rename:
        conn.execute(
            "UPDATE knowledge_sources SET status = 'ready', error = '', content = ?, meta = ?, name = ?, updated_at = ? WHERE id = ?",
            (content, json.dumps(meta, ensure_ascii=False), rename, ts, source_id),
        )
    else:
        conn.execute(
            "UPDATE knowledge_sources SET status = 'ready', error = '', content = ?, meta = ?, updated_at = ? WHERE id = ?",
            (content, json.dumps(meta, ensure_ascii=False), ts, source_id),
        )


def _valid_module(conn, module_id: int):
    """module_id 落在现有分类里才关联，否则不关联（NULL）。"""
    if module_id and get_category(conn, module_id) is not None:
        return module_id
    return None


def get_knowledge(conn, source_id: int):
    return conn.execute("SELECT * FROM knowledge_sources WHERE id = ?", (source_id,)).fetchone()


@app.get("/knowledge")
def knowledge_home(request: Request):
    """知识库首页：与题库共用的分类网格，展示各分类的知识份数。"""
    with db() as conn:
        categories = conn.execute(
            """
            SELECT m.*, COUNT(k.id) AS ktotal,
                   SUM(CASE WHEN k.status = 'ready' THEN 1 ELSE 0 END) AS ready,
                   SUM(CASE WHEN k.status = 'failed' THEN 1 ELSE 0 END) AS failed
            FROM modules m
            LEFT JOIN knowledge_sources k ON k.module_id = m.id
            GROUP BY m.id
            ORDER BY m.sort_order, m.id
            """
        ).fetchall()
        # 标题的份数只算「挂在某个分类下」的来源：首页网格就是按分类数的，
        # 若把未关联分类的来源也算进来，标题会比所有方块之和多，看着像删了没生效。
        # 未关联的来源仍可在「总览」里看到和处理。
        stats = conn.execute(
            "SELECT COUNT(*) AS total, "
            "COALESCE(SUM(status = 'failed'), 0) AS failed FROM knowledge_sources "
            "WHERE module_id IS NOT NULL"
        ).fetchone()
    return page(request, "knowledge_home.html", categories=categories, stats=stats)


def render_knowledge_list(request: Request, category_id: int = 0,
                          stype: str = "", q: str = ""):
    """知识列表：总览（跨分类）或单个分类，结构同题目列表。"""
    if stype not in TYPE_LABELS:
        stype = ""
    q = q.strip()

    with db() as conn:
        current = None
        if category_id:
            current = get_category(conn, category_id)
            if current is None:
                return redirect("/knowledge")
        categories = load_categories(conn)

        sql = """
            SELECT k.*, m.name AS category_name
            FROM knowledge_sources k LEFT JOIN modules m ON m.id = k.module_id
            WHERE 1 = 1
        """
        args: list = []
        if current is not None:
            sql += " AND k.module_id = ?"
            args.append(current["id"])
        if stype:
            sql += " AND k.source_type = ?"
            args.append(stype)
        if q:
            sql += " AND (k.name LIKE ? OR k.uri LIKE ?)"
            args += [f"%{q}%", f"%{q}%"]
        sql += " ORDER BY k.updated_at DESC, k.id DESC"

        cond = " WHERE module_id = ?" if current is not None else ""
        and_cond = " AND module_id = ?" if current is not None else ""
        cat_args = (current["id"],) if current is not None else ()
        counts = {r[0]: r[1] for r in conn.execute(
            "SELECT source_type, COUNT(*) FROM knowledge_sources" + cond + " GROUP BY source_type",
            cat_args,
        )}
        failed = conn.execute(
            "SELECT COUNT(*) AS c FROM knowledge_sources WHERE status = 'failed'" + and_cond,
            cat_args,
        ).fetchone()["c"]
        sources = conn.execute(sql, args).fetchall()

    base = f"/knowledge/categories/{current['id']}" if current is not None else "/knowledge/overview"
    tab_urls = {key: k_url(base, key, q) for key in TYPE_LABELS}
    tab_urls[""] = k_url(base, "", q)

    return page(
        request, "knowledge_list.html",
        sources=sources, current=current, categories=categories,
        counts=counts, total=sum(counts.values()), failed=failed,
        stype=stype, q=q, tab_urls=tab_urls, base=base,
    )


@app.get("/knowledge/overview")
def knowledge_overview(request: Request, stype: str = "", q: str = ""):
    return render_knowledge_list(request, 0, stype, q)


@app.get("/knowledge/categories/{category_id}")
def knowledge_category_page(request: Request, category_id: int, stype: str = "", q: str = ""):
    return render_knowledge_list(request, category_id, stype, q)


@app.get("/knowledge/browse")
def knowledge_browse(path: str = ""):
    """本地目录浏览数据：给添加面板的「浏览」弹窗用（仅列目录，本地应用）。"""
    path = (path or "").strip()
    if not path:
        drives = [f"{c}:\\" for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" if Path(f"{c}:\\").is_dir()]
        return {"path": "", "parent": None, "entries": drives, "missing": False}
    p = Path(path)
    if not p.is_dir():
        return {"path": path, "parent": None, "entries": [], "missing": True}
    p = p.resolve()
    try:
        entries = sorted(d.name for d in p.iterdir() if d.is_dir())
    except OSError:
        entries = []  # 无权限或特殊目录，按空目录处理
    parent = str(p.parent) if p.parent != p else None  # 盘符根的上级是自身 → 顶层
    return {"path": str(p), "parent": parent, "entries": entries, "missing": False}


@app.post("/knowledge/pdf")
async def knowledge_upload_pdf(file: UploadFile = File(None), module_id: int = Form(0)):
    filename = Path(file.filename or "").name if file else ""
    if not filename.lower().endswith(".pdf"):
        return redirect("/knowledge")
    with db() as conn:
        # 先落库拿到 id，再落盘到 data/files/knowledge/<id>/source.pdf
        ts = now()
        cur = conn.execute(
            "INSERT INTO knowledge_sources (module_id, name, source_type, created_at, updated_at) "
            "VALUES (?, ?, 'pdf', ?, ?)",
            (_valid_module(conn, module_id), filename, ts, ts),
        )
        source_id = cur.lastrowid
        dest_dir = source_dir(source_id)
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / "source.pdf"

        size = 0
        overflow = False
        with dest.open("wb") as out:
            while True:
                chunk = await file.read(1 << 20)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_FILE_BYTES:
                    overflow = True
                    break
                out.write(chunk)
        if overflow or size == 0:
            shutil.rmtree(dest_dir, ignore_errors=True)
            conn.execute("DELETE FROM knowledge_sources WHERE id = ?", (source_id,))
            return redirect("/knowledge")
        conn.execute(
            "UPDATE knowledge_sources SET file_path = ?, file_size = ? WHERE id = ?",
            (dest.relative_to(ROOT).as_posix(), size, source_id),
        )
        _run_extraction(conn, source_id)
    return redirect("/knowledge")


@app.post("/knowledge/url")
def knowledge_add_url(url: str = Form(""), module_id: int = Form(0)):
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        return redirect("/knowledge")
    with db() as conn:
        ts = now()
        cur = conn.execute(
            "INSERT INTO knowledge_sources (module_id, name, source_type, uri, created_at, updated_at) "
            "VALUES (?, ?, 'url', ?, ?, ?)",
            (_valid_module(conn, module_id), url, url, ts, ts),
        )
        _run_extraction(conn, cur.lastrowid)
    return redirect("/knowledge")


@app.post("/knowledge/folder")
def knowledge_add_folder(path: str = Form(""), module_id: int = Form(0)):
    folder = Path(path.strip()).resolve()
    if not folder.is_dir():
        return redirect("/knowledge")
    with db() as conn:
        ts = now()
        cur = conn.execute(
            "INSERT INTO knowledge_sources (module_id, name, source_type, uri, created_at, updated_at) "
            "VALUES (?, ?, 'folder', ?, ?, ?)",
            (_valid_module(conn, module_id), folder.name or str(folder), str(folder), ts, ts),
        )
        _run_extraction(conn, cur.lastrowid)
    return redirect("/knowledge")


@app.get("/knowledge/{source_id}")
def knowledge_detail(request: Request, source_id: int):
    with db() as conn:
        item = get_knowledge(conn, source_id)
        if item is None:
            return redirect("/knowledge")
        category_name = None
        if item["module_id"]:
            category = get_category(conn, item["module_id"])
            category_name = category["name"] if category else None
    return page(request, "knowledge_detail.html", item=item, category_name=category_name)


@app.get("/knowledge/{source_id}/file")
def knowledge_file(source_id: int):
    with db() as conn:
        item = get_knowledge(conn, source_id)
    if item is None or item["source_type"] != "pdf":
        return redirect("/knowledge")
    path = ROOT / item["file_path"]
    if not path.is_file():
        return redirect(f"/knowledge/{source_id}")
    return FileResponse(path, media_type="application/pdf", filename=item["name"])


@app.post("/knowledge/{source_id}/refresh")
def knowledge_refresh(source_id: int):
    with db() as conn:
        if get_knowledge(conn, source_id) is None:
            return redirect("/knowledge")
        _run_extraction(conn, source_id)
    return redirect(f"/knowledge/{source_id}")


@app.post("/knowledge/{source_id}/delete")
def knowledge_delete(source_id: int):
    with db() as conn:
        item = get_knowledge(conn, source_id)
        if item is None:
            return redirect("/knowledge")
        conn.execute("DELETE FROM knowledge_sources WHERE id = ?", (source_id,))
    if item["source_type"] == "pdf":
        shutil.rmtree(source_dir(source_id), ignore_errors=True)
    return redirect("/knowledge")


# ---------- 图库：场景 / 角色 / 物品 ----------

@app.get("/gallery")
def gallery_home(request: Request):
    with db() as conn:
        groups = gallery_service.load_groups(conn)
    return page(request, "gallery_home.html", groups=groups)


@app.get("/gallery/groups/{group_key}")
def gallery_group_page(request: Request, group_key: str, name: str = ""):
    label = gallery_service.GROUP_LABELS.get(group_key)
    if label is None:
        return redirect("/gallery")
    with db() as conn:
        categories = gallery_service.list_categories(conn, group_key)
    return page(request, "gallery_group.html", group_key=group_key,
                group_label=label, categories=categories, name=name,
                note=request.query_params.get("note", ""),
                error=request.query_params.get("error", ""))


@app.post("/gallery/groups/{group_key}/categories")
def gallery_category_create(group_key: str, name: str = Form("")):
    if group_key not in gallery_service.GROUP_LABELS:
        return redirect("/gallery")
    try:
        with db() as conn:
            gallery_service.create_category(conn, group_key, name)
    except gallery_service.GalleryError as exc:
        return redirect(f"/gallery/groups/{group_key}?" + urlencode(
            {"error": str(exc), "name": name.strip()}))
    return redirect(f"/gallery/groups/{group_key}?" + urlencode({"note": "分类已创建"}))


@app.get("/gallery/categories/{category_id}")
def gallery_category_page(request: Request, category_id: int):
    with db() as conn:
        category = gallery_service.get_category(conn, category_id)
        if category is None:
            return redirect("/gallery")
        images = gallery_service.list_images(conn, category_id)
    return page(request, "gallery_category.html", category=category,
                group_label=gallery_service.GROUP_LABELS.get(
                    category["group_key"], category["group_key"]),
                images=images,
                max_files=gallery_service.MAX_FILES,
                max_mb=gallery_service.MAX_IMAGE_BYTES // 1024 // 1024,
                note=request.query_params.get("note", ""),
                error=request.query_params.get("error", ""))


@app.post("/gallery/categories/{category_id}/upload")
async def gallery_upload(category_id: int, files: list[UploadFile] = File(...)):
    with db() as conn:
        category = gallery_service.get_category(conn, category_id)
    if category is None:
        return redirect("/gallery")
    if len(files) > gallery_service.MAX_FILES:
        return redirect(f"/gallery/categories/{category_id}?" + urlencode(
            {"error": f"一次最多上传 {gallery_service.MAX_FILES} 张图片"}))
    if not files:
        return redirect(f"/gallery/categories/{category_id}?" + urlencode(
            {"error": "请选择图片"}))

    def _save(raw: bytes, original_name: str, ext: str) -> None:
        with db() as conn:
            gallery_service.save_image(conn, category_id, raw, original_name, ext)

    saved = 0
    skipped = 0
    errors: list[str] = []
    for upload in files:
        filename = Path(upload.filename or "").name
        ext = Path(filename).suffix.lower()
        if ext not in gallery_service.IMAGE_EXTS:
            errors.append(f"{filename or '未命名图片'}：格式不支持")
            await upload.close()
            continue
        raw = await upload.read(gallery_service.MAX_IMAGE_BYTES + 1)
        await upload.close()
        if len(raw) > gallery_service.MAX_IMAGE_BYTES:
            errors.append(
                f"{filename}：超过 {gallery_service.MAX_IMAGE_BYTES // 1024 // 1024}MB"
            )
            continue
        try:
            await run_in_threadpool(_save, raw, filename, ext)
            saved += 1
        except gallery_service.DuplicateImageError:
            # 同分类里已经有内容相同的图：连点上传时每次都会走到这里，
            # 属于正常跳过而不是错误。
            skipped += 1
        except gallery_service.GalleryError as exc:
            errors.append(f"{filename}：{exc}")
        except Exception:
            errors.append(f"{filename}：保存失败")

    params: dict[str, str] = {}
    notes: list[str] = []
    if saved:
        notes.append(f"已上传 {saved} 张图片")
    if skipped:
        notes.append(f"跳过 {skipped} 张重复图片（内容完全相同，分类里已经有了）")
    if notes:
        params["note"] = "；".join(notes)
    if errors:
        params["error"] = "；".join(errors[:5]) + ("…" if len(errors) > 5 else "")
    if not params:
        params["error"] = "没有可上传的图片"
    return redirect(f"/gallery/categories/{category_id}?" + urlencode(params))


@app.post("/gallery/categories/{category_id}/delete")
def gallery_category_delete(category_id: int):
    with db() as conn:
        category = gallery_service.get_category(conn, category_id)
        if category is None:
            return redirect("/gallery")
        group_key = category["group_key"]
        try:
            gallery_service.delete_category(conn, category_id)
        except gallery_service.GalleryError as exc:
            return redirect(f"/gallery/categories/{category_id}?" + urlencode(
                {"error": str(exc)}))
    return redirect(f"/gallery/groups/{group_key}?" + urlencode({"note": "分类已删除"}))


def _gallery_file(image_id: int, thumb: bool):
    with db() as conn:
        image = gallery_service.get_image(conn, image_id)
    if image is None:
        raise HTTPException(status_code=404, detail="图片不存在")
    rel = image["thumb_path"] if thumb else image["file_path"]
    path = gallery_service.resolve_file(rel)
    media_type = image["mime"]
    if thumb and image["thumb_path"]:
        media_type = "image/webp"
    if path is None and thumb:
        path = gallery_service.resolve_file(image["file_path"])
        media_type = image["mime"]
    if path is None:
        raise HTTPException(status_code=404, detail="图片文件不存在")
    return FileResponse(path, media_type=media_type,
                        headers={"Cache-Control": "private, max-age=3600"})


@app.get("/gallery/images/{image_id}/thumb")
def gallery_image_thumb(image_id: int):
    return _gallery_file(image_id, True)


@app.get("/gallery/images/{image_id}/file")
def gallery_image_file(image_id: int):
    return _gallery_file(image_id, False)


@app.get("/gallery/images/{image_id}")
def gallery_image_page(request: Request, image_id: int):
    with db() as conn:
        image = gallery_service.get_image(conn, image_id)
        if image is None:
            return redirect("/gallery")
        prev_image, next_image = gallery_service.image_neighbors(conn, image_id)
    return page(request, "gallery_image.html", image=image,
                group_label=gallery_service.GROUP_LABELS.get(
                    image["group_key"], image["group_key"]),
                prev_image=prev_image, next_image=next_image,
                note=request.query_params.get("note", ""),
                error=request.query_params.get("error", ""))


@app.post("/gallery/images/{image_id}/delete")
def gallery_image_delete(image_id: int):
    with db() as conn:
        image = gallery_service.get_image(conn, image_id)
        if image is None:
            return redirect("/gallery")
        category_id = image["category_id"]
        try:
            gallery_service.delete_image(conn, image_id)
        except gallery_service.GalleryError as exc:
            return redirect(f"/gallery/images/{image_id}?" + urlencode(
                {"error": str(exc)}))
    return redirect(f"/gallery/categories/{category_id}?" + urlencode(
        {"note": "图片已删除"}))


# ---------- 提示词生成器 ----------

@app.get("/promptgen")
def promptgen_page(request: Request):
    """生成器主页面：左边勾选槽位片段，右边实时拼出完整提示词。

    槽位按生成方式分三组：图生图（有参考图，只写要改什么）、文生图
    （没有参考图，要多写一段角色信息）、动态图 GIF；另外还有一套独立的
    战锤 40K 模块。页面一次给出全部槽位，具体显示哪一组由前端切换，
    前端拼装时也只拼当前这一组。
    """
    with db() as conn:
        slots = promptgen_service.list_slots(conn)
        recipes = promptgen_service.list_recipes(conn)
    return page(request, "promptgen.html", slots=slots, recipes=recipes,
                gen_modes=promptgen_service.GEN_MODES,
                gen_mode_labels=promptgen_service.GEN_MODE_LABELS,
                gen_mode_media=promptgen_service.GEN_MODE_MEDIA,
                gen_mode_modules=promptgen_service.GEN_MODE_MODULE,
                mode_labels=promptgen_service.MODE_LABELS,
                module_labels=promptgen_service.MODULE_LABELS,
                tag_source_keys=promptgen_service.TAG_SOURCE_KEYS,
                note=request.query_params.get("note", ""),
                error=request.query_params.get("error", ""))


@app.get("/promptgen/manage")
def promptgen_manage(request: Request):
    """模块库管理：增删改槽位和片段。"""
    with db() as conn:
        slots = promptgen_service.list_slots(conn)
    return page(request, "promptgen_manage.html", slots=slots,
                mode_labels=promptgen_service.MODE_LABELS,
                module_labels=promptgen_service.MODULE_LABELS,
                scope_options=promptgen_service.SCOPE_OPTIONS,
                slot_scope=promptgen_service.slot_scope,
                note=request.query_params.get("note", ""),
                error=request.query_params.get("error", ""))


@app.post("/promptgen/seed")
def promptgen_seed(reset: str = Form("")):
    """灌入示例模块库。

    默认只补不存在的槽位；reset=1 时先清空再灌入（升级示例库内容用）。
    """
    with db() as conn:
        result = promptgen_service.seed_defaults(conn, reset=bool(reset))
    if result["reset"]:
        return redirect("/promptgen?" + urlencode({
            "note": f"示例模块库已重置：{result['slots']} 个槽位、{result['fragments']} 个片段"}))
    if not result["slots"] and not result["updated"]:
        return redirect("/promptgen?" + urlencode({"note": "示例模块库已经在了，没有新增"}))
    return redirect("/promptgen?" + urlencode({
        "note": f"已载入示例模块库：新增 {result['slots']} 个槽位、"
                f"{result['fragments']} 个片段"
                + (f"，同步 {result['updated']} 个槽位的生成方式" if result["updated"] else "")}))


@app.post("/promptgen/build")
def promptgen_build(request: Request, picks: str = Form("[]"), mode: str = Form("")):
    """服务端拼装：给接口调用和前端校验用，返回拼好的文本和缺失的必选槽位。"""
    with db() as conn:
        text, missing = promptgen_service.build_prompt(conn, picks, mode)
    return JSONResponse({"text": text, "missing": missing})


@app.post("/promptgen/recipes")
def promptgen_recipe_create(name: str = Form(...), picks: str = Form("[]"),
                            note: str = Form("")):
    try:
        with db() as conn:
            promptgen_service.create_recipe(conn, name, picks, note)
    except promptgen_service.PromptGenError as exc:
        return redirect("/promptgen?" + urlencode({"error": str(exc)}))
    return redirect("/promptgen?" + urlencode({"note": "配方已保存"}))


@app.post("/promptgen/recipes/{recipe_id}/delete")
def promptgen_recipe_delete(recipe_id: int):
    with db() as conn:
        promptgen_service.delete_recipe(conn, recipe_id)
    return redirect("/promptgen?" + urlencode({"note": "配方已删除"}))


@app.post("/promptgen/slots")
def promptgen_slot_create(key: str = Form(...), label: str = Form(...),
                          hint: str = Form(""), multi: str = Form(""),
                          required: str = Form(""), scope: str = Form("image:both")):
    try:
        medium, mode, module = promptgen_service.parse_scope(scope)
        with db() as conn:
            promptgen_service.create_slot(conn, key, label, hint,
                                          multi=bool(multi), required=bool(required),
                                          mode=mode, medium=medium, module=module)
    except promptgen_service.PromptGenError as exc:
        return redirect("/promptgen/manage?" + urlencode({"error": str(exc)}))
    return redirect("/promptgen/manage?" + urlencode({"note": "槽位已创建"}))


@app.post("/promptgen/slots/{slot_id}/update")
def promptgen_slot_update(slot_id: int, label: str = Form(...), hint: str = Form(""),
                          multi: str = Form(""), required: str = Form(""),
                          scope: str = Form("image:both")):
    try:
        medium, mode, module = promptgen_service.parse_scope(scope)
        with db() as conn:
            promptgen_service.update_slot(conn, slot_id, label, hint,
                                          multi=bool(multi), required=bool(required),
                                          mode=mode, medium=medium, module=module)
    except promptgen_service.PromptGenError as exc:
        return redirect("/promptgen/manage?" + urlencode({"error": str(exc)}))
    return redirect("/promptgen/manage?" + urlencode({"note": "槽位已更新"}))


@app.post("/promptgen/slots/{slot_id}/delete")
def promptgen_slot_delete(slot_id: int):
    with db() as conn:
        promptgen_service.delete_slot(conn, slot_id)
    return redirect("/promptgen/manage?" + urlencode({"note": "槽位已删除，连同它下面的片段"}))


@app.post("/promptgen/slots/{slot_id}/move")
def promptgen_slot_move(slot_id: int, direction: str = Form(...)):
    with db() as conn:
        promptgen_service.move_slot(conn, slot_id, direction)
    return redirect("/promptgen/manage")


@app.post("/promptgen/slots/{slot_id}/fragments")
def promptgen_fragment_create(slot_id: int, label: str = Form(...), text: str = Form(...)):
    try:
        with db() as conn:
            promptgen_service.create_fragment(conn, slot_id, label, text)
    except promptgen_service.PromptGenError as exc:
        return redirect("/promptgen/manage?" + urlencode({"error": str(exc)}))
    return redirect("/promptgen/manage?" + urlencode({"note": "片段已添加"}))


@app.post("/promptgen/fragments/{fragment_id}/update")
def promptgen_fragment_update(fragment_id: int, label: str = Form(...),
                              text: str = Form(...), back: str = Form("")):
    try:
        with db() as conn:
            promptgen_service.update_fragment(conn, fragment_id, label, text)
    except promptgen_service.PromptGenError as exc:
        return redirect("/promptgen/manage?" + urlencode({"error": str(exc)}))
    return redirect(safe_back(back, "/promptgen/manage") + "?" + urlencode({"note": "片段已更新"}))


@app.post("/promptgen/fragments/{fragment_id}/delete")
def promptgen_fragment_delete(fragment_id: int, back: str = Form("")):
    with db() as conn:
        promptgen_service.delete_fragment(conn, fragment_id)
    return redirect(safe_back(back, "/promptgen/manage") + "?" + urlencode({"note": "片段已删除"}))


@app.post("/promptgen/fragments/{fragment_id}/move")
def promptgen_fragment_move(fragment_id: int, direction: str = Form(...),
                            back: str = Form("")):
    with db() as conn:
        promptgen_service.move_fragment(conn, fragment_id, direction)
    return redirect(safe_back(back, "/promptgen/manage"))


# ---------- 每日任务：按日期 + 自定义时间段记录 ----------

def _daily_url(day: str = "", **params) -> str:
    """拼每日任务页面地址；空参数直接跳过（note / error 为空时不带在 URL 上）。"""
    if day:
        params["date"] = day
    query = {key: value for key, value in params.items() if value}
    return "/daily" + (f"?{urlencode(query)}" if query else "")


def _render_daily(request: Request, day: str, *, note: str = "", error: str = "",
                  add_form: dict | None = None,
                  edit_state: dict | None = None):
    with db() as conn:
        slots = daily_service.list_slots(conn, day)
        week = daily_service.week_view(conn, day)
    current = date.fromisoformat(day)
    return page(
        request, "daily.html",
        day=day,
        day_info=daily_service.day_title(day),
        stats=daily_service.day_stats(slots),
        slots=slots,
        week=week,
        prev_day=(current - timedelta(days=1)).isoformat(),
        next_day=(current + timedelta(days=1)).isoformat(),
        add_form=add_form or daily_service.suggest_add_form(slots),
        edit_state=edit_state,
        max_content=daily_service.MAX_CONTENT,
        note=note,
        error=error,
    )


@app.get("/daily")
def daily_page(request: Request, day: str = Query("", alias="date"),
               note: str = "", error: str = ""):
    # 日期参数缺失或不合法时回到今天，不让手写错的链接报错
    parsed = daily_service.parse_day(day)
    key = parsed.isoformat() if parsed else daily_service.today_str()
    return _render_daily(request, key, note=note, error=error)


@app.post("/daily/slots")
def daily_slot_create(request: Request, day: str = Form(""),
                      start_time: str = Form(""), end_time: str = Form(""),
                      content: str = Form("")):
    parsed = daily_service.parse_day(day)
    key = parsed.isoformat() if parsed else daily_service.today_str()
    try:
        with db() as conn:
            daily_service.create_slot(conn, key, start_time, end_time, content)
    except daily_service.DailyError as exc:
        # 校验失败不跳转：留在当天页面回显错误，并把刚填的起止时间和内容回填到表单，
        # 改一下时间就能重新提交，不用重写内容。
        return _render_daily(request, key, error=str(exc), add_form={
            "start_time": start_time, "end_time": end_time, "content": content,
        })
    return redirect(_daily_url(key, note="时间段已添加"))


@app.post("/daily/slots/{slot_id}/update")
def daily_slot_update(request: Request, slot_id: int,
                      start_time: str = Form(""), end_time: str = Form(""),
                      content: str = Form("")):
    with db() as conn:
        row = daily_service.get_slot(conn, slot_id)
    if row is None:
        return redirect(_daily_url(error="时间段不存在，可能已经被删除"))
    day = row["day"]
    try:
        with db() as conn:
            daily_service.update_slot(conn, slot_id, start_time, end_time, content)
    except daily_service.DailyError as exc:
        # 和新增一致：回显错误并让这一条的编辑框保持展开、回填刚提交的值
        return _render_daily(request, day, error=str(exc), edit_state={
            "slot_id": slot_id, "start_time": start_time, "end_time": end_time,
            "content": content,
        })
    return redirect(_daily_url(day, note="时间段已保存"))


@app.post("/daily/slots/{slot_id}/delete")
def daily_slot_delete(slot_id: int):
    try:
        with db() as conn:
            day = daily_service.delete_slot(conn, slot_id)
    except daily_service.DailyError as exc:
        return redirect(_daily_url(error=str(exc)))
    return redirect(_daily_url(day, note="时间段已删除"))


# ---------- 小说：书架 / 目录 / 阅读器 ----------

@app.get("/novels")
def novels_home(request: Request):
    with db() as conn:
        items = novel_service.list_root_items(conn)
        actives = novel_import.active_jobs(conn)
    # 根级是混合列表：书架和散书同级，按各自 sort_order 混排
    return page(request, "novels.html", items=items,
                active_jobs=[novel_import.job_payload(j) for j in actives],
                active_job=novel_import.job_payload(actives[0]) if actives else None,
                note=request.query_params.get("note", ""),
                error=request.query_params.get("error", ""))


@app.post("/novels/reorder")
async def novels_reorder(request: Request):
    """拖拽排序：根级混合列表（书架 + 散书）或某个书架内的小说顺序。"""
    try:
        data = await request.json()
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    scope = str(data.get("scope") or "root")
    with db() as conn:
        if scope == "shelf":
            try:
                shelf_id = int(data.get("shelf_id"))
            except (TypeError, ValueError):
                return JSONResponse({"ok": False, "error": "缺少书架编号"}, status_code=400)
            if novel_service.get_shelf(conn, shelf_id) is None:
                return JSONResponse({"ok": False, "error": "书架不存在"}, status_code=404)
            ids = data.get("ids") if isinstance(data.get("ids"), list) else []
            updated = novel_service.reorder_shelf_novels(conn, shelf_id, ids)
        else:
            items = data.get("items") if isinstance(data.get("items"), list) else []
            updated = novel_service.reorder_root(conn, items)
    return JSONResponse({"ok": True, "updated": updated})


@app.get("/novels/shelves/{shelf_id}")
def novel_shelf_page(request: Request, shelf_id: int):
    """书架详情：只列这个书架里的小说，可拖动调整顺序。"""
    with db() as conn:
        shelf = novel_service.get_shelf(conn, shelf_id)
        if shelf is None:
            return redirect("/novels")
        books = novel_service.list_novels(conn, shelf_id)
    return page(request, "novel_shelf.html", shelf=shelf, novels=books,
                note=request.query_params.get("note", ""),
                error=request.query_params.get("error", ""))


@app.post("/novels/shelves")
async def novel_shelf_create(request: Request):
    content_type = request.headers.get("content-type", "")
    wants_json = ("application/json" in content_type
                  or "application/json" in request.headers.get("accept", ""))
    if "application/json" in content_type:
        try:
            data = await request.json()
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
    else:
        form = await request.form()
        data = {key: str(value) for key, value in form.items()}
    try:
        with db() as conn:
            shelf_id = novel_service.create_shelf(conn, str(data.get("name") or ""))
    except novel_service.NovelError as exc:
        if wants_json:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return redirect("/novels?" + urlencode({"error": str(exc)}))
    if wants_json:
        return JSONResponse({"ok": True, "shelf_id": shelf_id}, status_code=201)
    return redirect(f"/novels/shelves/{shelf_id}?" + urlencode({"note": "书架已创建"}))


@app.post("/novels/shelves/{shelf_id}/rename")
async def novel_shelf_rename(request: Request, shelf_id: int):
    form = await request.form()
    name = str(form.get("name") or "")
    try:
        with db() as conn:
            novel_service.rename_shelf(conn, shelf_id, name)
    except novel_service.NovelError as exc:
        return redirect(f"/novels/shelves/{shelf_id}?" + urlencode({"error": str(exc)}))
    return redirect(f"/novels/shelves/{shelf_id}?" + urlencode({"note": "已重命名"}))


@app.post("/novels/shelves/{shelf_id}/delete")
def novel_shelf_delete(shelf_id: int):
    with db() as conn:
        try:
            novel_service.delete_shelf(conn, shelf_id)
        except novel_service.NovelError:
            return redirect("/novels")
    return redirect("/novels?" + urlencode({"note": "书架已删除，里面的小说已回到列表"}))


@app.post("/novels/{novel_id}/shelf")
async def novel_set_shelf(request: Request, novel_id: int):
    """把小说移入某个书架，或移出书架回到根级（支持 JSON 与普通表单两种提交）。"""
    content_type = request.headers.get("content-type", "")
    wants_json = ("application/json" in content_type
                  or "application/json" in request.headers.get("accept", ""))
    if "application/json" in content_type:
        try:
            data = await request.json()
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
    else:
        form = await request.form()
        data = {key: str(value) for key, value in form.items()}
    raw = data.get("shelf_id")
    shelf_id = None
    if raw not in (None, "", "null", "0", 0):
        try:
            shelf_id = int(raw)
        except (TypeError, ValueError):
            if wants_json:
                return JSONResponse({"ok": False, "error": "目标书架编号不对"}, status_code=400)
            return redirect("/novels?" + urlencode({"error": "目标书架编号不对"}))
    try:
        with db() as conn:
            novel_service.set_novel_shelf(conn, novel_id, shelf_id)
            shelf = novel_service.get_shelf(conn, shelf_id) if shelf_id is not None else None
    except novel_service.NovelError as exc:
        if wants_json:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return redirect("/novels?" + urlencode({"error": str(exc)}))
    if wants_json:
        return JSONResponse({
            "ok": True, "novel_id": novel_id, "shelf_id": shelf_id,
            "shelf_name": shelf["name"] if shelf else "",
        })
    back = str(data.get("back") or "/novels")
    if not back.startswith("/novels"):
        back = "/novels"
    note = f"已移入《{shelf['name']}》" if shelf else "已移出书架，放回未分类"
    return redirect(back + ("&" if "?" in back else "?") + urlencode({"note": note}))


@app.get("/novels/import")
def novel_import_new(request: Request):
    """导入书籍页：填链接 + 选重复处理方式的地方（书架上的按钮跳到这里）。"""
    mode = request.query_params.get("mode", "skip")
    if mode not in novel_import.ALLOWED_MODES:
        mode = "skip"
    form_url = request.query_params.get("url", "")
    with db() as conn:
        site = novel_import.site_key(form_url) if form_url else None
        active = novel_import.active_job(conn, site) if site else novel_import.active_job(conn)
    return page(request, "novel_import_form.html",
                form_url=form_url,
                form_mode=mode,
                form_limit=request.query_params.get("limit", ""),
                active_job=novel_import.job_payload(active) if active else None,
                note=request.query_params.get("note", ""),
                error=request.query_params.get("error", ""))


@app.get("/novels/imports")
def novel_import_list(request: Request):
    """导入任务列表：看所有任务及其进度，点进某一条看详情 / 停止 / 重试。"""
    with db() as conn:
        jobs = novel_import.recent_jobs(conn, limit=100)
    for job in jobs:
        job["percent"] = min(100.0, round(job["done"] * 100 / job["total"], 1)) if job["total"] else 0.0
        job["percent_text"] = novel_import.job_percent(job)
    return page(request, "novel_import_list.html", jobs=jobs,
                note=request.query_params.get("note", ""),
                error=request.query_params.get("error", ""))


@app.post("/novels/imports")
async def novel_import_create(request: Request):
    """受理整本导入任务：只建任务、起后台线程，立刻返回。

    - 前端 fetch（Accept: application/json）：立即返回 JSON（201 / 400 / 409），
      前端拿到 job_id 后跳进度页并轮询 /novels/imports/{id}/status；
    - 无 JS 表单直提：303 跳到进度页或回导入页带错误信息。
    """
    content_type = request.headers.get("content-type", "")
    accept = request.headers.get("accept", "")
    wants_json = "application/json" in content_type or "application/json" in accept
    if "application/json" in content_type:
        try:
            data = await request.json()
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
    else:
        form = await request.form()
        data = {key: str(value) for key, value in form.items()}
    book_url = str(data.get("url") or "").strip()
    mode = str(data.get("mode") or "skip").strip()
    raw_limit = data.get("limit", "")
    try:
        limit = int(str(raw_limit).strip() or 0)
    except (TypeError, ValueError):
        limit = -1

    def fail(message: str, status: int = 400, **extra):
        if wants_json:
            return JSONResponse({"ok": False, "error": message, **extra}, status_code=status)
        active_url = extra.get("active_job_url")
        if active_url:
            return redirect(active_url + "?" + urlencode({"error": message}))
        return redirect("/novels/import?" + urlencode(
            {"error": message, "url": book_url, "mode": mode, "limit": raw_limit}))

    if not book_url:
        return fail("请填写书页链接")
    with db() as conn:
        active = novel_import.active_job(conn, novel_import.site_key(book_url))
        if active is not None:
            return fail("该站点已有导入任务正在进行，等它结束或先取消再提交；其他站点可同时导入",
                        status=409, active_job_id=active["id"],
                        active_job_url=f"/novels/imports/{active['id']}")
        try:
            job_id = novel_import.create_job(conn, book_url, mode, limit=limit)
        except novel_import.NovelImportError as exc:
            return fail(str(exc), status=400)
    novel_import.spawn_job(job_id)
    if wants_json:
        return JSONResponse({
            "ok": True,
            "job_id": job_id,
            "page_url": f"/novels/imports/{job_id}",
            "status_url": f"/novels/imports/{job_id}/status",
        }, status_code=201)
    return redirect(f"/novels/imports/{job_id}")


@app.get("/novels/imports/{job_id}")
def novel_import_page(request: Request, job_id: int):
    with db() as conn:
        job = novel_import.get_job(conn, job_id)
        if job is None:
            return redirect("/novels/imports")
        novel = novel_service.get_novel(conn, job["novel_id"]) if job["novel_id"] else None
    job = novel_import.job_payload(job)
    return page(request, "novel_import.html", job=job, novel=novel,
                failed_detail=job["failed_detail"],
                note=request.query_params.get("note", ""),
                error=request.query_params.get("error", ""))


@app.get("/novels/imports/{job_id}/status")
def novel_import_status(job_id: int):
    with db() as conn:
        job = novel_import.get_job(conn, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="导入任务不存在")
    return JSONResponse(novel_import.job_payload(job))


@app.post("/novels/imports/{job_id}/cancel")
def novel_import_cancel(job_id: int):
    with db() as conn:
        job = novel_import.get_job(conn, job_id)
    if job is None:
        return redirect("/novels/imports")
    if job["status"] in ("pending", "running"):
        if novel_import.request_cancel(job_id):
            with db() as conn:
                novel_import.update_job(conn, job_id, message="正在停止…")
            return redirect(f"/novels/imports/{job_id}?" + urlencode(
                {"note": "正在停止，已经抓到的章节会保留"}))
        # 找不到运行线程（例如进程刚重启）时直接落成已取消，避免卡在运行中
        with db() as conn:
            novel_import.update_job(conn, job_id, status="cancelled",
                                    message="已取消", finished_at=now())
        return redirect(f"/novels/imports/{job_id}?" + urlencode({"note": "已取消"}))
    return redirect(f"/novels/imports/{job_id}")


@app.post("/novels/imports/{job_id}/resume")
async def novel_import_resume(request: Request, job_id: int):
    """重新执行失败 / 取消的任务（skip 模式会跳过已抓到的章节继续补）。

    表单带 full=1 时，同时清除「只导入前 N 章」的限制，继续把整本抓完。
    """
    form = await request.form()
    full = str(form.get("full") or "") in ("1", "true", "on", "yes")
    with db() as conn:
        job = novel_import.get_job(conn, job_id)
        if job is None:
            return redirect("/novels/imports")
        if job["status"] in ("pending", "running"):
            return redirect(f"/novels/imports/{job_id}")
        active = novel_import.active_job(conn, novel_import.site_key(job["url"]))
        if active is not None:
            return redirect(f"/novels/imports/{job_id}?" + urlencode(
                {"error": f"同站点任务 #{active['id']} 正在进行，等它结束或先停止再重试"}))
        novel_import.reset_job_for_resume(conn, job_id, clear_limit=full)
    novel_import.spawn_job(job_id)
    note = ("已改为导入整本，已抓到的章节会自动跳过" if full
            else "已重新开始任务，已抓到的章节会自动跳过")
    return redirect(f"/novels/imports/{job_id}?" + urlencode({"note": note}))


@app.post("/novels/{novel_id}/sync")
def novel_sync(novel_id: int):
    """同步更新：按来源链接重新读取目录，只补抓本地还没有的新章节（skip 模式）。"""
    with db() as conn:
        novel = novel_service.get_novel(conn, novel_id)
        if novel is None:
            return redirect("/novels")
        source_url = (novel["source_url"] or "").strip()
        if not source_url:
            return redirect(f"/novels/{novel_id}?" + urlencode(
                {"error": "这本书没有来源链接，无法同步更新"}))
        active = novel_import.active_job(conn, novel_import.site_key(source_url))
        if active is not None:
            return redirect(f"/novels/imports/{active['id']}?" + urlencode(
                {"note": "该站点已有导入任务在进行，已跳转到进行中的任务"}))
        try:
            job_id = novel_import.create_job(conn, source_url, "skip", limit=0)
        except novel_import.NovelImportError as exc:
            return redirect(f"/novels/{novel_id}?" + urlencode({"error": str(exc)}))
    novel_import.spawn_job(job_id)
    return redirect(f"/novels/imports/{job_id}?" + urlencode({"note": "正在同步最新章节"}))


@app.get("/novels/{novel_id}")
def novel_detail(request: Request, novel_id: int):
    with db() as conn:
        novel = novel_service.get_novel(conn, novel_id)
        if novel is None:
            return redirect("/novels")
        chapters = novel_service.list_chapters(conn, novel_id)
        size_bytes = novel_service.novel_size_bytes(conn, novel_id)
        shelf = novel_service.get_shelf(conn, novel["shelf_id"]) if novel["shelf_id"] else None
    total_words = sum(c["word_count"] for c in chapters)
    last_idx = novel["last_chapter_idx"] if chapters else 0
    current = next((c for c in chapters if c["idx"] == last_idx), None)
    if current is None:
        current = chapters[0] if chapters else None
    resume_idx = current["idx"] if current else 0
    return page(request, "novel_detail.html", novel=novel, chapters=chapters,
                total_words=total_words, size_bytes=size_bytes,
                size_text=novel_service.format_size(size_bytes), shelf=shelf,
                note=request.query_params.get("note", ""),
                resume_idx=resume_idx,
                resume_title=current["title"] if current else "",
                has_progress=bool(novel["last_chapter_idx"] and current))


@app.get("/novels/{novel_id}/read/{idx}")
def novel_reader(request: Request, novel_id: int, idx: int):
    with db() as conn:
        novel = novel_service.get_novel(conn, novel_id)
        if novel is None:
            return redirect("/novels")
        chapter = novel_service.get_chapter(conn, novel_id, idx)
        if chapter is None:
            return redirect(f"/novels/{novel_id}")
        prev_ch, next_ch = novel_service.chapter_neighbors(conn, novel_id, idx)
        chapters = novel_service.list_chapters(conn, novel_id)
        novel_service.set_progress(conn, novel_id, idx)
    novel = dict(novel)
    novel["last_chapter_idx"] = idx
    paragraphs = novel_service.split_paragraphs(chapter["content"])
    return page(request, "novel_reader.html", novel=novel, chapter=dict(chapter),
                paragraphs=paragraphs, prev_ch=prev_ch, next_ch=next_ch,
                chapters=chapters, total_chapters=len(chapters))


@app.get("/novels/{novel_id}/cover")
def novel_cover(novel_id: int):
    with db() as conn:
        novel = novel_service.get_novel(conn, novel_id)
    if novel is None or not novel["cover_path"]:
        raise HTTPException(status_code=404, detail="封面不存在")
    path = novel_service.resolve_cover_path(novel["cover_path"])
    if path is None:
        raise HTTPException(status_code=404, detail="封面文件不存在")
    media_types = {".png": "image/png", ".webp": "image/webp"}
    media_type = media_types.get(path.suffix.lower(), "image/jpeg")
    return FileResponse(path, media_type=media_type,
                        headers={"Cache-Control": "private, max-age=3600"})


@app.post("/novels/{novel_id}/cover/refresh")
async def novel_cover_refresh(request: Request, novel_id: int):
    """换封面：按书名派生的风格序列切到下一套配色/纹样并重新落盘。"""
    form = await request.form()
    raw_variant = form.get("variant")
    with db() as conn:
        novel = novel_service.get_novel(conn, novel_id)
        if novel is None:
            return redirect("/novels")
        current = int(novel["cover_style"]) if novel["cover_style"] >= 0 else 0
        try:
            variant = int(raw_variant) if raw_variant not in (None, "") else current + 1
        except (TypeError, ValueError):
            variant = current + 1
        conn.execute("UPDATE novels SET cover_style = ? WHERE id = ?", (variant, novel_id))
        tagline = (novel["description"] or "").splitlines()[0] if novel["description"] else ""
        novel_service.ensure_cover(conn, novel_id, novel["title"], novel["author"],
                                   tagline, refresh=True)
    return redirect(f"/novels/{novel_id}?{urlencode({'note': '封面已更新'})}")
