"""简历链的 prompt 宿主文案(T8,ADR 0001/0003)。

三个宿主,均登记为单条 user message:

- ``resume.jd_auto_match``:投递邮件 JD 自动匹配——通用 LLM 单次调用,无独立
  system(默认 system 由 ``global.system`` 承载);主题、简历正文(调用点截
  8000 字)、JD 列表 JSON(序列化后截 12000 字)全部走数据块槽(ADR 0003)。
  原调用点在整串尾部另拼了 ``"\n\n "``(迁移前遗留字节外形),留在调用点,
  不进模板。
- ``resume.evaluate_model``:简历评分标准**默认文案**(送 Dify wf3 的 query)。
  远程 `/scoring-criteria/by-jd/{jd_id}` 有配置时整体覆盖(T8/AC2 覆盖逻辑
  原样保留,registry 只管默认值);取值异常/为空时回落到本宿主。零槽位
  纯文本——内部 JSON 示例的单花括号与 ``{{slot}}`` 正则无冲突。
- ``resume.evaluate_model_structured``(票 #40):wf3 的**结构化维度 query**——
  仅当 job_requirements 存在 confirmed 版本时替换自由文本 criteria
  (ADR-0007「无 confirmed 即不筛不评」的反面:有 confirmed 则必用确认版本)。
  维度对象数组由 `resume_prescreen.build_scoring_dimensions` 从确认字段推导,
  整段 JSON 走 ``{{scoring_dimensions}}`` 数据块槽(ADR 0003);提取字段清单与
  输出 JSON 契约与默认宿主同构——`_parse_ai_response` 零回退,输出形状必须
  兼容(name/score/max/reason + total_score + 候选人信息别名)。

原文自 app/services/resume_evaluation_service.py 的 `_match_best_jd` 内联字面
与 `_get_default_evaluation_model` 三引号串逐字搬移(判据见 prompt_render_diff
的 `resume.*` 两键)。
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence

# JD 自动匹配(T8):四条指令原文相邻拼接、无换行分隔——迁移前即如此,逐字保留。
RESUME_JD_AUTO_MATCH_USER = (
    "你是一个职位匹配助手。"
    "1、如果候选人投递邮件的主题中包括了他要投递的岗位，则直接根据主题subject从给定的JD列表中选择最匹配的一项，匹配到直接输出jd id，不需要再根据简历内容匹配。若没有匹配到，则直接输出None"
    "2、如果投递邮件主题中没有要投递的岗位，则从候选人的简历内容，去从给定的JD列表中选择最匹配的一项。如果没有匹配到合适的岗位，则直接输出None"
    "输出要求：不要给出匹配理由，直接输出jd id的值,或者None"
    "\n\n候选人投递邮件主题：{{subject}}"
    "\n\n候选人简历：\n{{resume}}"
    "\n\nJD列表(JSON)：\n{{jd_list}}"
)

# 默认评分标准(T8):整段文本(含开头换行与 8 空格缩进)自 `_get_default_evaluation_model`
# 的返回串逐字嵌入,首尾字节与迁移前一致(尾部遗留 8 个空格属原形状)。
RESUME_EVALUATE_MODEL_USER = """
        请根据以下职位要求对简历进行评价，并按照指定的JSON格式返回结果：

        评价维度：
        1. 学历匹配度 (0-20分)
        2. 工作经验匹配度 (0-25分)
        3. 技能匹配度 (0-25分)
        4. 项目经验匹配度 (0-20分)
        5. 综合素质 (0-10分)

        请提取简历中的以下信息：
        - 姓名
        - 候选人自述的当前职位或期望职位
        - 工作年限
        - 教育水平
        - 年龄
        - 性别
        - 毕业院校

        返回格式必须是有效的JSON：
        {
          "evaluation_metrics": [
            {
              "name": "学历",
              "score": 15,
              "max": 20,
              "reason": "本科学历，符合岗位要求"
            }
          ],
          "total_score": 85,
          "name": "张三",
          "position": "前端开发工程师",
          "workYears": "3年",
          "education": "本科",
          "age": 28,
          "sex": "男",
          "school": "上海理工大学"
        }
        """


# 结构化评分 query(票 #40):骨架静态,维度对象数组整段走 {{scoring_dimensions}}
# 数据块槽(ADR 0003)。提取字段清单与输出 JSON 契约逐字沿用默认宿主形状——
# resume_evaluation_service._parse_ai_response 零回退,两条 query 的输出必须同形。
RESUME_EVALUATE_MODEL_STRUCTURED_USER = """请根据以下评分维度对候选人的简历进行评价，并按照指定的JSON格式返回结果：

评分维度（JSON 数组：name=维度名，max=该维度满分，desc=从简历核验的评分依据）：
{{scoring_dimensions}}

评分要求：
1. 逐个维度打分，每个维度的得分不得超过该维度满分 max；total_score 为各维度得分之和。
2. desc 中标注“必选”的技能须以简历原文核验，简历未出现的按不满足评分。
3. 只依据简历内容评价，不要虚构简历中不存在的经历。

请提取简历中的以下信息：
- 姓名
- 候选人自述的当前职位或期望职位
- 工作年限
- 教育水平
- 年龄
- 性别
- 毕业院校

返回格式必须是有效的JSON：
{
  "evaluation_metrics": [
    {
      "name": "学历",
      "score": 15,
      "max": 20,
      "reason": "本科学历，符合岗位要求"
    }
  ],
  "total_score": 85,
  "name": "张三",
  "position": "前端开发工程师",
  "workYears": "3年",
  "education": "本科",
  "age": 28,
  "sex": "男",
  "school": "上海理工大学"
}
"""


def build_evaluate_model_structured_query(scoring_dimensions: Sequence[Mapping[str, Any]]) -> str:
    """渲染 wf3 结构化 query(票 #40):维度列表是数据块,序列化进槽,永不进 catalog。

    序列化在 builder 内做(indent=2 的可读 JSON)——评估镜像(dify-deepeval wf3
    用例)以本函数产物为 query 基线,selfcheck 钉「builder 渲染 == 用例 query」
    防漂移。
    """
    import json

    from app.prompts.catalog import RESUME_EVALUATE_MODEL_STRUCTURED
    from app.prompts.loader import load_prompt, message_text_safe

    dimensions_json = json.dumps(list(scoring_dimensions), ensure_ascii=False, indent=2)
    return message_text_safe(
        load_prompt(RESUME_EVALUATE_MODEL_STRUCTURED),
        {"scoring_dimensions": dimensions_json},
        role="user",
    )
