"""Pure-Python SmartLogger E (iCleanLogger) multi-vendor Modbus model compiler and signal resolver.

Compiles any vendor's iCleanLogger Modbus model workbook (*.xlsx: Huawei SUN2000, Sungrow SG*,
Ginlong JDZGL*, GoodWe, etc.) into the exact runtime XML (`backup/point/{n}.xml`) without Java,
and resolves semantic inverter signals dynamically across vendor register maps.
"""

from __future__ import annotations

import hashlib
import io
import posixpath
import re
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

FUNC_TO_TYPE = {
    "遥测": "1",
    "遥信": "2",
    "单点遥信": "2",
    "双点遥信": "3",
    "遥控": "4",
    "单点遥控": "4",
    "双点遥控": "5",
    "遥脉": "6",
    "遥调": "7",
}

DTYPE_TO_CODE = {
    "UINT16": "1",
    "STRING": "2",
    "UINT32": "3",
    "INT16": "4",
    "INT32": "5",
    "FLOAT": "6",
    "FLOAT32": "6",
    "EPOCHTIME": "7",
    "BIT": "8",
}

MAX_MODEL_XLSX_BYTES = 10 * 1024 * 1024
MAX_UNZIPPED_XLSX_BYTES = 40 * 1024 * 1024


def norm_signal(text: object) -> str:
    value = unicodedata.normalize("NFKC", str(text or ""))
    return re.sub(r"\s+", "", value)


def read_xlsx_sheets(raw_bytes: bytes) -> list[tuple[str, list[tuple[int, dict[str, str]]]]]:
    """Read all worksheets from an .xlsx archive safely in memory."""
    if not raw_bytes or len(raw_bytes) > MAX_MODEL_XLSX_BYTES:
        raise ValueError("Excel 文件为空或超过 10 MB 上限")
    sheets: list[tuple[str, list[tuple[int, dict[str, str]]]]] = []
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        total_size = sum(info.file_size for info in zf.infolist())
        if total_size > MAX_UNZIPPED_XLSX_BYTES:
            raise ValueError("Excel 解压体积超过安全上限")
        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            sroot = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in sroot.findall("{*}si"):
                shared.append("".join(t.text or "" for t in si.findall(".//{*}t")))
        rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        rels = {
            rel.attrib["Id"]: rel.attrib["Target"]
            for rel in rels_root.findall("{*}Relationship")
            if "Id" in rel.attrib and "Target" in rel.attrib
        }
        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        for sh in wb_root.findall("{*}sheets/{*}sheet"):
            sname = sh.attrib.get("name", "")
            rid = next((v for k, v in sh.attrib.items() if k.endswith("id")), "")
            target = rels.get(rid, "")
            if not target:
                continue
            target = target.lstrip("/") if target.startswith("/") else posixpath.join("xl", target)
            if target not in zf.namelist():
                continue
            body = ET.fromstring(zf.read(target))
            rows: list[tuple[int, dict[str, str]]] = []
            for r_el in body.findall(".//{*}sheetData/{*}row"):
                r_num = int(r_el.attrib.get("r", "0") or 0)
                vals: dict[str, str] = {}
                for c_el in r_el.findall("{*}c"):
                    col = c_el.attrib.get("r", "").rstrip("0123456789")
                    ctype = c_el.attrib.get("t", "")
                    v_el = c_el.find("{*}v")
                    is_el = c_el.find("{*}is")
                    if ctype == "s" and v_el is not None and v_el.text is not None:
                        idx = int(v_el.text)
                        val = shared[idx] if 0 <= idx < len(shared) else v_el.text
                    elif is_el is not None:
                        val = "".join(x.text or "" for x in is_el.findall(".//{*}t"))
                    elif v_el is not None and v_el.text is not None:
                        val = v_el.text
                    else:
                        val = ""
                    if val.strip():
                        vals[col] = val.strip()
                if vals:
                    rows.append((r_num, vals))
            sheets.append((sname, rows))
    return sheets


