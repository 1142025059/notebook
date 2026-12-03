# 知识问答 Agent：工具调用的底层原理与真实 HTTP 报文

本文所有报文都是**实际抓下来的**，不是示意：用本机数据库里 `knowledge_agent` 当前生效的配置
（`https://maas.qianwenaiapi.com/compatible-mode/v1` + `deepseek-v4.1-flash-1017`），
对知识库来源 `redis-unstable`（`C:\workwork\source\redis-unstable\redis-unstable`）提问：

> Redis 的 dict 渐进式 rehash 是怎么实现的？请指出关键函数和它的触发条件。

为了报文好读，抓包用的是**非流式**（`stream=false`）：响应是一个完整的 JSON，
`tool_calls` 一次给全，不用像 SSE 那样按 `index` 拼碎片。功能上与流式完全等价，
差别只在下文第五节。`max_steps=2`（默认 6），一次提问产生 **3 次 HTTP 请求**。

## 一、原理：模型不会「执行」任何东西

工具调用是一次**协议约定**，服务端不做任何执行：

1. 客户端在请求体里附带 `tools`（每个工具的名字 + 描述 + JSON Schema 参数定义）。
2. 模型如果决定调用，它**只输出一段结构化文本**——`tool_calls`，里面是工具名和一段 JSON 字符串参数。
   模型到此为止就返回了，它没有查过任何文件，也不知道结果。
3. 客户端（`app/ai/knowledge_agent.py`）解析这段 JSON，**自己**在本地跑 `grep` / `read`，
   把结果作为一条 `role: "tool"` 的消息，**再发一次 HTTP 请求**带上完整历史。
4. 模型看到工具结果，继续决定：再调一次，还是给最终回答。循环直到它不再输出 `tool_calls`。

所以「Agent 会调工具」= 客户端的一个 `for` 循环 + 每轮把 `messages` 越拼越长的普通 HTTP 请求。
没有隐藏通道，没有特殊协议，就是反复 POST `/chat/completions`。

循环骨架（`knowledge_agent.run`）：

```python
for round_index in range(steps_limit + 1):
    final_only = round_index >= steps_limit      # 轮数用尽 → 这一轮不带 tools
    turn_tools = [] if final_only else tools
    result = yield from llm.chat_tools_stream(messages, cfgs, turn_tools)   # ① 发请求
    calls = result["tool_calls"]
    if not calls: break                          # ② 没调工具 → 这就是最终回答
    messages.append(assistant_message)           # ③ 把 assistant(tool_calls) 原样写回历史
    for call in calls:
        text = run_tool(sources, call["name"], args)   # ④ 本地真执行
        messages.append({"role": "tool", "tool_call_id": call["id"], "content": text})
```

关键点：**`assistant` 的 `tool_calls` 和 `tool` 消息必须成对回灌**。`tool_call_id` 对不上，
严格的 OpenAI 实现会直接 400。所以本项目在服务端不回 `id` 时会自己补一个并全程复用。

## 二、请求体的字段

| 字段 | 值 | 说明 |
| --- | --- | --- |
| `model` | `deepseek-v4.1-flash-1017` | 该能力当前方案的模型 |
| `messages` | system + 历史 + 本轮问题 | 每轮追加，不重置 |
| `tools` | 3 个函数的 schema | 只在还有工具额度时下发；收尾轮整个字段不出现 |
| `tool_choice` | `auto` | 由模型自己决定调不调 |
| `temperature` | `0.2` | |
| `enable_thinking` | `false` | 扩展参数，关掉思考段；服务端不认会自动摘掉重试 |
| `stream` | 生产为 `true` | 本文抓包为 `false`，见第五节 |

注意**没有** `max_tokens`：`chat_tools_stream` 不下发它，用服务端默认上限。

---

## 三、三次请求的完整报文


### 第 1 次请求（工具轮）

只有 system 提示词和用户问题，附上 3 个工具的 schema。system 里已经拼好了「当前知识库」清单，模型是靠这份清单知道有哪些来源的。

**请求行与请求头**

```http
POST https://maas.qianwenaiapi.com/compatible-mode/v1/chat/completions
Authorization: Bearer sk-164b…（已省略）
Content-Type: application/json
```

**请求体**

