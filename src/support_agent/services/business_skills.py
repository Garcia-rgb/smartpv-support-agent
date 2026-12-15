"""Trusted, packaged business skills. User documents are never executable skills."""

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .retrieval_quality import product_models

ROOT = Path(__file__).resolve().parents[1] / "business_skills"


@dataclass(frozen=True)
class BusinessSkill:
    identifier: str
    title: str
    version: str = "1.0.0"


@dataclass(frozen=True)
class SkillDecision:
    skill: BusinessSkill
    reason: str


SKILLS = {
    "point_table": BusinessSkill("point_table", "点表制作"),
    "site_troubleshooting": BusinessSkill("site_troubleshooting", "现场排查"),
    "oam_pack": BusinessSkill("oam_pack", "数采E接入与改包"),
}


@lru_cache(maxsize=8)
def instructions(identifier: str) -> str:
    if identifier not in SKILLS:
        raise ValueError("未注册的业务skill")
    text = (ROOT / identifier / "SKILL.md").read_text(encoding="utf-8")
    if len(text) > 6000:
        raise ValueError("业务skill说明超出长度限制")
    return text


_OAM_EXPLICIT = re.compile(
    r"OAM[_\s-]*backup|OAM备份|OAM还原|OAM包|配置包|改包|点表包|点表\s*ZIP|点表移植|联调包",
    re.IGNORECASE,
)
_OAM_PRODUCT = re.compile(r"数采\s*E|SmartLogger\s*E|iCleanLogger", re.IGNORECASE)
_OAM_INTENT = re.compile(
    r"接入|点表|配置|改包|备份|还原|导出|生成|群调|南向|北向|点号|算法|模板|移植|提取|清单|补充"
)
_OAM_BUILD_ACTION_RE = re.compile(
    r"改包|出包|生成.{0,6}包|导出.{0,6}(?:ZIP|包)|点表包|点表\s*ZIP|点表移植|"
    r"联调包|还原包|怎么接入|如何接入|需要.{0,6}(?:资料|文件|材料)|"
    r"准备.{0,6}(?:资料|文件|材料)|提取资料|继续补充",
    re.IGNORECASE,
)
_OAM_TROUBLESHOOT_RE = re.compile(
    r"怎么测|测.{0,4}通|通没通|ssh|报文|握手|tls|日志|品质位|置\s*0|来回跳|"
    r"不对|为空|没数据|无数据|不刷新|断联|离线|告警|故障|报错|排查|怎么看|"
    r"调不动|没动|搜哪个|怎么搜|搜不到|有哪些项|怎么填|哪种点表|为什么|为啥|软件版本|"
    r"什么影响|有何影响|有没有|工具软件|代码|共享内存|shmget|原理|架构|怎么配合|"
    r"什么意思|怎么用|离线改好|tar\.gz整包",
    re.IGNORECASE,
)


def decide_skill(text: str) -> SkillDecision | None:
    """统一的业务技能判定，返回命中技能及原因，不从回答文案推断。"""
    explicit_build = _OAM_BUILD_ACTION_RE.search(text)
    looks_like_oam = _OAM_EXPLICIT.search(text) or (
        _OAM_PRODUCT.search(text) and _OAM_INTENT.search(text)
    )
    if explicit_build and looks_like_oam:
        return SkillDecision(SKILLS["oam_pack"], "explicit_oam_build")
    if looks_like_oam and not _OAM_TROUBLESHOOT_RE.search(text):
        return SkillDecision(SKILLS["oam_pack"], "oam_consult")
    if (
        "点表" in text
        and re.search(r"制作|生成|导出|做.{0,4}点表|上传.*协议", text)
        and not re.search(r"有没有|工具软件|有哪些软件|用什么文件|分别用什么", text)
    ):
        return SkillDecision(SKILLS["point_table"], "point_table_workflow")
    if re.search(
        r"挂不上|挂载不上|不刷新|不更新|数据.{0,5}不对|无直流|没数据|无数据|"
        r"通信中断|通讯中断|离线|断联|告警|故障|异常|已检查|检查了|已反馈|"
        r"握手|tls|品质位|来回跳|置\s*0|调不动|没动|通没通|怎么测.*通道|"
        r"IEC104.*日志|日志.*怎么看",
        text,
        re.IGNORECASE,
    ):
        return SkillDecision(SKILLS["site_troubleshooting"], "site_troubleshooting")
    return None


def select_skill(text: str) -> BusinessSkill | None:
    decision = decide_skill(text)
    return decision.skill if decision is not None else None


def starts_issue(text: str, history: list[dict[str, str]]) -> bool:
    skill = select_skill(text)
    if not skill or skill.identifier != "site_troubleshooting":
        return False
    if not history or re.search(r"新问题|换个问题|另一个问题|不说这个", text):
        return True
    if re.search(r"这个|那个|它|还是|仍然|已经|检查|试了|下一步|接下来|刚才|上面|前面", text):
        return False
    return bool(product_models(text) or re.search(r"怎么|如何|逆变器|数采|采集器|电表", text))


def issue_state(text: str, history: list[dict[str, str]], settings=None) -> str:
    """Build a compact factual ledger from user messages only, never suggestions."""
    if settings is None:
        from ..config import get_settings

        settings = get_settings()
    users = [m["content"] for m in history if m["role"] == "user"] + [text]
    for index in range(len(users) - 1, -1, -1):
        if re.search(r"另一个问题|换个问题|新问题|不说这个", users[index]):
            users = users[index:]
            break
    if len(users) < 2:
        return ""
    models = list(dict.fromkeys(m for value in users for m in product_models(value)))
    observed = [
        value[: settings.state_feedback_chars]
        for value in users
        if re.search(r"检查|已|测得|测了|尝试|试了|灯亮|灯不亮|正常|恢复|无效|还是|仍然", value)
    ]
    lines = [
        "当前问题状态（只记录用户描述，不把助手建议当执行事实）：",
        "最初现象：" + users[0][: settings.followup_user_chars],
    ]
    if models:
        lines.append("用户提及型号：" + "、".join(models))
    if observed:
        lines.append(
            "最近实际反馈（仍须区分用户假设与检查确认）：\n"
            + "\n".join(observed[-settings.state_feedback_limit :])
        )
    lines.append("当前追问：" + text[: settings.followup_user_chars])
    return "\n".join(lines)
