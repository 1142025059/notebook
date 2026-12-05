# Notebook

AI 赋能的面试知识问答平台。本地优先，数据存在本地 SQLite，浏览器访问，无需账号和部署。

## 运行

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows
pip install -r requirements.txt

dev.bat start    :: 启动 API + MCP 两个后台进程（重复启动有提示）
dev.bat stop     :: 停止
dev.bat status   :: 查看两个服务的 PID、端口、内存占用
dev.bat restart  :: 重启
```

API 以隐藏后台进程运行，日志在 `data\uvicorn.log` / `data\uvicorn.err.log`；MCP 服务日志在 `data\mcp.log` / `data\mcp.err.log`（`data/` 不入库）。API 带 `--reload`，MCP 不热重载，改 MCP 代码后用 `dev.bat restart`。不用后台方式的话，也可以手动运行 `uvicorn app.main:app --reload --port 8000 --log-config logging.json`，或 `python -m mcp_server`。

打开 http://127.0.0.1:8000 。数据库文件在 `data/notebook.db`，首次启动自动建表。MCP 端点默认是 http://127.0.0.1:8765/mcp 。

## MCP 服务

`mcp_server/` 是独立的 HTTP MCP 服务（独立进程、独立端口），只调用后端 `/api/v1`，不直接接触 SQLite。`dev.bat start` 会同时启动 API（8000）和 MCP（8765）。

- 端点：`http://127.0.0.1:8765/mcp`
- 工具：`list_categories`、`stage_questions`、`stage_summaries`、`get_import_status`、`search_questions`、`get_question`、`search_summaries`、`get_summary`
- **MCP 只能 stage 待审批批次，不能直接入库**；真正入库必须由用户在网页审批。
- ZCode 的 workspace 配置已写在 `.zcode/config.json`：

```json
{
  "mcp": {
    "servers": {
      "notebook": {
        "type": "http",
        "url": "http://127.0.0.1:8765/mcp",
        "timeoutMs": 30000
      }
    }
  }
}
```

其他 agent 如果支持 HTTP MCP，填同一个 URL；如果只支持 stdio，需要另加 stdio 入口。当前配置只绑 `127.0.0.1`，没有 token，仅适合本机使用。

使用流程：Agent 调 `stage_questions` / `stage_summaries` → 返回 `approval_url` → 用户打开首页「审批列表」或该链接 → 逐条修改 / 删除 / 入库，或整批入库 / 驳回。

## 界面结构

目前有题库、知识总结、知识问答、知识问答 Agent、简历问答、知识库、图库等模块，对应左侧边栏入口。