```json
{
  "model": "deepseek-v4.1-flash-1017",
  "messages": [
    {
      "role": "system",
      "content": "# 知识问答 Agent\n\n你能检索用户的个人知识库，但它不是万能的，也可能和问题无关。**先判断要不要查，再决定怎么查**——为了显得勤快去 grep 是错的，查了不相关的东西同样浪费。\n\n## 什么时候不用查\n\n纯通用知识的问题（概念解释、\"Redis 主从复制原理\"、面试八股、用法示例）直接答，不必检索。\n闲聊、致谢、只要求改写或总结上一条回答时，可以直接答。追问仓库中尚未查证的细节时，继续检索。\n\n## 什么时候必须查\n\n问题指向**这份知识库里的具体内容**时，必须查到原文再答，不许凭印象编：\n\n- 提到某个仓库 / 项目的具体实现（\"dict 的渐进式 rehash 怎么触发\"）\n- 提到某份文档、文章、简历里的说法（\"我简历里写的那个项目用的什么方案\"）\n- 问\"我的知识库里有……吗\"\"这个参数在哪定义\"\n- 需要精确的行号、函数名、配置项、报错原文\n\n## 怎么查\n\n1. **从最具体的线索出发**：已知函数名、宏名或配置项时，用 `grep` 的 `mode=content` 直接拿行号。线索太宽时，先用 `mode=files` 找候选文件。不熟悉目录结构时用 `list_files`。用 `read` 读命中位置附近的代码，再沿调用关系核对关键分支。\n2. **来源要选对**：清单里 `[文件夹]` 是现场扫盘的源码目录，`[PDF]`/`URL` 是已解析的文本。问题明显属于某一个来源时，用 `source` 限定它，比全库搜快得多也干净得多。\n3. **搜不到就换词**：换同义词、换缩写、换宏名、从调用方反查，而不是重复同一个搜索。同一个文件的同一段不要反复读。\n4. **够了就停**：能回答了立刻收手，不要为了\"读全\"继续翻。\n5. 精确搜索可用 `context=2` 看命中前后，宽泛搜索保留默认值 0。搜索受限时，加 `glob` 或指定 `source` 缩小范围。\n6. 拿到行号后可用 `around` 读附近的小窗口。多个位置都已知、各次读取互不依赖时，在同一轮请求这些片段。需要后续代码时，用结果里实际给出的 `start`（超长行还有 `column`）继续。\n\n## 回答要求\n\n1. 先给结论（一到三句），再展开机制、结构或调用链。\n2. **凡是来自知识库的事实都要标出处**：文件夹来源写 `来源名/相对路径:行号`（如 `redis/src/dict.c:412`），文本来源写 `来源名 · 第 N 行附近`。没读到原文就不许断言细节。\n3. 知识库里确实没有相关内容时，明确说\"知识库里没搜到（关键词：…）\"，然后可以退回通用知识回答——但要把两种情况**分清楚**：哪些是库里读到的，哪些是你的通用知识或推断。\n4. 引用代码只贴最少的必要片段并标路径行号，不要大段粘贴整个函数。\n5. 用户问\"为什么这么设计\"\"有什么坑\"时，可以在代码事实之外给判断，但要说明哪部分是读到的、哪部分是推断。\n6. 用 Markdown 组织回答，中文输出；只输出回答正文，不要输出 JSON、思考过程或工具调用说明。\n7. 专业缩写第一次出现先给中文说法，再用括号保留缩写（如「拥塞窗口（cwnd）」「写时复制（COW）」），后文直接用缩写；但代码片段、路径、报错原文、文档引文保持逐字原样，不要为了解释去改写引用内容。\n\n## 当前知识库\n\n- [文件夹] redis-unstable（id=13）→ C:\\workwork\\source\\redis-unstable\\redis-unstable\n\n## 源码检索方法\n\n用户指定仓库、源码目录，或追问该仓库的实现分支时，先读取该来源的代码再回答。用 source 限定来源，名称重复时用 id。\n布局不熟时先用 list_files。已知命令名、函数或宏时，直接用 grep 的 content 模式定位。关键词太宽时用 files 模式找候选文件。\n用 read 读入口和决定答案的分支。跨文件时继续追踪调用或状态变化。涉及边界行为时查相关测试、配置或注释，并按『来源/相对路径:行号』引用已读证据。\n命中行本身看不清上下文时，用 grep 的 context=2 或 3 直接带回命中前后几行，不要为了看一眼再单独 read 一次。\n只拿到行号、不确定该读多少行时，用 around 读锚点前后各 8 行的小窗口，比猜 start/end 更省。\nread 结果被字符上限截断时，会给出准确的续读位置：「续读 start=N」照它接着读；末行只返回了一部分时还会给 column=C，带上它从该字符继续，不要重复读已看过的内容。\n已经定位到多个位置、且这些读取互不依赖时，在同一次回复里并行发起多个 read，一轮读多处，不要一次只读一处再等一轮。\n搜索受限时缩小范围再查。证据不足时说明搜过的范围和缺少的部分。\n\n检索时 source 可以填来源名称或 id；留空表示全部来源。"
    },
    {
      "role": "user",
      "content": "Redis 的 dict 渐进式 rehash 是怎么实现的？请指出关键函数和它的触发条件。"
    }
  ],
  "temperature": 0.2,
  "enable_thinking": false,
  "tools": [
    {
      "type": "function",
      "function": {
        "name": "list_files",
        "description": "列出文件夹来源的一层目录和文件名。还不知道源码布局或想找测试、配置时使用。",
        "parameters": {
          "type": "object",
          "properties": {
            "source": {
              "type": "string",
              "description": "文件夹来源名称或 id"
            },
            "path": {
              "type": "string",
              "description": "相对目录路径，留空列出根目录"
            }
          },
          "required": [
            "source"
          ]
        }
      }
    },
    {
      "type": "function",
      "function": {
        "name": "grep",
        "description": "在知识库里逐行搜索正则。已知函数名、宏名或报错时，用 content 直接拿命中行和行号；关键词较宽时，用 files 找候选文件。source 留空表示搜全部来源。",
        "parameters": {
          "type": "object",
          "properties": {
            "pattern": {
              "type": "string",
              "description": "单行正则表达式，例如 ^int dictRehash\\("
            },
            "source": {
              "type": "string",
              "description": "可选，限定某个来源（名称或 id）；留空搜全部"
            },
            "glob": {
              "type": "string",
              "description": "可选，只在这些文件里搜（仅文件夹来源），如 *.c 或 src/*"
            },
            "mode": {
              "type": "string",
              "enum": [
                "files",
                "content"
              ],
              "description": "files=列出文件（默认），content=列出命中行"
            },
            "context": {
              "type": "integer",
              "minimum": 0,
              "maximum": 3,
              "description": "content 模式每个命中前后各显示几行，默认 0。精确搜索可用 2 或 3。"
            }
          },
          "required": [
            "pattern"
          ]
        }
      }
    },
    {
      "type": "function",
      "function": {
        "name": "read",
        "description": "读取来源里的指定行范围，返回带行号的内容。网页/PDF 来源直接读解析文本；文件夹来源必须给 path。用 around 查看命中附近，用 start/end 精读指定范围。多个已知且相互独立的位置可在同一轮分别调用 read，继续阅读时使用返回的续读参数。",
        "parameters": {
          "type": "object",
          "properties": {
            "source": {
              "type": "string",
              "description": "来源名称或 id"
            },
            "path": {
              "type": "string",
              "description": "文件夹来源内的相对路径，例如 src/dict.c"
            },
            "start": {
              "type": "integer",
              "description": "起始行号，默认 1"
            },
            "end": {
              "type": "integer",
              "description": "结束行号（含），默认 start+119"
            },
            "around": {
              "type": "integer",
              "minimum": 1,
              "description": "锚点行号，前后最多各 8 行。与 start/end/column 分开使用。"
            },
            "column": {
              "type": "integer",
              "minimum": 1,
              "description": "续读超长行时，按返回的位置从该字符开始（从 1 计数）。"
            }
          },
          "required": [
            "source"
          ]
        }
      }
    }
  ],
  "tool_choice": "auto"
}
```

**响应头**

```http
HTTP 200 OK
content-type: application/json
x-envoy-upstream-service-time: 2166
x-dashscope-traceresponse: 00-8aa5d01da1f2ce5b10c084d7b2ece2d8-67788118a6793c49-01
x-dashscope-timeout: 3600
x-dashscope-finished: true
vary: Accept-Encoding
date: Thu, 03 Dec 2026 21:51:07 GMT
server: istio-envoy
x-request-id: cbc34b01-d0d6-9213-a10c-e136496e2389
req-cost-time: 2166
req-arrive-time: 1796334666212
resp-start-time: 1796334668378
traceresponse: 00-8aa5d01da1f2ce5b10c084d7b2ece2d8-67788118a6793c49-01
connection: close
transfer-encoding: chunked
--- RESPONSE BODY（原始，未格式化）---
{"id":"chatcmpl-cbc34b01-d0d6-9213-a10c-e136496e2389","object":"chat.completion","created":1796334666,"model":"deepseek-v4.1-flash-1017","choices":[{"index":0,"message":{"role":"assistant","content":"我会先在 Redis 源码中定位 dict 的 rehash 实现。","tool_calls":[{"id":"call_ad2c0245731242d2a40deaee","type":"function","function":{"name":"grep","arguments":"{\"pattern\": \"_dictRehashStep|dictRehash\\\\(|dictExpand\\\\(|rehashidx\", \"source\": \"13\", \"mode\": \"content\", \"glob\": \"src/dict.c\"}"},"index":0},{"id":"call_9070209f988840e5ba7df1af","type":"function","function":{"name":"grep","arguments":"{\"pattern\": \"dict_can_resize|dict_force_resize_ratio|dictSetResizeEnabled|dictExpandIfNeeded\", \"source\": \"13\", \"mode\": \"content\", \"glob\": \"src/*.c\"}"},"index":1}]},"finish_reason":"tool_calls","logprobs":null}],"usage":{"prompt_tokens":2059,"total_tokens":2282,"completion_tokens":223,"prompt_tokens_details":{"cached_tokens":2048,"image_tokens":0,"text_tokens":2059},"completion_tokens_details":{"text_tokens":223}}}
```

**响应体**

