"""AI 评审智能体。

原则：AI 调用花钱，所以只在用户显式点击"AI 填入"时触发。
录入题目、保存作答等任何流程都不得自动调用 AI。

评审提示词维护在 app/prompts/reviewer.md：评分标准、评价和标准回答的
要求都记录在这个文件里，调整评审口径只需要改这个文件，不用动代码。
"""

from dataclasses import dataclass
from pathlib import Path

from .llm import AIError  # noqa: F401 —— 统一从 llm 导出，main.py 兼容旧导入

PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "reviewer.md"


class AINotConfiguredError(AIError):
    """尚未配置模型（base_url / api_key / model）。"""


@dataclass
class ReviewResult:
    score: int  # 0-5，评分标准见 prompts/reviewer.md
    comment: str  # 评价：回答得怎么样，有哪些关键错误、表达不当或缺漏
    standard_answer: str  # 标准回答：面试参考答案，答到要点即可
    provider: str = ""
    model: str = ""


def load_prompt() -> str:
    """读取评审智能体的提示词（app/prompts/reviewer.md）。"""
    return PROMPT_PATH.read_text(encoding="utf-8")


def review_answer(question_title: str, answer_content: str, module_name: str = "") -> ReviewResult:
    """对一次作答进行评审。

    接入模型时：以 load_prompt() 的内容作为 system prompt，把题目、分类和
    用户的回答发给模型，按提示词约定的 JSON 解析出三个字段填入 ReviewResult，
    调用方 app.main 中的 /answers/{id}/review 保持不变。
    """
    load_prompt()
    raise AINotConfiguredError("尚未接入 AI 模型，接入后在此函数内实现评审逻辑。")
