import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "notebook.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS modules (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    sort_order  INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);

-- status: normal(正常) / mastered(已掌握) / wrong(错题)
CREATE TABLE IF NOT EXISTS questions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    module_id   INTEGER NOT NULL REFERENCES modules(id),
    title       TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'normal'
                CHECK (status IN ('normal', 'mastered', 'wrong')),
    tags        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_questions_module ON questions(module_id, status);

-- 一道题只有一份回答，可以反复修改
CREATE TABLE IF NOT EXISTS answers (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    question_id INTEGER NOT NULL UNIQUE REFERENCES questions(id) ON DELETE CASCADE,
    content     TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

-- 一份回答至多一份评审（AI 填入或人工填写，均可再编辑）；回答改动后旧评审会被清掉
CREATE TABLE IF NOT EXISTS reviews (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    answer_id       INTEGER NOT NULL UNIQUE REFERENCES answers(id) ON DELETE CASCADE,
    score           INTEGER NOT NULL CHECK (score BETWEEN 0 AND 5),
    comment         TEXT NOT NULL,
    standard_answer TEXT NOT NULL,
    provider        TEXT NOT NULL DEFAULT '',
    model           TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL
);
"""


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def get_conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def db():
    """打开一个事务：正常结束提交，异常回滚，最后总是关闭连接。"""
    conn = get_conn()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with db() as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)


def _migrate(conn: sqlite3.Connection) -> None:
    """把早期「一题多条作答」的数据收敛成「一题一份回答」。"""
    duplicated = conn.execute(
        "SELECT COUNT(*) AS c FROM answers a WHERE a.id < (SELECT MAX(id) FROM answers b WHERE b.question_id = a.question_id)"
    ).fetchone()["c"]
    if duplicated:
        conn.execute(
            "DELETE FROM answers WHERE id IN ("
            "  SELECT id FROM answers a WHERE a.id < (SELECT MAX(id) FROM answers b WHERE b.question_id = a.question_id)"
            ")"
        )
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_answers_question_unique ON answers(question_id)")
    _migrate_reviews(conn)


def _migrate_reviews(conn: sqlite3.Connection) -> None:
    """旧评审是 AI 专有（0-10 分 + gaps 字段），收敛为 0-5 分三字段的人工可编辑结构。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(reviews)")}
    if "gaps" not in cols:
        return
    conn.execute("""
        CREATE TABLE reviews_new (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            answer_id       INTEGER NOT NULL UNIQUE REFERENCES answers(id) ON DELETE CASCADE,
            score           INTEGER NOT NULL CHECK (score BETWEEN 0 AND 5),
            comment         TEXT NOT NULL,
            standard_answer TEXT NOT NULL,
            provider        TEXT NOT NULL DEFAULT '',
            model           TEXT NOT NULL DEFAULT '',
            created_at      TEXT NOT NULL
        )
    """)
    conn.execute("""
        INSERT INTO reviews_new (id, answer_id, score, comment, standard_answer, provider, model, created_at)
        SELECT id, answer_id, min(score, 5),
               comment || CASE WHEN gaps != '' THEN char(10) || char(10) || '缺失：' || gaps ELSE '' END,
               standard_answer, provider, model, created_at
        FROM reviews
    """)
    conn.execute("DROP TABLE reviews")
    conn.execute("ALTER TABLE reviews_new RENAME TO reviews")
