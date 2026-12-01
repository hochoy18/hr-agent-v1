# 试卷生成功能技术文档

> 适用范围：HR Agent `智能试卷生成` 模块（前端页面 + Agent 对话两个入口）
> 代码基线：`backend/app/services/exam_service.py`、`backend/app/agent/`、`frontend/src/views/training/ExamGenerator.vue`
> 最后核对：2026-11-26

---

## 1. 一句话结论

试卷生成**不是本地大模型直调**，而是把「参考文档全文 + 结构化配置」拼成一段提示词，交给 **Dify 工作流 `type=5`** 生成一段**管道分隔的纯文本**，再由本地代码切块、转 Markdown、解析成结构化题目，最后落 `exams` / `questions` 两张表并返回一个可分享的答题链接。

三个必须记住的事实：

| 事实 | 影响 |
|---|---|
| 生成走 Dify `type=5`（阅卷走 `type=6`） | 生成质量、超时、并发都受 Dify App 配置约束，改本地 prompt 只是一半 |
| 模型输出是 `题干\|题型\|选项\|答案\|分值\|解析` + `***` 分题 | 所有解析器都按这个契约写，格式偏一段就整题丢弃 |
| 出题是**全文注入**，不是 RAG 检索 | 长文档会全塞进 `fileContent`；知识库的向量检索在这条链路上没被用到 |

---

## 2. 三类入口

同一个 `ExamService.generate_exam()`，有三条路进来，区别只在**谁触发**和**谁保存**。

| 入口 | 触发方式 | 实际接口 | 保存方 |
|---|---|---|---|
| **A. 试卷页表单** | 页面点「AI生成试卷」 | `POST /api/v1/hr-workflows/papers/generate`（`stream=true`） | **前端**：拿到全文后自己 `POST /exam-management/papers` |
| **B. Agent 对话（无附件）** | 聊天说「生成一份 Java 试卷」→ 配置卡确认 | `POST /api/v1/agent/exam/stream`（JSON） | **后端**：`exam_exec` 节点内自动 `save_exam` |
| **C. Agent 对话（带文档）** | 同上，但上传了参考文档 | `POST /api/v1/agent/exam/document-stream`（FormData） | **后端**：同上，自动保存 |

三者都汇入 `ExamService.generate_exam()`，参数完全一致。

> 注意：A 路径**不经过 LangGraph**。试卷页是直连 `hr-workflows` 端点，只有 B/C 才走 `exam_exec` 节点。

---

## 3. 端到端时序（以 C 路径为例）

```
前端 HRAgent.vue:1764
  └─ files.length ? streamExamWithDocuments : streamExam
        │
        ├─ POST /agent/exam/document-stream   FormData(exam_requirements JSON, files[], conversation_id)
        ▼
agent.py:188  stream_exam_generation_with_documents
        ├─ json.loads(exam_requirements)      # 解析失败直接 400
        ├─ _read_files(files)                 # 读成 bytes
        └─ graph_service.run_stream(
               preset_intent="exam_exec",
               extra_config={files, preset_params:{exam_requirements}})
        ▼
routing.py:25  route_intent_node
        └─ state.preset_intent 非空 → dest_node = "exam_exec"（跳过记忆与意图决策）
        ▼
files.py:54  exam_exec_node
        ├─ params = config["configurable"]["preset_params"]
        └─ files ? stream_exam_generation_with_documents : stream_exam_generation
        ▼
agent_service.py:971  stream_exam_generation_with_documents
        ├─ _normalize_exam_requirements()          # 补默认值（见 §4）
        ├─ _hydrate_exam_interview_context()       # 命中「面试方案」则挂上下文
        ├─ 逐份 _save_exam_source_document()       # 落 documents 表（不上向量库）
        │     └─ 无 extracted_content → extract_text_content()（PyMuPDF→pypdfium2→pypdf）
        └─ 回调 stream_exam_generation()
        ▼
agent_service.py:865  stream_exam_generation
        ├─ ExamService.generate_exam()             # ← 真正生成
        ├─ _drain_exam_display_buffer()            # 按 *** 切块
        ├─ _format_exam_question_block()           # 管道 → Markdown
        ├─ _generate_missing_exam_questions()      # 题量不足则二次补题
        └─ ExamService.save_exam(content=原始管道文本)
        ▼
SSE 事件流：progress ... delta ... artifact ... final
```

---

## 4. 配置项与默认值

### 4.1 后端归一化（`resources.py:945`）

