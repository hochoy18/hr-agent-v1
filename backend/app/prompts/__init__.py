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
- `dify_queries.py`:代码侧发给 Dify 工作流的 query 骨架(agent 链与端点共用)。
- `interview.py`:面试链三宿主文案(角色标注/问答判定/四维打分,system+user
  骨架,T5)。规则档位文本不烘焙进来——渲染素材由 app/rules 每请求注入数据块槽。
- `exam.py`:试卷后台链四宿主(T8,均单 user 骨架):出题常规/面试方案两分支
  两宿主、补题指令、逐题阅卷。配置行/题数行/选项行走数据块槽。
- `resume.py`:简历链两宿主(T8,单 user 骨架):JD 自动匹配、默认评分标准
  (远程 scoring-criteria 存在时在调用方整体覆盖,不经过 loader)。
- `catalog.py`:名字登记(`<分组>.<角色>`)+ 事实源常量/兜底常量(PROMPTS)。
- `loader.py`:registry → TTL 缓存 → 兜底常量 三级解析 + messages 渲染(ADR 0002);
  `PROMPT=name@版本|别名[,…]` 环境变量钉注入是 A/B 的临时指向通道(T6,旁路白名单、
  压过默认与显式别名,进程级,不碰 @production)。
- `sync.py`:Git → registry 的幂等同步引擎(ADR 0001;CLI 在 scripts/sync_prompts.py,
  `--check` 只体检不写;漂移判定 `check_drift` 是 sync 计划、CLI 体检与
  tests/test_prompt_consistency.py 的唯一实现,T6/AC3)。

动态数据(简历全文、候选人列表等)永远由调用方序列化后拼入,不在此模块承载。
"""