@dataclass(frozen=True)
class ModelPoint:
    tag_id: int
    name: str
    alias: str
    func_type: str
    type_code: str
    data_type: str
    dtype_code: str
    unit: str
    gain: Decimal
    address: int
    length: int
    offset: str
    persistence: str
    bit: str


@dataclass(frozen=True)
class AlarmEntry:
    parent_name: str
    sub_name: str
    alarm_id: str
    cause_id: str
    reg_addr: int
    bit: str
    alarm_type: str


@dataclass(frozen=True)
class SouthModel:
    name: str
    version: str
    protocol_version: str
    manufacturer: str
    protocol_str: str
    protocol_code: str
    telemetry_alarm: bool
    source_name: str
    sha256: str
    xlsx_bytes: bytes
    xml_bytes: bytes
    points: dict[int, ModelPoint]
    alarms: tuple[AlarmEntry, ...]

    @property
    def label(self) -> str:
        ver = f" {self.version}" if self.version and self.version not in self.name else ""
        return f"{self.name}{ver} ({self.source_name})"

    @property
    def is_huawei(self) -> bool:
        return (
            self.protocol_str.upper() == "HWMODBUS"
            or self.manufacturer.casefold() in {"huawei", "华为"}
            or self.name.upper().startswith("SUN2000")
        )

    @property
    def point_count(self) -> int:
        return len(self.points)

    def find_point_by_register(
        self, register: int, *, type_codes: set[str] | None = None
    ) -> ModelPoint | None:
        matches = [
            pt
            for pt in self.points.values()
            if pt.address == register and (not type_codes or pt.type_code in type_codes)
        ]
        return matches[0] if len(matches) == 1 else (matches[0] if matches else None)

    def resolve_metric(self, key: str) -> ModelPoint | None:
        """Resolve standard inverter telemetry or writable control point across vendors."""
        return _resolve_model_metric(self, key)

    def status_expressions(self, start_address: int, alarm_address: int) -> dict[str, str]:
        """Build YX synthetic expressions for 通讯状态, 开关机状态, and 故障状态."""
        exprs: dict[str, str] = {"通讯状态": f"NOT YX:{alarm_address}"}
        state_pt = self.resolve_metric("state")
        sw_read_pt = self.resolve_metric("switch_read")
        state_addr = (start_address + state_pt.tag_id - 1) if state_pt else None
        sw_addr = (start_address + sw_read_pt.tag_id - 1) if sw_read_pt else None

        if self.is_huawei and state_addr is not None:
            exprs["开关机状态"] = f"YC:{state_addr} >= 512 AND YC:{state_addr} <= 515"
            exprs["故障状态"] = f"YC:{state_addr} = 768"
            return exprs

        # Non-Huawei (Sungrow, Ginlong, etc.): inspect telemetry switch & alarm causes
        fault_causes = [
            a.cause_id
            for a in self.alarms
            if state_pt
            and a.reg_addr == state_pt.address
            and a.cause_id.lstrip("-").isdigit()
            and ("故障停机" in a.sub_name or "故障" in a.sub_name)
        ]
        if sw_addr is not None:
            # Sungrow 45005 uses 207 (0xCF) for ON; Ginlong 43006 uses non-zero / 190
            on_val = "207" if "阳光" in self.manufacturer or "SG" in self.name.upper() else "1"
            if on_val == "207":
                exprs["开关机状态"] = f"YC:{sw_addr} = 207"
            else:
                exprs["开关机状态"] = f"YC:{sw_addr} > 0"
        elif state_addr is not None:
            exprs["开关机状态"] = f"YC:{state_addr} > 0"

        if state_addr is not None and fault_causes:
            # Prefer exact 故障停机 cause when present (e.g. Sungrow 21760)
            stop_faults = [
                a.cause_id
                for a in self.alarms
                if a.reg_addr == state_pt.address
                and "故障停机" in a.sub_name
                and a.cause_id.isdigit()
            ]
            chosen = stop_faults[0] if stop_faults else fault_causes[0]
            exprs["故障状态"] = f"YC:{state_addr} = {int(chosen)}"
        elif state_addr is not None:
            exprs["故障状态"] = f"YC:{state_addr} < 0"
        return exprs


