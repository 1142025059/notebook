from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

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


def load_modules(conn) -> list:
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


def get_module(conn, module_id: int):
    return conn.execute("SELECT * FROM modules WHERE id = ?", (module_id,)).fetchone()


def get_question(conn, question_id: int):
    return conn.execute("SELECT * FROM questions WHERE id = ?", (question_id,)).fetchone()


def page(request: Request, template: str, modules, **ctx):
    params = request.query_params
    ctx.setdefault("modules", modules)
    ctx.setdefault("status_labels", STATUS_LABELS)
    ctx.setdefault("msg", params.get("msg", ""))
    ctx.setdefault("type", params.get("type", "ok"))
    return templates.TemplateResponse(request, template, ctx)


# ---------- 首页 ----------

@app.get("/")
def home(request: Request):
    with db() as conn:
        modules = load_modules(conn)
        stats = conn.execute(
            """
            SELECT COUNT(*) AS total,
                   SUM(status = 'mastered') AS mastered,
                   SUM(status = 'wrong') AS wrong
            FROM questions
            """
        ).fetchone()
        recent = conn.execute(
            """
            SELECT q.id, q.title, q.status, q.updated_at, m.name AS module_name
            FROM questions q JOIN modules m ON m.id = q.module_id
            ORDER BY q.updated_at DESC, q.id DESC LIMIT 10
            """
        ).fetchall()
    return page(request, "home.html", modules, stats=stats, recent=recent, active_module=None)


# ---------- 模块 ----------

@app.post("/modules")
def create_module(name: str = Form(...), description: str = Form("")):
    name = name.strip()
    if not name:
        return redirect("/", "模块名不能为空", "err")
    try:
        with db() as conn:
            conn.execute(
                "INSERT INTO modules (name, description, created_at) VALUES (?, ?, ?)",
                (name, description.strip(), now()),
            )
    except Exception:
        return redirect("/", f"模块「{name}」已存在", "err")
    return redirect("/", f"已创建模块「{name}」")


@app.post("/modules/{module_id}/update")
def update_module(module_id: int, name: str = Form(...), description: str = Form("")):
    name = name.strip()
    if not name:
        return redirect(f"/modules/{module_id}", "模块名不能为空", "err")
    try:
        with db() as conn:
            conn.execute(
                "UPDATE modules SET name = ?, description = ? WHERE id = ?",
                (name, description.strip(), module_id),
            )
    except Exception:
        return redirect(f"/modules/{module_id}", f"模块「{name}」已存在", "err")
    return redirect(f"/modules/{module_id}", "模块已更新")


@app.post("/modules/{module_id}/delete")
def delete_module(module_id: int):
    with db() as conn:
        module = get_module(conn, module_id)
        if module is None:
            return redirect("/", "模块不存在", "err")
        used = conn.execute("SELECT COUNT(*) AS c FROM questions WHERE module_id = ?", (module_id,)).fetchone()["c"]
        if used:
            return redirect(f"/modules/{module_id}", f"该模块下还有 {used} 道题，请先删除或转移题目", "err")
        conn.execute("DELETE FROM modules WHERE id = ?", (module_id,))
    return redirect("/", f"已删除模块「{module['name']}」")


# ---------- 题目列表 ----------

@app.get("/modules/{module_id}")
def question_list(request: Request, module_id: int, status: str = "", q: str = ""):
    if status not in STATUS_LABELS:
        status = ""
    q = q.strip()
    sql = "SELECT q.* FROM questions q WHERE q.module_id = ?"
    args: list = [module_id]
    if status:
        sql += " AND q.status = ?"
        args.append(status)
    if q:
        sql += " AND (q.title LIKE ? OR q.source LIKE ?)"
        args += [f"%{q}%"] * 2
    sql += " ORDER BY q.updated_at DESC, q.id DESC"
    with db() as conn:
        modules = load_modules(conn)
        module = get_module(conn, module_id)
        if module is None:
            return redirect("/", "模块不存在", "err")
        counts = {r[0]: r[1] for r in conn.execute(
            "SELECT status, COUNT(*) FROM questions WHERE module_id = ? GROUP BY status", (module_id,))}
        questions = conn.execute(sql, args).fetchall()
    return page(
        request, "question_list.html", modules,
        active_module=module, module=module, questions=questions,
        counts=counts, status=status, q=q,
    )