无论上游传什么，都会过一遍 `_normalize_exam_requirements()`：

| 字段 | 默认值 | 说明 |
|---|---|---|
| `title` | `{subject}能力测试` → 无 subject 时 `候选人能力测试` | |
| `subject` | `_infer_exam_subject()` | 命中 Java/Python/Go/前端/后端/产品经理/AI产品经理/测试/算法/运营，否则「通用岗位」 |
| `description` | `None` | |
| `difficulty` | `medium` | **但不参与生成**，只影响落库展示 |
| `duration` | `60` | **但不参与生成**，只影响落库展示 |
| `total_score` | `100` | |
| `question_types` | `["single_choice","multiple_choice","short_answer"]` | 只支持这三种 |
| `question_counts` | `5 / 3 / 2` | 单选 / 多选 / 简答 |
| `knowledge_files` | `[]` | 元素形如 `{id, fileName}` |
| `special_requirements` | `""` | |

### 4.2 页面表单默认值（`ExamGenerator.vue:639`）

| 字段 | 默认 | 约束 |
|---|---|---|
| 试卷名称 | 空（必填） | 同时被当作 `subject` 传给生成接口 |
| 总分 | 100 | 50 ~ 200 |
| 单选 / 多选 / 简答 | 10 / 5 / 2 | 单选、多选各自 0~50，简答 0~20 |
| 知识库文件 | 空 | **前端强制要求至少选 1 个**，否则不发起请求 |
| 特殊要求 | 空 | |

> 页面上的「难度」「时长」只写进 `form`（`medium` / `90`），**既不在生成请求里，也不在生成 prompt 里**，仅在保存时落库。

---

## 5. 参考文档是怎么进来的

### 5.1 Agent 上传的文档

`_save_exam_source_document()`（`resources.py:663`）：

1. `sha256(content)` 去重，命中同用户同哈希直接复用；
2. 落盘 `UPLOAD_DIR/{user_id}/{filename}`，重名加 `_1`；
3. 建 `Document` 记录：`category="exam_source"`、`tags=["hr_agent","exam_generation"]`、**`knowledge_base_id=None`**；
4. `extracted_content` 为空时用 `extract_text_content()` 抽正文。

**这类文档不会分块、不会向量化、不属于任何知识库**。它只是「正文来源」。

### 5.2 没传文档时自动选一篇

`generate_exam()` 开场（`exam_service.py:627`）如果 `knowledge_files` 为空：

```python
selector = KBSelectionService(db)
selection = await selector.select_kb_for_question(
    question=f"{subject} {title} {description} {special_requirements}",
    user_id=user_id, max_candidates=200)
if selection.get("document_id"):
    knowledge_files = [selection["document_id"]]
```

而 `select_kb_for_question()` 的实现是：列出候选 → **把 `{document_id, filename}` 列表丢给主 LLM 选一个**（`temperature=0`, `max_tokens=400`）。

所以这一步本质是**按文件名猜**，不是按内容匹配。两个调用方的阈值还不一致：

| 调用方 | confidence 处理 |
|---|---|
| Agent prepare（`_select_exam_knowledge_files`） | `< 0.35` 直接丢弃，转「请上传文档」 |
| `generate_exam()` 内部 | **不设阈值**，只要有 `document_id` 就用 |

### 5.3 拼成提示词输入

```python
content_parts = [f"=== {filename} ===\n{content}" for ...]
combined_content = "\n\n".join(content_parts)   # 不截断
additional_inputs["fileContent"] = combined_content
```

同一个 `combined_content` 还会在「参考面试方案」模式下被拼上 `special_requirements[:2500]`。

---

## 6. 分值分配算法

`_allocate_question_scores(total_score, counts)`（`exam_service.py:1079`），权重固定 **单选 2 : 多选 3 : 简答 5**：

```
weighted_total = 2*c1 + 3*c2 + 5*c3
base_unit      = total_score // weighted_total
remainder      = total_score %  weighted_total

每题基础分 = w * base_unit
余数按「简答末尾 → 多选末尾 → 单选末尾」循环逐题 +1
```

**worked example**：100 分、5/3/2

- `weighted_total = 2*5 + 3*3 + 5*2 = 29`，`base_unit = 3`，`remainder = 13`
- 基础：单选 6×5=30、多选 9×3=27、简答 15×2=30，合计 87
- 余 13 分按序补：→ 单选 **7,7,7,7,7**（35）｜多选 **10,10,11**（31）｜简答 **17,17**（34）
- 合计 100 ✓

