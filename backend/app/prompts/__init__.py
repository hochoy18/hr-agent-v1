"""Prompt 事实源模块(ADR 0001 指定的落点)。

Phase 0(本票)只做纯重构收口:把已漂移的重复集群合并到这里,每处文案只有
一个定义。Phase 1 在此之上补名字登记(`<分组>.<角色>`)与 registry 解析/校验;
届时本目录的常量就是同步(sync)的唯一事实源。

- `fragments.py`:复用且已漂移的共享文本片段(当前唯一:`fragments.memory_header`)。
- `skill_email.py`:邮件草稿 skill 的宿主 prompt(流式路径与 skill 脚本共用)。
- `dify_queries.py`:代码侧发给 Dify 工作流的 query 骨架(agent 链与端点共用)。

动态数据(简历全文、候选人列表等)永远由调用方序列化后拼入,不在此模块承载。
"""
