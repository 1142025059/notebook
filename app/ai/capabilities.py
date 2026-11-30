"""AI 能力注册表：每一个接入系统的 AI 能力在这里登记一份档案。

页内叫「AI 配置」：每个能力独立配置调用地址 / API Key / 模型，能力之间
互不继承、没有全局默认；kind 描述该能力的形态——LLM 调用、工作流还是
智能体，页面上据此展示，代码实现上也按形态组织（当前已接通的能力都是
单次 LLM 调用）。

新增 AI 能力 = 在 CAPABILITIES 里加一项 + ai/ 下实现对应模块，
然后到「AI 配置」页点进该能力完成配置，才能使用。
"""

CAPABILITIES = [
    {
        "key": "importer",
        "name": "AI 导入拆题",
        "kind": "LLM 调用",
        "desc": "粘贴面经/笔记文本，一次调用拆成独立题目并从现有分类中挑归属。",
    },
    {
        "key": "importer_vision",
        "name": "AI 导入图片识别",
        "kind": "LLM 调用",
        "desc": "AI 一键导入时，把上传的面经 / 笔记图片转录为文本，再交给拆题步骤生成题目（需配置视觉模型）。",
    },
    {
        "key": "reviewer",
        "name": "AI 评审填入",
        "kind": "LLM 调用",
        "desc": "对用户的回答评分，给出评价和标准回答，一键填入并保存评审。",
    },
    {
        "key": "resume_quiz",
        "name": "简历 AI 出题",
        "kind": "LLM 调用",
        "desc": "以聊天扮演面试官，围绕简历逐题提问，问出的题自动存为草稿。",
    },
    {
        "key": "qa_chat",
        "name": "知识问答",
        "kind": "LLM 调用",
        "desc": "用户提问、AI 解答的多轮聊天；问出的问题自动整理为草稿，可加入题库。",
    },
    {
        "key": "resume_ask",
        "name": "简历询问 AI",
        "kind": "LLM 调用",
        "desc": "以某份简历全文为上下文的问答：深挖经历、预演追问、检查表述，知识性问题沉淀为面试题草稿。",
    },
]

KIND_LABELS = {
    "llm": "LLM 调用",
    "workflow": "工作流",
    "agent": "智能体",
}


def get_capability(key: str):
    for item in CAPABILITIES:
        if item["key"] == key:
            return item
    return None
