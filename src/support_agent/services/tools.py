import ast
import operator
import re
from dataclasses import dataclass


class ToolError(ValueError):
    pass


_OPERATORS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}


def safe_calculate(expression: str) -> float:
    """只计算普通算术表达式，拒绝变量名、函数调用和属性访问。"""
    if len(expression) > 100:
        raise ToolError("表达式过长")

    def evaluate(node: ast.AST) -> float:
        # 只处理白名单中的语法树节点，避免直接执行用户输入的代码。
        if isinstance(node, ast.Expression):
            return evaluate(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, int | float):
            return float(node.value)
        if isinstance(node, ast.BinOp) and type(node.op) in _OPERATORS:
            left, right = evaluate(node.left), evaluate(node.right)
            if isinstance(node.op, ast.Pow) and abs(right) > 10:
                raise ToolError("指数过大")
            return _OPERATORS[type(node.op)](left, right)
        if isinstance(node, ast.UnaryOp) and type(node.op) in _OPERATORS:
            return _OPERATORS[type(node.op)](evaluate(node.operand))
        raise ToolError("表达式包含不允许的内容")

    try:
        result = evaluate(ast.parse(expression, mode="eval"))
    except (SyntaxError, ZeroDivisionError, OverflowError) as exc:
        raise ToolError("无法计算该表达式") from exc
    if abs(result) > 1e100:
        raise ToolError("计算结果过大")
    return result


@dataclass(frozen=True)
class Device:
    """一台逆变器的档案快照。

    真实项目里这份数据来自设备管理系统或监控平台，这里先用内存字典顶替，
    让「模型申请调工具取事实」这条链路在离线环境下也能完整跑通。
    """

    sn: str
    model: str
    rated_power_kw: float
    status: str
    firmware: str
    grid_connected: bool


MOCK_DEVICES = {
    "SN-2024-000123": Device(
        sn="SN-2024-000123",
        model="SUN2000-100KTL-M1",
        rated_power_kw=100.0,
        status="并网发电",
        firmware="V200R023C10SPC200",
        grid_connected=True,
    ),
    "SN-2024-000456": Device(
        sn="SN-2024-000456",
        model="SUN2000-50KTL-M0",
        rated_power_kw=50.0,
        status="待机",
        firmware="V200R023C10SPC200",
        grid_connected=True,
    ),
    "SN-2024-000789": Device(
        sn="SN-2024-000789",
        model="SUN2000-110KTL-M0",
        rated_power_kw=110.0,
        status="故障停机",
        firmware="V200R022C00SPC100",
        grid_connected=False,
    ),
}

# 设备序列号的书写形式，例如 SN-2024-000123。
DEVICE_SN_PATTERN = re.compile(r"\bSN-\d{4}-\d{6}\b")


def find_device_sn(text: str) -> str | None:
    match = DEVICE_SN_PATTERN.search(text.upper())
    return match.group(0) if match else None


# 算术表达式的书写形式：数字左右夹着明确的运算符，中英文写法都认。
# 刻意不把单独的「-」算进来——它与日期（2024-09-16）、型号区间、编号的写法混在一起，
# 误判成算式会让跑题问题也被放行；减法走「减去」这类中文说法即可。
ARITHMETIC_PATTERN = re.compile(r"\d\s*(?:[+*/×÷]|乘以|除以|加上|减去)\s*\d")

_CALC_INTENT = re.compile(
    r"(?:计算|算一下|求值|calc)\s*[:：]?\s*(?=[\d(（+-])|"
    r"\d\s*(?:乘以|除以|加上|减去)\s*\d", re.I
)
_PURE_EXPRESSION = re.compile(r"[\d\s.()+*/%×÷-]+")


def is_calculation_request(text: str) -> bool:
    """A parameter substring is not a request to calculate it."""
    if not ARITHMETIC_PATTERN.search(text):
        return False
    stripped = text.strip().rstrip("=？?。")
    return bool(_CALC_INTENT.search(text) or _PURE_EXPRESSION.fullmatch(stripped))


# 工单创建已下线；保留关键词用于区分工单发起诉求与引用工单背景的排障/知识咨询。
TICKET_KEYWORDS = ("工单", "报修", "派单", "转人工", "投诉")

_TICKET_CONTEXT_REF_RE = re.compile(
    r"工单(?:里|中|上|内|记录|提到|提及|显示|写了|取消|历史|编号|号)|"
    r"(?:查看|核对|结合|参考|对照|上次|之前|原来|历史).{0,8}工单"
)
_TICKET_CREATE_VERB_RE = re.compile(
    r"(?:帮我|给我|我要|需要|请|麻烦|想|准备)?(?:建|创建|新建|提交|发起|开个|开一张|申请|派).{0,6}"
    r"(?:工单|报修|派单)|^(?:创建|建|开)?(?:工单|报修|派单)[！!。？?]?$"
)
_TICKET_ESCALATE_RE = re.compile(
    r"转人工|转接人工|我要投诉|人工投诉|投诉|我要报修|申请报修|需要报修|帮我报修|我要派单|申请派单"
)
_NON_CREATE_QA_RE = re.compile(
    r"如何排查|怎么排查|怎么查|怎么处理|怎么整理|取消后|怎么回事|是什么意思"
)


def is_ticket_creation_request(text: str) -> bool:
    """区分「发起工单/投诉/转人工」与「在排查/知识问题中引用工单背景」。"""
    stripped = text.strip()
    if not any(keyword in stripped for keyword in TICKET_KEYWORDS):
        return False
    if _TICKET_CREATE_VERB_RE.search(stripped):
        return not (_TICKET_CONTEXT_REF_RE.search(stripped) and _NON_CREATE_QA_RE.search(stripped))
    if _TICKET_ESCALATE_RE.search(stripped):
        return not (_NON_CREATE_QA_RE.search(stripped) and "我要" not in stripped)
    if _TICKET_CONTEXT_REF_RE.search(stripped) or _NON_CREATE_QA_RE.search(stripped):
        return False
    return False


def has_structured_anchor(text: str) -> bool:
    """这句话是否带结构化锚点，也就是能不能绕开知识库、单独由工具回答。

    目前只服务于一个用途：语料范围判据的豁免。判据问的是「这个问题属于这份资料吗」，
    而带序列号、算式或工单发起诉求的问法不依赖这份资料，拿同一把尺子量会量错。
    """
    if DEVICE_SN_PATTERN.search(text.upper()):
        return True
    if is_calculation_request(text):
        return True
    return is_ticket_creation_request(text)


def query_device(sn: str) -> Device:
    """按序列号查询设备档案；真实项目中这里应调用监控平台或设备管理接口。"""
    try:
        return MOCK_DEVICES[sn.upper()]
    except KeyError as exc:
        raise ToolError(f"未找到设备 {sn}") from exc