- **知识问答（首页）**：以方块网格展示全部分类（Redis、MySQL、操作系统…），每块显示题量与掌握情况，点进去是该分类的题目列表。分类的改名、删除在方块右上角（悬停出现），新建分类是网格末尾的虚线方块，没有独立的「分类管理」区。标题旁的「总览」「导出」小按钮：总览集中维护跨分类题目，导出把整库备份成 `notebook_年月日时分秒.db` 存到本地选定位置。
- **分类页**：该分类下的题目，可按状态切换、按题干搜索。
- **总览**：标题右边的小按钮进入，所有分类的题目放在一起，按状态筛选、搜索，适合集中维护和跨分类复习。它不占侧栏导航，也不占分类网格。
- **知识库**：与知识问答共用同一套分类（Redis、MySQL…），首页同样是分类方块网格，每块显示该分类的知识份数与解析状态（已解析 / 失败），支持拖拽换位（两边顺序一致）。点进**分类页**看该分类的知识列表，**总览**（标题旁小按钮）跨分类集中管理；来源可关联分类也可不关联。三种来源：上传 PDF（原文件落盘 `data/files/knowledge/<id>/`，库里存相对路径）、添加网页 URL（添加时抓一次正文，失败不影响保存，可稍后「重新解析」）、添加本地文件夹（可点「浏览…」在本地目录弹窗里逐层选择，**只登记绝对路径**，不复制、不预先读取、不聚合内容——目录可能几万个文件，读成一段文本既装不下也没意义，真正要用时由「知识问答 Agent」现场检索，自动跳过 node_modules、.git 等）。PDF / 网页解析出的纯文本供预览与检索；解析失败时来源保留，行内显示原因，可一键重试。
- **知识问答 Agent**：和「知识问答」并列的第二条问答链路，区别在取数方式——知识问答把材料全量塞进上下文，这里上下文里只有模型本次主动读到的片段。每轮它先判断问题要不要查资料：涉及源码/文档/简历的具体细节就去知识库里 `list_files`（看目录结构）、`grep`（先列「文件+命中次数」定性，再列「行号+该行」定位）、`read`（带行号分页精读）；纯通用知识直接答，不为了显得勤快而乱搜。查不到就明说「知识库里没搜到（关键词：…）」，再退回通用知识并标注哪部分是库里的、哪部分是推断。一轮最多 6 次工具调用，到顶强制收尾；回答要求标注「来源·路径:行号」出处；对话按**完整 transcript** 存：user / assistant / tool 三种消息连同 tool_calls 一起落库，下一轮提问整段重放（与 Codex、Claude Code 一致），所以追问能直接引用上一轮读到的代码，不必重新检索；超预算时先压缩旧工具输出（保留开头），再从最早整轮丢弃——按轮丢弃才能保证 tool_calls 与 tool 消息成对。轨迹摘要另存 `agent_steps`，页面上折叠在回答上方可回看；「查看上下文」可核对真正发出去的 messages。工具只读、路径必须落在该来源目录内，不写文件也不执行命令。
- **图库**：按场景、角色、物品三大类归档图片；每个大类内部可按名称创建分类，分类页展示缩略图网格，支持多图上传、原图查看和删除。点击缩略图/原图进入全屏预览，可滚轮缩放、拖动查看、双击放大。图片原图和缩略图落盘在 `data/files/gallery/<id>/`，SQLite 只存元数据和相对路径；现有 `.db` 导出不包含图片文件。
- **知识总结**：与题库共用分类，条目是「标题 + Markdown 正文」，适合 Agent 或人工沉淀技术/实践文章。分类网格 → 分类列表 → 详情，支持新建、编辑、删除和标题/正文搜索；与「知识库」的 PDF/网页/文件夹来源相互独立。详情页正文下方是**AI 问答**：以这一篇的全文为上下文，追问原理、要例子、让它检查理解，回答流式输出、多轮追问带全部历史；每篇总结一条独立会话（`qa_sessions.summary_id`），不进「知识问答」列表，也不往题库塞草稿。顶部「问 AI」直接跳到问答框。
- **垃圾箱**：题目和知识总结删除后先进这里，可以恢复；在垃圾箱里再删一次才是彻底删除。默认容量 50 项（页面上可改，范围 1–500），列表显示类型、标题、原分类和删除时间。恢复题目时回答、评审、版本、辩论和浏览记录一起还原（原 id 还空着就复用，简历 / 知识问答里指向它的草稿会自动接回来）；恢复知识总结时它的「AI 问答」会话也一起回来；原分类已被删掉则落到「未分类」。**垃圾箱满了以后，删除不再进垃圾箱**：删除前的确认弹窗会明确写「垃圾箱已满（n/50），继续删除会直接彻底删除」，服务端也按同样口径执行，回执里会说明是进了垃圾箱还是被直接删除。清空清单时勾选「连同删除题目」也走同一条路径，逐道进垃圾箱，超出的直接彻底删除。
- **审批列表**：题库首页「随机抽题」左边、知识总结首页「新建总结」左边都有入口，集中展示 Agent 通过 MCP 提交的题目/知识总结批次。每条支持保存修改、删除、入库，也可以整批入库或驳回；审批通过后才写入正式题库/总结库。

新建题目是批量录入：一行一道题，选分类、填题干，可增删行（至少保留一行），底部「批量创建全部题目」一次提交；题干为空会拦住整批创建。从分类页进入时分类已固定，表单里不再显示分类选择。新建的题目状态一律是「正常」。

