# 设计方案:简历筛选线重构(图装配 + 批任务异步化 + 评分模型执行链)

> 状态:**已拍板(2026-12-15 三轮决议集,见 §9),待开工**。票序 #A→#E(§6)。
> 范围:① `graph.py` 业务线装配改造(resume 线试点);② 简历筛选批任务(screening job)数据模型与异步/重试执行;③ 评分模型执行链的图内形态、总分权威、评分标准写端收敛。
> 不在本方案范围:jd/skill/interview/exam 线的子图化(后续票,复用本试点的形状);decision-model 引入(§5.8 押后另票);前端 UI 改版(仅契约适配,§6 #D 两个点)。
> 关联:ADR-0005(Dify 流式+后端重试)、ADR-0006(LLM chat 出口唯一)、ADR-0007(招聘需求版本链)、票 #40(预筛闸门/veto/软分)、`docs/flow-resume-screening.html`(实现后需同步)。

---

## 1. 背景与问题

### 1.1 图拓扑层

`graph.py` docstring 声明「主图只做路由与分发;每个意图是独立编译的子图」,但实现已漂移:主图平铺 11 个节点,`route_intent` 扇出 12 个目标。简历筛选业务线的三段(引导 / 编辑 / 评分执行)散落在三个不相干的拓扑位置:

- `resume_screening`——单节点伪子图(`planning.py:45`)
- `criteria_edit`——四节点子图(`graph.py:85`),route 即 `/recruitment/resume-screening`(`editing.py:17`)
- `resume_exec`——主图平铺直通节点(`files.py:30`)

### 1.2 执行模型层(本方案的真正动因)

现状的"批量评分"**请求即任务**:

```
/resume-screen/stream(agent.py:110-131)
  _read_files → 20 份文件全量进内存(agent.py:62-69)
  → preset_intent="resume_exec" 进图
  → stream_resume_screening 逐份调 evaluate_resume(agent_service.py:645-700)
  → SSE 连接存活期间顺序评分
```

由此产生的四个具体问题:

| # | 问题 | 证据 |
|---|---|---|
| P-1 | **断连即全损**:SSE 断了/进程重启,未评完的文件连同内存里的字节一起消失,用户必须 20 份全部重传 | `_read_files` 不落盘;files.py:4-6 文件刻意不进 checkpoint |
| P-2 | **失败无凭据、无法重试**:单文件失败只产出一条 `status:"failed"` 的内存行(agent_service.py:685-696),**不落任何记录**,评过哪些/为何失败/怎么重跑全靠前端消息文本 | `resume_evaluations` 只在成功路径写入 |
| P-3 | **阻塞占用**:批量评分的模型调用时长绑死在一个 web worker + 一条 HTTP 连接上,批次大小被 20 份上限和请求超时钳制 | agent.py:113-116 |
| P-4 | **版本漂移**:重试若发生在需求修改之后,会用新硬条件重算旧批次,分数不可解释 | #40 已在评估行记 `requirement_version`,但"批次"没有版本锚 |

> 注:chat 路径的附件是**元信息**(name/size/content_type,`schemas/agent.py:9-13`),字节只从专用端点进来。所以"prepare 阶段落盘"对 chat 轮不成立——落盘动作天然属于端点轮,这决定了下面 job 化的接口切面。

### 1.3 现状时序(问题可视化)

```mermaid
sequenceDiagram
    autonumber
    participant U as 用户
    participant FE as 前端
    participant BE as Backend(请求作用域)
    participant Dify as Dify/LLM
    Note over U,Dify: 第 1 轮 chat —— 只做引导,零 LLM 评分
    U->>BE: "帮我筛简历"(附件=元信息)
    BE->>BE: route_intent(LLM 决策意图)→ resume_screening:prepare
    BE-->>FE: final_response + resume_upload_request artifact
    Note over U: 人在图外:挑 JD、选 20 个文件
    U->>FE: 确认上传
    Note over U,Dify: 第 2 轮 端点 —— 文件进内存,评分绑连接
    FE->>BE: POST /resume-screen/stream(multipart)
    BE->>BE: _read_files 全量读进内存
    loop 逐份,串行
        BE->>Dify: evaluate_resume
        Dify-->>BE: 成功 → 落 resume_evaluations 行<br/>失败 → 仅内存 results 行(P-2)
    end
    BE-->>FE: SSE progress/delta/final
    Note over BE: ✂ 任何时刻断连:未评文件字节丢失、任务消失(P-1)
```

---

## 2. 设计总览:两层解耦,一个原则,一条执行链

**原则:图管"一轮一件事",任务层管"一件事多轮干"。**
异步/重试属于任务的生命周期,不属于图的边——所以 prepare→exec **不串图内边**(两轮之间隔着人工上传、exec 也可不经 prepare 独立进入、文件字节不进 checkpoint),而是把它们的接力棒从"SSE 连接"换成"**job 记录**"。

**推论(评分模型决议 Q1=c):图报告,不计算。** 执行状态的 truth source 是任务层 DB(状态机+事件表),评分模型的阶段以**结构化事件**报告进可观测面(SSE 增量事件 + `job_event` 表),而不是把阶段拆成图节点。图 checkpoint 不做执行状态源(§5.2 论证)。

```
              ┌────────────────────────────────────────────────┐
              │                  图 层(装配重构)                │
              │  主图 ─ route_intent ─▶ resume_screening 线子图   │
              │                          ├─ prepare(引导腿)     │
              │                          ├─ edit(编辑腿,嵌套子图)│
              │                          └─ exec(推进腿)───┐    │
              └────────────────────────────────────────────│────┘
                                                          │ 只传 {job_id}
              ┌────────────────────────────────────────────▼────┐
              │            任 务 层(本方案新增)                  │
              │  screening_job + screening_job_file 状态机        │
              │  文件上传即落 MinIO · worker claim 轮询 · 重试     │
              │  job_event 阶段事件 · requirement_version 锚定    │
              └─────────────────────────────────────────────────┘
```

交付切分为五票(#A~#E,§6);#A 与 #B 并行先行。

---

## 3. 设计 A:resume_screening 线子图装配(票 #A)

### 3.1 目标拓扑

```mermaid
graph TD
    SQ(["START"]) --> RI["route_intent"]
    RI -->|"chat"| CHAT["chat"]
    RI -->|"resource_delete"| RD["resource_delete<br/>共享资产管理线(现状)"]
    RI -->|"jd / jd_edit"| JDL["jd 线(后续票)"]
    RI -->|"interview_plan / interview_exec"| IVL["interview 线(后续票)"]
    RI -->|"exam_generate / exam_exec"| EXL["exam 线(后续票)"]
    RI -->|"skill 意图"| SKL["skill 线(后续票)"]
    RI -->|"resume_screening / criteria_edit / resume_exec"| DSP

    CHAT --> FIN(["END"])
    RD --> FIN
    JDL --> FIN
    IVL --> FIN
    EXL --> FIN
    SKL --> FIN
    RI -.->|"resume 线意图"| RL

    subgraph RL["resume_screening 线子图(票 #A)"]
        DSP{"dest_node?"}
        DSP -->|"resume_screening"| PREP["prepare 腿<br/>resume_screening_prepare(引导)"]
        DSP -->|"criteria_edit"| P2
        DSP -->|"resume_exec"| EXEC["exec 腿<br/>resume_exec_node<br/>终态:携 job_id 推进任务"]
        PREP --> E2(["线 END"])
        EXEC --> E2
        subgraph EDIT["criteria_edit 编译子图"]
            P2["parse"] --> L2["locate<br/>条件早退"]
            L2 --> RW2["rewrite"]
            RW2 --> SV2["save<br/>(#A 零改动;写端迁移在票 #E)"]
        end
        SV2 --> E2
    end
    E2 -.->|"线子图作为节点接回主图"| FIN
```

- 图为**终态拓扑**(扇出 7):jd/interview/exam/skill 四线仅示意占位,本票只动 resume 线。**#A 落地后的实际扇出 = 12 → 10**(并掉的只有 resume 三腿)。
- `state["dest_node"]` **保持意图粒度不动**;新增线内分发表:

```python
_RESUME_LEGS = {"resume_screening": "prepare", "criteria_edit": "edit", "resume_exec": "exec"}

def _resume_leg(state) -> str:
    return _RESUME_LEGS.get(state.get("dest_node") or "", END)   # 未知 dest 落 END:本轮无响应,故障可见
```

- `_route_destination` 把三个意图值归一为线名 `resume_screening`;主图条件边表删旧三目标。
- 嵌套机制已在 `.venv` 实测:compile 子图作节点 + 线内 `add_conditional_edges(START, ...)`,两层深度,channel 值与 stream writer 事件透传正常。
- **edit 子图的写端**(save 节点落远端 scoring_criteria)在 #A 不动;迁移为 confirmed 新版本是票 #E 的事(§5.5),届时的改动纪律见 §5.5 表。

### 3.2 契约不变面(为什么不破)

| 面 | 结论 |
|---|---|
| 端点/preset | `preset_intent="resume_exec"` 字符串不动;直通逻辑只写 dest_node,对目标在哪层无感 |
| SSE 事件 | 载荷无节点名;writer 事件任意深度冒泡(graph.py docstring 既有承诺) |
| AgentState | 零新字段;三腿同轮互斥(`state.py:51`)不变 |
| 节点文案 | #A 阶段函数体逐字不动 → 评测文案契约(`editing.py:5-7`)不受影响(#E 只换写端,steps 文案照旧) |
| 测试 | 现有测试直调函数/service,无图拓扑耦合 |
| checkpoint | 本线无 interrupt,无挂起线程;旧 thread 下一轮自然进新拓扑 |

### 3.3 会变的面

- trace/Langfuse 节点命名空间:`criteria_edit:locate` → `resume_screening:edit:locate`(排查用过滤需同步);
- `graph.mmd` 重新导出;`graph.py` docstring 重写(顺带补 `from typing import Any, Dict` 缺失 import);
- 新增一条图形状钉测(见 §10)。

---

## 4. 设计 B:screening job 批任务模型(票 #B/#C/#D)

### 4.1 核心流转(目标时序,#D 完成态)

```mermaid
sequenceDiagram
    autonumber
    participant U as 用户
    participant FE as 前端
    participant API as 端点层
    participant DB as job/job_file/job_event
    participant W as Worker
    participant Dify as Dify/LLM
    Note over U,API: 第 1 轮 chat:prepare 腿(不变,零 LLM 评分)
    U->>FE: "帮我筛简历" → 引导响应
    Note over U,DB: 第 2 轮:上传即持久化,不再"连接即任务"
    U->>FE: 挑 JD + 选文件,确认
    FE->>API: POST /screening-jobs(multipart: files + jd_id)
    API->>DB: 建 job(queued)+ N 行 job_file(pending)<br/>字节流式落 MinIO,object key=文件 md5
    API-->>FE: 202 {job_id} —— 秒回,不等评分(P-1/P-3 消解)
    Note over W: worker claim 轮询:UPDATE ... WHERE status='queued' 原子抢(多实例安全)
    loop 逐文件并发 ≤ job 级 k,双层限流
        W->>DB: claim file 行 → running(租约 180s)
        W->>W: 按 stored_key 重解析(Q-2:不复用 resume_content)
        alt 闸门否决
            W->>DB: file 行=rejected,评估行(total=0)落库+回填 evaluation_id
        else 评估成功
            W->>Dify: wf3 结构化软分
            Dify-->>W: 维度分 → 本地重算总分(confirmed 链,§5.4)
            W->>DB: file 行=ok,回填 evaluation_id,发 saved 事件
        else 执行失败
            Dify-->>W: error
            W->>DB: file 行=failed,attempts+1,last_error(P-2 消解)
            W->>W: 退避重试(attempts<3)
        end
    end
    W->>DB: 全终态 → job=done/partial(rejected 不阻塞),写 summary
    Note over FE: 轮询 GET /screening-jobs/{id},续播走 GET /events
    U->>FE: "重试失败 N 份" / "取消" / "改标准后重评被否决件"
    FE->>API: POST /retry(only_failed 不含 rejected,file_ids 可强制含),POST /cancel
    API->>DB: retry:命中行 → pending,job → queued(requirement_version 沿用锚,P-4 钉死),cancel:job → cancelling
```

图内 `exec` 腿在 B 里的新角色:**不再是评分执行本身,而是"job 推进器"**——
入参从"内存文件"变为 `{job_id}` 小 JSON(进 state/checkpoint 无压力),同步路径(#C)下它就地推进并回写;之后退化为"提交/查询"语义,评分在 worker。懒物化回写线程的钩子也挂在图入口(§5.7)。

### 4.2 ER:新增三表 + 既有表关系

```mermaid
erDiagram
    screening_job {
        uuid id PK
        uuid user_id
        uuid conversation_id "图 thread,可空(独立入口)"
        uuid jd_id
        int requirement_version "ADR-0007 版本锚,建 job 时快照(P-4)"
        string status "queued|running|cancelling|done|partial|failed|cancelled"
        int total_files
        int ok_files "冗余计数,进度查询免扫表"
        int failed_files
        int rejected_files "闸门否决计数(§5.6)"
        jsonb summary "全终态时物化的筛选摘要"
        datetime materialized_at "懒物化回写线程标记(§5.7)"
        datetime lease_expires_at "job 级租约,实例死→回收"
        datetime created_at
        datetime updated_at
    }
    screening_job_file {
        uuid id PK
        uuid job_id FK
        string filename
        string md5 "内容指纹=object key(决议 D-3)"
        string stored_key "新:MinIO object key(即 md5);存量:本地相对路径"
        int size
        string status "pending|running|ok|failed|rejected"
        int attempts
        text last_error
        uuid evaluation_id FK "ok 与 rejected 均回填,幂等凭据"
        datetime lease_expires_at "file 级租约:心跳 60s 超时 180s 回收"
    }
    job_event {
        uuid id PK
        uuid job_id FK
        uuid file_id "可空:job 级事件"
        string event "5 事件集(§5.3)"
        jsonb payload "含 schema_version"
        datetime created_at "GC T=30 天(D-8)"
    }
    resume_evaluations {
        uuid id PK
        string file_path "既有列:新写入=object key,读端按前缀路由(§4.5)"
        text resume_content "既有列:退化为结果存档,非重试输入(Q-2)"
        float total_score "本地重算值(§5.4)"
        uuid job_description_id
        string conversation_id
    }
    job_requirement {
        uuid id PK
        int version "confirmed 版本链;评分标准编辑的唯一写端(§5.5)"
    }

    screening_job ||--|{ screening_job_file : "1:N 幂等键(job_id,md5,filename)"
    screening_job }o--|| job_requirement : "requirement_version 锚定"
    screening_job_file |o--o| resume_evaluations : "ok 与 rejected 时 1:1 回填"
    screening_job ||--|{ job_event : "阶段事件流水"
```

要点:

1. **不碰 `resume_evaluations` 现有语义**——它是"评估记录+业务漏斗状态"(status=PENDING/REJECTED/INTERVIEW 是处理态,不是执行态);执行生命周期完全由新表承担,两轴分开。
2. **文件行先于评估记录存在**:现状失败文件零痕迹(P-2)的根因是"只有成功才落库";job_file 让"上传了什么、谁失败了、谁被否决了"成为一等事实。
3. `screening_job.conversation_id` 可空——前端筛选页直传(不经 chat)时没有线程,job 仍成立;这正是"exec 不依赖 prepare"的建模表达。
4. **内容寻址**:`md5` 即 MinIO object key(纯字母数字,不含原始文件名——中文/空格/重名天然免疫);同内容重复上传 PUT 同 key 幂等,`(job_id, md5, filename)` 唯一键挡同 job 重复行。

### 4.3 状态机

job 头(rejected 不阻塞收敛,§5.6):

```mermaid
stateDiagram-v2
    [*] --> queued: 端点创建(上传即落 MinIO)
    queued --> running: worker claim(原子 UPDATE)
    queued --> cancelled: POST /cancel(排队中止损)
    running --> done: 全部终态且无 failed(rejected 计正常)
    running --> partial: 全部终态且存在 failed
    running --> failed: 系统性失败(jd_gone 或全部炸)
    running --> cancelling: POST /cancel 到达(D-5 收敛态)
    cancelling --> cancelled: worker 收敛:弃未开评行,在途行跑完
    cancelling --> done: cancel 到达时已全终态且无 failed
    cancelling --> partial: cancel 到达时已全终态且有 failed
    partial --> queued: POST /retry only_failed
    done --> queued: POST /retry file_ids(可指定 rejected 行)
    failed --> queued: POST /retry(整 job 重推进)
    cancelled --> queued: POST /retry(未完成行复位)
```

file 行(五态;pending 在 job cancel 时**不新增终态**,行弃评留原态,由 job 头进入 cancelling 后不再被 claim):

```mermaid
stateDiagram-v2
    [*] --> pending: 上传入库(object key=md5)
    pending --> running: worker claim(挂租约)
    running --> ok: 评分通过+落评估行+回填 evaluation_id
    running --> rejected: 闸门否决(零 Dify;评估行 total=0,照回填)
    running --> failed: 执行失败(attempts+1,last_error)
    running --> pending: 租约超时回收(心跳 60s/180s)
    failed --> pending: 自动退避重试(attempts<3)或人工 /retry
    rejected --> pending: /retry file_ids 强制重评(§5.6 闭环)
```

**幂等与恢复**:重试不双重计费 Dify——file 行 claim 成功才调模型;`evaluation_id` 已回填且已 ok/rejected 的行跳过;整 job 重放时 `(job_id, md5, filename)` 唯一键挡重复上传;实例硬死进程靠租约超时回收(§9 参数默认包)。jd_gone 判定:执行时再校验 JD 存在(Q-3),命中置 failed(cause=jd_gone)且**不自动重试**。

### 4.4 接口契约

| 接口 | 新增/变更 | 说明 |
|---|---|---|
| `POST /agent/screening-jobs` | **新增(#D)**(multipart: files+jd_id+conversation_id?) | 流式落 MinIO、建 job+N 行 file、202 返回;替代 `/resume-screen/stream` 的"上传"半段 |
| `GET /agent/screening-jobs/{id}` | **新增(#D)** | 状态+四计数(ok/failed/rejected/total)+逐文件行+摘要(前端轮询面) |
| `POST /agent/screening-jobs/{id}/retry` | **新增(#D)** | body:{file_ids? \| only_failed=true};only_failed **不含 rejected**;file_ids 可强制重评 rejected 行(→pending,attempts+1) |
| `POST /agent/screening-jobs/{id}/cancel` | **新增(#D,D-5)** | running→cancelling(worker 弃未开评行、在途行跑完后 cancelled);queued 直接 cancelled |
| `GET /agent/screening-jobs/{id}/events` | **新增(#D,续播面)** | job_event 游标式续播(替代长 SSE 的 P2 形态;表在 #C 已建) |
| `POST /agent/resume-screen/stream` | **保留不动(P5 已定不下线)** | 双轨:老端点内部"建 job + 同步 tail",保前端零改动 |
| prepare 腿 artifact | 轻改(#D) | `resume_upload_request.content` 增 `upload_endpoint` 字段供前端切新端点(旧字段全保留) |

### 4.5 Worker 载体与文件存储(已拍板)

- **载体 = c. DB 即队列(claim 轮询)**:无 redis/celery 新组件;前提已核实——compose 即 `pgvector/pgvector:pg16`,`FOR UPDATE SKIP LOCKED` 可用。worker 进程内 `asyncio` 常驻任务(随 FastAPI lifespan 起停),**每个 job 自开 AsyncSession**(现有 `db` session 绑请求生命周期,直接复用是 P0 级事故)。
- **存储 = MinIO(S3 兼容)**:boto3 已在 requirements(app 层零引用),新建唯一入口 `app/core/storage.py`(put/get/delete/exists + `resolve(file_path)` 读路由);compose 自部署(D-7);配置项 `MINIO_ENDPOINT/ACCESS/SECRET/BUCKET`。
- **读路由(D-3 已定)**:新写入的 `file_path`/`stored_key` = **文件 md5(纯字母数字串)**;存量本地路径(`uploads/` 下)原样保留不回填;`resolve()` 按 `^[0-9a-f]{32}$` 匹配判 MinIO,否则走本地——**单一读面,历史无感**。
- 改造范围:chat 线上传归档(`_save_uploaded_file_content`)与新 job 端点**同批切 MinIO**(票 #B),否则多实例下档案裂成两套。

### 4.6 多文件并行(已拍板;langgraph 1.0.10 实测,脚本 `/tmp/lg-send-exp/exp.py`)

| 实验 | 结果 | 结论 |
|---|---|---|
| 20 文件 20 Send | 峰值并发 20/20 | 同 superstep 全并发,**无钳制**——用必配限流 |
| 20 文件 5 Send(chunked) | 峰值并发 5/5 | 块内串行,吞吐同"20 Send+cap 5",但恢复粒度粗 4 倍 |
| 20 Send + `max_concurrency=3` | 峰值并发 3 | 配置层钳制有效 |
| 完成 8/20 后崩溃 → resume | 只重放 12 个未完成,**0 重复** | 1.0 是 task 级 durable 执行;但硬 kill 时 pending_writes 不落盘,幂等不可免 |

**落位决议(D-2 已拍板):**
- 并行做在 **worker 层**:`asyncio.Semaphore(k)` + per-file gather——job 文件循环是 service 层工作,不经图;省掉每 job 一个 checkpointer/thread_id。
- **双层限流**:进程级全局闸 = Dify 配额(**数值待补,配置默认 `SCREENING_DIFY_GATE=5`**);job 级 k ≤ min(全局闸−1, 5),防单 job 吃满配额饿死 chat 线。
- 否决 chunked Send("20 分 5"):重试粒度、租约回收、`job_file` 行映射全变 1:N。
- per-file Send + `max_concurrency` 保留为**远期备选**:仅当 job 执行本体图化(统一 Langfuse 观测/断点续跑/per-file HITL)时再评估。
- chat SSE 线**不并行**:步骤序列与"第 i/N 份"进度文案被评测契约钉死,并发输出即违约(零回退)。

---

## 5. 评分模型执行链(grilling 决议;票 #C/#E)

### 5.1 现状事实(#40 已落地的执行链)

```
resume_evaluation_service.evaluate_resume(74)
  ① resolve_confirmed_for_jd      主锚 jd.conversation_id,辅锚请求参;无 confirmed → 维持现状链(自由文本 criteria wf3)
  ② extract_candidate_facts       纯正则抽 学历档/年限/技能命中;抽不出=「不可考」
  ③ prescreen                     学历/年限/必选技能三类纯 Python 判定;veto → 落库 status=rejected,total=0,零 Dify,直接 return
  ④ build_scoring_dimensions      dims.max = merge_weights(confirmed.weights)——权重经"维度满分分配"间接生效
  ⑤ Dify wf3 → _parse_ai_response 维度分来自 LLM JSON
  ⑥ _normalize_total_score        取 LLM 加的 total,仅当 Σmax≠100 时折算兜底 ← 算术幻觉风险点
  ⑦ _save_evaluation_result       成功路径落 resume_evaluations;remote scoring_criteria 空壳槽回填(#40)
```

关键澄清(相对早期讨论的修正):**weights 并非"有名无实"**——它已作为每个维度的满分值进入评分;真正的缺口在 ⑥:**总分取的是 LLM 自己加出来的数**,归一化只是补丁。

### 5.2 图内形态决议:Q1 = c 事件化折中

三个候选的裁决依据(执行状态 truth source 给谁):

| | a 薄壳维持 | **c 事件化(已选)** | b 阶段节点化 |
|---|---|---|---|
| 形态 | 评分模型全在 service,图沉默 | 图薄壳不变;阶段发结构化事件,chat 线进 SSE、job 线进 `job_event` | exec 腿拆 5 图节点,checkpoint 成第二执行状态源 |
| 故障凭据(P-2 同类) | 只有 last_error,阶段不可考 | 最后一条事件=断点位置 | 同 c,外加节点级重放 |
| 崩溃恢复 | 整文件重评 | 整文件重评 | 阶段级 resume(省一次重评) |
| 代价 | 本轮诉求落空 | service 加 5 处 emit + 事件表;**graph/state/bridge 零改动** | state 塞每文件中间态;全链 steps 钉测重录;PostgresSaver 基建(简历全文进 checkpoint,单 job MB 级);**双 truth source 收敛逻辑**;worker 被迫驱动图(§4.6 已否决的路) |
| 与既有决议的关系 | — | 与"图回合制"、"DB 单源"同构;c→b 可单向升级(事件即未来节点边界) | b 独占收益(阶段级 resume)已被"attempts=3 重评 + Dify 重试 1 次"覆盖 |

**决议:图报告评分模型,不计算评分模型。** 事件是派生数据(写歪不影响执行正确性,可丢可补);执行状态单源在 DB 状态机。

### 5.3 阶段事件集(Q1-R = 推荐 5 事件集)

```mermaid
graph LR
    A["① resolve_confirmed<br/>锚解析"] -->|"anchor_resolved"| B["②③ prescreen 闸门<br/>纯 Python,零 LLM"]
    B -->|"gate_veto"| R[("评估行 total=0 落库<br/>file 行=rejected")]
    B -->|"uncheckable_warn(放行)"| C["④ build_scoring_dimensions<br/>dims.max=weights"]
    C --> D["⑤ Dify wf3 软分"]
    D -->|"llm_done(双总分对照)"| E["⑥ 本地重算+parse"]
    E -->|"saved"| F[("resume_evaluations<br/>file 行=ok")]
```

| 事件 | 发射点 | payload 关键字段 | 落点 |
|---|---|---|---|
| `anchor_resolved` | ① 之后 | jd_id, hit(bool), requirement_version, anchor(main/aux) | SSE 增量 + job_event |
| `gate_veto` | ③ 否决分支 | veto[{field, required, found, reason}], requirement_version | 同上 |
| `uncheckable_warn` | ② 不可考放行 | field, evidence(截断), action=pass | 同上 |
| `llm_done` | ⑤ parse 成功后 | dims[{key, score, max}], llm_total, local_total, diff_alert(|Δ|>1) | 同上 |
| `saved` | ⑦ 落库后 | evaluation_id, total_score, weights_source(confirmed/default) | 同上 |

纪律:**执行失败不发独立事件**——`file_failed` 由 `job_file.last_error` + 事件缺口承载(最后一条事件之后炸 = 断点在该事件与下一发射点之间);payload 带 `{"v": 1}` schema_version,改形状必须升 v;GC 随 D-8(T=30 天)。
前端兼容已实测:`HRAgent.vue:1499+` 的 SSE 循环按 `event.type === ...` 逐条判断,未知 type 静默丢弃——新增 `stage` 事件类型对现前端零破坏;新前端可选择性渲染。

### 5.4 总分权威(Q2=b 加权合分 → R=本地重算为准)

- **公式(唯一)**:`total = Σ(维度score) × 100 / Σ(维度max)`,clip 0–100、round 1 位。因 `dims.max = weights[key]`,该式数学等价于按权重归一的加权平均——**权重语义已在公式内**,不再发明独立 weight 轴(weight/max 解耦案被否)。
- **权威转移**:LLM 输出的 `total_score` 从"被采信"降为"对照值":|llm−local|>1 时 `llm_done.diff_alert=true`,**一律以本地重算值落库**。
- **审计落点**:`saved.weights_source`(confirmed|default)记录权重来源(`merge_weights` 缺省兜底即 default);`requirement_version` 已有——三个字段够复盘任意一分。
- **回落链**:无 confirmed 的自由文本 criteria 链**维持现状零回退**(仍由 LLM total 生效、⑥ 折算兜底);本地重算权威仅对 confirmed 结构化链启用——两链口径靠 `saved.weights_source` 区分复盘。
- **基线影响**:LLM 加法错误被修复后,个别重评样本的 total 会偏离历史值——`dify_deepeval` 中钉 total 的 case 按新公式重跑基线,旧基线存档备查(票 #C 内完成)。

### 5.5 评分标准写端收敛 + 字段级编辑(Q5=a,R4=三写端全收敛,R5=字段级)

现状断裂:`criteria_edit` 链(save 节点)写**远端 scoring_criteria**,而 #40 闸门/软分读 **job_requirement confirmed**——对话里编辑评分标准改不动分数;管理页 `scoring_criteria.py` 的 POST /save + PUT /{id} 是全量远端 CRUD,断裂的第二入口。

| 写端 | 现状 | 目标(票 #E) |
|---|---|---|
| chat `criteria_edit` save 节点 | 远端 PUT | 写 confirmed **新版本**(job_requirement);steps 文案不变,只换写端 |
| 管理页 `POST /save` / `PUT /{id}` | 远端 CRUD | 端点保留,**转调同一 confirmed service 方法** |
| #40 回填 `_backfill_scoring_dimensions` | 写远端空壳槽 | **不变**——远端副本的唯一合法写方,由 confirmed 派生,只读语义 |

- **编辑面(字段级)**:`weights` 四键(技能/经验/学历/附加的满分分配)、`skills_detail[].required` 必选/加分翻转、`additional_requirements` 文本;其余字段(min_degree/min_years/五必填)一律拒改,提示走 JD 确认链——编辑即版本,与 ADR-0007 同构,每次可 diff。
- **版本语义**:编辑产生 confirmed 新版本;**已建 job 沿用锚定旧版本不受影响**(Q-3 同款);要让新标准作用于被否决文件,走 §5.6 强制重评。
- **行为变更告知**:管理页"保存"语义从原地改远端变为"新版本+副本同步",上线前在页面与 runbook 写明。

### 5.6 veto 终态与重评闭环(Q4=b 新增 rejected,R3=不阻塞+可强制重评)

- `job_file` 五态之一(状态机见 §4.3):**rejected=执行成功且业务否决**——独立态而非 ok(否决了"记 ok"推荐:计数直读、前端三色分类 ok/failed/rejected,成本是状态机矩阵+1,接受)。
- job 收敛:**rejected 不阻塞 done**(无 failed 即 done);四计数入 `GET /{id}`。
- retry 面:`only_failed` **永不含 rejected**(重试按钮的语义=执行故障修复);`file_ids` 可显式指定 rejected 行强制重评(rejected→pending,attempts+1)——"改完评分标准救回误杀文件"的闭环。
- rejected 行**照回填 evaluation_id**(指向 total=0 的否决评估记录,`raw_response.prescreen_veto` 载逐条解释——#40 可解释性资产不因状态而丢)。
- 业务轴 `resume_evaluations.status`(PENDING/REJECTED/INTERVIEW 漏斗)与执行轴五态**继续两轴分离**,互不映射。

### 5.7 完成摘要回写线程:摘要级 artifact + 懒物化(Q6=a)

硬约束:worker 多实例 + DB 轮询,checkpoint 在进程内——**worker 直接写别实例的线程状态物理不可行**(PostgresSaver 直写案被否:P2 基建提前+跨回合写副作用违背回合制)。

- **懒物化**:job 全终态只落 DB;用户下一轮对该线程发消息时,图入口(route 后、线分发前)查 `conversation_id=thread AND materialized_at IS NULL AND status 终态` 的 job,物化摘要 artifact 写进当轮 state 并置 `materialized_at`。任何实例可做,重启免疫。
- **artifact 内容(摘要级)**:四计数 + 分数分布(分桶)+ veto 逐条解释 + top 10 高分名单(name/score/一句话);**明细不进线程**(cap-50 reducer 下大 payload 会挤爆对话历史),前端点进 job 页查 DB。
- followup 对话("谁分最高")读该 artifact 有米下锅;job 页实时进度不依赖此机制(直接轮询 GET)。

### 5.8 decision-model(百炼 System One):本轮不引入(Q3=a)

- 通道事实(已验证于 `backend/examples/decision_model.ipynb`):`POST {base}/compatible-mode/v1/systemone`,一次前向返回 choice/noul/score 判定+概率+置信,**不生成文本**;≤16 题/请求;`confidence≥0.9` 直判、低置信转人工是候选用法;部署可能未开通(实测报能力错误)。
- 决议:评分线维持 wf3 单通道;decision-model 的 noul 补位/choice 分档/批量通道(d)全部**另立票再议**。届时预裁三件事:出口治理(非 chat 族,需白名单新增 decision 族单点 `app/services/llm/decision.py`)、降级纪律(调用失败必须回落现状链且不影响文件终态)、与 ResumeStatus 分档线的关系。
- 本方案的事件 schema(§5.3)与状态机**不为其预留字段**——避免为未立项的通道塑形。

---

## 6. 分票落地(已拍板:5 票依赖序)

```mermaid
graph LR
    A["#A 图装配<br/>设计A+钉测+mmd 导出"] --> C["#C job 模型+事件化<br/>三表/五态/5事件/本地重算/P0 回写"]
    B["#B MinIO storage<br/>client+compose+读路由"] --> C
    C --> D["#D worker+端点<br/>claim 轮询/双层限流/retry/cancel/前端两点"]
    D --> E["#E 写端收敛+闭环<br/>三写端→confirmed/字段级编辑/强制重评"]
```

| 票 | 内容 | 改动面 | 依赖 | 前端 | 回退 |
|---|---|---|---|---|---|
| **#A** | resume 线子图装配(§3)+形状钉测+`graph.mmd` 重导出+typing import 补 | `graph.py`、新测试 | 无 | 无 | revert 一个 commit |
| **#B** | `app/core/storage.py` 唯一入口(put/get/delete/resolve);compose 加 minio;config 四键;chat 归档 `_save_uploaded_file_content` 切 MinIO(同批,D-3) | 新模块、`resume_evaluation_service.py`、compose、config | 无(∥#A) | 无 | env 指回本地(读路由本就双路) |
| **#C** | 三表迁移(job/job_file/job_event);五态状态机+四计数;老 stream 端点内"建 job+回写 file 行"(P0 记账,SSE 契约原样);5 事件 emit+chat 线双写;**本地重算总分+diff_alert**(§5.4);deepeval 基线重跑 | 新 model/service、`agent.py`、`agent_service.py`、`resume_evaluation_service.py`、`files.py`(job_id 分支)、`resume_prescreen.py`(emit) | #B(key 落 MinIO) | 无 | 关 `SCREENING_JOB_ENABLED` flag 回旧路径,表空转 |
| **#D** | worker(lifespan 常驻+claim 轮询+租约回收+双层限流+gather 并行);五端点(create/status/retry/cancel/events);懒物化钩子(图入口);前端两点(提交后轮询+重试失败 N 份)(D-4) | 新 `app/tasks/screening_worker.py`、端点、`HRAgent.vue` | #C | 小改(新增面) | 停 worker 进程=退回 #C 同步面;老端点仍在(P5 不下线) |
| **#E** | criteria_edit save 写端→confirmed 新版本;管理页 save/PUT 转调同一 service;字段级编辑校验面(§5.5);强制重评闭环联调 | `editing.py`(写端一行)、`scoring_criteria.py` 端点、`job_requirement_service.py` | #C(version 消费面;对 #D 弱依赖,可并行准备) | 无(行为告知进页面文案) | 端点转调 revert 即回远端旧写 |

每票收尾必跑 §10 全清单;零回退验收(§8)任一红 = 该票不算完成。

---

## 7. 跨切面风险

| 风险 | 等级 | 缓解 |
|---|---|---|
| 多实例 + 本地 UPLOAD_DIR:A 实例文件 B 实例读不到 | **已拍板消解**(MinIO,§4.5) | object key=md5 内容寻址;读路由 `resolve()` 单点;存量不回填按前缀兼容 |
| worker 复用请求 session → 挂死/脏读 | 高 | job 粒度 `async with` 自开会话,代码审查钉项 |
| 双重执行(提交与 claim 竞态、进程重启留 running 孤儿) | 中 | claim 原子 UPDATE + file/job 双级租约超时回收(参数包) |
| 本地重算改变分数可比性(deepeval 基线漂移) | 中 | #C 票内重跑基线+旧值存档;`diff_alert` 事件留存对照 |
| 管理页编辑语义变更(原地改→新版本)引发用户困惑 | 中 | 页面提示+runbook;PUT 响应体带 version 字段 |
| 事件 schema 漂移(P2 续播对不上旧行) | 中 | payload 强制 `{"v":1}`;改形状升版本;GC 30 天后天然收敛 |
| PII:MinIO 文件 + resume_content 双份长期驻留 | 中 | D-8 已定 T=30 天清 object key+job_event(评估记录内文本保留) |
| trace 命名空间变化打断既有 Langfuse 过滤 | 低 | 改动说明进 runbook;按 metadata tag 而非节点名过滤 |
| 评测集:文案零改动,但按图路径断言的用例会挂 | 低 | §10 清单先跑 |
| Dify 真实配额未回填(默认闸=5) | 低 | env `SCREENING_DIFY_GATE` 单点改;并发压测在 #D 冒烟里做 |

---

## 8. 与既定原则的一致性检查

- **图是回合制的**:一轮图跑一段链,跨轮人工环节靠 artifacts/job 接力,不用边硬串人工等待;懒物化把"跨回合写线程"从 worker 副作用收为图入口职责,正是该原则的执行。
- **业务线=子图,链=节点组**(`CONTEXT.md`「业务链路」):resume 线三腿归位后,"生成/编辑/执行在线内,删除走共享链"成为可复述的装配规则,供 interview/exam 线复制。
- **需求资产版本链**(ADR-0007):job 头 `requirement_version` 快照 = 消费方记版本号的批任务执行;**评分标准编辑并入 confirmed 版本链(§5.5)后,该纪律从"硬条件"扩到"评分轴"**,P-4 彻底闭合。
- **出口纪律**(ADR-0006/#37 白名单):#B~#E **零新增 LLM/Dify 出口**;decision-model 押后使白名单面本轮不动;事件化只在既有出口周围加 emit。
- **零回退验收**:文案契约评测(`test_prompt_t7_editing_resources_chain.py` 等)与链侧钉测全绿是每票完成定义的一部分;"新增面允许,改动既有 verbatim 序列不允许"是 #C/#D 的设计约束。
- **预筛闸门语义**(CONTEXT.md「硬条件」「软分」):闸门管生死(否决=不进 LLM 的终态判定),软分管排序(dims.max 权重拉开差距);rejected 终态与 veto 可解释性是本语义在 job 层的直投。

---

## 9. 拍板记录(2026-12-15,三轮全量)

### 9.1 第一批:架构与执行模型

| # | 问题 | 决定 | 落点 |
|---|---|---|---|
| Q-1/D-1 | Worker 载体+部署形态 | **c. DB 即队列(claim 轮询);按多实例部署** | §4.5 |
| — | 文件存储 | **MinIO(S3 兼容),compose 自部署(D-7)**;object key=**文件 md5 纯字母数字串**(用户指定,替代 uploads/ 前缀案) | §4.2、§4.5 |
| Q-2 | 重试数据源 | **从 stored_key 重解析**(一致、多一次 IO);`resume_content` 退化为结果存档 | §4.1、§4.2 |
| Q-3 | JD 中途失效 | 提交时校验+执行时再校验;失效置 failed(cause=jd_gone),不自动重试、不锁资产 | §4.3 |
| Q-4 | 事件日志载体 | **DB 表 `job_event`**(建表提前到 #C——事件化决议后它不再是 P2 才需要的表) | §4.2、§5.3 |
| P5 | 老 `/resume-screen/stream` | **暂不下线**,双轨保留 | §4.4、§6 #D |

### 9.2 第二批:D 组

| # | 问题 | 决定 | 落点 |
|---|---|---|---|
| D-2 | 限流 | **双层限流:全局闸=配额,job 级 k≤min(配额−1, 5)**;配额真数待补,默认 `SCREENING_DIFY_GATE=5` | §4.6、§7 |
| D-3 | MinIO 范围 | chat 上传归档**同批切**;**存量不回填**,新 file_path=md5 前缀,读端 `resolve()` 路由 | §4.5 |
| D-4 | 交付边界 | 后端先行,前端同批仅加"轮询进度+重试失败 N 份"两点 | §6 #D |
| D-5 | cancel | **入 #D**:queued→cancelled;running→cancelling 收敛(弃未开评、在途跑完)→cancelled | §4.3、§4.4 |
| D-6 | 设计 A 批次 | **与 #B 并行先行** | §6 |
| D-8 | PII 保留期 | T=30 天,GC object key+job_event | §7 |
| 票序 | 实施切分 | **5 票依赖序 #A∥#B→#C→#D→#E** | §6 |

### 9.3 第三批:评分模型执行链(grilling)

| # | 问题 | 决定 | 落点 |
|---|---|---|---|
| Q1 | 评分模型图内形态 | **c 事件化折中**:图报告不计算,执行状态 truth=DB;阶段 5 事件双写 SSE+job_event | §5.2、§5.3 |
| Q2/R | 总分权威 | **b 加权合分,落地=本地重算为准**:Σscore×100/Σmax(权重经 max 已内藏);LLM total 仅对照,Δ>1 告警;公式唯一+weights_source 审计 | §5.4 |
| Q3 | decision-model | **本轮不引入**;出口治理/降级/职责三问押后另票,notebook 留档 | §5.8 |
| Q4/R3 | veto 终态 | **新增 job_file=rejected 第五态(否决"记 ok"推荐)**;不阻塞 job 收敛;only_failed 不含;file_ids 可强制重评;照回填 evaluation_id | §4.3、§5.6 |
| Q5/R4 | 编辑闭环 | **criteria_edit 改写 confirmed 新版本;三写端全收敛**(管理页 save/PUT 同转调);远端=只读副本,#40 回填为唯一写方 | §5.5 |
| R5 | 编辑粒度 | **字段级**:weights 四键/skills required 翻转/additional 文本;其余拒改;正文由 build_scoring_dimensions 派生,编辑不碰文本 | §5.5 |
| Q6/回写 | 完成摘要进线程 | **摘要级 artifact + 懒物化**(下轮图入口物化置标;worker 零图副作用) | §5.7 |

### 9.4 参数默认包(进配置项可调,未逐条拍板)

claim 轮询 1s±20% 抖动;file 级租约=心跳 60s/超时 180s 回收重 claim;job 级租约 300s(实例死→job 回 queued);attempts=3,退避 10s/60s/300s;校验类失败(坏文件/非简历/解析炸)不自动重试直接终态;jd_gone 不自动重试;job 总超时 2h→partial;per-user 并发 running jobs ≤ 2;diff_alert 阈值=1 分。

### 9.5 待补信息

- **Dify 真实配额数**(D-2 唯一悬空的信息,非决策;拿到改 env 即生效)。

---

## 10. 验证清单(每票收尾必跑)

```bash
cd backend
# #A:图形状
.venv/bin/python -c "from app.agent.graph import build_graph; print(sorted(build_graph().get_graph().nodes))"
# 期望:含 resume_screening,不含 criteria_edit/resume_exec
.venv/bin/python -m pytest tests/ -x -q                        # 全量回归(零回退线)
# #A~#C 文档图渲染校验(verify 脚本挂掉时:npm i mermaid jsdom 后重建)
node /tmp/mmd-verify/verify.mjs ../docs/plan-resume-screening-line.md
# #C:单测清单
#   状态机:claim 竞态/五态迁移/租约回收/rejected 不阻塞 done/file_ids 强制重评 rejected
#   幂等:(job_id,md5,filename) 唯一键/evaluation_id 回填行跳过/jd_gone 不自动重试
#   事件:5 事件发射点齐全;payload v1;失败=末事件+缺口形态;老 steps 序列断言不变
#   总分:构造 LLM 加总错误样本→本地值胜出+diff_alert;Σmax=100 直通
# #D:冒烟
#   双实例并跑 claim 互斥;kill -9 后租约回收;cancel 收敛;20 文件闸=5 的墙钟
#   上传 2 份含 1 坏 1 该否决 → done(partial if failed):ok/rejected/failed 三分类正确
# #E:三写端各编辑一次 → confirmed 新 version+远端副本同步;老 job 锚不变;拒改非编辑面字段
```

---

## 附录:现状代码锚点(实施票的入手坐标)

| 事实 | 位置 |
|---|---|
| 主图装配/docstring 漂移/缺 typing import | `backend/app/agent/graph.py` |
| resume 线意图常量与分发表素材 | `nodes/routing.py`(`_route_destination`),`nodes/planning.py:45`,`nodes/files.py:30`,`nodes/editing.py:17,218+` |
| 批量流式评分循环(P0 回写插入点) | `services/agent_service.py:602,645-700` |
| 评分执行链①~⑦ | `services/resume_evaluation_service.py:74(facade),759(_normalize_total_score),944+(_save_evaluation_result)` |
| 闸门/软分/维度推导 | `services/resume_prescreen.py`(prescreen/extract_candidate_facts/build_scoring_dimensions:284),`services/requirement_parser.py:192(merge_weights)` |
| 评分标准远端 CRUD | `api/v1/endpoints/scoring_criteria.py:32,53`;生成端点 `hr_workflows.py:187` |
| 上传端点/文件读取/20 上限 | `api/v1/endpoints/agent.py:62-69,110-131` |
| 附件 schema(chat 无字节) | `app/schemas/agent.py:9-13` |
| UPLOAD_DIR 配置 | `app/core/config.py:159` |
| DB/compose | `app/core/database.py:94(create_all)`;`docker-compose.yml`(pgvector/pg16);alembic 在位(alembic.ini) |
| 前端 SSE 事件循环(未知 type 容忍) | `frontend/src/views/agent/HRAgent.vue:1499-1552` |
| decision-model 验证记录 | `backend/examples/decision_model.ipynb` |
| Send 并行实验脚本 | `/tmp/lg-send-exp/exp.py`(langgraph 1.0.10) |
