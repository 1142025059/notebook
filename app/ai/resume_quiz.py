"""简历 → 面试题草稿（简历 AI 出题）。

流程：用户上传简历后点「AI 自动提问」，把解析出的简历文本发给 LLM，
让它站在面试官角度预测会问的题目；结果存为该简历下的草稿题目，
人工编辑、删除后可逐条或整体「加入题库」变成正式题目。

提示词维护在 app/prompts/resume_quiz.md：出题思路和输出格式都记录在
这个文件里，调整出题口径只需要改这个文件，不用动代码。
"""

from pathlib import Path

from .llm import AIError, chat, extract_json_array

PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "resume_quiz.md"

MAX_QUESTIONS = 15


def load_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8")


def draft_questions(resume_text: str,
                    cfg: tuple[str, str, str] | None = None) -> list[str]:
    """调用 LLM 根据简历出题，返回题干列表；解析不出题目抛 AIError。

    cfg 是「简历 AI 出题」能力解析出的 LLM 配置。模型可能按 importer 的
    习惯返回 [{"title": ...}]，也可能直接返回字符串数组，两者都接受。
    """
    system = load_prompt()
    user = "简历内容：\n" + resume_text
    raw = chat(system, user, cfg=cfg)
    items = extract_json_array(raw)[:MAX_QUESTIONS]

    titles = []
    for item in items:
        if isinstance(item, dict):
            title = str(item.get("title", "")).strip()
        elif isinstance(item, str):
            title = item.strip()
        else:
            title = ""
        if title:
            titles.append(title[:2000])
    if not titles:
        raise AIError("AI 没有从简历中出题，确认简历内容解析完整后重新生成试试")
    return titles
