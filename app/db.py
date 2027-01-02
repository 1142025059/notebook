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
-- 来源：一个清单记录一份来源信息；source_type 为 manual/link/image/text/mixed，
-- link 存 source_url、文本存 source_text、图片存 source_images（JSON：文件名 + 原始名），
-- 混合导入（链接 + 图片 + 文本组合）可同时有多项；旧清单为空表示未记录。
CREATE TABLE IF NOT EXISTS question_sets (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL UNIQUE,
    source_type   TEXT NOT NULL DEFAULT '',
    source_url    TEXT NOT NULL DEFAULT '',
    source_text   TEXT NOT NULL DEFAULT '',
    source_images TEXT NOT NULL DEFAULT '[]',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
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
-- agent/model 是 MCP 入库时带过来的提交方信息，审批通过时从批次抄下来，方便日后追溯。
CREATE TABLE IF NOT EXISTS knowledge_summaries (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    module_id   INTEGER NOT NULL REFERENCES modules(id),
    title       TEXT NOT NULL,
    content     TEXT NOT NULL,
    source      TEXT NOT NULL DEFAULT '',
    agent       TEXT NOT NULL DEFAULT '',
    model       TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_summaries_module ON knowledge_summaries(module_id);

-- 知识总结批注：选中正文的一段文字并写说明；start_offset / end_offset 是相对
-- 渲染后 .md 正文纯文本（DOM textContent，JS 字符下标）的起止偏移，quote 存
-- 选中原文用来校验 / 兜底重定位（正文改动后偏移对不上时按原文重新查找）。
CREATE TABLE IF NOT EXISTS summary_annotations (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    summary_id   INTEGER NOT NULL REFERENCES knowledge_summaries(id) ON DELETE CASCADE,
    start_offset INTEGER NOT NULL DEFAULT 0,
    end_offset   INTEGER NOT NULL DEFAULT 0,
    quote        TEXT NOT NULL DEFAULT '',
    note         TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_summary_annotations_summary
    ON summary_annotations(summary_id, start_offset, id);

-- 知识总结段落分割：选中正文的一段文字着色标识（浅绿色），不携带任何说明内容，
-- 独立于批注；offset 口径与 summary_annotations 相同，后续可在本表扩展用途。
CREATE TABLE IF NOT EXISTS summary_segments (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    summary_id   INTEGER NOT NULL REFERENCES knowledge_summaries(id) ON DELETE CASCADE,
    start_offset INTEGER NOT NULL DEFAULT 0,
    end_offset   INTEGER NOT NULL DEFAULT 0,
    quote        TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_summary_segments_summary
    ON summary_segments(summary_id, start_offset, id);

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
    content_hash  TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_gallery_images_category ON gallery_images(category_id, id);
-- 上传幂等用的唯一索引 idx_gallery_images_hash 不放在这里：老库要先由
-- _migrate_gallery_content_hash 补 content_hash 列并回填，之后才建得起来。
-- 放在 SCHEMA 里的话，executescript 会在补列之前就建索引直接报错。

-- 导入审批批次：MCP 只能提交待审批内容，由用户在网页逐条修改 / 入库 / 删除。
-- kind: question(题目) / summary(知识总结)；fingerprint 用来拦截同一内容的重复待审批批次。
-- default_category_id 是提交时的默认分类，条目可以逐条改到其他分类。
-- agent/model 记录是哪个客户端、哪个模型提交的（MCP 客户端上报 + 握手 clientInfo 兜底），
-- 审批页和 MCP 总览按它显示来源；老库由 _migrate_import_provenance 补列。
CREATE TABLE IF NOT EXISTS import_batches (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    kind                TEXT NOT NULL CHECK (kind IN ('question', 'summary')),
    default_category_id INTEGER NOT NULL REFERENCES modules(id),
    label               TEXT NOT NULL DEFAULT '',
    source              TEXT NOT NULL DEFAULT '',
    agent               TEXT NOT NULL DEFAULT '',
    model               TEXT NOT NULL DEFAULT '',
    fingerprint         TEXT NOT NULL DEFAULT '',
    status              TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'completed', 'rejected')),
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_import_batches_status ON import_batches(status, created_at);
CREATE INDEX IF NOT EXISTS idx_import_batches_fingerprint ON import_batches(fingerprint, status);

-- 审批条目：content 在题目批次里是回答，在总结批次里是正文；
-- reference 只对题目批次有意义：MCP 提交时一并带来的参考答案（Markdown），
-- 入库时写成该题的参考答案；为空表示这条提交没带参考答案。
-- status: pending(待审批) / approved(已入库) / skipped(已跳过)
CREATE TABLE IF NOT EXISTS import_items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id    INTEGER NOT NULL REFERENCES import_batches(id) ON DELETE CASCADE,
    category_id INTEGER NOT NULL REFERENCES modules(id),
    title       TEXT NOT NULL,
    content     TEXT NOT NULL DEFAULT '',
    reference   TEXT NOT NULL DEFAULT '',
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
-- 字段与 reviews 一一对应（连思考过程一起存），覆盖回来的评审和快照那一刻完全一样。
CREATE TABLE IF NOT EXISTS review_versions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    question_id     INTEGER NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    score           INTEGER NOT NULL CHECK (score BETWEEN 0 AND 5),
    comment         TEXT NOT NULL DEFAULT '',
    standard_answer TEXT NOT NULL DEFAULT '',
    core_idea       TEXT NOT NULL DEFAULT '',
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

-- 参考答案：一题至多一份的「这道题该怎么答」正文，与评审各行其道——
-- 评审说的是「你的回答怎么样」，参考答案只放最完整的那份答案。
-- 没有这一行就表示还没填写 / 生成（页面按 null 处理），所以「可为空」不靠字段，
-- 靠行不存在；正常也不会存一行空内容。
-- reasoning 存思考模式下模型的思考过程，只用于折叠展示，不回放给模型。
CREATE TABLE IF NOT EXISTS reference_answers (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    question_id INTEGER NOT NULL UNIQUE REFERENCES questions(id) ON DELETE CASCADE,
    content     TEXT NOT NULL,
    reasoning   TEXT NOT NULL DEFAULT '',
    provider    TEXT NOT NULL DEFAULT '',
    model       TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- 参考答案版本：用户主动点「持久化参考答案」时整份存下来的只读快照。
-- 与 reference_answers 完全解耦：之后继续编辑 / 重新生成参考答案不影响已存的版本，
-- 版本本身也不可修改，只能删除或用它覆盖当前参考答案（覆盖后版本原样保留）。
CREATE TABLE IF NOT EXISTS reference_answer_versions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    question_id INTEGER NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    content     TEXT NOT NULL,
    reasoning   TEXT NOT NULL DEFAULT '',
    provider    TEXT NOT NULL DEFAULT '',
    model       TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reference_versions_question
    ON reference_answer_versions(question_id, id DESC);

-- 参考答案辩论：用户对参考答案本身提问 / 质疑，AI 判定「只解释」「质疑成立并改
-- 参考答案」还是「质疑不成立」，只有 accept 会改 reference_answers。
-- 结构与 review_debates 同构：verdict 只对 assistant 消息有意义。
CREATE TABLE IF NOT EXISTS reference_answer_debates (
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
CREATE INDEX IF NOT EXISTS idx_reference_debates_question
    ON reference_answer_debates(question_id, id);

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

-- 全局配置（提供商）：存名称 / 接口地址 / API Key。
CREATE TABLE IF NOT EXISTS ai_providers (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL DEFAULT '',
    base_url   TEXT NOT NULL DEFAULT '',
    api_key    TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 全局配置暴露的模型（白名单）：模型名、用途、上下文窗口都在这里维护。
-- 各 AI 能力只能通过 ai_capability_configs.model_id 引用这里的条目，不能自己
-- 填模型名 / 窗口；改一条暴露模型（如把 1017 换成 1214），所有引用它的能力
-- 立即跟着生效。kind: chat(对话) / embedding(向量)。
CREATE TABLE IF NOT EXISTS ai_provider_models (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    provider_id    INTEGER NOT NULL REFERENCES ai_providers(id) ON DELETE CASCADE,
    model          TEXT NOT NULL DEFAULT '',
    kind           TEXT NOT NULL DEFAULT 'chat',
    context_window INTEGER NOT NULL DEFAULT 0,
    note           TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ai_provider_models_provider
    ON ai_provider_models(provider_id, id);

-- 每个 AI 能力的模型引用（多条，sort_order 从小到大依次优先，失败自动降级）。
-- scheme 用于同一能力下的多套方案（如 AI 评审的两步逐点评分 / 先生成答案再打分），
-- 方案之间配置完全独立；普通能力只有 default。
-- 只存 model_id：模型名 / 上下文窗口 / 提供商都从 ai_provider_models 读取。
CREATE TABLE IF NOT EXISTS ai_capability_configs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    capability TEXT NOT NULL,
    scheme     TEXT NOT NULL DEFAULT 'default',
    model_id   INTEGER NOT NULL REFERENCES ai_provider_models(id) ON DELETE CASCADE,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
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
    -- 本轮计费快照（JSON）：模型、缓存命中/未命中 token、单价、各项金额、窗口占比
    billing           TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_resume_chat_resume ON resume_chat_messages(resume_id);

-- 知识问答会话：用户提问、AI 解答的多轮对话，一场会话一个主题，可建多场。
-- resume_id / summary_id 为空是知识问答的独立会话；非空分别是挂在某份简历
-- 下的「询问 AI」会话、挂在某篇知识总结下的「AI 问答」会话（简历 / 总结
-- 删除时级联删除；知识总结的 AI 问答支持同一范围多场会话，当前选中的那场
-- 记在 qa_summary_ask_state.current_session_id）。
CREATE TABLE IF NOT EXISTS qa_sessions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    resume_id  INTEGER REFERENCES resumes(id) ON DELETE CASCADE,
    summary_id INTEGER REFERENCES knowledge_summaries(id) ON DELETE CASCADE,
    -- 知识总结问答范围：''（普通会话 / 单篇总结，单篇看 summary_id）、
    -- 'category'（某个分类下全部总结，看 scope_category_id）、'global'（全部总结）。
    scope_type        TEXT NOT NULL DEFAULT '',
    scope_category_id INTEGER REFERENCES modules(id) ON DELETE CASCADE,
    name       TEXT NOT NULL,
    -- 知识总结 AI 问答：只有「检索 / 问答」模式（answer_enabled）首轮选定后整场
    -- 会话固定；检索策略与题目数量每轮可选，这里记最近一次选择作为刷新后的
    -- 默认值（top_k 默认 TOP5）。每个范围可有多场会话，当前会话指向见
    -- qa_summary_ask_state。
    -- retrieval_mode 为空表示未选（按全文/默认）；answer_enabled=0 是检索模式，
    -- =1 是问答模式。
    retrieval_mode TEXT NOT NULL DEFAULT '',
    answer_enabled INTEGER NOT NULL DEFAULT 1,
    top_k INTEGER NOT NULL DEFAULT 5,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 知识总结「AI 问答」当前会话指针：每个范围（单篇 / 分类 / 全局）一条记录。
-- current_session_id 为空表示当前是用户刚点「新建会话」得到的空白会话
-- （旧会话仍保留在 qa_sessions 中，点一次提问后才在这里落新会话 id）。
CREATE TABLE IF NOT EXISTS qa_summary_ask_state (
    scope_type         TEXT NOT NULL,
    scope_id           INTEGER NOT NULL,
    current_session_id INTEGER REFERENCES qa_sessions(id) ON DELETE SET NULL,
    updated_at         TEXT NOT NULL,
    PRIMARY KEY (scope_type, scope_id)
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
    -- 本轮计费快照（JSON）：模型、缓存命中/未命中 token、单价、各项金额、窗口占比
    billing           TEXT NOT NULL DEFAULT '',
    -- RAG 召回题目引用（JSON）：模式、TOP-K 题目列表（含正文）与分数；全文模式为空
    recall            TEXT NOT NULL DEFAULT '',
    -- 本轮从发送到结果完全返回的耗时（毫秒，由前端计时上报/服务端兜底记录），历史消息展示用
    elapsed_ms        INTEGER NOT NULL DEFAULT 0,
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
    ms         INTEGER NOT NULL DEFAULT 0,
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

-- 知识总结的浏览历史：与 question_views 同构。打开总结详情就记一条，
-- 一篇只留一条（summary_id 主键），再次访问只刷新时间；总结删了历史跟着删。
CREATE TABLE IF NOT EXISTS summary_views (
    summary_id INTEGER PRIMARY KEY REFERENCES knowledge_summaries(id) ON DELETE CASCADE,
    viewed_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_summary_views_time ON summary_views(viewed_at DESC);

-- 知识总结 RAG：每篇总结的题目级向量缓存（bge-m3 本地编码，不调 API）。
-- vecs 是 count × dim 的 float32 拼接 BLOB；正文 hash 或模型变化即过期重算。
CREATE TABLE IF NOT EXISTS summary_rag_index (
    summary_id   INTEGER PRIMARY KEY REFERENCES knowledge_summaries(id) ON DELETE CASCADE,
    content_hash TEXT NOT NULL,
    model        TEXT NOT NULL,
    dim          INTEGER NOT NULL,
    count        INTEGER NOT NULL,
    vecs         BLOB NOT NULL,
    updated_at   TEXT NOT NULL
);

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

-- 通用键值设置：目前存相似题索引的自动维护开关、上次维护记录和垃圾箱容量
CREATE TABLE IF NOT EXISTS app_settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);

-- AI 调用流水：每一次真正打到模型/语音接口的调用记一行，用于「用量监控」。
-- 金额在写入时按 ai_prices 算好存下来，之后改单价不会改写历史账。
-- capability 是能力 key（reviewer / reference_answer / tts …），方便按功能看花在哪。
CREATE TABLE IF NOT EXISTS ai_usage (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    kind              TEXT NOT NULL DEFAULT 'chat',   -- chat | tts
    capability        TEXT NOT NULL DEFAULT '',
    model             TEXT NOT NULL DEFAULT '',
    provider          TEXT NOT NULL DEFAULT '',
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    -- 输入 token 的缓存命中 / 未命中拆分（上游未返回缓存明细时全部算未命中）
    cache_hit_tokens  INTEGER NOT NULL DEFAULT 0,
    cache_miss_tokens INTEGER NOT NULL DEFAULT 0,
    chars             INTEGER NOT NULL DEFAULT 0,
    cost              REAL NOT NULL DEFAULT 0,
    ok                INTEGER NOT NULL DEFAULT 1,
    note              TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ai_usage_created ON ai_usage(created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_ai_usage_cap ON ai_usage(capability, created_at DESC);

-- 单价表：按模型名分别填「每百万输入 token / 每百万输出 token / 每百万字符」。
-- 服务商的价会变，所以不内置猜测值，页面上按实际出现过的模型列出来让人填；
-- 没填价的调用只统计 token 和字符，金额记 0。
CREATE TABLE IF NOT EXISTS ai_prices (
    model          TEXT PRIMARY KEY,
    -- 输入分两档：缓存未命中按 input_per_1m，命中按 cache_hit_per_1m；
    -- cache_hit_per_1m 留 0 表示按未命中价计（不假设有缓存折扣）
    input_per_1m   REAL NOT NULL DEFAULT 0,
    cache_hit_per_1m REAL NOT NULL DEFAULT 0,
    output_per_1m  REAL NOT NULL DEFAULT 0,
    per_1m_chars   REAL NOT NULL DEFAULT 0,
    updated_at     TEXT NOT NULL DEFAULT ''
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

-- 提示词生成器：把一条提示词拆成若干「槽位」（slot），每个槽位下挂多个可勾选的
-- 「片段」（fragment）。用户在页面上勾选，前端按 slot.sort_order 拼成完整提示词。
-- slot.multi 决定该槽位是单选（radio）还是多选（checkbox）；slot.required 决定
-- 没选时是否在结果里留占位提示。fragment.text 是拼进提示词的实际文本，
-- fragment.label 只是勾选界面上的短标签。
-- slot.mode 决定这个槽位属于哪种静态图生成方式：'both' 两种都用，'i2i' 只在图生图出现，
-- 't2i' 只在文生图出现（文生图没有参考图，所以要多一个「角色信息」槽位）。
-- slot.medium 决定它属于静态图还是动态图：'image' 静态图，'video' 动态图（参考图生成 GIF）。
-- 动态图槽位统一存 mode='both'，靠 medium 和静态图隔开——动态图的构图、场景、画风
-- 都由第一帧参考图决定，不能复用静态图那套描述。
-- slot.module 决定它属于哪个主题模块：'' 通用，'wh40k' 战锤 40K 专用。
-- 模块槽位自成一套，只在自己的页签里出现，不跟通用槽位混拼。
CREATE TABLE IF NOT EXISTS prompt_slots (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    key        TEXT NOT NULL UNIQUE,
    label      TEXT NOT NULL,
    hint       TEXT NOT NULL DEFAULT '',
    multi      INTEGER NOT NULL DEFAULT 1,
    required   INTEGER NOT NULL DEFAULT 0,
    mode       TEXT NOT NULL DEFAULT 'both' CHECK (mode IN ('both', 'i2i', 't2i')),
    medium     TEXT NOT NULL DEFAULT 'image' CHECK (medium IN ('image', 'video')),
    module     TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

-- 片段按 slot 归属；tag 是可选的「联动归属」，比如战锤 40K 的兵种片段标着所属阵营的
-- key，前端只在对应阵营被选中时才显示它——兽人不会列出「灵能者」，泰伦不会列出「政委」。
-- 空串表示跟任何阵营都无关，永远显示。
CREATE TABLE IF NOT EXISTS prompt_fragments (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    slot_id    INTEGER NOT NULL REFERENCES prompt_slots(id) ON DELETE CASCADE,
    label      TEXT NOT NULL,
    text       TEXT NOT NULL,
    tag        TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_prompt_fragments_slot
    ON prompt_fragments(slot_id, sort_order, id);

-- 生成器里保存的「配方」：记下当时勾了哪些片段，下次一键还原。
-- picks 存 JSON 数组（fragment id 列表），不建外键——片段被删掉时配方仍能打开，
-- 只是那一项显示为已失效。
CREATE TABLE IF NOT EXISTS prompt_recipes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    picks      TEXT NOT NULL DEFAULT '[]',
    note       TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_prompt_recipes_updated
    ON prompt_recipes(updated_at DESC, id DESC);

-- 每日任务：按日期（YYYY-MM-DD）划分，每天下再按用户自定义的时间段
-- （HH:MM–HH:MM）记录内容。一个时间段一行，内容可为空；排序按开始时间、结束时间、id。
CREATE TABLE IF NOT EXISTS daily_slots (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    day        TEXT NOT NULL,
    start_time TEXT NOT NULL,
    end_time   TEXT NOT NULL,
    content    TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_daily_slots_day
    ON daily_slots(day, start_time, end_time, id);

-- 小说：一本书（novels）挂章节（novel_chapters），idx 从 1 连续递增。
-- 封面落盘 data/files/novels/<id>/，cover_path 存相对路径；
-- last_chapter_idx 记读到第几章（0 表示还没读过）。
-- shelf_id 为空表示散书（和书架同级），否则挂在某个书架下（两层结构：书架 → 小说）。
-- sort_order 是同一层里的手动排序值（根级的书架与散书共用一套序号，书架内的书再各自一套）。
CREATE TABLE IF NOT EXISTS novel_shelves (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS novels (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    title            TEXT NOT NULL,
    author           TEXT NOT NULL DEFAULT '',
    description      TEXT NOT NULL DEFAULT '',
    cover_path       TEXT NOT NULL DEFAULT '',
    cover_style      INTEGER NOT NULL DEFAULT -1,
    source_url       TEXT NOT NULL DEFAULT '',
    shelf_id         INTEGER REFERENCES novel_shelves(id) ON DELETE SET NULL,
    sort_order       INTEGER NOT NULL DEFAULT 0,
    last_chapter_idx INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_novels_source ON novels(source_url);

CREATE TABLE IF NOT EXISTS novel_chapters (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    novel_id   INTEGER NOT NULL REFERENCES novels(id) ON DELETE CASCADE,
    idx        INTEGER NOT NULL,
    title      TEXT NOT NULL,
    content    TEXT NOT NULL,
    word_count INTEGER NOT NULL DEFAULT 0,
    source_url TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (novel_id, idx)
);

-- 整本书导入任务：网页提交链接后在后台线程逐章抓取，页面按 id 轮询进度。
-- mode=skip 已存在的章节直接跳过（断点续传）；overwrite 重新抓取并更新。
-- status: pending / running / done / failed / cancelled。
CREATE TABLE IF NOT EXISTS novel_import_jobs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    url           TEXT NOT NULL,
    site_key      TEXT NOT NULL DEFAULT '',
    chapter_limit INTEGER NOT NULL DEFAULT 0,
    mode          TEXT NOT NULL DEFAULT 'skip' CHECK (mode IN ('skip', 'overwrite')),
    status        TEXT NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending', 'running', 'done', 'failed', 'cancelled')),
    title         TEXT NOT NULL DEFAULT '',
    novel_id      INTEGER REFERENCES novels(id) ON DELETE SET NULL,
    total         INTEGER NOT NULL DEFAULT 0,
    done          INTEGER NOT NULL DEFAULT 0,
    added         INTEGER NOT NULL DEFAULT 0,
    updated       INTEGER NOT NULL DEFAULT 0,
    skipped       INTEGER NOT NULL DEFAULT 0,
    failed        INTEGER NOT NULL DEFAULT 0,
    current_idx   INTEGER NOT NULL DEFAULT 0,
    current_title TEXT NOT NULL DEFAULT '',
    message       TEXT NOT NULL DEFAULT '',
    failed_detail TEXT NOT NULL DEFAULT '[]',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    finished_at   TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_novel_import_jobs_status
    ON novel_import_jobs(status, id);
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
    _migrate_question_set_sources(conn)
    _migrate_drop_default_config(conn)
    _migrate_qa_sessions_resume(conn)
    _migrate_qa_sessions_summary(conn)
    _migrate_qa_sessions_scope(conn)
    _migrate_drop_greetings(conn)
    _migrate_seed_resume_ask_config(conn)
    _migrate_chat_usage(conn)
    _migrate_ai_multi_config(conn)
    _migrate_seed_summary_ask_config(conn)
    _migrate_ai_prompt_roles(conn)
    _migrate_ai_capability_scheme(conn)
    _migrate_drop_review_evidence(conn)
    _migrate_seed_ai_prompts(conn)
    _migrate_review_core_idea(conn)
    _migrate_folder_sources_path_only(conn)
    _migrate_agent_scope_to_kb(conn)
    _migrate_agent_transcript(conn)
    _migrate_capability_tools(conn)
    _migrate_chat_reasoning(conn)
    _migrate_agent_step_ms(conn)
    _migrate_review_reasoning(conn)
    _migrate_debate_reasoning(conn)
    _migrate_seed_review_debate_config(conn)
    _migrate_prompt_slot_mode(conn)
    _migrate_prompt_slot_medium(conn)
    _migrate_prompt_slot_module(conn)
    _migrate_prompt_fragment_tag(conn)
    _migrate_gallery_content_hash(conn)
    _migrate_import_provenance(conn)
    _migrate_import_item_reference(conn)
    _migrate_seed_reference_answer_configs(conn)
    _migrate_billing(conn)
    _migrate_rag(conn)
    _migrate_ai_provider_models(conn)
    _migrate_novel_cover_style(conn)
    _migrate_novel_import_multi_site(conn)
    _migrate_novel_shelves(conn)
    _migrate_novel_sort_order(conn)


def _migrate_novel_sort_order(conn: sqlite3.Connection) -> None:
    """书架与小说补 sort_order 列；老数据首次排一次序（书架在前、散书在后）。"""
    shelf_cols = {r["name"] for r in conn.execute("PRAGMA table_info(novel_shelves)")}
    if shelf_cols and "sort_order" not in shelf_cols:
        conn.execute("ALTER TABLE novel_shelves ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0")
    novel_cols = {r["name"] for r in conn.execute("PRAGMA table_info(novels)")}
    if novel_cols and "sort_order" not in novel_cols:
        conn.execute("ALTER TABLE novels ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0")
    max_shelf = conn.execute(
        "SELECT COALESCE(MAX(sort_order), 0) AS m FROM novel_shelves"
    ).fetchone()["m"]
    max_novel = conn.execute(
        "SELECT COALESCE(MAX(sort_order), 0) AS m FROM novels"
    ).fetchone()["m"]
    if max_shelf or max_novel:
        return
    seq = 0
    shelf_ids = []
    for row in conn.execute("SELECT id FROM novel_shelves ORDER BY id").fetchall():
        seq += 10
        shelf_ids.append(row["id"])
        conn.execute("UPDATE novel_shelves SET sort_order = ? WHERE id = ?", (seq, row["id"]))
    for row in conn.execute(
        "SELECT id FROM novels WHERE shelf_id IS NULL ORDER BY updated_at DESC, id DESC"
    ).fetchall():
        seq += 10
        conn.execute("UPDATE novels SET sort_order = ? WHERE id = ?", (seq, row["id"]))
    for shelf_id in shelf_ids:
        inner = 0
        for row in conn.execute(
            "SELECT id FROM novels WHERE shelf_id = ? ORDER BY updated_at DESC, id DESC",
            (shelf_id,),
        ).fetchall():
            inner += 10
            conn.execute("UPDATE novels SET sort_order = ? WHERE id = ?", (inner, row["id"]))


def _migrate_novel_shelves(conn: sqlite3.Connection) -> None:
    """小说书架两层结构：老库 novels 补 shelf_id 列（NULL = 散书，与书架同级）。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(novels)")}
    if cols and "shelf_id" not in cols:
        conn.execute(
            "ALTER TABLE novels ADD COLUMN shelf_id INTEGER REFERENCES novel_shelves(id) "
            "ON DELETE SET NULL"
        )


def _migrate_novel_import_multi_site(conn: sqlite3.Connection) -> None:
    """导入任务补站点隔离键与章节上限列，并按 url 回填老任务的 site_key。"""
    from .novel_sources import site_key

    cols = {r["name"] for r in conn.execute("PRAGMA table_info(novel_import_jobs)")}
    if not cols:
        return
    if "site_key" not in cols:
        conn.execute("ALTER TABLE novel_import_jobs ADD COLUMN site_key TEXT NOT NULL DEFAULT ''")
    if "chapter_limit" not in cols:
        conn.execute("ALTER TABLE novel_import_jobs ADD COLUMN chapter_limit INTEGER NOT NULL DEFAULT 0")
    rows = conn.execute("SELECT id, url FROM novel_import_jobs WHERE site_key = ''").fetchall()
    for row in rows:
        conn.execute("UPDATE novel_import_jobs SET site_key = ? WHERE id = ?",
                     (site_key(row["url"]), row["id"]))


def _migrate_novel_cover_style(conn: sqlite3.Connection) -> None:
    """小说封面风格序号：-1 表示沿用按书名派生的默认风格，>=0 表示用户手选的变体。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(novels)")}
    if cols and "cover_style" not in cols:
        conn.execute("ALTER TABLE novels ADD COLUMN cover_style INTEGER NOT NULL DEFAULT -1")


def _capability_configs_use_model_ref(conn: sqlite3.Connection) -> bool:
    """ai_capability_configs 是否已是「只引用暴露模型」的新结构。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(ai_capability_configs)")}
    return "model_id" in cols


def _migrate_ai_provider_models(conn: sqlite3.Connection) -> None:
    """全局配置维护暴露模型白名单，能力配置只保存 model_id 引用。

    老结构把 provider_id / model / context_window 冗余在每个能力行里，换模型要逐个
    能力改，也允许填任意模型名。迁移时按 (provider_id, model) 去重成一条暴露模型
    （上下文取各引用里的最大值，用途根据引用它的能力判断），再把能力配置重建为
    只存 model_id 的表。已经是新结构时直接返回（幂等）。
    """
    if _capability_configs_use_model_ref(conn):
        return
    from .ai.capabilities import uses_embeddings
    from .ai.context import DEFAULT_CONTEXT_BUDGET

    provider_ids = {r["id"] for r in conn.execute("SELECT id FROM ai_providers")}
    rows = conn.execute(
        "SELECT id, capability, scheme, provider_id, model, context_window, sort_order, "
        "created_at, updated_at FROM ai_capability_configs ORDER BY sort_order, id"
    ).fetchall()

    exposed: dict[tuple[int, str], dict] = {}
    for row in rows:
        model = (row["model"] or "").strip()
        provider_id = row["provider_id"]
        if not model or provider_id not in provider_ids:
            continue
        key = (provider_id, model)
        window = max(0, int(row["context_window"] or 0))
        is_embedding = uses_embeddings(row["capability"])
        item = exposed.get(key)
        if item is None:
            exposed[key] = {
                "context_window": window,
                "has_chat": not is_embedding,
                "has_embedding": is_embedding,
                "created_at": row["created_at"] or now(),
                "updated_at": row["updated_at"] or now(),
            }
        else:
            item["context_window"] = max(item["context_window"], window)
            item["has_chat"] = item["has_chat"] or not is_embedding
            item["has_embedding"] = item["has_embedding"] or is_embedding
            if row["created_at"] and (not item["created_at"] or row["created_at"] < item["created_at"]):
                item["created_at"] = row["created_at"]
            if row["updated_at"] and row["updated_at"] > item["updated_at"]:
                item["updated_at"] = row["updated_at"]

    id_map: dict[tuple[int, str], int] = {}
    for (provider_id, model), item in exposed.items():
        kind = "embedding" if item["has_embedding"] and not item["has_chat"] else "chat"
        context = item["context_window"] or DEFAULT_CONTEXT_BUDGET
        new_id = conn.execute(
            "INSERT INTO ai_provider_models "
            "(provider_id, model, kind, context_window, note, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, '', ?, ?)",
            (provider_id, model, kind, context,
             item["created_at"], item["updated_at"]),
        ).lastrowid
        id_map[(provider_id, model)] = new_id

    conn.execute("""
        CREATE TABLE ai_capability_configs_new (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            capability TEXT NOT NULL,
            scheme     TEXT NOT NULL DEFAULT 'default',
            model_id   INTEGER NOT NULL REFERENCES ai_provider_models(id) ON DELETE CASCADE,
            sort_order INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    for row in rows:
        model = (row["model"] or "").strip()
        model_id = id_map.get((row["provider_id"], model))
        if model_id is None:
            continue
        conn.execute(
            "INSERT INTO ai_capability_configs_new "
            "(id, capability, scheme, model_id, sort_order, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (row["id"], row["capability"], row["scheme"], model_id,
             row["sort_order"], row["created_at"], row["updated_at"]),
        )
    conn.execute("DROP TABLE ai_capability_configs")
    conn.execute("ALTER TABLE ai_capability_configs_new RENAME TO ai_capability_configs")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ai_capability_configs_cap "
        "ON ai_capability_configs(capability, sort_order, id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ai_capability_configs_scheme "
        "ON ai_capability_configs(capability, scheme, sort_order, id)"
    )


def _migrate_rag(conn: sqlite3.Connection) -> None:
    """知识总结 RAG：qa_sessions 补召回模式/回答开关列，qa_chat_messages 补召回引用列。

    老库补默认值即可：已有会话 retrieval_mode 为空、answer_enabled=1，页面按
    「全文召回 + 回答」锁定处理；历史消息 recall 为空不渲染引用块。
    """
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(qa_sessions)")}
    if cols:
        if "retrieval_mode" not in cols:
            conn.execute(
                "ALTER TABLE qa_sessions ADD COLUMN retrieval_mode TEXT NOT NULL DEFAULT ''"
            )
        if "answer_enabled" not in cols:
            conn.execute(
                "ALTER TABLE qa_sessions ADD COLUMN answer_enabled INTEGER NOT NULL DEFAULT 1"
            )
        if "top_k" not in cols:
            conn.execute(
                "ALTER TABLE qa_sessions ADD COLUMN top_k INTEGER NOT NULL DEFAULT 5"
            )
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(qa_chat_messages)")}
    if cols and "recall" not in cols:
        conn.execute(
            "ALTER TABLE qa_chat_messages ADD COLUMN recall TEXT NOT NULL DEFAULT ''"
        )
    if cols and "elapsed_ms" not in cols:
        conn.execute(
            "ALTER TABLE qa_chat_messages ADD COLUMN elapsed_ms INTEGER NOT NULL DEFAULT 0"
        )


def _migrate_billing(conn: sqlite3.Connection) -> None:
    """计费统计：用量流水补缓存命中/未命中列，单价表补缓存命中价，聊天消息补计费快照列。

    老库补默认值即可：历史消息 billing 为空时页面按当前单价估算，
    历史用量记录的缓存命中为 0（全部按未命中价计），与升级前金额口径一致。
    """
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(ai_usage)")}
    if cols:
        if "cache_hit_tokens" not in cols:
            conn.execute(
                "ALTER TABLE ai_usage ADD COLUMN cache_hit_tokens INTEGER NOT NULL DEFAULT 0"
            )
        if "cache_miss_tokens" not in cols:
            conn.execute(
                "ALTER TABLE ai_usage ADD COLUMN cache_miss_tokens INTEGER NOT NULL DEFAULT 0"
            )
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(ai_prices)")}
    if cols and "cache_hit_per_1m" not in cols:
        conn.execute(
            "ALTER TABLE ai_prices ADD COLUMN cache_hit_per_1m REAL NOT NULL DEFAULT 0"
        )
    for table in ("qa_chat_messages", "resume_chat_messages"):
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if cols and "billing" not in cols:
            conn.execute(
                f"ALTER TABLE {table} ADD COLUMN billing TEXT NOT NULL DEFAULT ''"
            )


def _migrate_import_item_reference(conn: sqlite3.Connection) -> None:
    """审批条目加一列「参考答案」：老库补空串，等于这批提交都没带参考答案。

    新库由 SCHEMA 直接带上这一列，这里只处理老库。空串入库时不写
    reference_answers，题目照旧只有回答，行为与升级前一致。
    """
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(import_items)")}
    if cols and "reference" not in cols:
        conn.execute(
            "ALTER TABLE import_items ADD COLUMN reference TEXT NOT NULL DEFAULT ''"
        )


def _migrate_seed_reference_answer_configs(conn: sqlite3.Connection) -> None:
    """「AI 参考答案」和「AI 参考答案辩论」首次出现时，各复制一份相邻能力的配置。

    参考答案和评审、参考答案辩论和评审辩论是同两个场景的邻居，用户不该为了
    点一次「生成参考答案」再去配置页配一遍模型。只在对应能力还没有任何配置行时
    复制一次；此后各能力的配置完全独立，改哪个都不影响另一个。
    """
    pairs = {
        # 参考答案生成 从 AI 评审 抄
        "reference_answer": "reviewer",
        # 参考答案辩论 从 评审辩论 抄
        "reference_answer_debate": "review_debate",
    }
    if _capability_configs_use_model_ref(conn):
        return   # 已迁移到 model_id 引用结构，旧字段不再存在
    ts = now()
    for capability, source_capability in pairs.items():
        if conn.execute(
            "SELECT 1 FROM ai_capability_configs WHERE capability = ?", (capability,)
        ).fetchone():
            continue
        row = conn.execute(
            "SELECT active_scheme FROM ai_capability_settings WHERE capability = ?",
            (source_capability,),
        ).fetchone()
        scheme = (row["active_scheme"] if row is not None else "") or "default"
        src = conn.execute(
            "SELECT provider_id, model, context_window, sort_order "
            "FROM ai_capability_configs WHERE capability = ? AND scheme = ? "
            "ORDER BY sort_order, id",
            (source_capability, scheme),
        ).fetchall()
        for item in src:
            conn.execute(
                "INSERT INTO ai_capability_configs "
                "(capability, scheme, provider_id, model, context_window, sort_order, "
                " created_at, updated_at) VALUES (?, 'default', ?, ?, ?, ?, ?, ?)",
                (capability, item["provider_id"], item["model"],
                 item["context_window"], item["sort_order"], ts, ts),
            )


def _migrate_import_provenance(conn: sqlite3.Connection) -> None:
    """MCP 提交来源：给审批批次和知识总结补 agent/model 列。

    老库没有这两列，补上后默认空串；页面把空串显示成「未记录」，不影响已有数据。
    新库由 SCHEMA 直接带上这两列，这里只处理老库。
    """
    for table in ("import_batches", "knowledge_summaries"):
        cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if not cols:
            continue
        for name in ("agent", "model"):
            if name not in cols:
                conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN {name} TEXT NOT NULL DEFAULT ''"
                )


def _migrate_gallery_content_hash(conn: sqlite3.Connection) -> None:
    """图库上传幂等：给 gallery_images 补 content_hash 列、回填，并建唯一索引。

    老库没有这一列，回填时按落盘原文件算 SHA-256。文件已经不在的（被手工删过）
    留空串——空串不参与唯一索引，不会互相冲突，也就不会让建索引失败。

    唯一索引必须等补列和回填都做完再建：老库里若已有内容重复的图，
    回填时每组只给第一条写哈希，其余留空串，这样索引一定建得起来。
    """
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(gallery_images)")}
    if not cols:
        return
    if "content_hash" not in cols:
        conn.execute(
            "ALTER TABLE gallery_images ADD COLUMN content_hash TEXT NOT NULL DEFAULT ''"
        )

    rows = conn.execute(
        "SELECT id, category_id, file_path FROM gallery_images "
        "WHERE content_hash = '' ORDER BY id"
    ).fetchall()
    if rows:
        import hashlib

        seen: set[tuple[int, str]] = set()
        for row in rows:
            path = ROOT / row["file_path"]
            try:
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                continue
            key = (row["category_id"], digest)
            if key in seen:
                continue
            seen.add(key)
            conn.execute(
                "UPDATE gallery_images SET content_hash = ? WHERE id = ?",
                (digest, row["id"]),
            )

    # 上传幂等：同一分类里内容完全相同的图片只允许存在一条。
    # 连点上传时多个请求并发到达，「先查后插」会一起通过检查然后各插一条，
    # 靠这个唯一索引在数据库层兜底。空串不参与约束（读不到文件的那几行）。
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_gallery_images_hash "
        "ON gallery_images(category_id, content_hash) WHERE content_hash != ''"
    )


def _migrate_prompt_slot_mode(conn: sqlite3.Connection) -> None:
    """提示词生成器加「生成方式」：老库里 prompt_slots 没有 mode 列时补上。

    老数据一律算 'both'（两种方式都显示），这样升级后原来的槽位不会凭空消失。
    """
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(prompt_slots)")}
    if not cols or "mode" in cols:
        return
    conn.execute(
        "ALTER TABLE prompt_slots ADD COLUMN mode TEXT NOT NULL DEFAULT 'both'"
    )


def _migrate_prompt_slot_medium(conn: sqlite3.Connection) -> None:
    """提示词生成器加「动态图」：老库里 prompt_slots 没有 medium 列时补上。

    老数据一律算 'image'（静态图），这样升级后原来的槽位不会跑到动态图页签里。
    新库由 SCHEMA 直接带上这一列，这里只处理老库。
    """
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(prompt_slots)")}
    if not cols or "medium" in cols:
        return
    conn.execute(
        "ALTER TABLE prompt_slots ADD COLUMN medium TEXT NOT NULL DEFAULT 'image'"
    )


def _migrate_prompt_slot_module(conn: sqlite3.Connection) -> None:
    """提示词生成器加「主题模块」：老库里 prompt_slots 没有 module 列时补上。

    老数据一律算 ''（通用模块），这样升级后原来的槽位仍然留在通用页签里，
    不会被误认成战锤 40K 的专用槽位。新库由 SCHEMA 直接带上这一列。
    """
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(prompt_slots)")}
    if not cols or "module" in cols:
        return
    conn.execute(
        "ALTER TABLE prompt_slots ADD COLUMN module TEXT NOT NULL DEFAULT ''"
    )


def _migrate_prompt_fragment_tag(conn: sqlite3.Connection) -> None:
    """提示词生成器加「片段联动归属」：老库里 prompt_fragments 没有 tag 列时补上。

    老片段一律算 ''（跟任何阵营无关），行为跟升级前完全一样。
    """
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(prompt_fragments)")}
    if not cols or "tag" in cols:
        return
    conn.execute(
        "ALTER TABLE prompt_fragments ADD COLUMN tag TEXT NOT NULL DEFAULT ''"
    )


def _migrate_seed_review_debate_config(conn: sqlite3.Connection) -> None:
    """「AI 评审辩论」首次出现时，从 AI 评审当前方案的 API 配置复制一份。

    辩论和评审是同一个场景的两半，用户不该为了点「辩论」再去配置页配一遍模型。
    只在 review_debate 还没有任何配置行时复制一次；此后两个能力的配置完全独立，
    在「AI 配置」页改哪个都不影响另一个。
    """
    if _capability_configs_use_model_ref(conn):
        return   # 已迁移到 model_id 引用结构，旧字段不再存在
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


def _migrate_agent_step_ms(conn: sqlite3.Connection) -> None:
    """工具轨迹补一列耗时（毫秒）：页面按「它查了什么、花了多久」展示。

    老库补 0 即可——界面上耗时为 0 就不显示，历史轨迹的其余部分不受影响。
    """
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(agent_steps)")}
    if cols and "ms" not in cols:
        conn.execute("ALTER TABLE agent_steps ADD COLUMN ms INTEGER NOT NULL DEFAULT 0")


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
    if _capability_configs_use_model_ref(conn):
        return   # 已迁移到 model_id 引用结构，旧字段不再存在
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


def _migrate_drop_review_evidence(conn: sqlite3.Connection) -> None:
    """逐点判定（两步逐点评分）下线：清掉它的数据、字段和配置。

    这套方案已经不用了，留着只会让每次改评审都得同时维护两条链路。一次性
    （PRAGMA user_version=4 守卫）处理干净：

    - 删参考缓存表 review_references（标准回答 + 要点清单 + 指纹）；
    - 删 reviews / review_versions 里只服务该方案的列：key_points / judgments /
      score_reason / expression / scheme；
    - 提示词收敛成单方案：保留当前激活的那份 legacy 提示词（用户可能改过），
      删掉其余 reviewer 提示词；没有就交给 _migrate_seed_ai_prompts 从文件种；
    - 清掉 reviewer 的 active_scheme，API 配置的 scheme 统一改成 default。
    """
    if conn.execute("PRAGMA user_version").fetchone()[0] >= 4:
        return
    conn.execute("DROP TABLE IF EXISTS review_references")
    for table in ("reviews", "review_versions"):
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name in ("key_points", "judgments", "score_reason", "expression", "scheme"):
            if name in cols:
                conn.execute(f"ALTER TABLE {table} DROP COLUMN {name}")

    # 先全部停用再删，避免唯一索引（capability, scheme, role）在改成 default 时冲突
    conn.execute("UPDATE ai_prompts SET is_active = 0 WHERE capability = 'reviewer'")
    rows = conn.execute(
        "SELECT id, scheme, role, content FROM ai_prompts WHERE capability = 'reviewer' "
        "ORDER BY id"
    ).fetchall()
    keep_id = None
    for row in rows:
        if row["scheme"] == "legacy" and row["role"] == "default":
            keep_id = row["id"]
    conn.execute(
        "DELETE FROM ai_prompts WHERE capability = 'reviewer' AND id != ?",
        (keep_id if keep_id is not None else -1,),
    )
    if keep_id is not None:
        conn.execute(
            "UPDATE ai_prompts SET scheme = 'default', role = 'default', name = '默认', "
            "is_active = 1, updated_at = ? WHERE id = ?",
            (now(), keep_id),
        )

    # 辩论提示词里原来讲逐点判定的段落一并换掉（只认旧种子，用户改过的不动）
    debate = conn.execute(
        "SELECT id, content FROM ai_prompts WHERE capability = 'review_debate' AND is_active = 1"
    ).fetchone()
    if debate is not None and ("judgments" in (debate["content"] or "")
                               or "key_points" in (debate["content"] or "")):
        try:
            content = (ROOT / "app" / "prompts" / "review_debate.md").read_text(
                encoding="utf-8").strip()
        except OSError:
            content = ""
        if content:
            conn.execute("UPDATE ai_prompts SET content = ?, updated_at = ? WHERE id = ?",
                         (content, now(), debate["id"]))

    conn.execute("DELETE FROM ai_capability_settings WHERE capability = 'reviewer'")
    conn.execute(
        "UPDATE ai_capability_configs SET scheme = 'default' WHERE capability = 'reviewer'"
    )
    conn.execute("PRAGMA user_version = 4")


def _migrate_seed_ai_prompts(conn: sqlite3.Connection) -> None:
    """把 prompts/*.md 按能力种进数据库（文件名 = capability，单方案 default）。

    每个能力只种一次：库里已有该能力的提示词就不再覆盖，用户改过的内容保留。
    """
    prompts_dir = ROOT / "app" / "prompts"
    if not prompts_dir.is_dir():
        return
    for path in sorted(prompts_dir.glob("*.md")):
        capability = path.stem
        rows = conn.execute(
            "SELECT id, is_active FROM ai_prompts "
            "WHERE capability = ? AND scheme = 'default' AND role = 'default' ORDER BY id",
            (capability,),
        ).fetchall()
        if rows:
            if not any(r["is_active"] for r in rows):
                conn.execute(
                    "UPDATE ai_prompts SET is_active = 1, updated_at = ? WHERE id = ?",
                    (now(), rows[0]["id"]),
                )
            continue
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
            "VALUES (?, 'default', 'default', '默认', ?, 1, ?, ?)",
            (capability, content, ts, ts),
        )


def _migrate_review_core_idea(conn: sqlite3.Connection) -> None:
    """评审补一列「核心思路」（标准回答的速记骨架）。

    老库补齐空字符串即可——核心思路为空时详情页不渲染这一块，历史评审不受影响；
    AI 没给或用户自定义提示词没要求这个字段时也允许为空，只退化成一个没有速记的评审。
    """
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(reviews)")}
    if cols and "core_idea" not in cols:
        conn.execute("ALTER TABLE reviews ADD COLUMN core_idea TEXT NOT NULL DEFAULT ''")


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


def _migrate_qa_sessions_scope(conn: sqlite3.Connection) -> None:
    """qa_sessions 补上知识总结分类 / 全局问答范围字段与唯一索引。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(qa_sessions)")}
    if not cols:
        return
    if "scope_type" not in cols:
        conn.execute(
            "ALTER TABLE qa_sessions ADD COLUMN scope_type TEXT NOT NULL DEFAULT ''"
        )
    if "scope_category_id" not in cols:
        conn.execute(
            "ALTER TABLE qa_sessions ADD COLUMN scope_category_id "
            "INTEGER REFERENCES modules(id) ON DELETE CASCADE"
        )
    # 知识总结 AI 问答支持同一范围多场会话（「新建会话」保留旧会话），
    # 旧库曾限制每范围至多一场，这里移除唯一索引，改为普通查询索引。
    conn.execute("DROP INDEX IF EXISTS idx_qa_sessions_scope_category")
    conn.execute("DROP INDEX IF EXISTS idx_qa_sessions_scope_global")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_qa_sessions_multi_category "
        "ON qa_sessions(scope_type, scope_category_id, updated_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_qa_sessions_multi_global "
        "ON qa_sessions(scope_type, updated_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_qa_sessions_multi_summary "
        "ON qa_sessions(summary_id, updated_at)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS qa_summary_ask_state ("
        "scope_type TEXT NOT NULL, "
        "scope_id INTEGER NOT NULL, "
        "current_session_id INTEGER REFERENCES qa_sessions(id) ON DELETE SET NULL, "
        "updated_at TEXT NOT NULL, "
        "PRIMARY KEY (scope_type, scope_id))"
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
    if _capability_configs_use_model_ref(conn):
        return   # 已迁移到 model_id 引用结构，旧字段不再存在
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


def _migrate_question_set_sources(conn: sqlite3.Connection) -> None:
    """旧库的 question_sets 补上来源字段（旧清单为空，页面显示「未记录」）。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(question_sets)")}
    for name, ddl in (
        ("source_type", "TEXT NOT NULL DEFAULT ''"),
        ("source_url", "TEXT NOT NULL DEFAULT ''"),
        ("source_text", "TEXT NOT NULL DEFAULT ''"),
        ("source_images", "TEXT NOT NULL DEFAULT '[]'"),
    ):
        if name not in cols:
            conn.execute(f"ALTER TABLE question_sets ADD COLUMN {name} {ddl}")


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
