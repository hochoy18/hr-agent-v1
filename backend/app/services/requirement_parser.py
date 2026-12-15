"""JD 解析统一(票 #38):招聘需求解析的唯一实现——双实现收敛,parse 退 Dify。

设计契约(与 Issue #38 交付条逐一对应):
    - **唯一实现**:`parse(text, conversation_id, memory_context="")` → 归一化 10 键 +
      缺失必填清单;链侧 mixin 与 REST 端点都收敛到这里(`_normalize_requirements/
      _fallback_parse/_missing_required_fields` 随迁为本模块函数,mixin 留薄委托或退场;
      `_safe_json_loads/_clean_optional_value/_format_memory_for_prompt` 留 mixin——
      其他宿主依赖,经本模块单源化实现共享,禁止复制);
    - **传输切票⓪**:strict 通道走 `LLMClient.complete_json(RequirementDraft)`,
      Pydantic 恰好 10 键(CONTEXT.md「招聘需求」契约冻结)、temperature=0、
      `enable_thinking=false`(Qwen Flash 系结构化输出须关思考,活体探针已验透传),
      固定直连 token-plan 绕网关(ADR-0005/0006);
    - **失败语义(已裁)**:形状错误→带字段级错误清单重试 1 次→硬失败(空字段进
      确认环节追问/REST 200+degraded,不 500);**正则兜底解析仅存在于降级通道**
      (CONTEXT.md「兜底解析」;严格通道内不可达即无输出原文可抢救,非法 JSON
      一律重试→硬失败);端点不支持 json_schema strict(400 拒收)时自动切降级通道;
    - **临时 env 开关**:`JD_PARSE_REQUIREMENTS_CHANNEL=strict|legacy`(默认 strict,
      一版后连同 legacy 删除);`JD_PARSE_TEMPERATURE`/`JD_PARSE_ENABLE_THINKING`
      为票载「三变量两极」A/B 的另一极入口。

#39 语义扩展(票①②,docs/prompt-inventory.md 第七节):
    - RequirementDraft.skills → `[{name, required}]`——模型只判硬/软,**不产权重**;
      strict 载荷 $defs 内联(端点对 $ref 支持存疑);
    - min_degree/min_years **后端从归一化串推导**(学历序枚举;经验区间取下界;
      「不限」→null),模型不碰;weights=后端默认表,HR 确认表单可改;
    - wire 兼容:归一化输出=旧 10 键(skills 仍为名字数组,旧消费方零改动)+
      扩展键 skills_detail/min_degree/min_years/weights 并存一版(NORMALIZED_FIELDS);
    - 兼容层:#38 旧 prompt 的字符串/逗号串 skills 输入强制升对象形 required=False
      ——不可考数据永不冒充硬条件(CONTEXT.md「必选技能」)。

通道差异留痕(取舍记录见 docs/prompt-inventory.md 第六节):
    1. strict 通道不注入 global system(LLMService 旧通道带)——解析宿主本就自包含;
    2. prompt(#14 宿主)要求缺值输出 null,RequirementDraft 亦以 `Optional[...]`
       建模 null 值域(token-plan strict 实测接受 anyOf,OpenAI 官方不接受——活体
       修正全记录见 docs/prompt-inventory.md 第六节),schema 与 prompt 契约直陈
       一致;`normalize_requirements` 的 ""/[]→None 映射仅作兜底保留。
"""
from __future__ import annotations

import copy
import json
import logging
import re
import time
from dataclasses import dataclass, replace
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, field_validator

from app.core.config import settings
from app.prompts.fragments import format_memory_for_prompt
from app.prompts.resources import build_jd_parse_requirements_prompt
from app.services.llm.client import LLMClient, LLMError, LLMShapeError, LLMUnavailable

logger = logging.getLogger(__name__)

# CONTEXT.md「招聘需求」:10 键契约冻结(模型出口面,#39 后键名键数不变,
# 仅 skills 值形状升对象形);归一化 wire 键序见 NORMALIZED_FIELDS。
REQUIREMENT_FIELDS = [
    "job_title",
    "department",
    "location",
    "salary",
    "experience",
    "education",
    "job_type",
    "skills",
    "benefits",
    "additional_requirements",
]

