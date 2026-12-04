# Prompt 资产模型:调用点粒度、messages 模板、两级命名、片段最小化

项目 95% 的 prompt 是 f-string 把指令与数据混在一起内联的。我们决定资产形态:**每个 LLM 调用点一个 prompt 对象**,template 用 chat messages(system 一条 + user 骨架一条);简历全文、候选人列表等动态**数据块**由代码序列化后填入 `{{data_block}}` 槽,不进注册表;名字用 `<分组>.<角色>` 两级小写(如 `rag.answer`、`interview.analysis`)并视为不可变标识符;pydantic `response_format` 留在代码,registry 只管文本。

## Considered Options

- **只登记 system、user 全留代码**:实现最省,但 trace/UI 里看不到完整往返形状,预览与调试割裂。被否。
- **更深的命名层级**(`hr.agent.rag.answer`):冗长、检索差。被否。

## Consequences

- 复用且已漂移的共享文本单独立户为片段(首个也是当前唯一一个:`fragments.memory_header`,宿主模板留 `{{memory_section}}` 槽);一行以内的措辞重复直接内联,不建片段——避免组合机制膨胀。
- 边界决策:Dify 平台侧指令**不收编**(影子 prompt 登记只能记录"我们发了什么",管不住平台真源,推迟到有跨平台追溯需求);`SKILL.md` 保持数据文件,注入 prompt 但不进注册表;两处死 prompt(`summarize_text`、`_build_evaluation_prompt`)直接删除,不迁移。
- 迁移前置:Phase 0 先把 39 个调用点收口到 ~25(合并记忆前缀 ×4、邮件草稿 ×2、JD/评分生成 ×2),防止把重复版本化。