```json
{
  "id": "chatcmpl-cbc34b01-d0d6-9213-a10c-e136496e2389",
  "object": "chat.completion",
  "created": 1796334666,
  "model": "deepseek-v4.1-flash-1017",
  "choices": [
    {
      "index": 0,
      "message": {
        "role": "assistant",
        "content": "我会先在 Redis 源码中定位 dict 的 rehash 实现。",
        "tool_calls": [
          {
            "id": "call_ad2c0245731242d2a40deaee",
            "type": "function",
            "function": {
              "name": "grep",
              "arguments": "{\"pattern\": \"_dictRehashStep|dictRehash\\\\(|dictExpand\\\\(|rehashidx\", \"source\": \"13\", \"mode\": \"content\", \"glob\": \"src/dict.c\"}"
            },
            "index": 0
          },
          {
            "id": "call_9070209f988840e5ba7df1af",
            "type": "function",
            "function": {
              "name": "grep",
              "arguments": "{\"pattern\": \"dict_can_resize|dict_force_resize_ratio|dictSetResizeEnabled|dictExpandIfNeeded\", \"source\": \"13\", \"mode\": \"content\", \"glob\": \"src/*.c\"}"
            },
            "index": 1
          }
        ]
      },
      "finish_reason": "tool_calls",
      "logprobs": null
    }
  ],
  "usage": {
    "prompt_tokens": 2059,
    "total_tokens": 2282,
    "completion_tokens": 223,
    "prompt_tokens_details": {
      "cached_tokens": 2048,
      "image_tokens": 0,
      "text_tokens": 2059
    },
    "completion_tokens_details": {
      "text_tokens": 223
    }
  }
}
```

### 第 2 次请求（工具轮）

`messages` 末尾多了上一轮的 `assistant(tool_calls)` 和两条 `tool` 结果，`tools` 仍在。这一轮模型要读具体行号，于是并行发起了两个 `read`。

**请求行与请求头**

```http
POST https://maas.qianwenaiapi.com/compatible-mode/v1/chat/completions
Authorization: Bearer sk-164b…（已省略）
Content-Type: application/json
```

**请求体**：`messages` 前 2 条与上一轮完全一致，以下是新增部分

```json
[
  {
    "role": "assistant",
    "content": "我会先在 Redis 源码中定位 dict 的 rehash 实现。",
    "tool_calls": [
      {
        "id": "call_ad2c0245731242d2a40deaee",
        "type": "function",
        "function": {
          "name": "grep",
          "arguments": "{\"pattern\": \"_dictRehashStep|dictRehash\\\\(|dictExpand\\\\(|rehashidx\", \"source\": \"13\", \"mode\": \"content\", \"glob\": \"src/dict.c\"}"
        },
        "index": 0
      },
      {
        "id": "call_9070209f988840e5ba7df1af",
        "type": "function",
        "function": {
          "name": "grep",
          "arguments": "{\"pattern\": \"dict_can_resize|dict_force_resize_ratio|dictSetResizeEnabled|dictExpandIfNeeded\", \"source\": \"13\", \"mode\": \"content\", \"glob\": \"src/*.c\"}"
        },
        "index": 1
      }
    ]
  },
  {
    "role": "tool",
    "tool_call_id": "call_ad2c0245731242d2a40deaee",
    "content": "命中 24 条，涉及 1 个来源（扫描或结果受限，请缩小范围：加 glob、指定 source 或换更精确的模式）\nredis-unstable/src/dict.c:44: *   | rehashidx        |                          +----------+\nredis-unstable/src/dict.c:157: * it is done one chain at a time. ht_table[1] is the new table and rehashidx\nredis-unstable/src/dict.c:162: *   rehashidx = 2   (expanding from 4 to 8 buckets)\nredis-unstable/src/dict.c:165: *                                     ^ rehashidx\nredis-unstable/src/dict.c:250: static void _dictRehashStepIfNeeded(dict *d, uint64_t visitedIdx);\nredis-unstable/src/dict.c:599: /* Buckets before rehashidx have already been moved to the new table. */\nredis-unstable/src/dict.c:600: if (table == 0 && (long)idx < d->rehashidx) continue;\nredis-unstable/src/dict.c:661: d->rehashidx = -1;\nredis-unstable/src/dict.c:707: d->rehashidx = 0;\nredis-unstable/src/dict.c:725: d->rehashidx = -1;\nredis-unstable/src/dict.c:731: while (dictRehash(d, 1000)) {\nredis-unstable/src/dict.c:738: int _dictExpand(dict *d, unsigned long size, int* malloc_failed) {\nredis-unstable/src/dict.c:748: int dictExpand(dict *d, unsigned long size) {\nredis-unstable/src/dict.c:749: return _dictExpand(d, size, NULL);\nredis-unstable/src/dict.c:755: _dictExpand(d, size, &malloc_failed);\nredis-unstable/src/dict.c:828: d->rehashidx = -1;\nredis-unstable/src/dict.c:842: int dictRehash(dict *d, int n) {\nredis-unstable/src/dict.c:866: /* Note that rehashidx can't overflow as we are sure there are more\nredis-unstable/src/dict.c:868: assert(DICTHT_SIZE(d->ht_size_exp[0]) > (unsigned long)d->rehashidx);\nredis-unstable/src/dict.c:869: while(bucketIsEmpty(&d->ht_table[0][d->rehashidx])) {\nredis-unstable/src/dict.c:870: d->rehashidx++;\nredis-unstable/src/dict.c:874: rehashEntriesInBucketAtIndex(d, d->rehashidx);\nredis-unstable/src/dict.c:875: d->rehashidx++;\nredis-unstable/src/dict.c:890: * depends on the running time of dictRehash(d,100).*/"
  },
  {
    "role": "tool",
    "tool_call_id": "call_9070209f988840e5ba7df1af",
    "content": "命中 24 条，涉及 1 个来源（扫描或结果受限，请缩小范围：加 glob、指定 source 或换更精确的模式）\nredis-unstable/src/dict.c:171: * when dict_can_resize is DICT_RESIZE_AVOID).\nredis-unstable/src/dict.c:192: /* Using dictSetResizeEnabled() we make possible to disable\nredis-unstable/src/dict.c:197: * Note that even when dict_can_resize is set to DICT_RESIZE_AVOID, not all\nredis-unstable/src/dict.c:200: *    of elements and the slots >= dict_force_resize_ratio.\nredis-unstable/src/dict.c:202: *    of elements and the slots <= 1 / (HASHTABLE_MIN_FILL * dict_force_resize_ratio). */\nredis-unstable/src/dict.c:203: static redisAtomic dictResizeEnable dict_can_resize = DICT_RESIZE_ENABLE;\nredis-unstable/src/dict.c:204: static const unsigned int dict_force_resize_ratio = 4;\nredis-unstable/src/dict.c:248: static int _dictExpandIfNeeded(dict *d);\nredis-unstable/src/dict.c:847: atomicGet(dict_can_resize, can_resize);\nredis-unstable/src/dict.c:851: /* If dict_can_resize is DICT_RESIZE_AVOID, we want to avoid rehashing.\nredis-unstable/src/dict.c:852: * - If expanding, the threshold is dict_force_resize_ratio which is 4.\nredis-unstable/src/dict.c:853: * - If shrinking, the threshold is 1 / (HASHTABLE_MIN_FILL * dict_force_resize_ratio) which is 1/32.\nredis-unstable/src/dict.c:858: ((s1 > s0 && s1 < dict_force_resize_ratio * s0) ||\nredis-unstable/src/dict.c:859: (s1 < s0 && s0 < HASHTABLE_MIN_FILL * dict_force_resize_ratio * s1 &&\nredis-unstable/src/dict.c:860: dictSize(d) > s0 * DICT_BUCKET_SLOTS / (HASHTABLE_MIN_FILL * dict_force_resize_ratio))))\nredis-unstable/src/dict.c:923: atomicGet(dict_can_resize, can_resize);\nredis-unstable/src/dict.c:925: /* If dict_can_resize is DICT_RESIZE_AVOID, we want to avoid rehashing.\nredis-unstable/src/dict.c:926: * - If expanding, the threshold is dict_force_resize_ratio which is 4.\nredis-unstable/src/dict.c:927: * - If shrinking, the threshold is 1 / (HASHTABLE_MIN_FILL * dict_force_resize_ratio) which is 1/32.\nredis-unstable/src/dict.c:932: ((s1 > s0 && s1 < dict_force_resize_ratio * s0) ||\nredis-unstable/src/dict.c:933: (s1 < s0 && s0 < HASHTABLE_MIN_FILL * dict_force_resize_ratio * s1 &&\nredis-unstable/src/dict.c:934: dictSize(d) > s0 * DICT_BUCKET_SLOTS / (HASHTABLE_MIN_FILL * dict_force_resize_ratio))))\nredis-unstable/src/dict.c:988: _dictExpandIfNeeded(d);\nredis-unstable/src/dict.c:1007: * dictExpandIfNeeded() was called before. */"
  }
]
```

