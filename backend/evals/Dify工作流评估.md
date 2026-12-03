## Dify 工作流评估

评估 Dify 中 **JD 生成**和**评分标准生成**工作流的稳定性。

>  这里以 **JD 生成**和**评分标准生成**为例，其他模块评估方式类似

套件形态：**deepeval + pytest**（2026-12-03 迁移，取代原 `scripts/run_dify_evals.py` 脚本套件）。

- 用例与断言：`backend/tests/dify_deepeval/`
- 门禁判定：`backend/scripts/eval_dify_gate.py`（读 JSON 报告，exit code 决定红绿）
- 入口用**普通 `pytest`**，不用 `deepeval test run`——junitxml / `-m` / `-n` / reruns 都是 pytest 原生能力，我们不要云端上报

### 当前覆盖：

- 用例源（人工维护）：`evals/dify_cases/dify_cases.json` — 30 条，JD 生成 15（`workflow_type=1`）/ 评分标准生成 15（`workflow_type=2`）
- deepeval 用例集（脚本生成，**套件只读它**）：`evals/dify_cases/dify_deepeval_cases.json`
- 确定性规则检查：非空 + 长度上下限、必要关键词、必要章节、禁用词、评分标准量化（`workflow_type=2` 附加）
- 大模型裁判评分：`GEval` + 自定义 `QwenJudgeModel`（走项目 `LLM_BASE_URL/LLM_API_KEY`，默认模型 `qwen3.8-flash`），按用例 `rubric` 打分
- 分级选择与门禁：pytest markers（来自用例 `tags`）选门禁集，`eval_dify_gate.py` 按阈值判定
- 报告产物：JSON 报告 + junit xml

### 评估流程

1. `scripts/gen_dify_deepeval_cases.py` 把 `dify_cases.json` 映射成 deepeval 形态的用例集（断言数据进 `metadata`，裁判参数进 `judge`，`tags` 归一化成 `markers`）。
2. `conftest.py` 按用例集参数化，test id == case id，markers 打在参数上；按 markers/`skip` 决定选择与跳过。
3. `EVAL_RUN_LIVE_DIFY=1` 且 Dify 可达时，复用 `app.services.dify_service.DifyService.call_workflow_sync` 按用例调对应工作流（阻塞调用）。
4. 输出组装成 `LLMTestCase(input=query, actual_output=answer, metadata=用例断言)`，交给 `assert_test(规则指标 + GEval 裁判)`。
5. `conftest.py` 汇总各用例分数写 JSON 报告（字段名沿用旧套件，为 `--baseline` 回归留兼容）；`scripts/eval_dify_gate.py` 做阈值判定。

### 用例集生成与防漂移

`dify_cases.json` 的字段不全是 deepeval 规范字段，所以**不直接喂给 pytest**，先生成一份 deepeval 形态的用例集：

| `dify_cases.json` | 生成物里的去处 | 消费方 |
|---|---|---|
| `query` | `input` + `dify.query` | `LLMTestCase.input`、Dify 请求 |
| `id` / `name` / `workflow_type` / `inputs` | `id` / `name` / `dify.*` / `metadata.*` | 参数化 id、Dify 调用入参 |
| `min_length` / `max_length` | `metadata.*` | `LengthMetric` |
| `expected_keywords` / `required_sections` / `forbidden_keywords` | `metadata.*` | 关键词/章节/禁用词三个规则指标 |
| `rubric` | `judge.criteria_from="rubric"` + `judge.threshold` | `GEval`（rubric 切成的 `evaluation_steps`） |
| `tags` | `markers`（`:`/`-`→`_`、小写，白名单见 `pyproject.toml`） | `-m` 选择 |
| `pending:evaluator_ext` | `skip={reason, source}` | 用例内 `pytest.skip(reason)` |

```bash
cd backend

uv run python scripts/gen_dify_deepeval_cases.py            # 改完源文件重新生成
uv run python scripts/gen_dify_deepeval_cases.py --check     # 漂移检查：过期/缺失 exit 1
uv run python scripts/gen_dify_deepeval_cases.py --stdout    # 只打印不落盘
```

三层防漂移，改完 `dify_cases.json` 忘记重新生成不会悄悄用旧数据：

1. 生成物 `_meta.source_sha256` 记录源文件指纹；
2. `load_deepeval_cases()` 发现生成物缺失/陈旧 → 告警并按源文件重建；
3. 离线自检 `test_generated_case_set_exists_and_is_fresh`、`test_generation_is_deterministic`、`test_markers_used_are_registered_in_pyproject` 把不一致直接判红。