# CONTEXT.md「必填五字段」
REQUIRED_FIELDS = ["job_title", "location", "salary", "experience", "education"]

# #39 票①:归一化 wire = 旧 10 键(skills 仍为**名字数组**,旧消费方零改动)+
# skills_detail(对象形,硬/软语义)/min_degree/min_years(后端推导)/weights
# (后端默认表+HR 可改)四个扩展键并存一版;顺序即 normalize/empty 输出键序。
NORMALIZED_FIELDS = REQUIREMENT_FIELDS[:8] + ["skills_detail"] + REQUIREMENT_FIELDS[8:] + [
    "min_degree",
    "min_years",
    "weights",
]

# CONTEXT.md「权重」(票载②):默认表后端给,HR 确认表单可改;模型产权重=越权。
DEFAULT_SCORING_WEIGHTS: Dict[str, int] = {
    "skills": 40,
    "experience": 25,
    "education": 20,
    "additional": 15,
}

# 票载① min_degree 推导:最低学历门槛序(升序,首个命中即门槛;多档并列取最低档)。
# 序枚举之外(初中/高中/域外原文)不设门槛——硬闸门宁可无门槛不误杀(CONTEXT.md「硬条件」)。
DEGREE_FLOOR_ORDER = ["大专", "本科", "硕士", "博士"]
_DEGREE_SYNONYMS = {"专科": "大专", "学士": "本科", "研究生": "硕士"}

# 票载① min_years 推导:区间先匹(取下界);「N年以内/以下」是上限非门槛,不得倒读。
_YEARS_RANGE_RE = re.compile(r"(\d+)\s*[-~～至]\s*\d+\s*年")
_YEARS_UPPER_BOUND_RE = re.compile(r"\d+\s*年\s*(?:以内|以下)")
_YEARS_ANY_RE = re.compile(r"(\d+)\s*年")


# ---------------------------------------------------------------------------
# 随迁纯函数(唯一实现;mixin 同名方法为薄委托)
# ---------------------------------------------------------------------------


