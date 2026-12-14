"""
RAG检索增强生成服务：
    使用LangChain、PGVector、ChatOpenAI、rerank 服务和 PostgreSQL全文检索，
    把问题扩展、向量检索、关键词检索、结果合并重排、上下文拼接、最终回答串起来。若判断问题不需要知识库，也能走普通聊天链路。

Prompt 接线(T4):四段指令骨架事实源在 app/prompts/catalog.py(rag 分组
answer/general_answer/kb_routing/query_enhance),本模块只序列化数据块
(检索上下文/原始问题)填 ``{{slot}}``,经 loader 三级解析渲染(ADR 0002/0003);
LangChain ChatPromptTemplate 载体已退役——本模块曾是全项目唯一使用者。
渲染接缝 _kb_routing_prompt/_query_enhance_messages/_kb_answer_messages/
_general_chat_messages 兼作 scripts/prompt_render_diff.py 的 rag.* 键复现入口。
"""
import logging
import re
from typing import List, Dict, Any, Optional
from uuid import UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text

# LangChain导入
from langchain_core.documents import Document as LangChainDocument
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.messages.utils import convert_to_messages
from langchain_core.output_parsers import StrOutputParser
from langchain_postgres import PGVector
from langchain_openai import ChatOpenAI

from app.services.embedding_service import get_embedding_service
from app.services.rerank_service import get_rerank_service
from app.core.config import settings
from app.core.observability import (
    is_enabled,
    set_span_attributes,
    set_span_outputs,
    traced_span,
    tracing_config,
)
from app.prompts.catalog import (
    RAG_ANSWER,
    RAG_GENERAL_ANSWER,
    RAG_KB_ROUTING,
    RAG_QUERY_ENHANCE,
)
from app.prompts.loader import load_prompt, message_text_safe, render_messages_safe

logger = logging.getLogger(__name__)