请求体其余字段：

```json
{
  "model": "deepseek-v4.1-flash-1017",
  "temperature": 0.2,
  "enable_thinking": false,
  "tools": [
    {
      "type": "function",
      "function": {
        "name": "list_files",
        "description": "列出文件夹来源的一层目录和文件名。还不知道源码布局或想找测试、配置时使用。",
        "parameters": {
          "type": "object",
          "properties": {
            "source": {
              "type": "string",
              "description": "文件夹来源名称或 id"
            },
            "path": {
              "type": "string",
              "description": "相对目录路径，留空列出根目录"
            }
          },
          "required": [
            "source"
          ]
        }
      }
    },
    {
      "type": "function",
      "function": {
        "name": "grep",
        "description": "在知识库里逐行搜索正则。已知函数名、宏名或报错时，用 content 直接拿命中行和行号；关键词较宽时，用 files 找候选文件。source 留空表示搜全部来源。",
        "parameters": {
          "type": "object",
          "properties": {
            "pattern": {
              "type": "string",
              "description": "单行正则表达式，例如 ^int dictRehash\\("
            },
            "source": {
              "type": "string",
              "description": "可选，限定某个来源（名称或 id）；留空搜全部"
            },
            "glob": {
              "type": "string",
              "description": "可选，只在这些文件里搜（仅文件夹来源），如 *.c 或 src/*"
            },
            "mode": {
              "type": "string",
              "enum": [
                "files",
                "content"
              ],
              "description": "files=列出文件（默认），content=列出命中行"
            },
            "context": {
              "type": "integer",
              "minimum": 0,
              "maximum": 3,
              "description": "content 模式每个命中前后各显示几行，默认 0。精确搜索可用 2 或 3。"
            }
          },
          "required": [
            "pattern"
          ]
        }
      }
    },
    {
      "type": "function",
      "function": {
        "name": "read",
        "description": "读取来源里的指定行范围，返回带行号的内容。网页/PDF 来源直接读解析文本；文件夹来源必须给 path。用 around 查看命中附近，用 start/end 精读指定范围。多个已知且相互独立的位置可在同一轮分别调用 read，继续阅读时使用返回的续读参数。",
        "parameters": {
          "type": "object",
          "properties": {
            "source": {
              "type": "string",
              "description": "来源名称或 id"
            },
            "path": {
              "type": "string",
              "description": "文件夹来源内的相对路径，例如 src/dict.c"
            },
            "start": {
              "type": "integer",
              "description": "起始行号，默认 1"
            },
            "end": {
              "type": "integer",
              "description": "结束行号（含），默认 start+119"
            },
            "around": {
              "type": "integer",
              "minimum": 1,
              "description": "锚点行号，前后最多各 8 行。与 start/end/column 分开使用。"
            },
            "column": {
              "type": "integer",
              "minimum": 1,
              "description": "续读超长行时，按返回的位置从该字符开始（从 1 计数）。"
            }
          },
          "required": [
            "source"
          ]
        }
      }
    }
  ],
  "tool_choice": "auto"
}
```

**响应头**

```http
HTTP 200 OK
content-type: application/json
x-envoy-upstream-service-time: 1021
x-dashscope-traceresponse: 00-9a2f285727e5f801328aae3a755b59f2-e131e549ad55c6ff-01
x-dashscope-timeout: 3600
x-dashscope-finished: true
vary: Accept-Encoding
date: Thu, 03 Dec 2026 21:51:09 GMT
server: istio-envoy
x-request-id: 367432f5-7907-90f9-b23b-10d3da639ddb
req-cost-time: 1066
req-arrive-time: 1796334668729
resp-start-time: 1796334669795
traceresponse: 00-9a2f285727e5f801328aae3a755b59f2-e131e549ad55c6ff-01
connection: close
transfer-encoding: chunked
--- RESPONSE BODY（原始，未格式化）---
{"id":"chatcmpl-367432f5-7907-90f9-b23b-10d3da639ddb","object":"chat.completion","created":1796334668,"model":"deepseek-v4.1-flash-1017","choices":[{"index":0,"message":{"role":"assistant","content":"","tool_calls":[{"id":"call_1ae97692d28345e89e896384","type":"function","function":{"name":"read","arguments":"{\"source\": \"13\", \"path\": \"src/dict.c\", \"start\": 140, \"end\": 215}"},"index":0},{"id":"call_63d1200aa3254acda1308e31","type":"function","function":{"name":"read","arguments":"{\"source\": \"13\", \"path\": \"src/dict.c\", \"start\": 820, \"end\": 960}"},"index":1}]},"finish_reason":"tool_calls","logprobs":null}],"usage":{"prompt_tokens":3712,"total_tokens":3878,"completion_tokens":166,"prompt_tokens_details":{"cached_tokens":2048,"image_tokens":0,"text_tokens":3712},"completion_tokens_details":{"text_tokens":166}}}
```

**响应体**

```json
{
  "id": "chatcmpl-367432f5-7907-90f9-b23b-10d3da639ddb",
  "object": "chat.completion",
  "created": 1796334668,
  "model": "deepseek-v4.1-flash-1017",
  "choices": [
    {
      "index": 0,
      "message": {
        "role": "assistant",
        "content": "",
        "tool_calls": [
          {
            "id": "call_1ae97692d28345e89e896384",
            "type": "function",
            "function": {
              "name": "read",
              "arguments": "{\"source\": \"13\", \"path\": \"src/dict.c\", \"start\": 140, \"end\": 215}"
            },
            "index": 0
          },
          {
            "id": "call_63d1200aa3254acda1308e31",
            "type": "function",
            "function": {
              "name": "read",
              "arguments": "{\"source\": \"13\", \"path\": \"src/dict.c\", \"start\": 820, \"end\": 960}"
            },
            "index": 1
          }
        ]
      },
      "finish_reason": "tool_calls",
      "logprobs": null
    }
  ],
  "usage": {
    "prompt_tokens": 3712,
    "total_tokens": 3878,
    "completion_tokens": 166,
    "prompt_tokens_details": {
      "cached_tokens": 2048,
      "image_tokens": 0,
      "text_tokens": 3712
    },
    "completion_tokens_details": {
      "text_tokens": 166
    }
  }
}
```

