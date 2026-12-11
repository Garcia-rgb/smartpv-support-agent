"""Recognize app questions and clearly general requests before document retrieval."""

import re

from .. import __version__
from ..config import Settings

_MODEL_QUESTION = re.compile(
    r"(?:请问[，,：:\s]*)?(?:(?:你们?|系统|这个助手|当前助手)\s*)?"
    r"(?:现在|当前|目前|底层|默认)?\s*(?:正在|在|所)?"
    r"(?:(?:(?:使用|采用|用|接入)(?:的(?:是)?|了|是)?|是)?\s*"
    r"(?:什么|哪个|哪款|哪种|哪一个)(?:大语言|语言|大)?模型|"
    r"(?:(?:使用|用|接入)的)?模型(?:是什么|是哪个|是哪款|名称是什么))\s*(?:吗|啊|呢)?"
)
_GENERAL_PREFIX = re.compile(r"^通用(?:问题|问答)?\s*[:：]\s*")
_GENERAL_REQUEST = re.compile(
    r"(?:帮我|请|能不能)?(?:讲(?:一个|个)笑话|写(?:一封|个|一段)(?:邮件|短信|通知)|"
    r"翻译(?:一下|下|这段|成|为|[：:])|润色(?:一下|这段|[：:]))|"
    r".{1,18}的?首都是(?:哪(?:里|儿)|什么)(?:[？?])?$"
)
_KNOWLEDGE_REQUEST = re.compile(
    r"光伏|逆变器|采集器|寄存器|点表|设备型号|故障码|告警|固件|厂商协议|"
    r"公司|内部|我司|本部门|客户资料|工单|设备档案|SUN2000|LUNA2000|Modbus",
    re.IGNORECASE,
)
_LOCAL_ONLY = re.compile(
    r"公司|我司|内部|本部门|客户|员工|项目现场|电站|告警|现场日志|日志|截图|"
    r"附件|序列号|身份证|手机号|联系电话|邮箱|住址|工资|工号|合同|报价|"
    r"口令|密码|密钥|令牌|凭据|账号|保密|access[ _-]?token|api[ _-]?key|"
    r"\bsk-[\w-]{8,}|\b\d{7,}\b|[\w.+-]+@[\w.-]+\.[a-z]{2,}|"
    r"\b(?:\d{1,3}\.){3}\d{1,3}\b|"
    r"刚才|上面|前面|接着|继续|改短|改一下|那封|这段|这份|上述|刚发|同一个",
    re.IGNORECASE,
)


def app_answer(text: str, settings: Settings) -> str | None:
    question = text.strip().strip("？?！!。．. ")
    if not question:
        return None
    model_question = _MODEL_QUESTION.fullmatch(question)
    if model_question or question in {"你是 DeepSeek 吗", "你是DeepSeek吗", "模型名称", "当前模型"}:
        paths = []
        if settings.local_llm_enabled:
            paths.append(f"本地生成模型配置为 **{settings.local_llm_model}**。")
        if settings.llm_enabled or settings.public_chat_enabled:
            approval = (
                "，只有获准的内容才会调用"
                if settings.approved_remote_payloads is not None else ""
            )
            paths.append(f"远程生成模型配置为 **{settings.llm_model}**{approval}。")
        if not paths:
            paths.append("当前没有启用生成式大模型，使用本地规则、计算工具和知识库检索来回答。")
        return f"我是 SmartPV 技术支持助手（v{__version__}）。" + "".join(paths)
    if question.lower() in {"你好", "您好", "嗨", "hello", "hi", "在吗"}:
        return "你好，我是 SmartPV 技术支持助手。你可以问我能做什么，也可以直接输入问题。"
    if question in {"谢谢", "谢谢你", "多谢", "感谢", "辛苦了"}:
        return "不客气，有其他问题可以继续问我。"
    if question in {"你是谁", "你能做什么", "你能干什么", "你有什么功能", "怎么用", "你叫什么"}:
        return (
            "我是 SmartPV 技术支持助手，可以查设备资料、协助排障、讲解题目、"
            "识别截图、制作点表和做简单计算。你也可以问我当前使用的模型，"
            "或用「通用：」开头提出写作、翻译等问题。"
        )
    if re.search(
        r"(?:助手|系统|你们).{0,12}(?:怎么控制|如何控制|为什么).{0,18}"
        r"(?:不外发|外发|隐私|只走本地|受限)",
        question,
    ):
        paths = []
        if settings.local_llm_enabled:
            paths.append(f"本地模型 **{settings.local_llm_model}**")
        if settings.llm_enabled or settings.public_chat_enabled:
            paths.append(f"远程模型 **{settings.llm_model}**")
        models_desc = "、".join(paths) if paths else "纯本地规则与检索"
        return (
            "我通过「隐私分流 + 权限隔离」控制公司内部资料不外发：\n"
            "1. **默认内部判定**：涉及现场设备、站名、IP、序列号、日志或内部知识库的问题，"
            "统一判定为 `private`，不走公开闲聊链路。\n"
            "2. **外发约束与本地兜底**：启用 `PRIVACY_ROUTING_ENABLED` 后，"
            "内部资料检索不带会话历史外发；如启用了本地 Qwen 或 `APPROVED_REMOTE_PAYLOADS` 白名单，"
            "内部资料完全不出本机。\n"
            f"3. **当前模型状态**：{models_desc}（未配置本地生成模型时，无命中或受限问题会回退为"
            "本地规则或受限提示）。"
        )
    return None


def general_question(text: str) -> str | None:
    question = text.strip()
    prefix = _GENERAL_PREFIX.match(question)
    if prefix:
        return question[prefix.end():]
    return question if _GENERAL_REQUEST.match(question) else None


def requires_knowledge(text: str) -> bool:
    return bool(_KNOWLEDGE_REQUEST.search(text))


def must_stay_local(text: str) -> bool:
    return bool(_LOCAL_ONLY.search(text))