class RAGService:
    """实现LangChain标准工作流的RAG服务"""

    def __init__(self, db: AsyncSession):
        self.db = db

        # 初始化嵌入服务
        self.embedding_service = get_embedding_service()
        self.embeddings = self.embedding_service.get_embeddings()

        # 初始化重排服务
        self.rerank_service = get_rerank_service()

        # 初始化LLM（网关优先，见 settings.chat_endpoint）
        llm_api_key, llm_base_url, llm_model = settings.chat_endpoint
        self.llm = ChatOpenAI(
            model=llm_model,
            api_key=llm_api_key,
            base_url=llm_base_url,
            temperature=0.7,
            max_tokens=2000
        )

        # PGVector的数据库连接字符串
        self.connection_string = settings.DATABASE_URL

        logger.info("RAG服务已使用LangChain组件初始化")

    @staticmethod
    def _normalize_scores(results: List[tuple]) -> List[tuple]:
        """对单路检索分数做 Min-Max 归一化。"""
        if not results:
            return []

        raw_scores = [float(score) for _, score in results]
        min_score = min(raw_scores)
        max_score = max(raw_scores)

        score_range = max_score - min_score
        if score_range == 0:
            return [
                (doc, raw_score, 0.0)
                for (doc, _), raw_score in zip(results, raw_scores)
            ]

        return [
            (doc, raw_score, (raw_score - min_score) / score_range)
            for (doc, _), raw_score in zip(results, raw_scores)
        ]

    @staticmethod
    def _extract_keyword_terms(query: str, extra_terms: Optional[List[str]] = None) -> List[str]:
        """提取用于关键词召回的中英文术语。"""
        stop_phrases = {
            "有哪些", "有多少", "是什么", "有什么", "哪些", "多少", "什么",
            "怎么样", "怎么办", "需要",
            "如何", "怎么", "为何", "为什么", "是否", "能否", "可以吗",
            "请问", "麻烦", "帮我", "告诉我", "介绍一下", "说明一下",
            "的", "和", "与", "及", "或",
        }
        split_pattern = "|".join(
            re.escape(phrase)
            for phrase in sorted(stop_phrases, key=len, reverse=True)
        )

        candidates = [query, *(extra_terms or [])]
        terms: List[str] = []
        seen = set()
        for candidate in candidates:
            normalized = str(candidate).strip().lower()
            if not normalized:
                continue
            for segment in re.split(split_pattern, normalized):
                tokens = re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", segment)
                for token in tokens:
                    if len(token) < 2 or token in stop_phrases or token in seen:
                        continue
                    seen.add(token)
                    terms.append(token)
        return terms

    def _enhance_query_for_kb(self, question: str, conversation_history: Optional[List[Dict[str, str]]] = None) -> Dict[str, Any]:
        """
        基于LLM的语义增强：重写查询并提供扩展关键词。
        返回: { "rewritten_query": str, "expanded_keywords": List[str] }
        """
        try:
            if not getattr(settings, "KB_QUERY_ENHANCE_ENABLED", False):
                return {"rewritten_query": question, "expanded_keywords": []}

            conversation_history = conversation_history or []
            messages = self._query_enhance_messages(question, conversation_history)

            enhancer_api_key, enhancer_base_url, enhancer_model = settings.chat_endpoint
            enhancer_llm = ChatOpenAI(
                model=enhancer_model,
                api_key=enhancer_api_key,
                base_url=enhancer_base_url,
                temperature=0.2,
                max_tokens=512
            )

            raw = (enhancer_llm | StrOutputParser()).invoke(messages, config=tracing_config())
            rewritten_query = question
            expanded_keywords: List[str] = []

            try:
                import json as pyjson
                data = pyjson.loads(raw)
                rewritten_query = data.get("rewritten_query") or question
                ek = data.get("expanded_keywords") or []
                if isinstance(ek, list):
                    expanded_keywords = [str(t).strip() for t in ek if str(t).strip()]
                elif isinstance(ek, str):
                    expanded_keywords = [t.strip() for t in ek.split(',') if t.strip()]
            except Exception:
                # 备用方案：直接提取令牌
                terms = re.findall(r"[A-Za-z0-9]+|[\u4e00-\u9fff]+", raw)
                expanded_keywords = [t.lower() for t in terms if len(t) >= 2]

            max_terms = getattr(settings, "KB_QUERY_EXPANSION_MAX_TERMS", 6)
            if len(expanded_keywords) > max_terms:
                expanded_keywords = expanded_keywords[:max_terms]

            return {"rewritten_query": rewritten_query, "expanded_keywords": expanded_keywords}
        except Exception as e:
            logger.warning(f"查询增强失败: {e}")
            return {"rewritten_query": question, "expanded_keywords": []}

    def _query_enhance_messages(
        self, question: str, conversation_history: List[Dict[str, str]]
    ) -> List[BaseMessage]:
        """查询改写往返(T4 渲染接缝):``rag.query_enhance`` 骨架 + 原始对话历史。

        system/user 骨架经 loader 三级解析渲染 {{question}}(registry→缓存→兜底,
        ADR 0002);历史是**数据**,沿用 MessagesPlaceholder 时代的 dict 转换语义
        (convert_to_messages:role 非法在这里抛 ValueError,由 _enhance_query_for_kb
        外层捕获回退原问句),组装在骨架两条之间,与迁移前序列逐条一致。
        """
        if not isinstance(conversation_history, list):
            # MessagesPlaceholder 同语义:list 之外一律拒绝(否则 convert_to_messages
            # 会静默拆开 dict/str 造成行为漂移)
            raise ValueError(
                f"chat_history should be a list of messages, got {type(conversation_history)}"
            )
        msgs = render_messages_safe(
            load_prompt(RAG_QUERY_ENHANCE), {"question": question}, roles=("system", "user")
        )
        return [
            SystemMessage(content=msgs[0]["content"]),
            *convert_to_messages(conversation_history),
            HumanMessage(content=msgs[1]["content"]),
        ]

    @staticmethod
    def _to_chat_history(conversation_history: List[Dict[str, str]]) -> List[BaseMessage]:
        """生成链的对话历史:仅认 user/assistant,其余角色跳过(迁移前语义)。"""
        formatted: List[BaseMessage] = []
        for msg in conversation_history:
            if msg.get("role") == "user":
                formatted.append(HumanMessage(content=msg.get("content", "")))
            elif msg.get("role") == "assistant":
                formatted.append(AIMessage(content=msg.get("content", "")))
        return formatted

    async def _tsvector_search(
        self,
        collection_name: str,
        query: str,
        k: int = 5,
        knowledge_base_id: Optional[UUID] = None,
        extra_terms: Optional[List[str]] = None
    ) -> List[tuple]:
        """
        基于langchain_pg_embedding.document的PostgreSQL全文检索（tsvector）。
        - 集合名严格过滤：cmetadata->>'collection_name'
        - 英文和数字使用 OR 前缀 tsquery
        - 中文及扩展关键词分别使用 ILIKE，按关键词命中比例排序
        返回 (LangChainDocument, score) 列表，与向量检索输出格式一致。

        裸 SQL 全文检索不会被自动捕获，用 traced_span 补 RETRIEVER span
        （MLflow autolog 时代即抓不到，净退场后显式埋点形态保留）。
        """
        with traced_span(
            "rag.retrieve.keyword",
            "RETRIEVER",
            inputs={
                "query": query,
                "collection": collection_name,
                "k": k,
                "knowledge_base_id": str(knowledge_base_id) if knowledge_base_id else None,
                "extra_terms": extra_terms,
            },
        ) as span:
            try:
                terms = self._extract_keyword_terms(query, extra_terms)
                set_span_attributes(span, {"terms": terms})
                if not terms:
                    set_span_outputs(span, {"count": 0, "results": []})
                    return []

                english_terms = [term for term in terms if re.fullmatch(r"[a-z0-9]+", term)]
                tsquery_or = " | ".join(f"{term}:*" for term in english_terms) if english_terms else None

                params = {
                    "collection_name": collection_name,
                    "limit": k,
                }
                keyword_conditions = []
                keyword_score_parts = []
                for index, term in enumerate(terms):
                    param_name = f"term_{index}"
                    escaped_term = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                    params[param_name] = f"%{escaped_term}%"
                    keyword_conditions.append(f"document ILIKE :{param_name} ESCAPE E'\\\\'")
                    keyword_score_parts.append(
                        f"CASE WHEN document ILIKE :{param_name} ESCAPE E'\\\\' THEN 1.0 ELSE 0.0 END"
                    )

                keyword_match_sql = " OR ".join(keyword_conditions)
                keyword_score_sql = f"({' + '.join(keyword_score_parts)}) / {len(terms)}.0"
                match_conditions = [keyword_match_sql]
                if tsquery_or:
                    params["tsq"] = tsquery_or
                    ts_rank_sql = "ts_rank_cd(to_tsvector('simple', document), to_tsquery('simple', :tsq))"
                    match_conditions.insert(
                        0,
                        "to_tsvector('simple', document) @@ to_tsquery('simple', :tsq)"
                    )
                else:
                    ts_rank_sql = "0.0"
                relevance_score_sql = f"({ts_rank_sql} + {keyword_score_sql})"
                base_sql = (
                    "SELECT id, document, cmetadata, "
                    f"{relevance_score_sql} AS relevance_score "
                    "FROM langchain_pg_embedding "
                    "WHERE cmetadata->>'collection_name' = :collection_name "
                    f"AND ({' OR '.join(match_conditions)}) "
                )

                if knowledge_base_id:
                    base_sql += "AND cmetadata->>'knowledge_base_id' = :kb_id "
                    params["kb_id"] = str(knowledge_base_id)

                base_sql += "ORDER BY relevance_score DESC LIMIT :limit"

                res2 = await self.db.execute(text(base_sql), params)
                rows = res2.fetchall()
                results: List[tuple] = []
                for r in rows:
                    doc_text = r[1]
                    metadata = r[2] or {}
                    page_content = doc_text
                    lc_doc = LangChainDocument(page_content=page_content, metadata=metadata)
                    results.append((lc_doc, float(r[3]) if r[3] is not None else 0.0))
                set_span_outputs(
                    span,
                    {
                        "count": len(results),
                        "results": [
                            {
                                "document_id": d.metadata.get("document_id"),
                                "chunk_index": d.metadata.get("chunk_index"),
                                "score": round(float(s), 4),
                                "preview": d.page_content[:120],
                            }
                            for d, s in results[:10]
                        ],
                    },
                )
                return results
            except Exception as e:
                logger.warning(f"tsvector搜索错误: {e}")
                await self.db.rollback()
                set_span_attributes(span, {"search_error": str(e)[:200]})
                set_span_outputs(span, {"count": 0, "results": []})
                return []

    async def _merge_docs_with_scores(
        self,
        content_results: List[tuple],
        text_results: List[tuple],
        query: str,
        top_k: int = 5,
        min_similarity_score: float = 0.2
    ) -> (List[LangChainDocument], List[Dict[str, Any]]):
        """
        使用可配置的融合方法合并向量内容结果和PostgreSQL tsvector结果。
        支持RRF（倒数排名融合）和加权和方法，可选择重排。
        """
        try:
            merged_map: Dict[tuple, Dict[str, Any]] = {}

            normalized_content_results = [
                result
                for result in self._normalize_scores(content_results)
                if result[2] >= min_similarity_score
            ]
            normalized_text_results = [
                result
                for result in self._normalize_scores(text_results)
                if result[2] >= min_similarity_score
            ]

            # 收集向量搜索结果
            for doc, raw_score, normalized_score in normalized_content_results:
                key = (doc.metadata.get("document_id"), doc.metadata.get("chunk_index"))
                merged_map[key] = merged_map.get(key, {"doc": doc, "content_score": 0.0})
                merged_map[key]["doc"] = doc
                merged_map[key]["content_score"] = normalized_score
                merged_map[key]["content_score_raw"] = raw_score

            # 集成tsvector文本搜索结果
            for doc, raw_score, normalized_score in normalized_text_results:
                key = (doc.metadata.get("document_id"), doc.metadata.get("chunk_index"))
                entry = merged_map.get(key, {"doc": doc, "content_score": 0.0})
                entry["doc"] = entry.get("doc") or doc
                entry["text_score"] = normalized_score
                entry["text_score_raw"] = raw_score
                merged_map[key] = entry

            # 合并分数：优先考虑向量相似性，然后是关键词匹配
            combined_list: List[tuple] = []
            for key, entry in merged_map.items():
                content_score = float(entry.get("content_score", 0.0))
                text_score = float(entry.get("text_score", 0.0))
                # 加权组合：使用配置文件中的权重
                combined_score = (settings.RAG_CONTENT_WEIGHT * content_score +
                                settings.RAG_TEXT_WEIGHT * text_score)
                combined_list.append((entry["doc"], combined_score, entry))

            # 按combined_score降序排序（更高相关性优先）
            combined_list.sort(key=lambda x: x[1], reverse=True)

            # 构建输出
            top = combined_list[:top_k]
            docs: List[LangChainDocument] = []
            sources: List[Dict[str, Any]] = []
            for doc, combined_score, entry in top:
                final_page_content = doc.page_content
                final_doc = LangChainDocument(page_content=final_page_content, metadata=doc.metadata)
                docs.append(final_doc)
                sources.append({
                    "document_id": doc.metadata.get("document_id"),
                    "document_title": doc.metadata.get("filename", "Unknown"),
                    "chunk_id": doc.metadata.get("chunk_id"),
                    "chunk_index": doc.metadata.get("chunk_index", 0),
                    "content": final_page_content,
                    "combined_score": float(combined_score),
                    "content_score": float(entry.get("content_score", 0.0)),
                    "content_score_norm": float(entry.get("content_score", 0.0)),
                    "content_score_raw": float(entry.get("content_score_raw", 0.0)),
                    "text_score": float(entry.get("text_score", 0.0)),
                    "text_score_norm": float(entry.get("text_score", 0.0)),
                    "text_score_raw": float(entry.get("text_score_raw", 0.0)),
                    "metadata": doc.metadata
                })

            # 如果启用则应用重排
            if settings.RERANK_ENABLED and self.rerank_service.is_enabled():
                docs, sources = await self.rerank_service.rerank_documents(
                    query=query,
                    documents=docs,
                    sources=sources,
                    top_k=settings.RERANK_FINAL_K
                )
            else:
                # 如果没有重排则只取top_k
                docs = docs[:top_k]
                sources = sources[:top_k]

            return docs, sources

        except Exception as e:
            logger.warning(f"合并多路径结果时出错: {e}")
            # 备用方案：仅返回content_results
            docs = [doc for doc, _ in content_results[:top_k]]
            sources = []
            for doc, score in content_results[:top_k]:
                sources.append({
                    "document_id": doc.metadata.get("document_id"),
                    "document_title": doc.metadata.get("filename", "Unknown"),
                    "chunk_id": doc.metadata.get("chunk_id"),
                    "chunk_index": doc.metadata.get("chunk_index", 0),
                    "content": doc.page_content,
                    "combined_score": float(score),
                    "content_score": float(score),
                    "text_score": 0.0,
                    "metadata": doc.metadata
                })
            return docs, sources

    def _kb_answer_messages(
        self,
        docs: List[LangChainDocument],
        conversation_history: List[Dict[str, str]],
        question: str,
    ) -> List[BaseMessage]:
        """RAG 有上下文回答的送模型消息序列(T4 渲染接缝)。

        骨架=``rag.answer``(system 含 {{context}} 槽 + human {{question}} 槽,
        loader 三级解析渲染);检索文档正文序列化后走**数据块**槽位(ADR 0003),
        对话历史仅是消息数据,由代码组装在 system 与 human 之间——最终序列与
        迁移前(ChatPromptTemplate + MessagesPlaceholder)逐条一致。
        """
        context = "\n\n".join(doc.page_content for doc in docs)
        msgs = render_messages_safe(
            load_prompt(RAG_ANSWER),
            {"context": context, "question": question},
            roles=("system", "user"),
        )
        return [
            SystemMessage(content=msgs[0]["content"]),
            *self._to_chat_history(conversation_history),
            HumanMessage(content=msgs[1]["content"]),
        ]

    def _kb_routing_prompt(self, question: str) -> str:
        """KB-GENERAL 分类 prompt 文本(T4 渲染接缝)。

        骨架=``rag.kb_routing``(单条 user 消息形状,同 chat.answer_with_memory
        先例);待分类问题走 {{question}} 数据块槽,渲染成品直接
        invoke 给确定性分类器 LLM(迁移前是 f-string 内联拼整段,形状不变)。
        """
        return message_text_safe(
            load_prompt(RAG_KB_ROUTING), {"question": question}, role="user"
        )

    def _should_use_knowledge_base(self, question: str) -> bool:
        """决定用户问题是否应使用知识库检索。
        如果返回True则应使用KB，否则返回False。
        """
        try:
            # 先做高置信度闲聊预筛，避免为明确闲聊问题调用分类模型
            chitchat_patterns = [
                r"^(你好|您好|嗨|哈喽|哈啰|hello|hi)(呀|啊|哦|哟|嘛)?$",
                r"^(早上好|上午好|中午好|下午好|晚上好|晚安)$",
                r"^(谢谢|感谢|多谢)(你|您)?(了|啦|呀)?$",
                r"^(再见|拜拜|bye|回头见|下次见)(了|啦)?$",
                r"^(你是谁|你叫什么|介绍一下你自己|你能做什么)$",
                r"^(讲|说)(一个|个)?笑话(吧|呀)?$",
                r"^(作|写)(一首|首)?诗(吧|呀)?$",
                r"^(陪我聊聊|聊聊天|聊天|在吗|在不在)$",
            ]
            normalized_question = re.sub(r"[\W_]+", "", question.strip().lower(), flags=re.UNICODE)
            if any(re.fullmatch(pattern, normalized_question) for pattern in chitchat_patterns):
                logger.info(f"闲聊正则预筛命中，跳过KB检索: {question}")
                return False

            # 带明确指令和示例的基于LLM的分类
            classification_prompt = self._kb_routing_prompt(question)
            # 使用确定性分类器LLM
            from langchain_openai import ChatOpenAI
            classifier_api_key, classifier_base_url, classifier_model = settings.chat_endpoint
            classifier_llm = ChatOpenAI(
                model=classifier_model,
                api_key=classifier_api_key,
                base_url=classifier_base_url,
                temperature=0,
                max_tokens=50
            )
            resp = classifier_llm.invoke(classification_prompt, config=tracing_config())
            content = getattr(resp, "content", str(resp))
            logger.info(f"KB意图分类结果: question='{question[:50]}...', response='{content}'")
            # 如果明确包含 GENERAL 且不包含 KB，不走知识库
            if "GENERAL" in (content or "").upper() and "KB" not in (content or "").upper():
                return False
            # 其余情况一律走知识库（默认走 KB 更安全）
            return True
        except Exception as e:
            logger.warning(f"KB意图检测失败，默认使用KB: {e}")
            return True

    def _general_chat_messages(
        self, conversation_history: List[Dict[str, str]], question: str
    ) -> List[BaseMessage]:
        """无 KB 上下文直答的送模型消息序列(T4 渲染接缝)。

        骨架=``rag.general_answer``(system 固定文案 + human {{question}} 槽,
        loader 三级解析渲染);历史数据组装在两者之间,最终序列与迁移前逐条一致
        (KB 未命中与无文档回退两个分支共用本接缝)。
        """
        msgs = render_messages_safe(
            load_prompt(RAG_GENERAL_ANSWER), {"question": question}, roles=("system", "user")
        )
        return [
            SystemMessage(content=msgs[0]["content"]),
            *self._to_chat_history(conversation_history),
            HumanMessage(content=msgs[1]["content"]),
        ]

    async def ask_question_stream(
        self,
        question: str,
        user_id: UUID,
        knowledge_base_id: Optional[UUID] = None,
        conversation_history: Optional[List[Dict[str, str]]] = None,
        context_limit: int = settings.CONTEXT_LIMIT
    ):
        """
        使用RAG工作流进行流式响应的问题提问（观测门面埋点外壳）。

        根 span `rag.ask_question` 把意图分类、查询改写、两路检索、重排、最终生成
        （含 langchain/openai autolog 自动产生的子 span）聚进同一条 trace；
        未启用时直接透传 _ask_question_stream_impl，零开销。

        Args:
            question: 用户问题
            user_id: 用于文档过滤的用户ID
            knowledge_base_id: 可选的知识库ID用于过滤
            conversation_history: 之前的对话消息
            context_limit: 要检索的最大上下文文档数

        Yields:
            包含流式响应数据的字典
        """
        if not is_enabled():
            async for chunk in self._ask_question_stream_impl(
                question, user_id, knowledge_base_id, conversation_history, context_limit
            ):
                yield chunk
            return

        answer_parts: List[str] = []
        num_sources = 0
        context_used = None
        with traced_span(
            "rag.ask_question",
            "CHAIN",
            inputs={
                "question": question,
                "user_id": str(user_id),
                "knowledge_base_id": str(knowledge_base_id) if knowledge_base_id else None,
                "context_limit": context_limit,
                "history_turns": len(conversation_history or []),
            },
            user=str(user_id),
        ) as span:
            async for chunk in self._ask_question_stream_impl(
                question, user_id, knowledge_base_id, conversation_history, context_limit
            ):
                if isinstance(chunk, dict):
                    ctype = chunk.get("type")
                    if ctype == "chunk":
                        answer_parts.append(str(chunk.get("content") or ""))
                    elif ctype == "start":
                        num_sources = chunk.get("num_sources", 0)
                        context_used = chunk.get("context_used")
                    elif ctype == "end":
                        num_sources = chunk.get("num_sources", num_sources)
                    elif ctype == "error":
                        set_span_attributes(span, {"rag_error": str(chunk.get("error"))[:200]})
                yield chunk

            answer = "".join(answer_parts)
            set_span_outputs(
                span,
                {
                    "answer": answer,
                    "answer_chars": len(answer),
                    "context_used": context_used,
                    "num_sources": num_sources,
                },
            )

    async def _ask_question_stream_impl(
        self,
        question: str,
        user_id: UUID,
        knowledge_base_id: Optional[UUID] = None,
        conversation_history: Optional[List[Dict[str, str]]] = None,
        context_limit: int = settings.CONTEXT_LIMIT
    ):
        """RAG 流式问答主流程（检索两路 + 合并重排 + 生成），埋点见 ask_question_stream 外壳。"""
        try:
            conversation_history = conversation_history or []

            # 首先进行意图检测
            use_kb = self._should_use_knowledge_base(question)
            print('use_kb=======', use_kb)
            # 如果提供了特定的知识库，总是使用KB检索
            # if knowledge_base_id:
            #     use_kb = True

            logger.info(f"ask_question_stream: use_kb={use_kb}, knowledge_base_id={knowledge_base_id}, user_id={user_id}")

            # 不使用知识库，直接访问LLM对话
            if not use_kb:
                # 流式传输不使用KB检索的通用LLM答案
                yield {
                    "type": "start",
                    "question": question,
                    "sources": [],
                    "context_used": False,
                    "num_sources": 0
                }
                yield {
                    "type": "chunk",
                    "content": "说明：以下回复为通用闲聊内容，不是从知识库中获取的。\n\n"
                }
                try:
                    general_messages = self._general_chat_messages(conversation_history, question)
                    # 使用真正的流式输出
                    async for chunk in (self.llm | StrOutputParser()).astream(general_messages, config=tracing_config()):
                        # 处理不同类型的chunk
                        if isinstance(chunk, str):
                            if chunk.strip():  # 只发送非空字符串
                                yield {"type": "chunk", "content": chunk}
                        elif isinstance(chunk, dict):
                            # 处理字典类型的chunk
                            if "content" in chunk and chunk["content"].strip():
                                yield {"type": "chunk", "content": chunk["content"]}
                            elif "output" in chunk and chunk["output"].strip():
                                yield {"type": "chunk", "content": chunk["output"]}
                    
                    yield {"type": "end", "complete": True, "sources": [], "num_sources": 0}
                except GeneratorExit:
                    logger.info("客户端断开连接，停止流式响应")
                    return
                except Exception as e:
                    logger.error(f"流式响应生成错误: {str(e)}")
                    yield {"type": "error", "error": str(e)}
                return



            print('conversation_history =======', conversation_history)
            # 可选地为KB检索增强查询：查询语句改写
            enhance = self._enhance_query_for_kb(question, conversation_history)
            print('enhance=======', enhance)
            # 改写后的query
            rewritten_query = enhance.get("rewritten_query", question)
            print('rewritten_query=======', rewritten_query)
            # 扩展关键字
            expanded_keywords = enhance.get("expanded_keywords", [])
            print('expanded_keywords=======', expanded_keywords)

            # 为用户的文档创建集合名称（仅块）
            collection_name = f"document_chunks_{user_id}".replace("-", "_")

            # 连接到向量存储
            vector_store = PGVector(
                connection=self.connection_string,
                embeddings=self.embeddings,
                collection_name=collection_name,
                use_jsonb=True
            )

            # 构建过滤条件
            filter_conditions = {}
            if knowledge_base_id:
                filter_conditions["knowledge_base_id"] = str(knowledge_base_id)

            # 多路径检索：内容（向量）+ 文本（tsvector）
            # PGVector 检索：内部 embeddings（openai SDK）由 autolog 采集，
            # 检索本体（SQL 相似度查询）autolog 抓不到，补 RETRIEVER span
            with traced_span(
                "rag.retrieve.vector",
                "RETRIEVER",
                inputs={
                    "query": rewritten_query,
                    "k": context_limit,
                    "collection": collection_name,
                    "filter": filter_conditions or None,
                },
            ) as vspan:
                content_results = vector_store.similarity_search_with_relevance_scores(
                    rewritten_query,
                    k=context_limit,
                    filter=filter_conditions if filter_conditions else None
                )
                set_span_outputs(
                    vspan,
                    {
                        "count": len(content_results),
                        "results": [
                            {
                                "document_id": d.metadata.get("document_id"),
                                "chunk_index": d.metadata.get("chunk_index"),
                                "score": round(float(s), 4),
                                "preview": d.page_content[:120],
                            }
                            for d, s in content_results[:10]
                        ],
                    },
                )
            text_results = await self._tsvector_search(
                collection_name,
                question,
                k=context_limit,
                knowledge_base_id=knowledge_base_id,
                extra_terms=expanded_keywords
            )

            # # 调试：输出两个路径的结果对比
            # logger.info(f"=== 向量搜索结果 (content_results) ===")
            # for i, (doc, score) in enumerate(content_results):
            #     logger.info(f"向量结果 {i+1}: 分数={score:.4f}, 文档ID={doc.metadata.get('document_id')}, 块索引={doc.metadata.get('chunk_index')}")
            #     logger.info(f"内容预览: {doc.page_content[:200]}...")
            
            # logger.info(f"=== 全文检索结果 (text_results) ===")
            # for i, (doc, score) in enumerate(text_results):
            #     logger.info(f"文本结果 {i+1}: 分数={score:.4f}, 文档ID={doc.metadata.get('document_id')}, 块索引={doc.metadata.get('chunk_index')}")
            #     logger.info(f"内容预览: {doc.page_content[:200]}...")

            # 合并并选择最终文档和来源
            relevant_docs, sources = await self._merge_docs_with_scores(
                content_results,
                text_results,
                question,
                top_k=context_limit,
                min_similarity_score=settings.RAG_MIN_SIMILARITY_SCORE
            )

            # 没有足够相关的文档时，直接走纯 LLM 生成
            if not relevant_docs:
                yield {
                    "type": "start",
                    "question": question,
                    "query_rewrite": {
                        "rewritten_query": rewritten_query,
                        "expanded_keywords": expanded_keywords
                    },
                    "sources": [],
                    "context_used": False,
                    "num_sources": 0
                }

                try:
                    general_messages = self._general_chat_messages(conversation_history, question)
                    async for chunk in (self.llm | StrOutputParser()).astream(general_messages, config=tracing_config()):
                        if isinstance(chunk, str):
                            if chunk.strip():
                                yield {"type": "chunk", "content": chunk}
                        elif isinstance(chunk, dict):
                            if "content" in chunk and chunk["content"].strip():
                                yield {"type": "chunk", "content": chunk["content"]}
                            elif "output" in chunk and chunk["output"].strip():
                                yield {"type": "chunk", "content": chunk["output"]}
                    yield {"type": "end", "complete": True, "sources": [], "num_sources": 0}
                except GeneratorExit:
                    logger.info("客户端断开连接，停止纯LLM流式响应")
                    return
                except Exception as e:
                    logger.error(f"纯LLM流式响应生成错误: {str(e)}")
                    yield {"type": "error", "error": str(e)}
                return

            # 使用来源产生初始数据
            yield {
                "type": "start",
                "question": question,
                "query_rewrite": {
                    "rewritten_query": rewritten_query,
                    "expanded_keywords": expanded_keywords
                },
                "sources": sources,
                "context_used": True,
                "num_sources": len(sources)
            }

            # 预检索文档已渲染进取舍消息序列(无额外检索)
            rag_messages = self._kb_answer_messages(relevant_docs, conversation_history, question)

            # 流式传输LLM的响应
            try:
                # 使用真正的流式输出
                async for chunk in (self.llm | StrOutputParser()).astream(rag_messages, config=tracing_config()):
                    # 处理不同类型的chunk
                    if isinstance(chunk, str):
                        if chunk.strip():  # 只发送非空字符串
                            yield {"type": "chunk", "content": chunk}
                    elif isinstance(chunk, dict):
                        # 处理字典类型的chunk
                        if "content" in chunk and chunk["content"].strip():
                            yield {"type": "chunk", "content": chunk["content"]}
                        elif "output" in chunk and chunk["output"].strip():
                            yield {"type": "chunk", "content": chunk["output"]}
                    
            except GeneratorExit:
                logger.info("客户端断开连接，停止RAG流式响应")
                return
            except Exception as e:
                logger.error(f"RAG流式响应生成错误: {str(e)}")
                yield {"type": "error", "error": str(e)}

            # 使用来源产生完成信号以供前端显示
            yield {
                "type": "end",
                "complete": True,
                "sources": sources,
                "num_sources": len(sources)
            }

        except Exception as e:
            logger.error(f"流式RAG问答中出错: {e}")
            yield {
                "type": "error",
                "error": str(e)
            }


    async def get_conversation_context(
        self,
        conversation_history: List[Dict[str, str]],
        max_messages: int = 10
    ) -> List[Dict[str, str]]:
        """
        处理对话历史以获取上下文

        Args:
            conversation_history: 对话消息列表
            max_messages: 要保留的最大消息数

        Returns:
            处理后的对话历史
        """
        if not conversation_history:
            return []

        # 仅保留最后max_messages条消息
        recent_history = conversation_history[-max_messages:]

        # 为LangChain格式化
        formatted_history = []
        for msg in recent_history:
            if msg.get("role") == "user":
                formatted_history.append({"role": "human", "content": msg["content"]})
            elif msg.get("role") == "assistant":
                formatted_history.append({"role": "ai", "content": msg["content"]})

        return formatted_history