def is_south_model_sheets(sheets: list[tuple[str, list[tuple[int, dict[str, str]]]]]) -> bool:
    if len(sheets) < 2 or not sheets[0][1] or len(sheets[0][1]) < 2 or not sheets[1][1]:
        return False
    first_headers = set(sheets[0][1][0][1].values())
    second_headers = set(sheets[1][1][0][1].values())
    return (
        {"设备型号", "协议类型"} <= first_headers
        and {"信号名称", "功能类型", "数据类型", "地址"} <= second_headers
    )


def compile_south_model(filename: str, raw_bytes: bytes) -> SouthModel:
    """Compile an iCleanLogger Modbus model .xlsx into runtime XML + indexed ModelPoints."""
    sheets = read_xlsx_sheets(raw_bytes)
    if not is_south_model_sheets(sheets):
        raise ValueError(f"{filename} 不是有效的数采E南向型号点表 Excel")

    v_hdr = {v: k for k, v in sheets[0][1][0][1].items()}
    v_vals = sheets[0][1][1][1]
    v_row = {k: v_vals.get(col, "") for k, col in v_hdr.items()}
    model_name = v_row.get("设备型号", "").strip()
    protocol_str = v_row.get("协议类型", "").strip()
    if not model_name or "modbus" not in protocol_str.casefold():
        raise ValueError(f"{filename} 首张工作表缺少 Modbus 设备型号或协议类型")

    protocol_code = "1" if protocol_str.upper() == "HWMODBUS" else "5"
    version = v_row.get("接口协议版本", "").strip() or v_row.get("协议版本号", "").strip()
    if version.upper() == "N/A":
        version = ""
    protocol_version = v_row.get("协议版本号", "").strip()
    manufacturer = v_row.get("厂商名称", "").strip()
    if manufacturer.upper() == "N/A":
        manufacturer = ""
    telemetry_alarm = v_row.get("是否为遥测告警", "").strip() in {"1", "是"}

    i_hdr = {v: k for k, v in sheets[1][1][0][1].items()}
    grouped_rows: dict[str, list[dict[str, str]]] = {str(i): [] for i in range(1, 9)}
    for line_no, vals in sheets[1][1][1:]:
        row = {k: vals.get(col, "") for k, col in i_hdr.items()}
        if not row.get("信号名称") and not row.get("地址"):
            continue
        fn = row.get("功能类型", "").strip()
        if fn not in FUNC_TO_TYPE:
            raise ValueError(f"{filename} 信息点表第 {line_no} 行功能类型不支持：{fn}")
        dt = row.get("数据类型", "").strip().upper()
        if dt not in DTYPE_TO_CODE:
            raise ValueError(f"{filename} 信息点表第 {line_no} 行数据类型不支持：{dt}")
        grouped_rows[FUNC_TO_TYPE[fn]].append(row)

    root = ET.Element("Device")
    proto_el = ET.SubElement(root, "Protocol")
    proto_el.text = protocol_code

    points: dict[int, ModelPoint] = {}
    tag_id = 0

    for tp_code in ("1", "2", "3", "4", "5", "6", "7", "8"):
        for row in grouped_rows[tp_code]:
            tag_id += 1
            fn = row["功能类型"].strip()
            dt = row["数据类型"].strip().upper()
            dt_code = DTYPE_TO_CODE[dt]
            addr_raw = row["地址"].strip()
            addr = int(addr_raw, 16) if addr_raw.lower().startswith("0x") else int(float(addr_raw))
            ln = int(float(row.get("寄存器个数") or "1"))
            off_val = str(float(row.get("偏移量") or "0.0"))
            per_val = str(int(float(row.get("是否持久化") or "0")))
            gain_float = float(row.get("增益") or "1.0")
            gain_str = str(gain_float)
            bit_raw = row.get("BIT", "N/A").strip()
            if bit_raw in {"", "N/A", "NA", "null", "NULL"}:
                bit_str = "0"
            else:
                bit_str = str(
                    int(bit_raw, 16) if bit_raw.lower().startswith("0x") else int(float(bit_raw))
                )
            unit = row.get("单位", "").strip()
            if unit.upper() == "N/A":
                unit = ""
            alias = row.get("别名", "").strip()
            if alias.upper() == "N/A":
                alias = ""

            _append_xml_tag(
                root,
                tag_id=tag_id,
                addr=str(addr),
                length=str(ln),
                type_code=tp_code,
                dtype_code=dt_code,
                offset=off_val,
                persistence=per_val,
                gain=gain_str,
                bit=bit_str,
            )
            points[tag_id] = ModelPoint(
                tag_id=tag_id,
                name=row["信号名称"].strip(),
                alias=alias,
                func_type=fn,
                type_code=tp_code,
                data_type=dt,
                dtype_code=dt_code,
                unit=unit,
                gain=Decimal(str(gain_float)),
                address=addr,
                length=ln,
                offset=off_val,
                persistence=per_val,
                bit=bit_str,
            )

    alarms: list[AlarmEntry] = []
    if len(sheets) >= 3 and sheets[2][1]:
        a_hdr = {v: k for k, v in sheets[2][1][0][1].items()}
        for _, vals in sheets[2][1][1:]:
            row = {k: vals.get(col, "") for k, col in a_hdr.items()}
            reg_raw = row.get("寄存器地址", "").strip()
            if not reg_raw or reg_raw.upper() == "N/A":
                continue
            reg = int(reg_raw, 16) if reg_raw.lower().startswith("0x") else int(float(reg_raw))
            bit_raw = row.get("bit位", "N/A").strip()
            cid_raw = row.get("原因ID", "N/A").strip()
            alarms.append(
                AlarmEntry(
                    parent_name=row.get("父告警名称", "").strip(),
                    sub_name=row.get("子告警名称", "").strip(),
                    alarm_id=row.get("告警ID", "").strip(),
                    cause_id=cid_raw,
                    reg_addr=reg,
                    bit=bit_raw,
                    alarm_type=row.get("告警类型", "").strip(),
                )
            )
            if reg == 65534:
                continue
            if telemetry_alarm:
                if not cid_raw or cid_raw.upper() == "N/A":
                    continue
                off_str = str(int(float(cid_raw)))
                alm_type_code = "13"
            else:
                if not bit_raw or bit_raw.upper() == "N/A":
                    continue
                bit_num = (
                    int(bit_raw, 16) if bit_raw.lower().startswith("0x") else int(float(bit_raw))
                )
                off_str = str(bit_num)
                alm_type_code = "9"

            tag_id += 1
            _append_xml_tag(
                root,
                tag_id=tag_id,
                addr=str(reg),
                length="1",
                type_code=alm_type_code,
                dtype_code="1",
                offset=off_str,
                persistence="0",
                gain="1.0",
                bit="N/A",
            )
            points[tag_id] = ModelPoint(
                tag_id=tag_id,
                name=row.get("子告警名称", "").strip() or row.get("父告警名称", "").strip(),
                alias="",
                func_type="告警",
                type_code=alm_type_code,
                data_type="UINT16",
                dtype_code="1",
                unit="",
                gain=Decimal("1"),
                address=reg,
                length=1,
                offset=off_str,
                persistence="0",
                bit="N/A",
            )

    ET.indent(root, space="    ")
    xml_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"
    return SouthModel(
        name=model_name,
        version=version,
        protocol_version=protocol_version,
        manufacturer=manufacturer,
        protocol_str=protocol_str,
        protocol_code=protocol_code,
        telemetry_alarm=telemetry_alarm,
        source_name=Path(filename).name,
        sha256=hashlib.sha256(raw_bytes).hexdigest(),
        xlsx_bytes=raw_bytes,
        xml_bytes=xml_bytes,
        points=points,
        alarms=tuple(alarms),
    )


