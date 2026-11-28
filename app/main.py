import json
import os
import shutil
import tempfile
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from starlette.background import BackgroundTask

from .ai.llm import current_settings, list_models, save_config
from .ai.importer import parse_questions
from .ai.reviewer import AIError, review_answer
from .db import backup_to, db, init_db, now, ROOT
from .knowledge import (
    KnowledgeError,
    MAX_FILE_BYTES,
    extract_pdf,
    fetch_url,
    scan_folder,
    source_dir,
)
from .render import clean_empty_headings, first_line, render_md

BASE_DIR = Path(__file__).resolve().parent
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

STATUS_LABELS = {"normal": "正常", "mastered": "已掌握", "wrong": "错题"}
TYPE_LABELS = {"pdf": "PDF", "url": "网页", "folder": "文件夹"}

# 评审评分档位，提示词里的完整标准见 app/prompts/reviewer.md
SCORE_LABELS = {
    0: "0 · 完全错误",
    1: "1 · 明显错误，但部分正确",
    2: "2 · 无明显错误，但明显不完整",
    3: "3 · 覆盖大部分要点，少量遗漏",
    4: "4 · 基本正确，表达有所欠缺",
    5: "5 · 完全正确且表达良好",
}


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(title="Notebook", lifespan=lifespan)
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


def load_categories(conn) -> list:
    """分类（Redis、MySQL、操作系统…）及其题目数量。"""
    return conn.execute(
        """
        SELECT m.*, COUNT(q.id) AS total,
               SUM(CASE WHEN q.status = 'mastered' THEN 1 ELSE 0 END) AS mastered,
               SUM(CASE WHEN q.status = 'wrong' THEN 1 ELSE 0 END) AS wrong
        FROM modules m
        LEFT JOIN questions q ON q.module_id = m.id
        GROUP BY m.id
        ORDER BY m.sort_order, m.id
        """
    ).fetchall()


def get_category(conn, category_id: int):
    return conn.execute("SELECT * FROM modules WHERE id = ?", (category_id,)).fetchone()


def get_question(conn, question_id: int):
    return conn.execute("SELECT * FROM questions WHERE id = ?", (question_id,)).fetchone()


def build_url(base: str, status: str = "", q: str = "", category: int = 0) -> str:
    """在 base 路径上拼筛选参数；category 仅总览页使用。"""
    params = {}
    if category:
        params["category"] = category
    if status:
        params["status"] = status
    if q:
        params["q"] = q
    return base + (f"?{urlencode(params)}" if params else "")


def page(request: Request, template: str, **ctx):
    ctx.setdefault("status_labels", STATUS_LABELS)
    ctx.setdefault("score_labels", SCORE_LABELS)
    ctx.setdefault("type_labels", TYPE_LABELS)
    return templates.TemplateResponse(request, template, ctx)


# ---------- 知识问答：分类网格首页 ----------

@app.get("/")
def home(request: Request):
    with db() as conn:
        categories = load_categories(conn)
        stats = conn.execute(
            "SELECT COUNT(*) AS total, "
            "COALESCE(SUM(status = 'mastered'), 0) AS mastered, "
            "COALESCE(SUM(status = 'wrong'), 0) AS wrong FROM questions"
        ).fetchone()
    return page(request, "home.html", categories=categories, stats=stats)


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


# ---------- 设置：AI 模型服务的页内配置 ----------

@app.get("/settings")
def settings_page(request: Request):
    values = current_settings()
    models, note = [], ""
    if values["base_url"] and values["api_key"]:
        try:
            models = list_models()
            note = f"已从接口获取 {len(models)} 个可用模型，可在下方输入框下拉选择"
        except AIError as exc:
            note = f"模型列表获取失败，可手动输入模型名：{exc}"
    else:
        note = "尚未配置接口地址或 API Key，可先手动输入模型名"
    return page(request, "settings.html", values=values, models=models,
                models_note=note, error="", saved=False)


@app.post("/settings")
async def settings_save(request: Request):
    form = await request.form()
    base = (form.get("base_url") or "").strip().rstrip("/")
    key = (form.get("api_key") or "").strip()
    model = (form.get("model") or "").strip()
    values = {"base_url": base, "api_key": key, "model": model}
    if not (base and key and model):
        return page(request, "settings.html", values=values, models=[],
                    models_note="三项都需要填写才能调用 AI", error="接口地址、API Key、模型三项都要填写",
                    saved=False)
    save_config(base, key, model)
    try:
        models = list_models()
        note = f"已保存并生效，当前模型 {model}；接口共有 {len(models)} 个可用模型"
    except AIError as exc:
        note = f"已保存并生效，但模型列表获取失败（接口可能不支持 /models，可手动输模型名）：{exc}"
    return page(request, "settings.html", values=current_settings(), models=models,
                models_note=note, error="", saved=True)


