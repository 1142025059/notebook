# Notebook

AI 赋能的面试知识问答平台。本地优先，数据存在本地 SQLite，浏览器访问，无需账号和部署。

## 运行

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows
pip install -r requirements.txt

dev.bat start    :: 启动开发服务（隐藏后台进程，--reload 热更新，重复启动有提示）
dev.bat stop     :: 停止
dev.bat status   :: 查看状态（PID、内存占用）
dev.bat restart  :: 重启
```

服务以隐藏后台进程运行，日志在 `data\uvicorn.log` / `data\uvicorn.err.log`（`data/` 不入库）。不用后台方式的话，也可以手动运行 `uvicorn app.main:app --reload --port 8000 --log-config logging.json`。

打开 http://127.0.0.1:8000 。数据库文件在 `data/notebook.db`，首次启动自动建表。

## 界面结构

目前有两个功能模块：**知识问答**和**知识库**，对应左侧边栏的两个入口。

- **知识问答（首页）**：以方块网格展示全部分类（Redis、MySQL、操作系统…），每块显示题量与掌握情况，点进去是该分类的题目列表。分类的改名、删除在方块右上角（悬停出现），新建分类是网格末尾的虚线方块，没有独立的「分类管理」区。标题旁的「总览」「导出」小按钮：总览集中维护跨分类题目，导出把整库备份成 `notebook_年月日时分秒.db` 存到本地选定位置。
- **分类页**：该分类下的题目，可按状态切换、按题干搜索。
- **总览**：标题右边的小按钮进入，所有分类的题目放在一起，按状态筛选、搜索，适合集中维护和跨分类复习。它不占侧栏导航，也不占分类网格。
- **知识库**：与知识问答共用同一套分类（Redis、MySQL…），首页同样是分类方块网格，每块显示该分类的知识份数与解析状态（已解析 / 失败），支持拖拽换位（两边顺序一致）。点进**分类页**看该分类的知识列表，**总览**（标题旁小按钮）跨分类集中管理；来源可关联分类也可不关联。三种来源：上传 PDF（原文件落盘 `data/files/knowledge/<id>/`，库里存相对路径）、添加网页 URL（添加时抓一次正文，失败不影响保存，可稍后「重新解析」）、添加本地文件夹（可点「浏览…」在本地目录弹窗里逐层选择，记录绝对路径引用，聚合其中代码/文档文本，自动跳过 node_modules、.git 等）。解析出的纯文本供预览与后续 AI 问答引用；解析失败时来源保留，行内显示原因，可一键重试。

新建题目是批量录入：一行一道题，选分类、填题干，可增删行（至少保留一行），底部「批量创建全部题目」一次提交；题干为空会拦住整批创建。从分类页进入时分类已固定，表单里不再显示分类选择。新建的题目状态一律是「正常」。

状态切换、编辑、删除都放在**题目列表每一行的信息行后面**：每行先显示分类（总览页）与创建 / 更新时间的行尾，右侧是三个状态按钮加「编辑」「删除」。操作完成后回到当前列表并保留原来的筛选和搜索条件。题目详情页只用来读题干、看评审。**我的回答和评审各有展示 / 编辑两种状态**：默认是渲染后的展示态（阅读舒服），点「编辑回答 / 编辑评审 / 写回答 / 填写评审」进入编辑态，保存或取消后回到展示态。编辑态用语文雀式「所见即所得」编辑器（本地化的 Vditor，WYSIWYG 模式）：输入 `#### `、`- `、`**` 等 Markdown 语法立即变成排版效果，全程不显示源码标记，列表 / 标题转换后光标自动留在新块内继续输入；工具栏可切换分屏 / 全屏模式；编辑器资源在 `app/static/vditor/`，不依赖外网。保存时自动剔除删光文字后的空标题行，编辑器高度随内容自动增长。

所有改动已有数据的操作都会在提交前弹确认：分类改名 / 删除、题目编辑保存、状态切换、删除题目、覆盖已保存的回答、AI 填入评审。创建类操作不弹确认。

## 已确定的方向

| 决策 | 结论 |
|---|---|
| 技术栈 | Python：FastAPI + Jinja2 + SQLite（标准库 sqlite3，不用 ORM） |
| AI 调用 | 只由用户主动点击触发。录入题目、保存回答、切换状态都不调用 AI |
| 知识库存储 | 元数据进 SQLite；PDF 原文件放文件系统（`data/files/`），URL 与文件夹只存地址；解析出的纯文本为后续 AI 问答检索做准备 |
| 题目状态 | 正常（默认，无状态）/ 已掌握（不再翻看）/ 错题（需要加强） |

## 数据模型

