"""AI 能力注册表：每一个接入系统的 AI 能力在这里登记一份档案。

页内叫「AI 配置」：每个能力独立配置调用地址 / API Key / 模型，能力之间
互不继承、没有全局默认；kind 描述该能力的形态——LLM 调用、工作流还是
智能体，页面上据此展示，代码实现上也按形态组织。

能力的提示词按 role 分组：单次调用能力只有 default 一份；工作流能力可以
有多份（如 AI 评审的参考生成 / 逐点评审），每个角色各自有一个激活提示词。

新增 AI 能力 = 在 CAPABILITIES 里加一项 + ai/ 下实现对应模块，
然后到「AI 配置」页点进该能力完成配置，才能使用。
"""

CAPABILITIES = [
    {
        "key": "importer",
        "name": "AI 导入拆题",
        "kind": "LLM 调用",
        "desc": "粘贴面经/笔记文本（或给出链接由服务端抓取正文），一次调用拆成独立题目并从现有分类中挑归属。",
    },
    {
        "key": "summary_importer",
        "name": "知识总结 AI 导入",
        "kind": "LLM 调用",
        "desc": "知识总结 AI 导入：AI 整理模式下把链接正文、粘贴文本或截图转录整理成一篇结构化 Markdown 知识总结；"
                "忠实原文模式不改写正文，仅在自动选择分类时调用（未配置时默认归入第一个分类）。",
    },
    {
        "key": "importer_vision",
        "name": "AI 导入图片识别",
        "kind": "LLM 调用",
        "desc": "AI 导入时，把上传的截图 / 笔记图片转录为文本，再交给题库拆题或知识总结整理步骤（需配置视觉模型）。",
    },
    {
        "key": "reviewer",
        "name": "AI 评审填入",
        "kind": "LLM 调用",
        "desc": "一次调用生成 0-5 分评分、评价、标准回答和速记用的核心思路；"
                "生成后仍可人工修改。",
        # 详情页「AI 填入」左边提供「思考模式」按钮：按次决定这一次要不要先思考
        "thinking": True,
    },
    {
        "key": "review_debate",
        "name": "AI 评审辩论",
        "kind": "LLM 调用",
        "desc": "题目详情页「辩论」：用户对已有评审提问或质疑，AI 判定是只解释、质疑成立并修改评审，还是质疑不成立并说明理由。",
        # 辩论弹层里提供「思考模式」按钮：按轮决定这一轮要不要先想清楚再下结论
        "thinking": True,
    },
    {
        "key": "reference_answer",
        "name": "AI 参考答案",
        "kind": "LLM 调用",
        "desc": "题目详情页「参考答案」：只看题目生成一份完整、可背的标准答案；"
                "与评审相互独立，之后仍可人工编辑或辩论修订。",
        # 参考答案区块里提供「思考模式」按钮：按次决定这一次要不要先思考再写
        "thinking": True,
    },
    {
        "key": "reference_answer_debate",
        "name": "AI 参考答案辩论",
        "kind": "LLM 调用",
        "desc": "参考答案的「辩论」：用户对这份答案提问或质疑，AI 判定是只解释、"
                "质疑成立并改写参考答案，还是质疑不成立并说明理由。",
        "thinking": True,
    },
    {
        "key": "tts",
        "name": "语音播报",
        "kind": "语音合成",
        "desc": "参考答案的「朗读」：服务端用 edge-tts 合成 mp3，音色统一、与浏览器无关；"
                "也可以切成浏览器自带语音。不调大模型，不按 token 计费。",
        # 没有 API 配置，也没有提示词：这个能力只有「引擎 / 音色 / 语速」几项，
        # 配置页走 ai_config_tts.html 单独渲染
        "prompts": False,
        "tts": True,
    },
    {
        "key": "resume_quiz",
        "name": "简历问答 · AI 出题",
        "kind": "LLM 调用",
        "desc": "以聊天扮演面试官，围绕简历逐题提问，问出的题自动存为草稿。",
    },
    {
        "key": "qa_chat",
        "name": "知识问答",
        "kind": "LLM 调用",
        "desc": "用户提问、AI 解答的多轮聊天；问出的问题自动整理为草稿，可加入题库。",
        # 聊天框旁提供「深度思考」按钮：按轮决定这一问要不要先思考
        "thinking": True,
    },
    {
        "key": "knowledge_agent",
        "name": "知识问答 Agent",
        "kind": "智能体",
        "desc": "先判断问题要不要查资料，再自己用 grep / read 在知识库里取证；"
                "查不到就退回通用知识并说明依据。回答带「来源·路径:行号」出处，"
                "每次工具调用都能回看。",
        # 支持在「AI 配置」页勾选这个智能体可用的工具（读 / 写分组）
        "tools": True,
        "thinking": True,
    },
    {
        "key": "resume_ask",
        "name": "简历问答",
        "kind": "LLM 调用",
        "desc": "以某份简历全文为上下文的问答：深挖经历、预演追问、检查表述，知识性问题沉淀为面试题草稿。",
    },
    {
        "key": "summary_ask",
        "name": "知识总结",
        "kind": "LLM 调用",
        "desc": "知识总结详情页的「AI 问答」：以当前这篇总结的正文为上下文，追问原理、要例子、"
                "检查理解；超出文章范围的内容会标明是补充。",
        # 聊天框旁提供「深度思考」按钮：按轮决定这一问要不要先思考
        "thinking": True,
    },
    {
        "key": "similarity_vector",
        "name": "相似题向量模型",
        "kind": "向量模型",
        "desc": "为题目题干生成向量（调用 /embeddings），供同分类相似题检索的语义召回；"
                "不配置也能用，只是少了语义这一路，只剩关键词召回。",
        # 向量模型没有提示词，配置页不显示提示词区块
        "prompts": False,
        # 走 /embeddings 而不是 /chat/completions：配置页的「测试」要测向量接口
        "embeddings": True,
        # 这个能力归相似题模块自己维护：入口在 /similarity，不在「AI 配置」首页列卡片
        "hidden": True,
        "owner_url": "/similarity",
    },
]