状态切换、编辑、删除都放在**题目列表每一行的信息行后面**：每行先显示分类（总览页）与创建 / 更新时间的行尾，右侧是三个状态按钮加「编辑」「删除」。操作完成后回到当前列表并保留原来的筛选和搜索条件。题目详情页只用来读题干、看评审。**相似题**：详情页「删除」左边的按钮，点了才去后端取同分类 Top5，结果在右侧边栏展示，不点不发请求、不占宽度；每行标「疑似重复 / 同知识点 / 弱相关」并显示字面分与语义分，便于判断该不该合并。索引的覆盖情况和维护入口在「题库 → 相似题检索」（向量模型也在这个页面里选，只引用「AI 配置 → 全局配置」里的地址 / Key）。**我的回答和评审各有展示 / 编辑两种状态**：默认是渲染后的展示态（阅读舒服），点「编辑回答 / 编辑评审 / 写回答 / 填写评审」进入编辑态，保存或取消后回到展示态。编辑态是「左源码 / 右实时预览」的分屏编辑器：左边直接改 Markdown，右边用和展示态同一个渲染函数（`/markdown/preview`）出效果，工具栏提供标题、加粗、列表、代码块、表格和全屏。**我的回答是「所写即所得」**：输入停顿 800ms 就直接写进正式回答，状态行显示「已保存 05:34」，点「返回 / 完成」会先等最后一次写入落库；清空内容即删除这份回答，没有单独的草稿层。**回答版本**：展示态「编辑回答」左边和编辑态按钮组里都有「持久化回答」，点一次就把当前回答整段存成一个只读版本——版本与回答解耦，之后怎么改回答都不影响它，它本身也不能被修改。回答卡片下方按 v1、v2… 倒序列出所有版本，可展开看原文、用「覆盖当前回答」把内容写回当前回答（版本原样保留，可反复覆盖），或直接删除；内容与最新版本一致时不会重复记录。**评审版本**同理：展示态「编辑评审」左边和编辑态按钮组里都有「持久化评审」，快照存的是整份评审（评分、评价、标准回答、核心思路，连 AI 逐点判定、算分依据、思考过程一起存），所以用「覆盖当前评审」写回来时分数和评分依据不会互相矛盾；版本同样只读、只能删除或用来覆盖。编辑态点持久化会先按人工保存的口径把正在写的内容落库再快照，存完留在编辑态继续写（评审的评分是必填项，没选分数会提示先选）。每次操作的结果由页面顶部的一句话回执说明。评审、题目编辑、知识总结、审批条目这类多字段表单仍用浏览器本地草稿兜底（评分这种必填项没法先存半份），刷新或误关后可恢复。保存时自动剔除删光文字后的空标题行，编辑器高度随内容自动增长。

所有改动已有数据的操作都会在提交前弹确认：分类改名 / 删除、题目编辑保存、状态切换、删除题目、删除知识总结、垃圾箱里的恢复 / 彻底删除 / 清空、覆盖已保存的回答（含用版本覆盖）、删除回答版本、用版本覆盖评审、删除评审版本、AI 填入评审。创建类操作不弹确认。删除题目 / 知识总结的确认文案跟着垃圾箱的空位走：还有空位就说「会放进垃圾箱，可以恢复」，满了则明确提示「继续删除会直接彻底删除，无法恢复」。

## 已确定的方向

| 决策 | 结论 |
|---|---|
| 技术栈 | Python：FastAPI + Jinja2 + SQLite（标准库 sqlite3，不用 ORM） |
| AI 调用 | 只由用户主动点击触发。录入题目、保存回答、切换状态都不调用 AI |
| 知识库存储 | 元数据进 SQLite；PDF 原文件放文件系统（`data/files/`）；URL 与文件夹只存地址，文件夹不预读内容，由 Agent 现场检索 |
| 题目状态 | 正常（默认，无状态）/ 已掌握（不再翻看）/ 错题（需要加强） |

## 数据模型

