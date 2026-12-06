"""简历链的 prompt 宿主文案(T8,ADR 0001/0003)。

两个宿主,均登记为单条 user message:

- ``resume.jd_auto_match``:投递邮件 JD 自动匹配——通用 LLM 单次调用,无独立
  system(默认 system 由 ``global.system`` 承载);主题、简历正文(调用点截
  8000 字)、JD 列表 JSON(序列化后截 12000 字)全部走数据块槽(ADR 0003)。
  原调用点在整串尾部另拼了 ``"\n\n "``(迁移前遗留字节外形),留在调用点,
  不进模板。
- ``resume.evaluate_model``:简历评分标准**默认文案**(送 Dify wf3 的 query)。
  远程 `/scoring-criteria/by-jd/{jd_id}` 有配置时整体覆盖(T8/AC2 覆盖逻辑
  原样保留,registry 只管默认值);取值异常/为空时回落到本宿主。零槽位
  纯文本——内部 JSON 示例的单花括号与 ``{{slot}}`` 正则无冲突。

原文自 app/services/resume_evaluation_service.py 的 `_match_best_jd` 内联字面
与 `_get_default_evaluation_model` 三引号串逐字搬移(判据见 prompt_render_diff
的 `resume.*` 两键)。
"""
from __future__ import annotations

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
