"""Prompt 事实源模块(ADR 0001 指定的落点)。

- Phase 0:把已漂移的重复集群合并到这里,每处文案只有一个定义。
- Phase 1(T2,本票):在此之上补名字登记与三级解析加载器;本目录常量即
  sync 的事实源,同时是加载器的兜底常量(镜像,由 sync/一致性测试防漂)。

调用方用法:
    from app.prompts.catalog import GLOBAL_SYSTEM          # 名字常量,勿裸拼字符串
    from app.prompts.loader import load_prompt, system_prompt_text

- `fragments.py`:复用且已漂移的共享文本片段(当前唯一:`fragments.memory_header`)。
- `skill_email.py`:邮件草稿 skill 宿主 `email.skill_draft`(T8,单 user 骨架;
  SKILL.md 全文走 `{{skill_markdown}}` 数据块槽,不进 registry)与共用 builder
  `build_skill_email_draft_prompt`(流式路径与 skill 脚本两处调用,内部经 loader)。
- `dify_queries.py`:代码侧发给 Dify 工作流的 query 骨架(agent 链与端点共用;
  T7 起 JD/评分标准两 query 进 registry,`build_jd_query`/
  `build_scoring_criteria_query` 内部经 loader 取模板,签名不变)。
- `editing.py`:编辑链四宿主(T7,单 user 骨架):JD/评分标准的修改请求解析与
  重写。记忆段/原内容/修改要求走数据块槽。
- `resources.py`:删除请求解析(`resources.delete_request_parse`)与招聘需求提取
  (`jd.parse_requirements`,户头属 jd 分组,T7)。
- `interview.py`:面试链五宿主文案(T5 三:角色标注/问答判定/四维打分,system+user
  骨架;T7 二:面试计划 query、候选人指认,单 user)。规则档位文本不烘焙进来——
  渲染素材由 app/rules 每请求注入数据块槽。
- `exam.py`:试卷后台链五宿主(T8 四 + T9 一,均单 user 骨架):出题常规/面试方案
  两分支两宿主、补题指令、逐题阅卷,加端点试卷意图解析(`exam.intent_parse`,
  wf5 旁路收编;JSON 字面单括号原样)。配置行/题数行/选项行走数据块槽。
- `resume.py`:简历链两宿主(T8,单 user 骨架):JD 自动匹配、默认评分标准
  (远程 scoring-criteria 存在时在调用方整体覆盖,不经过 loader)。
- `kb_docs.py`:知识库旁路两宿主(T9,均 system+user 完整往返):文档挑选
  (`kb.document_select`)与语义切分(`docs.semantic_split`)。候选 JSON/截断正文
  走数据块槽,builder 惰性导入经 loader。
- `catalog.py`:名字登记(`<分组>.<角色>`)+ 事实源常量/兜底常量(PROMPTS)。
  无独立模块的单 user 宿主也登记在此(T9:`global.context_wrap`/
  `global.suggestions`/`router.intent_classify`,builder 在 llm/intent 服务)。
- `loader.py`:registry → TTL 缓存 → 兜底常量 三级解析 + messages 渲染(ADR 0002);
  `PROMPT=name@版本|别名[,…]` 环境变量钉注入是 A/B 的临时指向通道(T6,旁路白名单、
  压过默认与显式别名,进程级,不碰 @production)。
- `sync.py`:Git → registry 的幂等同步引擎(ADR 0001;CLI 在 scripts/sync_prompts.py,
  `--check` 只体检不写;漂移判定 `check_drift` 是 sync 计划、CLI 体检与
  tests/test_prompt_consistency.py 的唯一实现,T6/AC3)。

接缝形态有两种:T5 的面试宿主 builder 留在调用方服务(interview_service),T7 起
新宿主 builder 与本模块事实源同处(editing/resources/interview 追加宿主,惰性导入
破环,同 skill_email 先例)——两者都每请求经 loader,回滚语义一致。

动态数据(简历全文、候选人列表等)永远由调用方序列化后拼入,不在此模块承载。
"""
