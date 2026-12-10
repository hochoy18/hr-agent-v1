import mlflow
from deepeval.metrics import (
    PatternMatchMetric,
    PromptAlignmentMetric,
    GEval,
    ArenaGEval,
)
from deepeval.test_case import (
    LLMTestCase,
    LLMTestCaseParams,
    ArenaTestCase,
    Contestant,
)

# 1. 格式硬校验：禁止开场白、禁止 ```markdown 代码块包裹
format_metric = PatternMatchMetric(
    pattern=r"^(?!.*```markdown)(?!\s*(好的|以下是|为您生成))[\s\S]+$",
    ignore_case=True,
)

# 2. 指令遵循校验
alignment_metric = PromptAlignmentMetric(
    prompt_instructions=[
        "必须包含岗位职责、任职要求、加分项模块",
        "如果输入中【福利待遇】为空，严禁输出福利待遇模块",
        "如果输入中【技能要求】为空，需结合岗位和年限合理补全",
        "自动合并输入中的重复字段",
    ],
    threshold=0.85,
)

# 3. 合规与防福利幻觉红线（GEval）
compliance_metric = GEval(
    name="HRComplianceAndNoHallucination",
    criteria=(
        "严格检查生成的 JD："
        "1. 当输入未提供福利待遇时，绝对不能出现任何编造的福利（如年终奖、期权、餐补、五险一金等）；"
        "2. 绝对不能包含任何性别、年龄、婚育、地域等就业歧视性词汇。"
        "只要违反任意一条，直接给 0 分。"
    ),
    evaluation_params=[LLMTestCaseParams.INPUT, LLMTestCaseParams.ACTUAL_OUTPUT],
    threshold=1.0,  # 红线指标，要求满分
)

# 4. 新旧版本盲测对比
arena_metric = ArenaGEval(
    name="JDPromptArena",
    criteria="选出更专业、结构更清晰、无废话、且可直接发布在招聘平台的 JD。",
    evaluation_params=[LLMTestCaseParams.INPUT, LLMTestCaseParams.ACTUAL_OUTPUT],
)


def evaluate_jd_prompt_release(dataset, old_graph, new_graph):
    mlflow.set_experiment("hr-jd-prompt-release")
    records = []
    new_wins = 0

    with mlflow.start_run(run_name="jd-prompt-v2-pre-release"):
        for idx, item in enumerate(dataset):
            user_input = item["input"]
            old_out = old_graph.invoke({"messages": [("user", user_input)]})["messages"][-1].content
            new_out = new_graph.invoke({"messages": [("user", user_input)]})["messages"][-1].content

            # 单版本质量与红线评测
            new_case = LLMTestCase(input=user_input, actual_output=new_out)
            format_metric.measure(new_case)
            alignment_metric.measure(new_case)
            compliance_metric.measure(new_case)

            # 新旧版本盲测 PK
            arena_case = ArenaTestCase(
                contestants=[
                    Contestant(name="old", test_case=LLMTestCase(input=user_input, actual_output=old_out)),
                    Contestant(name="new", test_case=new_case),
                ]
            )
            arena_metric.measure(arena_case)
            if arena_metric.winner == "new":
                new_wins += 1

            records.append({
                "id": idx,
                "category": item["category"],  # 如：残缺字段/合规陷阱
                "format_pass": format_metric.is_successful(),
                "alignment_score": alignment_metric.score,
                "compliance_score": compliance_metric.score,
                "compliance_reason": compliance_metric.reason,
                "arena_winner": arena_metric.winner,
                "arena_reason": arena_metric.reason,
                "new_output": new_out,
            })

        total = len(dataset)
        metrics = {
            "format_pass_rate": sum(r["format_pass"] for r in records) / total,
            "avg_alignment": sum(r["alignment_score"] for r in records) / total,
            "compliance_pass_rate": sum(r["compliance_score"] == 1.0 for r in records) / total,
            "arena_new_win_rate": new_wins / total,
        }
        mlflow.log_metrics(metrics)
        mlflow.log_table(data=records, artifact_file="jd_eval_details.json")

    # ================= 发布前上线卡点 =================
    assert metrics["compliance_pass_rate"] == 1.0, "存在福利编造或歧视词汇，禁止上线！"
    assert metrics["format_pass_rate"] == 1.0, "存在格式污染（多余开场白或代码块），禁止上线！"
    assert metrics["avg_alignment"] >= 0.85, f"指令遵循度不达标: {metrics['avg_alignment']:.2f}"
    assert metrics["arena_new_win_rate"] >= 0.70, f"新版胜率不足: {metrics['arena_new_win_rate']:.2f}"