结果会以「请严格按照以下每题分值设置生成试卷：单选题每题分值（按题序）：7, 7, 7, 7, 7 …」的形式写进 query，同时放进 `additional_inputs["question_scores"]` 给工作流用。

**但只是"要求"，没有校验**：保存时用的是模型输出里每题自带的分值，不是这张表。所以「各题分之和 ≠ 试卷总分」是会发生的。

---

## 7. 提示词组装

`generate_exam()` 的 query 由 `query_parts` 顺序拼接（`exam_service.py:700-791`）：

1. **任务描述**：普通模式「请基于以下文档内容生成一份{subject}试卷」；面试方案模式则展开 6 条 8:2 配比规则
2. **格式契约**（最关键的一段）
   ```
   请严格按以下结构化格式输出，每题之间用 *** 分隔，每题只占一条记录：
   题干|题型|选项|正确答案|分值|解析
   题型只能使用中文：单选题、多选题、简答题。
   选项用中文分号；分隔，例如：选项A；选项B；选项C；选项D
   正确答案只填写选项字母或简答题要点，例如：A、AC、略。
   不要输出 Markdown 标题、编号列表或额外说明。
   ```
3. 标题 / 描述 / 题型 / 题量（含「必须严格生成合计 N 题，不得少题、多题或合并」）
4. 总分
5. **逐题分值清单**（见 §6）
6. 特殊要求

随后随 `additional_inputs` 一起发给 Dify：

| 参数 | 内容 |
|---|---|
| `fileContent` | 参考文档全文（面试方案模式下 = 文档 + 方案） |
| `total_score` | 总分 |
| `question_scores` | `{single_choice:[...], multiple_choice:[...], short_answer:[...]}` |
| `title` / `description` / `question_types` / `question_counts` / `special_requirements` | 有值才带 |
| `interview_plan_context` / `reference_document_content` / `generation_strategy` | 面试方案模式才带 |
| `kb_selection` | 自动选文档时的 `selected_document_id` / `kb_selection_confidence` |

> ⚠️ `exam_service.py:792` 有一行 `print('试卷要求：', query)`，会把整段提示词（含文档正文）打到 stdout。

---

## 8. 输出契约与解析

### 8.1 模型输出长这样

```
TCP 三次握手的第二次握手报文标志位是？|单选题|SYN；SYN+ACK；ACK；FIN|B|5|第二次握手服务端同时置 SYN 与 ACK。
***
以下哪些属于 HTTP 幂等方法？|多选题|GET；POST；PUT；DELETE|ACD|8|GET/PUT/DELETE 幂等，POST 不幂等。
```

### 8.2 两条消费路径

| 路径 | 处理 |
|---|---|
| **A. 页面** | `examApi.generateExam()` 解析 Dify SSE，只累加 `answer` 增量 → `fullContent` 即原始管道文本。前端 `parseExamContent()`（`ExamGenerator.vue:1485`）按 `***` + `|` 自己解析，随后 POST 保存时把 `questions` 一起提交 |
| **B/C. Agent** | `_drain_exam_display_buffer()` 按 `***` 切块（最后一段留缓冲，除非 `force`）→ `_format_exam_question_block()` 转 Markdown 逐题推送 → 保存时后端 `_parse_exam_content()` 再解析一次 |

### 8.3 Markdown 转换规则（`core.py:648`）

```
### {n}. {题型}（{score}分）

{题干}

**选项：**
- A. xxx
- B. xxx

**参考答案：** {答案}
**解析：** {解析}
```

注意：**6 段解析成功后，选项字母由顺序重新生成**（`chr(65+i)`），并剥掉模型自带的 `A.` 前缀。

### 8.4 解析是"全有或全无"

`_parse_exam_content()` 与前端 `parseExamContent()` 都是：

```python
parts = block.split("|")
if len(parts) != 6:
    continue        # 整题丢弃，不报错、不补救
```

只要题干、解析里出现一个 `|`，这题就消失，且控制台只有一行 warn。

---

## 9. 缺题补齐

`_generate_missing_exam_questions()`（`core.py:518`）在流式结束后跑一次：

1. `_missing_exam_question_counts()` 按题型统计「期望 - 实际」；
2. 只要有缺口，就用**同一套参数**再调一次 Dify（`stream=False`），但把：
   - `question_counts` 换成缺口数量
   - `title` 改成 `{原标题}补题`
   - `special_requirements` 追加「这是补题请求，只生成缺失题目」+ 已生成内容前 3000 字