# ---------- 题目：新建 / 编辑 ----------

@app.get("/questions/new")
def question_new(request: Request, module_id: int = 0):
    with db() as conn:
        modules = load_modules(conn)
    return page(request, "question_form.html", modules, active_module=None, question=None,
                module_id=module_id, action="/questions")


@app.post("/questions")
def question_create(module_id: int = Form(...), title: str = Form(...),
                    source: str = Form(""), status: str = Form("normal")):
    title = title.strip()
    if not title:
        return redirect("/questions/new", "题干不能为空", "err")
    if status not in STATUS_LABELS:
        status = "normal"
    ts = now()
    with db() as conn:
        if get_module(conn, module_id) is None:
            return redirect("/questions/new", "请选择模块", "err")
        cur = conn.execute(
            "INSERT INTO questions (module_id, title, status, source, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (module_id, title, status, source.strip(), ts, ts),
        )
        question_id = cur.lastrowid
    return redirect(f"/questions/{question_id}", "题目已创建")


@app.get("/questions/{question_id}/edit")
def question_edit(request: Request, question_id: int):
    with db() as conn:
        modules = load_modules(conn)
        question = get_question(conn, question_id)
        if question is None:
            return redirect("/", "题目不存在", "err")
        module = get_module(conn, question["module_id"])
    return page(request, "question_form.html", modules, active_module=module, question=question,
                module_id=question["module_id"], action=f"/questions/{question_id}/update")


@app.post("/questions/{question_id}/update")
def question_update(question_id: int, module_id: int = Form(...), title: str = Form(...),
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
            (module_id, title, status, source.strip(), now(), question_id),
        )
    return redirect(f"/questions/{question_id}", "题目已更新")


@app.post("/questions/{question_id}/status")
def question_status(question_id: int, status: str = Form(...)):
    if status not in STATUS_LABELS:
        return redirect(f"/questions/{question_id}", "无效的状态", "err")
    with db() as conn:
        conn.execute("UPDATE questions SET status = ?, updated_at = ? WHERE id = ?", (status, now(), question_id))
    return redirect(f"/questions/{question_id}", f"已标记为「{STATUS_LABELS[status]}」")


@app.post("/questions/{question_id}/delete")
def question_delete(question_id: int):
    with db() as conn:
        question = get_question(conn, question_id)
        if question is None:
            return redirect("/", "题目不存在", "err")
        conn.execute("DELETE FROM questions WHERE id = ?", (question_id,))
        module_id = question["module_id"]
    return redirect(f"/modules/{module_id}", "题目已删除")


# ---------- 题目详情 / 回答 ----------

@app.get("/questions/{question_id}")
def question_detail(request: Request, question_id: int):
    with db() as conn:
        modules = load_modules(conn)
        question = get_question(conn, question_id)
        if question is None:
            return redirect("/", "题目不存在", "err")
        module = get_module(conn, question["module_id"])
        answer = conn.execute("SELECT * FROM answers WHERE question_id = ?", (question_id,)).fetchone()
        review = None
        if answer is not None:
            review = conn.execute("SELECT * FROM reviews WHERE answer_id = ?", (answer["id"],)).fetchone()
    return page(request, "question_detail.html", modules, active_module=module, module=module,
                question=question, answer=answer, review=review)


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
            SELECT a.id, a.content, a.question_id, q.title, m.name AS module_name
            FROM answers a JOIN questions q ON q.id = a.question_id JOIN modules m ON m.id = q.module_id
            WHERE a.id = ?
            """,
            (answer_id,),
        ).fetchone()
        if row is None:
            return redirect("/", "回答不存在", "err")
        question_id = row["question_id"]

    try:
        result = review_answer(row["title"], row["content"], row["module_name"])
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