| 表 | 作用 | 关键字段 |
|---|---|---|
| `modules` | 分类：Redis、MySQL、操作系统等（表名沿用 module） | `name` 唯一 |
| `questions` | 题目 | `module_id`、`title`（Markdown 题干）、`status` |
| `answers` | 题目对应的回答，一题一份，可反复修改 | `question_id`（唯一）、`content`、`updated_at` |
| `answer_versions` | 回答版本：用户主动「持久化回答」时留下的只读快照，与回答解耦，只能删除或用它覆盖当前回答 | `question_id`、`content`、`created_at` |
| `reviews` | 评审（挂在题目上，AI 填入或人工填写，可随时编辑；无回答也可先填标准回答） | `question_id`、`score`(0-5)、`comment`、`standard_answer`、`core_idea`、`key_points`、`judgments`、`score_reason`、`expression`、`scheme`、`reviewed_answer_updated_at`、`model` |
| `review_versions` | 评审版本：用户主动「持久化评审」时留下的只读快照，整份评审一起存（含逐点判定与思考过程），与评审解耦，只能删除或用它覆盖当前评审 | `question_id`、`score`、`comment`、`standard_answer`、`core_idea`、`key_points`、`judgments`、`score_reason`、`expression`、`scheme`、`reasoning`、`reviewed_answer_updated_at`、`provider`、`model`、`created_at` |
| `review_references` | 评审参考缓存：标准回答 + 核心思路 + 要点清单，按题目复用，保证多次评审基准一致 | `question_id`（唯一）、`standard_answer`、`key_points`、`core_idea`、`fingerprint`、`model` |
| `review_debates` | 评审辩论记录：用户对已有评审提问 / 质疑，AI 给出结论 | `question_id`、`role`(user/assistant)、`content`、`verdict`(explain/accept/reject)、`changed`、`model`、`reasoning` |
| `question_keyword_index` | 相似题关键词索引：一题一行，存题干解析结果（实体 / 限定词 / 问法）与题干指纹，纯本地可重建 | `question_id`（主键）、`module_id`、`title_hash`、`tokens` |
| `question_vector_index` | 相似题语义索引：题干向量，float32 存 BLOB | `question_id`（主键）、`module_id`、`title_hash`、`model`、`dim`、`vec` |
| `app_settings` | 通用键值设置：相似题索引的自动入库开关、最近维护记录、垃圾箱容量 | `key`（主键）、`value` |
| `trash_items` | 垃圾箱：删除的题目 / 知识总结的整份快照，可恢复；满了以后删除直接彻底删除，不再进这里 | `kind`(question/summary)、`target_id`（删除前主键）、`title`、`category`、`payload`（JSON 快照）、`deleted_at` |
| `knowledge_sources` | 知识库来源：PDF / 网页 / 文件夹 | `source_type`、`uri` / `file_path`、`content`（解析文本）、`meta`、`status`(ready/failed) |
| `knowledge_summaries` | 知识总结文章（标题 + Markdown 正文） | `module_id`、`title`、`content`、`source` |
| `import_batches` | MCP/外部提交的待审批批次 | `kind`(question/summary)、`default_category_id`、`label`、`fingerprint`、`status`(pending/completed/rejected) |
| `import_items` | 待审批条目，逐条修改/入库/删除 | `batch_id`、`category_id`、`title`、`content`、`status`(pending/approved/skipped)、`target_id` |
| `gallery_categories` | 图库内部分类 | `group_key`(scene/character/item)、`name`（同组唯一） |
| `gallery_images` | 图库图片元数据 | `category_id`、`file_path`、`thumb_path`、`original_name`、`mime`、`size`、`width`、`height` |
| `agent_sessions` | 知识问答 Agent 会话（检索范围始终是整个知识库） | `name` |
| `agent_messages` | Agent 的完整 transcript（含工具调用与结果），下一轮整段重放 | `session_id`、`role`(user/assistant/tool)、`content`、`tool_calls`、`tool_call_id`、tokens |
| `agent_steps` | Agent 每轮的工具调用轨迹（供回看与排查） | `message_id`、`seq`、`tool`、`args`、`ok`、`result` |

设计要点：