def _append_xml_tag(
    root: ET.Element,
    *,
    tag_id: int,
    addr: str,
    length: str,
    type_code: str,
    dtype_code: str,
    offset: str,
    persistence: str,
    gain: str,
    bit: str,
) -> None:
    tag = ET.SubElement(root, "Tag", id=str(tag_id))
    for k, v in (
        ("Addr", addr),
        ("Len", length),
        ("Type", type_code),
        ("DataType", dtype_code),
        ("Offset", offset),
        ("Persistence", persistence),
        ("Gain", gain),
        ("Bit", bit),
    ):
        el = ET.SubElement(tag, k)
        el.text = v


# Ordered priority patterns for semantic signal matching across Huawei, Sungrow, Ginlong, etc.
_READ_PATTERNS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "ua": (("电网A相电压", "A相电压", "AB线电压/A相电压", "Ua"), ("PV", "MPPT", "母线", "设置")),
    "ub": (("电网B相电压", "B相电压", "BC线电压/B相电压", "Ub"), ("PV", "MPPT", "母线", "设置")),
    "uc": (("电网C相电压", "C相电压", "CA线电压/C相电压", "Uc"), ("PV", "MPPT", "母线", "设置")),
    "uab": (
        ("电网电压/电网AB线电压", "电网AB线电压", "AB线电压", "AB线电压/A相电压", "Uab"),
        ("PV",),
    ),
    "ubc": (("电网BC线电压", "BC线电压", "BC线电压/B相电压", "Ubc"), ("PV",)),
    "uca": (("电网CA线电压", "CA线电压", "CA线电压/C相电压", "Uca"), ("PV",)),
    "ia": (("电网电流/电网A相电流", "电网A相电流", "A相电流", "Ia"), ("PV", "MPPT", "直流", "第")),
    "ib": (("电网B相电流", "B相电流", "Ib"), ("PV", "MPPT", "直流", "第")),
    "ic": (("电网C相电流", "C相电流", "Ic"), ("PV", "MPPT", "直流", "第")),
    "p": (
        ("有功功率", "总有功功率", "输出有功功率", "交流有功功率"),
        ("峰值", "最大", "额定", "设定", "设置", "调节", "限", "直流", "输入"),
    ),
    "q": (
        ("无功功率", "无功功率值", "总无功功率", "输出无功功率"),
        ("最大", "额定", "设定", "设置", "调节", "限", "补偿", "比例"),
    ),
    "pf": (
        ("功率因数", "实时功率因数", "总功率因数"),
        ("设定", "设置", "调节", "补偿", "铭牌"),
    ),
    "freq": (("电网频率", "频率"), ("等级", "保护", "0.01")),
    "e_day": (
        ("当日发电量", "日发电量", "今日发电量", "当天发电量"),
        ("前一日", "昨日", "统计", "MPPT", "直流"),
    ),
    "e_total": (
        ("总发电量", "累计发电量"),
        ("直流", "MPPT", "校正", "0.1kWh", "月", "年", "日"),
    ),
    "rated_p": (("额定功率(Pn)", "额定有功功率", "额定功率"), ("无功", "视在")),
    "state": (
        ("设备状态", "设备工作状态", "逆变器当前状态", "工作状态", "运行状态"),
        ("PID", "状态1", "状态2", "状态3"),
    ),
    "switch_read": (("开关机(遥测)", "开/关机(遥测)", "开关机状态"), ()),
    "p_feedback": (("限功率实际值(遥测)", "当前有功设置值", "有功调节设定值", "限功率实际值"), ()),
    "p_switch_read": (("限功率开关(遥测)", "限功率开关(170开,85关)"), ()),
}

