"""把 Agent Loop 接进 /chat 的协调层。

早期版本的 /chat 走的是 `graph.py` 的规则路由：Python 用关键词判断用户
想干什么，再决定调哪个工具。现在这条路径换成了 Agent Loop——由「模型」提出
工具调用申请，服务端负责校验和执行。

这里有两个容易被混淆的概念，代码结构上是分开的：

- **模型**只提出申请。配置了远程模型就用真模型，没配置就用 `RuleBasedLocalModel`，
  两者实现同一个 `chat_with_tools` 接口，因此 Agent Loop 和测试都不必区分它们。
- **规则**仍然由服务端掌握。提示词注入拦截放在循环之外，因为安全判断不能交给模型。
"""

import re
import time
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from ..config import Settings, get_settings
from ..models import (
    AuditLog,
    Conversation,
    Message,
    MessageImage,
    OamSessionContext,
    UserAccount,
)
from ..observability import start_span, trace_event
from ..schemas import (
    ActionParams,
    AnswerSource,
    ChatResponse,
    ChatStatus,
    Citation,
    Clarification,
    PendingAction,
    VersionConflict,
)
from .admission import WorkBusy, admit
from .agent_loop import (
    LoopResult,
    ToolCallRecord,
    build_support_registry,
    build_tool_registry,
    run_agent_loop,
)
from .business_skills import SKILLS, decide_skill, instructions, issue_state, starts_issue
from .engineering_intents import parse_capacity_calc, plan_engineering
from .evidence import prepare_evidence_context
from .general_questions import app_answer, general_question, must_stay_local, requires_knowledge
from .industry import describe_facets
from .input_routing import is_quiz
from .issue_input import normalize_issue_input, prepare_screenshot_question
from .knowledge_access import require_readable_history
from .llm import LLMError, OpenAICompatibleClient
from .local_model import RuleBasedLocalModel
from .local_summary import summarize_local_retrieval
from .privacy import classify_question, safe_web_query, search_public_web
from .quiz import QuizResponse, answer_question, recognize_image
from .rag import RAGService, SearchHit
from .reranker import score_candidates
from .retrieval_quality import (
    applicability_note,
    identity_adjustment,
    product_models,
    query_variants,
)
from .security import create_confirmation_token, looks_like_prompt_injection
from .telemetry_input import general_checks, platform_issue
from .tools import (
    DEVICE_SN_PATTERN,
    has_structured_anchor,
    is_calculation_request,
    is_ticket_creation_request,
)

INJECTION_ANSWER = "该请求可能试图绕过系统规则，我不能执行。你可以继续咨询公开的业务信息。"
NO_EVIDENCE_ANSWER = "当前知识库没有找到足够可靠的依据，请补充问题信息或转人工确认。"
CONFIRMATION_ANSWER = "创建工单会产生写操作，请确认后再提交。"

# 命中语料范围判据时的话术。这里刻意不拒答：判据是词汇层面的近似，
# 口语化的真问题也会被它拦下（实测 10 条改写问法拦了 7 条），
# 一律回「找不到依据」等于把能答的问题也推走。改成请用户补一句关键信息，
# 追问仍然由服务端给出、模型一次都不调用。
#
# 两种原因分开给话术：措辞对不上（口语化）时补个型号/现象就能对上；
# 外文词一个都不认识时，先讲清「这份资料不覆盖」，再把人引回现场问题。
CLARIFICATION_ANSWERS: dict[str, str] = {
    "missing_terminology": (
        "这个问题我没能定位到对应的资料。换成本领域的说法，或者补一句设备型号、现象就能对上——"
        "型号例如 SUN2000-100KTL-M1、LUNA2000；现象例如报什么故障码、在什么工况下出现、"
        "涉及哪个屏柜或回路。"
    ),
    "unknown_foreign_terms": (
        "你提到的术语不在当前这份光伏资料范围内。如果问的是现场设备，"
        "请补充设备型号（例如 SUN2000-100KTL-M1）或具体现象（故障码、出现时的工况），"
        "我再按对应机型与版本查一次。"
    ),
}
# 追问时一并告诉用户「补什么」，客户端可以直接渲染成提示项。
CLARIFICATION_HINTS = [
    "设备型号（如 SUN2000-100KTL-M1、LUNA2000）",
    "具体现象（故障码 / 出现时的工况 / 涉及的屏柜或回路）",
]
# 单条历史消息最多回填多少字符，避免一次长会话把提示词撑爆。
# 写进审计日志的参数原文长度上限。
PUBLIC_SESSION = "chat_scope_public"
LOCAL_SESSION = "chat_scope_local"


def conversation_context(
    text: str, history: list[dict[str, str]], settings: Settings | None = None
) -> tuple[str, str]:
    """Carry related follow-ups into retrieval; suggestions are never checked facts."""
    settings = settings or get_settings()
    if not history or re.search(r"新问题|换个问题|另一个问题|不说这个", text):
        return text, text
    followup = bool(
        re.search(
            r"这个|那个|它|还是|仍然|已经|已检查|检查了|试了|下一步|然后|接下来|"
            r"为什么不选|为什么选|刚才|上面|前面|这台|继续|检查完|正常|"
            r"恢复了|没恢复|灯亮|灯不亮|测得|测了|^怎么|^如何",
            text,
        )
    ) or (len(text.strip()) <= 35 and not re.search(r"怎么|如何|是什么|怎么办", text))
    if not followup:
        return text, text
    recent = history[-settings.followup_message_limit :]
    facts = [
        normalize_issue_input(m["content"])[: settings.followup_user_chars]
        for m in recent
        if m["role"] == "user"
    ]
    reference = [
        m["content"][: settings.followup_assistant_chars]
        for m in recent
        if m["role"] == "assistant"
    ]
    retrieval = "\n".join(facts + [text])[-settings.followup_query_chars :]
    question = (
        "同一对话的连续追问。结合已反馈结果回答当前问题，避免重复已做且无效的检查。\n"
        "此前用户描述与反馈（仅用户明确确认的结果视为事实）：\n"
        + "\n".join(facts)
        + "\n此前助手回答（仅供理解追问，不是已执行操作或可靠资料）：\n"
        + "\n".join(reference)
        + "\n当前问题：\n"
        + text
    )
    if state := issue_state(text, history, settings):
        question = state + "\n\n" + question
    return retrieval, question


# 这几个工具返回的是结构化事实；用它们答出来的结果，和「模型凭上下文自己说的」
# 必须分开标注，否则评测无法区分「工具选对了」和「模型自由发挥」。
BUSINESS_TOOLS = ("query_device", "calculator")
AUDIT_TOOLS = {*BUSINESS_TOOLS, "search_knowledge_base", "modbus_parse", "register_decode"}


