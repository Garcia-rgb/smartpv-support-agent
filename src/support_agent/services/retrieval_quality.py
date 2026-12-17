"""Local query planning and evidence ranking; no additional model calls."""

import re
from collections.abc import Mapping

from ..config import Settings, get_settings

MODEL = re.compile(
    r"(?<![A-Z0-9])(?:SUN2000(?:-[A-Z0-9]+)*|GW\d+[A-Z0-9]*(?:-[A-Z0-9]+)*|"
    r"SmartLogger\d*[A-Z]*|DTSU\d+(?:-[A-Z])?|NetEco\d+[A-Z]*)(?![A-Z0-9_-])",
    re.I,
)
BRANDS = {
    "华为": re.compile(r"华为|Huawei|SUN2000|SmartLogger", re.I),
    "固德威": re.compile(r"固德威|GoodWe|\bGW\d+[A-Z0-9-]*", re.I),
    "阳光": re.compile(r"阳光|阳关|Sungrow|\bSG\d+[A-Z0-9-]*", re.I),
    "锦浪": re.compile(r"锦浪|Ginlong|Solis", re.I),
    "古瑞瓦特": re.compile(r"古瑞瓦特|Growatt", re.I),
    "上能": re.compile(r"上能|Sineng", re.I),
    "特变": re.compile(r"特变|TBEA", re.I),
    "科华": re.compile(r"科华|Kehua", re.I),
    "正泰": re.compile(r"正泰|CHINT|CPS", re.I),
}
_SHUCAI_E_DOMAIN_RE = re.compile(
    r"数采|采集器|SmartLogger|北向|南向|点表|104|遥测|遥信|遥控|遥调|MQTT|"
    r"第三方平台|分母|日电量公式|定义缺失|AGC|AVC|XN\.yaml",
    re.I,
)
_HOSTING_PLATFORM_RE = re.compile(r"用能托管|托管平台|区域智慧能源|智慧能源综合服务平台")
PV_CHANNEL = re.compile(r"(?<![A-Z0-9])(?:PV|NB)\d+(?![A-Z0-9])", re.I)
TOPICS = (
    (
        re.compile(r"挂不上|挂载不上|扫描|扫.{0,8}地址|地址.{0,8}[26]"),
        "逆变器 通讯地址设置 RS485",
        ("地址", "扫描", "通信", "通讯"),
    ),
    (
        re.compile(r"不刷新|不更新|旧时间|没有更新|数据.{0,5}不对|电压电流.*横线|断联|离线"),
        "逆变器 通信中断 数据不更新",
        ("数据", "通信", "通讯", "采集", "点表"),
    ),
)


def product_models(text: str) -> list[str]:
    return list(dict.fromkeys(m.group().upper() for m in MODEL.finditer(text)))


def fallback_query(query: str, unit_df: Mapping[str, int]) -> str:
    """Unknown known-family identities must not suppress general fault evidence."""

    def replace(match: re.Match[str]) -> str:
        value = match.group()
        tokens = re.findall(r"[a-z0-9_]+", value.lower())
        if tokens and unit_df.get(tokens[0], 0):
            return value
        brand = (
            "固德威"
            if value.upper().startswith("GW")
            else "华为"
            if (value.upper().startswith(("SUN2000", "SMARTLOGGER")))
            else "逆变器"
        )
        return brand

    return PV_CHANNEL.sub("", MODEL.sub(replace, query))