_WRITE_PATTERNS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "ctrl_switch": (("开/关机", "开机/关机", "开关机", "开机"), ("遥测",)),
    "ctrl_p": (
        (
            "限功率实际值",
            "限功率实际调节值",
            "【电网调度接口】有功功率固定值降额",
            "有功功率固定值",
            "有功设定值",
        ),
        ("遥测", "百分比", "%"),
    ),
    "ctrl_p_pct": (("限功率百分比", "限功率百分比控制", "限功率设置值"), ("遥测",)),
    "ctrl_q": (
        (
            "限无功实际值",
            "限无功功率调节值",
            "【电网调度接口】无功功率补偿",
            "限无功功率值",
            "无功设定值",
        ),
        ("遥测", "PF"),
    ),
    "ctrl_pf": (
        ("功率因数设置", "功率因数设置值", "【电网调度接口】无功功率补偿(PF)"),
        ("02", "遥测"),
    ),
}

NORTH_METRIC_ALIASES: dict[str, str] = {
    "A相电压": "ua",
    "Ua": "ua",
    "B相电压": "ub",
    "Ub": "ub",
    "C相电压": "uc",
    "Uc": "uc",
    "AB线电压": "uab",
    "Uab": "uab",
    "BC线电压": "ubc",
    "Ubc": "ubc",
    "CA线电压": "uca",
    "Uca": "uca",
    "A相电流": "ia",
    "Ia": "ia",
    "B相电流": "ib",
    "Ib": "ib",
    "C相电流": "ic",
    "Ic": "ic",
    "有功功率": "p",
    "有功": "p",
    "无功功率": "q",
    "无功": "q",
    "功率因数": "pf",
    "电网频率": "freq",
    "频率": "freq",
    "日发电量": "e_day",
    "当日发电量": "e_day",
    "总发电量": "e_total",
    "累计发电量": "e_total",
}


