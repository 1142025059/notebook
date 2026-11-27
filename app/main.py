from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote, urlencode

from fastapi import FastAPI, Form, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .ai.reviewer import AIError, review_answer
from .db import db, init_db, now
from .render import first_line, render_md

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
templates.env.filters["md"] = render_md
templates.env.filters["first_line"] = first_line

STATUS_LABELS = {"normal": "正常", "mastered": "已掌握", "wrong": "错题"}


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(title="Notebook", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


# ---------- 通用辅助 ----------

def redirect(url: str, msg: str = "", kind: str = "ok") -> RedirectResponse:
    if msg:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}msg={quote(msg)}&type={kind}"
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
    params = request.query_params
    ctx.setdefault("status_labels", STATUS_LABELS)
    ctx.setdefault("msg", params.get("msg", ""))
    ctx.setdefault("type", params.get("type", "ok"))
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
                return redirect("/", "分类不存在", "err")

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
            sql += " AND (q.title LIKE ? OR q.source LIKE ?)"
            args += [f"%{q}%"] * 2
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
def create_category(name: str = Form(...)):
    name = name.strip()
    if not name:
        return redirect("/", "分类名不能为空", "err")
    try:
        with db() as conn:
            conn.execute("INSERT INTO modules (name, created_at) VALUES (?, ?)", (name, now()))
    except Exception:
        return redirect("/", f"分类「{name}」已存在", "err")
    return redirect("/", f"已创建分类「{name}」")


@app.post("/modules/{category_id}/update")
def update_category(category_id: int, name: str = Form(...)):
    name = name.strip()
    if not name:
        return redirect("/", "分类名不能为空", "err")
    try:
        with db() as conn:
            conn.execute("UPDATE modules SET name = ? WHERE id = ?", (name, category_id))
    except Exception:
        return redirect("/", f"分类「{name}」已存在", "err")
    return redirect("/", "分类已更新")


@app.post("/modules/{category_id}/delete")
def delete_category(category_id: int):
    with db() as conn:
        category = get_category(conn, category_id)
        if category is None:
            return redirect("/", "分类不存在", "err")
        used = conn.execute("SELECT COUNT(*) AS c FROM questions WHERE module_id = ?", (category_id,)).fetchone()["c"]
        if used:
            return redirect(f"/categories/{category_id}", f"该分类下还有 {used} 道题，请先删除或转移题目", "err")
        conn.execute("DELETE FROM modules WHERE id = ?", (category_id,))
    return redirect("/", f"已删除分类「{category['name']}」")


@app.get("/modules/{category_id}")
def legacy_category_url(category_id: int):
    return RedirectResponse(f"/categories/{category_id}", status_code=307)


# ---------- 题目：新建 / 编辑 ----------

@app.get("/questions/new")
def question_new(request: Request, category: int = 0):
    with db() as conn:
        categories = load_categories(conn)
    ids = [c["id"] for c in categories]
    default = category if category in ids else (ids[0] if ids else 0)
    return page(request, "question_batch.html", categories=categories,
                rows=[{"category_id": default, "title": ""}], error="")


@app.post("/questions")
async def question_create(request: Request):
    form = await request.form()
    cat_values = form.getlist("category_id")
    titles = form.getlist("title")

    with db() as conn:
        categories = load_categories(conn)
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
        rows.append({
            "category_id": category_id if category_id in valid_ids else fallback,
            "title": title,
        })
        if not title.strip():
            errors.append(f"第 {i} 行题干不能为空")
        elif category_id not in valid_ids:
            errors.append(f"第 {i} 行的分类不存在")

    if errors:
        return page(request, "question_batch.html", categories=categories,
                    rows=rows, error="；".join(dict.fromkeys(errors)))

    ts = now()
    created: list[tuple[int, int]] = []
    with db() as conn:
        for row in rows:
            cur = conn.execute(
                "INSERT INTO questions (module_id, title, status, source, created_at, updated_at) "
                "VALUES (?, ?, 'normal', '', ?, ?)",
                (row["category_id"], row["title"].strip(), ts, ts),
            )
            created.append((cur.lastrowid, row["category_id"]))

    category_ids = {cid for _, cid in created}
    target = f"/categories/{category_ids.pop()}" if len(category_ids) == 1 else "/overview"
    msg = "题目已创建" if len(created) == 1 else f"已创建 {len(created)} 道题目"
    return redirect(target, msg)


@app.get("/questions/{question_id}/edit")
def question_edit(request: Request, question_id: int):
    with db() as conn:
        categories = load_categories(conn)
        question = get_question(conn, question_id)
        if question is None:
            return redirect("/", "题目不存在", "err")
    return page(request, "question_form.html", question=question, categories=categories,
                category_id=question["module_id"], action=f"/questions/{question_id}/update")


