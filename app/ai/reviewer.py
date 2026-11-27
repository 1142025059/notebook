"""AI 评审接口。

原则：AI 调用花钱，所以只在用户显式点击"调用 AI 评审"时触发。
录入题目、保存作答、切换状态等任何流程都不得自动调用 AI。
"""

from dataclasses import dataclass


class AIError(Exception):
    """AI 评审失败的基类。"""


class AINotConfiguredError(AIError):
    """尚未配置模型（base_url / api_key / model）。"""


@dataclass
class ReviewResult:
    score: int  # 0-10
    comment: str  # 评价：回答得如何
    gaps: str  # 补充：当前回答缺什么、还差哪些关键点
    standard_answer: str  # 标准答案：面试应该怎么答
    provider: str = ""
    model: str = ""


def review_answer(question_title: str, answer_content: str, module_name: str = "") -> ReviewResult:
    """对一次作答进行评审。

    后续接入模型时只需要替换这个函数的实现（OpenAI 兼容接口 + 结构化输出），
    调用方 app.main 中的 /answers/{id}/review 保持不变。
    """
    raise AINotConfiguredError("尚未接入 AI 模型，接入后在此函数内实现评审逻辑。")
