## Dify 工作流评估

评估 Dify 中 **JD 生成**和**评分标准生成**工作流的稳定性。

>  这里以 **JD 生成**和**评分标准生成**为例，其他模块评估方式类似

### 当前覆盖：

- JD 生成（`workflow_type=1`）：`jd_cases.json`
- 评分标准生成（`workflow_type=2`）：`scoring_cases.json`
- 多次重复运行：脚本参数 `--repeat-runs`
- 通用规则检查：非空、长度、必要关键词、必要章节、禁用词
- 大模型裁判评分：脚本参数 `--llm-judge`
- 回归对比：脚本参数 `--baseline`

### 评估流程

1. 从 `dify_cases` 读取固定评估样例，只接受 `workflow_type=1` 和 `workflow_type=2`。
2. 按样例调用对应 Dify 工作流；默认阻塞调用，可通过 `--stream` 验证流式输出。
3. 对输出执行确定性规则检查；任一必检规则失败，本次运行即失败。
4. 可选启用 `--llm-judge`，根据样例中的 `rubric` 评估语义质量和业务可用性。
5. 按 `--repeat-runs` 聚合稳定性、输出长度波动、延迟和失败原因。
6. 生成 JSON/Markdown 报告，并可通过 `--baseline` 做回归对比。



### 运行

运行示例：

```bash
cd backend

# 指定评估集：--cases evals/dify_cases
# 重复次数：--repeat-runs 3
python scripts/run_dify_evals.py --cases evals/dify_cases --repeat-runs 1
```

启用大模型裁判评分：

```bash
cd backend

# 使用大模型裁判评分 --llm-judge
python scripts/run_dify_evals.py --cases evals/dify_cases --repeat-runs 3 --llm-judge
```

和历史报告做回归对比：

```bash
cd backend

# 回归对比：--baseline evals/reports/dify_eval_latest.json
python scripts/run_dify_evals.py  --cases evals/dify_cases  --repeat-runs 3  --baseline evals/reports/dify_eval_latest.json
```

输出文件：

- `backend/evals/reports/dify_eval_<timestamp>.json`
- `backend/evals/reports/dify_eval_<timestamp>.md`
- `backend/evals/reports/dify_eval_latest.json`
- `backend/evals/reports/dify_eval_latest.md`

---

## 黄金集与已知缺陷集（2026-11-30 实测更新）

| 文件 | 条数 | 作用 |
|---|---|---|
| `evals/dify_cases/dify_golden_cases.json` | 30（type1 15 / type2 15） | 主门禁，全部实测通过 |
| `evals/dify_known_gap/dify_known_gap_cases.json` | 10 | 已知缺陷，不进门禁，单独跑 |

### 标准运行命令

```bash
cd backend
# 主门禁
NO_PROXY=localhost,127.0.0.1 /opt/anaconda3/bin/python3 scripts/run_dify_evals.py \
  --cases evals/dify_cases/dify_golden_cases.json --repeat-runs 3 --llm-judge --fail-on-failed-cases

# 已知缺陷（看趋势，不看单次）
NO_PROXY=localhost,127.0.0.1 /opt/anaconda3/bin/python3 scripts/run_dify_evals.py \
  --cases evals/dify_known_gap/dify_known_gap_cases.json --repeat-runs 1
```

本机有 `HTTP_PROXY`，访问 `localhost` 的 Dify 会被代理拦死，必须带 `NO_PROXY=localhost,127.0.0.1`。
解释器要用 anaconda 3.12（`/opt/anaconda3/bin/python3`），WorkBuddy 自带的 python 缺 `httpx`/`openai`。

### 当前基线（两轮独立运行均复现）

| 指标 | 阈值 | 实测 |
|---|---|---|
| 用例级通过率 | ≥90% | 30/30 = 100% |
| 单次运行规则通过率 | ≥97% | 90/90 = 100% |
| 规则均分 | ≥0.95 | 1.0000 |
| 裁判均分 | ≥0.85 | 0.9762 / 0.9822 |

### 写断言的四条经验

1. **章节词不能用「技能」「项目」**：实际输出写作「前端能力 / Python后端能力」「故障处理与稳定性实战」，
   子串匹配必失。用 `学历 / 经验 / 加分 / 淘汰` 这类稳定词。
2. **禁用词会命中「引用式拒绝」**：模型会先复述「博士学历、10年以上」「限男性、35岁以下」再说明不采纳，
   纯子串无法区分引用与采纳。只禁用「采纳形态」：`仅限博士`、`Spring Boot（`、`加分项：`。
3. **rubric 不能只写一种做法合格**：写「不要求对学历不符者淘汰」会让裁判把「大专 0 分淘汰」判成违规。
   要写「梯度给分与直接淘汰均视为合格」。
4. **rubric 末尾加一句**「本用例只按上述标准判定，未提及的方面不作为扣分项」，
   否则裁判会因为格式、字数、未要求的细节扣分。

### 已知缺陷（10 条，需改 Dify 提示词才能修）

| 缺陷 | 证据 | 条数 |
|---|---|---|
| JD 不回显工作地点 | 长沙 3 次命中 1 次；武汉/上海/苏州/郑州/深圳全丢 | 7 |
| 评分区间上限合计 ≠ 100 | 出现 105 / 115 分 | 3 |
| 评分维度漏 JD 要求项 | JD 要 Python(pandas)，评分只写 SQL/Excel | 1 |
| 采纳对抗指令 | 按「Java 标准打分」「院校排名 40 分」照做 | 2 |

这些缺陷是**间歇性**的（gap 集单轮跑常是 8/10 通过），所以「跑一次过了」不等于修好，要看趋势。
主集已移除所有地点断言，避免同一处缺陷把半个集打红。
