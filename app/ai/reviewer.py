"""AI 评审智能体。

原则：AI 调用花钱，所以只在用户显式点击"AI 填入"时触发。
录入题目、保存作答等任何流程都不得自动调用 AI。

评审提示词维护在 app/prompts/reviewer.md：评分标准、评价和标准回答的
要求都记录在这个文件里，调整评审口径只需要改这个文件，不用动代码。
"""

from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .llm import AIError, chat, extract_json_object, resolve_config

PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "reviewer.md"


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

    以 load_prompt() 的内容作为 system prompt，把分类、题目和用户的回答发给
    「AI 评审填入」能力配置的模型，按提示词约定的 JSON 解析出三个字段填入
    ReviewResult；能力未配置或调用失败抛 AIError，由调用方带回页面提示。
    """
    base, api_key, model = resolve_config("reviewer")
    system = load_prompt()
    user = (
        "题目分类：" + (module_name or "未分类")
        + "\n\n题目：" + question_title
        + "\n\n用户的回答：\n" + answer_content
    )
    data = extract_json_object(chat(system, user, cfg=(base, api_key, model)))

    try:
        score = int(round(float(data.get("score"))))
    except (TypeError, ValueError):
        raise AIError("模型没有返回 0-5 的整数评分，请重试")
    if not 0 <= score <= 5:
        raise AIError(f"模型返回的评分 {score} 不在 0-5 范围内，请重试")
    comment = str(data.get("comment", "")).strip()
    standard_answer = str(data.get("standard_answer", "")).strip()
    if not comment and not standard_answer:
        raise AIError("模型没有返回评价和标准回答，请重试")
    return ReviewResult(score=score, comment=comment, standard_answer=standard_answer,
                        provider=urlsplit(base).hostname or "", model=model)
