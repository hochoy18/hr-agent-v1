"""
    应用程序配置设置
"""
from pathlib import Path
from typing import List, Optional
from pydantic import field_validator, Field
from pydantic_settings import BaseSettings


'''
    config.py 是后端的全局配置文件：
        项目里很多模块都会导入这里的 settings，统一读取应用端口、数据库、LLM、RAG、上传、日志等配置。
        Settings继承自 pydantic_settings.BaseSettings。配置值可以来自两处：
            1. 类里写的默认值。
            2. .env 文件或环境变量中的同名配置。
'''

class Settings(BaseSettings):
    """应用程序设置"""

    # 基本应用设置:
    #   定义项目名称、版本、调试模式、监听地址和端口：
    PROJECT_NAME: str = "HR Agent"
    VERSION: str = "1.0.0"
    DEBUG: bool = False
    HOST: str = "0.0.0.0"
    PORT: int = 8000

    # API设置
    API_V1_STR: str = "/api/v1"

    # 安全设置
    SECRET_KEY: str = "your-secret-key-change-in-production"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 8  # 8天

    # CORS设置
    BACKEND_CORS_ORIGINS: List[str] = ["http://localhost:3000", "http://localhost:8080"]

    @field_validator("BACKEND_CORS_ORIGINS", mode="before")
    @classmethod
    def assemble_cors_origins(cls, v):
        """
            组装CORS源

            assemble_cors_origins() 是一个字段校验器:
                1. 如果是普通逗号字符串，就拆成列表；
                2. 如果已经是列表或JSON字符串，就直接返回
        """
        if isinstance(v, str) and not v.startswith("["):
            return [i.strip() for i in v.split(",")]
        elif isinstance(v, (list, str)):
            return v
        raise ValueError(v)

    # 数据库设置:
    #    DATABASE_URL是完整连接串，
    #    DATABASE_POOL_SIZE 和 DATABASE_MAX_OVERFLOW 控制 SQLAlchemy连接池。
    DATABASE_URL: str = "postgresql://username:password@localhost:5432/hr_agent"
    DATABASE_HOST: str = "localhost"
    DATABASE_PORT: int = 5432
    DATABASE_NAME: str = "hr_agent"
    DATABASE_USER: str = "username"
    DATABASE_PASSWORD: str = "password"
    DATABASE_POOL_SIZE: int = 10
    DATABASE_MAX_OVERFLOW: int = 20

    # 远程服务配置
    HR_SERVICE_HOST: str = "127.0.0.1"
    HR_SERVICE_PORT: int = 8000
    HR_SERVICE_APIKEY: str = "your - api - key"

    @property
    def DATABASE_NAME_FROM_URL(self) -> str:
        """
            从DATABASE_URL中提取数据库名称：
                DATABASE_NAME_FROM_URL 会从 DATABASE_URL 最后一个 / 后面提取数据库名。
                如果 URL 不符合格式，则返回 DATABASE_NAME。
        """
        if "/" in self.DATABASE_URL:
            return self.DATABASE_URL.split("/")[-1]
        return self.DATABASE_NAME


    # AI / RAG 配置
    """
        AI 能力相关配置：
            VECTOR_DIMENSION：向量维度，当前是 1536。
            LLM_API_KEY、LLM_BASE_URL、LLM_MODEL：大模型配置（直连时生效）。
            GATEWAY_API_KEY、GATEWAY_BASE_URL、GATEWAY_MODEL：AI 网关，OpenAI 兼容（仅 chat 的模型调用，网关优先）。
            EMBEDDING_API_KEY、EMBEDDING_BASE_URL、EMBEDDING_MODEL： Embedding配置。
            QWEN_API_KEY、QWEN_MODEL： 通义千问重排模型配置。
            RERANK_ENABLED、RERANK_TOP_K、RERANK_FINAL_K：重排开关和数量。
            KB_QUERY_ENHANCE_ENABLED、KB_QUERY_EXPANSION_MAX_TERMS：知识库查询改写配置。
            RAG_CONTENT_WEIGHT、RAG_TEXT_WEIGHT、RAG_MIN_SIMILARITY_SCORE：RAG 检索结果打分权重和过滤阈值。
            CONTEXT_LIMIT：检索上下文文档数量。
        这些配置会被知识库、RAG、重排、LLM 服务等模块使用。
    """

    # 向量数据库设置
    VECTOR_DIMENSION: int = 1536  # 通义千问 text-embedding-v1维度

    # LLM设置
    LLM_API_KEY: Optional[str] = None
    LLM_BASE_URL: Optional[str] = None
    LLM_MODEL: str = "qwen-max"

    # AI Gateway 设置（OpenAI 兼容网关，仅切换 chat 的网关路径；embedding/重排/ASR 不受影响）：
    #   配置 GATEWAY_BASE_URL 即走网关，留空回退 LLM_* 直连；
    #   网关不校验客户端 key（凭证在服务端配置），GATEWAY_API_KEY 非空占位即可；
    #   GATEWAY_MODEL 为网关 endpoint 名（网关侧创建），为空时复用 LLM_MODEL。
    GATEWAY_API_KEY: Optional[str] = None
    GATEWAY_BASE_URL: Optional[str] = None
    GATEWAY_MODEL: Optional[str] = None

    @property
    def chat_endpoint(self) -> tuple:
        """chat 网关路径生效的 (api_key, base_url, model)：网关优先，未配置回退 LLM_* 直连。"""
        if self.GATEWAY_BASE_URL:
            return (
                self.GATEWAY_API_KEY or "EMPTY",
                self.GATEWAY_BASE_URL,
                self.GATEWAY_MODEL or self.LLM_MODEL,
            )
        return (
            self.LLM_API_KEY,
            self.LLM_BASE_URL or "https://dashscope.aliyuncs.com/compatible-mode/v1",
            self.LLM_MODEL,
        )

    # —— JD 解析统一（票 #38）临时开关：一版后连同 legacy 通道一起删除 ——
    #   CHANNEL：strict=json_schema strict 直连 LLMClient（默认，正则兜底只在 legacy 启用）；
    #           legacy=旧 LLMService 自由文本通道（含正则兜底抢救）。
    #   TEMPERATURE/ENABLE_THINKING：strict 通道「三变量两极」A/B 的另一极入口
    #           （生产形态恒 0/false，Qwen Flash 系结构化输出须关思考）。
    JD_PARSE_REQUIREMENTS_CHANNEL: str = "strict"
    JD_PARSE_TEMPERATURE: float = 0.0
    JD_PARSE_ENABLE_THINKING: bool = False

    # ReAct 路由设置：react=规则未命中时走只读工具 ReAct 循环（默认）；rule=仅本地规则（LLM 路由开关关闭）
    AGENT_ROUTER_MODE: str = "react"
    AGENT_ROUTER_MODEL: Optional[str] = None  # 为空时复用 LLM_MODEL
    AGENT_ROUTER_TIMEOUT_SECONDS: float = 20.0
    AGENT_ROUTER_RECURSION_LIMIT: int = 8
    AGENT_ROUTER_MAX_TOKENS: int = 800
    # 模型偶发不调用结构化输出工具时，同一路由的最大尝试次数（>=1）
    AGENT_ROUTER_MAX_ATTEMPTS: int = 2

    # 嵌入设置
    EMBEDDING_API_KEY: Optional[str] = None
    EMBEDDING_BASE_URL: Optional[str] = None
    EMBEDDING_MODEL: str = "text-embedding-v1"

    # Qwen设置
    QWEN_API_KEY: Optional[str] = None
    QWEN_MODEL: str = "gte-rerank-v2"  # 默认Qwen重排模型

    # 文件上传设置
    MAX_FILE_SIZE: int = 10 * 1024 * 1024  # 10MB
    UPLOAD_DIR: str = "uploads"

    # Dify 工作流配置
    DIFY_BASE_URL: str = "http://nginx.docker.orb.local/v1"
    DIFY_API_KEY: str = "app-kHoePjQmmYfjsKNbjiPRcsWZ"
    DIFY_USER_ID: str = "hr-agent-user"

    # 腾讯会议 MCP（个人版可用；Token 等同于账号身份，不要提交到仓库）
    TENCENT_MEETING_TOKEN: Optional[str] = None
    TENCENT_MEETING_MCP_URL: str = "https://mcp.meeting.tencent.com/mcp/wemeet-open/v1"
    TENCENT_MEETING_SKILL_VERSION: str = "v1.1.0"

    # 面试结果分析
    INTERVIEW_MEDIA_MAX_MB: int = 500
    # 送进打分提示词的转写上限；超长时中间部分会被截断（问答抽取不受此限制，始终用全文）
    INTERVIEW_ANALYSIS_MAX_CHARS: int = 60000
    # 打分采样单次输出上限（qa_pairs 已拆出，这里只需容纳维度/证据/总结）
    INTERVIEW_ANALYSIS_MAX_TOKENS: int = 8000
    # qa_pairs 落库条数上限，仅作防护，实际按转写真实轮次输出
    INTERVIEW_ANALYSIS_MAX_QA_PAIRS: int = 300
    # 面试 LLM 调用固定采样种子：temperature=0 仍不保证确定性，固定 seed 压重复分析的分数漂移；0 表示不传
    INTERVIEW_LLM_SEED: int = 42
    # 问答抽取始终一次送完整份转写；超过该长度时只告警（输出可能触及 max_tokens 被截断）
    INTERVIEW_QA_WARN_CHARS: int = 24000
    INTERVIEW_QA_MAX_TOKENS: int = 16000
    DASHSCOPE_ASR_MODEL: str = "paraformer-realtime-v2"

    # 重排设置
    RERANK_ENABLED: bool = True  # 启用重排（使用Qwen模型）
    RERANK_TOP_K: int = 10  # 需要重排的候选项数量
    RERANK_FINAL_K: int = 10  # 重排后的最终结果数量

    # 查询改写设置
    KB_QUERY_ENHANCE_ENABLED: bool = True  # 启用查询改写功能
    KB_QUERY_EXPANSION_MAX_TERMS: int = 6  # 查询扩展最大术语数量

    # RAG 分数组合权重设置
    RAG_CONTENT_WEIGHT: float = 0.7  # 向量相似度权重
    RAG_TEXT_WEIGHT: float = 0.3  # 文本匹配权重
    RAG_MIN_SIMILARITY_SCORE: float = 0.2  # 低于该阈值的检索结果将被过滤

    # 上下文设置
    CONTEXT_LIMIT: int = Field(10, description="要检索的上下文文档数量")  # 要检索的上下文文档数量

    # Langfuse 可观测性（ADR 0004 取代 MLflow；PR-1 起观测门面走这里）
    # LANGFUSE_ENABLED=False 时观测门面对 Langfuse 全部退化为 no-op，业务零影响。
    # 三键由 .env/env 注入；SDK 原生会自读环境变量 LANGFUSE_*，但 pydantic-settings
    # 不落 os.environ，故门面显式传参（见 observability.init_observability）。
    LANGFUSE_ENABLED: bool = False
    LANGFUSE_BASE_URL: str = "https://cloud.langfuse.com"
    LANGFUSE_PUBLIC_KEY: str = ""
    LANGFUSE_SECRET_KEY: str = ""
    # trace 归属环境（Langfuse project 内多环境隔离；默认 development，§2）
    LANGFUSE_ENVIRONMENT: str = "development"

    # Langfuse Prompt Registry 运行时解析（ADR 0002/0004；与 trace 开关相互独立）：
    #   LANGFUSE_PROMPTS_ENABLED=False（默认）= 所有调用点直通兜底常量，零网络；
    #   LANGFUSE_PROMPTS_GROUPS = 分组白名单（名字首段），逗号分隔，如 "global,router"；
    #     启用与回滚的最小单位是分组（CONTEXT.md「分组」），未列入的分组不受影响；
    #   LANGFUSE_PROMPTS_LABEL = 解析用的 prompt label，默认 production（人工晋升，
    #     ADR 0001；平台约束 label 字符集 [a-z0-9_.-] ≤36）；
    #   LANGFUSE_PROMPTS_CACHE_TTL_SECONDS = 进程内解析缓存 TTL，0 = 每次直连 registry。
    # registry 失联自动回退兜底常量并打 WARNING，绝不阻断业务。
    LANGFUSE_PROMPTS_ENABLED: bool = False
    LANGFUSE_PROMPTS_GROUPS: str = ""
    LANGFUSE_PROMPTS_LABEL: str = "production"
    LANGFUSE_PROMPTS_CACHE_TTL_SECONDS: int = 60

    # 日志设置
    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: str = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"

    # 远程服务请求/响应日志设置
    REMOTE_SERVICE_LOG_ENABLED: bool = False  # 是否输出远程服务请求/响应详情

    """
        model_config 是 pydantic-settings 的配置项，用来告诉 Settings 这个配置类怎么读取和处理配置。
          1. env_file：指定从哪个 .env 文件读取配置。
          2. 所以 Settings() 初始化时，会自动读取 backend/.env 里的环境变量
          3. 如果 .env里有, Settings类没有声明的配置项，就忽略它，不报错。
    
        参数说明：
          env_file： .env 文件路径是 backend/.env。
          case_sensitive： 环境变量大小写敏感。
          extra： .env 里多出来但 Settings 没定义的字段会被忽略，不会报错。
    """
    model_config = {
        "env_file": Path(__file__).parent.parent.parent / ".env",  # 正确的.env文件路径
        "case_sensitive": True,
        "extra": "ignore"
    }


settings = Settings()