- 回答与评审相互独立：保存回答不会清除评审；没有回答也可以先填评审（如标准回答）。评审记录它针对的回答版本（`reviewed_answer_updated_at`），与回答的 `updated_at` 不一致时详情页提示「评审可能过时」，为空表示评审未针对任何回答；是否更新（人工微调或 AI 重新填入）由用户决定。回答内容没变时不会刷新修改时间，避免误报过时。
- AI 评审附带逐点判定证据（`key_points` + `judgments` + `score_reason`），详情页可展开查看每个要点是「已覆盖 / 部分覆盖 / 答错 / 缺失」以及引用的原文；人工改分时证据会清空，避免分数和依据不一致。
- 题目列表只展示分类、创建时间、更新时间，以及行尾的状态 / 编辑 / 删除操作。没有描述、标签这类附加信息。
- 空分类才能删除；删除题目会把题目连同回答、评审、版本、辩论和浏览记录整份快照进垃圾箱（可恢复），在垃圾箱里再删才是彻底删除。删除分类时还会检查知识总结和待审批条目，避免留下孤儿数据。
- MCP 只能创建待审批批次；审批入库后才写入正式表。同一内容重复 stage 会复用现有 pending 批次（`fingerprint`），审批动作按条目状态幂等，不会重复入库。
- 知识总结与题库共用 `modules` 分类；分类重命名/删除在题库首页统一管理。
- 图库图片原图/缩略图落盘，SQLite 存路径和尺寸；删除图片会同步删除文件，删除分类前必须先清空图片。现有 `.db` 导出不包含图库文件。

## 目录结构

app/
  main.py            路由与页面
  api.py             /api/v1 JSON API（MCP 调用）
  questions.py       题目/分类/清单共享 service
  summaries.py       知识总结 service
  gallery.py         图库 service（图片落盘、Pillow 缩略图、分类/图片 CRUD）
  trash.py           垃圾箱 service（删除快照、恢复、彻底删除、容量）
  imports.py         待审批批次与入库 service
  db.py              SQLite 连接、建表语句、事务
  knowledge.py       知识库内容解析：PDF 文本、网页正文、文件夹聚合
  render.py          Markdown 渲染（markdown-it-py）、标题提取
  ai/llm.py          通用 LLM 客户端（.env 配置，OpenAI 兼容接口）
  ai/importer.py     AI 一键导入：面经拆题与分类映射（一次性解析，单次流式调用）
  ai/importer_url.py AI 一键导入：网页链接抓取正文（已知站点容器 + 通用打分兜底）
  ai/tool_settings.py 智能体可用工具名单的读写（存 ai_capability_settings.tools）
  ai/reviewer.py     AI 评审工作流：两步逐点评分 / 先生成答案再打分
  ai/review_debate.py AI 评审辩论：解释 / 质疑成立并改评审 / 质疑不成立
  ai/qa_chat.py      知识问答：多轮上下文组装（简历询问 / 知识总结问答共用）
  ai/resume_ask.py   简历询问 AI：以简历全文为上下文的问答
  ai/summary_ask.py  知识总结问答：以单篇总结的标题与正文为上下文
  similarity.py      相似题检索：题干解析（实体 / 限定词 / 问法）、关键词打分、向量余弦、两套索引的维护与统计
  templates/         Jinja2 页面
  static/            样式、代码高亮与分屏 Markdown 编辑器
  prompts/reviewer_reference.md 两步方案-参考生成：标准回答 + 核心思路 + 要点清单
  prompts/reviewer.md 两步方案-逐点评审：逐点判定 + 评语
  prompts/reviewer_legacy.md 旧方案：先生成答案再打分
  prompts/review_debate.md 评审辩论：三种结论的判定与输出协议
  prompts/importer.md 面经拆题智能体的提示词
  prompts/summary_ask.md 知识总结问答：以本篇为上下文作答的输出协议
mcp_server/          独立 HTTP MCP 服务
  client.py          后端 /api/v1 的 HTTP 客户端
  server.py          FastMCP/MCPServer 工具定义
  app.py             ASGI 入口（部署用）
  __main__.py        python -m mcp_server
.env.example        AI 配置模板（复制为 .env 填入真实值）
logging.json         uvicorn 日志格式（带时间戳）
data/notebook.db     本地数据库（不入库）
data/files/gallery/  图库原图与缩略图（不入库）

## AI 接入方式

每个 AI 能力在侧边栏「**AI 配置**」页独立管理调用配置（地址 / API Key / 模型），保存进 SQLite 的 `ai_configs` 表，立即生效不用重启。能力在 `app/ai/capabilities.py` 注册（含形态标注：LLM 调用 / 工作流 / 智能体）。标了 `hidden` 的能力不在这个首页出现，配置入口交给所属模块——相似题向量模型就是这样：注册在能力表里（复用全局配置与降级逻辑），但表单在「题库 → 相似题检索」页，新增能力加一项注册 + `app/ai/` 下实现对应模块即可。