@app.post("/questions/{question_id}/update")
def question_update(question_id: int, category_id: int = Form(...), title: str = Form(...),
                    source: str = Form(""), status: str = Form("normal")):
    title = title.strip()
    if not title:
        return redirect(f"/questions/{question_id}/edit", "题干不能为空", "err")
    if status not in STATUS_LABELS:
        status = "normal"
    with db() as conn:
        if get_question(conn, question_id) is None:
            return redirect("/", "题目不存在", "err")
        conn.execute(
            "UPDATE questions SET module_id = ?, title = ?, status = ?, source = ?, updated_at = ? WHERE id = ?",
            (category_id, title, status, source.strip(), now(), question_id),
        )
    return redirect(f"/questions/{question_id}", "题目已更新")


@app.post("/questions/{question_id}/status")
def question_status(question_id: int, status: str = Form(...), back: str = Form("")):
    target = safe_back(back, f"/questions/{question_id}")
    if status not in STATUS_LABELS:
        return redirect(target, "无效的状态", "err")
    with db() as conn:
        conn.execute("UPDATE questions SET status = ?, updated_at = ? WHERE id = ?", (status, now(), question_id))
    return redirect(target, f"已标记为「{STATUS_LABELS[status]}」")


@app.post("/questions/{question_id}/delete")
def question_delete(question_id: int, back: str = Form("")):
    with db() as conn:
        question = get_question(conn, question_id)
        if question is None:
            return redirect("/", "题目不存在", "err")
        category_id = question["module_id"]
        conn.execute("DELETE FROM questions WHERE id = ?", (question_id,))
    return redirect(safe_back(back, f"/categories/{category_id}"), "题目已删除")


# ---------- 题目详情 / 回答 ----------

@app.get("/questions/{question_id}")
def question_detail(request: Request, question_id: int):
    with db() as conn:
        question = get_question(conn, question_id)
        if question is None:
            return redirect("/", "题目不存在", "err")
        category = get_category(conn, question["module_id"])
        answer = conn.execute("SELECT * FROM answers WHERE question_id = ?", (question_id,)).fetchone()
        review = None
        if answer is not None:
            review = conn.execute("SELECT * FROM reviews WHERE answer_id = ?", (answer["id"],)).fetchone()
    return page(request, "question_detail.html", question=question, category=category,
                answer=answer, review=review)


@app.post("/questions/{question_id}/answer")
def answer_save(question_id: int, content: str = Form("")):
    content = content.strip()
    if not content:
        return redirect(f"/questions/{question_id}", "回答内容不能为空", "err")
    ts = now()
    with db() as conn:
        if get_question(conn, question_id) is None:
            return redirect("/", "题目不存在", "err")
        existing = conn.execute("SELECT * FROM answers WHERE question_id = ?", (question_id,)).fetchone()
        if existing is None:
            conn.execute("INSERT INTO answers (question_id, content, created_at) VALUES (?, ?, ?)",
                         (question_id, content, ts))
            msg = "回答已保存"
        elif existing["content"] == content:
            return redirect(f"/questions/{question_id}", "回答没有变化")
        else:
            had_review = conn.execute("SELECT 1 FROM reviews WHERE answer_id = ?", (existing["id"],)).fetchone() is not None
            conn.execute("UPDATE answers SET content = ? WHERE id = ?", (content, existing["id"]))
            # 回答改了，旧评审不再成立
            conn.execute("DELETE FROM reviews WHERE answer_id = ?", (existing["id"],))
            msg = "回答已更新，原 AI 评审已失效" if had_review else "回答已更新"
        conn.execute("UPDATE questions SET updated_at = ? WHERE id = ?", (ts, question_id))
    return redirect(f"/questions/{question_id}", msg)


# ---------- AI 评审（唯一入口，仅由用户点击触发） ----------

@app.post("/answers/{answer_id}/review")
def answer_review(answer_id: int):
    with db() as conn:
        row = conn.execute(
            """
            SELECT a.id, a.content, a.question_id, q.title, m.name AS category_name
            FROM answers a JOIN questions q ON q.id = a.question_id JOIN modules m ON m.id = q.module_id
            WHERE a.id = ?
            """,
            (answer_id,),
        ).fetchone()
        if row is None:
            return redirect("/", "回答不存在", "err")
        question_id = row["question_id"]

    try:
        result = review_answer(row["title"], row["content"], row["category_name"])
    except AIError as exc:
        return redirect(f"/questions/{question_id}", str(exc), "err")

    with db() as conn:
        conn.execute(
            """
            INSERT INTO reviews (answer_id, score, comment, gaps, standard_answer, provider, model, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(answer_id) DO UPDATE SET
                score = excluded.score, comment = excluded.comment, gaps = excluded.gaps,
                standard_answer = excluded.standard_answer, provider = excluded.provider,
                model = excluded.model, created_at = excluded.created_at
            """,
            (answer_id, result.score, result.comment, result.gaps, result.standard_answer,
             result.provider, result.model, now()),
        )
    return redirect(f"/questions/{question_id}", f"AI 评审完成，得分 {result.score}/10")