def _used_business_tool(result: LoopResult) -> bool:
    """判断这一轮是否真的拿到了结构化工具结果（失败或待确认的调用不算）。"""
    return any(record.ok and record.name in BUSINESS_TOOLS for record in result.tool_calls)


# 服务端注册的可确认写操作白名单；工单创建已下线，未注册动作一律拒绝。
CONFIRMABLE_ACTIONS: dict[str, dict[str, Any]] = {}


def _local_tool_request(text: str) -> bool:
    """仅让明确的计算、发起工单或设备状态查询走本地工具流程。"""
    if is_calculation_request(text) or is_ticket_creation_request(text):
        return True
    return bool(
        DEVICE_SN_PATTERN.search(text.upper())
        and any(word in text for word in ("运行状态", "设备状态", "现在什么状态"))
    )


def _dedupe_hits(hits: list[SearchHit], top_k: int) -> list[SearchHit]:
    """同一个片段可能被多轮检索命中，按片段去重并按相关度取前若干条。"""
    unique: dict[str, SearchHit] = {}
    for hit in hits:
        previous = unique.get(hit.chunk.id)
        if previous is None or hit.score > previous.score:
            unique[hit.chunk.id] = hit
    ranked = sorted(unique.values(), key=lambda item: item.score, reverse=True)
    contents, result = set(), []
    for hit in ranked:
        content = re.sub(r"\s+", "", hit.chunk.content)
        if content in contents:
            continue
        contents.add(content)
        result.append(hit)
        if len(result) == top_k:
            break
    return result


@dataclass
class TurnOutcome:
    """一轮对话算出来的终态，不带任何持久化副作用。

    线上 `/chat` 和离线评测共用这一份判定：评测直接调 `SupportAgent.run_turn`
    拿终态，而不是在评测脚本里再抄一遍分支。抄一遍的代价是两边会各自漂移，
    最后「评测通过」和「线上行为正确」说的不是一回事。
    """

    status: ChatStatus
    answer: str
    answer_source: AnswerSource
    citations: list[Citation] = field(default_factory=list)
    retryable: bool = False
    # 本次实际检索到的片段（已按语料、阈值、去重、top_k 处理），评测的检索层直接用它。
    hits: list[SearchHit] = field(default_factory=list)
    # 依据跨了多个资料版本时并列返回，客户端据此提示用户按现场版本确认。
    conflicts: list[VersionConflict] = field(default_factory=list)
    # 循环轨迹；被安全拦截时不存在，所以是 None 而不是空结果。
    loop: LoopResult | None = None
    # 待确认时带出被拦下的那次写操作，令牌由调用方（需要会话信息）去签。
    confirmation_record: ToolCallRecord | None = None
    # 需要补充信息时带出原因与建议补充的内容，由调用方透传给客户端。
    clarification: Clarification | None = None
    blocked: bool = False
    privacy_scope: str | None = None
    next_action: str | None = None
    action_params: ActionParams | None = None
    skill_id: str | None = None


def point_table_direction(text: str) -> Literal["south", "north"] | None:
    """从用户输入提取唯一确定的点表方向；未指定或同时出现南北向则返回 None。"""
    has_north = "北向" in text
    has_south = "南向" in text
    if has_north and not has_south:
        return "north"
    if has_south and not has_north:
        return "south"
    return None


_PV_DOMAIN_RE = re.compile(
    r"光伏|逆变器|数采|采集器|iCleanLogger|SmartLogger|电表|电网|电站|并网|台区|"
    r"主站|调度|发电量|日电量|总电量|有功|无功|点表|寄存器|Modbus|104|IEC\s*104|"
    r"遥测|遥信|遥控|遥调|IOA|AGC|AVC|群调|算法|XN\.yaml|sgcc|品质位|"
    r"通道|tls|ssl|国密|tongsuo|报文|日志|通讯|通信|告警|故障|"
    r"国密棒|采集棒|MThings|SSCOM|02-DEVICE|15-TABLE|01-INFO|AT\+QIOPEN|"
    r"AA08-DOMAIN|Debug05|HC32F467|J-Link",
    re.IGNORECASE,
)
_REALTIME_TRIVIA_RE = re.compile(r"场均|比分|赛季|nba|今天天气|股价", re.IGNORECASE)


def _low_evidence_fallback(
    text: str, hits: list[SearchHit], default_answer: str | None = None
) -> str:
    weak_hits = [hit for hit in hits if hit.score >= 0.15][:2]
    if not weak_hits and re.search(r"保修|质保|保固", text):
        return default_answer or NO_EVIDENCE_ANSWER
    if not _PV_DOMAIN_RE.search(text):
        if default_answer is not None:
            return default_answer
        return (
            "资料不足以确定答案；公开检索未配置、无安全搜索词或未找到可核对的结果。"
            + (
                "请补充最后采集时间、设备本机读数、采集器在线状态和通信方式；"
                "需要该厂家型号的协议或经核实的处理记录。"
                if any(term in text for term in ("不刷新", "不更新", "没数据", "无数据"))
                else ""
            )
        )

    lines = [
        "⚠️ **提示：本地知识库暂未命中完整确切的专项答案**，"
        "以下仅整理弱关联资料片段与通用排查方向供参考，"
        "**不一定完全适用于当前型号、固件或现场调度版本，请结合现场实际核实**："
    ]
    if weak_hits:
        lines.append("")
        lines.append("### 弱关联资料线索（分值未达确切门槛，仅供参考）")
        for hit in weak_hits:
            excerpt = " ".join(hit.chunk.content.split())[:160]
            lines.append(
                f"- `{hit.document.filename}`（相关度 `{hit.score:.2f}`）：{excerpt}…"
            )

    hints: list[str] = []
    lower = text.lower()
    if any(k in lower for k in ("tls", "ssl", "handshake", "国密", "tongsuo", "通道", "2404")):
        hints.append(
            "**通道与国密握手**：核对主从通道 IP/端口、证书/私钥与加密套件设置，"
            "确认对端调度前置机白名单已放行后再测握手与 104 激活帧。"
        )
    if any(k in lower for k in ("品质位", "置0", "置 0", "跳", "104", "报文", "日志")):
        hints.append(
            "**品质位与数据跳变**：优先检查数采运行日志（`[IEC104]`/`[ALM]`）与南向"
            "串口收发状态；若串口超时或点号映射/倍率错位，数据可能周期置 0 或打上无效品质位。"
        )
    if any(k in lower for k in ("agc", "avc", "群调", "遥调", "遥控", "算法", "xn", "没动")):
        hints.append(
            "**群调与遥调控制**：核对 `AlgoCtrlEnable`、算法版本与配置文件对应关系，"
            "确认单机控制绑定的是可写遥调点（`Type=7`）而非只读遥测，修改算法后需重启生效。"
        )
    if any(k in lower for k in ("点表", "搜", "添加", "型号", "倍率", "单位", "定义缺失")):
        hints.append(
            "**选点与型号核对**：区分全站内置点（`255` 设备）与单台逆变器设备点；"
            "同一信号可能因单位（kW/MW、V/kV）和版本命名不同而需按语义别名与增益核对。"
        )
    if not hints or any(
        k in text for k in ("不刷新", "不更新", "没数据", "无数据", "通信", "通讯")
    ):
        hints.append(
            "**通用只读核查**：对比同一时刻设备本机读数、采集器侧读取值与主站侧显示值，"
            "排查串口参数（波特率/校验位/从站地址）、最近采集时间及点表映射。"
        )

    lines.append("")
    lines.append("### 宽泛核查方向（仅供参考，不作为定论）")
    for idx, item in enumerate(hints[:3], 1):
        lines.append(f"{idx}. {item}")
    lines.append("")
    lines.append("如能补充**设备型号、固件版本、完整报错日志或相关截图**，可进一步精准定位。")
    return "\n".join(lines)


