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
- **知识库**：领域知识的来源清单，可关联题目分类（也可不关联）。三种来源：上传 PDF（原文件落盘 `data/files/knowledge/<id>/`，库里存相对路径）、添加网页 URL（添加时抓一次正文，失败不影响保存，可稍后「重新解析」）、添加本地文件夹（记录绝对路径引用，聚合其中代码/文档文本，自动跳过 node_modules、.git 等）。解析出的纯文本供预览与后续 AI 问答引用；解析失败时来源保留，行内显示原因，可一键重试。

新建题目是批量录入：一行一道题，选分类、填题干，可增删行（至少保留一行），底部「批量创建全部题目」一次提交；题干为空会拦住整批创建。新建的题目状态一律是「正常」。

状态切换、编辑、删除都放在**题目列表每一行的信息行后面**：每行先显示分类（总览页）与创建 / 更新时间的行尾，右侧是三个状态按钮加「编辑」「删除」。操作完成后回到当前列表并保留原来的筛选和搜索条件。题目详情页只用来读题干、写回答、看评审。回答、评审、题干都用语雀式「所见即所得」编辑器（本地化的 Vditor，WYSIWYG 模式）：输入 `#### `、`**` 等 Markdown 语法立即变成排版效果，全程不显示源码标记；工具栏可切换分屏 / 全屏模式；编辑器资源在 `app/static/vditor/`，不依赖外网。保存时自动剔除删光文字后的空标题行，编辑器高度随内容自动增长。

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
| `reviews` | 评审（AI 填入或人工填写，可随时编辑） | `answer_id`、`score`(0-5)、`comment`、`standard_answer`、`reviewed_answer_updated_at`、`model` |
| `knowledge_sources` | 知识库来源：PDF / 网页 / 文件夹 | `source_type`、`uri` / `file_path`、`content`（解析文本）、`meta`、`status`(ready/failed) |

设计要点：

- 回答与评审相互独立：保存回答不会清除评审。评审记录它针对的回答版本（`reviewed_answer_updated_at`），与回答的 `updated_at` 不一致时，详情页提示「评审可能过时」，是否更新（人工微调或 AI 重新填入）由用户决定。回答内容没变时不会刷新修改时间，避免误报过时。
- 题目列表只展示分类、创建时间、更新时间，以及行尾的状态 / 编辑 / 删除操作。没有描述、标签这类附加信息。
- 空分类才能删除；删除题目会级联删除它的回答和评审。

## 目录结构

```
app/
  main.py            路由与页面
  db.py              SQLite 连接、建表语句、事务
  knowledge.py       知识库内容解析：PDF 文本、网页正文、文件夹聚合
  render.py          Markdown 渲染、标题提取
  ai/reviewer.py     AI 评审智能体（模型未接入，提示词从 prompts/ 读取）
  templates/         Jinja2 页面
  static/            样式、代码高亮与 Vditor 编辑器（vditor/ 为本地化编辑器资源）
  prompts/reviewer.md 评审智能体的提示词：评分标准、评价与标准回答要求
logging.json         uvicorn 日志格式（带时间戳）
data/notebook.db     本地数据库（不入库）
```

## AI 接入方式

评审是可编辑数据：评分（0-5）、评价、标准回答三块，人工可直接填写修改；AI 只是填入数据的渠道，入口 `POST /answers/{id}/review`，对应页面「AI 填入」按钮，点击前有费用确认。

接入时只需要实现 `app/ai/reviewer.py` 里的 `review_answer()`，提示词维护在 `app/prompts/reviewer.md`（含 0-5 评分标准），返回 `ReviewResult`（评分、评价、标准回答），路由不用改。

建议实现：OpenAI 兼容接口 + 结构化输出（JSON Schema），`base_url / api_key / model` 放在 `.env` 里读取。

## 当前进度

- [x] 分类：新建、重命名、删除
- [x] 题目：新建（批量，一行一题）、编辑、删除，Markdown 题干
- [x] 状态：正常 / 已掌握 / 错题，按状态与分类筛选，按关键词搜索
- [x] 回答：一题一份，Markdown 与代码高亮；修改不清评审，按时间戳比对提示评审可能过时
- [x] 评审：评分（0-5）/ 评价 / 标准回答可编辑，AI 可填入，提示词独立成文件（未接入模型）
- [ ] AI 评审接入模型
- [ ] 面经导入：粘贴 → AI 拆题并分类 → 勾选入库
- [x] 知识库：PDF / 网页 / 文件夹来源录入与文本解析，按类型与分类筛选
- [ ] 知识库与问答联动：AI 生成标准答案时引用相关来源
- [ ] 统计与复习