配置分三层逐字段回落：**能力独立配置 → 全局默认 → .env / 环境变量**（`LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL`，模板见 `.env.example`）。设置页会从接口 `/models` 拉取可用模型列表供下拉选择（浏览器缓存 24 小时，可强制刷新）。AI 调用只在用户显式点击时触发。

已接入的 AI 能力：

- **AI 导入拆题**（首页「AI 导入」按钮，LLM 调用）：三种输入可任意组合 —— 面经链接（服务端抓网页正文，`app/ai/importer_url.py`）、粘贴文本、上传截图（视觉模型转录）→ 拆成独立题目并挑分类（`app/ai/importer.py`，提示词 `app/prompts/importer.md`）→ 批量创建页人工微调后入库。链接抓取只做规则提取（不发 LLM、不需要额外配置）；正文本身就是截图的帖子（牛客常见）会从页面的 SSR 状态里取到正文图片、下载后交给「AI 导入图片识别」转录，与上传截图合计最多 5 张。需要登录或纯 JS 渲染的页面抓不到正文时会直接报错提示改为粘贴。
- **知识问答 Agent**（侧栏「知识问答 Agent」，智能体）：检索整个知识库作答，`app/ai/knowledge_agent.py` 负责「先判断要不要查 → grep/read 循环 → 带出处作答」，`app/ai/kb_tools.py` 负责工具与路径白名单（文件夹来源现场扫盘、网页/PDF 搜已解析文本），提示词 `app/prompts/knowledge_agent.md`。工具调用走 OpenAI function calling 协议，流式解析 `tool_calls` 分片（`app/ai/llm.py` 的 `chat_tools_stream`），因此**必须选支持工具调用的模型**。仓库多大都不影响上下文长度，只影响单次检索耗时。可用工具在「AI 配置 → 知识问答 Agent → 可用工具」里按**只读 / 写**分组勾选，名单存 `ai_capability_settings.tools`（`app/ai/tool_settings.py`）：没勾的工具既不出现在请求里，也不会出现在系统提示词的检索方法里；全不勾就是纯对话、不查库。同一页面还能调「最多工具调用轮数」（默认 6，范围 1–20），存在 `ai_capability_settings.max_steps`，到上限后不再下发工具、强制用已有证据作答。

- **知识总结问答**（知识总结详情页的「AI 问答」，LLM 调用）：以当前这篇总结的全文（标题 + 正文）为上下文作答，`app/ai/summary_ask.py` 组装上下文、提示词 `app/prompts/summary_ask.md`，流式协议与知识问答同一套。独立能力 `summary_ask`（地址 / Key / 模型 / 提示词都在「AI 配置」页单独维护），首次启用时从知识问答复制一份 API 配置。超出文章范围的问题会先说明「这篇里没有直接讲」，再补通用知识并标明哪部分是补充；`question` 恒为空，不沉淀题库草稿。
- **深度思考**（知识问答 / 知识问答 Agent / 知识总结问答）：聊天输入框旁一个「深度思考」开关，**按轮生效**（类似 DeepSeek），不写进 AI 配置，状态记在 localStorage。开启后本轮请求带 `enable_thinking: true`，模型流里的 `reasoning_content` 以 `reasoning` 事件实时下发，聊天页把思考过程缩进挂在回答上方、默认折叠可点开（生成中展开，开始出正文自动收起）；思考过程随消息存进 `qa_chat_messages.reasoning` / `agent_messages.reasoning`，重新打开会话也在。关（默认）时显式带齐三家写法（见下面「AI 调用耗时」一节），不认的网关会摘掉对应字段重试。
- **AI 评审的思考模式**：题目详情页「AI 填入」左边一个「思考模式」开关，**按次生效**（和上面的深度思考同一套约定：localStorage 记状态、逐次随请求下发 `thinking`），只作用于这一次评审的逐点判定那一步（参考要点仍按题目缓存、不重跑）。开启后流式弹层顶部多一个「思考过程」块，**默认折叠**、点开看正文，生成中只更新摘要里的字数；评审落库时一并存进 `reviews.reasoning`，之后回到详情页仍能在评分上方折叠展开。
- **辩论的思考模式**：辩论弹层底部（「关闭 / 发送」左边）同样有一个「思考模式」开关，**按轮生效**、状态记在 `nb:think:review_debate`。开启后这一轮请求带 `enable_thinking`，思考段以 `reasoning` 事件下发，折叠在 AI 回应上方（生成中展开，开始出正文自动收起）；这一轮的思考存进 `review_debates.reasoning`，重开弹层或看页面上的「辩论记录」都还在。思考段只做展示，不参与 `reply` 的增量抽取——混进协议 JSON 必然解析失败。

