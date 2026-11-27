# Notebook

AI 赋能的面试知识点管理平台。本地优先，数据存在本地 SQLite，浏览器访问，无需账号和部署。

## 运行

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

打开 http://127.0.0.1:8000 。数据库文件在 `data/notebook.db`，首次启动自动建表。

## 已确定的方向

| 决策 | 结论 |
|---|---|
| 技术栈 | Python：FastAPI + Jinja2 + SQLite（标准库 sqlite3，不用 ORM） |
| AI 调用 | 只由用户主动点击触发。录入题目、保存作答、切换状态都不调用 AI |
| 源码 / 知识库 | 暂不做。后续可能做成通用知识库，不限于源码 |
| 题目状态 | 正常（默认，无状态）/ 已掌握（不再翻看）/ 错题（需要加强） |

## 数据模型

| 表 | 作用 | 关键字段 |
|---|---|---|
| `modules` | 模块：Redis、MySQL、操作系统等 | `name` 唯一、`description` |
| `questions` | 题目 | `module_id`、`title`（Markdown 题干）、`status`、`source` |
| `answers` | 题目对应的回答，一题一份，可反复修改 | `question_id`（唯一）、`content` |
| `reviews` | AI 评审，一份回答至多一次 | `answer_id`、`score`(0-10)、`comment`、`gaps`、`standard_answer`、`model` |

设计要点：

- 回答是「这道题我怎么答」的唯一版本，不保留多次作答历史；改动回答后旧评审自动失效，避免拿过期评审判断。
- 题目列表只展示状态、创建时间、更新时间；标签暂不展示（数据库保留 `tags` 字段）。
- 模块是粗分类（Redis / MySQL），后续做面经导入时用 AI 归类到模块。
- 空模块才能删除；删除题目会级联删除它的回答和评审。

## 目录结构

```
app/
  main.py            路由与页面
  db.py              SQLite 连接、建表语句、事务
  render.py          Markdown 渲染、标题提取
  ai/reviewer.py     AI 评审接口（目前是未接入的占位）
  templates/         Jinja2 页面
  static/            样式与代码高亮
data/notebook.db     本地数据库（不入库）
```

## AI 接入方式

唯一的调用入口是 `POST /answers/{id}/review`，页面上对应「调用 AI 评审」按钮，点击前有费用确认。
接入时只需要实现 `app/ai/reviewer.py` 里的 `review_answer()`，返回 `ReviewResult`（评分、评价、补充、标准答案），路由不用改。

建议实现：OpenAI 兼容接口 + 结构化输出（JSON Schema），`base_url / api_key / model` 放在 `.env` 里读取。

## 当前进度

- [x] 模块：新建、重命名、删除
- [x] 题目：新建、编辑、删除，Markdown 题干，标签，来源
- [x] 状态：正常 / 已掌握 / 错题，按状态筛选，按关键词搜索
- [x] 作答：一题一份回答，Markdown 与代码高亮，修改后旧评审失效
- [x] AI 评审的接口、数据表、触发入口（未接入模型）
- [ ] AI 评审接入模型
- [ ] 面经导入：粘贴 → AI 拆题并分类 → 勾选入库
- [ ] 知识库（源码或其它资料）辅助生成标准答案
- [ ] 统计与复习