3. 补题结果以 `***` 拼到原文末尾；
4. 补完仍不足只记一条 warning，不重试第三次。

局限：

- 只能补「数量」，补不了「某题型里少了一个知识点」；
- 补题用 `_missing_exam_question_scores()` 取滚分配结果的**末尾几项**，与已生成题的实际分值可能对不上；
- 补题内容是同步调用，会让首字延迟后再出现一段"追加"。

---

## 10. 落库与数据模型

### 10.1 保存链路

| 路径 | 保存调用 |
|---|---|
| A. 页面 | 前端 `POST /exam-management/papers`，body 里带 `content` + 前端解析好的 `questions` |
| B/C. Agent | 后端 `ExamService.save_exam({**exam, "content": exam_content})`，`questions` 由 `_parse_exam_content()` 兜底生成 |

`save_exam()`（`exam_service.py:111`）两段提交：先插 `exams` 并 `refresh` 拿 id，再逐条插 `questions`。

### 10.2 `exams`

| 列 | 来源 |
|---|---|
| `title` / `subject` / `description` / `difficulty` / `duration` / `total_score` | 配置项 |
| `question_types` / `question_counts` / `special_requirements` | 配置项（JSON / Text） |
| `knowledge_files` | 只存 `[{id, fileName}]`，**不存正文** |
| `content` | 模型原始输出（管道文本），用于再解析/展示 |
| `created_by` / `updated_by` | user_id |

### 10.3 `questions`

| 列 | 说明 |
|---|---|
| `question_type` | 中文（单选题/多选题/简答题） |
| `question_text` | 题干 |
| `options` | `[{"id":"A","text":"..."}]`，仅选择题 |
| `correct_answer` | 字母串（`AC`）或简答要点 |
| `score` | 来自模型输出 |
| `order_index` | 题号，从 1 开始 |
| `explanation` | 解析 |

`Exam.questions` 配了 `cascade="all, delete-orphan"`，删试卷连带删题。

---

## 11. 答题与阅卷闭环

1. 生成成功后返回 `share_url = /exam-share/{exam_id}`；
2. 该路由 `requiresAuth: false`（`router/index.js:236`），任何人拿到链接可答；
3. 取卷：`GET /exam-management/papers/{id}/share`（无需登录）；
4. 提交：`POST /hr-workflows/papers/submit` → `ExamService.submit_exam()`。

### 11.1 判分规则

| 题型 | 方式 |
|---|---|
| 单选 / 多选 | **本地直接比对**（`_grade_choice_answer`） |
| 简答等 | **逐题调 Dify `type=6`**，要求只返回纯数字 |

选择题细节（`exam_service.py:966`）：

- 单选：完全相等才满分，否则 0；
- 多选：完全相同满分；**是非空真子集（漏选）得一半分**；选了错项或超集 0 分；
- 答案先归一化：`AC` / `A,C` / `A、C` / 数组 / 大小写都能对齐。

### 11.2 结果表

`exam_results`：`exam_id`、`exam_name`、`student_name`、`department`、`total_possible_score`、`total_actual_score`、`exam_data`（全量 JSON：试卷 + 作答 + 逐题得分）、`submit_time`、`status`。

导出：`GET /exam-management/exam-results/{id}/export` → CSV。

---

## 12. 接口清单

| 方法 | 路径 | 用途 |
|---|---|---|
| POST | `/api/v1/hr-workflows/papers/generate` | 页面生成（stream / sync） |
| POST | `/api/v1/hr-workflows/papers/parse-intent` | 自然语言 → 表单字段（LLM + 正则兜底） |
| POST | `/api/v1/hr-workflows/papers/submit` | 提交答卷并阅卷 |
| POST | `/api/v1/agent/exam/stream` | Agent 生成（JSON，需 `confirmed_requirements`） |
| POST | `/api/v1/agent/exam/document-stream` | Agent 生成（FormData + 参考文档，最多 5 个） |
| GET | `/api/v1/exam-management/papers` | 列表（支持 search） |
| POST | `/api/v1/exam-management/papers` | 保存 |
| GET/PUT/DELETE | `/api/v1/exam-management/papers/{id}` | 详情 / 更新 / 删除 |
| GET | `/api/v1/exam-management/papers/{id}/share` | 分享答题页取卷（**免鉴权**） |
| GET | `/api/v1/exam-management/exam-results` | 成绩列表 |
| GET | `/api/v1/exam-management/exam-results/{id}/export` | 导出 CSV |