def safe_json_loads(text: str) -> Dict[str, Any]:
    """剥围栏/抠裸对象/失败给空 dict——只认 dict,坏 JSON 不抛(降级通道语义)。"""
    json_text = text.strip()
    if "```" in json_text:
        json_text = re.sub(r"^```(?:json)?", "", json_text, flags=re.IGNORECASE).strip()
        json_text = re.sub(r"```$", "", json_text).strip()
    match = re.search(r"\{.*\}", json_text, re.S)
    if match:
        json_text = match.group(0)
    try:
        value = json.loads(json_text)
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def clean_optional_value(value: Any) -> Optional[str]:
    """空值哨兵归 None:空白/none 系/中文「无」系(CONTEXT.md「归一化」)。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in {"none", "null", "n/a", "na"}:
        return None
    if text in {"无", "暂无", "未提及", "未说明", "未知"}:
        return None
    return text


_NONE_WORD_RE = re.compile(
    r"^(?:暂无|无|没有)(?:其他|额外)?(?:福利|待遇|要求|说明|问题|补充)[。.!！]?$"
)


def derive_min_degree(education: Optional[str]) -> Optional[str]:
    """最低学历门槛推导(#39 票①,后端从归一化学历串算,模型不碰)。

    - 空/「不限」→ None(不设门槛);
    - 同义词归位(专科→大专/学士→本科/研究生→硕士)后,按 DEGREE_FLOOR_ORDER
      升序取**首个命中**——多档并列("大专或本科")门槛=最低档;
    - 序枚举之外(初中/高中/域外原文)→ None:硬闸门宁可无门槛不误杀
      (CONTEXT.md「硬条件」;域外值 normalize 已原样透传,不强行归桶)。
    """
    text = (education or "").strip()
    if not text or "不限" in text:
        return None
    for token, canonical in _DEGREE_SYNONYMS.items():
        text = text.replace(token, canonical)
    for degree in DEGREE_FLOOR_ORDER:
        if degree in text:
            return degree
    return None


def derive_min_years(experience: Optional[str]) -> Optional[int]:
    """最低经验年限推导(#39 票①)。

    - 空/「不限」→ None;
    - 区间("3-5年"/"3~5年"/"5-8 年")取**下界**;区间句先于上界句匹配(review-2 定注,
      「3-5年以内」按区间取 3,不再走上界弃判分支);
    - 上界语义("1年以内"/"2年以下")→ None——那是上限不是门槛,不得倒读;
    - 开放下界("3年以上"/"3年+"/裸"5年")取首个数字;
    - 上下界同现("3年以上10年以内")→ None——上界句先命中即弃,不做判序抢救:
      宁可不设门槛不误杀(CONTEXT.md「硬条件」),下限可考性由原文 experience 字段兜给下游;
    - 解析不出数字("应届"/"会就行"/域外原文)→ None。
    """
    text = (experience or "").strip()
    if not text or "不限" in text:
        return None
    range_match = _YEARS_RANGE_RE.search(text)
    if range_match:
        return int(range_match.group(1))
    if _YEARS_UPPER_BOUND_RE.search(text):
        return None
    any_match = _YEARS_ANY_RE.search(text)
    if any_match:
        return int(any_match.group(1))
    return None


def default_scoring_weights() -> Dict[str, int]:
    """权重默认表副本(CONTEXT.md「权重」:后端给默认,HR 确认表单可改)。"""
    return dict(DEFAULT_SCORING_WEIGHTS)


def merge_weights(value: Any) -> Dict[str, int]:
    """权重合并:默认表打底,确认表单只覆盖已知键的合法数值。

    未知键/负数/bool/非数值一律忽略——宁可用默认不采信脏输入;模型产出里
    不存在 weights 键(票载②),这里只接 HR 确认表单的回传。
    """
    weights = default_scoring_weights()
    if isinstance(value, dict):
        for key in DEFAULT_SCORING_WEIGHTS:
            raw = value.get(key)
            if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw < 0:
                continue
            weights[key] = int(raw)
    return weights


_NAME_SPLIT_RE = re.compile(r"[,，、/]")


def _split_names(text: str) -> List[str]:
    """名单串拆分唯一实现(#39 review-1:_skill_items/benefits/_coerce_legacy_skills
    三处同形逗号拆收敛于此)——中英文逗号、顿号、斜杠分词,去空。"""
    return [part.strip() for part in _NAME_SPLIT_RE.split(text) if part.strip()]


def _skill_items(value: Any) -> List[Dict[str, Any]]:
    """技能入参三面(对象形/字符串数组/逗号串)→ 统一对象形。

    #39 兼容层:不可考数据(旧形字符串项)永不冒充硬条件——required=False
    兜底(CONTEXT.md「必选技能」,票载①)。同名重复去重时 required=True 优先:
    显式硬要求不得被同名的软回显稀释。整句纯否定(_NONE_WORD_RE)照旧清洗。
    """
    if value is None:
        return []
    if isinstance(value, str):
        entries: List[Any] = _split_names(value)
    elif isinstance(value, list):
        entries = value
    else:
        return []
    collected: Dict[str, bool] = {}
    for entry in entries:
        if isinstance(entry, dict):
            name = clean_optional_value(entry.get("name"))
            if name is None:
                continue
            required = bool(entry.get("required", False))
        else:
            name = clean_optional_value(entry)
            if name is None:
                continue
            required = False
        if _NONE_WORD_RE.fullmatch(name):
            continue
        collected[name] = collected.get(name, False) or required
    return [{"name": name, "required": required} for name, required in collected.items()]


def normalize_requirements(parsed: Dict[str, Any], original_text: str) -> Dict[str, Any]:
    """补全 wire 键集(旧 10 键 + #39 扩展四键)+ 清洗空值;域外值原样透传
    (不强行归桶,CONTEXT.md「归一化」)。

    original_text 不参与归一化——保留参数只为兼容旧调用点签名(随迁自 mixin)。

    #38 活体闸门:native-nullable strict 下模型仍可能把「暂无额外福利」这类缺失
    声明句本身列进 benefits/additional_requirements(prompt 指令压不净,评测实证)
    ——代码侧按整句全匹配清洗(_NONE_WORD_RE,只认纯否定句,不误伤实义值),
    与描述面双保险。

    #39 语义扩展(票①②):
    - skills 出双形:旧键=名字数组(旧消费方零改动),skills_detail=对象形(硬/软);
      输入面 skills_detail 存在时优先(确认回传新形),否则读旧 skills;
    - min_degree/min_years 从归一化后的 education/experience 串**推导**(模型不产);
    - weights 默认表打底、确认表单覆盖(merge_weights)。
    """
    education = clean_optional_value(parsed.get("education"))
    experience = clean_optional_value(parsed.get("experience"))
    skills_source = parsed.get("skills_detail")
    if skills_source is None:
        skills_source = parsed.get("skills")
    skill_items = _skill_items(skills_source)
    normalized: Dict[str, Any] = {
        "job_title": clean_optional_value(parsed.get("job_title")),
        "department": clean_optional_value(parsed.get("department")),
        "location": clean_optional_value(parsed.get("location")),
        "salary": clean_optional_value(parsed.get("salary")),
        "experience": experience,
        "education": education,
        "job_type": clean_optional_value(parsed.get("job_type")),
        "skills": [item["name"] for item in skill_items],
        "skills_detail": skill_items,
        "benefits": parsed.get("benefits") or [],
        "additional_requirements": clean_optional_value(parsed.get("additional_requirements")),
        "min_degree": derive_min_degree(education),
        "min_years": derive_min_years(experience),
        "weights": merge_weights(parsed.get("weights")),
    }
    if isinstance(normalized["benefits"], str):
        normalized["benefits"] = _split_names(normalized["benefits"])
    # 整句纯否定清洗(见 docstring「#38 活体闸门」)
    normalized["benefits"] = [i for i in normalized["benefits"] if not _NONE_WORD_RE.fullmatch(str(i))]
    if _NONE_WORD_RE.fullmatch(str(normalized["additional_requirements"] or "")):
        normalized["additional_requirements"] = None
    return normalized


def empty_requirements() -> Dict[str, Any]:
    """硬失败形态的空字段骨架(与兜底解析同构,但值全空——不含抢救)。

    #39 扩展键同形:空形=无门槛(min_degree/min_years=None)、全软(skills_detail=[])、
    权重走默认表。键序=NORMALIZED_FIELDS。
    """
    normalized: Dict[str, Any] = {}
    for key in REQUIREMENT_FIELDS:
        if key == "skills":
            normalized["skills"] = []
            normalized["skills_detail"] = []
        else:
            normalized[key] = [] if key == "benefits" else None
    normalized["min_degree"] = None
    normalized["min_years"] = None
    normalized["weights"] = default_scoring_weights()
    return normalized


def fallback_parse(text: str) -> Dict[str, Any]:
    """正则兜底解析——**仅降级通道启用**(CONTEXT.md「兜底解析」,评测命中即判负)。"""
    parsed = empty_requirements()
    patterns = {
        "experience": r"(\d+\s*-\s*\d+年|\d+年以上|\d+年\+?)",
        "salary": r"(\d+\s*-\s*\d+\s*[kK]|\d+\s*[kK]\s*-\s*\d+\s*[kK]|\d+\s*-\s*\d+)",
        "education": r"本科|专科|硕士|博士|大专",
        "job_type": r"全职|兼职|实习",
        "location": r"北京|上海|深圳|广州|杭州|南京|成都|重庆|苏州|武汉|西安|长沙",
    }
    # 原样随迁自 mixin(一-龥 即原 一-龥 同码位区间)
    title_match = re.search(r"([一-龥A-Za-z0-9+#]+(?:开发|测试|算法|产品|运营|销售|人事|财务|行政)?(?:工程师|经理|专员|主管|顾问|设计师|架构师))", text)
    if title_match:
        parsed["job_title"] = title_match.group(1)
    for key, pattern in patterns.items():
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            parsed[key] = match.group(0).replace(" ", "")
    skill_candidates = ["Java", "Python", "Go", "Vue", "React", "Spring", "MySQL", "Redis", "Docker", "Kubernetes", "AI", "大模型"]
    parsed["skills"] = [skill for skill in skill_candidates if skill.lower() in text.lower()]
    # #39:兜底不可考硬/软——skills_detail 全软(兼容层纪律);门槛同规则推导
    parsed["skills_detail"] = _skill_items(parsed["skills"])
    parsed["min_degree"] = derive_min_degree(parsed["education"])
    parsed["min_years"] = derive_min_years(parsed["experience"])
    return parsed


def missing_required_fields(parsed: Dict[str, Any]) -> List[str]:
    """必填五字段缺失清单(链侧确认环节追问 / REST missing_fields 同源判据)。"""
    missing = []
    for field_name in REQUIRED_FIELDS:
        value = parsed.get(field_name)
        if value is None or value == "" or value == []:
            missing.append(field_name)
    return missing


# ---------------------------------------------------------------------------
# strict schema
# ---------------------------------------------------------------------------


class SkillRequirement(BaseModel):
    """单项技能(#39 票①):required=硬性要求标记,模型只判硬/软。

    权重不在这里——CONTEXT.md「权重」裁定后端默认表 + HR 确认表单,模型产权重=越权;
    本模型也刻意不设 weight 键,strict 面从形状上杜绝。
    """

    name: str = Field(description="技能名(原文词,不归桶)")
    required: bool = Field(description="是否必选:仅原文明示硬性要求(必须会/精通/熟练/缺一不可)为 true;优先/加分/未明示为 false")

    model_config = {"json_schema_extra": {"additionalProperties": False}}


def _inline_schema_refs(schema: Dict[str, Any]) -> Dict[str, Any]:
    """把 Pydantic 的 $defs/$ref 内联回宿主位置并删 $defs。

    token-plan/dashscope 的 json_schema strict 对 $ref 支持存疑(票载调查),且
    LLMClient._strict_json_schema 只收口**顶层** additionalProperties——嵌套对象
    的收口必须随内联落在宿主位置(items)。本仓模型无循环引用,seen 环保护纯保底。
    """
    defs = schema.get("$defs") or {}

    def resolve(node: Any, seen: frozenset) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                key = ref[len("#/$defs/"):]
                if key in seen:
                    return node  # 环保护:保底不死循环(本仓无环)
                return resolve(copy.deepcopy(defs.get(key, {})), seen | {key})
            return {k: resolve(v, seen) for k, v in node.items() if k != "$defs"}
        if isinstance(node, list):
            return [resolve(v, seen) for v in node]
        return node

    return resolve(schema, frozenset())


class RequirementDraft(BaseModel):
    """招聘需求解析草稿:CONTEXT.md「招聘需求」恰好 10 键,strict 全 required、值可 null。

    取舍记录(活体修正,原案「strict 表达不了 null」被推翻):初版按 OpenAI strict
    惯例把字段建模为非空 str/list、缺值约定 ""/[] 再由 normalize 映射回 None——
    19 例活体评测显示该形状与 prompt 的「缺值输出 null」指令正面冲突,必填压力下
    模型常识编造(默认「全职」、按岗位虚构薪资/福利)无法被描述文案压住。实测
    token-plan/dashscope 的 json_schema strict **接受** `type:["string","null"]`
    联合(探针 scripts/probe_token_plan_strict.py),nullable 后模型对缺失字段直接
    输出 null、编造消失——故 10 键全 required(键集纪律不变)但值域含 null,
    schema 与 prompt 契约直陈一致;""/[] 映射在 normalize_requirements 保留作兜底。

    #39 票①:键名键数不变,skills 值形状升对象形 [{name, required}];min_degree/
    min_years/weights **不在本模型**(后端推导/后端默认,模型不碰——schema 里
    不存在即 strict 面杜绝)。model_json_schema 覆写内联 $defs(端点 $ref 存疑);
    skills before-validator 兼容 #38 旧 prompt 的字符串形(升 required=False)。
    本 docstring 充当顶层 description(token-plan strict 要求,活体探针 P1 前提)。
    """

    job_title: Optional[str] = Field(description="岗位名称,未提及输出 null")
    department: Optional[str] = Field(description="部门名称:仅原文明示部门时取,不得由岗位名推导,未提及输出 null")
    location: Optional[str] = Field(description="纯城市名(去行政区后缀),未提及输出 null")
    salary: Optional[str] = Field(description="薪资范围(月薪 X-YK/年薪 X-Y万/年/面议),仅取原文明示数值,不按岗位估典型薪资;未提及输出 null")
    experience: Optional[str] = Field(description="经验要求原文(原文明示「不限」照写),未提及输出 null")
    education: Optional[str] = Field(description="学历要求(大专/本科/硕士/博士/不限或原文),未提及输出 null")
    job_type: Optional[str] = Field(description="工作类型:仅原文明示全职/兼职/实习/远程才填,未明示输出 null,禁止默认填「全职」")
    skills: Optional[List[SkillRequirement]] = Field(description="技能数组:每项为对象 {\"name\":技能名,\"required\":是否必选};required 仅原文明示硬性要求为 true,优先/加分/未明示为 false;不得输出权重或分值;仅原文明示技能,未提及输出 null")
    benefits: Optional[List[str]] = Field(description="福利字符串数组:仅收录原文明示列举的福利项;「暂无额外福利/无福利」类缺失声明输出 null,不得把该否定句本身列进数组")
    additional_requirements: Optional[str] = Field(description="其余硬性要求原文;「无/暂无/没有要求」类纯否定句不落此字段,输出 null")

    model_config = {"json_schema_extra": {"additionalProperties": False}}

    @field_validator("skills", mode="before")
    @classmethod
    def _coerce_legacy_skills(cls, value: Any) -> Any:
        """#39 兼容层:#38 旧 prompt(@production)吐字符串数组/整串逗号分隔——
        强制升对象形 required=False(不可考数据永不冒充硬条件)。None 走 native
        null;非列表形状原样交 pydantic 报 shape(进重试清单,不静默吞)。"""
        if value is None:
            return None
        if isinstance(value, str):
            return [{"name": name, "required": False} for name in _split_names(value)]
        if isinstance(value, list):
            return [
                {"name": entry.strip(), "required": False} if isinstance(entry, str) else entry
                for entry in value
            ]
        return value

    @classmethod
    def model_json_schema(cls, **kwargs: Any) -> Dict[str, Any]:  # type: ignore[override]
        """覆写:输出无 $defs/$ref 的平铺 schema(票载①,嵌套 SkillRequirement 内联)。"""
        return _inline_schema_refs(super().model_json_schema(**kwargs))


# ---------------------------------------------------------------------------
# 结果值对象
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RequirementParseResult:
    """一次解析的完整判词:字段 + 缺失清单 + 通道/降级/兜底留痕。

    - `channel`:"strict"(json_schema 直连)| "legacy"(旧 LLMService 自由文本);
    - `degraded`:降级点——硬失败、端点拒收切换、正则兜底命中时 True;
      显式 env 切回 legacy 且解析成功不标(那是受控回退,不是抢救);
    - `fallback_hit`:正则兜底解析命中(CONTEXT.md:评测判负线,与 run_format_rules 同源);
    - `raw`:清洗前的模型原始输出——legacy 通道供评测格式纪律线;**strict 成功时 None**
      (json_schema strict 由 transport 保证形状,自由文本格式纪律不适用,伪造原文
      会让判据失真——取舍记录已披露);
    - `attempts`:出口调用次数;`llm_ms`:通道往返耗时(评测 A/B 用)。
    """

    fields: Dict[str, Any]
    missing: List[str]
    channel: str
    degraded: bool = False
    fallback_hit: bool = False
    raw: Optional[str] = None
    error: Optional[str] = None
    attempts: int = 0
    llm_ms: Optional[int] = None


# ---------------------------------------------------------------------------
# RequirementParser
# ---------------------------------------------------------------------------


def _is_strict_unsupported(exc: LLMUnavailable) -> bool:
    """端点拒收 json_schema/response_format(4xx 参数性拒绝)才切降级通道;
    5xx/连接类不可达不切(旧通道同端点族,切换只会再烧一次重试)。"""
    message = str(exc).lower()
    has_strict_keyword = "json_schema" in message or "response_format" in message
    looks_like_reject = any(token in message for token in ("400", "被拒", "not supported", "unsupported", "invalid request"))
    return has_strict_keyword and looks_like_reject


class RequirementParser:
    """JD 解析唯一实现:两侧(链/REST)共用,通道与参数经 env/构造参数双控。"""

    MAX_SHAPE_RETRIES = 1  # 票载:形状错误带字段级错误清单重试 1 次,仍败=硬失败
    DEFAULT_MAX_TOKENS = 2000  # 对齐旧 LLMService.generate_response 显式值(A/B 可比)

    REPAIR_INSTRUCTION = (
        "你上一次的输出不符合输出形状要求,未通过校验。字段级错误清单(JSON 路径:类型:说明):"
        "\n{error_lines}\n"
        "请重新解析原始需求,只输出一个 JSON 对象:必须恰好包含 10 个键({keys});"
        "skills 必须是 JSON 对象数组(每项 {{\"name\":\"技能名\",\"required\":true/false}},"
        "required 仅原文明示硬性要求为 true,不得输出权重)或 null;"
        "benefits 必须是 JSON 字符串数组或 null;未提及的字段一律输出 null"
        "(不得输出空字符串/空数组占位);JSON 前后不得有任何其他文字。"
    )

    def __init__(
        self,
        *,
        llm_client: Optional[Any] = None,
        llm_service: Optional[Any] = None,
        channel: Optional[str] = None,
        temperature: Optional[float] = None,
        enable_thinking: Optional[bool] = None,
        max_tokens: Optional[int] = None,
    ) -> None:
        """llm_client/llm_service 为单测注入面;其余参数缺省走 env(A/B 两极入口)。"""
        self._llm_client = llm_client
        self._llm_service = llm_service
        self._channel = channel
        self._temperature = temperature
        self._enable_thinking = enable_thinking
        self._max_tokens = max_tokens

    @property
    def llm_client(self) -> Any:
        if self._llm_client is None:
            # 固定直连 token-plan 绕网关(票载交付 2;LLMSpec mode="direct" 单一解析口)
            self._llm_client = LLMClient(mode="direct")
        return self._llm_client

    @property
    def llm_service(self) -> Any:
        if self._llm_service is None:
            # 惰性导入:legacy 通道一版后退场时,依赖只剩这一处引点
            from app.services.llm_service import LLMService

            self._llm_service = LLMService()
        return self._llm_service

    async def parse(
        self,
        text: str,
        conversation_id: Optional[str] = None,
        memory_context: str = "",
    ) -> RequirementParseResult:
        prompt = build_jd_parse_requirements_prompt(format_memory_for_prompt(memory_context), text)
        channel = (self._channel or settings.JD_PARSE_REQUIREMENTS_CHANNEL or "strict").strip().lower()
        if channel not in {"strict", "legacy"}:
            logger.warning("JD_PARSE_REQUIREMENTS_CHANNEL 未知值 %r,按 strict 执行", channel)
            channel = "strict"
        if channel == "legacy":
            return await self._parse_legacy(prompt, text)
        return await self._parse_strict(prompt, text)

    # -- strict:json_schema 直连,非法形状重试 1 次→硬失败,永不抢救 ----------

    async def _parse_strict(self, prompt: str, text: str) -> RequirementParseResult:
        t0 = time.perf_counter()
        messages: List[Dict[str, Any]] = [{"role": "user", "content": prompt}]
        kwargs: Dict[str, Any] = {
            "schema": RequirementDraft,
            "name": "requirement_draft",
            "temperature": self._temperature if self._temperature is not None else float(settings.JD_PARSE_TEMPERATURE),
            "max_tokens": self._max_tokens or self.DEFAULT_MAX_TOKENS,
            # Qwen Flash 系默认开思考,结构化输出须关(活体探针:关后 completion_tokens 减半)
            "extra": {
                "enable_thinking": (
                    self._enable_thinking
                    if self._enable_thinking is not None
                    else bool(settings.JD_PARSE_ENABLE_THINKING)
                )
            },
        }
        attempts = 0
        failure: Optional[Exception] = None
        while True:
            try:
                attempts += 1
                draft = await self.llm_client.complete_json(messages, **kwargs)
                fields = normalize_requirements(draft.model_dump(), text)
                return RequirementParseResult(
                    fields=fields,
                    missing=missing_required_fields(fields),
                    channel="strict",
                    attempts=attempts,
                    llm_ms=self._ms(t0),
                )
            except LLMShapeError as exc:
                failure = exc
                if attempts > self.MAX_SHAPE_RETRIES:
                    break
                if exc.raw:
                    messages = messages + [{"role": "assistant", "content": exc.raw}]
                messages = messages + [{"role": "user", "content": self._repair_instruction(exc)}]
            except LLMUnavailable as exc:
                if _is_strict_unsupported(exc):
                    logger.warning("端点拒收 json_schema strict,切降级通道: %s", exc)
                    legacy = await self._parse_legacy(prompt, text)
                    return replace(legacy, degraded=True, attempts=attempts + legacy.attempts)
                failure = exc
                break
            except LLMError as exc:  # LLMTimeout/LLMRateLimited/LLMRefused/其余不可达
                failure = exc
                break
        # 硬失败:空字段进确认环节追问/REST 200+degraded——不 500、不正则抢救
        fields = empty_requirements()
        return RequirementParseResult(
            fields=fields,
            missing=missing_required_fields(fields),
            channel="strict",
            degraded=True,
            error=self._describe(failure),
            attempts=attempts,
            llm_ms=self._ms(t0),
        )

    def _repair_instruction(self, exc: LLMShapeError) -> str:
        lines = [
            f"- {e.get('field') or '<root>'}: {e.get('type')}: {e.get('message')}"
            for e in (exc.errors or [{"field": "<root>", "type": "shape", "message": str(exc)}])
        ]
        return self.REPAIR_INSTRUCTION.format(error_lines="\n".join(lines), keys="、".join(REQUIREMENT_FIELDS))

    # -- legacy:降级通道,自由文本 + 正则兜底(兜底解析唯一活着的地方) --------

    async def _parse_legacy(self, prompt: str, text: str) -> RequirementParseResult:
        t0 = time.perf_counter()
        raw: Optional[str] = None
        error: Optional[str] = None
        try:
            raw = await self.llm_service.generate_response(prompt)
            parsed = safe_json_loads(raw)
            if parsed:
                fields = normalize_requirements(parsed, text)
                return RequirementParseResult(
                    fields=fields,
                    missing=missing_required_fields(fields),
                    channel="legacy",
                    raw=raw,
                    attempts=1,
                    llm_ms=self._ms(t0),
                )
            error = "LLM 输出非 JSON 对象"
        except Exception as exc:
            logger.warning("legacy 通道需求解析失败,使用本地兜底解析: %s", exc)
            error = self._describe(exc)
        fields = fallback_parse(text)
        return RequirementParseResult(
            fields=fields,
            missing=missing_required_fields(fields),
            channel="legacy",
            degraded=True,
            fallback_hit=True,
            raw=raw,
            error=error,
            attempts=1,
            llm_ms=self._ms(t0),
        )

    @staticmethod
    def _ms(t0: float) -> int:
        return int((time.perf_counter() - t0) * 1000)

    @staticmethod
    def _describe(exc: Optional[Exception]) -> Optional[str]:
        if exc is None:
            return None
        return f"{type(exc).__name__}: {exc}"[:300]


# ---------------------------------------------------------------------------
# 默认单例(REST 端点等无宿主场景;链侧经 AgentService 属性注入面)
# ---------------------------------------------------------------------------

_DEFAULT_PARSER: Optional[RequirementParser] = None


def get_default_parser() -> RequirementParser:
    global _DEFAULT_PARSER
    if _DEFAULT_PARSER is None:
        _DEFAULT_PARSER = RequirementParser()
    return _DEFAULT_PARSER


def reset_default_parser() -> None:
    """测试/配置热切用:清缓存(下一次 get_default_parser 重建)。"""
    global _DEFAULT_PARSER
    _DEFAULT_PARSER = None
