import hashlib
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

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

-- 清单：AI 导入 / 批量导入时可填一个标题，这一批题目就挂到该清单下；
-- 可不填（set_id 为空）。同名清单只建一行，多次按同名导入会合并进去。
CREATE TABLE IF NOT EXISTS question_sets (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- status: normal(待解决) / mastered(已掌握) / wrong(错题)
CREATE TABLE IF NOT EXISTS questions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    module_id   INTEGER NOT NULL REFERENCES modules(id),
    set_id      INTEGER REFERENCES question_sets(id) ON DELETE SET NULL,
    title       TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'normal'
                CHECK (status IN ('normal', 'mastered', 'wrong')),
    tags        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_questions_module ON questions(module_id, status);

-- 知识总结：Agent / 人工沉淀的技术或实践文章，复用 modules 分类；
-- content 是 Markdown 正文，与「知识库」里的 PDF/网页/文件夹来源相互独立。
CREATE TABLE IF NOT EXISTS knowledge_summaries (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    module_id   INTEGER NOT NULL REFERENCES modules(id),
    title       TEXT NOT NULL,
    content     TEXT NOT NULL,
    source      TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_summaries_module ON knowledge_summaries(module_id);

-- 图库：顶层固定三类（scene/character/item），每类内部按名称建分类。
CREATE TABLE IF NOT EXISTS gallery_categories (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    group_key  TEXT NOT NULL CHECK (group_key IN ('scene', 'character', 'item')),
    name       TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (group_key, name)
);

-- 图片本身落盘（data/files/gallery/<id>/），库里只存元数据和相对路径。
CREATE TABLE IF NOT EXISTS gallery_images (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    category_id   INTEGER NOT NULL REFERENCES gallery_categories(id),
    file_path     TEXT NOT NULL,
    thumb_path    TEXT NOT NULL DEFAULT '',
    original_name TEXT NOT NULL,
    mime          TEXT NOT NULL,
    size          INTEGER NOT NULL DEFAULT 0,
    width         INTEGER NOT NULL DEFAULT 0,
    height        INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_gallery_images_category ON gallery_images(category_id, id);

-- 导入审批批次：MCP 只能提交待审批内容，由用户在网页逐条修改 / 入库 / 删除。
-- kind: question(题目) / summary(知识总结)；fingerprint 用来拦截同一内容的重复待审批批次。
-- default_category_id 是提交时的默认分类，条目可以逐条改到其他分类。
CREATE TABLE IF NOT EXISTS import_batches (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    kind                TEXT NOT NULL CHECK (kind IN ('question', 'summary')),
    default_category_id INTEGER NOT NULL REFERENCES modules(id),
    label               TEXT NOT NULL DEFAULT '',
    source              TEXT NOT NULL DEFAULT '',
    fingerprint         TEXT NOT NULL DEFAULT '',
    status              TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'completed', 'rejected')),
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_import_batches_status ON import_batches(status, created_at);
CREATE INDEX IF NOT EXISTS idx_import_batches_fingerprint ON import_batches(fingerprint, status);

-- 审批条目：content 在题目批次里是回答，在总结批次里是正文。
-- status: pending(待审批) / approved(已入库) / skipped(已跳过)
CREATE TABLE IF NOT EXISTS import_items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id    INTEGER NOT NULL REFERENCES import_batches(id) ON DELETE CASCADE,
    category_id INTEGER NOT NULL REFERENCES modules(id),
    title       TEXT NOT NULL,
    content     TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'approved', 'skipped')),
    target_id   INTEGER,
    error       TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_import_items_batch ON import_items(batch_id, status);