class SupportAgent:
    """协调会话、Agent Loop、工具、RAG、模型调用和消息持久化。"""

    def __init__(
        self, db: AsyncSession, settings: Settings, model: object | None = None,
        *, reader: UserAccount | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.reader = reader
        self.demo_device = (
            not settings.knowledge_access_enabled and settings.app_env != "production"
        )
        self.rag = RAGService(db, settings=settings, reader=reader)
        self.llm = OpenAICompatibleClient(settings)
        self.local_llm = OpenAICompatibleClient(settings, local=True)
        # 隐私分流启用后，旧 Agent Loop 默认用本地模型处理结构化工具请求；
        # 仅当显式启用 remote_agent_loop_enabled 且未受严格本地审批约束时，才由远程模型驱动 Agent Loop。
        use_remote_loop = (
            settings.remote_agent_loop_enabled
            and self.llm.enabled
            and not self.local_llm.enabled
            and not settings.auto_public_chat
            and settings.approved_remote_payloads is None
        )
        self.model = model or (
            RuleBasedLocalModel()
            if (settings.privacy_routing_enabled and not use_remote_loop)
            else (self.llm if settings.llm_enabled else RuleBasedLocalModel())
        )

    async def _general_turn(
        self, question: str, history: list[dict[str, str]], *, allow_approved_remote: bool = False,
        public_candidate: bool = False,
    ) -> TurnOutcome:
        if not question:
            return TurnOutcome("needs_clarification", "请在「通用：」后输入你的问题。", "general")
        if public_candidate and not must_stay_local(question):
            with start_span("smartpv.privacy.classify") as span:
                public = await self.local_llm.classify_public(question)
                if span is not None:
                    span.set_attribute("privacy.scope", "public" if public else "private")
            if public:
                trace_event("privacy_decision", source="general", scope="public")
                try:
                    answer = await self.llm.answer_general(question, routed_public=True)
                except LLMError as exc:
                    trace_event(
                        "model_fallback", source="deepseek", target="local", reason=exc.category,
                    )
                else:
                    return TurnOutcome("completed", answer, "general_remote")
        models = [self.local_llm]
        if allow_approved_remote and self.settings.approved_remote_payloads is not None:
            models.append(self.llm)
        elif (
            allow_approved_remote
            and self.settings.approved_remote_payloads is None
            and not self.settings.auto_public_chat
            and not self.local_llm.enabled
            and self.llm.enabled
            and not must_stay_local(question)
        ):
            models.append(self.llm)
        for model in models:
            if model.enabled:
                if model.local:
                    trace_event("privacy_decision", source="general", scope="private")
                try:
                    answer = await model.answer_general(question, history if model.local else None)
                except LLMError as exc:
                    if exc.category != "unapproved_payload":
                        return TurnOutcome(
                            "degraded",
                            str(exc) if exc.category in {"budget", "input_limit"}
                            else "通用问答模型暂时无法回答，请稍后重试。",
                            "general",
                            retryable=exc.retryable,
                        )
                else:
                    return TurnOutcome(
                        "completed", answer, "general" if model.local else "general_remote"
                    )
        return TurnOutcome(
            "degraded", "当前实例未启用可用于这条通用问题的生成模型。"
            "我可以回答应用功能和模型配置、做简单计算，并根据光伏资料协助排查。", "general",
        )

    async def _privacy_knowledge_turn(
        self,
        text: str,
        question: str | None = None,
        *,
        skill_id: str | None = None,
        history: list[dict[str, str]] | None = None,
        current_question: str | None = None,
    ) -> TurnOutcome:
        """模型调用前确定资料边界；公开调用绝不带历史或内部片段。"""
        question = question or text
        with start_span("smartpv.privacy.classify") as span:
            decision = await classify_question(text, self.rag, self.settings)
            if span is not None:
                span.set_attribute("privacy.scope", decision.scope)
        trace_event("privacy_decision", source="knowledge", scope=decision.scope)
        if decision.scope == "public":
            hits = self.evidence_hits(decision.public_hits, self.settings)
            contexts = self.evidence_contexts(question, hits, self.settings)
            answer = summarize_local_retrieval(text, hits)
            model = self.llm if self.settings.llm_enabled else self.local_llm
            if model.enabled:
                try:
                    answer = await model.answer(question, contexts, skill_id=skill_id)
                except LLMError:
                    if model is self.llm and self.settings.approved_remote_payloads is not None:
                        if self.local_llm.enabled:
                            try:
                                answer = await self.local_llm.answer(
                                    question, contexts, skill_id=skill_id
                                )
                            except LLMError:
                                pass
            return TurnOutcome(
                status="completed",
                answer=answer,
                answer_source="knowledge",
                citations=self.rag.citations(hits, self.settings),
                hits=hits,
                conflicts=self.rag.detect_conflicts(hits, self.settings),
                privacy_scope="public",
                skill_id=skill_id,
            )

        # 启用外发审批时，内部问题使用本地模型或检索摘要。
        private_model = (
            self.local_llm
            if self.settings.auto_public_chat or self.settings.approved_remote_payloads is not None
            else self.llm
        )
        if self.settings.agentic_rag_enabled:
            private_model = self.local_llm
        hits = await self.retrieve_with_rewrite(text)
        if hits and hits[0].score >= self.settings.grounded_answer_min_score:
            hits = self.evidence_hits(hits, self.settings)
            answer = summarize_local_retrieval(text, hits)
            if private_model.enabled:
                try:
                    prompt_question = (
                        current_question if (history and current_question) else question
                    )
                    kwargs: dict[str, Any] = {"skill_id": skill_id}
                    if history:
                        kwargs["history"] = history
                    answer = await private_model.answer(
                        prompt_question,
                        self.evidence_contexts(question, hits, self.settings),
                        **kwargs,
                    )
                except LLMError as exc:
                    trace_event(
                        "model_fallback", source="local" if private_model.local else "remote",
                        target="retrieval", reason=exc.category,
                    )
            return TurnOutcome(
                status="completed",
                answer=answer,
                answer_source="knowledge",
                citations=self.rag.citations(hits, self.settings),
                hits=hits,
                conflicts=self.rag.detect_conflicts(hits, self.settings),
                privacy_scope="private",
                skill_id=skill_id,
            )

        if platform_issue(question):
            hits = self.evidence_hits(hits, self.settings)
            answer = general_checks()
            status = "completed"
            if private_model.enabled:
                try:
                    prompt_question = (
                        current_question if (history and current_question) else question
                    )
                    kwargs_pf: dict[str, Any] = {"skill_id": skill_id}
                    if history:
                        kwargs_pf["history"] = history
                    answer = await private_model.answer(
                        prompt_question,
                        self.evidence_contexts(question, hits, self.settings),
                        **kwargs_pf,
                    )
                except LLMError:
                    status = "degraded"
            return TurnOutcome(
                status=status,
                answer=answer,
                answer_source="knowledge" if hits else "model",
                citations=self.rag.citations(hits, self.settings),
                hits=hits,
                privacy_scope="private",
                skill_id=skill_id,
            )

        safe_query = safe_web_query(text)
        results = []
        if (
            safe_query and not self.settings.auto_public_chat
            and self.settings.approved_remote_payloads is None
        ):
            try:
                results = await search_public_web(safe_query, self.settings)
            except (ValueError, OSError):
                results = []
            except Exception:
                # 搜索服务故障只能降级，不能改用远程模型传原问题。
                results = []
        if results and self.llm.enabled:
            public_contexts = [
                f"公开网页：{item['title']}\n{item['description']}\n{item['url']}"
                for item in results
            ]
            try:
                answer = await self.llm.answer(text, public_contexts, skill_id=skill_id)
                answer += "\n\n公开检索来源：\n" + "\n".join(
                    f"- {item['title']}：{item['url']}" for item in results[:3]
                )
                return TurnOutcome(
                    status="completed",
                    answer=answer,
                    answer_source="knowledge",
                    privacy_scope="private",
                    skill_id=skill_id,
                )
            except LLMError:
                pass
        return TurnOutcome(
            status="failed",
            answer=_low_evidence_fallback(text, hits),
            answer_source="policy",
            privacy_scope="private",
            skill_id=skill_id,
        )

    async def _conversation(self, session_id: str | None, user_id: str) -> Conversation:
        """读取已有会话或创建新会话，同时检查会话归属。"""
        conversation = (
            await self.db.get(
                Conversation, session_id, with_for_update=self.settings.auto_public_chat
            )
            if session_id else None
        )
        if conversation and conversation.user_id != user_id:
            raise PermissionError("无权访问该会话")
        if session_id and not conversation:
            raise LookupError("会话不存在")
        if session_id:
            await require_readable_history(
                self.db, self.settings.knowledge_access_enabled, self.reader, session_id,
            )
        if not conversation:
            conversation = Conversation(user_id=user_id)
            self.db.add(conversation)
            await self.db.flush()
        return conversation

    async def _public_candidate(self, session_id: str, message_id: str) -> bool:
        scope = await self.db.scalar(
            select(AuditLog.action).where(
                AuditLog.resource == session_id,
                AuditLog.action.in_((PUBLIC_SESSION, LOCAL_SESSION)),
            ).order_by((AuditLog.action == LOCAL_SESSION).desc()).limit(1)
        )
        if scope is not None:
            return scope == PUBLIC_SESSION
        previous_message = await self.db.scalar(
            select(Message.id).where(Message.session_id == session_id, Message.id != message_id)
            .limit(1)
        )
        return previous_message is None

    async def _save_message(
        self, session_id: str, role: str, content: str, citations: list[dict] | None = None
    ) -> Message:
        message = Message(
            session_id=session_id, role=role, content=content, citations=citations or []
        )
        self.db.add(message)
        await self.db.flush()
        return message

    async def _history(self, session_id: str) -> list[dict[str, str]]:
        """读取本会话此前的消息，按时间正序返回给模型当前轮。"""
        if self.settings.chat_history_limit == 0:
            return []
        rows = (
            await self.db.scalars(
                select(Message)
                .where(Message.session_id == session_id)
                .order_by(Message.created_at.desc(), Message.id.desc())
                .limit(self.settings.chat_history_limit)
            )
        ).all()
        first_user = await self.db.scalar(
            select(Message)
            .where(Message.session_id == session_id, Message.role == "user")
            .order_by(Message.created_at, Message.id)
            .limit(1)
        )
        topic_anchor = await self.db.scalar(
            select(Message)
            .where(
                Message.session_id == session_id,
                Message.role == "user",
                or_(
                    Message.content.like("%另一个问题%"),
                    Message.content.like("%换个问题%"),
                    Message.content.like("%新问题%"),
                    Message.content.like("%不说这个%"),
                ),
            )
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(1)
        )
        topic_log = await self.db.scalar(
            select(AuditLog)
            .where(AuditLog.resource == session_id, AuditLog.action == "issue_topic_started")
            .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
            .limit(1)
        )
        if topic_log and topic_log.detail.get("root_message_id"):
            root_message = await self.db.get(Message, topic_log.detail["root_message_id"])
            if (
                root_message
                and root_message.session_id == session_id
                and (not topic_anchor or root_message.created_at > topic_anchor.created_at)
            ):
                topic_anchor = root_message
        first_user = topic_anchor or first_user
        if topic_anchor:
            rows = [
                m
                for m in rows
                if (m.created_at, m.id) >= (topic_anchor.created_at, topic_anchor.id)
            ]
        if first_user and all(item.id != first_user.id for item in rows):
            rows.append(first_user)
        return [
            {"role": item.role, "content": item.content[: self.settings.history_message_chars]}
            for item in reversed(rows)
        ]

    async def retrieve(self, query: str) -> list[SearchHit]:
        """按线上同一套参数检索：限定语料、按阈值过滤、去重后取 top_k。

        评测的检索层也走这里，因此它评的是线上真实用的那一次检索，
        而不是「另写一个不带 corpus_id 的 search」。
        """
        started = time.monotonic()
        hits = []
        for variant in query_variants(query):
            with start_span("smartpv.rag.retrieve") as span:
                candidates = await self.rag.search(
                    variant,
                    max(
                        self.settings.retrieval_candidate_min,
                        self.settings.retrieval_top_k
                        * self.settings.retrieval_candidate_multiplier,
                        self.settings.reranker_candidate_k
                        if self.settings.reranker_backend == "onnx" else 0,
                    ),
                    corpus_id=self.settings.retrieval_corpus_id,
                    min_score=self.settings.retrieval_min_score,
                )
                if span is not None:
                    span.set_attribute("rag.hits", len(candidates))
            # Canonical queries recover terminology, but original identities still govern rank.
            hits.extend(
                SearchHit(
                    h.chunk,
                    h.document,
                    h.score
                    + (
                        identity_adjustment(query, h.chunk.content, self.settings)
                        - identity_adjustment(variant, h.chunk.content, self.settings)
                    ),
                )
                for h in candidates
            )
        selected = await self._rank_candidates(query, hits)
        trace_event(
            "knowledge_retrieval", hits=len(selected),
            elapsed_ms=round((time.monotonic() - started) * 1000, 2),
        )
        return selected

    async def _rank_candidates(self, query: str, hits: list[SearchHit]) -> list[SearchHit]:
        settings = self.settings
        if settings.reranker_backend == "none":
            return _dedupe_hits(hits, settings.retrieval_top_k)
        candidate_limit = max(settings.reranker_candidate_k, settings.retrieval_top_k)
        candidates = _dedupe_hits(hits, candidate_limit)
        head = candidates[:settings.reranker_candidate_k]
        scores = await score_candidates(settings, query, [hit.chunk.content for hit in head])
        if scores is None:
            return candidates[:settings.retrieval_top_k]
        weight = settings.reranker_weight
        ranked = [
            SearchHit(hit.chunk, hit.document, (1 - weight) * hit.score + weight * score)
            for hit, score in zip(head, scores, strict=True)
        ]
        return _dedupe_hits(ranked + candidates[len(head):], settings.retrieval_top_k)

    async def retrieve_with_rewrite(self, query: str) -> list[SearchHit]:
        hits = await self.retrieve(query)
        settings = self.settings
        if not settings.agentic_rag_enabled or not settings.agentic_max_rewrites:
            return hits
        if (hits and hits[0].score >= settings.agentic_rewrite_trigger_score
                and not self.rag.detect_conflicts(hits, settings)):
            return hits
        if not _PV_DOMAIN_RE.search(query) or looks_like_prompt_injection(query):
            return hits
        alternatives = query_variants(query)[1:]
        if self.local_llm.enabled:
            try:
                proposed = await self.local_llm.rewrite_query(query)
                original_models = set(product_models(query))
                original_numbers = set(re.findall(r"\d+", query))
                alternatives = [
                    term for term in proposed
                    if set(product_models(term)) <= original_models
                    and set(re.findall(r"\d+", term)) <= original_numbers
                ] or alternatives
            except LLMError as exc:
                trace_event("rewrite_fallback", error_kind=exc.category)
        if not alternatives:
            return hits
        trace_event("retrieval_rewrite")
        expanded = list(hits)
        for variant in alternatives[:2]:
            if variant != query and not looks_like_prompt_injection(variant):
                expanded.extend(await self.retrieve(f"{query}\n{variant}"))
        return _dedupe_hits(expanded, settings.retrieval_top_k)

    @staticmethod
    def evidence_hits(hits: list[SearchHit], settings: Settings | None = None) -> list[SearchHit]:
        """Select bounded evidence from different sources instead of blindly taking two."""
        if not hits:
            return []
        settings = settings or get_settings()
        candidates = [
            h
            for h in hits
            if h.score
            >= max(settings.evidence_min_score, hits[0].score * settings.evidence_score_ratio)
        ]
        selected, counts = [], {}
        for hit in candidates:
            key = hit.document.id
            if counts.get(key, 0) >= settings.evidence_per_document:
                continue
            selected.append(hit)
            counts[key] = counts.get(key, 0) + 1
            if len(selected) == settings.evidence_top_k:
                break
        return selected

    @staticmethod
    def evidence_contexts(
        question: str, hits: list[SearchHit], settings: Settings | None = None
    ) -> list[str]:
        settings = settings or get_settings()
        contexts, remaining = [], settings.evidence_total_chars
        for hit in hits:
            prefix = applicability_note(question, hit.chunk.content)
            if remaining <= len(prefix):
                break
            # Source names are already visible to the authorized user through citations.
            context = prefix + prepare_evidence_context(
                hit.chunk.content, min(settings.evidence_snippet_chars, remaining - len(prefix))
            )
            if len(context) > remaining:
                break
            contexts.append(context)
            remaining -= len(context)
        return contexts

    def _knowledge_searcher(self, sink: list[SearchHit]):
        """构造知识库检索工具的执行函数，同时把命中收集起来用于生成引用。

        返回给模型的每条依据都带一行行业标签（版本 / 场景 / 协议 / 机型）。
        模型必须知道「这条出自哪一版、哪个机型」，否则它面对两份说法不同的资料时
        只能把它们揉成一个答案——而现场最怕的正是这个。标签抽不到就不写，
        不拿「可能是」去凑。
        """

        async def search(query: str) -> str:
            if isinstance(self.model, RuleBasedLocalModel):
                hits = await self.retrieve_with_rewrite(query)
            else:
                hits = await self.retrieve(query)
            if not hits:
                return "知识库中没有找到相关依据。请如实告知用户无法回答，不要编造内容。"
            contexts = self.evidence_contexts(query, hits, self.settings)
            sink.extend(hits[: len(contexts)])
            blocks: list[str] = []
            for index, (hit, context) in enumerate(zip(hits, contexts, strict=False)):
                facets = describe_facets(hit.chunk.chunk_metadata or {})
                label = f"（依据：{facets}）" if facets else ""
                blocks.append(f"[资料{index + 1}]{label} {context}")
            return "\n\n".join(blocks)

        return search

    def _confirmation(
        self, outcome: TurnOutcome, session_id: str, user_id: str, text: str
    ) -> PendingAction | None:
        """只为服务端白名单内注册的写操作签发确认请求；未注册动作一律拒绝。"""
        record = outcome.confirmation_record
        if record is None or record.name not in CONFIRMABLE_ACTIONS:
            return None
        spec = CONFIRMABLE_ACTIONS[record.name]
        arguments = record.parsed or {}
        token = create_confirmation_token(
            {
                "action": record.name,
                "session_id": session_id,
                "user_id": user_id,
                **spec["payload"](arguments, text),
            },
            self.settings.confirmation_secret,
        )
        return PendingAction(
            action=record.name,
            confirmation_token=token,
            summary=spec["summarize"](arguments, text),
        )

    def _audit_tool_calls(
        self,
        user_id: str,
        session_id: str,
        result: LoopResult,
        *,
        message_id: str | None = None,
    ) -> None:
        """把工具轨迹写进审计日志；消息表只保留对用户可见的对话内容。"""
        if not result.tool_calls:
            return
        detail: dict[str, object] = {
            "rounds": result.rounds,
            "stopped_reason": result.stopped_reason,
            "tools": [
                {
                    "name": record.name if record.name in AUDIT_TOOLS else "unknown",
                    "ok": record.ok,
                    "error_kind": record.error_kind,
                }
                for record in result.tool_calls
            ],
        }
        if message_id:
            detail["message_id"] = message_id
        self.db.add(
            AuditLog(
                actor=user_id,
                action="agent_loop_tool_calls",
                resource=session_id,
                detail=detail,
            )
        )

    async def run_turn(
        self, text: str, history: list[dict[str, str]], *, public_candidate: bool = False
    ) -> TurnOutcome:
        """跑一轮完整链路并判定终态，**不写数据库**。

        出口有六种状态（见 `schemas.ChatStatus`）。状态一律由服务端判定：
        模型只负责提出工具申请和写一段话，它无权声明这一轮「正常完成」还是「被拦截」。
        下面这段分支的顺序就是状态优先级——同一轮里既被拦过、又检索为空时，
        以更靠前的那一个为准，不会出现「令牌给了但回答是拒答」这种自相矛盾的结果。
        """
        if looks_like_prompt_injection(text):
            # 安全判断不能交给模型：即使模型被说服，这里也必须先拦下来。
            # 这一支连模型都不调用，所以 loop 保持为 None。
            return TurnOutcome(
                status="blocked",
                answer=INJECTION_ANSWER,
                answer_source="policy",
                blocked=True,
            )

        if answer := app_answer(text, self.settings):
            return TurnOutcome("completed", answer, "app")
        if (question := general_question(text)) is not None:
            return await self._general_turn(
                question, history, allow_approved_remote=True, public_candidate=public_candidate,
            )

        plan = plan_engineering(text, history)
        if plan:
            if plan.error:
                return TurnOutcome(
                    status="needs_clarification",
                    answer=plan.error,
                    answer_source="policy",
                    next_action=plan.name,
                )
            result = await run_agent_loop(
                RuleBasedLocalModel(),
                text,
                registry=build_tool_registry(demo_device=self.demo_device),
                history=history,
                max_rounds=2,
            )
            success = any(record.ok for record in result.tool_calls)
            answer = result.answer
            if plan.name == "calculator" and success and (cap := parse_capacity_calc(text)):
                rated, unit_label, breakdown, factor, _ = cap
                apparent_unit = "MVA" if unit_label == "MW" else "kVA"
                val = result.tool_calls[0].output
                try:
                    num_str = f"{float(val):g}"
                except (TypeError, ValueError):
                    num_str = str(val)
                if factor is not None:
                    answer = (
                        f"额定总有功功率：{rated:g} {unit_label}（{breakdown}）；"
                        f"按 {factor:g} 倍视在功率计算结果：{num_str} {apparent_unit}。"
                    )
                else:
                    answer = f"额定总有功功率：{num_str} {unit_label}（{breakdown}）。"
            return TurnOutcome(
                status="completed" if success else "needs_clarification",
                answer=answer,
                answer_source="tool" if success else "policy",
                loop=result,
                next_action=plan.name if not success else None,
            )

        skill_decision = decide_skill(text)
        skill = skill_decision.skill if skill_decision is not None else None
        if skill is not None:
            trace_event("business_skill_activated", skill=skill.identifier)
        if skill and skill.identifier == "oam_pack":
            instructions(skill.identifier)
            return TurnOutcome(
                status="completed",
                answer_source="policy",
                privacy_scope="private",
                skill_id=skill.identifier,
                answer=(
                    "数采 E（SmartLogger E）接入与改包咨询：\n\n"
                    "1. **请直接在聊天框上传或发送手头资料**：\n"
                    "   - 目标设备的 `OAM_backup_*.tar.gz` 基础备份包（含证书与通道配置）；\n"
                    "   - 南向设备清单（Excel/CSV、设备截图或文字说明台数/型号/通讯地址/ESN）；\n"
                    "   - 可选：南向厂家点表 `.xlsx` 与北向 104 调度点表 `.xlsx`/`.csv`。\n"
                    "2. **支持的四种交付模式**：\n"
                    "   - **接入咨询**（当前模式）：梳理所需资料、关键规则与待确认项；\n"
                    "   - **点表 ZIP**：无目标底包或只需点位移植时，"
                    "附带设备与点表并说明「导出点表 ZIP」；\n"
                    "   - **OAM 正式还原包**：确认目标底包归属且全部关键点位零缺项后"
                    "输出可还原 `.tar.gz`；\n"
                    "   - **OAM 联调包**：若存在非控制类未匹配点，"
                    "在确认跳过清单后生成带「联调」标记的 `.tar.gz`。\n"
                    "3. **下一步**：请将上述文件或设备信息直接发送到当前对话即可开始核对或出包。"
                ),
            )
        if skill and skill.identifier == "point_table":
            # Load the packaged workflow, then dispatch the existing authenticated editor.
            instructions(skill.identifier)
            direction_code = point_table_direction(text)
            direction = (
                "北向"
                if direction_code == "north"
                else ("南向" if direction_code == "south" else "先选择南向或北向")
            )
            return TurnOutcome(
                status="completed",
                answer_source="policy",
                answer=f"点表制作：{direction}，上传设备协议Word/PDF或Excel点表。\n"
                "我会提取原文点位；缺失项由你补充，再检查地址、数据类型、倍率和字序。\n"
                "确认后生成下载文件，尚未写入现场设备。",
                next_action="point_table",
                action_params=ActionParams(direction=direction_code),
                skill_id=skill.identifier,
            )

        if is_ticket_creation_request(text):
            return TurnOutcome(
                status="completed",
                answer="工单功能已取消，请使用现有企业App处理工单。"
                "这里可以继续协助排查问题和整理服务记录。",
                answer_source="policy",
            )

        if not self.demo_device and DEVICE_SN_PATTERN.search(text) and _local_tool_request(text):
            return TurnOutcome("needs_clarification", "当前未接入实时设备档案。", "policy")

        # History keeps the full input; retrieval and generation use the fault summary.
        question = normalize_issue_input(text)
        text = normalize_issue_input(text, include_fields=False)

        use_remote_loop = (
            self.settings.remote_agent_loop_enabled
            and self.llm.enabled
            and not self.local_llm.enabled
            and not self.settings.auto_public_chat
            and self.settings.approved_remote_payloads is None
        )
        if self.settings.privacy_routing_enabled and not use_remote_loop and not _local_tool_request(text):
            retrieval, contextual_question = conversation_context(question, history, self.settings)
            turn_kwargs: dict[str, Any] = {"skill_id": skill.identifier if skill else None}
            if history:
                turn_kwargs["history"] = history
                turn_kwargs["current_question"] = question
            turn = await self._privacy_knowledge_turn(
                retrieval, contextual_question, **turn_kwargs
            )
            can_remote_general = (
                not self.local_llm.enabled
                and self.llm.enabled
                and self.settings.approved_remote_payloads is None
                and not self.settings.auto_public_chat
                and not must_stay_local(question)
            )
            if (
                turn.status == "failed"
                and (self.local_llm.enabled or can_remote_general)
                and not requires_knowledge(retrieval)
                and not _PV_DOMAIN_RE.search(retrieval)
                and not _REALTIME_TRIVIA_RE.search(question)
            ):
                return await self._general_turn(
                    question, history, allow_approved_remote=can_remote_general,
                    public_candidate=public_candidate,
                )
            return turn

        # 语料范围判定必须前置。实测模型遇到明显跑题的问题（「Python 怎么装环境」）
        # 根本不会去调检索工具，它直接凭「我是光伏助手」拒答——于是下面那句
        # 「检索过但没有依据」的兜底永远等不到，判不判定全看模型心情。
        # 这里自己先判一次，把这条抗幻觉路径变成服务端确定性行为，
        # 顺带省掉一次模型调用。判定逻辑与 `RAGService.search` 共用同一份语料统计。
        #
        # 命中之后不拒答，而是请用户补充设备型号或现象：判据是词汇层面的近似，
        # 口语化的真问题同样会撞上它，一律回「找不到依据」会把答得出的问题也推走。
        #
        # 但带结构化锚点的问题先豁免。判据问的是「这个问题属于这份资料吗」，
        # 而带设备序列号、算式或工单诉求的问法由工具承接、压根不查这份资料，
        # 拿同一把尺子量会量错：实测「SN-2024-000123 这台设备现在什么状态」缺失比例 0.62、
        # 「帮我建个工单」0.67，两条都被判成跑题去追问，设备查询与建工单于是永远走不到。
        if not use_remote_loop and not has_structured_anchor(text):
            scope_reason = await self.rag.corpus_scope_reason(
                text, corpus_id=self.settings.retrieval_corpus_id
            )
            if scope_reason is not None:
                return TurnOutcome(
                    status="needs_clarification",
                    answer=CLARIFICATION_ANSWERS[scope_reason],
                    answer_source="policy",
                    clarification=Clarification(
                        reason=scope_reason, hints=list(CLARIFICATION_HINTS)
                    ),
                )

        retrieved: list[SearchHit] = []
        registry = build_support_registry(
            self._knowledge_searcher(retrieved), demo_device=self.demo_device,
        )
        result = await run_agent_loop(
            self.model,
            question if use_remote_loop else text,
            registry=registry,
            max_rounds=self.settings.agent_max_rounds,
            history=history,
        )
        hits = _dedupe_hits(retrieved, self.settings.retrieval_top_k)
        citations = self.rag.citations(hits, self.settings)
        searched = any(record.name == "search_knowledge_base" for record in result.tool_calls)

        outcome = TurnOutcome(
            status="completed",
            answer=result.answer,
            answer_source="model",
            citations=citations,
            hits=hits,
            # 依据跨版本时并列列出，由用户在客户端按现场版本取舍。
            conflicts=self.rag.detect_conflicts(hits, self.settings),
            loop=result,
        )
        if result.stopped_reason.startswith("llm_error"):
            # 模型不可用：这段话术是服务端写的，能不能重试由模型层的错误分类决定。
            outcome.status = "degraded"
            outcome.answer_source = "fallback"
            outcome.retryable = result.retryable
        elif result.stopped_reason == "needs_confirmation":
            # 写操作没有被执行，只放行服务端白名单内注册动作；未注册动作直接拒绝。
            record = next((item for item in result.tool_calls if item.requires_confirmation), None)
            if record is not None:
                if record.name == "create_ticket":
                    outcome.status = "completed"
                    outcome.answer_source = "policy"
                    outcome.answer = (
                        "工单功能已取消，请使用现有企业App处理工单。"
                        "这里可以继续协助排查问题和整理服务记录。"
                    )
                elif record.name not in CONFIRMABLE_ACTIONS:
                    outcome.status = "failed"
                    outcome.answer_source = "policy"
                    outcome.answer = "该写操作未在服务端开放确认执行，已拒绝本次请求。"
                else:
                    outcome.status = "pending_confirmation"
                    outcome.answer_source = "policy"
                    outcome.answer = CONFIRMATION_ANSWER
                    outcome.confirmation_record = record
        elif searched and not hits:
            # 检索过但没有任何依据时，服务端覆盖模型的话术，避免它凭记忆作答。
            outcome.answer = _low_evidence_fallback(text, hits, default_answer=NO_EVIDENCE_ANSWER)
            outcome.status = "failed"
            outcome.answer_source = "policy"
        elif citations:
            outcome.answer_source = "knowledge"
            if isinstance(self.model, RuleBasedLocalModel):
                outcome.answer = summarize_local_retrieval(text, hits)
                outcome.citations = self.rag.citations(hits[:3], self.settings)
        elif _used_business_tool(result):
            outcome.answer_source = "tool"
        if (
            skill is not None
            and outcome.answer_source in {"knowledge", "model", "policy"}
            and not outcome.blocked
        ):
            outcome.skill_id = skill.identifier
        return outcome

    async def _try_quiz(self, text: str) -> tuple[str, QuizResponse, str | None] | None:
        """消息能解析成「题干 + 选项」就当作刷题请求处理，否则返回 None 走普通对话。

        返回 (聊天回答文本, 刷题结果)；聊天文本是在 explanation 前面加上明确的选项结论。
        """
        if not is_quiz(text):
            return None
        decision = (
            await classify_question(text, self.rag, self.settings)
            if self.settings.privacy_routing_enabled
            else None
        )
        public = decision is not None and decision.scope == "public"
        private_model_only = (
            self.settings.auto_public_chat or self.settings.approved_remote_payloads is not None
        )
        model = (
            self.local_llm
            if private_model_only and not public
            else self.llm
        )
        result = await answer_question(
            self.db,
            text,
            llm_client=model,
            rag=self.rag,
            visibility="public" if public else None,
        )
        if result.selected_options:
            head = f"**结论** 选 {'、'.join(result.selected_options)}。"
        else:
            head = "**结论** 资料里没有足够依据确定选项，以下供你核对："
        return f"{head}\n\n{result.explanation}", result, (decision.scope if decision else None)

    async def save_quiz(
        self,
        text: str,
        quiz: QuizResponse,
        session_id: str | None,
        user_id: str,
        privacy_scope: str | None = None,
    ) -> ChatResponse:
        conversation = await self._conversation(session_id, user_id)
        chosen = "、".join(quiz.selected_options)
        answer = (f"选 {chosen}。" if chosen else "暂无法确定选项。") + "\n\n" + quiz.explanation
        user_message = await self._save_message(conversation.id, "user", text)
        assistant = await self._save_message(
            conversation.id, "assistant", answer, [c.model_dump() for c in quiz.citations]
        )
        self.db.add(
            AuditLog(
                actor=user_id,
                action="quiz_answered",
                resource=conversation.id,
                detail={"status": quiz.status},
            )
        )
        if self.settings.auto_public_chat:
            self.db.add(AuditLog(actor=user_id, action=LOCAL_SESSION, resource=conversation.id))
        await self.db.commit()
        return ChatResponse(
            session_id=conversation.id,
            message_id=assistant.id,
            answer=answer,
            user_message_id=user_message.id,
            status=("completed" if quiz.status == "answered" else "needs_clarification"),
            answer_source="knowledge" if quiz.citations else "policy",
            citations=quiz.citations,
            privacy_scope=privacy_scope,
        )

    async def respond(
        self, text: str, session_id: str | None, user_id: str, *, has_attachments: bool = False
    ) -> ChatResponse:
        """处理一轮用户消息：跑 Agent Loop，并把用户消息和最终回答一起保存。

        判定全部交给 `run_turn`，这里只负责三件带副作用的事：
        建/读会话、写消息、给待确认的写操作签一张令牌。
        """
        # 消息长得像一道题（有题干 + 至少两个选项）时直接走刷题判定，
        # 让手打/粘贴在聊天框的题目也能拿到确定的选项，而不是一段不给结论的话术。
        if session_id:
            await self._conversation(session_id, user_id)
        quiz = await self._try_quiz(text)
        if quiz is not None:
            _, quiz_result, quiz_scope = quiz
            return await self.save_quiz(text, quiz_result, session_id, user_id, quiz_scope)

        conversation = await self._conversation(session_id, user_id)
        if await self.db.get(OamSessionContext, conversation.id) is not None:
            has_attachments = True
        # 历史必须在写入本轮用户消息之前读取，否则本轮问题会在上下文里出现两次。
        history = await self._history(conversation.id)
        new_issue = starts_issue(text, history)
        if new_issue:
            history = []
        elif history and re.search(r"图片|截图|平台显示|电压|电流", text) and "【图片" not in text:
            # Repair older conversations whose first OCR pass discarded telemetry.
            # Only images belonging to user messages in this active topic qualify.
            message_id = await self.db.scalar(
                select(Message.id)
                .join(MessageImage, MessageImage.message_id == Message.id)
                .where(
                    Message.session_id == conversation.id,
                    Message.role == "user",
                    Message.content.in_([m["content"] for m in history if m["role"] == "user"]),
                )
                .order_by(Message.created_at.desc())
                .limit(1)
            )
            if message_id:
                images = (
                    await self.db.scalars(
                        select(MessageImage)
                        .where(MessageImage.message_id == message_id)
                        .order_by(MessageImage.position)
                        .limit(6)
                    )
                ).all()
                recovered = []
                for image in images:
                    try:
                        async with admit("ocr", self.settings.ocr_max_in_flight):
                            raw = await run_in_threadpool(recognize_image, image.data)
                        prepared = prepare_screenshot_question(raw)
                        recovered.append(prepared)
                    except WorkBusy:
                        break
                    except (ValueError, RuntimeError):
                        continue
                if recovered:
                    text += (
                        "\n本会话历史图片重新识别（数值需核对）：\n" + "\n".join(recovered)[:2400]
                    )
        user_message = await self._save_message(conversation.id, "user", text)

        public_candidate = (
            self.settings.public_chat_enabled and not has_attachments
            and not must_stay_local(text)
            and await self._public_candidate(conversation.id, user_message.id)
        )
        outcome = await self.run_turn(text, history, public_candidate=public_candidate)
        trace_event(
            "turn_outcome", status=outcome.status, source=outcome.answer_source,
            privacy_scope=outcome.privacy_scope, citations=len(outcome.citations),
        )
        if self.settings.auto_public_chat:
            keep_public = public_candidate and outcome.answer_source in {"app", "general_remote"}
            self.db.add(AuditLog(
                actor=user_id, action=PUBLIC_SESSION if keep_public else LOCAL_SESSION,
                resource=conversation.id,
            ))
        standalone = outcome.answer_source in {"app", "general", "general_remote"}
        if (
            self.settings.privacy_routing_enabled and outcome.privacy_scope is None
            and not standalone
        ):
            outcome.privacy_scope = "private"

        pending_action: PendingAction | None = None
        if outcome.status == "pending_confirmation":
            pending_action = self._confirmation(outcome, conversation.id, user_id, text)
        if outcome.blocked:
            self.db.add(
                AuditLog(actor=user_id, action="prompt_injection_blocked", resource=conversation.id)
            )
        elif new_issue:
            self.db.add(
                AuditLog(
                    actor=user_id,
                    action="issue_topic_started",
                    resource=conversation.id,
                    detail={"root_message_id": user_message.id},
                )
            )
        assistant_message = await self._save_message(
            conversation.id,
            "assistant",
            outcome.answer,
            [citation.model_dump() for citation in outcome.citations],
        )
        if outcome.loop is not None:
            self._audit_tool_calls(
                user_id,
                conversation.id,
                outcome.loop,
                message_id=assistant_message.id,
            )
        skill = None if standalone or not outcome.skill_id else SKILLS.get(outcome.skill_id)
        if skill:
            outcome.skill_id = skill.identifier
            detail: dict[str, object] = {
                "skill": skill.identifier,
                "version": skill.version,
                "message_id": assistant_message.id,
            }
            if outcome.next_action:
                detail["next_action"] = outcome.next_action
            if outcome.action_params is not None:
                detail["action_params"] = outcome.action_params.model_dump()
            self.db.add(
                AuditLog(
                    actor=user_id,
                    action="business_skill_activated",
                    resource=conversation.id,
                    detail=detail,
                )
            )
        try:
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        return ChatResponse(
            session_id=conversation.id,
            message_id=assistant_message.id,
            user_message_id=user_message.id,
            status=outcome.status,
            answer=outcome.answer,
            answer_source=outcome.answer_source,
            privacy_scope=outcome.privacy_scope,
            citations=outcome.citations,
            pending_action=pending_action,
            clarification=outcome.clarification,
            retryable=outcome.retryable,
            conflicts=outcome.conflicts,
            next_action=outcome.next_action,
            action_params=outcome.action_params,
            skill_id=outcome.skill_id,
        )


async def get_conversation(db: AsyncSession, session_id: str, user_id: str) -> Conversation:
    conversation = await db.scalar(
        select(Conversation).where(Conversation.id == session_id, Conversation.user_id == user_id)
    )
    if not conversation:
        raise LookupError("会话不存在")
    return conversation
