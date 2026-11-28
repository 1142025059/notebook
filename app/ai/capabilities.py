"""AI 能力注册表：每一个接入系统的 AI 能力在这里登记一份档案。

页内叫「AI 配置」：每个能力独立配置调用地址 / API Key / 模型；
kind 描述该能力的形态——LLM 调用、工作流还是智能体，页面上据此展示，
代码实现上也按形态组织（当前两个能力都是单次 LLM 调用）。

新增 AI 能力 = 在 CAPABILITIES 里加一项 + ai/ 下实现对应模块，
配置天然获得独立管理，不需要改页面结构。
"""

CAPABILITIES = [
    {
        "key": "default",
        "name": "全局默认",
        "kind": "默认配置",
        "desc": "所有能力未单独配置的字段都回落到这里；再回落到 .env / 环境变量。",
    },
    {
        "key": "importer",
        "name": "AI 导入拆题",
        "kind": "LLM 调用",
        "desc": "粘贴面经/笔记文本，一次调用拆成独立题目并从现有分类中挑归属。",
    },
    {
        "key": "reviewer",
        "name": "AI 评审填入",
        "kind": "LLM 调用",
        "desc": "对回答评分并给出标准回答；功能尚未接入模型，配置可先行。",
    },
    {
        "key": "resume_quiz",
        "name": "简历 AI 出题",
        "kind": "LLM 调用",
        "desc": "阅读简历内容，站在面试官角度预测会问的题目，生成可编辑的草稿题目。",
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