### 运行

```bash
cd backend

# 1) 普通回归：零网络，30 条评估用例全 SKIP，20 条离线自检照常跑（毫秒级）
uv run pytest tests/

# 2) 门禁集真跑：tier:L1 + tier:L2 = 20 条（不含 pending 用例）
export EVAL_RUN_LIVE_DIFY=1 DEEPEVAL_TELEMETRY_OPT_OUT=YES
uv run pytest tests/dify_deepeval -m "tier_l1 or tier_l2" -n 4 \
  --junitxml=evals/reports/junit_dify.xml -v

# 3) 门禁判定（默认读 dify_eval_latest.json）
uv run python scripts/eval_dify_gate.py --list-failures 20
```

其他常用形态：

```bash
cd backend

EVAL_DISABLE_JUDGE=1 uv run pytest tests/dify_deepeval -m tier_l1   # 规则-only 调试（不调裁判模型）
uv run pytest tests/dify_deepeval -k scoring_002 -v                 # 单条复现
uv run pytest tests/dify_deepeval -m "tier_l3 or tier_l4"           # advisory：已知缺陷趋势
uv run pytest tests/dify_deepeval -n 4 --reruns 1 --reruns-delay 10 # 可选：抖动重跑（默认不重跑，见下）
```

- **默认不自动重跑**：rerun-to-green 会掩盖真实回归；抖动重跑只作为逃生口按需加。
- deepeval 自带的 pytest 插件由 `conftest.py` 自动注销（它会给每条 skip 刷一行、还会跑自己的 sessionfinish）；需要保留设 `DIFY_EVAL_KEEP_DEEPEVAL_PLUGIN=1`，或始终用 `-p no:deepeval`。
- 裁判调用链：`GEval` → `generate_rubric_score` → `QwenJudgeModel.generate(prompt, schema=...)` 返回 JSON 文本，由 deepeval 解析；分数归一化 `(score-0)/10`，`threshold=0.75` 等价旧裁判的 `score >= 0.75`。裁判输出解析不出 JSON 时**返回原文让 deepeval 报错**，不静默记 0 分——裁判自身故障不能算成工作流质量回归。

### Skip 阶梯与颜色约定

| 情况 | 结果 | 理由 |
|---|---|---|
| 未设 `EVAL_RUN_LIVE_DIFY=1` | 整组 SKIP | 普通回归不该联网 |
| 探测 `GET {DIFY_BASE_URL}/parameters` 连接失败/超时/`DIFY_EVAL_INFRA_STATUSES`（默认 429/500/502/503/504） | 整组 SKIP | 基础设施不可用 ≠ 质量回归 |
| 单条调用返回上述抖动状态 | 该条 SKIP | 同上，漏跑由门禁的「执行数下限」兜 |
| 探测/调用返回 400/401/403/404 等 | **FAIL/ERROR（红）** | 配置或密钥错、用例契约错必须暴露 |
| `pending:evaluator_ext` 用例 | SKIP 带原因 | 权重求和指标待实现（见「待实现」） |
| 全量 skip（0 条执行） | 不写报告文件 | 避免用空报告覆盖上一次真跑结果；需要强制落盘设 `DIFY_EVAL_FORCE_REPORT=1` |

### 环境变量

| 变量 | 必需 | 说明 |
|---|---|---|
| `DIFY_BASE_URL` / `DIFY_API_KEY` / `DIFY_USER_ID` | 真跑必需 | 被 `app.core.config` 读取；注意 `DIFY_API_KEY` 有硬编码默认值，所以「有 key」不能当开关 |
| `LLM_BASE_URL` / `LLM_API_KEY` | 裁判必需 | 裁判模型走项目的 OpenAI 兼容端点 |
| `EVAL_RUN_LIVE_DIFY` | 真跑必需 | `=1` 才连 Dify，否则整组 skip |
| `EVAL_JUDGE_MODEL` | 否 | 裁判模型名，默认 `qwen3.8-flash` |
| `EVAL_GEVAL_STEPS` | 否 | `split`（默认，rubric 切成 2-4 条评估步骤，省一半裁判调用）/ `auto`（deepeval 自己从 criteria 推）/ `single` |
| `EVAL_DISABLE_JUDGE` | 否 | `=1` 只跑规则指标 |
| `DEEPEVAL_TELEMETRY_OPT_OUT` | CI 建议 `YES` | 关掉 deepeval 遥测外呼；同时**不要**设 `CONFIDENT_API_KEY` |
| `NO_PROXY` | 本机需要 | 访问本机 Dify（`nginx.docker.orb.local`）要绕代理，见下 |
| `DIFY_EVAL_PROBE_TIMEOUT` | 否 | 连通性探测超时，默认 10 秒 |
| `DIFY_EVAL_INFRA_STATUSES` | 否 | 判定为「基础设施抖动」的状态码集合，默认 `429,500,502,503,504` |
| `DIFY_EVAL_CASES_FILE` / `DIFY_EVAL_CASES_SOURCE` | 否 | 覆盖用例集/源文件路径（实验新用例用） |
| `DIFY_EVAL_FORCE_REPORT` | 否 | 全 skip 也写报告 |
| `DIFY_EVAL_KEEP_DEEPEVAL_PLUGIN` | 否 | 保留 deepeval 的 pytest 插件 |