| 表 | 作用 | 关键字段 |
|---|---|---|
| `modules` | 分类：Redis、MySQL、操作系统等（表名沿用 module） | `name` 唯一 |
| `questions` | 题目 | `module_id`、`title`（Markdown 题干）、`status` |
| `answers` | 题目对应的回答，一题一份，可反复修改 | `question_id`（唯一）、`content`、`updated_at` |
| `reviews` | 评审（挂在题目上，AI 填入或人工填写，可随时编辑；无回答也可先填标准回答） | `question_id`、`score`(0-5)、`comment`、`standard_answer`、`key_points`、`judgments`、`score_reason`、`expression`、`reviewed_answer_updated_at`、`model` |
| `review_references` | 评审参考缓存：标准回答 + 要点清单，按题目复用，保证多次评审基准一致 | `question_id`（唯一）、`standard_answer`、`key_points`、`fingerprint`、`model` |
| `knowledge_sources` | 知识库来源：PDF / 网页 / 文件夹 | `source_type`、`uri` / `file_path`、`content`（解析文本）、`meta`、`status`(ready/failed) |

设计要点：

- 回答与评审相互独立：保存回答不会清除评审；没有回答也可以先填评审（如标准回答）。评审记录它针对的回答版本（`reviewed_answer_updated_at`），与回答的 `updated_at` 不一致时详情页提示「评审可能过时」，为空表示评审未针对任何回答；是否更新（人工微调或 AI 重新填入）由用户决定。回答内容没变时不会刷新修改时间，避免误报过时。
- AI 评审附带逐点判定证据（`key_points` + `judgments` + `score_reason`），详情页可展开查看每个要点是「已覆盖 / 部分覆盖 / 答错 / 缺失」以及引用的原文；人工改分时证据会清空，避免分数和依据不一致。
- 题目列表只展示分类、创建时间、更新时间，以及行尾的状态 / 编辑 / 删除操作。没有描述、标签这类附加信息。
- 空分类才能删除；删除题目会级联删除它的回答和评审。

## 目录结构

app/
  main.py            路由与页面
  db.py              SQLite 连接、建表语句、事务
  knowledge.py       知识库内容解析：PDF 文本、网页正文、文件夹聚合
  render.py          Markdown 渲染（markdown-it-py）、标题提取
  ai/llm.py          通用 LLM 客户端（.env 配置，OpenAI 兼容接口）
  ai/importer.py     AI 一键导入：面经拆题与分类映射
  ai/reviewer.py     AI 评审工作流：参考生成 → 逐点判定 → 规则算分
  templates/         Jinja2 页面
  static/            样式、代码高亮与分屏 Markdown 编辑器
  prompts/reviewer_reference.md 参考生成提示词：标准回答 + 要点清单
  prompts/reviewer.md 逐点评审提示词：逐点判定 + 评语
  prompts/importer.md 面经拆题智能体的提示词
.env.example        AI 配置模板（复制为 .env 填入真实值）
logging.json         uvicorn 日志格式（带时间戳）
data/notebook.db     本地数据库（不入库）

## AI 接入方式

每个 AI 能力在侧边栏「**AI 配置**」页独立管理调用配置（地址 / API Key / 模型），保存进 SQLite 的 `ai_configs` 表，立即生效不用重启。能力在 `app/ai/capabilities.py` 注册（含形态标注：LLM 调用 / 工作流 / 智能体），新增能力加一项注册 + `app/ai/` 下实现对应模块即可。

配置分三层逐字段回落：**能力独立配置 → 全局默认 → .env / 环境变量**（`LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL`，模板见 `.env.example`）。设置页会从接口 `/models` 拉取可用模型列表供下拉选择（浏览器缓存 24 小时，可强制刷新）。AI 调用只在用户显式点击时触发。

已接入的 AI 能力：

- **AI 导入拆题**（首页「AI 导入」按钮，LLM 调用）：粘贴面经/笔记文本 → 拆成独立题目并挑分类（`app/ai/importer.py`，提示词 `app/prompts/importer.md`）→ 批量创建页人工微调后入库。
- **AI 评审填入**（工作流）：先生成标准回答和要点清单（按题目缓存），再把用户回答逐点判成 `covered` / `partial` / `wrong` / `missing` 并引用原文；评分不交给模型，由 `app/ai/reviewer.py` 按核心要点缺失/错误和表达情况计算，评语从逐点判定生成（提示词 `app/prompts/reviewer_reference.md` + `reviewer.md`）。

## 当前进度

- [x] 分类：新建、重命名、删除
- [x] 题目：新建（批量，一行一题）、编辑、删除，Markdown 题干
- [x] 状态：正常 / 已掌握 / 错题，按状态与分类筛选，按关键词搜索
- [x] 回答：一题一份，Markdown 与代码高亮；修改不清评审，按时间戳比对提示评审可能过时
- [x] 评审：AI 两步工作流（参考生成 → 逐点判定 → 规则算分），评分 / 评价 / 标准回答可编辑，评分依据可展开查看
- [x] AI 一键导入：粘贴面经/笔记 → LLM 拆题并挑分类 → 批量创建页人工微调后入库
- [x] AI 评审接入模型（两步工作流）
- [x] 知识库：PDF / 网页 / 文件夹来源录入与文本解析，分类网格首页 + 分类页 + 总览（与知识问答共用分类）
- [ ] 知识库与问答联动：AI 生成标准答案时引用相关来源
- [ ] 统计与复习