-- 一道题只有一份回答，可以反复修改；updated_at 即「最新修改时间」
CREATE TABLE IF NOT EXISTS answers (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    question_id INTEGER NOT NULL UNIQUE REFERENCES questions(id) ON DELETE CASCADE,
    content     TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- 回答版本：用户主动点「持久化回答」时把当时的内容整段存下来的只读快照。
-- 一题可以有多条，与 answers 完全解耦：之后继续编辑回答不影响已存的版本，
-- 版本本身也不可修改，只能删除或用它覆盖当前回答（覆盖后版本原样保留）。
CREATE TABLE IF NOT EXISTS answer_versions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    question_id INTEGER NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    content     TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_answer_versions_question ON answer_versions(question_id, id DESC);

-- 一题至多一份评审（AI 填入或人工填写，均可再编辑），不依赖回答存在，可以先填标准回答。
-- core_idea 是标准回答的速记骨架（3-5 行短句）：标准回答太长记不住，先记这几条，
-- 答题时再顺着往外扩；与标准回答一起存下来，之后改了标准回答也不会丢。
-- reviewed_answer_updated_at 记录评审针对的回答版本（answers.updated_at）：
-- 与回答 updated_at 不一致说明回答在评审后有修改，评审可能过时；为空表示评审未针对任何回答。
CREATE TABLE IF NOT EXISTS reviews (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    question_id     INTEGER NOT NULL UNIQUE REFERENCES questions(id) ON DELETE CASCADE,
    score           INTEGER NOT NULL CHECK (score BETWEEN 0 AND 5),
    comment         TEXT NOT NULL,
    standard_answer TEXT NOT NULL,
    core_idea       TEXT NOT NULL DEFAULT '',
    -- AI 逐点评分的中间产物：key_points / judgments 存 JSON，score_reason
    -- 记录分数是按哪条规则算出来的；人工填写评审时这些字段可以为空。
    key_points      TEXT NOT NULL DEFAULT '',
    judgments       TEXT NOT NULL DEFAULT '',
    score_reason    TEXT NOT NULL DEFAULT '',
    expression      TEXT NOT NULL DEFAULT '',
    -- 产生这次评审的方案：point（两步逐点评分）/ legacy（先生成答案再打分）；
    -- 旧评审或人工评审可以为空。
    scheme          TEXT NOT NULL DEFAULT '',
    -- 开了「思考模式」时模型返回的 reasoning_content（思考过程），只用于折叠展示，
    -- 不参与解析、不回放给模型；没开思考或是人工评审时为空。
    reasoning       TEXT NOT NULL DEFAULT '',
    reviewed_answer_updated_at TEXT NOT NULL DEFAULT '',
    provider        TEXT NOT NULL DEFAULT '',
    model           TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL
);

-- 评审版本：用户主动点「持久化评审」时把当时的评审整份存下来的只读快照。
-- 一题可以有多条，与 reviews 完全解耦：之后改评审（人工编辑 / AI 重新填入 / 辩论修订）
-- 不影响已存的版本，版本本身也不可修改，只能删除或用它覆盖当前评审（覆盖后版本原样保留）。
-- 字段与 reviews 一一对应，连 AI 逐点判定、算分依据、思考过程一起存，
-- 这样覆盖回来的评审和快照那一刻完全一样，页面上「评分依据」不会和分数对不上。
CREATE TABLE IF NOT EXISTS review_versions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    question_id     INTEGER NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    score           INTEGER NOT NULL CHECK (score BETWEEN 0 AND 5),
    comment         TEXT NOT NULL DEFAULT '',
    standard_answer TEXT NOT NULL DEFAULT '',
    core_idea       TEXT NOT NULL DEFAULT '',
    key_points      TEXT NOT NULL DEFAULT '',
    judgments       TEXT NOT NULL DEFAULT '',
    score_reason    TEXT NOT NULL DEFAULT '',
    expression      TEXT NOT NULL DEFAULT '',
    scheme          TEXT NOT NULL DEFAULT '',
    reasoning       TEXT NOT NULL DEFAULT '',
    reviewed_answer_updated_at TEXT NOT NULL DEFAULT '',
    provider        TEXT NOT NULL DEFAULT '',
    model           TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_review_versions_question ON review_versions(question_id, id DESC);

-- 评审辩论：用户对已有评审提问 / 质疑，AI 判定是「只解释」「质疑成立并改评审」
-- 还是「质疑不成立」，只有后者会修改 reviews。role: user / assistant；
-- verdict 只对 assistant 消息有意义：explain / accept / reject。
CREATE TABLE IF NOT EXISTS review_debates (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    question_id INTEGER NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    role        TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content     TEXT NOT NULL DEFAULT '',
    verdict     TEXT NOT NULL DEFAULT '',
    changed     INTEGER NOT NULL DEFAULT 0,
    model       TEXT NOT NULL DEFAULT '',
    reasoning   TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_review_debates_question ON review_debates(question_id, id);

-- 评审参考缓存：第一次评审某题时生成标准回答 + 要点清单（+ 速记用的核心思路），
-- 之后同一题复用，让多次评审的基准一致。fingerprint 由题目、分类、参考提示词内容
-- 和小版本号组成；题目或提示词改了会自动重新生成。model 记录实际生成参考的模型，
-- 当前配置里仍包含该模型时才复用。
CREATE TABLE IF NOT EXISTS review_references (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    question_id     INTEGER NOT NULL UNIQUE REFERENCES questions(id) ON DELETE CASCADE,
    standard_answer TEXT NOT NULL,
    key_points      TEXT NOT NULL,
    core_idea       TEXT NOT NULL DEFAULT '',
    fingerprint     TEXT NOT NULL,
    provider        TEXT NOT NULL DEFAULT '',
    model           TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

-- 知识库：领域知识的来源清单，module_id 可为空（不挂在某个分类下）。
-- content 存解析出的纯文本，供预览和后续 AI 问答引用；meta 存 JSON
-- （PDF 页数、网页标题、文件夹文件数等附属信息）。
-- file_path 相对项目根（PDF 落盘在 data/files/knowledge/<id>/）；
-- uri 存网页 URL（url 类型）或文件夹绝对路径（folder 类型），pdf 为空。
-- status: ready(解析成功) / failed(解析失败，原始件仍保留，可重新解析)
CREATE TABLE IF NOT EXISTS knowledge_sources (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    module_id   INTEGER REFERENCES modules(id),
    name        TEXT NOT NULL,
    source_type TEXT NOT NULL CHECK (source_type IN ('pdf', 'url', 'folder')),
    uri         TEXT NOT NULL DEFAULT '',
    file_path   TEXT NOT NULL DEFAULT '',
    file_size   INTEGER NOT NULL DEFAULT 0,
    content     TEXT NOT NULL DEFAULT '',
    meta        TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'failed',
    error       TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_knowledge_module ON knowledge_sources(module_id);

-- AI 能力配置（旧版，单能力单行；已被下面的 ai_providers + ai_capability_configs
-- 取代。保留该表和旧数据仅作回滚/迁移来源，新代码不再读写。）
CREATE TABLE IF NOT EXISTS ai_configs (
    capability     TEXT PRIMARY KEY,
    base_url       TEXT NOT NULL DEFAULT '',
    api_key        TEXT NOT NULL DEFAULT '',
    model          TEXT NOT NULL DEFAULT '',
    context_window INTEGER NOT NULL DEFAULT 0,
    updated_at     TEXT NOT NULL
);

-- 全局配置（提供商）：只存名称 / 接口地址 / API Key，不含模型。
-- 各 AI 能力通过 ai_capability_configs 引用它并各自选模型；
-- 同一提供商可以被同一能力多次引用（不同模型即降级顺序）。
CREATE TABLE IF NOT EXISTS ai_providers (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL DEFAULT '',
    base_url   TEXT NOT NULL DEFAULT '',
    api_key    TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 每个 AI 能力的 API 配置（多条，sort_order 从小到大依次优先，失败自动降级）。
-- scheme 用于同一能力下的多套方案（如 AI 评审的两步逐点评分 / 先生成答案再打分），
-- 方案之间配置完全独立；普通能力只有 default。
CREATE TABLE IF NOT EXISTS ai_capability_configs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    capability     TEXT NOT NULL,
    scheme         TEXT NOT NULL DEFAULT 'default',
    provider_id    INTEGER NOT NULL REFERENCES ai_providers(id) ON DELETE CASCADE,
    model          TEXT NOT NULL DEFAULT '',
    context_window INTEGER NOT NULL DEFAULT 0,
    sort_order     INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ai_capability_configs_cap
    ON ai_capability_configs(capability, sort_order, id);

-- 能力当前使用的方案；没有记录时用 capabilities.py 里的默认方案。
-- tools 是智能体能力的可用工具名单（JSON 数组）：'' 表示还没配过（用注册表
-- 里该能力的全部工具），'[]' 表示显式全关。
-- max_steps 是每次提问最多允许的工具调用轮数：0 表示没配过（用代码里的默认值）。
CREATE TABLE IF NOT EXISTS ai_capability_settings (
    capability    TEXT PRIMARY KEY,
    active_scheme TEXT NOT NULL DEFAULT 'default',
    tools         TEXT NOT NULL DEFAULT '',
    max_steps     INTEGER NOT NULL DEFAULT 0,
    updated_at    TEXT NOT NULL
);

-- AI 能力的系统提示词：一个能力可有多份，按 scheme + role 分组；每个方案
-- 的每个角色各有一份 is_active=1 的提示词生效。唯一索引在
-- _migrate_ai_prompt_roles 里创建，旧库要先补 scheme / role 列才能建。
CREATE TABLE IF NOT EXISTS ai_prompts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    capability TEXT NOT NULL,
    scheme     TEXT NOT NULL DEFAULT 'default',
    role       TEXT NOT NULL DEFAULT 'default',
    name       TEXT NOT NULL DEFAULT '',
    content    TEXT NOT NULL DEFAULT '',
    is_active  INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ai_prompts_cap ON ai_prompts(capability);

-- 简历问答：导入的简历（HTML / PDF），原文件落盘在 data/files/resumes/<id>/；
-- content 存解析出的纯文本，供 AI 出题引用；meta 存 JSON（PDF 页数、网页标题等）。
-- status: ready(解析成功) / failed(解析失败，原始件仍保留，可重新解析)
CREATE TABLE IF NOT EXISTS resumes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    source_type TEXT NOT NULL CHECK (source_type IN ('html', 'pdf')),
    file_path   TEXT NOT NULL DEFAULT '',
    file_size   INTEGER NOT NULL DEFAULT 0,
    content     TEXT NOT NULL DEFAULT '',
    meta        TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'failed',
    error       TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- 简历下的题目草稿：AI 出题的中间结果，人工编辑 / 删除后「加入题库」变成正式题目。
-- question_id 指向加入题库后的正式题目；题库里删掉该题时置空，草稿回到未加入状态。
CREATE TABLE IF NOT EXISTS resume_questions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    resume_id   INTEGER NOT NULL REFERENCES resumes(id) ON DELETE CASCADE,
    title       TEXT NOT NULL,
    question_id INTEGER REFERENCES questions(id) ON DELETE SET NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_resume_questions_resume ON resume_questions(resume_id);

-- 简历面试对话：每份简历一场对话，消息按顺序整体作为上下文发给模型。
-- 对话由候选人开场：role 以 user 打头，assistant / user 严格交替。
CREATE TABLE IF NOT EXISTS resume_chat_messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    resume_id  INTEGER NOT NULL REFERENCES resumes(id) ON DELETE CASCADE,
    role       TEXT NOT NULL CHECK (role IN ('assistant', 'user')),
    content    TEXT NOT NULL,
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_resume_chat_resume ON resume_chat_messages(resume_id);

-- 知识问答会话：用户提问、AI 解答的多轮对话，一场会话一个主题，可建多场。
-- resume_id / summary_id 为空是知识问答的独立会话；非空分别是挂在某份简历
-- 下的「询问 AI」会话、挂在某篇知识总结下的「AI 问答」会话（各自至多一场，
-- 简历 / 总结删除时级联删除）。
CREATE TABLE IF NOT EXISTS qa_sessions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    resume_id  INTEGER REFERENCES resumes(id) ON DELETE CASCADE,
    summary_id INTEGER REFERENCES knowledge_summaries(id) ON DELETE CASCADE,
    name       TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 知识问答对话消息：每场会话一条对话线，消息按顺序整体作为上下文发给模型。
-- 对话由用户开场：role 以 user 打头，assistant(AI 回答) / user(用户提问) 严格交替。
CREATE TABLE IF NOT EXISTS qa_chat_messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES qa_sessions(id) ON DELETE CASCADE,
    role       TEXT NOT NULL CHECK (role IN ('assistant', 'user')),
    content    TEXT NOT NULL,
    -- 思考模式下模型返回的 reasoning_content（思考过程），只用于展示，不回放给模型
    reasoning  TEXT NOT NULL DEFAULT '',
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_qa_chat_session ON qa_chat_messages(session_id);

-- 知识问答的问题草稿：AI 从用户提问里整理出的题干，人工编辑 / 删除后
-- 「加入题库」变成正式题目。question_id 指向加入题库后的正式题目；
-- 题库里删掉该题时置空，草稿回到未加入状态。
CREATE TABLE IF NOT EXISTS qa_questions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  INTEGER NOT NULL REFERENCES qa_sessions(id) ON DELETE CASCADE,
    title       TEXT NOT NULL,
    question_id INTEGER REFERENCES questions(id) ON DELETE SET NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_qa_questions_session ON qa_questions(session_id);

-- 知识问答 Agent 会话：一场会话一条对话线，检索范围是整个知识库
-- （不绑定单个目录）。与「知识问答」的区别是取数方式：那边把材料全量塞
-- 进上下文，这边把知识库当只读索引，模型自己决定要不要查、查哪个来源。
CREATE TABLE IF NOT EXISTS agent_sessions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Agent 对话记录 = 完整 transcript（对用户可见的问答 + 模型发起的工具调用 +
-- 工具返回）。下一轮提问时整段重放给模型，这样追问能直接引用上一轮读到的代码；
-- 超出预算时由 knowledge_agent.prepare_history 先压缩旧工具输出、再按轮丢弃。
-- role: user / assistant / tool；tool_calls 存 assistant 发起的调用（JSON 数组），
-- tool_call_id 存 tool 消息对应的调用 id（两者必须成对，否则严格实现会 400）。
CREATE TABLE IF NOT EXISTS agent_messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES agent_sessions(id) ON DELETE CASCADE,
    role       TEXT NOT NULL CHECK (role IN ('assistant', 'user', 'tool')),
    content    TEXT NOT NULL DEFAULT '',
    -- 本轮思考过程（reasoning_content 拼接），只用于展示，重放历史时不下发
    reasoning  TEXT NOT NULL DEFAULT '',
    tool_calls TEXT NOT NULL DEFAULT '',
    tool_call_id TEXT NOT NULL DEFAULT '',
    step_count        INTEGER NOT NULL DEFAULT 0,
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_msg_session ON agent_messages(session_id);

-- Agent 工具调用轨迹：一轮回复里每次工具调用留一条，含参数、结果摘要和
-- 成败，供页面回看「它查了什么、凭什么这么答」，也是排查错误的依据。
CREATE TABLE IF NOT EXISTS agent_steps (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id INTEGER NOT NULL REFERENCES agent_messages(id) ON DELETE CASCADE,
    seq        INTEGER NOT NULL,
    tool       TEXT NOT NULL,
    args       TEXT NOT NULL,
    ok         INTEGER NOT NULL DEFAULT 1,
    result     TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_step_msg ON agent_steps(message_id);

-- 浏览历史：打开题目详情就记一条。一题只留一条（question_id 主键），
-- 再次访问只刷新时间，列表按 viewed_at 倒序就是「最近在看什么」。
-- 题目删了历史跟着删，不留指向空题的记录。
CREATE TABLE IF NOT EXISTS question_views (
    question_id INTEGER PRIMARY KEY REFERENCES questions(id) ON DELETE CASCADE,
    viewed_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_question_views_time ON question_views(viewed_at DESC);

-- 相似题检索：关键词索引。一题一行，tokens 是分词结果（空格分隔，可重复）。
-- 纯本地计算，随时可重建；只作缓存用——缺失或题干改动时检索会现场补算。
CREATE TABLE IF NOT EXISTS question_keyword_index (
    question_id INTEGER PRIMARY KEY REFERENCES questions(id) ON DELETE CASCADE,
    module_id   INTEGER NOT NULL,
    title_hash  TEXT NOT NULL,
    tokens      TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_qkw_module ON question_keyword_index(module_id);

-- 相似题检索：语义索引。向量按 float32 存 BLOB（同一模型、同一维度才可比）。
-- model 变了或题干改了就视为过期，需要重新生成。
CREATE TABLE IF NOT EXISTS question_vector_index (
    question_id INTEGER PRIMARY KEY REFERENCES questions(id) ON DELETE CASCADE,
    module_id   INTEGER NOT NULL,
    title_hash  TEXT NOT NULL,
    model       TEXT NOT NULL,
    dim         INTEGER NOT NULL,
    vec         BLOB NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_qvec_module ON question_vector_index(module_id, model);

-- 通用键值设置：目前存相似题索引的自动维护开关和上次维护记录
CREATE TABLE IF NOT EXISTS app_settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);

-- 垃圾箱：删除的题目 / 知识总结先整份快照到这里，可以恢复；在垃圾箱里再删一次
-- 才是彻底删除。payload 是 JSON 快照（题目含回答、评审、版本、辩论、浏览记录；
-- 总结含它的「AI 问答」会话），target_id 是删除前的主键，原 id 还空着就复用，
-- 这样简历 / 知识问答里指向这道题的草稿会自动接回来。容量存 app_settings
-- 的 trash_capacity（默认 50），满了以后删除直接彻底删除，不再进这里。
CREATE TABLE IF NOT EXISTS trash_items (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL CHECK (kind IN ('question', 'summary')),
    target_id  INTEGER NOT NULL,
    title      TEXT NOT NULL DEFAULT '',
    category   TEXT NOT NULL DEFAULT '',
    payload    TEXT NOT NULL DEFAULT '',
    deleted_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trash_deleted ON trash_items(deleted_at DESC, id DESC);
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


def backup_to(target: Path) -> None:
    """用 SQLite backup API 把当前库备份成独立文件（边写入也能拿到一致的快照）。"""
    src = get_conn()
    try:
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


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
    _migrate_answers_updated_at(conn)
    _migrate_reviews(conn)
    _migrate_reviews_to_question(conn)
    _migrate_question_sets(conn)
    _migrate_drop_default_config(conn)
    _migrate_qa_sessions_resume(conn)
    _migrate_qa_sessions_summary(conn)
    _migrate_drop_greetings(conn)
    _migrate_seed_resume_ask_config(conn)
    _migrate_chat_usage(conn)
    _migrate_ai_multi_config(conn)
    _migrate_seed_summary_ask_config(conn)
    _migrate_ai_prompt_roles(conn)
    _migrate_ai_capability_scheme(conn)
    _migrate_review_evidence(conn)
    _migrate_ai_review_schemes(conn)
    _migrate_ai_review_schemes_fix(conn)
    _migrate_seed_ai_prompts(conn)
    _migrate_review_core_idea(conn)
    _migrate_folder_sources_path_only(conn)
    _migrate_agent_scope_to_kb(conn)
    _migrate_agent_transcript(conn)
    _migrate_capability_tools(conn)
    _migrate_chat_reasoning(conn)
    _migrate_review_reasoning(conn)
    _migrate_debate_reasoning(conn)
    _migrate_seed_review_debate_config(conn)


def _migrate_seed_review_debate_config(conn: sqlite3.Connection) -> None:
    """「AI 评审辩论」首次出现时，从 AI 评审当前方案的 API 配置复制一份。

    辩论和评审是同一个场景的两半，用户不该为了点「辩论」再去配置页配一遍模型。
    只在 review_debate 还没有任何配置行时复制一次；此后两个能力的配置完全独立，
    在「AI 配置」页改哪个都不影响另一个。
    """
    if conn.execute(
        "SELECT 1 FROM ai_capability_configs WHERE capability = 'review_debate'"
    ).fetchone():
        return
    row = conn.execute(
        "SELECT active_scheme FROM ai_capability_settings WHERE capability = 'reviewer'"
    ).fetchone()
    scheme = (row["active_scheme"] if row is not None else "") or "point"
    src = conn.execute(
        "SELECT provider_id, model, context_window, sort_order "
        "FROM ai_capability_configs WHERE capability = 'reviewer' AND scheme = ? "
        "ORDER BY sort_order, id",
        (scheme,),
    ).fetchall()
    ts = now()
    for item in src:
        conn.execute(
            "INSERT INTO ai_capability_configs "
            "(capability, scheme, provider_id, model, context_window, sort_order, "
            " created_at, updated_at) VALUES ('review_debate', 'default', ?, ?, ?, ?, ?, ?)",
            (item["provider_id"], item["model"], item["context_window"],
             item["sort_order"], ts, ts),
        )


def _migrate_chat_reasoning(conn: sqlite3.Connection) -> None:
    """两类聊天消息各加一列存思考过程（深度思考按钮开启时才会有内容）。

    老库补齐空列即可：reasoning 为空时页面不渲染思考块，历史消息不受影响。
    """
    for table in ("qa_chat_messages", "agent_messages"):
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if cols and "reasoning" not in cols:
            conn.execute(
                f"ALTER TABLE {table} ADD COLUMN reasoning TEXT NOT NULL DEFAULT ''"
            )


def _migrate_review_reasoning(conn: sqlite3.Connection) -> None:
    """评审补一列存思考过程（AI 评审开了「思考模式」时才会有内容）。

    老库补齐空列即可：面试评审的思考块只在有内容时渲染，历史评审不受影响。
    """
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(reviews)")}
    if cols and "reasoning" not in cols:
        conn.execute("ALTER TABLE reviews ADD COLUMN reasoning TEXT NOT NULL DEFAULT ''")


def _migrate_debate_reasoning(conn: sqlite3.Connection) -> None:
    """辩论记录补一列存思考过程（辩论弹层开了「思考模式」时才会有内容）。

    老库补齐空列即可：reasoning 为空时不渲染思考块，历史辩论不受影响。
    """
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(review_debates)")}
    if cols and "reasoning" not in cols:
        conn.execute(
            "ALTER TABLE review_debates ADD COLUMN reasoning TEXT NOT NULL DEFAULT ''"
        )


def _migrate_capability_tools(conn: sqlite3.Connection) -> None:
    """ai_capability_settings 补上 tools / max_steps 两列（智能体的工具与轮数）。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(ai_capability_settings)")}
    if not cols:
        return
    if "tools" not in cols:
        conn.execute(
            "ALTER TABLE ai_capability_settings ADD COLUMN tools TEXT NOT NULL DEFAULT ''"
        )
    if "max_steps" not in cols:
        conn.execute(
            "ALTER TABLE ai_capability_settings ADD COLUMN max_steps INTEGER NOT NULL DEFAULT 0"
        )


def _migrate_ai_multi_config(conn: sqlite3.Connection) -> None:
    """旧单条 ai_configs → 全局提供商 + 每能力一条 API 配置。

    一次性迁移（PRAGMA user_version=1 守卫）：避免用户在新界面清空某能力
    配置后，重启又被旧表数据回灌。旧表数据保留，仅作回滚用途。
    """
    if conn.execute("PRAGMA user_version").fetchone()[0] >= 1:
        return
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(ai_configs)")}
    if cols:
        rows = conn.execute(
            "SELECT capability, base_url, api_key, model, context_window, updated_at "
            "FROM ai_configs WHERE capability != 'default' ORDER BY capability"
        ).fetchall()
        for row in rows:
            base = (row["base_url"] or "").strip().rstrip("/")
            key = (row["api_key"] or "").strip()
            model = (row["model"] or "").strip()
            if not (base or key or model):
                continue
            provider = conn.execute(
                "SELECT id FROM ai_providers WHERE base_url = ? AND api_key = ?",
                (base, key),
            ).fetchone()
            ts = row["updated_at"] or now()
            if provider is None:
                name = urlsplit(base).hostname or "未命名全局配置"
                pid = conn.execute(
                    "INSERT INTO ai_providers (name, base_url, api_key, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (name, base, key, ts, ts),
                ).lastrowid
            else:
                pid = provider["id"]
            conn.execute(
                "INSERT INTO ai_capability_configs "
                "(capability, provider_id, model, context_window, sort_order, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 0, ?, ?)",
                (row["capability"], pid, model, row["context_window"] or 0, ts, ts),
            )
    conn.execute("PRAGMA user_version = 1")


def _migrate_ai_prompt_roles(conn: sqlite3.Connection) -> None:
    """提示词增加 scheme + role 维度：方案下每个角色各有一份激活提示词。

    旧库只有 capability 维度；补齐列后把唯一索引改成
    (capability, scheme, role) WHERE is_active=1，AI 评审的不同方案
    才能各自激活自己的提示词（point 的 reference/evaluate、legacy 的 default）。
    """
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(ai_prompts)")}
    if not cols:
        return
    if "role" not in cols:
        conn.execute("ALTER TABLE ai_prompts ADD COLUMN role TEXT NOT NULL DEFAULT 'default'")
    if "scheme" not in cols:
        conn.execute("ALTER TABLE ai_prompts ADD COLUMN scheme TEXT NOT NULL DEFAULT 'default'")
    # 手工改库可能留下同一方案角色多条激活，先收敛再建唯一索引
    conn.execute(
        "UPDATE ai_prompts SET is_active = 0 "
        "WHERE is_active = 1 AND id NOT IN ("
        "  SELECT MIN(id) FROM ai_prompts "
        "  WHERE is_active = 1 GROUP BY capability, scheme, role"
        ")"
    )
    conn.execute("DROP INDEX IF EXISTS idx_ai_prompts_active")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_ai_prompts_active "
        "ON ai_prompts(capability, scheme, role) WHERE is_active = 1"
    )


def _migrate_review_evidence(conn: sqlite3.Connection) -> None:
    """评审补充逐点判定字段与方案字段：旧评审补空列，人工评审照常可用。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(reviews)")}
    if not cols:
        return
    for name in ("key_points", "judgments", "score_reason", "expression", "scheme"):
        if name not in cols:
            conn.execute(f"ALTER TABLE reviews ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")


def _migrate_ai_capability_scheme(conn: sqlite3.Connection) -> None:
    """API 配置补充 scheme 维度，让同一能力的不同评审方案配置互相独立。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(ai_capability_configs)")}
    if not cols:
        return
    if "scheme" not in cols:
        conn.execute(
            "ALTER TABLE ai_capability_configs ADD COLUMN scheme TEXT NOT NULL DEFAULT 'default'"
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ai_capability_configs_scheme "
        "ON ai_capability_configs(capability, scheme, sort_order, id)"
    )


def _migrate_ai_review_schemes(conn: sqlite3.Connection) -> None:
    """AI 评审拆成两套方案：point（两步逐点评分）/ legacy（先生成答案再打分）。

    一次性迁移（PRAGMA user_version=2 守卫）：
    - 现有 reviewer API 配置归到 point；
    - reference / evaluate 提示词归到 point；
    - 旧的单次评审提示词归到 legacy，停用并标成“旧版”；
    - 给 legacy 种一份新的“先生成答案再打分”提示词并激活；
    - reviewer 默认使用 point。
    """
    if conn.execute("PRAGMA user_version").fetchone()[0] >= 2:
        return
    ts = now()

    conn.execute(
        "UPDATE ai_capability_configs SET scheme = 'point' "
        "WHERE capability = 'reviewer' AND scheme = 'default'"
    )
    conn.execute(
        "UPDATE ai_prompts SET scheme = 'point' "
        "WHERE capability = 'reviewer' AND scheme = 'default' "
        "AND role IN ('reference', 'evaluate')"
    )
    for row in conn.execute(
        "SELECT id, name FROM ai_prompts "
        "WHERE capability = 'reviewer' AND scheme = 'default' AND role = 'default'"
    ).fetchall():
        name = row["name"] or "默认"
        if not name.startswith("旧版"):
            name = ("旧版：" + name)[:40]
        conn.execute(
            "UPDATE ai_prompts SET scheme = 'legacy', is_active = 0, name = ?, updated_at = ? "
            "WHERE id = ?",
            (name, ts, row["id"]),
        )

    # legacy 方案里先放一份“先生成答案再打分”的提示词；旧的单次评审提示词
    # 留在同一方案下但保持停用，用户可以手动切回去对比。
    conn.execute(
        "UPDATE ai_prompts SET is_active = 0 "
        "WHERE capability = 'reviewer' AND scheme = 'legacy' AND role = 'default'"
    )
    legacy_path = ROOT / "app" / "prompts" / "reviewer_legacy.md"
    try:
        legacy_content = legacy_path.read_text(encoding="utf-8").strip()
    except OSError:
        legacy_content = ""
    if legacy_content:
        conn.execute(
            "INSERT INTO ai_prompts "
            "(capability, scheme, role, name, content, is_active, created_at, updated_at) "
            "VALUES ('reviewer', 'legacy', 'default', '默认', ?, 1, ?, ?)",
            (legacy_content, ts, ts),
        )

    conn.execute(
        "INSERT OR IGNORE INTO ai_capability_settings "
        "(capability, active_scheme, updated_at) VALUES ('reviewer', 'point', ?)",
        (ts,),
    )
    conn.execute("PRAGMA user_version = 2")


def _migrate_ai_review_schemes_fix(conn: sqlite3.Connection) -> None:
    """修正 legacy 方案首次迁移时可能把“旧版单次评审”当成激活提示词的问题。

    早期启动可能在 reviewer_legacy.md 尚未落盘时先跑了 user_version=2 的迁移，
    结果 legacy 方案只留下旧的单次评审提示词。这里一次性把激活项换成
    “先生成答案再打分”的新提示词；已经正常迁移过的库不会重复处理。
    """
    if conn.execute("PRAGMA user_version").fetchone()[0] >= 3:
        return
    rows = conn.execute(
        "SELECT id, name, content, is_active FROM ai_prompts "
        "WHERE capability = 'reviewer' AND scheme = 'legacy' AND role = 'default'"
    ).fetchall()
    has_new = any("先生成答案再打分" in (row["content"] or "") for row in rows)
    legacy_active = any(
        row["is_active"] and (row["name"] or "").startswith("旧版") for row in rows
    )
    if legacy_active and not has_new:
        path = ROOT / "app" / "prompts" / "reviewer_legacy.md"
        try:
            content = path.read_text(encoding="utf-8").strip()
        except OSError:
            content = ""
        if content:
            ts = now()
            conn.execute(
                "UPDATE ai_prompts SET is_active = 0 "
                "WHERE capability = 'reviewer' AND scheme = 'legacy' AND role = 'default'"
            )
            conn.execute(
                "INSERT INTO ai_prompts "
                "(capability, scheme, role, name, content, is_active, created_at, updated_at) "
                "VALUES ('reviewer', 'legacy', 'default', '默认', ?, 1, ?, ?)",
                (content, ts, ts),
            )
    conn.execute("PRAGMA user_version = 3")


def _migrate_seed_ai_prompts(conn: sqlite3.Connection) -> None:
    """把 prompts/*.md 按 scheme + role 种进数据库。

    reviewer 有两套方案：
    - point：reviewer_reference.md → reference，reviewer.md → evaluate；
    - legacy：reviewer_legacy.md → default。
    其余能力仍是单方案 single default。
    """
    prompts_dir = ROOT / "app" / "prompts"
    if not prompts_dir.is_dir():
        return

    # 提示词名称统一叫“默认”，角色由分组标题表达；旧种子叫角色名，顺手归一。
    for scheme, role, seeded_name in (
        ("point", "reference", "参考生成"),
        ("point", "evaluate", "逐点评审"),
    ):
        if not conn.execute(
            "SELECT 1 FROM ai_prompts "
            "WHERE capability = 'reviewer' AND scheme = ? AND role = ? AND name = '默认'",
            (scheme, role),
        ).fetchone():
            conn.execute(
                "UPDATE ai_prompts SET name = '默认' "
                "WHERE capability = 'reviewer' AND scheme = ? AND role = ? AND name = ?",
                (scheme, role, seeded_name),
            )

    seeds = {
        "reviewer_reference.md": ("reviewer", "point", "reference", "默认"),
        "reviewer.md": ("reviewer", "point", "evaluate", "默认"),
        "reviewer_legacy.md": ("reviewer", "legacy", "default", "默认"),
    }
    for path in sorted(prompts_dir.glob("*.md")):
        capability, scheme, role, name = seeds.get(
            path.name, (path.stem, "default", "default", "默认")
        )
        rows = conn.execute(
            "SELECT id, is_active FROM ai_prompts "
            "WHERE capability = ? AND scheme = ? AND role = ? ORDER BY id",
            (capability, scheme, role),
        ).fetchall()
        if rows:
            if not any(r["is_active"] for r in rows):
                conn.execute(
                    "UPDATE ai_prompts SET is_active = 1, updated_at = ? WHERE id = ?",
                    (now(), rows[0]["id"]),
                )
            continue   # 该方案角色已有提示词（用户后来新建过），不再覆盖
        try:
            content = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if not content:
            continue
        ts = now()
        conn.execute(
            "INSERT INTO ai_prompts "
            "(capability, scheme, role, name, content, is_active, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
            (capability, scheme, role, name, content, ts, ts),
        )


# 「核心思路」出现之前的提示词种子指纹：数据库内容仍是这份旧种子才替换，
# 用户自己改过的提示词一律不动（彼此协议不同，换不掉就只是没有速记，不会报错）。
_CORE_IDEA_OLD_SEEDS = (
    ("reviewer_reference.md", "3947d124884bbb632e3f5ffe6f43168eb78b5322",
     "reviewer", "point", "reference"),
    ("reviewer_legacy.md", "f3acb14375586573252093a958e063339fca4387",
     "reviewer", "legacy", "default"),
    ("review_debate.md", "0fb30eee4e520c4d9a7292101eaa5bcc18b55d45",
     "review_debate", "default", "default"),
)


def _migrate_review_core_idea(conn: sqlite3.Connection) -> None:
    """评审与参考缓存各加一列「核心思路」，并把相关提示词升级到带该字段的版本。

    列：老库补齐空字符串即可——核心思路为空时详情页不渲染这一块，历史评审不受影响。

    提示词：核心思路由模型在参考生成时一起给出，所以提示词必须带上这个字段。
    按指纹判断数据库里的内容是否还是旧种子：是就换成新种子，用户自定义过的内容
    保持原样（parser 允许 core_idea 缺失，只退化成一个没有速记的评审，不会报错）。
    """
    for table in ("reviews", "review_references"):
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if cols and "core_idea" not in cols:
            conn.execute(
                f"ALTER TABLE {table} ADD COLUMN core_idea TEXT NOT NULL DEFAULT ''"
            )

    prompts_dir = ROOT / "app" / "prompts"
    for filename, old_sha1, capability, scheme, role in _CORE_IDEA_OLD_SEEDS:
        path = prompts_dir / filename
        try:
            seed = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if not seed:
            continue
        rows = conn.execute(
            "SELECT id, content FROM ai_prompts "
            "WHERE capability = ? AND scheme = ? AND role = ? AND is_active = 1",
            (capability, scheme, role),
        ).fetchall()
        for row in rows:
            content = (row["content"] or "").strip()
            if hashlib.sha1(content.encode("utf-8")).hexdigest() != old_sha1:
                continue
            conn.execute(
                "UPDATE ai_prompts SET content = ?, updated_at = ? WHERE id = ?",
                (seed, now(), row["id"]),
            )


def _migrate_chat_usage(conn: sqlite3.Connection) -> None:
    """聊天消息记录 token 用量、AI 配置记录上下文窗口（聊天页上下文指示用）。"""
    for table in ("qa_chat_messages", "resume_chat_messages"):
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if not cols:
            continue
        if "prompt_tokens" not in cols:
            conn.execute(
                f"ALTER TABLE {table} ADD COLUMN prompt_tokens INTEGER NOT NULL DEFAULT 0"
            )
        if "completion_tokens" not in cols:
            conn.execute(
                f"ALTER TABLE {table} ADD COLUMN completion_tokens INTEGER NOT NULL DEFAULT 0"
            )
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(ai_configs)")}
    if cols and "context_window" not in cols:
        conn.execute(
            "ALTER TABLE ai_configs ADD COLUMN context_window INTEGER NOT NULL DEFAULT 0"
        )


def _migrate_qa_sessions_resume(conn: sqlite3.Connection) -> None:
    """qa_sessions 补上 resume_id（简历下的「询问 AI」会话），旧库没有就加列。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(qa_sessions)")}
    if cols and "resume_id" not in cols:
        conn.execute(
            "ALTER TABLE qa_sessions ADD COLUMN resume_id INTEGER REFERENCES resumes(id) ON DELETE CASCADE"
        )


def _migrate_qa_sessions_summary(conn: sqlite3.Connection) -> None:
    """qa_sessions 补上 summary_id（知识总结详情页的「AI 问答」会话）。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(qa_sessions)")}
    if cols and "summary_id" not in cols:
        conn.execute(
            "ALTER TABLE qa_sessions ADD COLUMN summary_id "
            "INTEGER REFERENCES knowledge_summaries(id) ON DELETE CASCADE"
        )


def _migrate_drop_greetings(conn: sqlite3.Connection) -> None:
    """开场招呼语已下线（对话由用户开场）：清掉历史对话开头落库的招呼语。

    招呼语当年写死在每场对话的最开头（role=assistant）。按原文精确匹配、
    且必须是该对话第一条消息才删，正常消息不会命中。原文从旧版
    resume_quiz.GREETING / qa_chat.GREETING / qa_chat.ASK_GREETING 抄来。
    """
    greetings = (
        "你好，我是今天负责你这场面试的面试官，已经仔细看过你的简历。"
        "接下来我会围绕简历里的经历、项目和技术点逐个提问，一次只问一个问题，"
        "考察真实的理解深度——回答尽量像真实面试一样，答不上来也可以直接说「跳过」。"
        "准备好了就回复「好的」，我们开始。",
        "你好，我是这个会话里的答题助手，概念、原理、对比、实践都可以直接问，"
        "我会尽量把问题讲透。你提出的每个问题都会自动整理成题干，沉淀到本会话"
        "下方的「问题草稿」里，觉得有价值就可以编辑后加入题库复习。"
        "现在就问第一个问题吧。",
        "你好，我已经仔细读过这份简历。你可以针对简历里的任何经历、项目、技术点"
        "向我提问——深挖原理、预演可能的追问、检查表述都可以；讨论中出现的值得"
        "复习的知识性问题，我会整理成题干存到简历页的「面试题草稿」。直接问吧。",
    )
    marks = ", ".join("?" for _ in greetings)
    for table, group_col in (("resume_chat_messages", "resume_id"),
                             ("qa_chat_messages", "session_id")):
        conn.execute(
            f"DELETE FROM {table} WHERE role = 'assistant' AND content IN ({marks}) "
            f"AND id = (SELECT MIN(id) FROM {table} AS first "
            f"WHERE first.{group_col} = {table}.{group_col})",
            greetings,
        )


def _migrate_seed_resume_ask_config(conn: sqlite3.Connection) -> None:
    """「简历询问 AI」从知识问答拆成独立能力：首启把 qa_chat 的配置复制一份。

    只在 resume_ask 还没有配置行、qa_chat 已配置时复制一次，功能不因拆分
    中断；此后两个能力的配置完全独立，改哪个都不影响另一个。
    """
    if conn.execute("SELECT 1 FROM ai_configs WHERE capability = 'resume_ask'").fetchone():
        return
    src = conn.execute(
        "SELECT base_url, api_key, model FROM ai_configs WHERE capability = 'qa_chat'"
    ).fetchone()
    if src is None or not (src["base_url"] or "").strip() or not (src["api_key"] or "").strip():
        return
    conn.execute(
        "INSERT INTO ai_configs (capability, base_url, api_key, model, updated_at) "
        "VALUES ('resume_ask', ?, ?, ?, ?)",
        (src["base_url"], src["api_key"], src["model"], now()),
    )


def _migrate_seed_summary_ask_config(conn: sqlite3.Connection) -> None:
    """「知识总结问答」首次出现时，从知识问答复制一份 API 配置。

    总结详情页的问答框不该逼用户先去配置页配一遍模型：只在 summary_ask 还
    没有任何配置行、qa_chat 已配置时复制一次，此后两个能力的配置完全独立。
    """
    if conn.execute(
        "SELECT 1 FROM ai_capability_configs WHERE capability = 'summary_ask'"
    ).fetchone():
        return
    rows = conn.execute(
        "SELECT provider_id, model, context_window, sort_order "
        "FROM ai_capability_configs WHERE capability = 'qa_chat' AND scheme = 'default' "
        "ORDER BY sort_order, id"
    ).fetchall()
    ts = now()
    for row in rows:
        conn.execute(
            "INSERT INTO ai_capability_configs "
            "(capability, scheme, provider_id, model, context_window, sort_order, "
            " created_at, updated_at) "
            "VALUES ('summary_ask', 'default', ?, ?, ?, ?, ?, ?)",
            (row["provider_id"], row["model"], row["context_window"],
             row["sort_order"], ts, ts),
        )


def _migrate_drop_default_config(conn: sqlite3.Connection) -> None:
    """全局默认配置已下线（能力不再互相继承），清掉遗留的 default 行。"""
    conn.execute("DELETE FROM ai_configs WHERE capability = 'default'")


def _migrate_question_sets(conn: sqlite3.Connection) -> None:
    """旧库的 questions 没有 set_id（清单关联）就补上；清单本身建在 SCHEMA 里。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(questions)")}
    if "set_id" not in cols:
        conn.execute(
            "ALTER TABLE questions ADD COLUMN set_id INTEGER REFERENCES question_sets(id) ON DELETE SET NULL"
        )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_questions_set ON questions(set_id)")


def _migrate_answers_updated_at(conn: sqlite3.Connection) -> None:
    """回答没有 updated_at 的旧库补上，历史回答按创建时间起算。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(answers)")}
    if "updated_at" not in cols:
        conn.execute("ALTER TABLE answers ADD COLUMN updated_at TEXT NOT NULL DEFAULT ''")
    conn.execute("UPDATE answers SET updated_at = created_at WHERE updated_at = ''")


def _migrate_reviews(conn: sqlite3.Connection) -> None:
    """旧评审结构收敛：gaps 并入评价；补 reviewed_answer_updated_at 对应回答版本。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(reviews)")}
    if "gaps" in cols:
        conn.execute("""
            CREATE TABLE reviews_new (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                answer_id       INTEGER NOT NULL UNIQUE REFERENCES answers(id) ON DELETE CASCADE,
                score           INTEGER NOT NULL CHECK (score BETWEEN 0 AND 5),
                comment         TEXT NOT NULL,
                standard_answer TEXT NOT NULL,
                reviewed_answer_updated_at TEXT NOT NULL DEFAULT '',
                provider        TEXT NOT NULL DEFAULT '',
                model           TEXT NOT NULL DEFAULT '',
                created_at      TEXT NOT NULL
            )
        """)
        conn.execute("""
            INSERT INTO reviews_new (id, answer_id, score, comment, standard_answer,
                                     reviewed_answer_updated_at, provider, model, created_at)
            SELECT r.id, r.answer_id, min(r.score, 5),
                   r.comment || CASE WHEN r.gaps != '' THEN char(10) || char(10) || '缺失：' || r.gaps ELSE '' END,
                   r.standard_answer,
                   COALESCE((SELECT a.updated_at FROM answers a WHERE a.id = r.answer_id), ''),
                   r.provider, r.model, r.created_at
            FROM reviews r
        """)
        conn.execute("DROP TABLE reviews")
        conn.execute("ALTER TABLE reviews_new RENAME TO reviews")
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(reviews)")}
    if "reviewed_answer_updated_at" not in cols:
        conn.execute("ALTER TABLE reviews ADD COLUMN reviewed_answer_updated_at TEXT NOT NULL DEFAULT ''")
        # 旧评审按「对应最新回答」处理，避免迁移后全部误报过时
        conn.execute("""
            UPDATE reviews SET reviewed_answer_updated_at = COALESCE(
                (SELECT a.updated_at FROM answers a WHERE a.id = reviews.answer_id), '')
            WHERE reviewed_answer_updated_at = ''
        """)


def _migrate_reviews_to_question(conn: sqlite3.Connection) -> None:
    """评审从「挂在回答上」改为「挂在题目上」：没有回答也能先填标准回答。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(reviews)")}
    if "answer_id" not in cols:
        return
    conn.execute("""
        CREATE TABLE reviews_new (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            question_id     INTEGER NOT NULL UNIQUE REFERENCES questions(id) ON DELETE CASCADE,
            score           INTEGER NOT NULL CHECK (score BETWEEN 0 AND 5),
            comment         TEXT NOT NULL,
            standard_answer TEXT NOT NULL,
            reviewed_answer_updated_at TEXT NOT NULL DEFAULT '',
            provider        TEXT NOT NULL DEFAULT '',
            model           TEXT NOT NULL DEFAULT '',
            created_at      TEXT NOT NULL
        )
    """)
    conn.execute("""
        INSERT INTO reviews_new (id, question_id, score, comment, standard_answer,
                                 reviewed_answer_updated_at, provider, model, created_at)
        SELECT r.id, a.question_id, r.score, r.comment, r.standard_answer,
               r.reviewed_answer_updated_at, r.provider, r.model, r.created_at
        FROM reviews r JOIN answers a ON a.id = r.answer_id
    """)
    conn.execute("DROP TABLE reviews")
    conn.execute("ALTER TABLE reviews_new RENAME TO reviews")


def _migrate_folder_sources_path_only(conn: sqlite3.Connection) -> None:
    """文件夹来源改为「只登记路径」：清掉早期聚合出来的全文。

    旧实现会把文件夹里的代码/文档拼成几十万字塞进 content（还有 30 万字
    截断），既没用又误导（列表上显示「已解析 300012 字」）。现在文件夹的
    内容由 Agent 现场 grep / read，这里把存量 content 清空、状态归位。
    """
    conn.execute(
        "UPDATE knowledge_sources SET content = '', meta = '{}', status = 'ready', error = '' "
        "WHERE source_type = 'folder' AND (content != '' OR meta != '{}')"
    )


def _migrate_agent_scope_to_kb(conn: sqlite3.Connection) -> None:
    """Agent 从「绑定单个工作空间」改为「检索整个知识库」。

    - 去掉 agent_sessions.workspace 列（空表或历史行都不再需要它）；
    - 旧能力 key `code_agent` 的提示词是早期版本，删掉让新提示词重新种入；
      已有的 API 配置则平移到新 key，免得用户重配。
    """
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(agent_sessions)")}
    if "workspace" in cols:
        try:
            conn.execute("ALTER TABLE agent_sessions DROP COLUMN workspace")
        except sqlite3.OperationalError:
            pass   # 老版本 sqlite 不支持 DROP COLUMN，留着不用也不影响
    conn.execute("DELETE FROM ai_prompts WHERE capability = 'code_agent'")
    conn.execute(
        "UPDATE ai_capability_configs SET capability = 'knowledge_agent' "
        "WHERE capability = 'code_agent'"
    )


def _migrate_agent_transcript(conn: sqlite3.Connection) -> None:
    """agent_messages 从「只存问答正文」升级为完整 transcript。

    老表 role 只有 user / assistant，且没有 tool_calls / tool_call_id 两列。
    多了工具消息后，下一轮提问可以把上一轮 grep 到的内容一起重放（与 Codex /
    Claude Code 的做法一致），追问不必重新检索。SQLite 改不了 CHECK 约束，
    只能重建表：拷数据 → 换名。
    """
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(agent_messages)")}
    if not cols or "tool_call_id" in cols:
        return
    conn.executescript("""
        CREATE TABLE agent_messages_new (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id INTEGER NOT NULL REFERENCES agent_sessions(id) ON DELETE CASCADE,
            role       TEXT NOT NULL CHECK (role IN ('assistant', 'user', 'tool')),
            content    TEXT NOT NULL DEFAULT '',
            tool_calls TEXT NOT NULL DEFAULT '',
            tool_call_id TEXT NOT NULL DEFAULT '',
            step_count        INTEGER NOT NULL DEFAULT 0,
            prompt_tokens     INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        INSERT INTO agent_messages_new
            (id, session_id, role, content, step_count, prompt_tokens,
             completion_tokens, created_at)
        SELECT id, session_id, role, content, step_count, prompt_tokens,
               completion_tokens, created_at
        FROM agent_messages;
        DROP TABLE agent_messages;
        ALTER TABLE agent_messages_new RENAME TO agent_messages;
        CREATE INDEX IF NOT EXISTS idx_agent_msg_session ON agent_messages(session_id);
    """)