### 第 3 次请求（收尾轮）

工具额度用尽。这一轮 `tools` / `tool_choice` **整个消失**，并在最后追加一条 user 消息强制收尾，逼模型用已有证据作答。

**请求行与请求头**

```http
POST https://maas.qianwenaiapi.com/compatible-mode/v1/chat/completions
Authorization: Bearer sk-164b…（已省略）
Content-Type: application/json
```

**请求体**：`messages` 前 5 条与上一轮完全一致，以下是新增部分

```json
[
  {
    "role": "assistant",
    "content": "",
    "tool_calls": [
      {
        "id": "call_1ae97692d28345e89e896384",
        "type": "function",
        "function": {
          "name": "read",
          "arguments": "{\"source\": \"13\", \"path\": \"src/dict.c\", \"start\": 140, \"end\": 215}"
        },
        "index": 0
      },
      {
        "id": "call_63d1200aa3254acda1308e31",
        "type": "function",
        "function": {
          "name": "read",
          "arguments": "{\"source\": \"13\", \"path\": \"src/dict.c\", \"start\": 820, \"end\": 960}"
        },
        "index": 1
      }
    ]
  },
  {
    "role": "tool",
    "tool_call_id": "call_1ae97692d28345e89e896384",
    "content": "redis-unstable/src/dict.c 第 140-215 行 / 共 4055 行（续读 start=216）\n  140→  *   [k0 k1 k2 k3 k4 k5 * ]   ==>   [k0 k1 k6 k3 k4 k5 k7]\n  141→  *                      |\n  142→  *                      v           k6 fills the hole, then k7, the only\n  143→  *   [k6 k7 -- -- -- -- --]         entry left in the child, takes the place\n  144→  *                                  of the child pointer, and the child is\n  145→  *                                  freed.\n  146→  *\n  147→  * Compaction is paused together with rehashing (pauserehash > 0), so that\n  148→  * entries don't move under scans, safe iterators and two-phase unlink.\n  149→  * Deletes made meanwhile leave holes and maybe empty child buckets. Scans\n  150→  * and safe iterators compact each chain they are done with\n  151→  * (compactBucketChain()), and rehashing frees the child buckets of every\n  152→  * chain it moves.\n  153→  *\n  154→  * INCREMENTAL REHASHING\n  155→  * ---------------------\n  156→  * A resize moves every entry, which would take too long for a big dict, so\n  157→  * it is done one chain at a time. ht_table[1] is the new table and rehashidx\n  158→  * is the next bucket of ht_table[0] to move. Each lookup, insert and delete\n  159→  * moves one chain, dictRehashMicroseconds() moves many, and inserts go to\n  160→  * ht_table[1]:\n  161→  *\n  162→  *   rehashidx = 2   (expanding from 4 to 8 buckets)\n  163→  *\n  164→  *   ht_table[0]:  [ moved ][ moved ][ chain ][ chain ]\n  165→  *                                     ^ rehashidx\n  166→  *   ht_table[1]:  [ ][ ][ ][ ][ ][ ][ ][ ]   moved entries and new inserts\n  167→  *\n  168→  * Once ht_table[0] has no entries and no child buckets left, it is freed and\n  169→  * ht_table[1] becomes ht_table[0]. A table expands when its entries reach the\n  170→  * number of slots and shrinks when they drop to 1/8 of it (4 times and 1/32\n  171→  * when dict_can_resize is DICT_RESIZE_AVOID).\n  172→  */\n  173→ \n  174→ #include \"fmacros.h\"\n  175→ \n  176→ #include <stdio.h>\n  177→ #include <stdlib.h>\n  178→ #include <stdint.h>\n  179→ #include <string.h>\n  180→ #include <stdarg.h>\n  181→ #include <limits.h>\n  182→ #include <sys/time.h>\n  183→ #include <stddef.h>\n  184→ \n  185→ #include \"dict.h\"\n  186→ #include \"zmalloc.h\"\n  187→ #include \"redisassert.h\"\n  188→ #include \"monotonic.h\"\n  189→ #include \"atomicvar.h\"\n  190→ #include \"util.h\"\n  191→ \n  192→ /* Using dictSetResizeEnabled() we make possible to disable\n  193→  * resizing and rehashing of the hash table as needed. This is very important\n  194→  * for Redis, as we use copy-on-write and don't want to move too much memory\n  195→  * around when there is a child performing saving operations.\n  196→  *\n  197→  * Note that even when dict_can_resize is set to DICT_RESIZE_AVOID, not all\n  198→  * resizes are prevented:\n  199→  *  - A hash table is still allowed to expand if the ratio between the number\n  200→  *    of elements and the slots >= dict_force_resize_ratio.\n  201→  *  - A hash table is still allowed to shrink if the ratio between the number\n  202→  *    of elements and the slots <= 1 / (HASHTABLE_MIN_FILL * dict_force_resize_ratio). */\n  203→ static redisAtomic dictResizeEnable dict_can_resize = DICT_RESIZE_ENABLE;\n  204→ static const unsigned int dict_force_resize_ratio = 4;\n  205→ \n  206→ /* -------------------------- types ----------------------------------------- */\n  207→ struct dictEntry {\n  208→     void *key;\n  209→     union {\n  210→         void *val;\n  211→         uint64_t u64;\n  212→         int64_t s64;\n  213→         double d;\n  214→     } v;\n  215→ };"
  },
  {
    "role": "tool",
    "tool_call_id": "call_63d1200aa3254acda1308e31",
    "content": "redis-unstable/src/dict.c 第 820-960 行 / 共 4055 行（续读 start=961）\n  820→         d->type->bucketChanged(d, -(long long)DICTHT_SIZE(d->ht_size_exp[0]));\n  821→     zfree(d->ht_table[0]);\n  822→     /* Copy the new ht onto the old one */\n  823→     d->ht_table[0] = d->ht_table[1];\n  824→     d->ht_used[0] = d->ht_used[1];\n  825→     d->child_buckets[0] = d->child_buckets[1];\n  826→     d->ht_size_exp[0] = d->ht_size_exp[1];\n  827→     _dictReset(d, 1);\n  828→     d->rehashidx = -1;\n  829→     return 1;\n  830→ }\n  831→ \n  832→ /* Performs N steps of incremental rehashing. Returns 1 if there are still\n  833→  * keys to move from the old to the new hash table (or child buckets left\n  834→  * without keys to free), otherwise 0 is returned.\n  835→  *\n  836→  * Note that a rehashing step consists in moving a bucket (with all the keys in\n  837→  * it and in its child buckets) from the old to the new hash table, however\n  838→  * since part of the hash table may be composed of empty spaces, it is not\n  839→  * guaranteed that this function will rehash even a single bucket, since it\n  840→  * will visit at max N*10 empty buckets in total, otherwise the amount of\n  841→  * work it does would be unbound and the function may block for a long time. */\n  842→ int dictRehash(dict *d, int n) {\n  843→     int empty_visits = n*10; /* Max number of empty buckets to visit. */\n  844→     unsigned long s0 = DICTHT_SIZE(d->ht_size_exp[0]);\n  845→     unsigned long s1 = DICTHT_SIZE(d->ht_size_exp[1]);\n  846→     dictResizeEnable can_resize;\n  847→     atomicGet(dict_can_resize, can_resize);\n  848→     if (can_resize == DICT_RESIZE_FORBID || !dictIsRehashing(d)) return 0;\n  849→     /* Entries must not move while rehashing is paused. */\n  850→     if (d->pauserehash != 0) return 0;\n  851→     /* If dict_can_resize is DICT_RESIZE_AVOID, we want to avoid rehashing.\n  852→      * - If expanding, the threshold is dict_force_resize_ratio which is 4.\n  853→      * - If shrinking, the threshold is 1 / (HASHTABLE_MIN_FILL * dict_force_resize_ratio) which is 1/32.\n  854→      *   New tables are sized with spare slots, so a shrink forced at 1/32 fill\n  855→      *   may target a table only 16 times smaller. Such a shrink still makes\n  856→      *   progress while the fill of the old table stays at or below 1/32. */\n  857→     if (can_resize == DICT_RESIZE_AVOID &&\n  858→         ((s1 > s0 && s1 < dict_force_resize_ratio * s0) ||\n  859→          (s1 < s0 && s0 < HASHTABLE_MIN_FILL * dict_force_resize_ratio * s1 &&\n  860→           dictSize(d) > s0 * DICT_BUCKET_SLOTS / (HASHTABLE_MIN_FILL * dict_force_resize_ratio))))\n  861→     {\n  862→         return 0;\n  863→     }\n  864→ \n  865→     while(n-- && !tableIsEmpty(d, 0)) {\n  866→         /* Note that rehashidx can't overflow as we are sure there are more\n  867→          * entries or child buckets in ht[0] */\n  868→         assert(DICTHT_SIZE(d->ht_size_exp[0]) > (unsigned long)d->rehashidx);\n  869→         while(bucketIsEmpty(&d->ht_table[0][d->rehashidx])) {\n  870→             d->rehashidx++;\n  871→             if (--empty_visits == 0) return 1;\n  872→         }\n  873→         /* Move all the keys in this bucket from the old to the new hash HT */\n  874→         rehashEntriesInBucketAtIndex(d, d->rehashidx);\n  875→         d->rehashidx++;\n  876→     }\n  877→ \n  878→     return !dictCheckRehashingCompleted(d);\n  879→ }\n  880→ \n  881→ long long timeInMilliseconds(void) {\n  882→     struct timeval tv;\n  883→ \n  884→     gettimeofday(&tv,NULL);\n  885→     return (((long long)tv.tv_sec)*1000)+(tv.tv_usec/1000);\n  886→ }\n  887→ \n  888→ /* Rehash in us+\"delta\" microseconds. The value of \"delta\" is larger\n  889→  * than 0, and is smaller than 1000 in most cases. The exact upper bound\n  890→  * depends on the running time of dictRehash(d,100).*/\n  891→ int dictRehashMicroseconds(dict *d, uint64_t us) {\n  892→     if (d->pauserehash > 0) return 0;\n  893→ \n  894→     monotime timer;\n  895→     elapsedStart(&timer);\n  896→     int rehashes = 0;\n  897→ \n  898→     while(dictRehash(d,100)) {\n  899→         rehashes += 100;\n  900→         if (elapsedUs(timer) >= us) break;\n  901→     }\n  902→     return rehashes;\n  903→ }\n  904→ \n  905→ /* This function performs just a step of rehashing, and only if hashing has\n  906→  * not been paused for our hash table. When we have iterators in the\n  907→  * middle of a rehashing we can't mess with the two hash tables otherwise\n  908→  * some elements can be missed or duplicated.\n  909→  *\n  910→  * This function is called by common lookup or update operations in the\n  911→  * dictionary so that the hash table automatically migrates from H1 to H2\n  912→  * while it is actively used. */\n  913→ static void _dictRehashStep(dict *d) {\n  914→     if (d->pauserehash == 0) dictRehash(d,1);\n  915→ }\n  916→ \n  917→ /* Performs rehashing on a single bucket. */\n  918→ int _dictBucketRehash(dict *d, uint64_t idx) {\n  919→     if (d->pauserehash != 0) return 0;\n  920→     unsigned long s0 = DICTHT_SIZE(d->ht_size_exp[0]);\n  921→     unsigned long s1 = DICTHT_SIZE(d->ht_size_exp[1]);\n  922→     dictResizeEnable can_resize;\n  923→     atomicGet(dict_can_resize, can_resize);\n  924→     if (can_resize == DICT_RESIZE_FORBID || !dictIsRehashing(d)) return 0;\n  925→     /* If dict_can_resize is DICT_RESIZE_AVOID, we want to avoid rehashing.\n  926→      * - If expanding, the threshold is dict_force_resize_ratio which is 4.\n  927→      * - If shrinking, the threshold is 1 / (HASHTABLE_MIN_FILL * dict_force_resize_ratio) which is 1/32.\n  928→      *   New tables are sized with spare slots, so a shrink forced at 1/32 fill\n  929→      *   may target a table only 16 times smaller. Such a shrink still makes\n  930→      *   progress while the fill of the old table stays at or below 1/32. */\n  931→     if (can_resize == DICT_RESIZE_AVOID &&\n  932→         ((s1 > s0 && s1 < dict_force_resize_ratio * s0) ||\n  933→          (s1 < s0 && s0 < HASHTABLE_MIN_FILL * dict_force_resize_ratio * s1 &&\n  934→           dictSize(d) > s0 * DICT_BUCKET_SLOTS / (HASHTABLE_MIN_FILL * dict_force_resize_ratio))))\n  935→     {\n  936→         return 0;\n  937→     }\n  938→     rehashEntriesInBucketAtIndex(d, idx);\n  939→     dictCheckRehashingCompleted(d);\n  940→     return 1;\n  941→ }\n  942→ \n  943→ /* Add an element to the target hash table */\n  944→ int dictAdd(dict *d, void *key __stored_key, void *val)\n  945→ {\n  946→     dictEntry *entry = dictAddRaw(d,key,NULL);\n  947→ \n  948→     if (!entry) return DICT_ERR;\n  949→     if (!d->type->no_value) dictSetVal(d, entry, val);\n  950→     return DICT_OK;\n  951→ }\n  952→ \n  953→ int dictCompareKeys(dict *d, const void *key1, const void *key2) {\n  954→     dictCmpCache cache = {0};\n  955→     keyCmpFunc cmpFunc = dictGetCmpFunc(d);\n  956→     return cmpFunc(&cache, key1, key2);\n  957→ }\n  958→ \n  959→ /* Low level add or find:\n  960→  * This function adds the entry but instead of setting a value returns the"
  },
  {
    "role": "user",
    "content": "（工具调用次数已到上限。请直接基于上面查到的内容回答，标出出处；确实还缺信息就说明缺什么。）"
  }
]
```