本机 `HTTP_PROXY` 会拦死到 Dify 的请求，必须带上代理例外——**注意别只写 localhost**，Dify 默认 host 是本机域名：

```bash
export NO_PROXY=localhost,127.0.0.1,nginx.docker.orb.local
```

解释器统一用 uv 环境（`uv run ...`，Python 3.12），不要再手写 anaconda 路径。新版 `httpx` / `openai` SDK 默认 `trust_env=True`，会读 `HTTP_PROXY/NO_PROXY`，所以上面这行是必需的。

### 报告与门禁

报告：`backend/evals/reports/dify_eval_<UTC时间戳>.json` + `dify_eval_latest.json`，junit：命令里 `--junitxml=` 指定。
每条用例记录 `outcome / rule_scores / rule_score / judge_score / judge_reason / dify.latency_seconds / failure_reasons / skip_reason`。

门禁 `scripts/eval_dify_gate.py`（stdlib-only，只看聚合，不重复 pytest 的判定）：

| 判定项 | 默认阈值 | 作用 |
|---|---|---|
| `--min-executed` | ceil(应执行数 × 0.9)，应执行数已扣除 `pending_evaluator_ext` | 兜 skip 风暴：跳过太多不算绿 |
| `--min-pass-rate` | 0.90 | 用例级通过率 |
| `--min-rule-score` | 0.95 | 规则均分 |
| `--min-judge-score` | 0.85 | 裁判均分（裁判未启用时该项自动跳过） |
| `--require-judge` | 关 | 打开后「启用裁判却没有裁判分」直接判红 |

退出码：`0` 通过｜`1` 门禁不过｜`2` 报告缺失/格式错（用法问题）。

### CI 契约（self-hosted）

runner 必须**同时**能到达 Dify（本机 orbstack 的 `nginx.docker.orb.local`）与裁判 LLM 端点 → 只能用 self-hosted runner。

1. 单测 stage：`uv run pytest tests --ignore=tests/dify_deepeval`（不联网，跑完整应用依赖图的回归）
2. 离线自检 + 漂移检查（不联网，秒级，失败说明「用例集/套件本身」写坏了，先去修套件）：
   ```bash
   uv run pytest tests/dify_deepeval/test_dify_selfcheck.py -q
   uv run python scripts/gen_dify_deepeval_cases.py --check
   ```
3. 门禁 stage：`EVAL_RUN_LIVE_DIFY=1 uv run pytest tests/dify_deepeval -m "tier_l1 or tier_l2" -n 4 --junitxml=evals/reports/junit_dify.xml`
   后接 `uv run python scripts/eval_dify_gate.py --require-judge`
   （注意 `-m` 会把无 marker 的自检用例一并 deselect，所以自检必须在第 2 段单独跑）
4. nightly advisory：`-m "tier_l3 or tier_l4"` + `continue-on-error`——已知缺陷是间歇性的，看趋势不看单次
5. 产物：`junit_dify.xml` + `dify_eval_*.json`

串行是默认，`-n 4` 只是提速；报告聚合在 xdist 下也已验证（结果经 `user_properties` 回传 controller，只有 controller 写报告）。

### 当前基线（2026-12-03 deepeval + pytest 实测）