# ---------- 题目列表：总览 / 单个分类 ----------

def render_question_list(request: Request, category_id: int = 0,
                         status: str = "", q: str = ""):
    if status not in STATUS_LABELS:
        status = ""
    q = q.strip()

    with db() as conn:
        current = None
        if category_id:
            current = get_category(conn, category_id)
            if current is None:
                return redirect("/")

        sql = """
            SELECT q.*, m.name AS category_name
            FROM questions q JOIN modules m ON m.id = q.module_id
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
        sql += " ORDER BY q.updated_at DESC, q.id DESC"

        counts = {r[0]: r[1] for r in conn.execute(
            "SELECT status, COUNT(*) FROM questions"
            + (" WHERE module_id = ?" if current is not None else "")
            + " GROUP BY status",
            ((current["id"],) if current is not None else ()),
        )}
        questions = conn.execute(sql, args).fetchall()

    base = f"/categories/{current['id']}" if current is not None else "/overview"
    tab_urls = {key: build_url(base, key, q) for key in STATUS_LABELS}
    tab_urls[""] = build_url(base, "", q)

    return page(
        request, "question_list.html",
        questions=questions, current=current, counts=counts,
        total=sum(counts.values()), status=status, q=q,
        tab_urls=tab_urls, base=base, back=build_url(base, status, q),
    )


@app.get("/overview")
def overview(request: Request, category: int = 0, status: str = "", q: str = ""):
    # 总览页的 category 只是筛选条件，不改变页面结构
    if category:
        return RedirectResponse(
            build_url(f"/categories/{category}", status, q.strip()), status_code=307
        )
    return render_question_list(request, 0, status, q)


@app.get("/categories/{category_id}")
def category_page(request: Request, category_id: int, status: str = "", q: str = ""):
    return render_question_list(request, category_id, status, q)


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
        if used or kcount:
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
                fixed_category=fixed)


@app.post("/questions")
async def question_create(request: Request):
    form = await request.form()
    cat_values = form.getlist("category_id")
    titles = form.getlist("title")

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
                    fixed_category=fixed)

    ts = now()
    created: list[tuple[int, int]] = []
    with db() as conn:
        for row in rows:
            cur = conn.execute(
                "INSERT INTO questions (module_id, title, created_at, updated_at) "
                "VALUES (?, ?, ?, ?)",
                (row["category_id"], row["title"].strip(), ts, ts),
            )
            created.append((cur.lastrowid, row["category_id"]))

    category_ids = {cid for _, cid in created}
    target = f"/categories/{category_ids.pop()}" if len(category_ids) == 1 else "/overview"
    return redirect(target)


# ---------- AI 一键导入：粘贴文本 → LLM 拆题 → 批量页人工微调 ----------

@app.get("/questions/ai-import")
def question_ai_import_page(request: Request):
    return page(request, "question_ai_import.html", error="", text="")


@app.post("/questions/ai-import")
async def question_ai_import(request: Request):
    form = await request.form()
    text = (form.get("text") or "").strip()
    if not text:
        return page(request, "question_ai_import.html",
                    error="请先粘贴要导入的文本", text="")

    with db() as conn:
        categories = load_categories(conn)
    if not categories:
        return redirect("/")

    try:
        rows = parse_questions(text, [(c["id"], c["name"]) for c in categories])
    except AIError as exc:
        return page(request, "question_ai_import.html", error=str(exc), text=text)

    return page(request, "question_batch.html", categories=categories,
                rows=rows, error="", fixed_category=None, ai_count=len(rows))


@app.get("/questions/{question_id}/edit")
def question_edit(request: Request, question_id: int):
    with db() as conn:
        categories = load_categories(conn)
        question = get_question(conn, question_id)
        if question is None:
            return redirect("/")
    return page(request, "question_form.html", question=question, categories=categories,
                category_id=question["module_id"], action=f"/questions/{question_id}/update")


@app.post("/questions/{question_id}/update")
def question_update(question_id: int, category_id: int = Form(...), title: str = Form(...),
                    status: str = Form("normal")):
    title = clean_empty_headings(title.strip())
    if not title:
        return redirect(f"/questions/{question_id}/edit")
    if status not in STATUS_LABELS:
        status = "normal"
    with db() as conn:
        if get_question(conn, question_id) is None:
            return redirect("/")
        conn.execute(
            "UPDATE questions SET module_id = ?, title = ?, status = ?, updated_at = ? WHERE id = ?",
            (category_id, title, status, now(), question_id),
        )
    return redirect(f"/questions/{question_id}")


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
    with db() as conn:
        question = get_question(conn, question_id)
        if question is None:
            return redirect("/")
        category_id = question["module_id"]
        conn.execute("DELETE FROM questions WHERE id = ?", (question_id,))
    return redirect(safe_back(back, f"/categories/{category_id}"))


# ---------- 题目详情 / 回答 ----------

@app.get("/questions/{question_id}")
def question_detail(request: Request, question_id: int):
    with db() as conn:
        question = get_question(conn, question_id)
        if question is None:
            return redirect("/")
        category = get_category(conn, question["module_id"])
        answer = conn.execute("SELECT * FROM answers WHERE question_id = ?", (question_id,)).fetchone()
        review = conn.execute("SELECT * FROM reviews WHERE question_id = ?", (question_id,)).fetchone()
    edit = request.query_params.get("edit", "")
    return page(request, "question_detail.html", question=question, category=category,
                answer=answer, review=review,
                edit_answer=edit == "answer", edit_review=edit == "review")


@app.post("/questions/{question_id}/answer")
def answer_save(question_id: int, content: str = Form("")):
    content = clean_empty_headings(content.strip())
    if not content:
        return redirect(f"/questions/{question_id}")
    ts = now()
    with db() as conn:
        if get_question(conn, question_id) is None:
            return redirect("/")
        existing = conn.execute("SELECT * FROM answers WHERE question_id = ?", (question_id,)).fetchone()
        if existing is None:
            conn.execute("INSERT INTO answers (question_id, content, created_at, updated_at) VALUES (?, ?, ?, ?)",
                         (question_id, content, ts, ts))
        elif existing["content"] == content:
            return redirect(f"/questions/{question_id}")
        else:
            # 回答与评审相互独立：改回答不清掉评审，
            # 评审是否过时由 reviewed_answer_updated_at 与回答 updated_at 比对展示
            conn.execute("UPDATE answers SET content = ?, updated_at = ? WHERE id = ?",
                         (content, ts, existing["id"]))
        conn.execute("UPDATE questions SET updated_at = ? WHERE id = ?", (ts, question_id))
    return redirect(f"/questions/{question_id}")


# ---------- 评审：AI 只负责填入，人工可随时修改 ----------

def _upsert_review(conn, question_id: int, score: int, comment: str, standard_answer: str,
                   reviewed_answer_updated_at: str, provider: str = "", model: str = "") -> None:
    conn.execute(
        """
        INSERT INTO reviews (question_id, score, comment, standard_answer,
                             reviewed_answer_updated_at, provider, model, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(question_id) DO UPDATE SET
            score = excluded.score, comment = excluded.comment,
            standard_answer = excluded.standard_answer,
            reviewed_answer_updated_at = excluded.reviewed_answer_updated_at,
            provider = excluded.provider, model = excluded.model, created_at = excluded.created_at
        """,
        (question_id, score, comment, standard_answer, reviewed_answer_updated_at, provider, model, now()),
    )


def _get_answer(conn, answer_id: int):
    return conn.execute("SELECT id, question_id, updated_at FROM answers WHERE id = ?",
                        (answer_id,)).fetchone()


@app.post("/questions/{question_id}/review/save")
def review_save(question_id: int, score: int = Form(...), comment: str = Form(""),
                standard_answer: str = Form("")):
    """人工保存评审：评分、评价、标准回答都可以手动填写和修改，不依赖回答存在。"""
    if score not in SCORE_LABELS:
        return redirect(f"/questions/{question_id}")
    with db() as conn:
        if get_question(conn, question_id) is None:
            return redirect("/")
        answer = conn.execute("SELECT updated_at FROM answers WHERE question_id = ?",
                              (question_id,)).fetchone()
        _upsert_review(conn, question_id, score, clean_empty_headings(comment.strip()),
                       clean_empty_headings(standard_answer.strip()),
                       answer["updated_at"] if answer else "")
    return redirect(f"/questions/{question_id}")


@app.post("/answers/{answer_id}/review")
def answer_review(answer_id: int, back: str = Form("")):
    """AI 填入：调用评审智能体生成三项内容写入库，用户之后仍可手动修改。"""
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
        return redirect(safe_back(back, f"/questions/{question_id}"))

    with db() as conn:
        _upsert_review(conn, question_id, result.score, result.comment, result.standard_answer,
                       row["updated_at"], result.provider, result.model)
    return redirect(safe_back(back, f"/questions/{question_id}"))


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
            content, meta = scan_folder(Path(row["uri"]))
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
    """知识库首页：与知识问答共用的分类网格，展示各分类的知识份数。"""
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
        stats = conn.execute(
            "SELECT COUNT(*) AS total, "
            "COALESCE(SUM(status = 'failed'), 0) AS failed FROM knowledge_sources"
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