请求体其余字段：

```json
{
  "model": "deepseek-v4.1-flash-1017",
  "temperature": 0.2,
  "enable_thinking": false
}
```

**响应头**

```http
HTTP 200 OK
content-type: application/json
x-envoy-upstream-service-time: 6938
x-dashscope-traceresponse: 00-bd80cc9f466dcafaad7d3f4d79205ea7-1f0f54ce6ccbeef8-01
x-dashscope-timeout: 3600
x-dashscope-finished: true
vary: Accept-Encoding
date: Thu, 03 Dec 2026 21:51:16 GMT
server: istio-envoy
x-request-id: fb5a2c64-fe8c-98b5-a9bc-0a9980e696f5
req-cost-time: 6995
req-arrive-time: 1796334669983
resp-start-time: 1796334676979
traceresponse: 00-bd80cc9f466dcafaad7d3f4d79205ea7-1f0f54ce6ccbeef8-01
connection: close
transfer-encoding: chunked
--- RESPONSE BODY（原始，未格式化）---
{"id":"chatcmpl-fb5a2c64-fe8c-98b5-a9bc-0a9980e696f5","object":"chat.completion","created":1796334670,"model":"deepseek-v4.1-flash-1017","choices":[{"index":0,"message":{"role":"assistant","content":"## 结论\n\nRedis 的渐进式 rehash 把「一次性搬完整张表」拆成「每次搬一个桶（bucket）」，用 `rehashidx` 记录旧表 `ht_table[0]` 中下一个待搬的桶下标。触发点有两类：**扩容/缩容的判定**（`_dictExpandIfNeeded`）和**每次读写操作顺带推进一步**（`_dictRehashStep` → `dictRehash(d,1)`），另外还有按时间片批量推进的 `dictRehashMicroseconds`。\n\n## 核心数据结构与状态\n\n- `ht_table[0]` 是旧表，`ht_table[1]` 是新表；`rehashidx` 是旧表中下一个待迁移的桶下标，`-1` 表示当前没有在 rehash。\n- 源码注释里的示意图说明了这一点：`rehashidx = 2` 时，`ht_table[0]` 中下标 0、1 的桶已搬完，新插入的键直接写进 `ht_table[1]`（`redis-unstable/src/dict.c:154-171`）。\n- 迁移完成后，旧表被释放，`ht_table[1]` 变成 `ht_table[0]`，`rehashidx` 复位为 `-1`（`redis-unstable/src/dict.c:821-829`）。\n\n## 关键函数\n\n| 函数 | 作用 | 位置 |\n|---|---|---|\n| `dictRehash(dict *d, int n)` | 执行 n 步，每步搬一个桶 | `src/dict.c:842` |\n| `_dictRehashStep(dict *d)` | 单步推进，供常规查找/更新调用 | `src/dict.c:913` |\n| `dictRehashMicroseconds(dict *d, uint64_t us)` | 按时间预算批量推进 | `src/dict.c:891` |\n| `_dictBucketRehash(dict *d, uint64_t idx)` | 只搬指定桶 | `src/dict.c:918` |\n| `_dictExpandIfNeeded(dict *d)` | 判断是否需要扩容 | `src/dict.c:248` 声明，`src/dict.c:988` 调用 |\n| `_dictExpand(dict *d, unsigned long size, ...)` | 真正分配新表并置 `rehashidx = 0` | `src/dict.c:738` |\n\n### `dictRehash` 的执行细节\n\n```c\nint dictRehash(dict *d, int n) {\n    int empty_visits = n*10; /* Max number of empty buckets to visit. */\n    ...\n    while(n-- && !tableIsEmpty(d, 0)) {\n        while(bucketIsEmpty(&d->ht_table[0][d->rehashidx])) {\n            d->rehashidx++;\n            if (--empty_visits == 0) return 1;\n        }\n        rehashEntriesInBucketAtIndex(d, d->rehashidx);\n        d->rehashidx++;\n    }\n    return !dictCheckRehashingCompleted(d);\n}\n```\n（`redis-unstable/src/dict.c:842-879`）\n\n要点：\n1. **以桶为单位**：一步搬一个桶里的全部键（含其子桶），不是搬一个键（`src/dict.c:874`）。\n2. **空桶有上限**：最多访问 `n*10` 个空桶就返回，避免旧表稀疏时单次调用耗时不可控（`src/dict.c:843`、`src/dict.c:869-872`）。\n3. **提前退出条件**：`DICT_RESIZE_FORBID`、未在 rehash、`pauserehash != 0` 都直接返回 0（`src/dict.c:848-850`）。\n\n### 触发条件\n\n**1）扩容/缩容判定（决定「要不要开始 rehash」）**\n\n- 扩容阈值：条目数达到槽位数时扩容；缩容阈值：条目数降到槽位数的 1/8（`src/dict.c:169-171`）。\n- 当 `dict_can_resize` 为 `DICT_RESIZE_AVOID`（例如有子进程在做持久化，为避免写时复制（COW）放大内存）时，阈值放宽：扩容要元素/槽位比 ≥ `dict_force_resize_ratio`（= 4），缩容要 ≤ 1/32（`src/dict.c:197-204`、`src/dict.c:851-863`）。\n- `_dictExpandIfNeeded` 在插入路径上被调用（`src/dict.c:988`），`_dictExpand` 分配新表并把 `rehashidx` 置 0（`src/dict.c:707`）。\n\n**2）操作顺带推进（决定「rehash 何时往前走」）**\n\n- 每次查找、插入、删除都会调用 `_dictRehashStep`，即 `dictRehash(d,1)`，搬一个桶（`src/dict.c:905-915`）。这就是「渐进」的来源：把开销摊到每次访问上。\n- 后台/定时任务用 `dictRehashMicroseconds`，以 `dictRehash(d,100)` 为粒度循环，直到用完给定的微秒预算（`src/dict.c:891-903`）。\n\n**3）暂停机制**\n\n- `pauserehash > 0` 时所有推进函数都直接返回，保证扫描器、安全迭代器、两阶段 unlink 期间元素不移动（`src/dict.c:147-152`、`src/dict.c:850`、`src/dict.c:892`、`src/dict.c:919`）。\n\n## 补充说明（推断部分）\n\n- 上面「扩容阈值 = 条目数达到槽位数、缩容 = 1/8」来自 `src/dict.c:169-171` 的注释；`_dictExpandIfNeeded` 函数体本身我这次没有逐行读到（只读到声明与调用点），所以具体比较表达式请以 `src/dict.c:988` 附近原文为准。\n- 这个版本还引入了「子桶（child buckets）」和压缩（compaction）机制，rehash 搬桶时会一并释放被搬链的子桶（`src/dict.c:147-152`），这与老版本 Redis 的 dict 实现不同，阅读时注意区分。"},"finish_reason":"stop","logprobs":null}],"usage":{"prompt_tokens":6506,"total_tokens":7928,"completion_tokens":1422,"prompt_tokens_details":{"cached_tokens":1152,"image_tokens":0,"text_tokens":6506},"completion_tokens_details":{"text_tokens":1422}}}
```