def _resolve_model_metric(model: SouthModel, key: str) -> ModelPoint | None:
    is_write = key in _WRITE_PATTERNS
    patterns, excludes = _WRITE_PATTERNS[key] if is_write else _READ_PATTERNS.get(key, ((), ()))
    if not patterns:
        return None
    allowed_types = {"7", "4", "5"} if is_write else {"1", "2"}
    candidates = [pt for pt in model.points.values() if pt.type_code in allowed_types]

    norm_excludes = tuple(norm_signal(x).casefold() for x in excludes)

    # Pass 1: exact normalized match in priority order
    for pat in patterns:
        target = norm_signal(pat).casefold()
        for pt in candidates:
            nm = norm_signal(pt.name).casefold()
            al = norm_signal(pt.alias).casefold()
            if target in {nm, al}:
                return pt

    # Pass 2: substring match respecting exclusions
    for pat in patterns:
        target = norm_signal(pat).casefold()
        for pt in candidates:
            nm = norm_signal(pt.name).casefold()
            if any(ex in nm for ex in norm_excludes):
                continue
            if target in nm:
                return pt

    # Fallback for freq / e_total when excluded variant is the only one present
    if key in {"freq", "e_total"}:
        for pat in patterns:
            target = norm_signal(pat).casefold()
            for pt in candidates:
                if target in norm_signal(pt.name).casefold():
                    return pt
    return None


def scan_model_library(knowledge_base_dir: str | Path) -> dict[str, SouthModel]:
    """Load all valid SmartLogger E south vendor models stored in the local knowledge base."""
    base = Path(knowledge_base_dir)
    folders = [
        base / "数采E" / "南向型号点表",
        base / "数采E",
        base / "点表规则",
    ]
    models: dict[str, SouthModel] = {}
    seen_hashes: set[str] = set()
    for folder in folders:
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.xlsx")):
            if path.name.startswith("~$") or not path.is_file():
                continue
            try:
                raw = path.read_bytes()
                model = compile_south_model(path.name, raw)
            except Exception:
                continue
            if model.sha256 not in seen_hashes:
                seen_hashes.add(model.sha256)
                models[model.sha256] = model
    return models
