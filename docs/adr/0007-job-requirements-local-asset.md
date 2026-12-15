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