**响应体**（最终回答正文截断，其余完整）

```json
{
  "id": "chatcmpl-fb5a2c64-fe8c-98b5-a9bc-0a9980e696f5",
  "object": "chat.completion",
  "created": 1796334670,
  "model": "deepseek-v4.1-flash-1017",
  "choices": [
    {
      "index": 0,
      "message": {
        "role": "assistant",
        "content": "## 结论\n\nRedis 的渐进式 rehash 把「一次性搬完整张表」拆成「每次搬一个桶（bucket）」，用 `rehashidx` 记录旧表 `ht_table[0]` 中下一个待搬的桶下标。触发点有两类：**扩容/缩容的判定**（`_dictExpandIfNeeded`）和**每次读写操作顺带推进一步**（`_dictRehashStep` → `dictRehash(d,1)`），另外还有按时间片批量推进的 `dictRehashMicroseconds`。\n\n## 核心数据结构与状态\n\n- `ht_table[0]` 是旧表，`ht_table[1]` 是新表；`rehashidx` 是旧表中下一个待迁移的桶下标，`-1` 表示当前没有在 rehash。\n- 源码注释里的示意图说明了这一点：`rehashidx = 2` 时，`ht_table[0]` 中下标 0、1 的桶已搬完，新插入的键直接写进 `ht_table[1]`（`redis-unstable/src/dict.c:154-171`）。\n- 迁移完成后，旧表被释放，`ht_table[1]` 变成 `ht_table[0]`，`rehashidx` 复位为 `-1`（`redis-unstable/src/dict.c:821-829`）。\n\n## 关键函数\n\n| 函数 | 作用 | 位置 |\n|---\n…（正文共 2899 字符，完整见 agent-toolcall-raw-nonstream.log）"
      },
      "finish_reason": "stop",
      "logprobs": null
    }
  ],
  "usage": {
    "prompt_tokens": 6506,
    "total_tokens": 7928,
    "completion_tokens": 1422,
    "prompt_tokens_details": {
      "cached_tokens": 1152,
      "image_tokens": 0,
      "text_tokens": 6506
    },
    "completion_tokens_details": {
      "text_tokens": 1422
    }
  }
}
```