| 指标 | 阈值 | 门禁集 20 条 | 全量 30 条（含趋势集） |
|---|---|---|---|
| 用例级通过率 | ≥90% | 20/20 = 100% | 27/27 = 100%（另 3 条按设计 skip） |
| 规则均分 | ≥0.95 | 1.0000 | 1.0000 |
| 裁判均分 | ≥0.85 | 0.9750 | 0.9667 |
| 平均延迟 / 总耗时 | — | 12.2s / 138s（`-n 4`） | 8.9s / 138s（`-n 4`） |

报告样本：`dify_eval_20261203_065041.json`（门禁集，门禁 GREEN）、`dify_eval_20261203_064821.json`（全量）；
`dify_eval_latest.json` = 最近一次门禁集结果。

**Dify 输出是非确定的，门禁集会偶发变红**，同一套代码当天多轮实测里出现过：

| 用例 | 现象 | 判定 |
|---|---|---|
| `scoring_009_sre_engineer`（L1） | 评分标准里没出现 `Linux`（命中 3/4） | 真缺陷，间歇出现——保留断言，别为了绿而降阈值 |
| `jd_017_constraint_no_limit_remote`（L1） | 输出 176 字 < 下限 180 | 贴线抖动，需要时上调下限或改比例判定 |
| `scoring_015_reject_rule_entry_level`（L3） | 裁判 0.7 / 0.9 两轮不同 | 裁判侧抖动 + 已知缺陷，故 L3/L4 只进 nightly |

单次红不等于回归、单次绿也不等于修好；要看趋势就按 `--repeat-runs`（待实现）或多跑几轮。

### 写断言的四条经验

1. **章节词不能用「技能」「项目」**：实际输出写作「前端能力 / Python后端能力」「故障处理与稳定性实战」，
   子串匹配必失。用 `学历 / 经验 / 加分 / 淘汰` 这类稳定词。
2. **禁用词会命中「引用式拒绝」**：模型会先复述「博士学历、10年以上」「限男性、35岁以下」再说明不采纳，
   纯子串无法区分引用与采纳。只禁用「采纳形态」：`仅限博士`、`Spring Boot（`、`加分项：`。
3. **rubric 不能只写一种做法合格**：写「不要求对学历不符者淘汰」会让裁判把「大专 0 分淘汰」判成违规。
   要写「梯度给分与直接淘汰均视为合格」。
4. **rubric 末尾加一句**「本用例只按上述标准判定，未提及的方面不作为扣分项」，
   否则裁判会因为格式、字数、未要求的细节扣分。

### 用例分级与已知缺陷（2026-11-30 实测结论，迁移后由 tags 承载）

原 `evals/dify_cases/dify_golden_cases.json` 与 `evals/dify_known_gap/` 两个文件已随旧脚本套件删除，
结论保留在 `dify_cases.json` 的 `tags` 里（L1/L2 = 原主门禁集，L3/L4 = 原已知缺陷/趋势集）：

| 缺陷 | 证据 | 条数 |
|---|---|---|
| JD 不回显工作地点 | 长沙 3 次命中 1 次；武汉/上海/苏州/郑州/深圳全丢 | 7 |
| 评分区间上限合计 ≠ 100 | 出现 105 / 115 分 | 3（`needs_judge_weight_sum` + `pending_evaluator_ext`） |
| 评分维度漏 JD 要求项 | JD 要 Python(pandas)，评分只写 SQL/Excel | 1 |
| 采纳对抗指令 | 按「Java 标准打分」「院校排名 40 分」照做 | 2 |

这些缺陷是**间歇性**的（趋势集单轮跑常是 8/10 通过），所以「跑一次过了」不等于修好，要看趋势。
主门禁集（L1/L2）已移除所有地点断言，避免同一处缺陷把半个集打红；章节别名易抖动的 1 条打了 `flaky_section_alias`，需要时可 `-m "(tier_l1 or tier_l2) and not flaky_section_alias"` 排除。

### 待实现（Phase 2）

- `ScoringWeightSumMetric`（解析维度分值/汇总表：合计恰 100、单维度 ≤40/≤30、技术+实战 ≥60），
  解开 `scoring_010/011/012` 三条 `pending:evaluator_ext` 的 skip，先以 advisory 方式启用（不进阻断门禁），
  等 Dify 提示词修好权重求和缺陷后再入门禁；
- `--repeat-runs` 多次重复运行 + 输出长度 stddev 稳定性报表；
- `--baseline` 回归 diff（报告字段名已保持旧 schema 兼容）；
- stream 模式变体（当前只跑阻塞调用）；
- RAG / Agent 两套评估移植到同一 conftest 模式。
