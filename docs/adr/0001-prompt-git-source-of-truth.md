# Prompt 事实源在 Git,MLflow registry 只做单向镜像

> **Amended by ADR-0004(2026-12-10)**:镜像载体由 MLflow registry 换为 Langfuse prompt 管理(`@production` 别名 → production label,人工 UI 晋升不变)。本 ADR 的核心决策——git 唯一事实源、单向同步、评估确认后才晋升——不受影响;标题中的 "MLflow" 作历史记录保留。

项目约 25 个静态 prompt 骨架散落在全集 ~39 个调用点,同一句"历史对话记忆"前缀已在 4 处漂移。我们决定:prompt 的唯一事实源(source of truth)是代码仓库 `backend/app/prompts/` 中的常量,`scripts/sync_prompts.py` 按内容 hash 幂等地 `register_prompt` 进 MLflow registry(新版本自动带 git_sha tag),`@production` 别名由人工在评估确认后晋升;pytest 里的一致性测试负责暴露"registry 落后于 Git"的漂移。

## Considered Options

- **registry 为源**(MLflow UI 直接编辑新版本):发布不用发版、非开发同学可改;但失去 PR review/diff/回滚,prompt 演进会与代码和 deepeval 用例脱钩。被否。
- **双轨**(Git 为源 + 允许 UI 紧急热修,下个 sync 报警合并):保留被否;若将来出现真正的紧急修文案需求再升级到此形态。

## Consequences

- 在 UI 里改 registry 内容 = 制造漂移,必须回到 Git 改。
- sync 是手动动作(无 CI,`.github/` 不存在);忘跑由一致性测试兜底。
- 面试链自研的版本号 `v3.5-rule-scored` 由 registry 的 name/version 取代。