def query_variants(query: str) -> list[str]:
    variants = [query]
    brands = [name for name, pattern in BRANDS.items() if pattern.search(query)]
    for pattern, canonical, _ in TOPICS:
        if pattern.search(query):
            variants.append(" ".join(brands + [canonical]))
    is_shucai_e = bool(
        _SHUCAI_E_DOMAIN_RE.search(query) and not _HOSTING_PLATFORM_RE.search(query)
    )
    platform_like = bool(
        re.search(r"平台|实时信息|实时数据|组串|电压|电流|数据.*不对|值有问题", query)
    )
    if platform_like and not is_shucai_e:
        if not (
            re.search(r"分母|公式|定义缺失|空的|是0", query)
            and not re.search(r"平台|实时信息|实时数据|托管", query)
        ):
            variants = [
                query,
                "平台 实时数据 设备信息 数据查询 指标关联",
                "平台 数据异常 点表 寄存器 倍率 字序",
            ]
    if re.search(r"遥调|64001|645\d\d|646\d\d|AGC投退|搜不到", query, re.I):
        variants.append("数采 遥调 遥控 内置点 设备数据 64001 64501 64605 255 搜不到")
    if re.search(r"日电量|总电量|首页汇总|NaN|分母|4000|15000", query, re.I):
        variants.append("数采 全站 日发电量 总发电量 电压 分母 合成点 主站 明细 汇总")
    if re.search(r"定义缺失|B相电流|点是空的|很多点", query, re.I):
        variants.append("数采 点表 定义缺失 B相电流 南向 模板 错位")
    if re.search(r"备份包|tar\.gz|整包|离线改|还原", query, re.I):
        variants.append("数采E 离线改包 备份还原 tar.gz 上位机 ETH2 导入 重启")
    return list(dict.fromkeys(variants))[:3]


def identity_adjustment(query: str, content: str, settings: Settings | None = None) -> float:
    settings = settings or get_settings()
    wanted, found = set(product_models(query)), set(product_models(content))
    score = settings.identity_model_match_bonus if wanted & found else 0.0
    is_shucai_e = bool(_SHUCAI_E_DOMAIN_RE.search(query) and not _HOSTING_PLATFORM_RE.search(query))
    if not is_shucai_e and re.search(r"平台|实时信息|实时数据|值有问题|数据.*不对", query):
        if re.search(r"实时数据|设备信息|数据查询|指标关联", content):
            score += settings.identity_platform_bonus
    if is_shucai_e and _HOSTING_PLATFORM_RE.search(content):
        score -= settings.identity_brand_conflict_penalty
    # A different exact model remains visible as a weaker, explicitly limited source.
    if wanted and found and not wanted & found:
        score -= settings.identity_model_conflict_penalty
    qbrands = {name for name, p in BRANDS.items() if p.search(query)}
    cbrands = {name for name, p in BRANDS.items() if p.search(content)}
    if qbrands & cbrands:
        score += settings.identity_brand_match_bonus
    elif qbrands and cbrands:
        score -= settings.identity_brand_conflict_penalty
    for pattern, _, terms in TOPICS:
        if pattern.search(query):
            score += min(
                settings.identity_topic_bonus_cap,
                settings.identity_topic_term_bonus * sum(t in content for t in terms),
            )
    if TOPICS[0][0].search(query) and re.search(r"通[讯信]地址.{0,4}设置", content[:250]):
        score += settings.identity_address_bonus
    if TOPICS[1][0].search(query) and re.search(r"逆变器.{0,8}通[讯信]中断", content):
        score += settings.identity_communication_bonus
    if not re.search(r"AGC|AVC|一次调频", query, re.I) and re.search(
        r"AGC|AVC|一次调频", content[:180], re.I
    ):
        score -= settings.identity_unrelated_control_penalty
    codes = re.findall(r"(?<!\d)\d{4,5}(?!\d)", query)
    if any(re.search(r"(?<!\d)" + code + r"(?!\d)", content) for code in codes):
        score += settings.identity_alarm_code_bonus
    return score


def applicability_note(question: str, content: str) -> str:
    notes: list[str] = []
    qbrands = {name for name, p in BRANDS.items() if p.search(question)}
    cbrands = {name for name, p in BRANDS.items() if p.search(content)}
    if qbrands and cbrands and not (qbrands & cbrands):
        notes.append(
            f"[适用性警告：当前问题涉及{'、'.join(sorted(qbrands))}，本片段属于"
            f"{'、'.join(sorted(cbrands))}，禁止套用其他品牌的菜单路径或专用参数。]"
        )
    wanted, found = set(product_models(question)), set(product_models(content))
    if wanted and not wanted & found:
        notes.append(
            "[适用性：本片段未明确覆盖所问完整型号，只能参考通用核查；"
            "不得认定型号专用参数、寄存器或操作步骤适用。]"
        )
    return ("\n".join(notes) + "\n") if notes else ""