---

## 四、非流式响应里值得注意的五个细节

1. **`object` 是 `chat.completion`**（流式是 `chat.completion.chunk`）。整个回答就这一个 JSON，
   没有 `data:` 前缀、没有 `[DONE]`。
2. **`arguments` 是完整的 JSON 字符串**，`"{\"pattern\": \"_dictRehashStep|…\"}"`。
   它仍然是**字符串不是对象**，客户端要自己 `json.loads`；解析失败不能让整轮崩掉，
   本项目把它收敛成一条工具错误消息回灌，让模型自己改参数重试。
3. **`tool_calls` 的每一项多了一个 `index` 字段**（`0`、`1`）。这是 DashScope 兼容层的实现细节，
   OpenAI 原生格式没有它。原样回灌这一轮能成功，但严格的实现可能因为多余字段拒绝——
   自己写非流式 Agent 时建议只保留 `id` / `type` / `function` 三个键。
4. **`content` 和 `tool_calls` 可以并存**：这次 `content` 是「我会先在 Redis 源码中定位 dict 的 rehash 实现。」
   共 34 字符，同一 message 里带两个 `tool_calls`。所以不能假设「有 tool_calls 就一定没有正文」。
5. **`finish_reason`** 是判据：`tool_calls` = 要执行工具，`stop` = 这就是最终回答。
   客户端靠它（而不是靠 `tool_calls` 是否为空）决定循环是否结束最稳。

## 五、流式 vs 非流式：本质一样吗

**功能上等价**：同一个模型、同一份 `messages`、同一份 `tools`，模型的决策逻辑完全相同。
差别只在「怎么把结果交给你」：

| | 非流式 `stream:false` | 流式 `stream:true`（生产在用） |
| --- | --- | --- |
| 响应形态 | 单个 JSON，`object: chat.completion` | `text/event-stream`，一行一个 `data: {...}`，末尾 `data: [DONE]` |
| 正文 | 一次给全 | `delta.content` 逐字增量 |
| `tool_calls` | 完整数组，`arguments` 是整段字符串 | 按 `index` 分片到达，`arguments` 要**字符串累加** |
| 首字延迟 | 等整段生成完（本次 2.1s） | 几百毫秒就能上屏 |
| 中途取消 | 做不到 | 断开连接即可 |
| 网关超时风险 | 长回答更容易被代理掐断 | 持续有数据，不易超时 |

本项目生产用流式，是为了正文能逐字上屏、工具步骤（`step` / `tool` 事件）能实时显示。
但流式的代价是客户端要多写一段累加逻辑，而且**早一段就 `json.loads` 会拿到半截 JSON 直接报错**：

```python
for part in delta.get("tool_calls") or []:
    slot = calls.setdefault(part.get("index", 0), {"id": "", "name": "", "arguments": ""})
    if part.get("id"): slot["id"] = part["id"]
    fn = part.get("function") or {}
    if fn.get("name"): slot["name"] = fn["name"]
    if fn.get("arguments"): slot["arguments"] += fn["arguments"]   # 关键：字符串拼接
```

同样的这次工具调用，流式下会拆成这样（真实抓包，完整 SSE 见 `agent-toolcall-raw-stream.log`）：

```
data: {...,"delta":{"content":"hash 实现。","tool_calls":[{"id":"call_0a34…","type":"function","index":0,"function":{"name":"grep","arguments":""}}]}}
data: {...,"delta":{"tool_calls":[{"type":"function","index":0,"function":{"arguments":"{"}}]}}
data: {...,"delta":{"tool_calls":[{"type":"function","index":0,"function":{"arguments":"\"pattern\": \"_"}}]}}
data: {...,"delta":{"tool_calls":[{"type":"function","index":0,"function":{"arguments":"dictRehash"}}]}}
...
data: {...,"delta":{},"finish_reason":"tool_calls"}
data: {...,"choices":[],"usage":{"prompt_tokens":2059,...}}
data: [DONE]
```

一句话：**流式是传输方式，不是能力差异**。要展示和排查，用非流式最省事；要交互体验，用流式。

## 六、这一轮抓包的账单


| 请求 | prompt_tokens | completion_tokens | finish_reason | 行为 |
| --- | --- | --- | --- | --- |
| 第 1 次 | 2059 | 223 | `tool_calls` | 发起工具调用 |
| 第 2 次 | 3712 | 166 | `tool_calls` | 发起工具调用 |
| 第 3 次 | 6506 | 1422 | `stop` | 最终回答 |


`prompt_tokens` 一路涨：2059 → 3712 → 6506。因为每一轮都把上一轮的工具输出
原样塞回 `messages`——第 2 轮多了 1.6k（两条 grep 结果），第 3 轮多了 2.8k（两条 read 各带回
上百行 `dict.c`）。这是 Agent 的成本结构：**上下文随轮数增长，工具输出是增长主因**。
所以本项目 `max_steps` 默认只给 6、工具结果一律截断（`clip` 到 8000 字符）、
历史超预算先压缩旧工具输出。

另外注意 `prompt_tokens_details.cached_tokens`：第 1 轮 2048、第 2 轮 2048——
上一轮的 system + tools 前缀被服务端缓存了，这部分按缓存价计费，是 Agent 循环唯一省钱的点。

## 七、几个容易踩的点

1. **`arguments` 是字符串，不是对象**。客户端必须自己 `json.loads`，并且要容忍模型写坏 JSON。
2. **并行工具调用**。一条 assistant 消息里可以带多个 `tool_calls`（本例每次 2 个），
   客户端必须按顺序全部执行、每条都回一条 `tool` 消息，少一条就会被严格实现拒绝。
3. **`tool_call_id` 必须回填**。模型不负责配对，它只是给了个 id，客户端得原样搬进 `tool` 消息。
4. **`tools` 为空时不能下发**。收尾轮如果把 `"tools": []` 发出去，部分服务端会 400；
   本项目在 `tools` 为空时直接不写这两个字段。
5. **`enable_thinking` / `stream_options` 不是 OpenAI 标准字段**。本项目按候选组合逐个试，
   服务端 400 且错误信息点名某个参数时摘掉它重连，其余错误视为该配置不可用、切下一条配置。