### AI 调用耗时

除「知识问答 / 知识问答 Agent / 知识总结问答」「AI 评审」「评审辩论」可以按轮 / 按次单独开启思考外，其余能力一律关闭思考：qwen3 系模型默认开深度思考（reasoning），一次拆题能烧掉上万 reasoning token，时间几乎全花在思考上，实际输出只有几百 token。关闭思考时 `app/ai/llm.py` 一次带齐三家的写法——`enable_thinking: false`（DashScope / qwen 兼容模式）、`thinking: {"type": "disabled"}`（DeepSeek 官方 / Anthropic 风格）、`reasoning_effort: "none"`（OpenAI 风格）。只带 `enable_thinking` 在 DeepSeek 官方是无效的：那边不认这个字段、静默忽略，模型照样思考照样计费。这三家对不认识的字段都是静默忽略（实测 200），所以一次带全不用按渠道猜；真遇到严格校验字段名、会 400 的网关，被点名的字段摘掉后剩下的继续带，不会因为一个字段把「关思考」整个丢掉。

| 场景 | 优化前 | 优化后 |
|---|---|---|
| AI 导入拆题（20 道题） | 30-40s（思考重的长文本可到 100s+） | 约 3s |
| AI 评审生成标准回答 | 约 50s | 约 11s |

其它提速手段：

- **一次性解析 + 流式接收**：原文整段一次交给模型，不切块、不并发。早期版本按字符数切块并发调用，切点会把「题干」和「答案」劈到两段，后一块开头成了没有题干的白给答案——模型要么跳过（漏题）要么补个题干（与上一块重复）。现在靠流式接收绕开非流式 90 秒超时，输出预算按输入规模动态给到 8192–32768 token；输出被模型长度上限截断时会捞出已完整的条目并明确提示，不做静默截断。
- **调用移出事件循环**：AI 路由里的同步 LLM 调用放到线程池跑，解析期间页面其它请求不再被卡住；多张图片的识别并发执行。

- **AI 评审填入**（工作流，两套方案）：
  - **两步逐点评分**（默认）：先生成标准回答、核心思路和要点清单（按题目缓存），再把用户回答逐点判成 `covered` / `partial` / `wrong` / `missing` 并引用原文；评分不交给模型，由 `app/ai/reviewer.py` 按核心要点缺失/错误和表达情况计算，评语从逐点判定生成（提示词 `app/prompts/reviewer_reference.md` + `reviewer.md`）。
  - **先生成答案再打分**（旧方案）：单次调用，先写标准回答，再拿标准回答对比用户回答给出 0-5 分和评语（提示词 `app/prompts/reviewer_legacy.md`）。
  - **核心思路（速记）**：标准回答太长，面试前记不住，所以参考生成时一并抽一条 3-5 行的骨架（一行一个答题步骤，`1. 2. 3.` 开头，整段 ≤120 字，只留因果链和关键结论）。详情页按和「评价 / 标准回答」同一套折叠块展示，挂在标准回答之后——点开先记这几行，答题时再顺着往外扩，扩不全但关键点答对也不算不会。它只给人看，不进逐点判定的上下文，也不参与算分；人工可编辑，辩论改到标准回答时由模型同步改（`reviews.core_idea`）。
  - 两套方案的 API 配置和提示词完全独立，在「AI 配置 → AI 评审填入」页用「评审方案」切换；「当前使用」的方案才会在题目详情页的「AI 填入」里生效。
  - **结构化输出**：三次调用（参考生成 / 逐点判定 / 旧方案单次评审）都带 `response_format: json_schema`（strict）做约束解码，字段名、枚举、必填项由服务端保证，不再赌模型有没有认真读提示词里的输出协议；逐点判定的 `point_id` 直接枚举成当前参考里的 id，模型编不出清单外的要点。`app/ai/llm.py` 按「接口 + 模型」记住被明确拒绝过 `response_format` 的组合，之后自动退回纯提示词约束，解析层校验（引用必须来自原文、要点必须覆盖全）照旧保留。