KIND_LABELS = {
    "llm": "LLM 调用",
    "workflow": "工作流",
    "agent": "智能体",
}


DEFAULT_SCHEME = "default"
DEFAULT_PROMPT_ROLE = "default"


def get_capability(key: str):
    for item in CAPABILITIES:
        if item["key"] == key:
            return item
    return None


def supports_tools(key: str) -> bool:
    """该能力是否支持在配置页勾选可用工具（智能体类）。"""
    cap = get_capability(key)
    return bool(cap and cap.get("tools"))


def supports_thinking(key: str) -> bool:
    """该能力的聊天框是否提供「深度思考」按钮（按轮开关，不进配置）。"""
    cap = get_capability(key)
    return bool(cap and cap.get("thinking"))


def uses_embeddings(key: str) -> bool:
    """该能力调的是 /embeddings（向量模型），不是对话接口。"""
    cap = get_capability(key)
    return bool(cap and cap.get("embeddings"))


def is_tts(key: str) -> bool:
    """语音播报能力：没有 API 配置和提示词，配置页单独渲染。"""
    cap = get_capability(key)
    return bool(cap and cap.get("tts"))


def visible_capabilities() -> list[dict]:
    """「AI 配置」首页要列出来的能力。

    hidden 的能力由它所属的模块自己维护配置（相似题向量模型归相似题页），
    挂在 AI 配置首页只会让人以为它属于全局配置。
    """
    return [cap for cap in CAPABILITIES if not cap.get("hidden")]


def get_schemes(key: str) -> list[dict]:
    """该能力的方案列表；普通能力只有一个 default 方案。"""
    cap = get_capability(key)
    if cap is None:
        return []
    schemes = cap.get("schemes")
    if schemes:
        return schemes
    return [{
        "key": DEFAULT_SCHEME,
        "name": "默认方案",
        "desc": "",
        "prompt_roles": [{"key": DEFAULT_PROMPT_ROLE, "name": "提示词", "desc": ""}],
    }]


def get_default_scheme(key: str) -> str:
    cap = get_capability(key)
    if cap is None:
        return DEFAULT_SCHEME
    return cap.get("default_scheme") or get_schemes(key)[0]["key"]


def get_scheme(key: str, scheme: str):
    for item in get_schemes(key):
        if item["key"] == scheme:
            return item
    return None


def get_prompt_roles(key: str, scheme: str = "") -> list[dict]:
    """某方案下的提示词角色；不传 scheme 用该能力的默认方案。"""
    if get_capability(key) is None:
        return []
    info = get_scheme(key, scheme or get_default_scheme(key))
    if info is None:
        return []
    roles = info.get("prompt_roles")
    if roles:
        return roles
    return [{"key": DEFAULT_PROMPT_ROLE, "name": "提示词", "desc": ""}]


def get_prompt_role(key: str, role: str, scheme: str = ""):
    for item in get_prompt_roles(key, scheme):
        if item["key"] == role:
            return item
    return None
