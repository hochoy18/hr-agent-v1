"""低频工具类宿主的 prompt 事实源(T9,Issue #10;登记见 catalog.py)。

两个宿主,都是 **system+user 完整往返**形状(区别于 exam/resume 的单 user query
宿主——它们的骨架指令直连 chat.completions,system 位承载选择器/分析器约束):

- ``kb.document_select``:知识库文档选择器(迁移前内联在
  ``app/services/kb_selection_service.py`` ``select_best_document``)。返回格式示例
  的 JSON 单括号字面保留(同 rag.query_enhance 先例,不匹配 ``{{slot}}`` 槽位正则);
  候选列表是调用方序列化的数据块(compact 后 ``json.dumps`` 整段走 ``{{documents}}``)。
- ``docs.semantic_split``:文档语义分割点分析器(迁移前内联在同服务目录
  ``enhanced_document_service.py`` ``get_semantic_split_points``)。正文截断
  ``content[:10000]`` 是数据序列化,留在调用点,填 ``{{content}}`` 槽。

builder 惰性导入打破 catalog↔本模块环(同 resources 先例);关闭态字节判据见
scripts/prompt_render_diff.py 的 ``kb.document_select.messages`` /
``docs.semantic_split.messages`` 键。
"""
from __future__ import annotations

from typing import Dict, List

KB_DOCUMENT_SELECT_SYSTEM = (
    "You are an expert selector. Given a user question and a list of documents "
    "(each with document_id and filename), choose the single most relevant document. "
    "Respond ONLY with valid JSON: {\"document_id\": string, \"confidence\": number, \"reason\": string}. "
    "Confidence is in [0,1]. No extra commentary."
)

KB_DOCUMENT_SELECT_USER = "Question: {{question}}\n\nDocuments: {{documents}}"

DOCS_SEMANTIC_SPLIT_SYSTEM = (
    "你是一个文档结构分析助手。只输出用于 split 的分割点字符串，"
    "用`~~`分隔，不要输出任何其他文字。确保每个分割点在原文中唯一，"
    "如果遇到重复标题或目录项，需要在分割点后追加少量后续字符形成唯一片段。"
)

DOCS_SEMANTIC_SPLIT_USER = (
    "# 任务\n请分析文档，识别适合作为分割点的文本片段。\n\n"
    "# 规则\n"
    "1) 分割点应位于章节、各级标题、句子或段落的开头；\n"
    "2) 分割后每段尽量保持在500至1000字，严禁>1500字；\n"
    "3) 若存在重复片段（例如目录与正文相同标题），需在分割点后追加少量后续内容以确保唯一；\n"
    "4) 仅输出分割点字符串，使用`~~`分隔，不要解释或添加其他文本。\n\n"
    "# 文档（截断）\n{{content}}"
)


def build_kb_document_select_messages(
    question: str, documents_json: str
) -> List[Dict[str, str]]:
    """文档选择器的完整往返;``documents_json`` = 调用方 compact 后的 json.dumps 成品。"""
    from app.prompts.catalog import KB_DOCUMENT_SELECT
    from app.prompts.loader import load_prompt, render_messages_safe

    return render_messages_safe(
        load_prompt(KB_DOCUMENT_SELECT),
        {"question": question, "documents": documents_json},
        roles=("system", "user"),
    )


def build_docs_semantic_split_messages(content_block: str) -> List[Dict[str, str]]:
    """语义分割往返;``content_block`` = 调用方截断后的正文(数据块)。"""
    from app.prompts.catalog import DOCS_SEMANTIC_SPLIT
    from app.prompts.loader import load_prompt, render_messages_safe

    return render_messages_safe(
        load_prompt(DOCS_SEMANTIC_SPLIT),
        {"content": content_block},
        roles=("system", "user"),
    )