- **AI 评审辩论**（LLM 调用，能力 `review_debate`）：题目详情页评审区「AI 填入」左边的「辩论」按钮。以题目、用户回答、当前评审、历史辩论和本轮发言为上下文，AI 给出三种结论之一（提示词 `app/prompts/review_debate.md`）：
  - `explain`：用户只是没看懂 → 只解释，**不动评审**；
  - `accept`：质疑成立 → 同意用户并改评审。修订内容要先过和评审同一套校验（逐点判定覆盖全部要点、引用必须是回答原文、分数 0-5），逐点方案下分数仍由规则重算；校验不过整轮作废、不落库；
  - `reject`：质疑不成立 → **不动评审**，说明理由。
  - 辩论记录存 `review_debates`，详情页可展开查看、可清空；改过评审的那一轮页面会自动刷新。弹层底部「思考模式」开关可让这一轮先深度思考再下结论（见上文「辩论的思考模式」）。这一轮同样带 strict schema（`verdict` / `status` / `expression` 都是枚举，`point_id` 枚举成当前评审的要点，`review` 允许 null），模型不会漂移成纯文本。API 配置首次启动时从 AI 评审当前方案复制一份，之后两者独立。

## 当前进度

- [x] 分类：新建、重命名、删除
- [x] 题目：新建（批量，一行一题）、编辑、删除，Markdown 题干
- [x] 状态：正常 / 已掌握 / 错题，按状态与分类筛选，按关键词搜索
- [x] 回答：一题一份，Markdown 与代码高亮；修改不清评审，按时间戳比对提示评审可能过时
- [x] 回答版本：主动把当前回答存成只读快照，编辑回答不影响已存版本；可覆盖当前回答或删除，版本本身不可修改
- [x] 评审：两套 AI 方案（两步逐点评分 / 先生成答案再打分），方案独立配置、可随时切换；评分 / 评价 / 标准回答 / 核心思路可编辑，评分依据可展开查看
- [x] 评审版本：主动把当前评审整份存成只读快照（含逐点判定与思考过程），改评审不影响已存版本；可覆盖当前评审或删除，版本本身不可修改
- [x] AI 一键导入：链接 / 粘贴文本 / 截图三种输入 → LLM 拆题并挑分类 → 批量创建页人工微调后入库
- [x] AI 评审接入模型（两步工作流）
- [x] 评审辩论：对已有评审提问 / 质疑，只解释 / 质疑成立改评审 / 质疑不成立说明理由
- [x] 相似题：详情页按需取同分类 Top5 显示在右侧边栏；关键词 + 语义两路召回，索引覆盖率、增量维护和向量模型都在「题库 → 相似题检索」页
- [x] 知识库：PDF / 网页 / 文件夹来源录入与文本解析，分类网格首页 + 分类页 + 总览（与知识问答共用分类）
- [x] 知识总结：标题 + Markdown 正文，按分类浏览/新建/编辑/删除/搜索；详情页「AI 问答」以本篇为上下文多轮追问
- [x] MCP：独立 HTTP 服务，stage 题目/知识总结待审批批次；首页审批列表逐条修改/删除/入库
- [x] 图库：场景/角色/物品三大类 + 内部命名分类，多图上传、缩略图、原图查看/删除
- [x] 知识问答 Agent：先判断要不要查 → grep / read 只读取证（最多 6 轮）→ 带「来源·路径:行号」作答，检索轨迹可回看
- [ ] 知识库与问答联动：AI 生成标准答案时引用相关来源
- [ ] 统计与复习
