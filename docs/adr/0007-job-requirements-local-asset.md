# 招聘需求资产化:本地新表 job_requirements + 版本链 append-only

Status: accepted(2026-12-14)

招聘需求目前只是链路里的临时 dict:REST 侧不入库,下游(简历评估 wf3、面试大纲 wf4)要么重读 JD 文本、要么依赖自由文本 criteria——违背"确认环节的产出是唯一事实源"的设计目标。远端 HR 服务的 `scoring_criteria` 虽有 `criteria_data/scoring_dimensions` 两槽,但自首版起从未被填充(`app/schemas/scoring_criteria.py:17-19`),远端是否真存真吐结构化形态本身是票 #39 的调查项。我们决定:新建本地表 `job_requirements`——conversation_id 锚、`draft → confirmed` 状态、版本 append-only 只增不删、下游消费记版本号、存量只读回退打 deprecated;存 remote JD 时以 `meta_data` 作副本,**本地为招聘需求的事实源,远端仍为 JD 文案的事实源**。

## Considered Options

质询与裁定记录(grilling 挑战轮要求留档):

- **不建表:填远端 `scoring_criteria` 空槽 + 每评估跑运行时快照**(挑战轮提出的替代方案)——被否。理由:①槽位是单覆盖形态、无版本语义,承载不了"下游记消费版本号"与版本链回滚;②远端存储真实性未验证,资产不能押在一个连是否吐回都不确定的通道上;③快照形态每跑重建,HR 在确认环节改的权重无处安放,确认版本无法成为可审计资产。裁定:**仍建表+版本链**。
- **每次评估从 JD 文本重新解析**——现状即如此,正是本次要消灭的:同一需求在不同链路解析出不同形态,确认环节形同虚设。

## Consequences

- 新表走 `Base.metadata.create_all`(仓内零 alembic),版本链表结构后续演进必须向后兼容,加列容易改列难。
- 双写形态确立:本地写需求资产,远端写 JD 文案(meta_data 带副本)——副本与事实源漂移时以本地为准,票 #40 的闸门/软分只读 confirmed 版本,无 confirmed 即不筛不评。
- "经质询仍建表"本身就是结论:未来再提"用远端槽位替代"时,先回答上面三条再议。

## 订正(#39 活体调查,2026-12-15)

票 #39 调查项已活体验证:remote `scoring_criteria` 的 `criteria_data/scoring_dimensions`
**真存真吐**——POST 带嵌套结构创建 → GET 读回逐字一致 → DELETE 清探针(全程零污染)。
上文 Considered Options 理由 ②(「远端存储真实性未验证」)自此**消除**;
但裁定不变——①单槽位无版本语义(承载不了版本链与回滚重指认)、③HR 确认环节改的
权重无处安放,两条各自仍足以否掉「用远端槽位替代本地表」。建表+版本链的决定成立,
且理由收敛为更硬的两条。

## 接线纪要(#40,2026-12-15)

本票兑现上文「票 #40 的闸门/软分只读 confirmed」的承诺,接线事实如下
(与 `backend/app/services/resume_prescreen.py` 模块 docstring 同源,两处改动必须同票互校):

- **匹配链裁定**(票 #40 调查项):`resume_evaluations.job_description_id` 是远端
  JD 记录的 UUID,本地无 FK,不能当资产锚;`job_requirements` 的版本链锚是
  **JD 生成会话的 conversation_id**(链侧 `_persist_job_requirement` 与 REST 侧
  `_persist_parse_draft` 都写在生成会话下),而 `evaluate_resume` 收到的
  conversation_id 参数在两段式链路里是**筛选会话**的,不可靠。裁定:
  **主锚 = JD 记录自带的 `jd.conversation_id`**(`_save_job_description` 写入),
  **辅锚 = 请求参数 conversation_id**,取第一个能解析出 confirmed 的锚;两锚皆空/
  皆无 confirmed → **闸门关闭=维持现状链**(远程 criteria→默认宿主),邮件流与
  存量 JD 零回退。上文「无 confirmed 即不筛不评」在此的准义:**硬条件闸门与
  结构化软分不介入**,评估本身照走现状 wf3 链——不是"不评估"。
- **confirmed-only**:读口唯一 = `JobRequirementService.resolve_for_downstream`
  (只认 confirmed);deprecated 的远端 meta 副本连「闸门输入」的资格都没有。
  库读失败按「无 confirmed」处理并 WARNING——记账层故障不得阻断评估链。
- **版本号留痕**(上文「下游记消费版本号」的落地形态):否决行 `ai_response` 写
  `prescreen_veto {conversation_id, version, vetoes, candidate_facts}`;过闸幸存者把
  `criteria_data {source, conversation_id, version, weights, hard_conditions}` 与结构化
  `scoring_dimensions` 回填进 remote scoring_criteria **既有**记录(by-jd GET 取 id 再
  PUT;无记录跳过——新建 criteria 属 wf2 职责,(jd_id, version) 实例级去重,失败仅告警)。
- **wf4 输入切换**:agent 链(`stream_interview_plan`)与 REST 端点
  (`generate-interview-plan-by-resume`)共用 `interview_jd_input` 一个取数口——有
  confirmed 给结构化 JSON 载荷(必选技能语义显式声明、不引入人岗匹配话术),
  无 confirmed 回退 JD 文案。面试后分析维持「不做人岗匹配」的既有裁定,未动。
- **零回退面钉死**:60 分线分类逻辑(`_build_resume_screening_loop_summary`,
  threshold=60)与 `_normalize_total_score` 折算函数一字未改;本票只在
  `_format_resume_result_delta` 加否决展示分支(单候选行级,不进评分摘要)。
  veto 行 total_score=0,汇总与 DB 层自然落低分桶;宿主
  `resume.evaluate_model`/`interview.plan_query` 未动,白名单只同步行号漂移
  (无新增 LLM/Dify 出口,ADR-0006 收缩纪律不破)。
